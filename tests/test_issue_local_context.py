import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import community


class IssueLocalContextTests(unittest.TestCase):
    def _work(self):
        return {"id": "wid123", "title": "测试番", "year": "2026",
                "path": "动漫/2026年-秋季番/测试番 (2026)", "quarters": ["2026年-秋季番"],
                "plot": "本地总简介", "rating": "8.1", "tmdb": "123",
                "seasons": [{"season": 2, "episodes": [
                    {"ep": 3, "name": "本地集名", "plot": "本地集简介", "aired": "2026-10-15",
                     "rating": "8.5", "thumb": "Season 02/x-thumb.jpg", "sources": [{"source": "mikan"}]}]}]}

    def test_poster_context_includes_local_image(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "work"
            root.mkdir()
            (root / "poster.webp").write_bytes(b"RIFF" + b"0" * 4 + b"WEBP" + b"1" * 50)
            work = self._work()
            with patch("library.get", return_value=work), \
                    patch("library.catalog_entry", return_value=None), \
                    patch("library._work_root", return_value=str(root)):
                info, ev = community._local_issue_context("wid123", {"kind": "poster"}, td)
            self.assertIn("当前本地作品：测试番", info)
            self.assertEqual(len(ev), 1)
            self.assertTrue(ev[0]["ext"] == ".webp")
            self.assertTrue(ev[0]["raw"].startswith(b"RIFF"))

    def test_episode_context_includes_episode_fields_and_thumb(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "work"
            (root / "Season 02").mkdir(parents=True)
            (root / "Season 02" / "x-thumb.jpg").write_bytes(b"\xff\xd8\xff" + b"0" * 50)
            work = self._work()
            with patch("library.get", return_value=work), \
                    patch("library.catalog_entry", return_value=None), \
                    patch("library._work_root", return_value=str(root)):
                info, ev = community._local_issue_context(
                    "wid123", {"kind": "episode", "season": 2, "episode": 3}, td)
            self.assertIn("当前分集标题：本地集名", info)
            self.assertIn("当前分集简介：本地集简介", info)
            self.assertEqual(len(ev), 1)
            self.assertTrue(ev[0]["raw"].startswith(b"\xff\xd8\xff"))

    def test_draft_issue_appends_local_info_and_uploads_image(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "work"
            root.mkdir()
            (root / "poster.webp").write_bytes(b"RIFF" + b"0" * 4 + b"WEBP" + b"2" * 50)
            work = self._work()
            captured = {}
            with patch("library.get", return_value=work), \
                    patch("library.catalog_entry", return_value=None), \
                    patch("library._work_root", return_value=str(root)), \
                    patch.object(community, "_account", return_value={"token": "t", "login": "u"}):
                d = community.draft_issue("u", "纠错：测试番", "海报错了",
                                          work_id="wid123", target={"kind": "poster"}, meta_dir=td)
                self.assertIn("当前本地元数据", d["description"])
                self.assertIn("当前本地海报", d["description"])
                self.assertTrue(d["local_evidence"])

                def fake_upload(report, login, token):
                    return {e["sha256"]: "https://example.test/img.webp" for e in report.get("evidence", [])}

                def fake_api(path, token=None, method="GET", data=None):
                    if path.endswith("/issues"):
                        captured["body"] = data["body"]
                    return {"html_url": "https://example.test/issue/1", "number": 1}

                with patch.object(community, "_upload_evidence", side_effect=fake_upload), \
                        patch.object(community, "api", side_effect=fake_api):
                    r = community.submit("u", d["draft_id"], confirm=True)
                self.assertTrue(r["ok"])
                self.assertIn("## 当前本地文件截图", captured["body"])
                self.assertIn("https://example.test/img.webp", captured["body"])


if __name__ == "__main__":
    unittest.main()
