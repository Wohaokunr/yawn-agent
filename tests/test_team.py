import asyncio
import unittest

from yawn_agent.team import WorkerPool


class WorkerPoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_rechecks_limits_and_skips_only_saturated_keys(self):
        limits = 2, 1
        pool = WorkerPool(lambda: limits)
        started = []

        async def work(key, label):
            async with pool.slot(key):
                started.append(label)

        async with pool.slot("a"):
            first = asyncio.create_task(work("a", 1))
            second = asyncio.create_task(work("a", 2))
            await asyncio.sleep(0)
            async with pool.slot("b"):
                self.assertEqual(started, [])
                limits = 1, 2
            await asyncio.sleep(0)
            self.assertEqual(started, [])
        await asyncio.wait_for(asyncio.gather(first, second), 1)
        self.assertEqual(started, [1, 2])

    async def test_cancellation_while_queued_and_after_reservation(self):
        pool = WorkerPool(lambda: (1, 1))

        async def work():
            async with pool.slot("a"):
                self.fail("cancelled worker ran")

        async with pool.slot("a"):
            cancelled = asyncio.create_task(work())
            selected = asyncio.create_task(work())
            await asyncio.sleep(0)
            cancelled.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await cancelled
        selected.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await selected

        async def next_job():
            async with pool.slot("a"):
                return True

        self.assertTrue(await asyncio.wait_for(next_job(), 1))
