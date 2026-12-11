# SPDX-License-Identifier: FSL-1.1-MIT
import asyncio
from unittest import mock
from unittest.mock import MagicMock

from eth_account import Account
from hexbytes import HexBytes
from redis.exceptions import RedisError
from safe_eth.eth import EthereumNetwork
from safe_eth.eth.clients import AsyncEtherscanClientV2, EtherscanRateLimitError
from safe_eth.eth.utils import fast_to_checksum_address
from sqlalchemy.exc import SQLAlchemyError
from taskiq.receiver import Receiver

from app.config import settings
from app.datasources.db.database import (
    db_session,
    db_session_context,
    transactional_session_context,
)
from app.datasources.db.models import AbiSource, Contract
from app.services.safe_contracts_service import SafeContractsService
from app.workers.tasks import (
    broker,
    build_broker,
    create_safe_contracts_task_for_new_chains,
    get_contract_metadata_task,
    get_missing_contract_metadata_task,
    task_to_test,
    update_proxies_task,
)

from ...datasources.cache.redis import get_contract_cache_key, get_redis
from ...services.contract_metadata_service import (
    ContractMetadataService,
    ContractSource,
    EnhancedContractMetadata,
)
from ..datasources.db.async_db_test_case import AsyncDbTestCase
from ..mocks.contract_metadata_mocks import (
    etherscan_metadata_mock,
    etherscan_proxy_metadata_mock,
)


async def wait_tasks_execution(timeout: float = 10.0) -> None:
    redis = get_redis()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        groups = await redis.xinfo_groups("taskiq")
        if not groups or (groups[0]["lag"] == 0 and groups[0]["pending"] == 0):
            return
        await asyncio.sleep(0.05)
    raise TimeoutError("Tasks did not drain within the timeout")


class TestTasks(AsyncDbTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        # Flush Redis before startup so the consumer group it declares is not wiped
        await get_redis().flushall()
        # Rebind the broker connection pool to this test's event loop
        broker.connection_pool = build_broker().connection_pool
        await broker.startup()

    async def asyncTearDown(self):
        await super().asyncTearDown()
        await broker.shutdown()
        await get_redis().flushall()

    async def test_task_in_redis_queue(self):
        redis = get_redis()
        self.assertEqual(await redis.xlen("taskiq"), 0)

        await task_to_test.kiq("Task in Redis Queue")

        self.assertEqual(await redis.xlen("taskiq"), 1)
        groups = await redis.xinfo_groups("taskiq")
        self.assertEqual(groups[0]["lag"], 1)

        finish_event = asyncio.Event()
        worker = asyncio.create_task(
            Receiver(broker, run_startup=False, max_async_tasks=10).listen(finish_event)
        )
        await wait_tasks_execution()
        finish_event.set()
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass

        groups = await redis.xinfo_groups("taskiq")
        self.assertEqual(groups[0]["lag"], 0)
        self.assertEqual(groups[0]["pending"], 0)
        # Acknowledged entries must be deleted, XACK alone leaves them in the stream
        self.assertEqual(await redis.xlen("taskiq"), 0)


class TestCronTasks(AsyncDbTestCase):
    async def test_update_proxies_task(self):
        proxy_address = HexBytes(Account.create().address)
        async with transactional_session_context():
            await Contract(
                address=proxy_address,
                name="Proxy",
                chain_id=1,
                implementation=HexBytes(Account.create().address),
            ).create()
            await Contract(
                address=HexBytes(Account.create().address),
                name="Not a proxy",
                chain_id=1,
            ).create()

        with mock.patch.object(
            get_contract_metadata_task, "kiq", new_callable=mock.AsyncMock
        ) as kiq_mock:
            await update_proxies_task()

        kiq_mock.assert_awaited_once_with(
            address=proxy_address.to_0x_hex(), chain_id=1, skip_attempt_download=True
        )

    async def test_get_missing_contract_metadata_task(self):
        contract_address = HexBytes(Account.create().address)
        async with transactional_session_context():
            await Contract(
                address=contract_address, name="Without ABI", chain_id=1
            ).create()

        with mock.patch.object(
            get_contract_metadata_task, "kiq", new_callable=mock.AsyncMock
        ) as kiq_mock:
            await get_missing_contract_metadata_task()

        kiq_mock.assert_awaited_once_with(
            address=contract_address.to_0x_hex(),
            chain_id=1,
            skip_attempt_download=True,
        )

    @mock.patch.object(ContractMetadataService, "enabled_clients", return_value=[])
    @mock.patch.object(ContractMetadataService, "skip_failed_download")
    async def test_get_contract_metadata_task_with_redis_error(
        self, skip_failed_download_mock: MagicMock, mock_enabled_clients: MagicMock
    ):
        """
        The task does not fail when the skip time of a failed download cannot be stored.

        So the failed download is counted only once.
        """
        chain_id = 1
        for skip_error in (RedisError, SQLAlchemyError, ConnectionRefusedError):
            with self.subTest(skip_error=skip_error):
                contract_address = Account.create().address
                skip_failed_download_mock.reset_mock()
                skip_failed_download_mock.side_effect = skip_error

                await get_contract_metadata_task(
                    address=contract_address, chain_id=chain_id
                )

                skip_failed_download_mock.assert_awaited_once()
                async with transactional_session_context():
                    contract = await Contract.get_contract(
                        HexBytes(contract_address), chain_id
                    )
                    self.assertEqual(contract.fetch_retries, 1)

    @mock.patch("app.datasources.cache.redis.get_contract_cache_redis")
    @mock.patch.object(ContractMetadataService, "get_contract_metadata")
    async def test_get_contract_metadata_task_with_cache_invalidation_error(
        self,
        get_contract_metadata_mock: MagicMock,
        get_contract_cache_redis_mock: MagicMock,
    ):
        """The proxy implementation is enqueued even if cache invalidation fails."""
        contract_address = fast_to_checksum_address(Account.create().address)
        chain_id = 1
        async with transactional_session_context():
            await AbiSource(name="Etherscan", url="").create()
        get_contract_metadata_mock.return_value = EnhancedContractMetadata(
            address=contract_address,
            metadata=etherscan_proxy_metadata_mock,
            source=ContractSource.ETHERSCAN,
            chain_id=chain_id,
        )
        contract_cache_unlink_mock = mock.AsyncMock(side_effect=RedisError)
        get_contract_cache_redis_mock.return_value.unlink = contract_cache_unlink_mock

        with mock.patch.object(
            get_contract_metadata_task, "kiq", new_callable=mock.AsyncMock
        ) as kiq_mock:
            await get_contract_metadata_task(
                address=contract_address, chain_id=chain_id
            )

        contract_cache_unlink_mock.assert_awaited_once_with(
            get_contract_cache_key(contract_address, chain_id)
        )
        kiq_mock.assert_awaited_once_with(
            address=etherscan_proxy_metadata_mock.implementation, chain_id=chain_id
        )

    @mock.patch.object(ContractMetadataService, "get_contract_metadata")
    async def test_get_contract_metadata_task_counts_inconclusive_cron_download(
        self, get_contract_metadata_mock: MagicMock
    ):
        """
        An inconclusive download adds one `fetch_retries` only from the cron tasks.

        It adds one when the task skips the download check, as the cron tasks do, at
        most once every `INCONCLUSIVE_COUNT_INTERVAL_SECONDS`. It does not when it
        comes from an event.
        """
        contract_address = fast_to_checksum_address(Account.create().address)
        chain_id = 1
        get_contract_metadata_mock.return_value = EnhancedContractMetadata(
            address=contract_address,
            metadata=None,
            source=None,
            chain_id=chain_id,
            is_download_inconclusive=True,
        )

        async def assert_fetch_retries(expected_fetch_retries: int) -> None:
            async with transactional_session_context():
                contract = await Contract.get_contract(
                    HexBytes(contract_address), chain_id
                )
                self.assertEqual(contract.fetch_retries, expected_fetch_retries)

        await get_contract_metadata_task(address=contract_address, chain_id=chain_id)
        await assert_fetch_retries(0)

        await get_contract_metadata_task(
            address=contract_address, chain_id=chain_id, skip_attempt_download=True
        )
        await assert_fetch_retries(1)

        # The next nights of the same interval do not count
        await get_contract_metadata_task(
            address=contract_address, chain_id=chain_id, skip_attempt_download=True
        )
        await assert_fetch_retries(1)

        # The interval is over
        await get_redis().delete(
            ContractMetadataService._get_inconclusive_counted_cache_key(
                contract_address, chain_id
            )
        )
        await get_contract_metadata_task(
            address=contract_address, chain_id=chain_id, skip_attempt_download=True
        )
        await assert_fetch_retries(2)

        # Without Redis the download is counted, so the retry limit still holds
        with mock.patch.object(
            ContractMetadataService,
            "should_count_inconclusive_download",
            side_effect=RedisError,
        ):
            await get_contract_metadata_task(
                address=contract_address, chain_id=chain_id, skip_attempt_download=True
            )
        await assert_fetch_retries(3)


class TestAsyncTasks(AsyncDbTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await get_redis().flushall()
        # Rebind the broker connection pool to this test's event loop
        broker.connection_pool = build_broker().connection_pool
        await broker.startup()
        # Consume and run tasks in-process so the patched mocks apply while they execute
        self._finish_event = asyncio.Event()
        self._worker = asyncio.create_task(
            Receiver(broker, run_startup=False, max_async_tasks=10).listen(
                self._finish_event
            )
        )

    async def asyncTearDown(self):
        await super().asyncTearDown()
        # Stop the in-process task consumer
        self._finish_event.set()
        self._worker.cancel()
        try:
            await self._worker
        except asyncio.CancelledError:
            pass
        await broker.shutdown()
        await get_redis().flushall()

    @mock.patch.object(ContractMetadataService, "enabled_clients")
    @mock.patch.object(
        AsyncEtherscanClientV2, "async_get_contract_metadata", autospec=True
    )
    @db_session_context
    async def test_get_contract_metadata_task(
        self,
        etherscan_get_contract_metadata_mock: MagicMock,
        mock_enabled_clients: MagicMock,
    ):
        contract_address = fast_to_checksum_address(
            "0xd9Db270c1B5E3Bd161E8c8503c55cEABeE709552"
        )
        chain_id = 100
        skip_cache_key = ContractMetadataService._get_download_skip_cache_key(
            contract_address, chain_id
        )
        redis = get_redis()
        await AbiSource(name="Etherscan", url="").create()
        await db_session.commit()
        etherscan_get_contract_metadata_mock.return_value = None
        mock_enabled_clients.return_value = [
            AsyncEtherscanClientV2(EthereumNetwork(chain_id))
        ]
        # Should try one time
        await get_contract_metadata_task.kiq(
            address=contract_address, chain_id=chain_id
        )
        await wait_tasks_execution()
        contract = await Contract.get_contract(HexBytes(contract_address), chain_id)
        self.assertIsNotNone(contract)
        self.assertIsNone(contract.abi_id)
        self.assertEqual(etherscan_get_contract_metadata_mock.call_count, 1)

        # Shouldn't try second time
        etherscan_get_contract_metadata_mock.return_value = etherscan_metadata_mock
        chain_id = 100
        await get_contract_metadata_task.kiq(
            address=contract_address, chain_id=chain_id
        )
        await wait_tasks_execution()
        contract = await Contract.get_contract(HexBytes(contract_address), chain_id)
        self.assertIsNotNone(contract)
        self.assertIsNone(contract.abi_id)
        self.assertEqual(etherscan_get_contract_metadata_mock.call_count, 1)

        self.assertEqual(contract.fetch_retries, 1)

        # Should download the contract when the skip time is over
        await redis.delete(skip_cache_key)
        await get_contract_metadata_task.kiq(
            address=contract_address, chain_id=chain_id
        )
        await wait_tasks_execution()
        await db_session.refresh(contract)
        contract = await Contract.get_contract(HexBytes(contract_address), chain_id)
        self.assertIsNotNone(contract)
        self.assertIsNotNone(contract.abi_id)
        self.assertEqual(etherscan_get_contract_metadata_mock.call_count, 2)

    @mock.patch.object(ContractMetadataService, "enabled_clients")
    @mock.patch.object(
        AsyncEtherscanClientV2, "async_get_contract_metadata", autospec=True
    )
    @db_session_context
    async def test_get_contract_metadata_task_with_client_error(
        self,
        etherscan_get_contract_metadata_mock: MagicMock,
        mock_enabled_clients: MagicMock,
    ):
        """
        A download that fails with a client error is tried again by a later task.

        It is tried again once its skip time is over, and then stores the ABI.
        """
        contract_address = Account.create().address
        chain_id = 100
        redis = get_redis()
        await AbiSource(name="Etherscan", url="").create()
        await db_session.commit()
        mock_enabled_clients.return_value = [
            AsyncEtherscanClientV2(EthereumNetwork(chain_id))
        ]

        etherscan_get_contract_metadata_mock.side_effect = EtherscanRateLimitError(
            "Max calls per sec rate limit reached"
        )
        await get_contract_metadata_task.kiq(
            address=contract_address, chain_id=chain_id
        )
        await wait_tasks_execution()
        contract = await Contract.get_contract(HexBytes(contract_address), chain_id)
        self.assertIsNotNone(contract)
        self.assertIsNone(contract.abi_id)
        self.assertEqual(contract.fetch_retries, 0)
        self.assertEqual(etherscan_get_contract_metadata_mock.call_count, 1)

        # The client works again, but the skip time is not over
        etherscan_get_contract_metadata_mock.side_effect = None
        etherscan_get_contract_metadata_mock.return_value = etherscan_metadata_mock
        await get_contract_metadata_task.kiq(
            address=contract_address, chain_id=chain_id
        )
        await wait_tasks_execution()
        self.assertEqual(etherscan_get_contract_metadata_mock.call_count, 1)

        # Skip time is over
        await redis.delete(
            ContractMetadataService._get_download_skip_cache_key(
                contract_address, chain_id
            )
        )
        await get_contract_metadata_task.kiq(
            address=contract_address, chain_id=chain_id
        )
        await wait_tasks_execution()
        await db_session.refresh(contract)
        self.assertIsNotNone(contract.abi_id)
        self.assertEqual(contract.fetch_retries, 0)
        self.assertEqual(etherscan_get_contract_metadata_mock.call_count, 2)

    @mock.patch.object(ContractMetadataService, "enabled_clients")
    @mock.patch.object(
        AsyncEtherscanClientV2, "async_get_contract_metadata", autospec=True
    )
    async def test_get_contract_metadata_task_while_another_download_runs(
        self,
        etherscan_get_contract_metadata_mock: MagicMock,
        mock_enabled_clients: MagicMock,
    ):
        """
        A contract being downloaded is not downloaded again at the same time.

        The second task sends no request, and leaves `fetch_retries` and the skip
        time as the first one left them. The contract is downloaded again once the
        first task ended and its skip time is over.
        """
        contract_address = fast_to_checksum_address(Account.create().address)
        chain_id = 100
        redis = get_redis()
        async with transactional_session_context():
            await AbiSource(name="Etherscan", url="").create()
        mock_enabled_clients.return_value = [
            AsyncEtherscanClientV2(EthereumNetwork(chain_id))
        ]
        skip_cache_key = ContractMetadataService._get_download_skip_cache_key(
            contract_address, chain_id
        )
        is_download_started = asyncio.Event()
        can_download_finish = asyncio.Event()

        async def download(*args) -> None:
            is_download_started.set()
            await can_download_finish.wait()

        etherscan_get_contract_metadata_mock.side_effect = download

        running_download = asyncio.create_task(
            get_contract_metadata_task(address=contract_address, chain_id=chain_id)
        )
        await asyncio.wait_for(is_download_started.wait(), timeout=10)

        await asyncio.wait_for(
            get_contract_metadata_task(address=contract_address, chain_id=chain_id),
            timeout=10,
        )
        self.assertEqual(etherscan_get_contract_metadata_mock.call_count, 1)
        self.assertFalse(await redis.exists(skip_cache_key))

        can_download_finish.set()
        await asyncio.wait_for(running_download, timeout=10)
        self.assertEqual(etherscan_get_contract_metadata_mock.call_count, 1)
        self.assertTrue(await redis.exists(skip_cache_key))
        async with transactional_session_context():
            contract = await Contract.get_contract(HexBytes(contract_address), chain_id)
        self.assertEqual(contract.fetch_retries, 1)

        # The contract was released, so only its skip time holds the next download
        await redis.delete(skip_cache_key)
        etherscan_get_contract_metadata_mock.side_effect = None
        etherscan_get_contract_metadata_mock.return_value = etherscan_metadata_mock
        await get_contract_metadata_task(address=contract_address, chain_id=chain_id)
        self.assertEqual(etherscan_get_contract_metadata_mock.call_count, 2)
        async with transactional_session_context():
            contract = await Contract.get_contract(HexBytes(contract_address), chain_id)
        self.assertIsNotNone(contract.abi_id)

    @mock.patch.object(ContractMetadataService, "get_contract_metadata")
    @mock.patch.object(ContractMetadataService, "should_attempt_download")
    async def test_get_contract_metadata_task_checks_again_with_the_reservation(
        self,
        should_attempt_download_mock: MagicMock,
        get_contract_metadata_mock: MagicMock,
    ):
        """
        A contract downloaded while the task waited is not downloaded again.

        The contract is checked before the reservation and again with it. When the
        second check skips the download, nothing is requested and the reservation
        is released. A task that skips the check runs none of the two.
        """
        contract_address = fast_to_checksum_address(Account.create().address)
        chain_id = 100
        # Another download stored the ABI or the skip time after the first check
        should_attempt_download_mock.side_effect = [True, False]

        await get_contract_metadata_task(address=contract_address, chain_id=chain_id)

        self.assertEqual(should_attempt_download_mock.await_count, 2)
        get_contract_metadata_mock.assert_not_called()
        async with ContractMetadataService.download_reservation(
            contract_address, chain_id
        ) as is_download_allowed:
            self.assertTrue(is_download_allowed)

        should_attempt_download_mock.reset_mock(side_effect=True)
        get_contract_metadata_mock.return_value = EnhancedContractMetadata(
            address=contract_address, metadata=None, source=None, chain_id=chain_id
        )

        await get_contract_metadata_task(
            address=contract_address, chain_id=chain_id, skip_attempt_download=True
        )

        should_attempt_download_mock.assert_not_called()
        get_contract_metadata_mock.assert_awaited_once_with(contract_address, chain_id)

    @mock.patch.object(ContractMetadataService, "enabled_clients")
    @mock.patch.object(
        AsyncEtherscanClientV2, "async_get_contract_metadata", autospec=True
    )
    async def test_get_contract_metadata_task_downloads_other_contracts(
        self,
        etherscan_get_contract_metadata_mock: MagicMock,
        mock_enabled_clients: MagicMock,
    ):
        """A download does not hold back the downloads of other contracts."""
        chain_id = 100
        contract_addresses = [
            fast_to_checksum_address(Account.create().address) for _ in range(2)
        ]
        async with transactional_session_context():
            await AbiSource(name="Etherscan", url="").create()
        mock_enabled_clients.return_value = [
            AsyncEtherscanClientV2(EthereumNetwork(chain_id))
        ]

        downloads_barrier = asyncio.Barrier(len(contract_addresses))

        async def download(*args) -> None:
            await downloads_barrier.wait()

        etherscan_get_contract_metadata_mock.side_effect = download

        running_downloads = [
            asyncio.create_task(
                get_contract_metadata_task(address=contract_address, chain_id=chain_id)
            )
            for contract_address in contract_addresses
        ]
        # The barrier is only passed when both downloads run at the same time
        await asyncio.wait_for(asyncio.gather(*running_downloads), timeout=10)
        self.assertEqual(etherscan_get_contract_metadata_mock.call_count, 2)

    @mock.patch.object(ContractMetadataService, "enabled_clients")
    @mock.patch.object(
        AsyncEtherscanClientV2, "async_get_contract_metadata", autospec=True
    )
    async def test_get_contract_metadata_task_releases_a_failed_download(
        self,
        etherscan_get_contract_metadata_mock: MagicMock,
        mock_enabled_clients: MagicMock,
    ):
        """A task that raises does not hold the contract for the next one."""
        contract_address = fast_to_checksum_address(Account.create().address)
        chain_id = 100
        async with transactional_session_context():
            await AbiSource(name="Etherscan", url="").create()
        mock_enabled_clients.return_value = [
            AsyncEtherscanClientV2(EthereumNetwork(chain_id))
        ]
        etherscan_get_contract_metadata_mock.side_effect = ValueError

        with self.assertRaises(ValueError):
            await get_contract_metadata_task(
                address=contract_address, chain_id=chain_id
            )

        etherscan_get_contract_metadata_mock.side_effect = None
        etherscan_get_contract_metadata_mock.return_value = etherscan_metadata_mock
        await get_contract_metadata_task(address=contract_address, chain_id=chain_id)
        self.assertEqual(etherscan_get_contract_metadata_mock.call_count, 2)

    @mock.patch.object(
        AsyncEtherscanClientV2, "async_get_contract_metadata", autospec=True
    )
    @db_session_context
    async def test_get_contract_metadata_task_with_proxy(
        self, etherscan_get_contract_metadata_mock: MagicMock
    ):
        await AbiSource(name="Etherscan", url="").create()
        await db_session.commit()
        etherscan_get_contract_metadata_mock.side_effect = [
            etherscan_proxy_metadata_mock,
            etherscan_metadata_mock,
        ]
        contract_address = Account.create().address
        proxy_implementation_address = "0x43506849D7C04F9138D1A2050bbF3A0c054402dd"
        chain_id = 1

        await get_contract_metadata_task.kiq(
            address=contract_address, chain_id=chain_id
        )

        await wait_tasks_execution()

        contract = await Contract.get_contract(HexBytes(contract_address), chain_id)
        self.assertIsNotNone(contract)
        self.assertEqual(
            fast_to_checksum_address(contract.implementation),
            proxy_implementation_address,
        )
        proxy_implementation = await Contract.get_contract(
            HexBytes(proxy_implementation_address), chain_id
        )
        self.assertIsNotNone(proxy_implementation)
        self.assertEqual(contract.implementation, proxy_implementation.address)

        self.assertEqual(etherscan_get_contract_metadata_mock.call_count, 2)

    @db_session_context
    async def test_create_safe_contracts_task_for_new_chains(self):
        new_chain_id = 999

        deployments = SafeContractsService._get_default_deployments_by_version()
        expected_count = len(deployments)
        safe_addresses: set[bytes] = {
            HexBytes(address) for _, _, address in deployments
        }

        exists_before = await Contract.exists_safe_contracts(
            new_chain_id, safe_addresses
        )
        self.assertFalse(exists_before)

        lock_key = f"lock:create_safe_contracts:{new_chain_id}"
        redis = get_redis()
        await redis.delete(lock_key)

        await create_safe_contracts_task_for_new_chains.kiq(chain_id=new_chain_id)
        await wait_tasks_execution()

        contracts = await Contract.get_all()
        chain_contracts = [c for c in contracts if c.chain_id == new_chain_id]
        self.assertEqual(len(chain_contracts), expected_count)

        for _, contract_name, contract_address in deployments:
            contract = await Contract.get_contract(
                address=HexBytes(contract_address), chain_id=new_chain_id
            )
            self.assertIsNotNone(contract, f"Contract {contract_name} not found")
            self.assertEqual(contract.name, contract_name)
            self.assertIsNotNone(contract.display_name)
            expected_trusted = (
                contract_name in settings.CONTRACTS_TRUSTED_FOR_DELEGATE_CALL
            )
            self.assertEqual(contract.trusted_for_delegate_call, expected_trusted)

        exists_after = await Contract.exists_safe_contracts(
            new_chain_id, safe_addresses
        )
        self.assertTrue(exists_after)

        self.assertFalse(await redis.exists(lock_key))

    @db_session_context
    async def test_create_safe_contracts_task_with_lock_held(self):
        new_chain_id = 888
        lock_key = f"lock:create_safe_contracts:{new_chain_id}"
        redis = get_redis()

        await redis.set(lock_key, "1", ex=300)

        await create_safe_contracts_task_for_new_chains.kiq(chain_id=new_chain_id)
        await wait_tasks_execution()

        contracts = await Contract.get_all()
        chain_contracts = [c for c in contracts if c.chain_id == new_chain_id]
        self.assertEqual(len(chain_contracts), 0)

        await redis.delete(lock_key)
