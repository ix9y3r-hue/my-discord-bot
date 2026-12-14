import unittest
from unittest.mock import patch

import youtube_piped


class PipedInstanceRegistryTests(unittest.TestCase):
    def test_registry_parser_returns_valid_api_urls_and_cdn_flags(self):
        registry = """
| Instance Name | Instance API URL | Instance Location(s) | CDN | Registered Users |
| --- | --- | --- | --- | --- |
| official | [https://pipedapi.example.org](https://pipedapi.example.org) | EU | Yes | |
| no-cdn | [https://api.no-cdn.example.net](https://api.no-cdn.example.net) | EU | No | |
| unsafe | [http://api.insecure.example](http://api.insecure.example) | EU | Yes | |
"""
        self.assertEqual(
            youtube_piped._parse_instance_registry(registry),
            [
                ("https://pipedapi.example.org", True),
                ("https://api.no-cdn.example.net", False),
            ],
        )

    def test_registry_parser_accepts_official_plain_markdown_table(self):
        # This is the format published by TeamPiped: table rows do not start
        # with a leading pipe character.
        registry = """
Instance Name | Instance API URL | Instance Location(s) | CDN | Registered Users
--- | --- | --- | --- | ---
kavin.rocks (Official) | https://pipedapi.kavin.rocks | US, IN | Yes | badge
leptons.xyz | https://pipedapi.leptons.xyz | AT | Yes | badge
privacy.com.de | https://piped-api.privacy.com.de | DE | No | badge
"""
        self.assertEqual(
            youtube_piped._parse_instance_registry(registry),
            [
                ("https://pipedapi.kavin.rocks", True),
                ("https://pipedapi.leptons.xyz", True),
                ("https://piped-api.privacy.com.de", False),
            ],
        )

    def test_registry_parser_deduplicates_api_urls(self):
        registry = """
| Name | API | Locations | CDN |
| --- | --- | --- | --- |
| one | https://api.example.org | EU | Yes |
| duplicate | https://api.example.org | EU | Yes |
"""
        self.assertEqual(
            youtube_piped._parse_instance_registry(registry),
            [("https://api.example.org", True)],
        )


class PipedMediaValidationTests(unittest.TestCase):
    def test_video_id_requires_a_real_youtube_host(self):
        self.assertIsNone(youtube_piped.extract_video_id("Radioactive"))
        self.assertIsNone(
            youtube_piped.extract_video_id(
                "https://example.com/watch?v=AbCdEf12345"
            )
        )
        self.assertEqual(
            youtube_piped.extract_video_id(
                "https://www.youtube.com/watch?v=AbCdEf12345"
            ),
            "AbCdEf12345",
        )

    def test_private_and_local_api_hosts_are_rejected(self):
        for value in (
            "https://localhost",
            "https://127.0.0.1",
            "https://10.0.0.2",
            "https://192.168.1.1",
            "https://metadata.google.internal",
        ):
            self.assertIsNone(youtube_piped._validated_api_url(value))

    def test_media_url_is_allowed_when_it_matches_response_proxy_url(self):
        with patch("youtube_piped._assert_public_https_url", return_value=True):
            self.assertTrue(
                youtube_piped._media_host_is_from_instance(
                    "https://media-cdn.example.net/audio?token=secret",
                    "https://api.piped.example.org",
                    "https://media-cdn.example.net",
                )
            )

    def test_media_url_is_rejected_when_it_does_not_match_response_proxy_url(self):
        self.assertFalse(
            youtube_piped._media_host_is_from_instance(
                "https://attacker.example.net/audio?token=secret",
                "https://api.piped.example.org",
                "https://media-cdn.example.net",
            )
        )

    def test_media_url_is_rejected_when_proxy_url_is_missing(self):
        # A last-two-label domain check is unsafe for public suffixes such
        # as .com.de; the documented proxyUrl must be present.
        self.assertFalse(
            youtube_piped._media_host_is_from_instance(
                "https://cdn.privacy.com.de/audio",
                "https://piped-api.privacy.com.de",
            )
        )

    def test_get_audio_stream_uses_documented_proxy_url(self):
        api_base = "https://api.piped.example.org"
        payload = {
            "title": "Test track",
            "proxyUrl": "https://media-cdn.example.net",
            "audioStreams": [
                {
                    "bitrate": 128000,
                    "mimeType": "audio/mp4",
                    "videoOnly": False,
                    "url": "https://media-cdn.example.net/audio?token=secret",
                }
            ],
        }
        with (
            patch("youtube_piped._api_urls", return_value=[api_base]),
            patch("youtube_piped._request_json", return_value=payload),
            patch("youtube_piped._assert_public_https_url", return_value=True),
        ):
            stream = youtube_piped.get_audio_stream(
                "https://www.youtube.com/watch?v=AbCdEf12345"
            )
        self.assertIsNotNone(stream)
        self.assertEqual(
            stream["url"],
            "https://media-cdn.example.net/audio?token=secret",
        )
        self.assertEqual(stream["api_base"], api_base)

    def test_stream_failure_log_identifies_stage_without_signed_query(self):
        api_base = "https://pipedapi.example.org"
        with (
            patch("youtube_piped._api_urls", return_value=[api_base]),
            patch(
                "youtube_piped._request_json",
                side_effect=OSError("request https://media.example.net/audio?token=secret failed"),
            ),
        ):
            with self.assertLogs(
                "discord_music_bot.youtube_piped", level="WARNING"
            ) as captured:
                result = youtube_piped.get_audio_stream(
                    "https://www.youtube.com/watch?v=AbCdEf12345"
                )
        self.assertIsNone(result)
        rendered = "\n".join(captured.output)
        self.assertIn("stream", rendered.lower())
        self.assertIn("pipedapi.example.org", rendered)
        self.assertNotIn("token=secret", rendered)


class PipedSearchRegressionTests(unittest.TestCase):
    def test_search_accepts_relative_watch_url_and_uploader_name(self):
        api = "https://pipedapi.example.org"
        payload = {
            "items": [{
                "url": "/watch?v=AbCdEf12345",
                "type": "stream",
                "title": "Regression track",
                "uploaderName": "Uploader Name",
            }]
        }
        with (
            patch("youtube_piped._api_urls", return_value=[api]),
            patch("youtube_piped._request_json", return_value=payload),
        ):
            result = youtube_piped.search_video("Regression track")
        self.assertIsNotNone(result)
        self.assertEqual(result["video_id"], "AbCdEf12345")
        self.assertEqual(result["uploader"], "Uploader Name")

    def test_search_shuts_executor_down_without_waiting_for_other_instances(self):
        api = "https://pipedapi.example.org"
        payload = {"items": [{
            "url": "/watch?v=AbCdEf12345",
            "type": "stream",
            "title": "Fast result",
        }]}
        real_executor = youtube_piped.concurrent.futures.ThreadPoolExecutor
        shutdown_calls = []

        class ExecutorSpy:
            def __init__(self, *args, **kwargs):
                self._executor = real_executor(*args, **kwargs)

            def submit(self, *args, **kwargs):
                return self._executor.submit(*args, **kwargs)

            def shutdown(self, wait=True, *, cancel_futures=False):
                shutdown_calls.append((wait, cancel_futures))
                return self._executor.shutdown(wait=wait, cancel_futures=cancel_futures)

        with (
            patch("youtube_piped._api_urls", return_value=[api]),
            patch("youtube_piped._request_json", return_value=payload),
            patch("youtube_piped.concurrent.futures.ThreadPoolExecutor", ExecutorSpy),
        ):
            result = youtube_piped.search_video("Fast result")
        self.assertIsNotNone(result)
        self.assertEqual(shutdown_calls, [(False, True)])


if __name__ == "__main__":
    unittest.main()
