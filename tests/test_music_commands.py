import unittest

from music_commands import parse_track_request


class MusicCommandParserTests(unittest.TestCase):
    def test_explicit_youtube_command_removes_source_marker(self):
        self.assertEqual(
            parse_track_request("ي شيلة الاختبار"),
            ("شيلة الاختبار", False),
        )

    def test_explicit_soundcloud_command_is_soundcloud_only(self):
        self.assertEqual(
            parse_track_request("س شيلة الاختبار"),
            ("شيلة الاختبار", True),
        )

    def test_empty_youtube_command_is_detected(self):
        self.assertEqual(parse_track_request("ي"), ("", False))

    def test_empty_soundcloud_command_is_detected(self):
        self.assertEqual(parse_track_request("س"), ("", True))

    def test_plain_song_request_keeps_existing_default_behavior(self):
        self.assertEqual(
            parse_track_request("شيلة الاختبار"),
            ("شيلة الاختبار", False),
        )


if __name__ == "__main__":
    unittest.main()
