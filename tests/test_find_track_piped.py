import asyncio
import json
import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("BOT_DATA_DIR", tempfile.mkdtemp())

try:
    import main  # noqa: E402
except ModuleNotFoundError as exc:  # CI installs only discord.py; skip when yt-dlp/Flask are absent
    main = None
    _MISSING = str(exc)


@unittest.skipIf(main is None, "bot dependencies (yt-dlp/Flask) are not installed")
class PipedSearchFallbackTests(unittest.TestCase):
    def test_blocked_youtube_search_uses_piped_before_soundcloud(self):
        piped = {
            "webpage": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "title": "Song",
            "api_base": "https://pipedapi.example",
        }
        with mock.patch.object(main, "youtube_is_paused", return_value=True), \
                mock.patch.object(main, "search_piped_youtube", return_value=piped):
            track = asyncio.run(main.find_track("song"))
        self.assertEqual(track["piped_fallback"], "true")
        self.assertEqual(track["webpage"], piped["webpage"])

    def test_title_search_keeps_alternate_youtube_results_for_retry(self):
        entries = [
            {"id": "dQw4w9WgXcQ", "title": "First result"},
            {"id": "JdbcecVG0x0", "title": "Second result"},
            {"id": "UWdAbVBKKw0", "title": "Third result"},
        ]
        with mock.patch.object(main, "youtube_is_paused", return_value=False), \
                mock.patch.object(main, "extract_info", new=mock.AsyncMock(return_value={"entries": entries})):
            track = asyncio.run(main.find_track("song name"))
        self.assertEqual(track["webpage"], "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        candidate = main.next_youtube_candidate(track)
        self.assertEqual(candidate["webpage"], "https://www.youtube.com/watch?v=JdbcecVG0x0")
        self.assertEqual(json.loads(candidate["youtube_candidates"])[0]["webpage"],
                         "https://www.youtube.com/watch?v=UWdAbVBKKw0")

    def test_soundcloud_only_marks_track_and_never_contacts_piped(self):
        with mock.patch.object(main, "youtube_is_paused", return_value=False), \
                mock.patch.object(main, "extract_info", new=mock.AsyncMock(return_value={
                    "entries": [{"title": "SC song", "webpage_url": "https://soundcloud.com/artist/song"}]
                })), \
                mock.patch.object(main, "search_piped_youtube") as piped, \
                mock.patch.object(main, "find_named_fallback") as fallback:
            track = asyncio.run(main.find_track("song", soundcloud_only=True))
        self.assertEqual(track["soundcloud_only"], "true")
        piped.assert_not_called()
        fallback.assert_not_called()

    def test_soundcloud_only_never_contacts_piped(self):
        with mock.patch.object(main, "search_piped_youtube") as piped, \
                mock.patch.object(main, "extract_info", side_effect=RuntimeError("x")), \
                mock.patch.object(main, "find_named_fallback", return_value=None):
            with self.assertRaises(ValueError):
                asyncio.run(main.find_track("song", soundcloud_only=True))
        piped.assert_not_called()

    def test_title_fallback_search_does_not_use_cookies(self):
        result = {"entries": [{
            "id": "dQw4w9WgXcQ",
            "title": "Song",
            "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        }]}
        extract = mock.AsyncMock(return_value=result)
        with mock.patch.object(main, "extract_info", new=extract):
            asyncio.run(main.find_named_fallback("Song", prefer_soundcloud=False))
        self.assertFalse(extract.call_args.kwargs["use_youtube_cookies"])

    def test_unavailable_video_does_not_pause_youtube(self):
        error = RuntimeError("Video unavailable. This content isn't available")
        self.assertFalse(main.looks_like_youtube_block(error))
        real = RuntimeError("Sign in to confirm you\u2019re not a bot")
        self.assertTrue(main.looks_like_youtube_block(real))


if __name__ == "__main__":
    unittest.main()
