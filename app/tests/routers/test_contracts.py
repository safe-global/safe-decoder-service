# SPDX-License-Identifier: FSL-1.1-MIT
import socket
import time
from unittest import mock

from hexbytes import HexBytes
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis

from ...config import settings
from ...datasources.cache.redis import (
    CONTRACT_CACHE_TTL_SECONDS,
    del_contract_cache,
    get_contract_cache_key,
    get_contract_cache_redis,
    get_redis,
)
from ...datasources.db.database import (
    POSTGRES_BIGINT_MAX,
    db_session,
    db_session_context,
)
from ...datasources.db.models import Abi, AbiSource, Contract
from ...main import app
from ...utils import datetime_to_str
from ..datasources.db.async_db_test_case import AsyncDbTestCase
from ..datasources.db.factory import contract_factory
from ..mocks.abi_mock import mock_abi_json


class TestRouterContract(AsyncDbTestCase):
    client: AsyncClient

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await get_redis().flushall()
        self.client = AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        )

    async def asyncTearDown(self):
        await self.client.aclose()

    @db_session_context
    async def test_view_contracts(self):
        """Contract endpoint returns the stored contracts, filtered by chain."""
        address_expected = "0x6eEF70Da339a98102a642969B3956DEa71A1096e"
        response = await self.client.get(
            f"/api/v1/contracts/{address_expected}",
        )
        self.assertEqual(response.status_code, 200)
        response_json = response.json()
        self.assertEqual(response_json["count"], 0)

        address = HexBytes(address_expected)
        contract = Contract(
            address=address, name="A Test Contracts", chain_id=1, fetch_retries=2
        )
        await contract.create()

        response = await self.client.get(
            f"/api/v1/contracts/{address_expected}",
        )
        self.assertEqual(response.status_code, 200)
        response_json = response.json()
        self.assertEqual(response_json["count"], 1)
        self.assertIsNone(response_json["results"][0]["abi"])
        source = AbiSource(name="Etherscan", url="https://api.etherscan.io/api")

        await source.create()
        abi = Abi(abi_json=mock_abi_json, source_id=source.id)
        await abi.create()
        contract.abi_id = abi.id
        await contract.update()
        await db_session.refresh(contract, attribute_names=["abi"])

        response = await self.client.get(
            f"/api/v1/contracts/{address_expected}",
        )
        self.assertEqual(response.status_code, 200)
        response_json = response.json()
        results = response_json["results"]
        self.assertEqual(response_json["count"], 1)
        self.assertEqual(response_json["previous"], None)
        self.assertEqual(response_json["next"], None)
        self.assertEqual(results[0]["name"], "A Test Contracts")
        self.assertEqual(results[0]["address"], address_expected)
        self.assertEqual(results[0]["abi"]["abiJson"], mock_abi_json)
        self.assertEqual(results[0]["abi"]["modified"], datetime_to_str(abi.modified))
        assert abi.abi_hash is not None
        self.assertEqual(results[0]["abi"]["abiHash"], "0x" + abi.abi_hash.hex())
        self.assertEqual(results[0]["displayName"], None)
        self.assertEqual(results[0]["chainId"], 1)
        self.assertEqual(results[0]["project"], None)
        self.assertEqual(results[0]["modified"], datetime_to_str(contract.modified))
        self.assertFalse(results[0]["trustedForDelegateCall"])
        self.assertEqual(results[0]["fetchRetries"], 2)
        self.assertEqual(
            results[0]["logoUrl"],
            f"{settings.CONTRACT_LOGO_BASE_URL}/{address_expected}.png",
        )
        # Test filter by chain_id
        contract = Contract(
            address=address, name="A Test Contracts", chain_id=5, abi=abi
        )
        await contract.create()

        response = await self.client.get(
            f"/api/v1/contracts/{address_expected}?chain_ids=5",
        )
        self.assertEqual(response.status_code, 200)
        response_json = response.json()
        results = response_json["results"]
        self.assertEqual(response_json["count"], 1)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["chainId"], 5)
        # name could be None
        contract_without_name = "0xD1a2a63a9766673940B4D2d7cB16259876Aca8a2"
        contract = Contract(
            address=HexBytes(contract_without_name), chain_id=1, fetch_retries=2
        )
        await contract.create()

        response = await self.client.get(
            f"/api/v1/contracts/{contract_without_name}",
        )
        self.assertEqual(response.status_code, 200)
        response_json = response.json()
        self.assertEqual(response_json["count"], 1)
        self.assertIsNone(response_json["results"][0]["abi"])

    @db_session_context
    async def test_contract_cache_for_one_chain(self):
        """One chain is cached under one key, with a TTL, until it is invalidated."""
        address = "0x6eEF70Da339a98102a642969B3956DEa71A1096e"
        contract = await contract_factory(address=address, chain_id=5, name="Old")
        redis = get_redis()
        cache_key = get_contract_cache_key(address, 5)

        response = await self.client.get(f"/api/v1/contracts/{address}?chain_ids=5")
        self.assertEqual(response.status_code, 200)
        uncached_response_json = response.json()
        self.assertEqual(uncached_response_json["count"], 1)
        self.assertEqual(await redis.keys("contract:*"), [cache_key.encode()])
        ttl = await redis.ttl(cache_key)
        self.assertGreater(ttl, 0)
        self.assertLessEqual(ttl, CONTRACT_CACHE_TTL_SECONDS)

        contract.name = "New"
        await contract.update()

        # Served from the cache, same body as the uncached response
        response = await self.client.get(f"/api/v1/contracts/{address}?chain_ids=5")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), uncached_response_json)

        await del_contract_cache(address, 5)
        response = await self.client.get(f"/api/v1/contracts/{address}?chain_ids=5")
        self.assertEqual(response.json()["results"][0]["name"], "New")

    @db_session_context
    async def test_contract_cache_key_only_depends_on_address_and_chain(self):
        """Requests for the same address and chain share one entry."""
        address = "0x6eEF70Da339a98102a642969B3956DEa71A1096e"
        await contract_factory(address=address, chain_id=5)
        request_variants = [
            ("?chain_ids=5", {}),
            ("?chain_ids=5&chain_ids=5", {}),
            ("?chain_ids=5&limit=1", {}),
            ("?chain_ids=5&limit=500&offset=0", {}),
            ("?chain_ids=5&unknown=1", {}),
            ("?chain_ids=5", {"host": "other.example.com"}),
            (
                "?chain_ids=5",
                {
                    "x-forwarded-prefix": "/safe-decoder",
                    "x-forwarded-host": "proxy.example.com",
                },
            ),
        ]
        response_bodies = []
        for query_string, headers in request_variants:
            response = await self.client.get(
                f"/api/v1/contracts/{address}{query_string}", headers=headers
            )
            self.assertEqual(response.status_code, 200)
            response_bodies.append(response.json())

        self.assertEqual(
            await get_redis().keys("contract:*"),
            [get_contract_cache_key(address, 5).encode()],
        )
        for response_body in response_bodies:
            self.assertEqual(response_body, response_bodies[0])

    @db_session_context
    async def test_contract_cache_skips_other_requests(self):
        """Requests that are not for one chain and offset 0 are not cached."""
        address = "0x6eEF70Da339a98102a642969B3956DEa71A1096e"
        await contract_factory(address=address, chain_id=5)
        await contract_factory(address=address, chain_id=6)

        for query_string, expected_count in [
            ("", 2),
            ("?chain_ids=5&chain_ids=6", 2),
            ("?chain_ids=5&offset=1", 1),
            ("?chain_ids=7", 0),  # Empty results are not cached
        ]:
            response = await self.client.get(
                f"/api/v1/contracts/{address}{query_string}"
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["count"], expected_count)

        self.assertEqual(await get_redis().keys("contract:*"), [])

    @db_session_context
    async def test_contract_cache_skips_large_responses(self):
        """Responses above the max entry size are served but not cached."""
        address = "0x6eEF70Da339a98102a642969B3956DEa71A1096e"
        await contract_factory(address=address, chain_id=5)

        with mock.patch.object(settings, "CONTRACT_CACHE_MAX_ENTRY_BYTES", 10):
            response = await self.client.get(f"/api/v1/contracts/{address}?chain_ids=5")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(await get_redis().keys("contract:*"), [])

    @db_session_context
    async def test_contract_cache_redis_errors_are_ignored(self):
        """With Redis failing, the endpoint answers from the database."""
        address = "0x6eEF70Da339a98102a642969B3956DEa71A1096e"
        await contract_factory(address=address, chain_id=5)
        unreachable_redis = Redis.from_url(
            "redis://127.0.0.1:1/0", socket_connect_timeout=1, socket_timeout=1
        )

        with mock.patch(
            "app.datasources.cache.redis.get_contract_cache_redis",
            return_value=unreachable_redis,
        ):
            response = await self.client.get(f"/api/v1/contracts/{address}?chain_ids=5")
            await del_contract_cache(address, 5)
        await unreachable_redis.aclose()

        self.assertEqual(response.status_code, 200)
        response_json = response.json()
        self.assertEqual(response_json["count"], 1)
        self.assertEqual(response_json["results"][0]["chainId"], 5)

    @db_session_context
    async def test_contract_cache_hung_redis_costs_one_timeout(self):
        """A Redis that never answers delays the cache read and write by one timeout each."""
        address = "0x6eEF70Da339a98102a642969B3956DEa71A1096e"
        await contract_factory(address=address, chain_id=5)
        # Accepts connections (kernel backlog) but never answers
        hung_server = socket.socket()
        hung_server.bind(("127.0.0.1", 0))
        hung_server.listen()
        hung_server_port = hung_server.getsockname()[1]

        try:
            with (
                mock.patch.object(
                    settings, "REDIS_URL", f"redis://127.0.0.1:{hung_server_port}/0"
                ),
                mock.patch.object(
                    settings, "CONTRACT_CACHE_REDIS_TIMEOUT_SECONDS", 0.2
                ),
            ):
                started_at = time.monotonic()
                response = await self.client.get(
                    f"/api/v1/contracts/{address}?chain_ids=5"
                )
                elapsed_seconds = time.monotonic() - started_at
                await get_contract_cache_redis().aclose()
        finally:
            hung_server.close()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["count"], 1)
        # Read and write time out once each
        self.assertLess(elapsed_seconds, 1.5)

    @db_session_context
    async def test_contracts_pagination(self):
        source = AbiSource(name="Etherscan", url="https://api.etherscan.io/api")
        await source.create()
        abi = Abi(abi_json=mock_abi_json, source_id=source.id)
        await abi.create()
        address_expected = "0x6eEF70Da339a98102a642969B3956DEa71A1096e"
        address = HexBytes(address_expected)
        for chain_id in range(10):
            contract = Contract(
                address=address,
                name="A Test Contracts",
                chain_id=chain_id,
                abi=abi,
            )
            await contract.create()

        response = await self.client.get(
            f"/api/v1/contracts/{address_expected}?limit=5",
        )
        self.assertEqual(response.status_code, 200)
        response_json = response.json()
        results = response_json["results"]
        self.assertEqual(response_json["count"], 10)
        self.assertEqual(
            response_json["next"],
            f"http://testserver/api/v1/contracts/{address_expected}?limit=5&offset=5",
        )
        self.assertEqual(response_json["previous"], None)
        self.assertEqual(len(results), 5)

        response = await self.client.get(
            f"/api/v1/contracts/{address_expected}?limit=5&offset=5",
        )
        self.assertEqual(response.status_code, 200)
        response_json = response.json()
        results = response_json["results"]
        self.assertEqual(response_json["count"], 10)
        self.assertEqual(response_json["next"], None)
        self.assertEqual(
            response_json["previous"],
            f"http://testserver/api/v1/contracts/{address_expected}?limit=5&offset=0",
        )
        self.assertEqual(len(results), 5)

    @db_session_context
    async def test_contracts_int_params_out_of_bigint_range(self):
        """`offset` and `chain_ids` outside the Postgres BIGINT range get 422, not 500."""
        address = "0x6eEF70Da339a98102a642969B3956DEa71A1096e"
        await contract_factory(address=address, chain_id=1)
        # (query params, location of the validation error)
        rejected_params: list[tuple[dict[str, int | list[int]], list[str | int]]] = [
            ({"offset": POSTGRES_BIGINT_MAX + 1}, ["query", "offset"]),
            ({"offset": 99999999999999999999}, ["query", "offset"]),
            ({"chain_ids": [1, POSTGRES_BIGINT_MAX + 1]}, ["query", "chain_ids", 1]),
            ({"chain_ids": [1, -1]}, ["query", "chain_ids", 1]),
        ]
        for url in ("/api/v1/contracts", f"/api/v1/contracts/{address}"):
            for params, error_location in rejected_params:
                with self.subTest(url=url, params=params):
                    response = await self.client.get(url, params=params)
                    self.assertEqual(response.status_code, 422)
                    (error,) = response.json()["detail"]
                    self.assertEqual(error["loc"], error_location)

            with self.subTest(url=url, params="BIGINT max"):
                response = await self.client.get(
                    url,
                    params={
                        "offset": POSTGRES_BIGINT_MAX,
                        "chain_ids": [1, POSTGRES_BIGINT_MAX],
                    },
                )
                self.assertEqual(response.status_code, 200)
                response_json = response.json()
                self.assertEqual(response_json["count"], 1)
                self.assertEqual(response_json["results"], [])

    async def test_contracts_pagination_params_in_openapi(self):
        """The OpenAPI schema documents the `limit` cap and the `offset` bound."""
        response = await self.client.get("/openapi.json")
        self.assertEqual(response.status_code, 200)
        paths = response.json()["paths"]
        for path in ("/api/v1/contracts", "/api/v1/contracts/{address}"):
            with self.subTest(path=path):
                params_by_name = {
                    param["name"]: param for param in paths[path]["get"]["parameters"]
                }
                self.assertEqual(
                    params_by_name["limit"]["description"], "Page size, capped to 100"
                )
                (offset_schema, _) = params_by_name["offset"]["schema"]["anyOf"]
                self.assertEqual(offset_schema["maximum"], POSTGRES_BIGINT_MAX)
                self.assertEqual(offset_schema["minimum"], 0)

    @db_session_context
    async def test_contracts_limit_above_int32_range(self):
        """A `limit` above the int32 `LIMIT` range is capped to the page size, not sent to SQL."""
        address = "0x6eEF70Da339a98102a642969B3956DEa71A1096e"
        await contract_factory(address=address, chain_id=1)
        response = await self.client.get(
            f"/api/v1/contracts/{address}", params={"limit": POSTGRES_BIGINT_MAX + 1}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["results"]), 1)

    @db_session_context
    async def test_view_list_all_contracts(self):
        response = await self.client.get(
            "/api/v1/contracts",
        )
        self.assertEqual(response.status_code, 200)
        response_json = response.json()
        self.assertEqual(response_json["count"], 0)

        untrusted_contract = await contract_factory(
            address="0x0000000000000000000000000000000000000001", chain_id=6
        )
        response = await self.client.get(
            "/api/v1/contracts",
        )
        self.assertEqual(response.status_code, 200)
        response_json = response.json()
        self.assertEqual(response_json["count"], 1)
        self.assertEqual(response_json["next"], None)
        self.assertEqual(response_json["previous"], None)
        self.assertEqual(len(response_json["results"]), 1)
        self.assertEqual(
            response_json["results"][0]["chainId"], untrusted_contract.chain_id
        )
        self.assertEqual(response_json["results"][0]["name"], untrusted_contract.name)
        self.assertEqual(
            HexBytes(response_json["results"][0]["address"]), untrusted_contract.address
        )
        self.assertEqual(
            response_json["results"][0]["displayName"], untrusted_contract.display_name
        )
        self.assertFalse(response_json["results"][0]["trustedForDelegateCall"])

        trusted_contract = await contract_factory(
            address="0x0000000000000000000000000000000000000000",
            trusted_for_delegate_call=True,
            chain_id=5,
        )
        response = await self.client.get(
            "/api/v1/contracts",
        )
        self.assertEqual(response.status_code, 200)
        response_json = response.json()
        self.assertEqual(response_json["count"], 2)

        response = await self.client.get(
            "/api/v1/contracts?trusted_for_delegate_call=true",
        )
        self.assertEqual(response.status_code, 200)
        response_json = response.json()
        self.assertEqual(response_json["count"], 1)
        self.assertEqual(
            response_json["results"][0]["chainId"], trusted_contract.chain_id
        )
        self.assertEqual(response_json["results"][0]["name"], trusted_contract.name)
        self.assertEqual(
            HexBytes(response_json["results"][0]["address"]), trusted_contract.address
        )
        self.assertEqual(
            response_json["results"][0]["displayName"], trusted_contract.display_name
        )
        self.assertTrue(response_json["results"][0]["trustedForDelegateCall"])

        untrusted_contract_next_chain = await contract_factory(
            address="0x0000000000000000000000000000000000000001", chain_id=7
        )

        response = await self.client.get(
            "/api/v1/contracts",
        )
        self.assertEqual(response.status_code, 200)
        response_json = response.json()
        self.assertEqual(response_json["count"], 3)
        # Should be sorted right
        self.assertEqual(
            response_json["results"][0]["address"],
            "0x0000000000000000000000000000000000000000",
        )
        self.assertEqual(
            response_json["results"][1]["address"],
            "0x0000000000000000000000000000000000000001",
        )
        self.assertEqual(response_json["results"][1]["chainId"], 6)
        self.assertEqual(
            response_json["results"][2]["address"],
            "0x0000000000000000000000000000000000000001",
        )
        self.assertEqual(response_json["results"][2]["chainId"], 7)

        response = await self.client.get(
            f"/api/v1/contracts?chain_ids={untrusted_contract_next_chain.chain_id}",
        )
        response_json = response.json()
        self.assertEqual(response_json["count"], 1)
        self.assertEqual(
            response_json["results"][0]["address"],
            "0x0000000000000000000000000000000000000001",
        )
        self.assertEqual(
            response_json["results"][0]["chainId"],
            untrusted_contract_next_chain.chain_id,
        )

        # Test with large chain_id (> int32 max value)
        large_chain_id = 3735928814
        await contract_factory(
            address="0x0000000000000000000000000000000000000002",
            chain_id=large_chain_id,
        )
        response = await self.client.get(
            f"/api/v1/contracts?chain_ids={large_chain_id}",
        )
        response_json = response.json()
        self.assertEqual(response_json["count"], 1)
        self.assertEqual(
            response_json["results"][0]["address"],
            "0x0000000000000000000000000000000000000002",
        )
        self.assertEqual(response_json["results"][0]["chainId"], large_chain_id)

    @db_session_context
    async def test_contracts_pagination_with_proxied_host_and_prefix(self):
        source = AbiSource(name="Etherscan", url="https://api.etherscan.io/api")
        await source.create()
        abi = Abi(abi_json=mock_abi_json, source_id=source.id)
        await abi.create()
        address_expected = "0x6eEF70Da339a98102a642969B3956DEa71A1096e"
        address = HexBytes(address_expected)

        # Create multiple contracts to test pagination
        for chain_id in range(10):
            contract = Contract(
                address=address,
                name="A Test Contracts",
                chain_id=chain_id,
                abi=abi,
            )
            await contract.create()

        # Test first page with proxy headers
        response = await self.client.get(
            f"/api/v1/contracts/{address_expected}?limit=5",
            headers={
                "x-forwarded-prefix": "/safe-decoder",
                "x-forwarded-host": "proxy.example.com",
                "x-forwarded-proto": "https",
                "x-forwarded-port": "443",
            },
        )
        self.assertEqual(response.status_code, 200)
        response_json = response.json()
        results = response_json["results"]
        self.assertEqual(response_json["count"], 10)
        self.assertEqual(len(results), 5)

        # Check that next URL includes proxy information
        next_url = response_json["next"]
        self.assertIsNotNone(next_url)
        self.assertTrue(
            next_url.startswith("https://proxy.example.com:443/safe-decoder/")
        )
        self.assertIn("limit=5&offset=5", next_url)

        # Previous should be None for first page
        self.assertEqual(response_json["previous"], None)

        # Test second page with proxy headers
        response = await self.client.get(
            f"/api/v1/contracts/{address_expected}?limit=5&offset=5",
            headers={
                "x-forwarded-prefix": "/safe-decoder",
                "x-forwarded-host": "proxy.example.com",
                "x-forwarded-proto": "https",
                "x-forwarded-port": "443",
            },
        )
        self.assertEqual(response.status_code, 200)
        response_json = response.json()
        results = response_json["results"]
        self.assertEqual(response_json["count"], 10)
        self.assertEqual(len(results), 5)

        # Check that previous URL includes proxy information
        previous_url = response_json["previous"]
        self.assertIsNotNone(previous_url)
        self.assertTrue(
            previous_url.startswith("https://proxy.example.com:443/safe-decoder/")
        )
        self.assertIn("limit=5&offset=0", previous_url)

        # Next should be None for last page
        self.assertEqual(response_json["next"], None)
