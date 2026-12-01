# SPDX-License-Identifier: FSL-1.1-MIT
import asyncio
import logging
from typing import cast
from weakref import WeakKeyDictionary

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from ...config import settings

logger = logging.getLogger(__name__)

_redis_clients: WeakKeyDictionary[asyncio.AbstractEventLoop, Redis] = (
    WeakKeyDictionary()
)
_contract_cache_redis_clients: WeakKeyDictionary[asyncio.AbstractEventLoop, Redis] = (
    WeakKeyDictionary()
)

CONTRACT_CACHE_TTL_SECONDS = 60


def get_redis() -> Redis:
    loop = asyncio.get_running_loop()
    redis = _redis_clients.get(loop)
    if redis is None:
        redis = Redis.from_url(settings.REDIS_URL)
        _redis_clients[loop] = redis
    return redis


def get_contract_cache_redis() -> Redis:
    """
    The contract cache is skipped on any Redis error, so its client gives up after
    one timeout instead of retrying.

    :return: Redis client of the contract response cache
    """
    loop = asyncio.get_running_loop()
    redis = _contract_cache_redis_clients.get(loop)
    if redis is None:
        redis = Redis.from_url(
            settings.REDIS_URL,
            socket_connect_timeout=settings.CONTRACT_CACHE_REDIS_TIMEOUT_SECONDS,
            socket_timeout=settings.CONTRACT_CACHE_REDIS_TIMEOUT_SECONDS,
            retry=Retry(NoBackoff(), retries=0),
        )
        _contract_cache_redis_clients[loop] = redis
    return redis


def get_contract_cache_key(address: str, chain_id: int) -> str:
    """
    :param address: contract address, checksummed or not
    :param chain_id:
    :return: Redis key of the cached contract response for one address and chain
    """
    return f"contract:{address.lower()}:{chain_id}"


async def get_cached_contract_response(address: str, chain_id: int) -> bytes | None:
    """
    :param address:
    :param chain_id:
    :return: the cached JSON response, `None` when it is not cached or Redis fails
    """
    try:
        return cast(
            bytes | None,
            await get_contract_cache_redis().get(
                get_contract_cache_key(address, chain_id)
            ),
        )
    except RedisError:
        logger.warning("Cannot read the contract cache", exc_info=True)
        return None


async def set_cached_contract_response(
    address: str, chain_id: int, response_json: bytes
) -> None:
    """
    Store the JSON response of one address and chain. Redis errors are logged and
    ignored.

    :param address:
    :param chain_id:
    :param response_json:
    """
    try:
        await get_contract_cache_redis().set(
            get_contract_cache_key(address, chain_id),
            response_json,
            ex=CONTRACT_CACHE_TTL_SECONDS,
        )
    except RedisError:
        logger.warning("Cannot write the contract cache", exc_info=True)


async def del_contract_cache(address: str, chain_id: int) -> None:
    """
    Delete the cached response of one address and chain. Redis errors are logged
    and ignored, the entry then expires with its TTL.

    :param address:
    :param chain_id:
    """
    try:
        await get_contract_cache_redis().unlink(
            get_contract_cache_key(address, chain_id)
        )
    except RedisError:
        logger.warning("Cannot delete the contract cache", exc_info=True)
