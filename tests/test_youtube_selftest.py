import asyncio
import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("BOT_DATA_DIR", tempfile.mkdtemp())

try:
    import main  # noqa: E402
except ModuleNotFoundError:
    main = None


@unittest.skipIf(main is None, "bot dependencies (yt-dlp/Flask) are not installed")
class SelftestTests(unittest.TestCase):
    def test_failure_is_logged_not_raised(self):
        with mock.patch.object(main, "find_track", side_effect=ValueError("boom")):
            with self.assertLogs(main.logger, level="INFO") as logs:
                asyncio.run(main.run_youtube_selftest("song"))
        text = "\n".join(logs.output)
        self.assertIn("SELFTEST failed: ValueError: boom", text)
        self.assertIn("SELFTEST done", text)

    def test_selftest_requires_explicit_enable_flag(self):
        with mock.patch.dict(os.environ, {"YT_SELFTEST_QUERY": "song"}, clear=True):
            self.assertEqual(main.configured_youtube_selftest_query(), "")
        with mock.patch.dict(os.environ, {
            "YT_SELFTEST_QUERY": "song",
            "YT_SELFTEST_ENABLE": "1",
        }, clear=True):
            self.assertEqual(main.configured_youtube_selftest_query(), "song")

    def test_memory_helper_never_raises(self):
        current, peak = main.cgroup_memory_mb()
        self.assertIsInstance(current, str)
        self.assertIsInstance(peak, str)


if __name__ == "__main__":
    unittest.main()
