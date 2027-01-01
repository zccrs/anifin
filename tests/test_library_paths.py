import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import jelly


class LibraryPathsTest(unittest.TestCase):
    def test_reconcile_preserves_library_and_adds_before_removing(self):
        calls = []
        def request(url, token, method="GET", body=None, **kwargs):
            calls.append((url, method, body))
            if method == "GET":
                return 200, [{"Name": "Anifin·我的追番", "Locations": ["/media/anif/user_meta/动漫"]}]
            return 204, ""
        with patch.object(jelly, "_req", side_effect=request):
            r = jelly.book_library("http://jf", "key", "Anifin·我的追番",
                                   ["/media/anif/user_meta/动漫/2025年-夏季番"])
        self.assertTrue(r["ok"])
        self.assertEqual([c[1] for c in calls], ["GET", "POST", "DELETE"])
        self.assertIn("/VirtualFolders/Paths", calls[1][0])
        self.assertEqual(calls[1][2]["Path"], "/media/anif/user_meta/动漫/2025年-夏季番")
        self.assertIn("/VirtualFolders/Paths?", calls[2][0])

    def test_path_order_does_not_change_library(self):
        with patch.object(jelly, "_req", return_value=(200, [
            {"Name": "Anifin·追番", "Locations": ["/a", "/b"]}
        ])) as req:
            self.assertTrue(jelly.book_library("http://jf", "key", "Anifin·追番", ["/b", "/a"])["ok"])
            self.assertEqual(req.call_count, 1)

    def test_reconcile_path_update_passes_timeout(self):
        calls = []

        def request(url, token, method="GET", body=None, **kwargs):
            calls.append((method, kwargs.get("timeout")))
            if method == "GET":
                return 200, [{"Name": "Anifin·追番", "Locations": ["/old"]}]
            return 204, ""

        with patch.object(jelly, "_req", side_effect=request):
            result = jelly.book_library("http://jf", "key", "Anifin·追番",
                                        ["/new"], timeout=600)
        self.assertTrue(result["ok"])
        self.assertEqual(calls, [("GET", 600), ("POST", 600), ("DELETE", 600)])

    def test_failed_add_does_not_remove_old_path(self):
        def request(url, token, method="GET", body=None, **kwargs):
            if method == "GET":
                return 200, [{"Name": "Anifin·追番", "Locations": ["/old"]}]
            if method == "POST":
                raise RuntimeError("failed")
            self.fail("old path removed after failed addition")
        with patch.object(jelly, "_req", side_effect=request):
            with self.assertRaises(RuntimeError):
                jelly.book_library("http://jf", "key", "Anifin·追番", ["/new"])

    def test_create_library_defers_refresh_until_batch_is_complete(self):
        calls = []

        def request(url, token, method="GET", body=None, **kwargs):
            calls.append((url, method, kwargs.get("timeout")))
            if method == "GET":
                return 200, []
            return 204, ""

        with patch.object(jelly, "_req", side_effect=request):
            result = jelly.book_library("http://jf", "key", "2026年-十月",
                                        ["/quarter/2026年-秋季番"], timeout=37)
        self.assertTrue(result["ok"])
        self.assertEqual(len(calls), 2)
        self.assertIn("refreshLibrary=false", calls[1][0])
        self.assertEqual(calls[1][2], 37)


if __name__ == "__main__":
    unittest.main()
