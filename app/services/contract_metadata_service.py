# SPDX-License-Identifier: FSL-1.1-MIT
import enum
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import cache
from http import HTTPStatus

from eth_typing import ChecksumAddress
from hexbytes import HexBytes
from redis.exceptions import RedisError
from safe_eth.eth import EthereumNetwork
from safe_eth.eth.clients import (
    AsyncBlockscoutClient,
    AsyncSourcifyClient,
    BlockscoutApiKeyError,
    BlockscoutClientException,
    BlockScoutConfigurationProblem,
    BlockscoutHttpError,
    BlockscoutRateLimitError,
    ContractMetadata,
    EtherscanClientConfigurationProblem,
    EtherscanClientException,
    EtherscanHttpError,
    EtherscanRateLimitError,
    EtherscanTemporaryError,
    SourcifyClientConfigurationProblem,
    SourcifyClientException,
    SourcifyHttpError,
    SourcifyRateLimitError,
)
from safe_eth.eth.clients.etherscan_client_v2 import AsyncEtherscanClientV2
from safe_eth.eth.constants import NULL_ADDRESS
from safe_eth.eth.utils import fast_to_checksum_address

from app.config import settings
from app.datasources.cache.redis import get_redis
from app.datasources.db.database import transactional_session_context
from app.datasources.db.models import Abi, AbiSource, Contract

logger = logging.getLogger(__name__)


class ContractSource(enum.Enum):
    ETHERSCAN = "Etherscan"
    SOURCIFY = "Sourcify"
    BLOCKSCOUT = "Blockscout"

    @classmethod
    def from_client(
        cls,
        client: AsyncEtherscanClientV2 | AsyncSourcifyClient | AsyncBlockscoutClient,
    ) -> ContractSource:
        mapping = {
            AsyncEtherscanClientV2: cls.ETHERSCAN,
            AsyncSourcifyClient: cls.SOURCIFY,
            AsyncBlockscoutClient: cls.BLOCKSCOUT,
        }
        client_type = type(client)
        try:
            return mapping[client_type]
        except KeyError:
            raise ValueError(f"Client not supported: {client_type.__name__}") from None


@dataclass
class EnhancedContractMetadata:
    address: ChecksumAddress
    metadata: ContractMetadata | None
    source: ContractSource | None
    chain_id: int
    # No client returned metadata and at least one of them had a temporary failure,
    # so the contract can still be verified in a client that did not answer
    is_download_inconclusive: bool = False


@cache
def get_contract_metadata_service():
    return ContractMetadataService(
        settings.ETHERSCAN_API_KEY, settings.BLOCKSCOUT_API_KEY
    )


class ContractMetadataService:
    # Building the Sourcify client loads its list of chains with a blocking request
    SOURCIFY_BUILD_RETRY_SECONDS = 5 * 60

    def __init__(self, etherscan_api_key: str, blockscout_api_key: str):
        self.etherscan_api_key = etherscan_api_key
        self.blockscout_api_key = blockscout_api_key
        # The list of chains is the same for every chain, so a failed load stops
        # the build on every chain that has no client yet
        self._sourcify_build_retry_at = 0.0
        self._chain_ids_with_built_clients: set[int] = set()

    @cache  # noqa: B019
    def _get_etherscan_client(self, chain_id: int) -> AsyncEtherscanClientV2 | None:
        try:
            return AsyncEtherscanClientV2(
                EthereumNetwork(chain_id),
                api_key=self.etherscan_api_key,
                max_requests=settings.ETHERSCAN_MAX_REQUESTS,
            )
        except EtherscanClientConfigurationProblem:
            logger.warning(
                "Etherscan client is not available for current network %s",
                EthereumNetwork(chain_id),
            )
            return None

    @cache  # noqa: B019
    def _get_blockscout_client(self, chain_id: int) -> AsyncBlockscoutClient | None:
        try:
            return AsyncBlockscoutClient(
                EthereumNetwork(chain_id),
                max_requests=settings.BLOCKSCOUT_MAX_REQUESTS,
                api_key=self.blockscout_api_key,
            )
        except BlockScoutConfigurationProblem as exc:
            logger.warning(
                "Blockscout client is not available for current network %s: %s",
                EthereumNetwork(chain_id),
                exc,
            )
            return None

    @cache  # noqa: B019
    def _get_sourcify_client(self, chain_id: int) -> AsyncSourcifyClient | None:
        try:
            return AsyncSourcifyClient(
                EthereumNetwork(chain_id), max_requests=settings.SOURCIFY_MAX_REQUESTS
            )
        except SourcifyClientConfigurationProblem:
            logger.warning(
                "Sourcify client is not available for current network %s",
                EthereumNetwork(chain_id),
            )
            return None

    def enabled_clients(
        self, chain_id: int
    ) -> list[AsyncEtherscanClientV2 | AsyncBlockscoutClient | AsyncSourcifyClient]:
        """
        Get the enabled clients for `chain_id`.

        :param chain_id:
        :return: List of available clients for the provided `chain_id`.
            First Etherscan, second Sourcify, third Blockscout.
        """
        clients = (
            self._get_etherscan_client(chain_id),
            self._get_sourcify_client(chain_id),
            self._get_blockscout_client(chain_id),
        )
        return [client for client in clients if client]

    def _get_download_clients(
        self, chain_id: int
    ) -> tuple[
        list[AsyncEtherscanClientV2 | AsyncBlockscoutClient | AsyncSourcifyClient],
        bool,
    ]:
        """
        Get the clients to download a contract on `chain_id`.

        :param chain_id:
        :return: Clients to download a contract on `chain_id`, and `True` if
            Sourcify is not among them because its build failed now, or failed on
            any chain less than `SOURCIFY_BUILD_RETRY_SECONDS` ago. Sourcify is not
            asked, so it is a temporary failure of Sourcify
        """
        if (
            chain_id in self._chain_ids_with_built_clients
            or time.monotonic() >= self._sourcify_build_retry_at
        ):
            try:
                enabled_clients = self.enabled_clients(chain_id)
                self._chain_ids_with_built_clients.add(chain_id)
                return enabled_clients, False
            except OSError as exc:
                logger.warning(
                    "Cannot build the Sourcify client for network=%s: %r",
                    EthereumNetwork(chain_id),
                    exc,
                )
                self._sourcify_build_retry_at = (
                    time.monotonic() + self.SOURCIFY_BUILD_RETRY_SECONDS
                )

        clients = (
            self._get_etherscan_client(chain_id),
            self._get_blockscout_client(chain_id),
        )
        return [client for client in clients if client], True

    @staticmethod
    def _describe_client_error(client_error: Exception) -> str:
        """
        Describe a client error for the logs.

        :param client_error: Error raised by a client while getting the metadata
        :return: Error class and message. The message of a connection error holds
            the requested URL, which carries the Etherscan API key, so only its
            class is returned
        """
        if isinstance(client_error, OSError):
            return type(client_error).__name__
        return f"{type(client_error).__name__}: {client_error}"

    @staticmethod
    def _log_client_error(
        client: AsyncEtherscanClientV2 | AsyncBlockscoutClient | AsyncSourcifyClient,
        contract_address: ChecksumAddress,
        chain_id: int,
        client_error: Exception,
        is_temporary_client_failure: bool,
    ) -> None:
        # Other errors repeat on every download of the chain, like a key that is
        # not valid for it
        logger.log(
            logging.INFO if is_temporary_client_failure else logging.DEBUG,
            "Cannot get metadata for contract=%s on network=%s using client=%s, "
            "temporary=%s: %s",
            contract_address,
            EthereumNetwork(chain_id),
            client.__class__.__name__,
            is_temporary_client_failure,
            ContractMetadataService._describe_client_error(client_error),
        )

    @staticmethod
    def _is_temporary_client_failure(client_error: Exception) -> bool:
        """
        Check if a client error is a temporary failure.

        :param client_error: Error raised by a client while getting the metadata
        :return: `True` for a rate limit, a HTTP 5xx, 408 or 425, or a connection
            error. Any other error (other HTTP 4xx, rejected API key, chain not in
            the plan) repeats on every download, so the client counts as one that
            does not have the contract
        """
        if isinstance(
            client_error, EtherscanHttpError | BlockscoutHttpError | SourcifyHttpError
        ):
            return client_error.status_code >= 500 or client_error.status_code in (
                HTTPStatus.REQUEST_TIMEOUT,
                HTTPStatus.TOO_EARLY,
            )
        return isinstance(
            client_error,
            OSError
            | EtherscanRateLimitError
            | EtherscanTemporaryError
            | BlockscoutRateLimitError
            | SourcifyRateLimitError,
        )

    async def get_contract_metadata(
        self, contract_address: ChecksumAddress, chain_id: int
    ) -> EnhancedContractMetadata:
        """
        Get contract metadata from every enabled client.

        :param contract_address: Contract address
        :param chain_id:
        :return: Contract metadata of the first client that has it. Without a
            match, `metadata` is `None` and `is_download_inconclusive` tells if a
            client had a temporary failure (rate limit, HTTP 5xx, 408 or 425, or
            connection error)
        """
        enabled_clients, has_temporary_client_failure = self._get_download_clients(
            chain_id
        )
        for client in enabled_clients:
            try:
                contract_metadata = await client.async_get_contract_metadata(
                    contract_address
                )
                if contract_metadata:
                    return EnhancedContractMetadata(
                        address=contract_address,
                        metadata=contract_metadata,
                        source=ContractSource.from_client(client),
                        chain_id=chain_id,
                    )

            except BlockscoutApiKeyError as exc:
                logger.error(
                    "Blockscout API key error for contract=%s on network=%s: %r",
                    contract_address,
                    EthereumNetwork(chain_id),
                    exc,
                )
            except (
                OSError,
                EtherscanClientException,
                BlockscoutClientException,
                SourcifyClientException,
            ) as exc:
                is_temporary_client_failure = self._is_temporary_client_failure(exc)
                has_temporary_client_failure |= is_temporary_client_failure
                self._log_client_error(
                    client,
                    contract_address,
                    chain_id,
                    exc,
                    is_temporary_client_failure,
                )

        return EnhancedContractMetadata(
            address=contract_address,
            metadata=None,
            source=None,
            chain_id=chain_id,
            is_download_inconclusive=has_temporary_client_failure,
        )

    @staticmethod
    async def process_contract_metadata(
        contract_metadata: EnhancedContractMetadata,
        is_inconclusive_download_counted: bool = False,
    ) -> bool:
        """
        Store ABI and contract if exists.

        A contract that no client has gets one more `fetch_retries`, an inconclusive
        download keeps them.

        :param contract_metadata:
        :param is_inconclusive_download_counted: `True` to add one `fetch_retries`
            for an inconclusive download too
        :return: `True` if the ABI was stored
        """
        async with transactional_session_context():
            contract, _ = await Contract.get_or_create(
                address=HexBytes(contract_metadata.address),
                chain_id=contract_metadata.chain_id,
            )

            if contract_metadata.metadata:
                if not contract_metadata.source:
                    logger.error(
                        "Cannot store ABI for %s: metadata present but source is missing",
                        contract_metadata.address,
                    )
                    contract.fetch_retries += 1
                    await contract.update()
                    return False

                source = await AbiSource.get_abi_source(
                    name=contract_metadata.source.value
                )
                if source is None:
                    logger.error(
                        "Abi source %s does not exist", contract_metadata.source.value
                    )
                    contract.fetch_retries += 1
                    await contract.update()
                    return False

                if not contract_metadata.metadata.abi:
                    logger.error(
                        "Cannot store ABI for %s: ABI is empty or null",
                        contract_metadata.address,
                    )
                    contract.fetch_retries += 1
                    await contract.update()
                    return False

                abi, _ = await Abi.get_or_create_abi(
                    abi_json=contract_metadata.metadata.abi,
                    source_id=source.id,
                )
                contract.abi_id = abi.id
                contract.name = contract_metadata.metadata.name
                if (
                    contract_metadata.metadata.implementation
                    and contract_metadata.metadata.implementation != NULL_ADDRESS
                ):
                    contract.implementation = HexBytes(
                        contract_metadata.metadata.implementation
                    )

            is_failed_download_counted = not contract_metadata.metadata and (
                is_inconclusive_download_counted
                or not contract_metadata.is_download_inconclusive
            )
            if is_failed_download_counted:
                contract.fetch_retries += 1
            await contract.update()
            return bool(contract_metadata.metadata)

    @staticmethod
    def get_proxy_implementation_address(
        contract_metadata: EnhancedContractMetadata,
    ) -> ChecksumAddress | None:
        if (
            contract_metadata.metadata
            and contract_metadata.metadata.implementation
            and contract_metadata.metadata.implementation != NULL_ADDRESS
        ):
            return fast_to_checksum_address(contract_metadata.metadata.implementation)
        return None

    CONTRACT_WITH_ABI_SKIP_SECONDS = 24 * 60 * 60
    # Explorers stay rate limited or down for minutes
    RETRY_SOON_SKIP_SECONDS = 10 * 60
    # A contract can be verified long after it was first seen
    NOT_FOUND_SKIP_SECONDS = 7 * 24 * 60 * 60
    # An explorer that does not recover must not cost a download every
    # `RETRY_SOON_SKIP_SECONDS` for each contract
    MAX_CONSECUTIVE_RETRY_SOON_SKIPS = 3
    # Same interval as the midnight task
    INCONCLUSIVE_RETRY_LATER_SKIP_SECONDS = 24 * 60 * 60
    # The midnight task does not download a contract that used all its
    # `fetch_retries`, so it is downloaded only from events
    NO_RETRIES_LEFT_SKIP_SECONDS = 30 * 24 * 60 * 60
    # The midnight task runs daily, and its downloads are the ones that hit the
    # explorer rate limits the most
    INCONCLUSIVE_COUNT_INTERVAL_SECONDS = 7 * 24 * 60 * 60
    # Longer than a download that waits for a free connection, and shorter
    # than the shortest skip time
    DOWNLOAD_RESERVATION_SECONDS = 5 * 60

    @staticmethod
    def _get_download_skip_cache_key(
        contract_address: ChecksumAddress, chain_id: int
    ) -> str:
        return f"skip_contract_download:{contract_address}:{chain_id}"

    @staticmethod
    def _get_retry_soon_skips_cache_key(
        contract_address: ChecksumAddress, chain_id: int
    ) -> str:
        return f"contract_download_retry_soon_skips:{contract_address}:{chain_id}"

    @staticmethod
    def _get_download_reservation_cache_key(
        contract_address: ChecksumAddress, chain_id: int
    ) -> str:
        return f"lock:contract_download:{contract_address}:{chain_id}"

    @staticmethod
    @asynccontextmanager
    async def download_reservation(
        contract_address: ChecksumAddress, chain_id: int
    ) -> AsyncIterator[bool]:
        """
        Reserve a contract while its metadata is downloaded.

        The reservation is released on exit, and expires after
        `DOWNLOAD_RESERVATION_SECONDS` when the process dies before that.

        :param contract_address:
        :param chain_id:
        :return: `False` while another download of the same contract and chain
            runs, `True` otherwise. A Redis error also yields `True`, so a
            download is never lost because the reservation could not be taken
        """
        redis = get_redis()
        cache_key = ContractMetadataService._get_download_reservation_cache_key(
            contract_address, chain_id
        )
        try:
            has_reservation = bool(
                await redis.set(
                    cache_key,
                    1,
                    ex=ContractMetadataService.DOWNLOAD_RESERVATION_SECONDS,
                    nx=True,
                )
            )
            is_download_allowed = has_reservation
        except RedisError:
            logger.warning("Cannot reserve the contract download", exc_info=True)
            has_reservation = False
            is_download_allowed = True

        try:
            yield is_download_allowed
        finally:
            if has_reservation:
                try:
                    await redis.delete(cache_key)
                except RedisError:
                    # The reservation expires with its own time
                    logger.warning(
                        "Cannot release the contract download reservation",
                        exc_info=True,
                    )

    @staticmethod
    def _get_inconclusive_counted_cache_key(
        contract_address: ChecksumAddress, chain_id: int
    ) -> str:
        return f"contract_inconclusive_download_counted:{contract_address}:{chain_id}"

    @staticmethod
    async def should_count_inconclusive_download(
        contract_address: ChecksumAddress, chain_id: int
    ) -> bool:
        """
        Check if an inconclusive download of the contract adds one `fetch_retries`.

        :param contract_address:
        :param chain_id:
        :return: `True` at most once every `INCONCLUSIVE_COUNT_INTERVAL_SECONDS`
            for the contract
        """
        redis = get_redis()
        return bool(
            await redis.set(
                ContractMetadataService._get_inconclusive_counted_cache_key(
                    contract_address, chain_id
                ),
                1,
                ex=ContractMetadataService.INCONCLUSIVE_COUNT_INTERVAL_SECONDS,
                nx=True,
            )
        )

    @staticmethod
    async def skip_failed_download(contract_metadata: EnhancedContractMetadata) -> None:
        """
        Make `should_attempt_download` skip a contract whose download stored no ABI.

        The skip time is `RETRY_SOON_SKIP_SECONDS` if the download was inconclusive
        or a client returned metadata that could not be stored, up to
        `MAX_CONSECUTIVE_RETRY_SOON_SKIPS` times in a row. After that it is
        `INCONCLUSIVE_RETRY_LATER_SKIP_SECONDS` for each inconclusive download, until
        a download from an event gets another skip time (downloads of the cron
        tasks do not change the count), and `NOT_FOUND_SKIP_SECONDS` for metadata
        that could not be stored. It is also `NOT_FOUND_SKIP_SECONDS` if no client
        has the contract. A contract with more `fetch_retries` than
        `CONTRACT_MAX_DOWNLOAD_RETRIES` gets `NO_RETRIES_LEFT_SKIP_SECONDS` whatever
        the result.

        :param contract_metadata: result of the download
        """
        async with transactional_session_context():
            contract = await Contract.get_contract(
                address=HexBytes(contract_metadata.address),
                chain_id=contract_metadata.chain_id,
            )

        redis = get_redis()
        skip_cache_key = ContractMetadataService._get_download_skip_cache_key(
            contract_metadata.address, contract_metadata.chain_id
        )
        retry_soon_skips_cache_key = (
            ContractMetadataService._get_retry_soon_skips_cache_key(
                contract_metadata.address, contract_metadata.chain_id
            )
        )
        has_no_retries_left = bool(
            contract and contract.fetch_retries > settings.CONTRACT_MAX_DOWNLOAD_RETRIES
        )
        if has_no_retries_left:
            await redis.delete(retry_soon_skips_cache_key)
            await redis.set(
                skip_cache_key,
                1,
                ex=ContractMetadataService.NO_RETRIES_LEFT_SKIP_SECONDS,
            )
            return

        is_retry_soon = bool(
            contract_metadata.is_download_inconclusive or contract_metadata.metadata
        )
        if is_retry_soon:
            # Tasks for the same contract that ran at the same time share one skip
            # time, and only the first one counts it
            is_new_skip = await redis.set(
                skip_cache_key,
                1,
                ex=ContractMetadataService.RETRY_SOON_SKIP_SECONDS,
                nx=True,
            )
            if not is_new_skip:
                return
            async with redis.pipeline(transaction=True) as redis_pipeline:
                redis_pipeline.incr(retry_soon_skips_cache_key)
                redis_pipeline.expire(
                    retry_soon_skips_cache_key,
                    ContractMetadataService.NOT_FOUND_SKIP_SECONDS,
                )
                consecutive_retry_soon_skips, _ = await redis_pipeline.execute()
            if (
                consecutive_retry_soon_skips
                <= ContractMetadataService.MAX_CONSECUTIVE_RETRY_SOON_SKIPS
            ):
                return
            if contract_metadata.is_download_inconclusive:
                await redis.set(
                    skip_cache_key,
                    1,
                    ex=ContractMetadataService.INCONCLUSIVE_RETRY_LATER_SKIP_SECONDS,
                )
                return

        await redis.delete(retry_soon_skips_cache_key)
        await redis.set(
            skip_cache_key, 1, ex=ContractMetadataService.NOT_FOUND_SKIP_SECONDS
        )

    @staticmethod
    async def should_attempt_download(
        contract_address: ChecksumAddress, chain_id: int
    ) -> bool:
        """
        Check if the contract metadata should be downloaded.

        :param contract_address:
        :param chain_id:
        :return: `False` if the contract has an ABI or if `skip_failed_download`
            was called for it and its skip time is not over, `True` otherwise
        """
        redis = get_redis()
        cache_key = ContractMetadataService._get_download_skip_cache_key(
            contract_address, chain_id
        )
        if await redis.exists(cache_key):
            return False

        async with transactional_session_context():
            contract = await Contract.get_contract(
                address=HexBytes(contract_address), chain_id=chain_id
            )

        if contract and contract.abi_id:
            await redis.set(
                cache_key, 1, ex=ContractMetadataService.CONTRACT_WITH_ABI_SKIP_SECONDS
            )
            return False

        return True
