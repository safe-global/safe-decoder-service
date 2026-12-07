# SPDX-License-Identifier: FSL-1.1-MIT
from copy import copy
from unittest import mock
from unittest.mock import MagicMock

from eth_account import Account
from hexbytes import HexBytes
from redis.asyncio import Redis
from redis.exceptions import RedisError
from safe_eth.eth.clients import (
    AsyncBlockscoutClient,
    AsyncEtherscanClientV2,
    AsyncSourcifyClient,
    BlockscoutApiKeyError,
    BlockScoutConfigurationProblem,
    BlockscoutConnectionError,
    BlockscoutHttpError,
    BlockscoutRateLimitError,
    ContractMetadata,
    EtherscanClientConfigurationProblem,
    EtherscanClientException,
    EtherscanConnectionError,
    EtherscanDailyRateLimitError,
    EtherscanHttpError,
    EtherscanRateLimitError,
    EtherscanTemporaryError,
    SourcifyClientConfigurationProblem,
    SourcifyConnectionError,
    SourcifyHttpError,
    SourcifyRateLimitError,
)
from safe_eth.eth.constants import NULL_ADDRESS
from safe_eth.eth.utils import fast_to_checksum_address

from app.config import settings
from app.datasources.cache.redis import get_redis
from app.datasources.db.database import db_session, db_session_context
from app.datasources.db.models import Abi, AbiSource, Contract
from app.services.contract_metadata_service import (
    ContractMetadataService,
    ContractSource,
    EnhancedContractMetadata,
)

from ..datasources.db.async_db_test_case import AsyncDbTestCase
from ..mocks.contract_metadata_mocks import (
    blockscout_metadata_mock,
    etherscan_metadata_mock,
    etherscan_proxy_metadata_mock,
    sourcify_metadata_mock,
)


class TestContractMetadataService(AsyncDbTestCase):
    @db_session_context
    async def test_process_contract_metadata_partial_match_with_valid_abi(self):
        random_address = Account.create().address
        await AbiSource.get_or_create("Etherscan", "")

        # A partial match still carries a valid ABI — it must be stored.
        partial_metadata = ContractMetadata(
            name="Partial Contract",
            abi=[{"type": "function", "name": "transfer"}],
            partial_match=True,
        )
        contract_data = EnhancedContractMetadata(
            address=random_address,
            metadata=partial_metadata,
            source=ContractSource.ETHERSCAN,
            chain_id=1,
        )
        result = await ContractMetadataService.process_contract_metadata(contract_data)
        self.assertTrue(result)
        contract = await Contract.get_contract(
            address=HexBytes(random_address), chain_id=1
        )
        self.assertIsNotNone(contract.abi_id)
        self.assertEqual(contract.abi.abi_json, partial_metadata.abi)
        self.assertEqual(contract.fetch_retries, 0)

    @mock.patch.object(
        AsyncEtherscanClientV2, "async_get_contract_metadata", autospec=True
    )
    @mock.patch.object(
        AsyncBlockscoutClient, "async_get_contract_metadata", autospec=True
    )
    @mock.patch.object(
        AsyncSourcifyClient, "is_chain_supported", autospec=True, return_value=True
    )
    @mock.patch.object(
        AsyncSourcifyClient, "async_get_contract_metadata", autospec=True
    )
    async def test_get_contract_metadata(
        self,
        sourcify_get_contract_metadata_mock: MagicMock,
        sourcify_is_chain_supported: MagicMock,
        blockscout_get_contract_metadata_mock: MagicMock,
        etherscan_get_contract_metadata_mock: MagicMock,
    ):
        contract_metadata_service = ContractMetadataService("", "proapi_test")
        chain_id = 100
        etherscan_get_contract_metadata_mock.return_value = etherscan_metadata_mock
        sourcify_get_contract_metadata_mock.return_value = sourcify_metadata_mock
        blockscout_get_contract_metadata_mock.return_value = blockscout_metadata_mock

        random_address = Account.create().address
        contract_data = await contract_metadata_service.get_contract_metadata(
            random_address, chain_id
        )
        self.assertEqual(
            contract_data.metadata,
            etherscan_metadata_mock,
        )
        self.assertIsNotNone(contract_data.source)
        self.assertEqual(contract_data.source.value, "Etherscan")  # type: ignore

        etherscan_get_contract_metadata_mock.return_value = None
        contract_data = await contract_metadata_service.get_contract_metadata(
            random_address, chain_id
        )
        self.assertEqual(contract_data.address, random_address)
        self.assertEqual(
            contract_data.metadata,
            sourcify_metadata_mock,
        )
        self.assertIsNotNone(contract_data.source)
        self.assertEqual(contract_data.source.value, "Sourcify")  # type: ignore

        sourcify_get_contract_metadata_mock.side_effect = IOError
        contract_data = await contract_metadata_service.get_contract_metadata(
            random_address, chain_id
        )
        self.assertEqual(
            contract_data.metadata,
            blockscout_metadata_mock,
        )
        self.assertIsNotNone(contract_data.source)
        self.assertEqual(contract_data.source.value, "Blockscout")  # type: ignore

        blockscout_get_contract_metadata_mock.side_effect = IOError
        contract_data = await contract_metadata_service.get_contract_metadata(
            random_address, chain_id
        )
        self.assertIsNotNone(contract_data)
        self.assertIsNone(
            contract_data.metadata,
        )

    @mock.patch.object(
        AsyncEtherscanClientV2, "async_get_contract_metadata", autospec=True
    )
    @mock.patch.object(
        AsyncBlockscoutClient, "async_get_contract_metadata", autospec=True
    )
    @mock.patch.object(
        AsyncSourcifyClient, "is_chain_supported", autospec=True, return_value=True
    )
    @mock.patch.object(
        AsyncSourcifyClient, "async_get_contract_metadata", autospec=True
    )
    async def test_get_contract_metadata_etherscan_errors(
        self,
        sourcify_get_contract_metadata_mock: MagicMock,
        sourcify_is_chain_supported: MagicMock,
        blockscout_get_contract_metadata_mock: MagicMock,
        etherscan_get_contract_metadata_mock: MagicMock,
    ):
        contract_metadata_service = ContractMetadataService("", "proapi_test")
        chain_id = 100
        random_address = Account.create().address
        etherscan_errors = [
            EtherscanRateLimitError("Max calls per sec rate limit reached"),
            EtherscanDailyRateLimitError("Max daily rate limit reached"),
            EtherscanHttpError(502),
            EtherscanConnectionError("Error querying Etherscan"),
            EtherscanClientException("Invalid API Key"),
        ]
        for etherscan_error in etherscan_errors:
            with self.subTest(etherscan_error=etherscan_error):
                etherscan_get_contract_metadata_mock.side_effect = etherscan_error
                sourcify_get_contract_metadata_mock.side_effect = None
                sourcify_get_contract_metadata_mock.return_value = (
                    sourcify_metadata_mock
                )
                contract_data = await contract_metadata_service.get_contract_metadata(
                    random_address, chain_id
                )
                self.assertEqual(contract_data.metadata, sourcify_metadata_mock)
                self.assertEqual(contract_data.source, ContractSource.SOURCIFY)

                # Every client failing returns no metadata instead of raising
                sourcify_get_contract_metadata_mock.side_effect = IOError
                blockscout_get_contract_metadata_mock.side_effect = IOError
                contract_data = await contract_metadata_service.get_contract_metadata(
                    random_address, chain_id
                )
                self.assertIsNone(contract_data.metadata)
                self.assertIsNone(contract_data.source)
                blockscout_get_contract_metadata_mock.side_effect = None

    @mock.patch.object(
        AsyncEtherscanClientV2, "async_get_contract_metadata", autospec=True
    )
    @mock.patch.object(
        AsyncBlockscoutClient, "async_get_contract_metadata", autospec=True
    )
    @mock.patch.object(
        AsyncSourcifyClient, "is_chain_supported", autospec=True, return_value=True
    )
    @mock.patch.object(
        AsyncSourcifyClient, "async_get_contract_metadata", autospec=True
    )
    @mock.patch("app.services.contract_metadata_service.logger")
    async def test_get_contract_metadata_blockscout_errors(
        self,
        logger_mock: MagicMock,
        sourcify_get_contract_metadata_mock: MagicMock,
        sourcify_is_chain_supported: MagicMock,
        blockscout_get_contract_metadata_mock: MagicMock,
        etherscan_get_contract_metadata_mock: MagicMock,
    ):
        """
        Blockscout errors return no metadata and do not raise: it is the last client.

        Only an API key error is logged at error level.
        """
        contract_metadata_service = ContractMetadataService("", "proapi_test")
        chain_id = 100
        random_address = Account.create().address
        etherscan_get_contract_metadata_mock.return_value = None
        sourcify_get_contract_metadata_mock.return_value = None
        blockscout_errors = [
            BlockscoutRateLimitError("Rate limit reached, HTTP 429"),
            BlockscoutHttpError(403),
            BlockscoutConnectionError("Error connecting to Blockscout"),
        ]
        for blockscout_error in blockscout_errors:
            with self.subTest(blockscout_error=blockscout_error):
                blockscout_get_contract_metadata_mock.side_effect = blockscout_error
                contract_data = await contract_metadata_service.get_contract_metadata(
                    random_address, chain_id
                )
                self.assertIsNone(contract_data.metadata)
                self.assertIsNone(contract_data.source)
                logger_mock.error.assert_not_called()

        blockscout_get_contract_metadata_mock.side_effect = BlockscoutApiKeyError(
            "Blockscout API key rejected, HTTP 402"
        )
        contract_data = await contract_metadata_service.get_contract_metadata(
            random_address, chain_id
        )
        self.assertIsNone(contract_data.metadata)
        logger_mock.error.assert_called_once()
        self.assertIn("Blockscout API key", logger_mock.error.call_args.args[0])

    @mock.patch.object(
        AsyncEtherscanClientV2, "async_get_contract_metadata", autospec=True
    )
    @mock.patch.object(
        AsyncBlockscoutClient, "async_get_contract_metadata", autospec=True
    )
    @mock.patch.object(
        AsyncSourcifyClient, "is_chain_supported", autospec=True, return_value=True
    )
    @mock.patch.object(
        AsyncSourcifyClient, "async_get_contract_metadata", autospec=True
    )
    async def test_get_contract_metadata_reports_client_errors(
        self,
        sourcify_get_contract_metadata_mock: MagicMock,
        sourcify_is_chain_supported: MagicMock,
        blockscout_get_contract_metadata_mock: MagicMock,
        etherscan_get_contract_metadata_mock: MagicMock,
    ):
        """A download with no metadata is inconclusive if a client failed temporarily."""
        contract_metadata_service = ContractMetadataService("", "proapi_test")
        chain_id = 100
        random_address = Account.create().address
        client_mocks = {
            "etherscan": etherscan_get_contract_metadata_mock,
            "sourcify": sourcify_get_contract_metadata_mock,
            "blockscout": blockscout_get_contract_metadata_mock,
        }

        # Every client answers that it does not have the contract
        for client_mock in client_mocks.values():
            client_mock.return_value = None
        contract_data = await contract_metadata_service.get_contract_metadata(
            random_address, chain_id
        )
        self.assertIsNone(contract_data.metadata)
        self.assertFalse(contract_data.is_download_inconclusive)

        # One client fails, the other two do not have the contract
        temporary_client_errors = [
            ("etherscan", EtherscanRateLimitError("Max calls per sec rate limit")),
            ("etherscan", EtherscanTemporaryError("Query Timeout occured")),
            ("etherscan", EtherscanHttpError(503)),
            ("etherscan", EtherscanHttpError(408)),
            ("etherscan", EtherscanConnectionError("Error querying Etherscan")),
            ("sourcify", SourcifyRateLimitError("Sourcify rate limit reached")),
            ("sourcify", SourcifyHttpError(502)),
            ("sourcify", SourcifyConnectionError("Error connecting to Sourcify")),
            ("blockscout", BlockscoutHttpError(502)),
        ]
        for client_name, client_error in temporary_client_errors:
            with self.subTest(client_name=client_name, client_error=client_error):
                client_mocks[client_name].side_effect = client_error
                contract_data = await contract_metadata_service.get_contract_metadata(
                    random_address, chain_id
                )
                self.assertIsNone(contract_data.metadata)
                self.assertTrue(contract_data.is_download_inconclusive)
                client_mocks[client_name].side_effect = None

        # HTTP 4xx and API errors that are not a rate limit repeat on every
        # download, so they do not make it inconclusive
        permanent_client_errors = [
            ("etherscan", EtherscanClientException("Invalid API Key")),
            ("etherscan", EtherscanHttpError(403)),
            ("sourcify", SourcifyHttpError(400)),
            ("blockscout", BlockscoutApiKeyError("Blockscout API key rejected")),
            ("blockscout", BlockscoutHttpError(404)),
        ]
        for client_name, client_error in permanent_client_errors:
            with self.subTest(client_name=client_name, client_error=client_error):
                client_mocks[client_name].side_effect = client_error
                contract_data = await contract_metadata_service.get_contract_metadata(
                    random_address, chain_id
                )
                self.assertIsNone(contract_data.metadata)
                self.assertFalse(contract_data.is_download_inconclusive)
                client_mocks[client_name].side_effect = None

        # A client fails and a later one has the contract
        etherscan_get_contract_metadata_mock.side_effect = TimeoutError
        sourcify_get_contract_metadata_mock.return_value = sourcify_metadata_mock
        contract_data = await contract_metadata_service.get_contract_metadata(
            random_address, chain_id
        )
        self.assertEqual(contract_data.metadata, sourcify_metadata_mock)
        self.assertFalse(contract_data.is_download_inconclusive)

    def test_describe_client_error(self):
        """
        A client error is described by its class and message.

        A connection error is described by its class only, as its message holds the
        requested URL with the API key.
        """
        self.assertEqual(
            ContractMetadataService._describe_client_error(EtherscanHttpError(503)),
            "EtherscanHttpError: Error connecting to Etherscan, HTTP 503",
        )
        self.assertEqual(
            ContractMetadataService._describe_client_error(
                EtherscanClientException("Invalid API Key")
            ),
            "EtherscanClientException: Invalid API Key",
        )
        connection_errors = [
            EtherscanConnectionError(
                "Error querying https://explorer.test/v2/api?apikey=test-api-key"
            ),
            TimeoutError("test-api-key"),
        ]
        for connection_error in connection_errors:
            with self.subTest(connection_error=connection_error):
                client_error_description = (
                    ContractMetadataService._describe_client_error(connection_error)
                )
                self.assertEqual(
                    client_error_description, type(connection_error).__name__
                )
                self.assertNotIn("test-api-key", client_error_description)

    @mock.patch.object(
        AsyncEtherscanClientV2, "async_get_contract_metadata", autospec=True
    )
    @mock.patch.object(
        AsyncBlockscoutClient, "async_get_contract_metadata", autospec=True
    )
    @mock.patch.object(
        AsyncSourcifyClient, "async_get_contract_metadata", autospec=True
    )
    @mock.patch.object(
        AsyncSourcifyClient,
        "is_chain_supported",
        autospec=True,
        side_effect=OSError("Cannot get chains for SourcifyClient"),
    )
    async def test_get_contract_metadata_sourcify_client_cannot_be_built(
        self,
        sourcify_is_chain_supported: MagicMock,
        sourcify_get_contract_metadata_mock: MagicMock,
        blockscout_get_contract_metadata_mock: MagicMock,
        etherscan_get_contract_metadata_mock: MagicMock,
    ):
        """
        While the Sourcify client cannot be built, the other clients are still asked.

        A download without metadata is inconclusive. The build is not
        tried again on any chain until `SOURCIFY_BUILD_RETRY_SECONDS` are over,
        and a chain whose Sourcify client is already built keeps using it.
        """
        contract_metadata_service = ContractMetadataService("", "proapi_test")
        chain_id = 100
        other_chain_id = 1
        random_address = Account.create().address
        etherscan_get_contract_metadata_mock.return_value = None
        blockscout_get_contract_metadata_mock.return_value = None

        contract_data = await contract_metadata_service.get_contract_metadata(
            random_address, chain_id
        )
        self.assertIsNone(contract_data.metadata)
        self.assertTrue(contract_data.is_download_inconclusive)
        etherscan_get_contract_metadata_mock.assert_called_once()
        blockscout_get_contract_metadata_mock.assert_called_once()
        sourcify_is_chain_supported.assert_called_once()

        etherscan_get_contract_metadata_mock.return_value = etherscan_metadata_mock
        contract_data = await contract_metadata_service.get_contract_metadata(
            random_address, chain_id
        )
        self.assertEqual(contract_data.metadata, etherscan_metadata_mock)
        self.assertFalse(contract_data.is_download_inconclusive)

        # Sourcify is back, but its build is not tried before the retry time
        sourcify_is_chain_supported.side_effect = None
        sourcify_is_chain_supported.return_value = True
        etherscan_get_contract_metadata_mock.return_value = None
        sourcify_get_contract_metadata_mock.return_value = None
        contract_data = await contract_metadata_service.get_contract_metadata(
            random_address, chain_id
        )
        self.assertIsNone(contract_data.metadata)
        self.assertTrue(contract_data.is_download_inconclusive)
        sourcify_get_contract_metadata_mock.assert_not_called()

        # The build is not tried on another chain either
        contract_data = await contract_metadata_service.get_contract_metadata(
            random_address, other_chain_id
        )
        self.assertTrue(contract_data.is_download_inconclusive)
        sourcify_is_chain_supported.assert_called_once()
        sourcify_get_contract_metadata_mock.assert_not_called()

        # The retry time is over and no client has the contract
        contract_metadata_service._sourcify_build_retry_at = 0.0
        contract_data = await contract_metadata_service.get_contract_metadata(
            random_address, chain_id
        )
        self.assertIsNone(contract_data.metadata)
        self.assertFalse(contract_data.is_download_inconclusive)
        sourcify_get_contract_metadata_mock.assert_called_once()

        # The build fails on another chain, and the chain whose Sourcify client
        # is already built keeps using it
        sourcify_is_chain_supported.side_effect = OSError(
            "Cannot get chains for SourcifyClient"
        )
        contract_data = await contract_metadata_service.get_contract_metadata(
            random_address, other_chain_id
        )
        self.assertTrue(contract_data.is_download_inconclusive)
        contract_data = await contract_metadata_service.get_contract_metadata(
            random_address, chain_id
        )
        self.assertFalse(contract_data.is_download_inconclusive)
        self.assertEqual(sourcify_get_contract_metadata_mock.call_count, 2)

    async def test_get_blockscout_client_without_api_key(self):
        """
        Without an API key, Blockscout is only available on a public instance.

        For example, it is not available for Gnosis (only served by the PRO API), but
        it is for Celo.
        """
        service_without_blockscout_key = ContractMetadataService("", "")
        self.assertIsNone(service_without_blockscout_key._get_blockscout_client(100))
        celo_blockscout_client = service_without_blockscout_key._get_blockscout_client(
            42220
        )
        assert isinstance(celo_blockscout_client, AsyncBlockscoutClient)
        await celo_blockscout_client.async_session.close()

    async def test_get_blockscout_client_with_api_key(self):
        """With an API key, Blockscout is available for PRO API only networks (Gnosis)."""
        service_with_blockscout_key = ContractMetadataService("", "proapi_test")
        gnosis_blockscout_client = service_with_blockscout_key._get_blockscout_client(
            100
        )
        assert isinstance(gnosis_blockscout_client, AsyncBlockscoutClient)
        await gnosis_blockscout_client.async_session.close()

    @mock.patch.object(
        AsyncEtherscanClientV2, "async_get_contract_metadata", autospec=True
    )
    async def test_multichain_contract_metadata(
        self,
        etherscan_get_contract_metadata_mock: MagicMock,
    ):
        etherscan_get_contract_metadata_mock.return_value = etherscan_metadata_mock
        contract_metadata_service = ContractMetadataService("", "")
        contract_address = fast_to_checksum_address(
            "0xd9Db270c1B5E3Bd161E8c8503c55cEABeE709552"
        )
        metadata_mainnet = await contract_metadata_service.get_contract_metadata(
            fast_to_checksum_address(contract_address), 1
        )
        self.assertIsNotNone(metadata_mainnet)
        metadata_gnosis_chain = await contract_metadata_service.get_contract_metadata(
            contract_address, 100
        )
        self.assertIsNotNone(metadata_gnosis_chain)
        self.assertEqual(metadata_gnosis_chain.metadata, metadata_mainnet.metadata)
        self.assertEqual(metadata_mainnet.chain_id, 1)
        self.assertEqual(metadata_gnosis_chain.chain_id, 100)

    @mock.patch.object(AsyncBlockscoutClient, "__init__", return_value=None)
    @mock.patch.object(AsyncSourcifyClient, "__init__", return_value=None)
    @mock.patch.object(AsyncEtherscanClientV2, "__init__", return_value=None)
    async def test_enabled_clients(
        self,
        mock_etherscan_client: MagicMock,
        mock_sourcify_client: MagicMock,
        mock_blockscout_client: MagicMock,
    ):
        chain_id = 100
        contract_metadata_service = ContractMetadataService("", "")
        enabled_clients = contract_metadata_service.enabled_clients(chain_id)
        self.assertEqual(len(enabled_clients), 3)
        self.assertIsInstance(enabled_clients[0], AsyncEtherscanClientV2)
        self.assertIsInstance(enabled_clients[1], AsyncSourcifyClient)
        self.assertIsInstance(enabled_clients[2], AsyncBlockscoutClient)
        contract_metadata_service._get_etherscan_client.cache_clear()
        mock_etherscan_client.side_effect = EtherscanClientConfigurationProblem
        enabled_clients = contract_metadata_service.enabled_clients(chain_id)
        self.assertEqual(len(enabled_clients), 2)
        self.assertIsInstance(enabled_clients[0], AsyncSourcifyClient)
        self.assertIsInstance(enabled_clients[1], AsyncBlockscoutClient)
        contract_metadata_service._get_sourcify_client.cache_clear()
        mock_sourcify_client.side_effect = SourcifyClientConfigurationProblem
        enabled_clients = contract_metadata_service.enabled_clients(chain_id)
        self.assertEqual(len(enabled_clients), 1)
        self.assertIsInstance(enabled_clients[0], AsyncBlockscoutClient)
        contract_metadata_service._get_blockscout_client.cache_clear()
        mock_blockscout_client.side_effect = BlockScoutConfigurationProblem
        enabled_clients = contract_metadata_service.enabled_clients(chain_id)
        self.assertEqual(len(enabled_clients), 0)

    @db_session_context
    async def test_process_contract_metadata(self):
        # New contract and abi
        random_address = Account.create().address
        await AbiSource.get_or_create("Etherscan", "")
        contract_data = EnhancedContractMetadata(
            address=random_address,
            metadata=etherscan_metadata_mock,
            source=ContractSource.ETHERSCAN,
            chain_id=1,
        )
        await ContractMetadataService.process_contract_metadata(contract_data)
        contract = await Contract.get_contract(
            address=HexBytes(random_address), chain_id=1
        )
        self.assertIsNotNone(contract)
        self.assertEqual(HexBytes(contract.address), HexBytes(random_address))
        self.assertEqual(contract.name, etherscan_metadata_mock.name)
        self.assertIsNone(contract.implementation)
        self.assertEqual(contract.abi.abi_json, etherscan_metadata_mock.abi)
        self.assertEqual(contract.chain_id, 1)
        self.assertEqual(contract.fetch_retries, 0)

        # New proxy contract
        proxy_contract_data = EnhancedContractMetadata(
            address=random_address,
            metadata=etherscan_proxy_metadata_mock,
            source=ContractSource.ETHERSCAN,
            chain_id=1,
        )
        await ContractMetadataService.process_contract_metadata(proxy_contract_data)
        proxy_contract = await Contract.get_contract(
            address=HexBytes(random_address), chain_id=1
        )
        self.assertIsNotNone(proxy_contract)
        self.assertEqual(
            proxy_contract.implementation,
            HexBytes("0x43506849d7c04f9138d1a2050bbf3a0c054402dd"),
        )

        # Same contract shouldn't be updated without abi
        contract_data.metadata = None
        await ContractMetadataService.process_contract_metadata(contract_data)
        contract = await Contract.get_contract(
            address=HexBytes(random_address), chain_id=1
        )
        self.assertEqual(contract.abi.abi_json, etherscan_metadata_mock.abi)
        # Should increment fetch_retries when abi was not downloaded
        contract_data.address = Account.create().address
        await ContractMetadataService.process_contract_metadata(contract_data)
        contract = await Contract.get_contract(
            address=HexBytes(contract_data.address), chain_id=1
        )
        self.assertIsNone(contract.abi_id)
        self.assertEqual(contract.fetch_retries, 1)
        await ContractMetadataService.process_contract_metadata(contract_data)
        contract = await Contract.get_contract(
            address=HexBytes(contract_data.address), chain_id=1
        )
        self.assertIsNone(contract.abi_id)
        self.assertEqual(contract.fetch_retries, 2)

        await AbiSource.get_or_create("Blockscout", "")
        contract_data.metadata = blockscout_metadata_mock
        contract_data.source = ContractSource.BLOCKSCOUT
        await ContractMetadataService.process_contract_metadata(contract_data)
        new_contract = await Contract.get_contract(
            address=HexBytes(contract_data.address), chain_id=1
        )
        # Refresh was necessary to reuse the same session
        await db_session.refresh(new_contract)
        self.assertEqual(new_contract.abi.abi_json, blockscout_metadata_mock.abi)

    @db_session_context
    async def test_should_attempt_download(self):
        random_address = fast_to_checksum_address(Account.create().address)
        contract = await Contract(
            address=HexBytes(random_address), chain_id=1, fetch_retries=91
        ).create()
        # Retries do not matter, only the ABI and the skip time
        self.assertTrue(
            await ContractMetadataService.should_attempt_download(random_address, 1)
        )

        # Should be false if contract has abi_id
        source, _ = await AbiSource.get_or_create("Etherscan", "")
        abi = Abi(
            abi_json=etherscan_metadata_mock.abi,
            relevance=10,
            source_id=source.id,
        )
        await abi.create()
        contract.abi_id = abi.id
        await contract.update()
        self.assertFalse(
            await ContractMetadataService.should_attempt_download(random_address, 1)
        )
        # Should be cached and don't reach the database
        with mock.patch.object(Contract, "get_contract") as mocked_get_contract:
            self.assertFalse(
                await ContractMetadataService.should_attempt_download(random_address, 1)
            )
            mocked_get_contract.assert_not_called()

        await Contract(address=HexBytes(random_address), chain_id=100).create()
        self.assertTrue(
            await ContractMetadataService.should_attempt_download(random_address, 100)
        )

    @db_session_context
    async def test_process_contract_metadata_inconclusive_download(self):
        """
        An inconclusive download creates the contract.

        It does not change `fetch_retries` unless it is counted, a download that no
        client has adds one.
        """
        contract_address = fast_to_checksum_address(Account.create().address)
        chain_id = 1
        inconclusive_contract_data = EnhancedContractMetadata(
            address=contract_address,
            metadata=None,
            source=None,
            chain_id=chain_id,
            is_download_inconclusive=True,
        )
        is_abi_stored = await ContractMetadataService.process_contract_metadata(
            inconclusive_contract_data
        )
        self.assertFalse(is_abi_stored)
        contract = await Contract.get_contract(
            address=HexBytes(contract_address), chain_id=chain_id
        )
        self.assertIsNone(contract.abi_id)
        self.assertEqual(contract.fetch_retries, 0)

        not_found_contract_data = EnhancedContractMetadata(
            address=contract_address, metadata=None, source=None, chain_id=chain_id
        )
        await ContractMetadataService.process_contract_metadata(not_found_contract_data)
        await db_session.refresh(contract)
        self.assertEqual(contract.fetch_retries, 1)

        await ContractMetadataService.process_contract_metadata(
            inconclusive_contract_data
        )
        await db_session.refresh(contract)
        self.assertEqual(contract.fetch_retries, 1)

        await ContractMetadataService.process_contract_metadata(
            inconclusive_contract_data, is_inconclusive_download_counted=True
        )
        await db_session.refresh(contract)
        self.assertEqual(contract.fetch_retries, 2)

    async def test_download_reservation(self):
        """
        Only one reservation of a contract and chain is given at a time.

        A contract reserved on one chain is free on another one, and a context
        that was not given the reservation does not release it.
        """
        redis = get_redis()
        chain_id = 1
        contract_address = fast_to_checksum_address(Account.create().address)
        cache_key = ContractMetadataService._get_download_reservation_cache_key(
            contract_address, chain_id
        )
        # A contract whose process died is free again before its next download
        self.assertLess(
            ContractMetadataService.DOWNLOAD_RESERVATION_SECONDS,
            ContractMetadataService.RETRY_SOON_SKIP_SECONDS,
        )

        async with ContractMetadataService.download_reservation(
            contract_address, chain_id
        ) as is_download_allowed:
            self.assertTrue(is_download_allowed)

            async with ContractMetadataService.download_reservation(
                contract_address, chain_id
            ) as is_second_download_allowed:
                self.assertFalse(is_second_download_allowed)
            self.assertTrue(await redis.exists(cache_key))

            async with ContractMetadataService.download_reservation(
                contract_address, 100
            ) as is_other_chain_download_allowed:
                self.assertTrue(is_other_chain_download_allowed)

            async with ContractMetadataService.download_reservation(
                fast_to_checksum_address(Account.create().address), chain_id
            ) as is_other_contract_download_allowed:
                self.assertTrue(is_other_contract_download_allowed)

            reservation_ttl_seconds = await redis.ttl(cache_key)
            self.assertGreater(
                reservation_ttl_seconds,
                ContractMetadataService.DOWNLOAD_RESERVATION_SECONDS - 60,
            )
            self.assertLessEqual(
                reservation_ttl_seconds,
                ContractMetadataService.DOWNLOAD_RESERVATION_SECONDS,
            )

        self.assertFalse(await redis.exists(cache_key))

    async def test_download_reservation_is_released_on_error(self):
        """A download that raises releases the contract for the next task."""
        redis = get_redis()
        chain_id = 1
        contract_address = fast_to_checksum_address(Account.create().address)
        cache_key = ContractMetadataService._get_download_reservation_cache_key(
            contract_address, chain_id
        )

        with self.assertRaises(ValueError):
            async with ContractMetadataService.download_reservation(
                contract_address, chain_id
            ) as is_download_allowed:
                self.assertTrue(is_download_allowed)
                raise ValueError

        self.assertFalse(await redis.exists(cache_key))
        async with ContractMetadataService.download_reservation(
            contract_address, chain_id
        ) as is_next_download_allowed:
            self.assertTrue(is_next_download_allowed)

    async def test_download_reservation_with_redis_error(self):
        """A download still runs when the contract cannot be reserved."""
        chain_id = 1
        contract_address = fast_to_checksum_address(Account.create().address)

        with (
            mock.patch.object(Redis, "set", side_effect=RedisError),
            mock.patch.object(Redis, "delete", autospec=True) as redis_delete_mock,
        ):
            async with ContractMetadataService.download_reservation(
                contract_address, chain_id
            ) as is_download_allowed:
                self.assertTrue(is_download_allowed)
            # Nothing was reserved, so nothing is released
            redis_delete_mock.assert_not_called()

    async def test_skip_failed_download(self):
        """
        A failed download is skipped by `should_attempt_download` on its chain only.

        It is skipped for a short time if it was inconclusive, for longer if no client
        has the contract.
        """
        redis = get_redis()
        chain_id = 1
        skip_seconds_by_inconclusive = {
            True: ContractMetadataService.RETRY_SOON_SKIP_SECONDS,
            False: ContractMetadataService.NOT_FOUND_SKIP_SECONDS,
        }
        self.assertLess(
            skip_seconds_by_inconclusive[True], skip_seconds_by_inconclusive[False]
        )
        for (
            is_download_inconclusive,
            skip_seconds,
        ) in skip_seconds_by_inconclusive.items():
            with self.subTest(is_download_inconclusive=is_download_inconclusive):
                contract_address = fast_to_checksum_address(Account.create().address)
                skip_cache_key = ContractMetadataService._get_download_skip_cache_key(
                    contract_address, chain_id
                )
                self.assertTrue(
                    await ContractMetadataService.should_attempt_download(
                        contract_address, chain_id
                    )
                )
                await ContractMetadataService.skip_failed_download(
                    EnhancedContractMetadata(
                        address=contract_address,
                        metadata=None,
                        source=None,
                        chain_id=chain_id,
                        is_download_inconclusive=is_download_inconclusive,
                    )
                )
                self.assertFalse(
                    await ContractMetadataService.should_attempt_download(
                        contract_address, chain_id
                    )
                )
                self.assertTrue(
                    await ContractMetadataService.should_attempt_download(
                        contract_address, 100
                    )
                )
                skip_ttl_seconds = await redis.ttl(skip_cache_key)
                self.assertGreater(skip_ttl_seconds, skip_seconds - 60)
                self.assertLessEqual(skip_ttl_seconds, skip_seconds)

                # Skip time is over
                await redis.delete(skip_cache_key)
                self.assertTrue(
                    await ContractMetadataService.should_attempt_download(
                        contract_address, chain_id
                    )
                )

    async def test_skip_failed_download_consecutive_retry_soon_skips(self):
        """
        A download that keeps failing gets the short skip time a few times in a row.

        The download fails in a way that can work soon, and the limit is
        `MAX_CONSECUTIVE_RETRY_SOON_SKIPS`. After
        that, an inconclusive download gets `INCONCLUSIVE_RETRY_LATER_SKIP_SECONDS`
        each time, and metadata that could not be stored gets
        `NOT_FOUND_SKIP_SECONDS` and starts the count again. A download that no
        client has starts the count again too.
        """
        redis = get_redis()
        chain_id = 1
        retry_soon_skip_seconds = ContractMetadataService.RETRY_SOON_SKIP_SECONDS
        retry_soon_contract_data_by_description = {
            "inconclusive": EnhancedContractMetadata(
                address=fast_to_checksum_address(Account.create().address),
                metadata=None,
                source=None,
                chain_id=chain_id,
                is_download_inconclusive=True,
            ),
            "metadata not stored": EnhancedContractMetadata(
                address=fast_to_checksum_address(Account.create().address),
                metadata=etherscan_metadata_mock,
                source=None,
                chain_id=chain_id,
            ),
        }
        for (
            description,
            retry_soon_contract_data,
        ) in retry_soon_contract_data_by_description.items():
            with self.subTest(description=description):
                contract_address = retry_soon_contract_data.address
                skip_cache_key = ContractMetadataService._get_download_skip_cache_key(
                    contract_address, chain_id
                )
                retry_soon_skips_cache_key = (
                    ContractMetadataService._get_retry_soon_skips_cache_key(
                        contract_address, chain_id
                    )
                )
                not_found_contract_data = EnhancedContractMetadata(
                    address=contract_address,
                    metadata=None,
                    source=None,
                    chain_id=chain_id,
                )

                async def assert_skip_seconds_after_download(
                    contract_data: EnhancedContractMetadata,
                    expected_skip_seconds: int,
                    skip_cache_key: str = skip_cache_key,
                ) -> None:
                    # The skip time of the previous download is over
                    await redis.delete(skip_cache_key)
                    await ContractMetadataService.skip_failed_download(contract_data)
                    skip_ttl_seconds = await redis.ttl(skip_cache_key)
                    self.assertLessEqual(skip_ttl_seconds, expected_skip_seconds)
                    self.assertGreater(skip_ttl_seconds, expected_skip_seconds - 60)

                for _ in range(
                    ContractMetadataService.MAX_CONSECUTIVE_RETRY_SOON_SKIPS
                ):
                    await assert_skip_seconds_after_download(
                        retry_soon_contract_data, retry_soon_skip_seconds
                    )

                if retry_soon_contract_data.is_download_inconclusive:
                    # The count does not start again while downloads stay
                    # inconclusive
                    for _ in range(2):
                        await assert_skip_seconds_after_download(
                            retry_soon_contract_data,
                            ContractMetadataService.INCONCLUSIVE_RETRY_LATER_SKIP_SECONDS,
                        )
                else:
                    await assert_skip_seconds_after_download(
                        retry_soon_contract_data,
                        ContractMetadataService.NOT_FOUND_SKIP_SECONDS,
                    )
                    await assert_skip_seconds_after_download(
                        retry_soon_contract_data, retry_soon_skip_seconds
                    )

                # A task that ran at the same time as the last one does not count
                # again
                consecutive_retry_soon_skips = await redis.get(
                    retry_soon_skips_cache_key
                )
                await ContractMetadataService.skip_failed_download(
                    retry_soon_contract_data
                )
                self.assertEqual(
                    await redis.get(retry_soon_skips_cache_key),
                    consecutive_retry_soon_skips,
                )

                # A download that no client has starts the count again
                await assert_skip_seconds_after_download(
                    not_found_contract_data,
                    ContractMetadataService.NOT_FOUND_SKIP_SECONDS,
                )
                for _ in range(
                    ContractMetadataService.MAX_CONSECUTIVE_RETRY_SOON_SKIPS
                ):
                    await assert_skip_seconds_after_download(
                        retry_soon_contract_data, retry_soon_skip_seconds
                    )

    @db_session_context
    async def test_skip_failed_download_no_retries_left(self):
        """
        A contract with too many `fetch_retries` gets `NO_RETRIES_LEFT_SKIP_SECONDS`.

        Too many means more than `CONTRACT_MAX_DOWNLOAD_RETRIES`, and the download
        result does not matter. One with `CONTRACT_MAX_DOWNLOAD_RETRIES` still gets the
        usual skip time.
        """
        redis = get_redis()
        chain_id = 1
        # Download result and its skip time while the contract has retries left
        contract_data_and_usual_skip_seconds_by_description = {
            "inconclusive": (
                EnhancedContractMetadata(
                    address=fast_to_checksum_address(Account.create().address),
                    metadata=None,
                    source=None,
                    chain_id=chain_id,
                    is_download_inconclusive=True,
                ),
                ContractMetadataService.RETRY_SOON_SKIP_SECONDS,
            ),
            "not found": (
                EnhancedContractMetadata(
                    address=fast_to_checksum_address(Account.create().address),
                    metadata=None,
                    source=None,
                    chain_id=chain_id,
                ),
                ContractMetadataService.NOT_FOUND_SKIP_SECONDS,
            ),
            "metadata not stored": (
                EnhancedContractMetadata(
                    address=fast_to_checksum_address(Account.create().address),
                    metadata=etherscan_metadata_mock,
                    source=None,
                    chain_id=chain_id,
                ),
                ContractMetadataService.RETRY_SOON_SKIP_SECONDS,
            ),
        }
        for description, (
            contract_data,
            usual_skip_seconds,
        ) in contract_data_and_usual_skip_seconds_by_description.items():
            with self.subTest(description=description):
                contract = await Contract(
                    address=HexBytes(contract_data.address),
                    chain_id=chain_id,
                    fetch_retries=settings.CONTRACT_MAX_DOWNLOAD_RETRIES,
                ).create()
                skip_cache_key = ContractMetadataService._get_download_skip_cache_key(
                    contract_data.address, chain_id
                )
                retry_soon_skips_cache_key = (
                    ContractMetadataService._get_retry_soon_skips_cache_key(
                        contract_data.address, chain_id
                    )
                )

                await ContractMetadataService.skip_failed_download(contract_data)
                skip_ttl_seconds = await redis.ttl(skip_cache_key)
                self.assertLessEqual(skip_ttl_seconds, usual_skip_seconds)
                self.assertGreater(skip_ttl_seconds, usual_skip_seconds - 60)

                contract.fetch_retries += 1
                await contract.update()
                await redis.delete(skip_cache_key)
                await ContractMetadataService.skip_failed_download(contract_data)
                skip_ttl_seconds = await redis.ttl(skip_cache_key)
                self.assertLessEqual(
                    skip_ttl_seconds,
                    ContractMetadataService.NO_RETRIES_LEFT_SKIP_SECONDS,
                )
                self.assertGreater(
                    skip_ttl_seconds,
                    ContractMetadataService.NO_RETRIES_LEFT_SKIP_SECONDS - 60,
                )
                self.assertFalse(await redis.exists(retry_soon_skips_cache_key))

    def test_get_proxy_implementation_address(self):
        random_address = Account.create().address
        proxy_contract_data = EnhancedContractMetadata(
            address=random_address,
            metadata=etherscan_proxy_metadata_mock,
            source=ContractSource.ETHERSCAN,
            chain_id=1,
        )
        proxy_implementation_address = (
            ContractMetadataService.get_proxy_implementation_address(
                proxy_contract_data
            )
        )
        self.assertEqual(
            proxy_implementation_address, "0x43506849D7C04F9138D1A2050bbF3A0c054402dd"
        )

        contract_data = EnhancedContractMetadata(
            address=random_address,
            metadata=etherscan_metadata_mock,
            source=ContractSource.ETHERSCAN,
            chain_id=1,
        )
        self.assertIsNone(
            ContractMetadataService.get_proxy_implementation_address(contract_data)
        )

        # NULL_ADDRESS implementation should be treated as no implementation
        null_impl_contract_data = EnhancedContractMetadata(
            address=random_address,
            metadata=copy(etherscan_proxy_metadata_mock),
            source=ContractSource.ETHERSCAN,
            chain_id=1,
        )
        assert null_impl_contract_data.metadata is not None
        null_impl_contract_data.metadata.implementation = str(NULL_ADDRESS)
        self.assertIsNone(
            ContractMetadataService.get_proxy_implementation_address(
                null_impl_contract_data
            )
        )

    @db_session_context
    async def test_process_metadata_should_update_contracts(self):
        contract_address = Account.create().address
        chain_id = 1
        await AbiSource(name="Etherscan", url="").create()
        contract_metadata = EnhancedContractMetadata(
            address=contract_address,
            metadata=copy(etherscan_proxy_metadata_mock),  # Avoid race condition
            source=ContractSource.ETHERSCAN,
            chain_id=1,
        )
        result = await ContractMetadataService.process_contract_metadata(
            contract_metadata
        )
        self.assertTrue(result)
        contract = await Contract.get_contract(
            address=HexBytes(contract_address), chain_id=chain_id
        )
        self.assertEqual(
            fast_to_checksum_address(contract.address), contract_metadata.address
        )
        self.assertEqual(
            fast_to_checksum_address(contract.implementation),
            contract_metadata.metadata.implementation,  # type: ignore
        )
        # Process metadata should update the db contract information
        implementation_address = fast_to_checksum_address(Account.create().address)
        contract_metadata.metadata.implementation = implementation_address  # type: ignore
        result = await ContractMetadataService.process_contract_metadata(
            contract_metadata
        )
        self.assertTrue(result)
        contract = await Contract.get_contract(
            address=HexBytes(contract_address), chain_id=chain_id
        )
        self.assertEqual(
            fast_to_checksum_address(contract.address), contract_metadata.address
        )
        self.assertEqual(
            fast_to_checksum_address(contract.implementation), implementation_address
        )
