# SPDX-License-Identifier: FSL-1.1-MIT

from eth_account import Account
from hexbytes import HexBytes
from safe_eth.eth.utils import fast_to_checksum_address
from sqlalchemy.exc import IntegrityError

from app.datasources.db.database import db_session, db_session_context
from app.datasources.db.models import Abi, AbiSource, Contract, Project
from app.services.contract_metadata_service import (
    ContractMetadataService,
    ContractSource,
    EnhancedContractMetadata,
)

from ...mocks.contract_metadata_mocks import etherscan_proxy_metadata_mock
from .async_db_test_case import AsyncDbTestCase


class TestModels(AsyncDbTestCase):
    @db_session_context
    async def test_contract(self):
        contract = Contract(
            address=b"a", name="A test contract", chain_id=1, implementation=b"a"
        )
        await contract.create()
        result = await contract.get_all()
        self.assertEqual(result[0], contract)

        # Test with large chain_id (> int32 max value)
        large_chain_id = 3735928814
        large_chain_contract = Contract(
            address=b"b", name="Large chain test", chain_id=large_chain_id
        )
        await large_chain_contract.create()
        retrieved = await Contract.get_contract(b"b", large_chain_id)
        self.assertIsNotNone(retrieved)
        self.assertEqual(retrieved.chain_id, large_chain_id)

    @db_session_context
    async def test_get_contracts_query(self):
        address = b"a"
        expected_contract = Contract(
            address=address,
            name="A test contract",
            chain_id=1,
            implementation=b"a",
            abi=None,
        )
        await expected_contract.create()
        query = Contract.get_contracts_query(
            address, chain_ids=None, only_with_abi=False
        )
        contract = (await db_session.execute(query)).scalars().first()
        assert contract == expected_contract

        query = Contract.get_contracts_query(
            chain_ids=None, only_with_abi=False, trusted_for_delegate_call=False
        )
        contract = (await db_session.execute(query)).scalars().first()
        assert contract == expected_contract

        query = Contract.get_contracts_query(
            chain_ids=None, only_with_abi=False, trusted_for_delegate_call=True
        )
        contract = (await db_session.execute(query)).scalars().first()
        assert contract is None

        query = Contract.get_contracts_query(
            address, chain_ids=None, only_with_abi=True
        )
        contract = (await db_session.execute(query)).scalars().first()
        assert contract is None

    @db_session_context
    async def test_contract_get_abi_and_chain_id_by_contract_address(self):
        """
        The ABI of the preferred chain is returned, else the one of the lowest chain id.

        The preferred chain is used only when the contract has an ABI there.
        """
        source = AbiSource(name="local", url="")
        await source.create()
        abi_json_chain_5 = {"name": "ABI of the contract on chain 5"}
        abi_json_chain_10 = {"name": "ABI of the contract on chain 10"}
        abi_chain_5 = Abi(abi_json=abi_json_chain_5, relevance=10, source_id=source.id)
        await abi_chain_5.create()
        abi_chain_10 = Abi(
            abi_json=abi_json_chain_10, relevance=10, source_id=source.id
        )
        await abi_chain_10.create()
        # Created first, so the fallback cannot rely on insertion order
        await Contract(address=b"a", name="A", chain_id=10, abi=abi_chain_10).create()
        await Contract(address=b"a", name="A", chain_id=5, abi=abi_chain_5).create()
        await Contract(address=b"a", name="A without ABI", chain_id=1).create()

        self.assertEqual(
            await Contract.get_abi_and_chain_id_by_contract_address(b"a", 10),
            (abi_json_chain_10, 10),
        )
        self.assertEqual(
            await Contract.get_abi_and_chain_id_by_contract_address(b"a", 5),
            (abi_json_chain_5, 5),
        )

        # Preferred chain without contract, or with a contract without ABI
        for preferred_chain_id in (2, 1, None):
            with self.subTest(preferred_chain_id=preferred_chain_id):
                self.assertEqual(
                    await Contract.get_abi_and_chain_id_by_contract_address(
                        b"a", preferred_chain_id
                    ),
                    (abi_json_chain_5, 5),
                )

        # Check address not matching
        self.assertIsNone(
            await Contract.get_abi_and_chain_id_by_contract_address(b"b", None)
        )
        self.assertIsNone(
            await Contract.get_abi_and_chain_id_by_contract_address(b"b", 5)
        )

    @db_session_context
    async def test_contract_get_abi_and_chain_id_by_contract_address_skips_empty_abis(
        self,
    ):
        """
        A contract linked to an empty ABI is skipped.

        This holds on the preferred chain and in the fallback to the lowest chain id.
        """
        source = AbiSource(name="local", url="")
        await source.create()
        empty_abi = Abi(abi_json=[], relevance=10, source_id=source.id)
        await empty_abi.create()
        abi_json_chain_10 = [{"name": "ABI of the contract on chain 10"}]
        abi_chain_10 = Abi(
            abi_json=abi_json_chain_10, relevance=10, source_id=source.id
        )
        await abi_chain_10.create()
        await Contract(address=b"a", name="A", chain_id=1, abi=empty_abi).create()
        await Contract(address=b"a", name="A", chain_id=5, abi=empty_abi).create()
        await Contract(address=b"a", name="A", chain_id=10, abi=abi_chain_10).create()
        await Contract(address=b"b", name="B", chain_id=1, abi=empty_abi).create()

        # Chain 5 is preferred and has an empty ABI, chain 1 is the lowest
        # chain id and has an empty ABI too
        for preferred_chain_id in (5, 2, None):
            with self.subTest(preferred_chain_id=preferred_chain_id):
                self.assertEqual(
                    await Contract.get_abi_and_chain_id_by_contract_address(
                        b"a", preferred_chain_id
                    ),
                    (abi_json_chain_10, 10),
                )

        # Only empty ABIs for the address
        self.assertIsNone(
            await Contract.get_abi_and_chain_id_by_contract_address(b"b", 1)
        )

    @db_session_context
    async def test_project(self):
        project = Project(description="A Test Project", logo_file="logo.jpg")
        await project.create()
        result = await project.get_all()
        self.assertEqual(result[0], project)

    @db_session_context
    async def test_abi(self):
        abi_source = AbiSource(name="A Test Source", url="https://test.com")
        abi_source = await abi_source.create()
        abi = Abi(abi_json={"name": "A Test Project"}, source_id=abi_source.id)
        await abi.create()
        result = await abi.get_all()
        self.assertEqual(result[0], abi)

    @db_session_context
    async def test_abi_get_last_inserted_id(self):
        self.assertIsNone(await Abi.get_last_inserted_id())

        abi_jsons = [
            {"name": "A Test Project with relevance 100"},
            {"name": "A Test Project with relevance 10"},
        ]
        source = AbiSource(name="A Test Source", url="https://test.com")
        await source.create()
        abi = Abi(abi_json=abi_jsons[0], relevance=100, source_id=source.id)
        await abi.create()

        last_abi = Abi(abi_json=abi_jsons[1], relevance=100, source_id=source.id)
        await last_abi.create()

        last_inserted = await Abi.get_last_inserted_id()
        self.assertEqual(last_inserted, last_abi.id)

    @db_session_context
    async def test_abi_get_abis_sorted_by_relevance(self):
        abi_jsons = [
            {"name": "A Test Project with relevance 100"},
            {"name": "A Test Project with relevance 10"},
        ]
        source = AbiSource(name="A Test Source", url="https://test.com")
        await source.create()
        abi_by_abi_json = await Abi.get_abi(abi_jsons[0])
        self.assertIsNone(abi_by_abi_json)
        abi = Abi(abi_json=abi_jsons[0], relevance=100, source_id=source.id)
        await abi.create()
        abi_by_abi_json = await Abi.get_abi(abi_jsons[0])
        self.assertEqual(abi_by_abi_json, abi)
        abi = Abi(abi_json=abi_jsons[1], relevance=10, source_id=source.id)
        await abi.create()
        results = abi.get_abis_sorted_by_relevance()
        result = await anext(results)
        self.assertEqual(result, abi_jsons[1])
        result = await anext(results)
        self.assertEqual(result, abi_jsons[0])

    @db_session_context
    async def test_abi_get_abis_with_id_greater_than(self):
        self.assertListEqual(
            [x async for x in Abi.get_abis_with_id_greater_than(0)], []
        )

        abi_jsons = [
            {"name": "A Test Project with relevance 100"},
            {"name": "A Test Project with relevance 10"},
        ]
        source = AbiSource(name="A Test Source", url="https://test.com")
        await source.create()
        abi = Abi(abi_json=abi_jsons[0], relevance=100, source_id=source.id)
        await abi.create()

        last_abi = Abi(abi_json=abi_jsons[1], relevance=100, source_id=source.id)
        await last_abi.create()

        assert abi.id is not None
        assert last_abi.id is not None
        self.assertListEqual(
            [x async for x in Abi.get_abis_with_id_greater_than(last_abi.id)],
            [],
        )
        self.assertListEqual(
            [x async for x in Abi.get_abis_with_id_greater_than(abi.id)],
            [last_abi.abi_json],
        )
        self.assertListEqual(
            [x async for x in Abi.get_abis_with_id_greater_than(0)],
            [abi.abi_json, last_abi.abi_json],
        )

    @db_session_context
    async def test_abi_source(self):
        abi_source = AbiSource(name="A Test Source", url="https://test.com")
        await abi_source.create()
        result = await abi_source.get_all()
        self.assertEqual(result[0], abi_source)
        abi = Abi(abi_json={"name": "A Test Project"}, source_id=abi_source.id)
        await abi.create()
        result = await abi.get_all()
        self.assertEqual(result[0], abi)
        self.assertEqual(result[0].source_id, abi_source.id)

        abi_source = AbiSource(name="A Test Source2", url="https://test-2.com")
        created_abi_source, created = await AbiSource.get_or_create(
            name="A Test Source2", url="https://test-2.com"
        )
        self.assertEqual(created_abi_source.name, abi_source.name)
        self.assertEqual(created_abi_source.url, abi_source.url)
        self.assertTrue(created)
        retrieved_abi_source, created = await AbiSource.get_or_create(
            name="A Test Source2", url="https://test-2.com"
        )
        self.assertEqual(retrieved_abi_source.name, abi_source.name)
        self.assertEqual(retrieved_abi_source.url, abi_source.url)
        self.assertFalse(created)

    @db_session_context
    async def test_timestamped_model(self):
        contract = Contract(address=b"a", name="A test contract", chain_id=1)
        contract_created_date = contract.created
        contract_modified_date = contract.modified
        await contract.create()
        result = await contract.get_all()
        self.assertEqual(result[0], contract)
        self.assertEqual(result[0].created, contract_created_date)
        self.assertEqual(result[0].modified, contract_modified_date)

        contract_modified_name = "A test contract updated"
        contract.name = contract_modified_name
        await contract.update()
        result_updated = await contract.get_all()

        self.assertEqual(result_updated[0].name, contract_modified_name)
        self.assertEqual(result_updated[0].created, contract_created_date)
        self.assertNotEqual(result_updated[0].modified, contract_modified_date)
        self.assertTrue(contract_modified_date < result_updated[0].modified)

    @db_session_context
    async def test_get_contracts_without_abi(self):
        random_address = HexBytes(Account.create().address)
        abi_json = {"name": "A Test ABI"}
        source = AbiSource(name="local", url="")
        await source.create()
        abi = Abi(abi_json=abi_json, source_id=source.id)
        await abi.create()
        # Should return the contract
        expected_contract = await Contract(
            address=random_address, name="A test contract", chain_id=1
        ).create()
        contracts = [
            contract async for contract in Contract.get_contracts_without_abi(0)
        ]
        self.assertEqual(contracts, [(random_address, 1)])

        # Contracts with more retries shouldn't be returned
        expected_contract.fetch_retries = 1
        await expected_contract.update()
        async for _contract in Contract.get_contracts_without_abi(0):
            self.fail("Expected no contracts, but found one.")

        # Contracts with abi shouldn't be returned
        expected_contract.abi_id = abi.id
        await expected_contract.update()
        async for _contract in Contract.get_contracts_without_abi(10):
            self.fail("Expected no contracts, but found one.")

    @db_session_context
    async def test_get_proxy_contracts(self):
        # Test empty case
        async for _proxy_contract in Contract.get_proxy_contracts():
            self.fail("Expected no proxies, but found one.")

        random_address = Account.create().address
        await AbiSource(name="Etherscan", url="").create()
        enhanced_contract_metadata = EnhancedContractMetadata(
            address=random_address,
            metadata=etherscan_proxy_metadata_mock,
            source=ContractSource.ETHERSCAN,
            chain_id=1,
        )
        result = await ContractMetadataService.process_contract_metadata(
            enhanced_contract_metadata
        )
        self.assertTrue(result)
        proxy_contracts = [
            proxy_contract async for proxy_contract in Contract.get_proxy_contracts()
        ]
        self.assertEqual(len(proxy_contracts), 1)
        address, chain_id = proxy_contracts[0]
        self.assertEqual(fast_to_checksum_address(address), random_address)
        self.assertEqual(chain_id, 1)
        proxy_contract = await Contract.get_contract(address, chain_id)
        self.assertEqual(
            fast_to_checksum_address(proxy_contract.implementation),
            "0x43506849D7C04F9138D1A2050bbF3A0c054402dd",
        )

    @db_session_context
    async def test_update_contract_info(self):
        address_to_be_updated = HexBytes("0xd53cd0aB83D845Ac265BE939c57F53AD838012c9")
        other_address = HexBytes("0x43506849D7C04F9138D1A2050bbF3A0c054402dd")

        contract_name = "SignMessageLib"
        contract_display_name = "Sign Message Library"
        rows_affected = await Contract.update_contract_info(
            address=address_to_be_updated,
            name=contract_name,
            display_name=contract_display_name,
        )
        self.assertEqual(rows_affected, 0)
        contracts_to_be_updated = [
            await Contract(address=address_to_be_updated, chain_id=chain_id).create()
            for chain_id in range(5)
        ]
        other_contract = await Contract(address=other_address, chain_id=1).create()

        for contract in contracts_to_be_updated:
            self.assertIsNone(contract.name)
            self.assertIsNone(contract.display_name)
            self.assertFalse(contract.trusted_for_delegate_call)

        self.assertIsNone(other_contract.name)
        self.assertIsNone(other_contract.display_name)

        rows_affected = await Contract.update_contract_info(
            address=address_to_be_updated,
            name=contract_name,
            display_name=contract_display_name,
            trusted_for_delegate_call=True,
        )
        self.assertEqual(rows_affected, 5)
        # Other contract remains not updated
        not_updated_contract = await Contract.get_contract(
            address=other_address, chain_id=1
        )
        self.assertIsNone(not_updated_contract.name)
        self.assertIsNone(not_updated_contract.display_name)
        # contracts_to_be_updated should be updated
        for contract in contracts_to_be_updated:
            updated_contract = await Contract.get_contract(
                address=address_to_be_updated, chain_id=contract.chain_id
            )
            self.assertEqual(updated_contract.name, contract_name)
            self.assertEqual(updated_contract.display_name, contract_display_name)
            self.assertTrue(updated_contract.trusted_for_delegate_call)

    @db_session_context
    async def test_exists_safe_contracts(self):
        safe_addresses = {b"safe_address_1", b"safe_address_2", b"safe_address_3"}
        chain_id_non_existent = 999

        exists = await Contract.exists_safe_contracts(
            chain_id_non_existent, safe_addresses
        )
        self.assertFalse(exists)

        exists = await Contract.exists_safe_contracts(1, set())
        self.assertFalse(exists)

        contract1 = Contract(
            address=b"safe_address_1", name="Safe Contract 1", chain_id=1
        )
        await contract1.create()

        exists = await Contract.exists_safe_contracts(1, safe_addresses)
        self.assertFalse(exists)

        contract2 = Contract(
            address=b"safe_address_2", name="Safe Contract 2", chain_id=1
        )
        await contract2.create()

        exists = await Contract.exists_safe_contracts(1, safe_addresses)
        self.assertFalse(exists)

        contract3 = Contract(
            address=b"safe_address_3", name="Safe Contract 3", chain_id=1
        )
        await contract3.create()

        exists = await Contract.exists_safe_contracts(1, safe_addresses)
        self.assertTrue(exists)

        exists = await Contract.exists_safe_contracts(2, safe_addresses)
        self.assertFalse(exists)

        other_contract = Contract(
            address=b"other_address", name="Other Contract", chain_id=1
        )
        await other_contract.create()

        exists = await Contract.exists_safe_contracts(1, safe_addresses)
        self.assertTrue(exists)

        exists = await Contract.exists_safe_contracts(1, {b"non_existent_address"})
        self.assertFalse(exists)

    @db_session_context
    async def test_abi_hash_generated_column(self):
        """abi_hash is a GENERATED ALWAYS AS column — PostgreSQL fills it automatically.

        Verifies that after create():
        - abi_hash is populated (not None)
        - abi_hash is exactly 32 bytes (SHA-256 output)
        - Two ABIs with the same logical content but different key ordering get
          the same hash (JSONB normalises before hashing)
        - Two ABIs with different content get different hashes
        """
        source = AbiSource(name="hash_test_source", url="")
        await source.create()
        source_id = source.id  # capture before any rollback expires the object

        abi_json = [{"type": "function", "name": "transfer"}]
        abi = Abi(abi_json=abi_json, source_id=source_id)
        await abi.create()
        # Persist source/abi so the rollback after the duplicate-insert check
        # below only discards the failed insert, not these prerequisites.
        await db_session.commit()

        self.assertIsNotNone(abi.abi_hash)
        assert abi.abi_hash is not None
        self.assertEqual(len(abi.abi_hash), 32)
        first_hash = abi.abi_hash

        # Same logical content, keys in different order — must produce the same hash
        # (JSONB normalises key ordering before hashing)
        abi_json_reordered = [{"name": "transfer", "type": "function"}]
        abi2 = Abi(abi_json=abi_json_reordered, source_id=source_id)
        with self.assertRaisesRegex(
            IntegrityError,
            r'duplicate key value violates unique constraint "ix_abi_abi_hash"',
        ):
            await abi2.create()
        await db_session.rollback()

        # Different content — different hash
        abi3 = Abi(
            abi_json=[{"type": "function", "name": "approve"}], source_id=source_id
        )
        await abi3.create()
        self.assertIsNotNone(abi3.abi_hash)
        self.assertNotEqual(first_hash, abi3.abi_hash)

    @db_session_context
    async def test_abi_json_not_null_constraint(self):
        source = AbiSource(name="null_test_source", url="")
        await source.create()

        abi = Abi(abi_json=None, source_id=source.id)  # type: ignore[arg-type]
        with self.assertRaises(IntegrityError):
            await abi.create()
        await db_session.rollback()
