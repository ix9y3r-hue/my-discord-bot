import os
import tempfile
import unittest
from pathlib import Path

from youtube_local_download import cleanup_local_download, download_youtube_audio


class FakeYoutubeDL:
    def __init__(self, options, *, produce_file=True):
        self.options = options
        self.produce_file = produce_file
        self.download_calls = []
        self.closed = False

    def extract_info(self, url, download=False, process=True):
        self.download_calls.append((url, download, process))
        if not self.produce_file:
            return {"id": "video123", "title": "Test audio"}
        return {"id": "video123", "title": "Test audio"}

    def process_ie_result(self, info, download=True):
        self.download_calls.append(("process_ie_result", download))
        if not download:
            return info
        if not self.produce_file:
            return info
        output = self.options["outtmpl"].replace("%(id)s", "video123").replace("%(ext)s", "webm")
        Path(output).write_bytes(b"test-audio")
        return {
            **info,
            "requested_downloads": [{"filepath": output, "format_id": "251"}],
        }

    def close(self):
        self.closed = True


class YoutubeLocalDownloadTests(unittest.TestCase):
    def test_downloads_with_yt_dlp_and_returns_a_local_file(self):
        instances = []

        def factory(options):
            instance = FakeYoutubeDL(options)
            instances.append(instance)
            return instance

        result = download_youtube_audio(
            "https://www.youtube.com/watch?v=AbCdEf12345",
            {"cookiefile": "/private/cookies.txt", "js_runtimes": {"deno": {}}},
            ydl_factory=factory,
        )
        try:
            self.assertEqual(result["title"], "Test audio")
            self.assertTrue(result["local_file"])
            self.assertTrue(os.path.isabs(result["url"]))
            self.assertEqual(Path(result["url"]).read_bytes(), b"test-audio")
            self.assertEqual(instances[0].download_calls, [
                ("https://www.youtube.com/watch?v=AbCdEf12345", False, False),
                ("process_ie_result", False),
                ("process_ie_result", True),
            ])
            self.assertEqual(instances[0].options["cookiefile"], "/private/cookies.txt")
            self.assertEqual(instances[0].options["js_runtimes"], {"deno": {}})
            self.assertTrue(instances[0].options["nopart"])
            self.assertTrue(instances[0].options["noplaylist"])
            self.assertTrue(instances[0].closed)
        finally:
            cleanup_local_download(result["local_media_dir"])

        self.assertFalse(os.path.exists(result["local_media_dir"]))

    def test_non_live_returns_stream_url_without_downloading(self):
        class FakeStreamingYoutubeDL(FakeYoutubeDL):
            def process_ie_result(self, info, download=True):
                self.download_calls.append(("process_ie_result", download))
                if download:
                    raise AssertionError("stream-capable result must not be downloaded")
                return {
                    **info,
                    "url": "https://example.test/audio.webm",
                    "http_headers": {"User-Agent": "test-agent"},
                }

        instances = []

        def factory(options):
            instance = FakeStreamingYoutubeDL(options)
            instances.append(instance)
            return instance

        result = download_youtube_audio(
            "https://www.youtube.com/watch?v=AbCdEf12345",
            ydl_factory=factory,
        )
        self.assertEqual(result["url"], "https://example.test/audio.webm")
        self.assertEqual(result["http_headers"], {"User-Agent": "test-agent"})
        self.assertFalse(result["local_file"])
        self.assertTrue(result["stream_url"])
        self.assertNotIn(("process_ie_result", True), instances[0].download_calls)
        self.assertTrue(instances[0].closed)

    def test_force_local_download_overrides_available_direct_stream(self):
        class FakeStreamAndDownloadYoutubeDL(FakeYoutubeDL):
            def process_ie_result(self, info, download=True):
                self.download_calls.append(("process_ie_result", download))
                if not download:
                    return {
                        **info,
                        "url": "https://example.test/audio.webm",
                        "http_headers": {"User-Agent": "test-agent"},
                    }
                return super().process_ie_result(info, download=True)

        instances = []

        def factory(options):
            instance = FakeStreamAndDownloadYoutubeDL(options)
            instances.append(instance)
            return instance

        result = download_youtube_audio(
            "https://www.youtube.com/watch?v=AbCdEf12345",
            force_download=True,
            ydl_factory=factory,
        )
        try:
            self.assertTrue(result["local_file"])
            self.assertTrue(os.path.isfile(result["url"]))
            self.assertEqual(instances[0].download_calls[-1], ("process_ie_result", True))
        finally:
            cleanup_local_download(result["local_media_dir"])

    def test_duration_limit_rejects_long_video_before_download(self):
        class LongYoutubeDL(FakeYoutubeDL):
            def extract_info(self, url, download=False, process=True):
                self.download_calls.append((url, download, process))
                return {"id": "long123", "title": "Too long", "duration": 9000}

        with self.assertRaisesRegex(ValueError, "duration exceeds"):
            download_youtube_audio(
                "https://www.youtube.com/watch?v=AbCdEf12345",
                ydl_factory=LongYoutubeDL,
            )

    def test_size_limit_is_passed_to_ytdlp_and_checked_before_download(self):
        class LargeYoutubeDL(FakeYoutubeDL):
            def extract_info(self, url, download=False, process=True):
                self.download_calls.append((url, download, process))
                return {
                    "id": "large123",
                    "title": "Too large",
                    "filesize_approx": 200 * 1024 * 1024,
                }

        with self.assertRaisesRegex(ValueError, "size exceeds"):
            download_youtube_audio(
                "https://www.youtube.com/watch?v=AbCdEf12345",
                ydl_factory=LargeYoutubeDL,
            )

    def test_live_stream_is_returned_directly_without_downloading(self):
        class FakeLiveYoutubeDL(FakeYoutubeDL):
            def extract_info(self, url, download=False, process=True):
                self.download_calls.append((url, download, process))
                return {
                    "id": "live123",
                    "title": "Live test",
                    "is_live": True,
                    "live_status": "is_live",
                }

            def process_ie_result(self, info, download=True):
                self.assertion_download = download
                self.download_calls.append(("process_ie_result", download))
                return {
                    **info,
                    "url": "https://example.test/live.m3u8",
                    "http_headers": {"User-Agent": "test-agent"},
                }

        instances = []

        def factory(options):
            instance = FakeLiveYoutubeDL(options)
            instances.append(instance)
            return instance

        result = download_youtube_audio(
            "https://www.youtube.com/watch?v=AbCdEf12345",
            ydl_factory=factory,
        )
        self.assertEqual(result["url"], "https://example.test/live.m3u8")
        self.assertTrue(result["live_stream"])
        self.assertFalse(result["local_file"])
        self.assertNotIn("local_media_dir", result)
        self.assertFalse(instances[0].assertion_download)
        self.assertTrue(instances[0].closed)

    def test_missing_output_fails_and_cleans_temporary_directory(self):
        created = []

        def factory(options):
            created.append(os.path.dirname(options["outtmpl"]))
            return FakeYoutubeDL(options, produce_file=False)

        with self.assertRaisesRegex(RuntimeError, "without producing"):
            download_youtube_audio(
                "https://www.youtube.com/watch?v=AbCdEf12345",
                ydl_factory=factory,
            )
        self.assertEqual(len(created), 1)
        self.assertFalse(os.path.exists(created[0]))

    def test_rejects_non_http_input_before_creating_a_directory(self):
        with self.assertRaises(ValueError):
            download_youtube_audio("javascript:alert(1)", ydl_factory=FakeYoutubeDL)

    def test_cleanup_is_idempotent(self):
        with tempfile.TemporaryDirectory() as root:
            target = os.path.join(root, "download")
            os.mkdir(target)
            Path(target, "audio.webm").write_bytes(b"audio")
            cleanup_local_download(target)
            cleanup_local_download(target)
            self.assertFalse(os.path.exists(target))


if __name__ == "__main__":
    unittest.main()
