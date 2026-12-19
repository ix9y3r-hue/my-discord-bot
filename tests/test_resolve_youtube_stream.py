import asyncio
import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("BOT_DATA_DIR", tempfile.mkdtemp())

try:
    import main  # noqa: E402
except ModuleNotFoundError:  # optional deps (yt-dlp/Flask) missing
    main = None


@unittest.skipIf(main is None, "bot dependencies (yt-dlp/Flask) are not installed")
class ResolveYoutubeStreamTests(unittest.TestCase):
    def setUp(self):
        main._stream_cache.clear()
        self.original_cookie_profiles = main.YOUTUBE_COOKIE_PROFILES
        main.YOUTUBE_COOKIE_PROFILES = []
        self.addCleanup(setattr, main, "YOUTUBE_COOKIE_PROFILES", self.original_cookie_profiles)
        self.track = {"title": "Song", "webpage": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}

    def run_resolve(self, **patches):
        with mock.patch.object(main, "youtube_is_paused", return_value=patches.get("paused", False)), \
                mock.patch.object(main, "download_youtube_audio", patches.get("download", mock.Mock())), \
                mock.patch.object(main, "get_piped_audio_stream", patches.get("piped", mock.Mock())):
            return asyncio.run(main.resolve_youtube_stream(self.track))

    def test_preferred_cookie_is_not_used_on_successful_title_search(self):
        stream = {"url": "https://example/audio", "local_file": False}
        profile = {"id": "2", "path": "/tmp/preferred-cookies.txt"}
        download = mock.Mock(return_value=stream)
        with mock.patch.object(main, "YOUTUBE_COOKIE_PROFILES", [profile]), \
                mock.patch.object(main, "preferred_youtube_cookie_profile", return_value=profile):
            result = self.run_resolve(download=download)
        self.assertEqual(result["url"], stream["url"])
        self.assertEqual(download.call_count, 1)
        self.assertNotIn("cookiefile", download.call_args.args[1])

    def test_title_search_retries_same_video_with_cookies_after_bot_check(self):
        stream = {"url": "/tmp/audio.webm", "local_file": True, "local_media_dir": "/tmp/audio"}
        cookie_options = {"cookiefile": "/tmp/test-cookies.txt", "format": "bestaudio/best"}
        download = mock.Mock(
            side_effect=[RuntimeError("Sign in to confirm you're not a bot"), stream]
        )
        with mock.patch.object(main, "YOUTUBE_COOKIE_PROFILES", [{"id": "1", "path": "/tmp/test-cookies.txt"}]), \
                mock.patch.object(main, "preferred_youtube_cookie_profile", return_value=None), \
                mock.patch.object(main, "save_preferred_cookie_id") as save_preference, \
                mock.patch.object(main, "pause_youtube") as pause:
            result = self.run_resolve(download=download)
        self.assertEqual(result["url"], stream["url"])
        self.assertEqual(download.call_count, 2)
        first_options = download.call_args_list[0].args[1]
        retry_options = download.call_args_list[1].args[1]
        self.assertNotIn("cookiefile", first_options)
        self.assertEqual(retry_options.get("cookiefile"), "/tmp/test-cookies.txt")
        self.assertFalse(download.call_args_list[1].kwargs["force_download"])
        pause.assert_not_called()
        save_preference.assert_called_once_with(main.YOUTUBE_COOKIE_PREFERENCE_FILE, "1")

    def test_cookie_profiles_rotate_immediately_and_successful_profile_is_remembered(self):
        stream = {"url": "/tmp/audio.webm", "local_file": True, "local_media_dir": "/tmp/audio"}
        download = mock.Mock(side_effect=[
            RuntimeError("Sign in to confirm you're not a bot"),
            RuntimeError("HTTP Error 403"),
            stream,
        ])
        profiles = [
            {"id": "1", "path": "/tmp/cookies-one.txt"},
            {"id": "2", "path": "/tmp/cookies-two.txt"},
        ]
        with mock.patch.object(main, "YOUTUBE_COOKIE_PROFILES", profiles), \
                mock.patch.object(main, "preferred_youtube_cookie_profile", return_value=None), \
                mock.patch.object(main, "save_preferred_cookie_id") as save_preference:
            result = self.run_resolve(download=download)
        self.assertEqual(result["url"], stream["url"])
        self.assertEqual(download.call_count, 3)
        self.assertEqual(download.call_args_list[1].args[1]["cookiefile"], "/tmp/cookies-one.txt")
        self.assertEqual(download.call_args_list[2].args[1]["cookiefile"], "/tmp/cookies-two.txt")
        save_preference.assert_called_once_with(main.YOUTUBE_COOKIE_PREFERENCE_FILE, "2")

    def test_force_local_download_uses_cookies_for_title_results(self):
        stream = {"url": "/tmp/audio.webm", "local_file": True, "local_media_dir": "/tmp/audio"}
        cookie_options = {"cookiefile": "/tmp/test-cookies.txt", "format": "bestaudio/best"}
        self.track["force_local_download"] = "true"
        download = mock.Mock(return_value=stream)
        with mock.patch.object(main, "YOUTUBE_COOKIE_PROFILES", [{"id": "1", "path": "/tmp/test-cookies.txt"}]):
            self.run_resolve(download=download)
        options = download.call_args.args[1]
        self.assertEqual(options.get("cookiefile"), "/tmp/test-cookies.txt")
        self.assertTrue(download.call_args.kwargs["force_download"])


    def test_direct_youtube_link_uses_cookies_when_configured(self):
        stream = {"url": "https://example/audio", "local_file": False}
        cookie_options = {"cookiefile": "/tmp/test-cookies.txt", "format": "bestaudio/best"}
        self.track["requested_direct_youtube"] = "true"
        download = mock.Mock(return_value=stream)
        with mock.patch.object(main, "YOUTUBE_COOKIE_PROFILES", [{"id": "1", "path": "/tmp/test-cookies.txt"}]):
            self.run_resolve(download=download)
        options = download.call_args.args[1]
        self.assertEqual(options.get("cookiefile"), "/tmp/test-cookies.txt")

    def test_ytdlp_success_returns_stream_without_piped(self):
        stream = {"url": "https://example/audio", "local_file": False}
        piped = mock.Mock()
        result = self.run_resolve(download=mock.Mock(return_value=stream), piped=piped)
        self.assertEqual(result["url"], stream["url"])
        piped.assert_not_called()
        self.assertNotIn("piped_fallback", self.track)

    def test_local_file_is_tracked_for_cleanup(self):
        stream = {"url": "/tmp/x/audio.webm", "local_file": True, "local_media_dir": "/tmp/x"}
        self.run_resolve(download=mock.Mock(return_value=stream))
        self.assertEqual(self.track["local_media_dir"], "/tmp/x")
        self.assertEqual(self.track["local_media_file"], "/tmp/x/audio.webm")

    def test_ytdlp_failure_falls_back_to_piped(self):
        piped_stream = {"url": "https://piped/audio", "api_base": "https://pipedapi.example"}
        result = self.run_resolve(
            download=mock.Mock(side_effect=RuntimeError("HTTP Error 403")),
            piped=mock.Mock(return_value=piped_stream),
        )
        self.assertEqual(result["url"], "https://piped/audio")
        self.assertEqual(self.track["piped_fallback"], "true")
        self.assertEqual(self.track["piped_api"], "https://pipedapi.example")

    def test_both_failing_raises_original_error(self):
        with self.assertRaises(RuntimeError) as ctx:
            self.run_resolve(
                download=mock.Mock(side_effect=RuntimeError("HTTP Error 403")),
                piped=mock.Mock(return_value=None),
            )
        self.assertIn("403", str(ctx.exception))

    def test_second_client_stage_runs_only_after_the_first_fails(self):
        stream = {"url": "https://example/audio", "local_file": False}
        download = mock.Mock(side_effect=[RuntimeError("Requested format is not available"), stream])
        result = self.run_resolve(download=download)
        self.assertEqual(result["url"], stream["url"])
        stages = [call.args[1]["extractor_args"]["youtube"]["player_client"] for call in download.call_args_list]
        self.assertEqual(stages, [["default"], ["web_embedded"]])

    def test_first_client_stage_success_skips_the_second(self):
        stream = {"url": "https://example/audio", "local_file": False}
        download = mock.Mock(return_value=stream)
        self.run_resolve(download=download)
        self.assertEqual(download.call_count, 1)

    def test_bot_check_without_cookies_does_not_try_the_second_stage(self):
        download = mock.Mock(side_effect=RuntimeError("Sign in to confirm you're not a bot"))
        with mock.patch.object(main, "YOUTUBE_COOKIE_PROFILES", []), \
                mock.patch.object(main, "pause_youtube") as pause, \
                self.assertRaises(RuntimeError):
            self.run_resolve(download=download, piped=mock.Mock(return_value=None))
        self.assertEqual(download.call_count, 1)
        pause.assert_called_once()

    def test_paused_youtube_skips_ytdlp(self):
        download = mock.Mock()
        with self.assertRaises(RuntimeError):
            self.run_resolve(paused=True, download=download)
        download.assert_not_called()


if __name__ == "__main__":
    unittest.main()
