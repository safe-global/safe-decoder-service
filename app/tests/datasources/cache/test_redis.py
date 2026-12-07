# SPDX-License-Identifier: FSL-1.1-MIT
from unittest import IsolatedAsyncioTestCase, mock
from uuid import uuid4

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.datasources.cache.redis import get_redis, redis_lock


class TestRedisLock(IsolatedAsyncioTestCase):
    def setUp(self):
        self.key = f"lock:test:{uuid4().hex}"
        self.seconds = 300

    async def asyncTearDown(self):
        await get_redis().delete(self.key)

    async def test_redis_lock(self):
        """
        One context holds the lock at a time, and releases it on exit.

        A context that was refused the lock does not release it.
        """
        redis = get_redis()

        async with redis_lock(self.key, self.seconds) as is_locked:
            self.assertTrue(is_locked)

            async with redis_lock(self.key, self.seconds) as is_locked_again:
                self.assertFalse(is_locked_again)
            self.assertTrue(await redis.exists(self.key))

            lock_ttl_seconds = await redis.ttl(self.key)
            self.assertGreater(lock_ttl_seconds, self.seconds - 60)
            self.assertLessEqual(lock_ttl_seconds, self.seconds)

        self.assertFalse(await redis.exists(self.key))

    async def test_redis_lock_is_released_on_error(self):
        async def fail_while_locked() -> None:
            async with redis_lock(self.key, self.seconds):
                raise ValueError

        with self.assertRaises(ValueError):
            await fail_while_locked()

        self.assertFalse(await get_redis().exists(self.key))

    async def test_redis_lock_with_redis_error(self):
        """
        A Redis error raises, unless the caller says what to do instead.

        A lock that could not be taken is not released either.
        """
        with mock.patch.object(Redis, "set", side_effect=RedisError):
            with self.assertRaises(RedisError):
                async with redis_lock(self.key, self.seconds):
                    pass

            with mock.patch.object(Redis, "delete", autospec=True) as redis_delete_mock:
                async with redis_lock(
                    self.key, self.seconds, locked_on_redis_error=True
                ) as is_locked:
                    self.assertTrue(is_locked)

                async with redis_lock(
                    self.key, self.seconds, locked_on_redis_error=False
                ) as is_locked:
                    self.assertFalse(is_locked)

                redis_delete_mock.assert_not_called()
