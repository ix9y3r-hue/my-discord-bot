import asyncio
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

    def test_soundcloud_only_never_contacts_piped(self):
        with mock.patch.object(main, "search_piped_youtube") as piped, \
                mock.patch.object(main, "extract_info", side_effect=RuntimeError("x")), \
                mock.patch.object(main, "find_named_fallback", return_value=None):
            with self.assertRaises(ValueError):
                asyncio.run(main.find_track("song", soundcloud_only=True))
        piped.assert_not_called()

    def test_unavailable_video_does_not_pause_youtube(self):
        error = RuntimeError("Video unavailable. This content isn't available")
        self.assertFalse(main.looks_like_youtube_block(error))
        real = RuntimeError("Sign in to confirm you\u2019re not a bot")
        self.assertTrue(main.looks_like_youtube_block(real))


if __name__ == "__main__":
    unittest.main()
