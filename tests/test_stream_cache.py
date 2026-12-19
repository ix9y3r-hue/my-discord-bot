import asyncio
import os
import tempfile
import time
import unittest
from unittest import mock

os.environ.setdefault("BOT_DATA_DIR", tempfile.mkdtemp())

try:
    import main  # noqa: E402
except ModuleNotFoundError:
    main = None

URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


@unittest.skipIf(main is None, "bot dependencies (yt-dlp/Flask) are not installed")
class StreamCacheTests(unittest.TestCase):
    def setUp(self):
        main._stream_cache.clear()
        self.track = {"title": "Song", "webpage": URL}
        # The embedding probe is a network call; keep these tests offline.
        patcher = mock.patch.object(main, "youtube_embeddable_sync", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_second_resolve_uses_cache_without_calling_ytdlp(self):
        stream = {"url": "https://rr1.googlevideo.com/a", "local_file": False}
        download = mock.Mock(return_value=stream)
        with mock.patch.object(main, "youtube_is_paused", return_value=False), \
                mock.patch.object(main, "download_youtube_audio", download):
            first = asyncio.run(main.resolve_youtube_stream(dict(self.track)))
            second = asyncio.run(main.resolve_youtube_stream(dict(self.track)))
        self.assertEqual(first["url"], second["url"])
        self.assertEqual(download.call_count, 1)
        self.assertIsNot(first, second)

    def test_cache_hit_works_even_while_youtube_is_paused(self):
        main.cache_stream(self.track, {"url": "https://rr1.googlevideo.com/a"})
        with mock.patch.object(main, "youtube_is_paused", return_value=True):
            result = asyncio.run(main.resolve_youtube_stream(dict(self.track)))
        self.assertEqual(result["url"], "https://rr1.googlevideo.com/a")

    def test_expired_entry_is_dropped(self):
        main.cache_stream(self.track, {"url": "https://rr1.googlevideo.com/a"})
        video_id = main.youtube_video_id(URL)
        stored_at, stream = main._stream_cache[video_id]
        main._stream_cache[video_id] = (stored_at - 10_000, stream)
        self.assertIsNone(main.get_cached_stream(self.track))
        self.assertNotIn(video_id, main._stream_cache)

    def test_local_files_and_disabled_cache_are_not_stored(self):
        main.cache_stream(self.track, {"url": "/tmp/x/a.webm", "local_file": True})
        self.assertEqual(main._stream_cache, {})
        with mock.patch.dict(os.environ, {"YT_STREAM_CACHE_TTL_SECONDS": "0"}):
            main.cache_stream(self.track, {"url": "https://rr1.googlevideo.com/a"})
        self.assertEqual(main._stream_cache, {})

    def test_oldest_entry_is_evicted_beyond_the_limit(self):
        for index in range(main.STREAM_CACHE_MAX_ENTRIES + 3):
            track = {"webpage": f"https://www.youtube.com/watch?v={index:011d}"}
            main.cache_stream(track, {"url": f"https://rr1.googlevideo.com/{index}"})
        self.assertEqual(len(main._stream_cache), main.STREAM_CACHE_MAX_ENTRIES)
        self.assertIsNone(main.get_cached_stream({"webpage": f"https://www.youtube.com/watch?v={0:011d}"}))

    def test_failed_playback_evicts_the_cached_url(self):
        main.cache_stream(self.track, {"url": "https://rr1.googlevideo.com/a"})
        main.evict_cached_stream(self.track)
        self.assertIsNone(main.get_cached_stream(self.track))

    def test_timing_log_line_is_written(self):
        stream = {"url": "https://rr1.googlevideo.com/a", "local_file": False}
        with mock.patch.object(main, "youtube_is_paused", return_value=False), \
                mock.patch.object(main, "download_youtube_audio", mock.Mock(return_value=stream)), \
                self.assertLogs(main.logger, level="INFO") as logs:
            asyncio.run(main.resolve_youtube_stream(dict(self.track)))
        self.assertTrue(any("YT_RESOLVE" in line and "clients=web_embedded" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
