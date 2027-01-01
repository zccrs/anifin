"""Quarter library creation stays bounded and handles ambiguous commits."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import jf_libraries
import jelly


class QuarterCreateTimeoutTest(unittest.TestCase):
    def setUp(self):
        self.name = "2026年-十月"
        self.path = "/media/anif/quarter-library/动漫/2026年-秋季番"

    def test_create_uses_short_timeout_and_disables_per_library_refresh(self):
        with patch.object(jelly, "_req", return_value=(204, None)) as req:
            result = jf_libraries._create_quarter_library(
                "http://jf", "key", self.name, [self.path], "mixed")
        self.assertTrue(result["ok"])
        args, kwargs = req.call_args
        self.assertEqual(kwargs["timeout"], 5)
        self.assertEqual(kwargs["method"], "POST")
        self.assertIn("refreshLibrary=false", args[0])

    def test_post_timeout_confirms_committed_library_and_continues(self):
        def fake_req(url, _key, method="GET", timeout=None, **_kwargs):
            if method == "POST":
                self.assertEqual(timeout, 5)
                raise TimeoutError("timed out")
            self.assertEqual(timeout, 5)
            return 200, [{"Name": self.name, "Locations": [self.path]}]

        with patch.object(jelly, "_req", side_effect=fake_req):
            result = jf_libraries._create_quarter_library(
                "http://jf", "key", self.name, [self.path], "mixed")
        self.assertTrue(result["ok"])
        self.assertTrue(result["confirmed_after_error"])

    def test_unconfirmed_timeout_stays_retryable(self):
        calls = []

        def fake_req(url, _key, method="GET", timeout=None, **_kwargs):
            calls.append((method, timeout))
            if method == "POST":
                raise TimeoutError("timed out")
            return 200, []

        with patch.object(jelly, "_req", side_effect=fake_req):
            with self.assertRaisesRegex(TimeoutError, "timed out"):
                jf_libraries._create_quarter_library(
                    "http://jf", "key", self.name, [self.path], "mixed")
        self.assertEqual(calls, [("POST", 5), ("GET", 5)])


if __name__ == "__main__":
    unittest.main()
