import asyncio
import threading
import unittest
from unittest import mock

import main


class YtDlpSerializationTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_keeps_lock_until_worker_thread_finishes(self):
        started = threading.Event()
        release = threading.Event()

        def slow_worker():
            started.set()
            release.wait(timeout=3)
            return "finished"

        first = asyncio.create_task(
            main.run_ytdlp_serialized(slow_worker, timeout=0.05)
        )
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            with self.assertRaises(TimeoutError):
                await first

            self.assertTrue(main.ytdl_lock.locked())
            skipped_calls = []
            with self.assertRaises(TimeoutError):
                await main.run_ytdlp_serialized(
                    lambda: skipped_calls.append("overlap"), timeout=0.1
                )
            self.assertEqual(skipped_calls, [])

            second = asyncio.create_task(
                main.run_ytdlp_serialized(lambda: "second", timeout=1)
            )
            await asyncio.sleep(0.05)
            self.assertFalse(second.done())

            release.set()
            self.assertEqual(await second, "second")
            self.assertFalse(main.ytdl_lock.locked())
        finally:
            release.set()
            if not first.done():
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
