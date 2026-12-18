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
    def test_default_clients_do_not_need_a_po_token(self):
        with mock.patch.dict(os.environ, {"YTDLP_YOUTUBE_CLIENTS": ""}):
            clients = main.youtube_player_clients()
        self.assertEqual(clients, ["web_embedded", "default"])

    def test_env_override(self):
        with mock.patch.dict(os.environ, {"YTDLP_YOUTUBE_CLIENTS": " tv_samsung , web "}):
            self.assertEqual(main.youtube_player_clients(), ["tv_samsung", "web"])


if __name__ == "__main__":
    unittest.main()
