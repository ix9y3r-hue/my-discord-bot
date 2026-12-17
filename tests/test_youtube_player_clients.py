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
class YoutubePlayerClientsTests(unittest.TestCase):
    def test_default_includes_login_free_clients(self):
        with mock.patch.dict(os.environ, {"YTDLP_YOUTUBE_CLIENTS": ""}):
            clients = main.youtube_player_clients()
        self.assertEqual(clients[:3], ["mweb", "tv", "web_safari"])
        self.assertIn("tv_samsung", clients)
        self.assertIn("visionos", clients)

    def test_env_override(self):
        with mock.patch.dict(os.environ, {"YTDLP_YOUTUBE_CLIENTS": " tv_samsung , web "}):
            self.assertEqual(main.youtube_player_clients(), ["tv_samsung", "web"])


if __name__ == "__main__":
    unittest.main()
