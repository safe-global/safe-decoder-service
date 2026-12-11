# SPDX-License-Identifier: FSL-1.1-MIT
from unittest import IsolatedAsyncioTestCase, mock
from uuid import uuid4

from redis.asyncio import Redis
from redis.asyncio.lock import Lock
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

        async with redis_lock(self.key, self.seconds) as is_lock_taken:
            self.assertTrue(is_lock_taken)

            async with redis_lock(self.key, self.seconds) as is_lock_taken_again:
                self.assertFalse(is_lock_taken_again)
            self.assertTrue(await redis.exists(self.key))

            lock_ttl_seconds = await redis.ttl(self.key)
            self.assertGreater(lock_ttl_seconds, self.seconds - 60)
            self.assertLessEqual(lock_ttl_seconds, self.seconds)

        self.assertFalse(await redis.exists(self.key))

    async def test_redis_lock_is_released_on_error(self):
        """The lock is released when the context raises."""

        async def fail_while_locked() -> None:
            async with redis_lock(self.key, self.seconds):
                raise ValueError

        with self.assertRaises(ValueError):
            await fail_while_locked()

        self.assertFalse(await get_redis().exists(self.key))

    async def test_redis_lock_is_not_released_by_its_previous_holder(self):
        """A lock that expired and was taken again is kept by its new holder."""
        redis = get_redis()

        async with redis_lock(self.key, self.seconds) as is_lock_taken:
            self.assertTrue(is_lock_taken)
            # The lock expired and another context took it
            await redis.set(self.key, "another_holder", ex=self.seconds)

        self.assertTrue(await redis.exists(self.key))

    async def test_redis_lock_that_expired(self):
        """A context whose lock expired ends without an error."""
        redis = get_redis()

        async with redis_lock(self.key, self.seconds) as is_lock_taken:
            self.assertTrue(is_lock_taken)
            await redis.delete(self.key)

        self.assertFalse(await redis.exists(self.key))

    async def test_redis_lock_with_redis_error(self):
        """
        A Redis error raises, unless the caller asks to run without the lock.

        A context that runs without the lock does not release it.
        """
        with (
            mock.patch.object(Redis, "set", side_effect=RedisError),
            mock.patch.object(Lock, "release", autospec=True) as lock_release_mock,
        ):
            with self.assertRaises(RedisError):
                async with redis_lock(self.key, self.seconds):
                    pass

            async with redis_lock(
                self.key, self.seconds, proceed_on_redis_error=True
            ) as is_lock_taken:
                self.assertTrue(is_lock_taken)

            lock_release_mock.assert_not_awaited()

    async def test_redis_lock_with_redis_error_and_context_error(self):
        """An error of a context that runs without the lock is not linked to the Redis one."""

        async def fail_without_lock() -> None:
            async with redis_lock(self.key, self.seconds, proceed_on_redis_error=True):
                raise ValueError

        with (
            mock.patch.object(Redis, "set", side_effect=RedisError),
            self.assertRaises(ValueError) as raised_error,
        ):
            await fail_without_lock()

        self.assertIsNone(raised_error.exception.__context__)

    async def test_redis_lock_with_release_error(self):
        """A lock that cannot be released does not fail its context, and expires."""
        redis = get_redis()

        with mock.patch.object(Lock, "release", side_effect=RedisError):
            async with redis_lock(self.key, self.seconds) as is_lock_taken:
                self.assertTrue(is_lock_taken)

        lock_ttl_seconds = await redis.ttl(self.key)
        self.assertGreater(lock_ttl_seconds, 0)
        self.assertLessEqual(lock_ttl_seconds, self.seconds)
