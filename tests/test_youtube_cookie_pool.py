import json
import tempfile
import unittest
from pathlib import Path

from youtube_cookie_pool import (
    load_cookie_profiles,
    load_preferred_cookie_id,
    order_cookie_profiles,
    save_preferred_cookie_id,
)


COOKIE_TEXT = (
    "# Netscape HTTP Cookie File\n"
    ".youtube.com\tTRUE\t/\tTRUE\t0\tLOGIN_INFO\tredacted\n"
)


class YoutubeCookiePoolTests(unittest.TestCase):
    def test_loads_primary_and_numbered_profiles_without_exposing_values(self):
        with tempfile.TemporaryDirectory() as root:
            profiles = load_cookie_profiles(root, {
                "YOUTUBE_COOKIES": COOKIE_TEXT,
                "YOUTUBE_COOKIES_2": COOKIE_TEXT.replace("redacted", "other"),
                "YOUTUBE_COOKIES_3": "not a Netscape cookie file",
            })
            self.assertEqual([item["id"] for item in profiles], ["1", "2"])
            self.assertTrue(Path(profiles[0]["path"]).is_file())
            self.assertNotIn("redacted", str(profiles))

    def test_legacy_base64_is_used_when_primary_is_absent(self):
        import base64
        with tempfile.TemporaryDirectory() as root:
            profiles = load_cookie_profiles(root, {
                "YT_COOKIES_B64": base64.b64encode(COOKIE_TEXT.encode()).decode()
            })
            self.assertEqual([item["id"] for item in profiles], ["1"])

    def test_preferred_cookie_is_first_and_persists(self):
        with tempfile.TemporaryDirectory() as root:
            state_file = str(Path(root) / "preferred.json")
            profiles = [{"id": "1", "path": "one"}, {"id": "2", "path": "two"}]
            save_preferred_cookie_id(state_file, "2")
            preferred = load_preferred_cookie_id(state_file, {"1", "2"})
            self.assertEqual(preferred, "2")
            self.assertEqual(
                [item["id"] for item in order_cookie_profiles(profiles, preferred)],
                ["2", "1"],
            )
            self.assertEqual(
                json.loads(Path(state_file).read_text())["preferred_cookie_id"], "2"
            )

    def test_invalid_or_missing_preference_is_ignored(self):
        with tempfile.TemporaryDirectory() as root:
            state_file = str(Path(root) / "missing.json")
            self.assertIsNone(load_preferred_cookie_id(state_file, {"1"}))
            save_preferred_cookie_id(state_file, "9")
            self.assertIsNone(load_preferred_cookie_id(state_file, {"1"}))


if __name__ == "__main__":
    unittest.main()
