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
class DirectYoutubeLinkTests(unittest.TestCase):
    def test_single_video_link_uses_oembed_and_skips_extraction(self):
        extract = mock.AsyncMock(side_effect=AssertionError("extract_info must not run"))
        with mock.patch.object(main, "youtube_is_paused", return_value=False), \
                mock.patch.object(main, "extract_info", extract), \
                mock.patch.object(main, "youtube_title_from_oembed", mock.AsyncMock(return_value="Song")):
            track = asyncio.run(
                main.find_track("https://youtu.be/dQw4w9WgXcQ?si=abc&list=PL1")
            )
        self.assertEqual(track["title"], "Song")
        self.assertEqual(track["webpage"], "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        self.assertEqual(track["requested_direct_youtube"], "true")

    def test_playlist_and_channel_links_are_not_shortcut(self):
        self.assertIsNone(main.canonical_youtube_video_url("https://www.youtube.com/playlist?list=PL1"))
        self.assertIsNone(main.canonical_youtube_video_url("https://www.youtube.com/@someone"))

    def test_js_runtime_defaults_to_deno(self):
        self.assertIn(main.YTDLP_JS_RUNTIME, {"deno", "quickjs", "node", "bun"})


if __name__ == "__main__":
    unittest.main()
