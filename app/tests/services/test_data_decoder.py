# SPDX-License-Identifier: FSL-1.1-MIT
import asyncio
from typing import Any, ClassVar, Self, cast
from unittest.mock import patch

from eth_typing import ABI, ABIFunction, Address
from hexbytes import HexBytes
from safe_eth.eth.constants import NULL_ADDRESS
from safe_eth.eth.contracts import (
    get_erc20_contract,
    get_multi_send_contract,
    get_safe_V1_1_1_contract,
    get_safe_V1_4_1_contract,
)
from safe_eth.eth.utils import (
    fast_keccak_text,
    fast_to_checksum_address,
    get_empty_tx_params,
)
from safe_eth.safe.multi_send import MultiSendOperation, MultiSendTx
from safe_eth.util.util import to_0x_hex_str
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from web3 import Web3

from app.datasources.abis.compound import comptroller_abi, ctoken_abi
from app.datasources.abis.gnosis_protocol import (
    fleet_factory_abi,
    fleet_factory_deterministic_abi,
    gnosis_protocol_abi,
)

from ...config import settings
from ...datasources.db.database import (
    _get_database_session_context,
    db_session_context,
    get_engine,
    transactional_session_context,
)
from ...datasources.db.models import Abi, AbiSource, Contract
from ...services import abi_decoding
from ...services.abi_decoding import AbiDecodingLimitExceeded
from ...services.data_decoder import (
    CannotDecode,
    DataDecoderService,
    DecodingAccuracyEnum,
    DecodingLimitExceeded,
    UnexpectedProblemDecoding,
    get_data_decoder_service,
    selectors_from_abis,
)
from ..datasources.db.async_db_test_case import AsyncDbTestCase
from .mocks_data_decoder import (
    example_abi,
    example_swapped_abi,
    exec_transaction_data_mock,
    exec_transaction_decoded_mock,
    insufficient_data_bytes_mock,
    malformed_abi,
    tuple_abi,
)


class DatabaseActivityRecorder:
    """Records how many SQL statements each pool checkout of the engine runs."""

    def __init__(self) -> None:
        self.sync_engine = get_engine().sync_engine
        self.statements_per_checkout: list[int] = []

    def _on_statement(self, *_: Any) -> None:
        self.statements_per_checkout[-1] += 1

    def _on_checkout(self, *_: Any) -> None:
        self.statements_per_checkout.append(0)

    def __enter__(self) -> Self:
        event.listen(self.sync_engine, "before_cursor_execute", self._on_statement)
        event.listen(self.sync_engine, "checkout", self._on_checkout)
        return self

    def __exit__(self, *_: object) -> None:
        event.remove(self.sync_engine, "before_cursor_execute", self._on_statement)
        event.remove(self.sync_engine, "checkout", self._on_checkout)


def has_database_session() -> bool:
    """:return: `True` when the caller runs inside a database session scope"""
    try:
        _get_database_session_context()
    except LookupError:
        return False
    return True


class TestDataDecoderService(AsyncDbTestCase):
    @staticmethod
    async def _store_safe_contract_abi():
        dummy_web3 = Web3()
        source = AbiSource(name="local", url="")
        await source.create()
        erc20_contract = get_erc20_contract(dummy_web3)
        safe_v1_1_1_contract = get_safe_V1_1_1_contract(dummy_web3)
        safe_v1_4_1_contract = get_safe_V1_4_1_contract(dummy_web3)
        multisend_contract = get_multi_send_contract(dummy_web3)

        # Add Safe Contract Abi and decode it
        for abi in (
            Abi(abi_json=erc20_contract.abi, relevance=150, source_id=source.id),
            Abi(abi_json=safe_v1_1_1_contract.abi, relevance=100, source_id=source.id),
            Abi(abi_json=safe_v1_4_1_contract.abi, relevance=100, source_id=source.id),
            Abi(abi_json=multisend_contract.abi, relevance=100, source_id=source.id),
            Abi(abi_json=gnosis_protocol_abi, relevance=50, source_id=source.id),
            Abi(
                abi_json=fleet_factory_deterministic_abi,
                relevance=50,
                source_id=source.id,
            ),
            Abi(abi_json=fleet_factory_abi, relevance=50, source_id=source.id),
            Abi(abi_json=ctoken_abi, relevance=50, source_id=source.id),
            Abi(abi_json=comptroller_abi, relevance=50, source_id=source.id),
        ):
            await abi.create()

    @db_session_context
    async def test_get_data_decoder_service(self):
        get_data_decoder_service.cache_clear()
        data_decoder_service = await get_data_decoder_service()
        assert data_decoder_service.fn_selectors_with_abis == {}

    @db_session_context
    async def test_init_without_abi(self):
        empty_decoder_service = DataDecoderService()
        await empty_decoder_service.init()
        assert empty_decoder_service.fn_selectors_with_abis == {}

    @db_session_context
    async def test_init_with_abi(self):
        await self._store_safe_contract_abi()

        decoder_service = DataDecoderService()
        await decoder_service.init()
        exec_transaction_bytes = bytes.fromhex("6a761202")
        name = decoder_service.fn_selectors_with_abis[exec_transaction_bytes]["name"]
        assert name == "execTransaction"

    @db_session_context
    async def test_init_skips_an_abi_without_selectors(self):
        await self._store_safe_contract_abi()
        source = AbiSource(name="broken", url="")
        await source.create()
        broken_abi = Abi(abi_json=malformed_abi, relevance=200, source_id=source.id)
        await broken_abi.create()

        decoder_service = DataDecoderService()
        await decoder_service.init()

        # The row drops itself, the rest of the batch is still indexed
        exec_transaction_bytes = bytes.fromhex("6a761202")
        self.assertEqual(
            decoder_service.fn_selectors_with_abis[exec_transaction_bytes]["name"],
            "execTransaction",
        )

    def test_selectors_from_abis_reads_an_element_without_type_as_a_function(self):
        abi = cast(ABI, [{"name": "noType", "inputs": [], "outputs": []}])

        selectors = selectors_from_abis([abi])

        self.assertEqual(len(selectors), 1)
        (fn_abi,) = selectors.values()
        self.assertEqual(fn_abi["name"], "noType")

    def test_selectors_from_abis_keeps_the_good_functions_of_a_broken_abi(self):
        abi = cast(
            ABI,
            [
                {"type": "function", "name": "good", "inputs": []},
                {"type": "function", "name": "bad", "inputs": [{"type": "tuple"}]},
            ],
        )

        selectors = selectors_from_abis([abi])

        # Only the element that cannot be indexed is dropped
        self.assertEqual([fn_abi["name"] for fn_abi in selectors.values()], ["good"])

    def test_selectors_from_abis_ignores_an_abi_that_is_not_a_list(self):
        self.assertEqual(selectors_from_abis([cast(ABI, {"type": "function"})]), {})

    @db_session_context
    async def test_decode_execute_transaction(self):
        await self._store_safe_contract_abi()

        # Call to Safe `execTransaction`
        data = HexBytes(
            "0x6a761202000000000000000000000000d9ab7371432d7cc74503290412618c948cddacf200000000000000000"
            "0000000000000000000000000000000002386f26fc1000000000000000000000000000000000000000000000000"
            "0000000000000000014000000000000000000000000000000000000000000000000000000000000000000000000"
            "000000000000000000000000000000000000000000000000000030d400000000000000000000000000000000000"
            "0000000000000000000000000186a000000000000000000000000000000000000000000000000000000004a817c"
            "8000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
            "0000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
            "0000000000180000000000000000000000000000000000000000000000000000000000000000000000000000000"
            "0000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
            "00000000000000000000041512215e7f982c8f8e8429c9008068366dcb96bb3abd9c969f3bf2f97f013da6941e1"
            "59f13ca524a6b449accf1ce6765ad811ee7b7151f74749e38ac8bc94fb3b1c00000000000000000000000000000"
            "000000000000000000000000000000000"
        )

        data_decoder = DataDecoderService()
        await data_decoder.init()
        function_name, arguments = await data_decoder.decode_transaction(data)
        self.assertEqual(function_name, "execTransaction")
        self.assertIn("baseGas", arguments)
        self.assertEqual(type(arguments["data"]), str)
        self.assertEqual(
            type(arguments["baseGas"]), str
        )  # DataDecoderService casts numbers to strings

    @db_session_context
    async def test_decode_execute_transaction_with_types(self):
        await self._store_safe_contract_abi()
        data = HexBytes(
            "0x6a7612020000000000000000000000005592ec0cfb4dbc12d3ab100b257153436a1f0fea0000"
            "000000000000000000000000000000000000000000000000000000000000000000000000000000"
            "000000000000000000000000000000000000000000014000000000000000000000000000000000"
            "000000000000000000000000000000000000000000000000000000000000000000000000000000"
            "000000000000000000000000000000000000000000000000000000000000000000000000000000"
            "000000000000000000000000000000000000000000000000000000000000000000000000000000"
            "000000000000000000000000000000000000000000000000000000000000000000000000000000"
            "000000000000000000000000000000000000000000000000000000000000000000000000000000"
            "000000000000000000000001c00000000000000000000000000000000000000000000000000000"
            "000000000044a9059cbb0000000000000000000000000dc0dfd22c6beab74672eade5f9be5234a"
            "aa43cc00000000000000000000000000000000000000000000000000005af3107a400000000000"
            "000000000000000000000000000000000000000000000000000000000000000000000000000000"
            "00000000000000000000000000000000820000000000000000000000000dc0dfd22c6beab74672"
            "eade5f9be5234aaa43cc0000000000000000000000000000000000000000000000000000000000"
            "00000001000000000000000000000000c791cb32ddb43de8260e6a2762b3b03498b615e5000000"
            "000000000000000000000000000000000000000000000000000000000001000000000000000000"
            "000000000000000000000000000000000000000000"
        )

        data_decoder = DataDecoderService()
        await data_decoder.init()
        function_name, arguments = await data_decoder.decode_transaction_with_types(
            data
        )
        self.assertEqual(function_name, "execTransaction")
        self.assertEqual(
            arguments,
            [
                {
                    "name": "to",
                    "type": "address",
                    "value": "0x5592EC0cfb4dbc12D3aB100b257153436a1f0FEa",
                },
                {"name": "value", "type": "uint256", "value": "0"},
                {
                    "name": "data",
                    "type": "bytes",
                    "value": "0xa9059cbb0000000000000000000000000dc0dfd22c6beab74672eade5f9be5234aaa4"
                    "3cc00000000000000000000000000000000000000000000000000005af3107a4000",
                    "value_decoded": {
                        "method": "transfer",
                        "parameters": [
                            {
                                "name": "to",
                                "type": "address",
                                "value": "0x0dc0dfD22C6Beab74672EADE5F9Be5234AAa43cC",
                            },
                            {
                                "name": "value",
                                "type": "uint256",
                                "value": "100000000000000",
                            },
                        ],
                    },
                },
                {"name": "operation", "type": "uint8", "value": "0"},
                {"name": "safeTxGas", "type": "uint256", "value": "0"},
                {"name": "baseGas", "type": "uint256", "value": "0"},
                {"name": "gasPrice", "type": "uint256", "value": "0"},
                {
                    "name": "gasToken",
                    "type": "address",
                    "value": "0x0000000000000000000000000000000000000000",
                },
                {
                    "name": "refundReceiver",
                    "type": "address",
                    "value": "0x0000000000000000000000000000000000000000",
                },
                {
                    "name": "signatures",
                    "type": "bytes",
                    "value": "0x0000000000000000000000000dc0dfd22c6beab74672eade5f9be5234aaa43cc00000"
                    "00000000000000000000000000000000000000000000000000000000000010000000000"
                    "00000000000000c791cb32ddb43de8260e6a2762b3b03498b615e500000000000000000"
                    "0000000000000000000000000000000000000000000000001",
                },
            ],
        )

    @db_session_context
    async def test_decode_multisend(self):
        await self._store_safe_contract_abi()

        # Change Safe contract master copy and set fallback manager multisend transaction
        safe_contract_address = "0x5B9ea52Aaa931D4EEf74C8aEaf0Fe759434FeD74"
        value = "0"
        operation = MultiSendOperation.CALL.value
        data = HexBytes(
            "0x8d80ff0a0000000000000000000000000000000000000000000000000000000000000020000000000000000000"
            "00000000000000000000000000000000000000000000f2005b9ea52aaa931d4eef74c8aeaf0fe759434fed740000"
            "00000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
            "000000000000000000000000000000247de7edef00000000000000000000000034cfac646f301356faa8b21e9422"
            "7e3583fe3f5f005b9ea52aaa931d4eef74c8aeaf0fe759434fed7400000000000000000000000000000000000000"
            "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000024f0"
            "8a0323000000000000000000000000d5d82b6addc9027b22dca772aa68d5d74cdbdf440000000000000000000000"
            "000000"
        )
        change_master_copy_data = HexBytes(
            "0x7de7edef00000000000000000000000034cfac646f301356faa8b21e94227e3583fe3f5f"
        )
        change_fallback_manager_data = HexBytes(
            "0xf08a0323000000000000000000000000d5d82b6addc9027b22dca772aa68d5d74cdbdf44"
        )

        data_decoder = DataDecoderService()
        await data_decoder.init()
        expected = [
            {
                "operation": operation,
                "to": safe_contract_address,
                "value": value,
                "data": to_0x_hex_str(change_master_copy_data),
                "data_decoded": {
                    "method": "changeMasterCopy",
                    "parameters": [
                        {
                            "name": "_masterCopy",
                            "type": "address",
                            "value": "0x34CfAC646f301356fAa8B21e94227e3583Fe3F5F",
                        }
                    ],
                },
            },
            {
                "operation": operation,
                "to": safe_contract_address,
                "value": value,
                "data": to_0x_hex_str(change_fallback_manager_data),
                "data_decoded": {
                    "method": "setFallbackHandler",
                    "parameters": [
                        {
                            "name": "handler",
                            "type": "address",
                            "value": "0xd5D82B6aDDc9027B22dCA772Aa68D5d74cdBdF44",
                        }
                    ],
                },
            },
        ]
        # Get just the MultiSend object
        self.assertEqual(await data_decoder.decode_multisend_data(data), expected)

        # Now decode all the data
        expected_2 = (
            "multiSend",
            [
                {
                    "name": "transactions",
                    "type": "bytes",
                    "value": "0x005b9ea52aaa931d4eef74c8aeaf0fe759434fed74000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000247de7edef00000000000000000000000034cfac646f301356faa8b21e94227e3583fe3f5f005b9ea52aaa931d4eef74c8aeaf0fe759434fed7400000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000024f08a0323000000000000000000000000d5d82b6addc9027b22dca772aa68d5d74cdbdf44",
                    "value_decoded": [
                        {
                            "operation": operation,
                            "to": safe_contract_address,
                            "value": value,
                            "data": to_0x_hex_str(change_master_copy_data),
                            "data_decoded": {
                                "method": "changeMasterCopy",
                                "parameters": [
                                    {
                                        "name": "_masterCopy",
                                        "type": "address",
                                        "value": "0x34CfAC646f301356fAa8B21e94227e3583Fe3F5F",
                                    }
                                ],
                            },
                        },
                        {
                            "operation": operation,
                            "to": safe_contract_address,
                            "value": value,
                            "data": to_0x_hex_str(change_fallback_manager_data),
                            "data_decoded": {
                                "method": "setFallbackHandler",
                                "parameters": [
                                    {
                                        "name": "handler",
                                        "type": "address",
                                        "value": "0xd5D82B6aDDc9027B22dCA772Aa68D5d74cdBdF44",
                                    }
                                ],
                            },
                        },
                    ],
                }
            ],
        )
        self.assertEqual(
            await data_decoder.decode_transaction_with_types(data), expected_2
        )

    @db_session_context
    async def test_decode_multisend_not_valid(self):
        await self._store_safe_contract_abi()

        # Same data with some stuff deleted
        data = HexBytes(
            "0x8d80ff0a0000000000000000000000000000000000000000000000000000000000000020000000000000000000"
            "00000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
            "000000000000000000000000000000247de7edef00000000000000000000000034cfac646f301356faa8b21e9422"
            "7e3583fe3f5f005b9ea52aaa931d4eef74c8aeaf0fe759434fed7400000000000000000000000000000000000000"
            "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000024f0"
            "8a0323000000000000000000000000d5d82b6addc9027b22dca772aa68d5d74cdbdf440000000000000000000000"
            "000000"
        )
        decoder_service = DataDecoderService()
        await decoder_service.init()
        self.assertEqual(await decoder_service.decode_multisend_data(data), [])
        self.assertEqual(
            await decoder_service.decode_transaction_with_types(data),
            (
                "multiSend",
                [
                    {
                        "name": "transactions",
                        "type": "bytes",
                        "value": "0x",
                        "value_decoded": [],
                    }
                ],
            ),
        )

    @db_session_context
    async def test_decode_safe_exec_transaction(self):
        await self._store_safe_contract_abi()

        data = exec_transaction_data_mock
        decoder_service = DataDecoderService()
        await decoder_service.init()

        self.assertIn(bytes.fromhex("c2998238"), decoder_service.fn_selectors_with_abis)
        # Cowswap ABI is required for this test
        self.assertEqual(
            await decoder_service.get_data_decoded(data), exec_transaction_decoded_mock
        )

    @staticmethod
    def _build_exec_transaction_data(to: str, data: bytes | str) -> str:
        """
        Build Safe `execTransaction` calldata.

        :param to: Address called by the Safe
        :param data: Inner calldata
        :return: Safe `execTransaction` calldata wrapping `data`
        """
        return get_safe_V1_4_1_contract(Web3()).encode_abi(
            "execTransaction",
            [to, 0, HexBytes(data), 0, 0, 0, 0, NULL_ADDRESS, NULL_ADDRESS, b""],
        )

    @db_session_context
    async def test_decode_nested_exec_transaction_stops_at_max_depth(self):
        await self._store_safe_contract_abi()
        safe_address = "0x5B9ea52Aaa931D4EEf74C8aEaf0Fe759434FeD74"
        max_depth = settings.DECODER_MAX_NESTED_DEPTH

        # `levels[depth]` is the calldata decoded at `depth`, the last one is an
        # ERC20 transfer wrapped `max_depth + 1` times
        levels = [get_erc20_contract(Web3()).encode_abi("transfer", [safe_address, 1])]
        for _ in range(max_depth + 1):
            levels.insert(0, self._build_exec_transaction_data(safe_address, levels[0]))

        decoder_service = DataDecoderService()
        await decoder_service.init()
        data_decoded: Any = await decoder_service.get_data_decoded(levels[0])

        for depth in range(max_depth + 1):
            self.assertIsNotNone(data_decoded)
            self.assertEqual(data_decoded["method"], "execTransaction")
            data_parameter = data_decoded["parameters"][2]
            self.assertEqual(data_parameter["name"], "data")
            self.assertEqual(data_parameter["value"], levels[depth + 1])
            if depth < max_depth:
                data_decoded = data_parameter["value_decoded"]
            else:
                self.assertNotIn("value_decoded", data_parameter)

    @db_session_context
    async def test_decode_multisend_stops_at_max_depth(self):
        await self._store_safe_contract_abi()
        decoder_service = DataDecoderService()
        await decoder_service.init()

        # `execTransaction` -> MultiSend at depth 1 -> its transactions at depth 2
        with patch.object(settings, "DECODER_MAX_NESTED_DEPTH", 1):
            data_decoded: Any = await decoder_service.get_data_decoded(
                exec_transaction_data_mock
            )
        multisend_decoded = data_decoded["parameters"][2]["value_decoded"]
        self.assertEqual(multisend_decoded["method"], "multiSend")
        self.assertNotIn("value_decoded", multisend_decoded["parameters"][0])

        with patch.object(settings, "DECODER_MAX_NESTED_DEPTH", 2):
            self.assertEqual(
                await decoder_service.get_data_decoded(exec_transaction_data_mock),
                exec_transaction_decoded_mock,
            )

    @db_session_context
    async def test_top_level_call_over_the_read_limit_raises(self):
        """
        A top level call over the read limit raises `DecodingLimitExceeded`.

        It does not return `None`.
        """
        await self._store_safe_contract_abi()
        decoder_service = DataDecoderService()
        await decoder_service.init()

        # Pointers are read twice, so `execTransaction` reads more than its size
        with (
            patch.object(abi_decoding, "MAX_BYTES_READ_PER_INPUT_BYTE", 1),
            self.assertRaises(DecodingLimitExceeded),
        ):
            await decoder_service.get_data_decoded(exec_transaction_data_mock)

    @db_session_context
    async def test_nested_calls_over_the_read_limit_are_not_decoded(self):
        """
        Inner calls over the read limit get no decoded data.

        This applies to inner calls of `execTransaction` and MultiSend, and the outer
        calls are still decoded.
        """
        await self._store_safe_contract_abi()
        decoder_service = DataDecoderService()
        await decoder_service.init()
        decode_arguments = decoder_service._decode_arguments

        def decode_only_safe_and_multisend_arguments(
            fn_abi: ABIFunction, params: bytes
        ) -> list[tuple[str, str, Any]]:
            if fn_abi["name"] not in ("execTransaction", "multiSend"):
                raise AbiDecodingLimitExceeded
            return decode_arguments(fn_abi, params)

        safe_address = "0x5B9ea52Aaa931D4EEf74C8aEaf0Fe759434FeD74"
        transfer_data = get_erc20_contract(Web3()).encode_abi(
            "transfer", [safe_address, 1]
        )
        with patch.object(
            decoder_service,
            "_decode_arguments",
            side_effect=decode_only_safe_and_multisend_arguments,
        ):
            multisend_data_decoded: Any = await decoder_service.get_data_decoded(
                exec_transaction_data_mock
            )
            transfer_data_decoded: Any = await decoder_service.get_data_decoded(
                self._build_exec_transaction_data(safe_address, transfer_data)
            )

        self.assertEqual(multisend_data_decoded["method"], "execTransaction")
        multisend_decoded = multisend_data_decoded["parameters"][2]["value_decoded"]
        self.assertEqual(multisend_decoded["method"], "multiSend")
        multisend_transactions = multisend_decoded["parameters"][0]["value_decoded"]
        self.assertTrue(multisend_transactions)
        for multisend_transaction in multisend_transactions:
            self.assertIsNotNone(multisend_transaction["data"])
            self.assertIsNone(multisend_transaction["data_decoded"])

        self.assertEqual(transfer_data_decoded["method"], "execTransaction")
        self.assertIsNone(transfer_data_decoded["parameters"][2]["value_decoded"])

    @db_session_context
    async def test_large_calls_are_decoded_in_a_thread(self):
        """
        Arguments of `DECODE_IN_THREAD_MIN_BYTES` or more are decoded in a thread.

        Smaller ones are decoded on the event loop.
        """
        await self._store_safe_contract_abi()
        decoder_service = DataDecoderService()
        await decoder_service.init()
        safe_address = "0x5B9ea52Aaa931D4EEf74C8aEaf0Fe759434FeD74"
        small_data = self._build_exec_transaction_data(safe_address, b"")
        large_data = self._build_exec_transaction_data(
            safe_address, b"\x00" * DataDecoderService.DECODE_IN_THREAD_MIN_BYTES
        )

        for data, is_decoded_in_thread in ((small_data, False), (large_data, True)):
            with self.subTest(is_decoded_in_thread=is_decoded_in_thread):
                with patch(
                    "app.services.data_decoder.asyncio.to_thread",
                    wraps=asyncio.to_thread,
                ) as to_thread:
                    data_decoded: Any = await decoder_service.get_data_decoded(data)
                self.assertEqual(data_decoded["method"], "execTransaction")
                self.assertEqual(
                    any(
                        to_thread_call.args[0] == decoder_service._decode_arguments
                        for to_thread_call in to_thread.call_args_list
                    ),
                    is_decoded_in_thread,
                )

    @db_session_context
    async def test_unexpected_problem_decoding(self):
        await self._store_safe_contract_abi()

        data = insufficient_data_bytes_mock
        decoder_service = DataDecoderService()
        await decoder_service.init()

        with self.assertRaises(UnexpectedProblemDecoding):
            await decoder_service.decode_transaction(data)

    @db_session_context
    async def test_db_tx_decoder(self):
        example_data = (
            Web3()
            .eth.contract(abi=example_abi)
            .functions.buyDroid(4, 10)
            .build_transaction(
                get_empty_tx_params() | {"to": NULL_ADDRESS, "chainId": 1}
            )["data"]
        )

        decoder_service = DataDecoderService()
        await decoder_service.init()

        with self.assertRaises(CannotDecode):
            await decoder_service.decode_transaction(example_data)

        # Test `add_abi`
        await decoder_service.add_abi(example_abi)
        fn_name, arguments = await decoder_service.decode_transaction(example_data)
        self.assertEqual(fn_name, "buyDroid")
        self.assertEqual(arguments, {"droidId": "4", "numberOfDroids": "10"})
        source = AbiSource(name="local", url="")
        await source.create()
        # Test load a new DbTxDecoder
        abi = Abi(abi_json=example_abi, relevance=100, source_id=source.id)
        await abi.create()
        decoder_service = DataDecoderService()
        await decoder_service.init()
        fn_name, arguments = await decoder_service.decode_transaction(example_data)
        self.assertEqual(fn_name, "buyDroid")
        self.assertEqual(arguments, {"droidId": "4", "numberOfDroids": "10"})

        abi = Abi(abi_json=example_swapped_abi, relevance=100, source_id=source.id)
        await abi.create()
        contract = Contract(address=b"c", abi=abi, name="SwappedContract", chain_id=1)
        await contract.create()

        fn_name, arguments = await decoder_service.decode_transaction(
            example_data, address=Address(contract.address)
        )
        self.assertEqual(fn_name, "buyDroid")
        self.assertEqual(arguments, {"numberOfDroids": "4", "droidId": "10"})

    @db_session_context
    async def test_db_tx_decoder_multichain(self):
        example_data = (
            Web3()
            .eth.contract(abi=example_abi)
            .functions.buyDroid(4, 10)
            .build_transaction(
                get_empty_tx_params() | {"to": NULL_ADDRESS, "chainId": 1}
            )["data"]
        )

        source = AbiSource(name="local", url="")
        await source.create()

        # Both ABIs generate the same function selector, but with differently ordered parameter names, so
        # decoding will be different
        abi = Abi(abi_json=example_abi, relevance=1, source_id=source.id)
        await abi.create()

        abi_reversed = Abi(
            abi_json=example_swapped_abi, relevance=100, source_id=source.id
        )
        await abi_reversed.create()

        contract = Contract(address=b"a", abi=abi, name="ExampleContract", chain_id=1)
        await contract.create()
        contract_reversed = Contract(
            address=b"a", abi=abi_reversed, name="ExampleContractReversed", chain_id=2
        )
        await contract_reversed.create()

        decoder_service = DataDecoderService()
        await decoder_service.init()

        expected_arguments = {"droidId": "4", "numberOfDroids": "10"}
        expected_arguments_reversed = {"numberOfDroids": "4", "droidId": "10"}

        contract_address = Address(b"a")
        fn_name, arguments = await decoder_service.decode_transaction(
            example_data, address=contract_address, chain_id=1
        )
        accuracy = await decoder_service.get_decoding_accuracy(
            example_data, address=contract_address, chain_id=1
        )
        self.assertEqual(fn_name, "buyDroid")
        self.assertEqual(arguments, expected_arguments)
        self.assertEqual(accuracy, DecodingAccuracyEnum.FULL_MATCH)

        fn_name, arguments = await decoder_service.decode_transaction(
            example_data, address=Address(contract.address), chain_id=2
        )
        accuracy = await decoder_service.get_decoding_accuracy(
            example_data, address=contract_address, chain_id=2
        )
        self.assertEqual(fn_name, "buyDroid")
        self.assertEqual(arguments, expected_arguments_reversed)
        self.assertEqual(accuracy, DecodingAccuracyEnum.FULL_MATCH)

        # If chain_id is not matching, lower chain_id contract must be used
        fn_name, arguments = await decoder_service.decode_transaction(
            example_data, address=contract_address, chain_id=5
        )
        accuracy = await decoder_service.get_decoding_accuracy(
            example_data, address=contract_address, chain_id=5
        )
        self.assertEqual(fn_name, "buyDroid")
        self.assertEqual(arguments, expected_arguments)
        self.assertEqual(accuracy, DecodingAccuracyEnum.PARTIAL_MATCH)

        # If chain_id is not provided, lower chain_id contract must be used
        fn_name, arguments = await decoder_service.decode_transaction(
            example_data, address=contract_address, chain_id=None
        )
        accuracy = await decoder_service.get_decoding_accuracy(
            example_data, address=contract_address, chain_id=None
        )
        self.assertEqual(fn_name, "buyDroid")
        self.assertEqual(arguments, expected_arguments)
        self.assertEqual(accuracy, DecodingAccuracyEnum.PARTIAL_MATCH)

        # If no contract is matching but abi is on the database, it should be decoded using the more relevant ABI
        contract.address = b"b"
        await contract.update()
        contract_reversed.address = b"b"
        await contract_reversed.update()

        # Check caches are working even if contract was updated on DB
        fn_name, arguments = await decoder_service.decode_transaction(
            example_data, address=contract_address, chain_id=1
        )
        accuracy = await decoder_service.get_decoding_accuracy(
            example_data, address=contract_address, chain_id=1
        )
        self.assertEqual(fn_name, "buyDroid")
        self.assertEqual(arguments, expected_arguments)
        self.assertEqual(accuracy, DecodingAccuracyEnum.FULL_MATCH)

        # Init a new service to remove caches
        decoder_service = DataDecoderService()
        await decoder_service.init()

        fn_name, arguments = await decoder_service.decode_transaction(
            example_data, address=contract_address, chain_id=1
        )
        accuracy = await decoder_service.get_decoding_accuracy(
            example_data, address=contract_address, chain_id=1
        )
        self.assertEqual(fn_name, "buyDroid")
        self.assertEqual(arguments, expected_arguments_reversed)
        self.assertEqual(accuracy, DecodingAccuracyEnum.ONLY_FUNCTION_MATCH)

    @db_session_context
    async def test_contract_abi_cache_expires(self):
        """
        A contract ABI stored after the contract was decoded is used later.

        It is used once the cached lookup expires, without a new `DataDecoderService`.
        """
        example_data = (
            Web3()
            .eth.contract(abi=example_abi)
            .functions.buyDroid(4, 10)
            .build_transaction(
                get_empty_tx_params() | {"to": NULL_ADDRESS, "chainId": 1}
            )["data"]
        )
        source = AbiSource(name="local", url="")
        await source.create()
        await Abi(abi_json=example_abi, relevance=100, source_id=source.id).create()
        decoder_service = DataDecoderService()
        await decoder_service.init()
        contract_address = Address(b"a")

        async def decode_with_accuracy() -> tuple[dict[str, Any], DecodingAccuracyEnum]:
            _, arguments = await decoder_service.decode_transaction(
                example_data, address=contract_address, chain_id=1
            )
            accuracy = await decoder_service.get_decoding_accuracy(
                example_data, address=contract_address, chain_id=1
            )
            return arguments, accuracy

        expected_arguments = {"droidId": "4", "numberOfDroids": "10"}
        expected_arguments_swapped = {"numberOfDroids": "4", "droidId": "10"}

        # Decoded before the contract ABI exists, so "no ABI" is cached
        self.assertEqual(
            await decode_with_accuracy(),
            (expected_arguments, DecodingAccuracyEnum.ONLY_FUNCTION_MATCH),
        )

        swapped_abi = Abi(
            abi_json=example_swapped_abi, relevance=1, source_id=source.id
        )
        await swapped_abi.create()
        await Contract(
            address=contract_address, abi=swapped_abi, name="Swapped", chain_id=1
        ).create()

        # Inside the cache lifetime the database is not read again
        self.assertEqual(
            await decode_with_accuracy(),
            (expected_arguments, DecodingAccuracyEnum.ONLY_FUNCTION_MATCH),
        )

        # Move the event loop clock past the cache lifetime. async_lru expires
        # entries with `loop.call_later`, and those callbacks run after this task
        # in the next loop iteration, so yield twice
        loop = asyncio.get_running_loop()
        expired_at = loop.time() + settings.DECODER_CONTRACT_ABI_CACHE_SECONDS + 1
        with patch.object(loop, "time", return_value=expired_at):
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        self.assertEqual(
            await decode_with_accuracy(),
            (expected_arguments_swapped, DecodingAccuracyEnum.FULL_MATCH),
        )

    @patch.object(settings, "DECODER_ABI_RELOAD_SECONDS", 0)
    @db_session_context
    async def test_load_new_abis_clears_contract_abi_cache(self):
        """
        A contract ABI stored after the contract was decoded is used after a reload.

        This holds from the next ABI reload, even when the new ABI adds no selector to
        the decoder.
        """
        example_data = (
            Web3()
            .eth.contract(abi=example_abi)
            .functions.buyDroid(4, 10)
            .build_transaction(
                get_empty_tx_params() | {"to": NULL_ADDRESS, "chainId": 1}
            )["data"]
        )
        source = AbiSource(name="local", url="")
        await source.create()
        await Abi(abi_json=example_abi, relevance=100, source_id=source.id).create()
        decoder_service = DataDecoderService()
        await decoder_service.init()
        contract_address = Address(b"a")

        self.assertEqual(
            await decoder_service.get_decoding_accuracy(
                example_data, address=contract_address, chain_id=1
            ),
            DecodingAccuracyEnum.ONLY_FUNCTION_MATCH,
        )

        # Same selector as `example_abi`, so the reload adds nothing to the decoder
        swapped_abi = Abi(
            abi_json=example_swapped_abi, relevance=1, source_id=source.id
        )
        await swapped_abi.create()
        await Contract(
            address=contract_address, abi=swapped_abi, name="Swapped", chain_id=1
        ).create()
        self.assertEqual(await decoder_service.load_new_abis(), 0)

        _, arguments = await decoder_service.decode_transaction(
            example_data, address=contract_address, chain_id=1
        )
        self.assertEqual(arguments, {"numberOfDroids": "4", "droidId": "10"})
        self.assertEqual(
            await decoder_service.get_decoding_accuracy(
                example_data, address=contract_address, chain_id=1
            ),
            DecodingAccuracyEnum.FULL_MATCH,
        )

    async def test_get_decoding_accuracy_builds_selectors_without_session(self):
        """
        No connection is held while `get_decoding_accuracy` builds selectors.

        On a cache miss, `get_decoding_accuracy` closes its database scope before
        building the selectors of the contract ABI, as that work is CPU bound.
        """
        example_data = (
            Web3()
            .eth.contract(abi=example_abi)
            .functions.buyDroid(4, 10)
            .build_transaction(
                get_empty_tx_params() | {"to": NULL_ADDRESS, "chainId": 1}
            )["data"]
        )
        contract_address = Address(b"a")
        async with transactional_session_context():
            source = AbiSource(name="local", url="")
            await source.create()
            abi = Abi(abi_json=example_abi, relevance=100, source_id=source.id)
            await abi.create()
            await Contract(
                address=contract_address, abi=abi, name="Example", chain_id=1
            ).create()
        decoder_service = DataDecoderService()
        await decoder_service.init()

        generate_selectors = decoder_service._generate_selectors_with_abis_from_abi
        has_session_while_building_selectors: list[bool] = []

        async def generate_selectors_recording_session(
            abi: ABI,
        ) -> dict[bytes, Any]:
            has_session_while_building_selectors.append(has_database_session())
            return await generate_selectors(abi)

        with patch.object(
            decoder_service,
            "_generate_selectors_with_abis_from_abi",
            new=generate_selectors_recording_session,
        ):
            accuracy = await decoder_service.get_decoding_accuracy(
                example_data, address=contract_address, chain_id=1
            )

        self.assertEqual(accuracy, DecodingAccuracyEnum.FULL_MATCH)
        self.assertEqual(has_session_while_building_selectors, [False])

    # `buyDroid(4, 10)` decoded with `example_abi`, the ABI in the global selector
    # map, and with `example_swapped_abi`, the ABI of the contracts
    BUY_DROID_GLOBAL_ABI_ARGUMENTS: ClassVar[dict[str, str]] = {
        "droidId": "4",
        "numberOfDroids": "10",
    }
    BUY_DROID_CONTRACT_ABI_ARGUMENTS: ClassVar[dict[str, str]] = {
        "numberOfDroids": "4",
        "droidId": "10",
    }

    async def _create_decoder_with_swapped_abi_contracts(
        self, contracts_count: int
    ) -> tuple[DataDecoderService, list[Address]]:
        """
        Store the ABIs and the chain 1 contracts of the swapped ABI tests.

        The MultiSend ABI and `example_abi` go to the global selector map, and the
        contracts are linked to `example_swapped_abi`, which decodes the same
        `buyDroid` selector with the two argument names swapped.

        :param contracts_count: Number of contracts to store
        :return: Decoder service and the contract addresses
        """
        contract_addresses = [
            Address(contract_number.to_bytes(20, "big"))
            for contract_number in range(1, contracts_count + 1)
        ]
        async with transactional_session_context():
            source = AbiSource(name="local", url="")
            await source.create()
            for abi_json in (get_multi_send_contract(Web3()).abi, example_abi):
                await Abi(
                    abi_json=abi_json, relevance=100, source_id=source.id
                ).create()
            swapped_abi = Abi(
                abi_json=example_swapped_abi, relevance=50, source_id=source.id
            )
            await swapped_abi.create()
            for contract_address in contract_addresses:
                await Contract(
                    address=contract_address,
                    abi=swapped_abi,
                    name="SwappedContract",
                    chain_id=1,
                ).create()
        decoder_service = DataDecoderService()
        await decoder_service.init()
        return decoder_service, contract_addresses

    @staticmethod
    def _build_multisend_buy_droid_data(contract_addresses: list[Address]) -> HexBytes:
        """:return: MultiSend calldata with one `buyDroid(4, 10)` call per address"""
        buy_droid_data = HexBytes(
            Web3().eth.contract(abi=example_abi).encode_abi("buyDroid", [4, 10])
        )
        encoded_multisend_txs = b"".join(
            MultiSendTx(
                MultiSendOperation.CALL,
                fast_to_checksum_address(contract_address),
                0,
                buy_droid_data,
            ).encoded_data
            for contract_address in contract_addresses
        )
        return HexBytes(
            get_multi_send_contract(Web3()).encode_abi(
                "multiSend", [encoded_multisend_txs]
            )
        )

    @staticmethod
    def _get_multisend_inner_arguments(
        data_decoded: Any,
    ) -> list[dict[str, str]]:
        """
        Get the decoded arguments of the inner transactions of a decoded MultiSend.

        :return: For every inner transaction of a decoded MultiSend, its
            decoded arguments as `{name: value}`
        """
        return [
            {
                parameter["name"]: parameter["value"]
                for parameter in multisend_tx["data_decoded"]["parameters"]
            }
            for multisend_tx in data_decoded["parameters"][0]["value_decoded"]
        ]

    async def test_get_data_decoded_limits_contract_lookups(self):
        """
        One decode runs `DECODER_MAX_CONTRACT_LOOKUPS` contract lookups, one statement each.

        The remaining inner transactions are still decoded, from the global selector
        map, and one warning is logged.
        """
        (
            decoder,
            contract_addresses,
        ) = await self._create_decoder_with_swapped_abi_contracts(5)
        multisend_data = self._build_multisend_buy_droid_data(contract_addresses)

        with (
            patch.object(settings, "DECODER_MAX_CONTRACT_LOOKUPS", 3),
            DatabaseActivityRecorder() as database_activity,
            patch("app.services.data_decoder.logger.warning") as log_warning_mock,
        ):
            data_decoded = await decoder.get_data_decoded(multisend_data, chain_id=1)

        self.assertEqual(
            self._get_multisend_inner_arguments(data_decoded),
            [self.BUY_DROID_CONTRACT_ABI_ARGUMENTS] * 3
            + [self.BUY_DROID_GLOBAL_ABI_ARGUMENTS] * 2,
        )
        # Logged once, not for each of the 2 calls over the limit
        log_warning_mock.assert_called_once()
        self.assertIn("limit of %d contract lookups", log_warning_mock.call_args[0][0])
        self.assertEqual(database_activity.statements_per_checkout, [1] * 3)

    async def test_decode_transaction_limits_contract_lookups(self):
        """The limit of contract lookups also holds when the decode starts at `decode_transaction`."""
        (
            decoder,
            contract_addresses,
        ) = await self._create_decoder_with_swapped_abi_contracts(5)
        multisend_data = self._build_multisend_buy_droid_data(contract_addresses)

        with (
            patch.object(settings, "DECODER_MAX_CONTRACT_LOOKUPS", 3),
            DatabaseActivityRecorder() as database_activity,
        ):
            await decoder.decode_transaction(multisend_data, chain_id=1)

        self.assertEqual(database_activity.statements_per_checkout, [1] * 3)

    async def test_get_data_decoded_counts_a_repeated_address_once(self):
        """Inner transactions to an address already looked up use no contract lookups."""
        (
            decoder,
            contract_addresses,
        ) = await self._create_decoder_with_swapped_abi_contracts(2)
        multisend_data = self._build_multisend_buy_droid_data(contract_addresses * 3)

        with (
            patch.object(settings, "DECODER_MAX_CONTRACT_LOOKUPS", 2),
            DatabaseActivityRecorder() as database_activity,
        ):
            data_decoded = await decoder.get_data_decoded(multisend_data, chain_id=1)

        self.assertEqual(
            self._get_multisend_inner_arguments(data_decoded),
            [self.BUY_DROID_CONTRACT_ABI_ARGUMENTS] * 6,
        )
        self.assertEqual(database_activity.statements_per_checkout, [1] * 2)

    async def test_get_data_decoded_does_not_count_cached_contracts(self):
        """Contracts in the contract ABI cache do not use the contract lookups of the decode."""
        (
            decoder,
            contract_addresses,
        ) = await self._create_decoder_with_swapped_abi_contracts(5)
        await decoder.get_data_decoded(
            self._build_multisend_buy_droid_data(contract_addresses[:3]), chain_id=1
        )

        with (
            patch.object(settings, "DECODER_MAX_CONTRACT_LOOKUPS", 2),
            DatabaseActivityRecorder() as database_activity,
        ):
            data_decoded = await decoder.get_data_decoded(
                self._build_multisend_buy_droid_data(contract_addresses), chain_id=1
            )

        self.assertEqual(
            self._get_multisend_inner_arguments(data_decoded),
            [self.BUY_DROID_CONTRACT_ABI_ARGUMENTS] * 5,
        )
        self.assertEqual(database_activity.statements_per_checkout, [1] * 2)

    async def test_get_data_decoded_stops_contract_lookups_after_a_failure(self):
        """
        After a contract lookup fails, the decode does not try the database again.

        The rest of the decode uses the global selector map.
        """
        (
            decoder,
            contract_addresses,
        ) = await self._create_decoder_with_swapped_abi_contracts(4)
        multisend_data = self._build_multisend_buy_droid_data(contract_addresses)

        with patch.object(
            Contract,
            "get_abi_and_chain_id_by_contract_address",
            side_effect=OperationalError("SELECT", {}, Exception("connection refused")),
        ) as get_abi_and_chain_id_mock:
            data_decoded = await decoder.get_data_decoded(multisend_data, chain_id=1)

        self.assertEqual(
            self._get_multisend_inner_arguments(data_decoded),
            [self.BUY_DROID_GLOBAL_ABI_ARGUMENTS] * 4,
        )
        get_abi_and_chain_id_mock.assert_called_once()

    @patch.object(settings, "DECODER_MAX_CONTRACT_LOOKUPS", 2)
    async def test_get_data_decoded_contract_lookups_limit_is_per_decode(self):
        """
        Every decode has its own contract lookups.

        One is for the top level address, which is looked up first, and one for the
        first inner address.
        """
        (
            decoder,
            contract_addresses,
        ) = await self._create_decoder_with_swapped_abi_contracts(4)

        for multisend_address, inner_contract_addresses in (
            (Address(b"\xaa" * 20), contract_addresses[:2]),
            (Address(b"\xbb" * 20), contract_addresses[2:]),
        ):
            with DatabaseActivityRecorder() as database_activity:
                data_decoded = await decoder.get_data_decoded(
                    self._build_multisend_buy_droid_data(inner_contract_addresses),
                    address=multisend_address,
                    chain_id=1,
                )
            self.assertEqual(
                self._get_multisend_inner_arguments(data_decoded),
                [
                    self.BUY_DROID_CONTRACT_ABI_ARGUMENTS,
                    self.BUY_DROID_GLOBAL_ABI_ARGUMENTS,
                ],
            )
            self.assertEqual(database_activity.statements_per_checkout, [1] * 2)

    async def test_get_data_decoded_returns_the_connection_after_every_lookup(self):
        """
        Every contract lookup of a decode checks out a connection, runs one statement and returns it.

        So no database scope is open while the calldata is decoded.
        """
        (
            decoder,
            contract_addresses,
        ) = await self._create_decoder_with_swapped_abi_contracts(3)
        multisend_data = self._build_multisend_buy_droid_data(contract_addresses)

        decode_data = decoder._decode_data
        has_session_while_decoding: list[bool] = []

        async def decode_data_recording_session(
            *args: Any, **kwargs: Any
        ) -> tuple[str, list[tuple[str, str, Any]]]:
            has_session_while_decoding.append(has_database_session())
            return await decode_data(*args, **kwargs)

        with (
            patch.object(decoder, "_decode_data", new=decode_data_recording_session),
            DatabaseActivityRecorder() as database_activity,
        ):
            data_decoded = await decoder.get_data_decoded(multisend_data, chain_id=1)

        self.assertEqual(len(self._get_multisend_inner_arguments(data_decoded)), 3)
        # The MultiSend call and its 3 inner transactions
        self.assertEqual(has_session_while_decoding, [False] * 4)
        self.assertEqual(database_activity.statements_per_checkout, [1] * 3)

    @db_session_context
    async def test_decode_tuples(self):
        """Test tuple parameters are decoded as expected."""
        example_data = (
            Web3()
            .eth.contract(abi=tuple_abi)
            .functions.createWithContext(
                (fast_keccak_text("Sakamoto"), fast_keccak_text("Days"), b"48")
            )
            .build_transaction(
                get_empty_tx_params() | {"to": NULL_ADDRESS, "chainId": 1}
            )["data"]
        )

        source = AbiSource(name="local", url="")
        await source.create()
        contract_fallback_abi = Abi(
            abi_json=tuple_abi, relevance=100, source_id=source.id
        )
        await contract_fallback_abi.create()

        decoder_service = DataDecoderService()
        await decoder_service.init()
        fn_name, arguments = await decoder_service.decode_transaction(example_data)
        self.assertEqual(fn_name, "createWithContext")
        self.assertEqual(
            arguments,
            {
                "params": (
                    "0x3c03deed836a997bb67d3caa6aaf378dcc5bba915aecc2ec4c7c927d85166a19",
                    "0x319604e0f5da98581a5c25a5003b1a257b40012bc0012ff4e5350e11a280d610",
                    "0x3438",
                )
            },
        )

    @db_session_context
    async def test_decoding_degrades_when_the_database_is_unreachable(self):
        await self._store_safe_contract_abi()
        decoder_service = DataDecoderService()
        await decoder_service.init()

        with patch.object(
            Contract,
            "get_abi_and_chain_id_by_contract_address",
            side_effect=OperationalError("SELECT", {}, Exception("connection refused")),
        ):
            fn_name, _arguments = await decoder_service.decode_transaction(
                HexBytes(exec_transaction_data_mock), address=Address(b"a"), chain_id=1
            )
            accuracy = await decoder_service.get_decoding_accuracy(
                HexBytes(exec_transaction_data_mock), address=Address(b"a"), chain_id=1
            )

        # The selector map is in memory, so the function still decodes
        self.assertEqual(fn_name, "execTransaction")
        self.assertEqual(accuracy, DecodingAccuracyEnum.ONLY_FUNCTION_MATCH)

    @db_session_context
    async def test_load_new_abis_skipped_while_another_reload_holds_the_lock(self):
        decoder_service = DataDecoderService()
        await decoder_service.init()
        # Past the reload interval, so only the lock can stop it
        decoder_service._next_reload_at = 0

        await decoder_service.lock_load_new_abis.acquire()
        try:
            self.assertEqual(await decoder_service.load_new_abis(), 0)
        finally:
            decoder_service.lock_load_new_abis.release()

    @patch.object(settings, "DECODER_ABI_RELOAD_SECONDS", 0)
    @db_session_context
    async def test_load_new_abis(self):
        decoder_service = DataDecoderService()
        await decoder_service.init()

        # Service should not have any ABI loaded
        self.assertEqual(decoder_service.fn_selectors_with_abis, {})
        self.assertIsNone(decoder_service.last_abi_id)

        # Try to load new ABIs, none should be loaded
        self.assertEqual(await decoder_service.load_new_abis(), 0)
        self.assertEqual(decoder_service.fn_selectors_with_abis, {})
        self.assertIsNone(decoder_service.last_abi_id)

        # Store ABIs in the database and load them
        await self._store_safe_contract_abi()
        self.assertGreater(await decoder_service.load_new_abis(), 0)
        self.assertNotEqual(decoder_service.fn_selectors_with_abis, {})
        self.assertIsNotNone(decoder_service.last_abi_id)

        # No new ABIs to load
        # Store ABIs in the database and load them
        self.assertEqual(await decoder_service.load_new_abis(), 0)

        # Add a new ABI
        source = AbiSource(name="local", url="")
        await source.create()
        abi = Abi(abi_json=example_abi, relevance=1, source_id=source.id)
        await abi.create()
        len_previous_selectors = len(decoder_service.fn_selectors_with_abis)
        self.assertEqual(await decoder_service.load_new_abis(), 1)
        self.assertGreater(
            len(decoder_service.fn_selectors_with_abis), len_previous_selectors
        )
        self.assertEqual(decoder_service.last_abi_id, abi.id)

    @staticmethod
    async def _decoder_with_one_abi() -> tuple[DataDecoderService, AbiSource, Abi]:
        """
        Start a decoder with one ABI.

        :return: A started decoder holding one ABI, its source, and that ABI, so the
            reload cursor is set and the next reload takes the incremental path
        """
        decoder_service = DataDecoderService()
        await decoder_service.init()

        source = AbiSource(name="local", url="")
        await source.create()
        abi = Abi(abi_json=example_abi, relevance=1, source_id=source.id)
        await abi.create()
        assert await decoder_service.load_new_abis() == 1
        return decoder_service, source, abi

    @patch.object(settings, "DECODER_ABI_RELOAD_SECONDS", 0)
    @db_session_context
    async def test_load_new_abis_keeps_cursor_when_reload_fails(self):
        decoder_service, source, abi = await self._decoder_with_one_abi()
        self.assertEqual(decoder_service.last_abi_id, abi.id)

        first_new_abi = Abi(abi_json=comptroller_abi, relevance=1, source_id=source.id)
        await first_new_abi.create()
        second_new_abi = Abi(abi_json=ctoken_abi, relevance=1, source_id=source.id)
        await second_new_abi.create()

        # The connection drops after the first ABI was applied
        async def _drop_connection(last_id: int):
            yield comptroller_abi
            raise OperationalError("Connection lost", None, Exception())

        with patch.object(Abi, "get_abis_with_id_greater_than", _drop_connection):
            self.assertEqual(await decoder_service.load_new_abis(), 0)

        # The cursor stayed behind, so the next reload picks up the ABI that was missed
        self.assertEqual(decoder_service.last_abi_id, abi.id)
        self.assertEqual(await decoder_service.load_new_abis(), 1)
        self.assertEqual(decoder_service.last_abi_id, second_new_abi.id)
        self.assertIn(
            fast_keccak_text("mint(uint256)")[:4],
            decoder_service.fn_selectors_with_abis,
        )

    @patch.object(settings, "DECODER_ABI_RELOAD_SECONDS", 0)
    @db_session_context
    async def test_load_new_abis_skips_a_malformed_abi(self):
        decoder_service, source, _ = await self._decoder_with_one_abi()

        bad_abi = Abi(abi_json=malformed_abi, relevance=1, source_id=source.id)
        await bad_abi.create()
        good_abi = Abi(abi_json=comptroller_abi, relevance=1, source_id=source.id)
        await good_abi.create()

        # The malformed ABI is dropped and the rest of the reload goes through
        self.assertEqual(await decoder_service.load_new_abis(), 1)
        self.assertEqual(decoder_service.last_abi_id, good_abi.id)
        self.assertEqual(await decoder_service.load_new_abis(), 0)
