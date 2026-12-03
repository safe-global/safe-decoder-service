# SPDX-License-Identifier: FSL-1.1-MIT
import asyncio
import logging
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from typing import Any, NotRequired, TypedDict, cast

from async_lru import alru_cache
from eth_abi.exceptions import DecodingError
from eth_typing import ABI, ABIFunction, Address, ChecksumAddress, HexStr, TypeStr
from eth_utils import function_abi_to_4byte_selector
from hexbytes import HexBytes
from safe_eth.eth.contracts import get_multi_send_contract
from safe_eth.eth.utils import fast_to_checksum_address
from safe_eth.safe.multi_send import MultiSend
from safe_eth.util.util import to_0x_hex_str
from sqlalchemy.exc import SQLAlchemyError
from web3 import Web3
from web3._utils.abi import get_abi_input_names, get_abi_input_types, map_abi_data
from web3._utils.normalizers import implicitly_identity

from ..config import settings
from ..datasources.db.database import transactional_session_context
from ..datasources.db.models import Abi, Contract
from .abi_decoding import AbiDecodingLimitExceeded, decode_abi_with_read_limit

logger = logging.getLogger(__name__)


@dataclass
class _DecodeContractLookups:
    remaining_lookups: int
    is_limit_reached_logged: bool = False


_decode_contract_lookups: ContextVar[_DecodeContractLookups] = ContextVar(
    "decode_contract_lookups"
)


@contextmanager
def _contract_lookups_limited_per_decode() -> Iterator[None]:
    """
    Limit the contract lookups the enclosed decode runs in the database.

    The limit is `DECODER_MAX_CONTRACT_LOOKUPS`. Nested uses share the limit of the outermost.
    """
    if _decode_contract_lookups.get(None) is not None:
        yield
        return
    token = _decode_contract_lookups.set(
        _DecodeContractLookups(remaining_lookups=settings.DECODER_MAX_CONTRACT_LOOKUPS)
    )
    try:
        yield
    finally:
        _decode_contract_lookups.reset(token)


def _reserve_contract_lookup() -> bool:
    """
    Take one of the contract lookups of the current decode.

    :return: `False` when the current decode has no contract lookups left,
        `True` otherwise
    """
    decode_contract_lookups = _decode_contract_lookups.get(None)
    if decode_contract_lookups is None:
        return True
    if decode_contract_lookups.remaining_lookups <= 0:
        if not decode_contract_lookups.is_limit_reached_logged:
            logger.warning(
                "Decode reached the limit of %d contract lookups, the remaining "
                "calls are decoded without the ABI of their contract",
                settings.DECODER_MAX_CONTRACT_LOOKUPS,
            )
            decode_contract_lookups.is_limit_reached_logged = True
        return False
    decode_contract_lookups.remaining_lookups -= 1
    return True


def _skip_remaining_contract_lookups() -> None:
    """Leave the current decode without contract lookups."""
    if decode_contract_lookups := _decode_contract_lookups.get(None):
        decode_contract_lookups.remaining_lookups = 0
        decode_contract_lookups.is_limit_reached_logged = True


class DataDecoderException(Exception):
    pass


class UnexpectedProblemDecoding(DataDecoderException):
    pass


class CannotDecode(DataDecoderException):
    pass


class DecodingLimitExceeded(DataDecoderException):
    pass


class ParameterDecoded(TypedDict):
    name: str
    type: str
    value: Any
    value_decoded: NotRequired[list[MultisendDecoded] | DataDecoded | None]


class DataDecoded(TypedDict):
    method: str
    parameters: list[ParameterDecoded]


class DecodingAccuracyEnum(Enum):
    FULL_MATCH = "FULL_MATCH"  # Matched contract address and chain id
    PARTIAL_MATCH = "PARTIAL_MATCH"  # Matched contract address
    ONLY_FUNCTION_MATCH = (
        "ONLY_FUNCTION_MATCH"  # Matched function from another contract
    )
    NO_MATCH = "NO_MATCH"  # Selector cannot be decoded


class MultisendDecoded(TypedDict):
    operation: int
    to: ChecksumAddress
    value: str
    data: HexStr | None
    data_decoded: DataDecoded | None


@dataclass(frozen=True)
class ContractAbiMatch:
    contract_fn_selectors_with_abis: dict[bytes, ABIFunction]
    is_matched_on_chain: bool


@alru_cache
async def get_data_decoder_service() -> DataDecoderService:
    data_decoder_service = DataDecoderService()
    await data_decoder_service.init()
    return data_decoder_service


_data_decoder_ready = False


def is_data_decoder_ready() -> bool:
    """Return `True` when the ABIs are loaded and decoding is possible."""
    return _data_decoder_ready


def set_data_decoder_ready(ready: bool) -> None:
    """
    Publish whether the decoder can serve requests.

    :param ready:
    """
    global _data_decoder_ready
    _data_decoder_ready = ready


def function_abis(abi: ABI) -> Iterator[ABIFunction]:
    """
    Yield the function elements of an ABI.

    The ABI spec defaults `type` to `"function"` when the key is missing, but
    `function_abi_to_4byte_selector` reads it, so it is filled in here. An
    element with no `name` has no signature, and decoding one raises later, so
    it is left out.

    :param abi: ABI
    :return: Function elements, each one with a `type` and a `name`
    """
    if not isinstance(abi, list):
        logger.warning(
            "Cannot index ABI, expected a list of elements and got %s",
            type(abi).__name__,
        )
        return
    for fn_abi in abi:
        if (
            isinstance(fn_abi, dict)
            and fn_abi.get("type", "function") == "function"
            and "name" in fn_abi
        ):
            yield cast(
                ABIFunction,
                fn_abi if "type" in fn_abi else {**fn_abi, "type": "function"},
            )


def selectors_from_abis(abis: Sequence[ABI]) -> dict[bytes, ABIFunction]:
    """
    Build the 4byte selector map for a group of ABIs.

    CPU bound and blocking, so callers run it in a thread, that's why it's outside of
    the module.

    ABIs come from third party sources, so an element can be missing the fields
    a selector needs. The guard is per element and catches everything: no single
    element may leave the decoder without a selector map, and which exception a
    malformed element raises is a detail of the libraries that parse it.

    :param abis: ABIs to index. Later ABIs win a selector collision
    :return: Dictionary with function selector as bytes and the function abi
    """
    selectors: dict[bytes, ABIFunction] = {}
    for abi in abis:
        for fn_abi in function_abis(abi):
            try:
                selectors[function_abi_to_4byte_selector(fn_abi)] = fn_abi
            except Exception:
                logger.exception("Cannot index ABI function, skipping it: %s", fn_abi)
    return selectors


@implicitly_identity
def addresses_checksummed_normalizer(
    type_str: TypeStr, data: Any
) -> tuple[TypeStr, ChecksumAddress] | None:
    """
    Redefine normalizer, as we want to use an optimized and cached version of the checksum encoder.

    :param type_str:
    :param data:
    :return:
    """
    if type_str == "address":
        return type_str, fast_to_checksum_address(data)
    return None


class DataDecoderService:
    EXEC_TRANSACTION_SELECTOR = HexBytes("0x6a761202")

    # ABIs handed to a single thread hop when building the selector map
    SELECTOR_BATCH_SIZE = 500

    # Below this size a decode takes under a millisecond and stays on the event loop
    DECODE_IN_THREAD_MIN_BYTES = 4096

    dummy_w3 = Web3()

    fn_selectors_with_abis: dict[bytes, ABIFunction]
    multisend_abis: list[ABI]
    multisend_fn_selectors_with_abis: dict[bytes, ABIFunction]
    last_abi_id: int | None
    lock_load_new_abis: asyncio.Lock

    def __init__(self) -> None:
        self.lock_load_new_abis = asyncio.Lock()
        self._next_reload_at = 0.0

    async def init(self) -> None:
        """
        Initialize the data decoder service.

        Load the ABIs from the database and store the 4byte selectors in memory.
        """
        # last_abi_id is used as a monotonic cursor to reload only new ABIs on
        # subsequent calls, avoiding the timestamp-collision edge case.
        async with transactional_session_context():
            self.last_abi_id = await Abi.get_last_inserted_id()
            logger.info(
                "%s: Loading contract ABIs for decoding. Last inserted ABI id on the database: %s",
                self.__class__.__name__,
                self.last_abi_id,
            )
            self.fn_selectors_with_abis: dict[
                bytes, ABIFunction
            ] = await self._generate_selectors_with_abis_from_abis(
                await self.get_supported_abis()
            )
            logger.info(
                "%s: Contract ABIs for decoding were loaded", self.__class__.__name__
            )
        self.multisend_abis: list[ABI] = [m async for m in self.get_multisend_abis()]
        self.multisend_fn_selectors_with_abis: dict[bytes, ABIFunction] = (
            selectors_from_abis(self.multisend_abis)
        )
        # Everything up to `last_abi_id` is loaded, so the next reload is only
        # due once the interval has passed
        self._next_reload_at = (
            asyncio.get_running_loop().time() + settings.DECODER_ABI_RELOAD_SECONDS
        )

    async def _generate_selectors_with_abis_from_abi(
        self, abi: ABI
    ) -> dict[bytes, ABIFunction]:
        """
        Generate the function selectors of an ABI.

        :param abi: ABI
        :return: Dictionary with function selector as bytes and the ContractFunction
        """
        # The thread hop costs more than walking the ABI, so skip it when there
        # is nothing to index. `function_abis` never raises, so this stays
        # outside the guard in `selectors_from_abis`
        if next(function_abis(abi), None) is None:
            return {}
        return await asyncio.to_thread(selectors_from_abis, [abi])

    async def _generate_selectors_with_abis_from_abis(
        self, abis: AsyncIterator[ABI]
    ) -> dict[bytes, ABIFunction]:
        """
        Generate the function selectors of several ABIs.

        :param abis: Contract ABIs. Last ABIs on the Sequence have preference if there's a collision on the
        selector
        :return: Dictionary with function selector as bytes and the function abi
        """
        # Optimization: Use one thread for a `SELECTOR_BATCH_SIZE` of ABIs
        selectors: dict[bytes, ABIFunction] = {}
        batch: list[ABI] = []
        async for supported_abi in abis:
            batch.append(supported_abi)
            if len(batch) >= self.SELECTOR_BATCH_SIZE:
                selectors.update(await asyncio.to_thread(selectors_from_abis, batch))
                batch = []
        if batch:
            selectors.update(await asyncio.to_thread(selectors_from_abis, batch))
        return selectors

    async def get_supported_abis(self) -> AsyncIterator[ABI]:
        """Return every ABI in the database."""
        return Abi.get_abis_sorted_by_relevance()

    async def get_multisend_abis(self) -> AsyncIterator[ABI]:
        yield get_multi_send_contract(self.dummy_w3).abi

    # Contracts are written by the taskiq worker, the CLI and the admin of any web
    # pod, so entries cannot be invalidated one by one. `load_new_abis` clears the
    # cache when it reads new ABIs, and a contract linked to an ABI that was already
    # stored is only picked up when its entry expires
    @alru_cache(maxsize=2048, ttl=settings.DECODER_CONTRACT_ABI_CACHE_SECONDS)
    async def get_contract_abi_match(
        self, address: Address, chain_id: int | None
    ) -> ContractAbiMatch | None:
        """
        Get the ABI selectors of a contract.

        :param address: Contract address
        :param chain_id: Chain for the contract
        :return: Selectors of the contract ABI on `chain_id`, or if not found, of the
            first contract with the same address in other chain. `None` if no ABI
            is found for the address
        """
        async with transactional_session_context():
            abi_and_chain_id = await Contract.get_abi_and_chain_id_by_contract_address(
                HexBytes(address), chain_id
            )
        if abi_and_chain_id is None:
            return None
        abi, contract_chain_id = abi_and_chain_id
        return ContractAbiMatch(
            await self._generate_selectors_with_abis_from_abi(abi),
            is_matched_on_chain=contract_chain_id == chain_id,
        )

    async def get_abi_function(
        self, data: bytes, address: Address | None = None, chain_id: int | None = None
    ) -> ABIFunction | None:
        """
        Get the ABI function for the transaction data.

        :param data: transaction data
        :param address: contract address in case of ABI colliding
        :param chain_id: Chain for the contract
        :return: Abi function for data if it can be decoded, `None` if not found
        """
        selector = data[:4]
        # Check first that selector is supported on our database
        if selector in self.fn_selectors_with_abis:
            # Try to use specific ABI if address provided
            if address and (
                self.get_contract_abi_match.cache_contains(address, chain_id)
                or _reserve_contract_lookup()
            ):
                try:
                    contract_abi_match = await self.get_contract_abi_match(
                        address, chain_id
                    )
                except SQLAlchemyError:
                    # The selector map still decodes the function, so losing the
                    # database lowers accuracy instead of failing the request.
                    # Every failed lookup can wait for a pool or connect
                    # timeout, so the rest of the decode does not try again
                    _skip_remaining_contract_lookups()
                    logger.exception(
                        "%s: Cannot read the ABI for %s",
                        self.__class__.__name__,
                        address,
                    )
                    contract_abi_match = None
                if (
                    contract_abi_match
                    and selector in contract_abi_match.contract_fn_selectors_with_abis
                ):
                    # If the selector is available in the abi specific for the address we will use that one
                    # Otherwise we fall back to the general abi that matches the selector
                    return contract_abi_match.contract_fn_selectors_with_abis[selector]
            return self.fn_selectors_with_abis[selector]
        return None

    def _parse_decoded_arguments(self, value_decoded: Any) -> Any:
        """
        Parse decoded arguments.

        In this case converting `bytes` to hexadecimal `str` to prevent problems when
        deserializing in another languages like JavaScript.

        :param value_decoded:
        :return: dict[str, Any]
        """
        if isinstance(value_decoded, tuple):
            value_decoded = tuple(
                self._parse_decoded_arguments(value) for value in value_decoded
            )
        elif isinstance(value_decoded, list):
            value_decoded = [
                self._parse_decoded_arguments(value) for value in value_decoded
            ]
        elif isinstance(value_decoded, bytes):
            value_decoded = to_0x_hex_str(value_decoded)
        elif isinstance(value_decoded, int):
            value_decoded = str(value_decoded)
        return value_decoded

    async def _decode_data(
        self,
        data: bytes | str,
        address: Address | None = None,
        chain_id: int | None = None,
    ) -> tuple[str, list[tuple[str, str, Any]]]:
        """
        Decode tx data.

        :param data: Tx data as `hex string` or `bytes`
        :param address: contract address in case of ABI colliding
        :param chain_id: Chain for the contract
        :return: tuple with the `function name` and a List of sorted tuples with
            the `name` of the argument, `type` and `value`
        :raises: CannotDecode if data cannot be decoded. You should catch this exception when using this function
        :raises: UnexpectedProblemDecoding if there's an unexpected problem decoding (it shouldn't happen)
        :raises: DecodingLimitExceeded if decoding reads more than the limit
        """
        if not data:
            raise CannotDecode(data)

        data = HexBytes(data)
        params = data[4:]
        fn_abi = await self.get_abi_function(data, address, chain_id)
        if not fn_abi:
            raise CannotDecode(to_0x_hex_str(data))
        try:
            if len(params) >= self.DECODE_IN_THREAD_MIN_BYTES:
                arguments = await asyncio.to_thread(
                    self._decode_arguments, fn_abi, params
                )
            else:
                arguments = self._decode_arguments(fn_abi, params)
        except AbiDecodingLimitExceeded as exc:
            raise DecodingLimitExceeded(to_0x_hex_str(data[:4])) from exc
        except (ValueError, DecodingError, ArithmeticError) as exc:
            logger.warning(
                "Cannot decode %s for address %s and chain-id %s",
                to_0x_hex_str(data),
                address,
                chain_id,
                exc_info=True,
            )
            raise UnexpectedProblemDecoding(data) from exc

        return fn_abi["name"], arguments

    def _decode_arguments(
        self, fn_abi: ABIFunction, params: bytes
    ) -> list[tuple[str, str, Any]]:
        """
        CPU bound, callers run it in a thread for large `params`.

        :param fn_abi: Function whose inputs are encoded in `params`
        :param params: ABI encoded arguments, without the selector
        :return: List of sorted tuples with the `name` of the argument, `type` and
            `value`
        :raises AbiDecodingLimitExceeded: if decoding reads more than the limit
        """
        names = get_abi_input_names(fn_abi)
        types = get_abi_input_types(fn_abi)
        decoded = decode_abi_with_read_limit(types, params)
        normalized = map_abi_data([addresses_checksummed_normalizer], types, decoded)
        values = [self._parse_decoded_arguments(value) for value in normalized]
        return list(zip(names, types, values, strict=False))  # type: ignore[arg-type]

    async def decode_multisend_data(
        self, data: bytes | str, chain_id: int | None = None, depth: int = 0
    ) -> list[MultisendDecoded] | None:
        """
        Decode Multisend raw data to Multisend dictionary.

        :param data:
        :param chain_id:
        :param depth: Nesting level of the MultiSend call, its transactions are
            decoded one level deeper
        :return:
        """
        try:
            multisend_txs = MultiSend.from_transaction_data(data)
            return [
                MultisendDecoded(
                    operation=multisend_tx.operation.value,
                    to=multisend_tx.to,
                    value=str(multisend_tx.value),
                    data=(
                        to_0x_hex_str(multisend_tx.data) if multisend_tx.data else None
                    ),
                    data_decoded=await self.get_data_decoded(
                        multisend_tx.data,
                        address=cast(Address, multisend_tx.to),
                        chain_id=chain_id,
                        depth=depth + 1,
                    ),
                )
                for multisend_tx in multisend_txs
            ]
        except ValueError:
            logger.warning(
                "Problem decoding multisend transaction with data=%s",
                to_0x_hex_str(HexBytes(data)),
                exc_info=True,
            )
        return None

    async def get_data_decoded(
        self,
        data: bytes | str,
        address: Address | None = None,
        chain_id: int | None = None,
        depth: int = 0,
    ) -> DataDecoded | None:
        """
        Return data prepared for serializing.

        :param data:
        :param address: contract address in case of ABI colliding
        :param chain_id: chain for contract
        :param depth: Nesting level of `data`, 0 for the top level call
        :return:
        :raises DecodingLimitExceeded: if decoding the top level call reads more
            than the limit. Nested calls over the limit return `None`
        """
        if not data:
            return None

        data_str = data if isinstance(data, str) else to_0x_hex_str(data)
        try:
            logger.debug("Decoding data %s", data_str)
            fn_name, parameters = await self.decode_transaction_with_types(
                data, address=address, chain_id=chain_id, depth=depth
            )
            decoded: DataDecoded = {"method": fn_name, "parameters": parameters}
            logger.debug("Decoded data %s into %s", data_str, decoded)
            return decoded
        except DecodingLimitExceeded:
            if depth == 0:
                logger.warning(
                    "Decoding %d bytes of data for address %s and chain-id %s "
                    "exceeded the read limit",
                    len(HexBytes(data)),
                    address,
                    chain_id,
                )
                raise
            logger.debug("Decoding data %s exceeded the read limit", data_str)
            return None
        except DataDecoderException:
            logger.debug("Cannot decode data %s", data_str)
            return None

    async def decode_parameters_data(
        self,
        data: bytes,
        parameters: list[ParameterDecoded],
        chain_id: int | None = None,
        *,
        depth: int,
    ) -> list[ParameterDecoded]:
        """
        Decode the inner data of MultiSend and Safe `execTransaction` `data` parameters.

        Every level keeps its own copy of the inner data, so memory grows with the
        square of the payload size. Inner data is decoded only while `depth` is below
        `DECODER_MAX_NESTED_DEPTH`, deeper parameters keep their raw `value`.

        :param data:
        :param parameters:
        :param chain_id:
        :param depth: Nesting level of `data`, 0 for the top level call
        :return: Parameters with an extra object with key `value_decoded` if decoding is possible
        """
        if depth >= settings.DECODER_MAX_NESTED_DEPTH:
            return parameters

        fn_selector = data[:4]
        if fn_selector in self.multisend_fn_selectors_with_abis:
            # If MultiSend, decode the transactions
            parameters[0]["value_decoded"] = await self.decode_multisend_data(
                data, chain_id=chain_id, depth=depth
            )

        elif (
            fn_selector == self.EXEC_TRANSACTION_SELECTOR
            and len(parameters) > 2
            and (data := HexBytes(parameters[2]["value"]))
        ):
            # If data belongs to Safe `execTransaction` decode the inner transaction
            # function execTransaction(address to, uint256 value, bytes calldata data...)
            # selector is `0x6a761202` and parameters[2] is data
            try:
                parameters[2]["value_decoded"] = await self.get_data_decoded(
                    data,
                    address=parameters[0]["value"],
                    chain_id=chain_id,
                    depth=depth + 1,
                )
            except DataDecoderException:
                logger.warning("Cannot decode `execTransaction`", exc_info=True)
        return parameters

    async def decode_transaction_with_types(
        self,
        data: bytes | str,
        address: Address | None = None,
        chain_id: int | None = None,
        depth: int = 0,
    ) -> tuple[str, list[ParameterDecoded]]:
        """
        Decode tx data and return a list of dictionaries.

        :param data: Tx data as `hex string` or `bytes`
        :param address: contract address in case of ABI colliding
        :param chain_id: chain for the contract
        :param depth: Nesting level of `data`, 0 for the top level call
        :return: tuple with the `function name` and a list of dictionaries
            [{'name': str, 'type': str, 'value': `depending on type`}...]
        :raises: CannotDecode if data cannot be decoded. You should catch this exception when using this function
        :raises: UnexpectedProblemDecoding if there's an unexpected problem decoding (it shouldn't happen)
        :raises: DecodingLimitExceeded if decoding reads more than the limit
        """
        data = HexBytes(data)
        with _contract_lookups_limited_per_decode():
            fn_name, raw_parameters = await self._decode_data(
                data, address=address, chain_id=chain_id
            )
            # Parameters are returned as tuple, convert it to a dictionary
            parameters = [
                ParameterDecoded(name=name, type=argument_type, value=value)
                for name, argument_type, value in raw_parameters
            ]
            nested_parameters = await self.decode_parameters_data(
                data, parameters, chain_id=chain_id, depth=depth
            )
        return fn_name, nested_parameters

    async def decode_transaction(
        self,
        data: bytes | str,
        address: Address | None = None,
        chain_id: int | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """
        Decode tx data and return all the parameters in the same dictionary.

        :param data: Tx data as `hex string` or `bytes`
        :param address: contract address in case of ABI colliding
        :param chain_id: chain for the contract
        :return: tuple with the `function name` and a dictionary with the arguments of the function
        :raises: CannotDecode if data cannot be decoded. You should catch this exception when using this function
        :raises: UnexpectedProblemDecoding if there's an unexpected problem decoding (it shouldn't happen)
        :raises: DecodingLimitExceeded if decoding reads more than the limit
        """
        (
            fn_name,
            decoded_transactions_with_types,
        ) = await self.decode_transaction_with_types(
            data, address=address, chain_id=chain_id
        )
        decoded_transactions = {
            d["name"]: d["value"] for d in decoded_transactions_with_types
        }
        return fn_name, decoded_transactions

    async def get_decoding_accuracy(
        self,
        data: bytes | str,
        address: Address | None = None,
        chain_id: int | None = None,
    ) -> DecodingAccuracyEnum:
        """
        Get decoding accuracy.

            - FULL_MATCH: Contract `address` and `chain_id` matching
            - PARTIAL_MATCH: Only contract `address` matching
            - ONLY_FUNCTION_MATCH: Match with a function of another contract
            - NO_MATCH: Cannot decode `data`

        :param data:
        :param address:
        :param chain_id:
        :return: DecodingAccuracyEnum
        """
        selector = HexBytes(data)[:4]
        if selector not in self.fn_selectors_with_abis:
            return DecodingAccuracyEnum.NO_MATCH
        if address is not None:
            try:
                contract_abi_match = await self.get_contract_abi_match(
                    address, chain_id
                )
                if contract_abi_match:
                    return (
                        DecodingAccuracyEnum.FULL_MATCH
                        if contract_abi_match.is_matched_on_chain
                        else DecodingAccuracyEnum.PARTIAL_MATCH
                    )
            except SQLAlchemyError:
                # Without the database the address cannot be matched, which is
                # what ONLY_FUNCTION_MATCH already reports
                logger.exception(
                    "%s: Cannot read the ABI for %s",
                    self.__class__.__name__,
                    address,
                )
        return DecodingAccuracyEnum.ONLY_FUNCTION_MATCH

    async def add_abi(self, abi: ABI) -> bool:
        """
        Add a new abi without rebuilding the entire decoder.

        :return: True if decoder updated, False otherwise
        """
        updated = False
        for selector, new_abi in (
            await self._generate_selectors_with_abis_from_abi(abi)
        ).items():
            if selector not in self.fn_selectors_with_abis:
                self.fn_selectors_with_abis[selector] = new_abi
                updated = True
        return updated

    async def load_new_abis(self) -> int:
        """
        Load new ABIs stored on the database after the decoder was started.

        Uses a monotonic `id` cursor (``last_abi_id``) so that ABIs inserted
        with identical timestamps are never skipped.

        :return: Number of new ABIs loaded, 0 when the reload was skipped or failed
        """
        loop = asyncio.get_running_loop()
        if loop.time() < self._next_reload_at:
            return 0

        try:
            await asyncio.wait_for(self.lock_load_new_abis.acquire(), timeout=0.01)
        except TimeoutError:
            logger.debug(
                "%s: Reloading of ABIs in progress by another request, not doing anything",
                self.__class__.__name__,
            )
            return 0

        try:
            # Arm the next window while the lock is held, so requests arriving
            # during the reload skip it instead of waiting on the lock
            self._next_reload_at = loop.time() + settings.DECODER_ABI_RELOAD_SECONDS
            logger.debug(
                "%s: Reloading contract ABIs",
                self.__class__.__name__,
            )
            previous_last_abi_id = self.last_abi_id
            async with transactional_session_context():
                new_last_abi_id = await Abi.get_last_inserted_id()
                if previous_last_abi_id is None:
                    # No reference to compare, so we get all the ABIs
                    abis = Abi.get_abis_sorted_by_relevance()
                elif (
                    new_last_abi_id is not None
                    and new_last_abi_id > previous_last_abi_id
                ):
                    # Only reload if new ABIs were inserted
                    abis = Abi.get_abis_with_id_greater_than(previous_last_abi_id)
                else:
                    logger.debug(
                        "%s: No new contract ABIs to load",
                        self.__class__.__name__,
                    )
                    return 0

                loaded_abis = 0
                async for abi in abis:
                    if await self.add_abi(abi):
                        loaded_abis += 1

            # A reload that fails halfway is retried from the same point
            self.last_abi_id = new_last_abi_id
            self.get_contract_abi_match.cache_clear()
            logger.debug(
                "%s: Loaded new %d contract ABIs",
                self.__class__.__name__,
                loaded_abis,
            )
            return loaded_abis
        except Exception:
            logger.exception("%s: Cannot reload contract ABIs", self.__class__.__name__)
            return 0
        finally:
            self.lock_load_new_abis.release()
