import unittest
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import main


class ChangelogTests(unittest.TestCase):
    def test_version_changelog_lists_current_and_history(self):
        with patch.object(main, "_app_version", return_value="2.1.65"):
            payload = main._version_changelog()
        self.assertEqual(payload["current_changelog"]["version"], "2.1.65")
        self.assertGreaterEqual(len(payload["changelog_history"]), 1)
        self.assertTrue(payload["current_changelog"]["changes"])

    def test_catalog_change_summary_names_added_changed_and_removed_works(self):
        previous = [
            {"path": "a", "title": "旧名", "seasons": [{"episodes": [1]}]},
            {"path": "gone", "title": "删除作品"},
        ]
        current = [
            {"path": "a", "title": "新名", "seasons": [{"episodes": [1, 2]}]},
            {"path": "new", "title": "新增作品"},
        ]
        summary = main._catalog_change_summary(previous, current, files=7)
        self.assertIn("新增 1 部", summary)
        self.assertIn("修改 1 部", summary)
        self.assertIn("删除 1 部", summary)
        self.assertIn("更改 7 个文件", summary)
        self.assertIn("新增作品", summary)
        self.assertIn("删除作品", summary)
        self.assertIn("新名", summary)

    def test_catalog_change_summary_reports_file_changes_without_catalog_diff(self):
        summary = main._catalog_change_summary([], [], files=3)
        self.assertIn("新增 0 部", summary)
        self.assertIn("修改 0 部", summary)
        self.assertIn("删除 0 部", summary)
        self.assertIn("更改 3 个文件", summary)

    def test_legacy_meta_job_gets_truthful_chinese_explanation(self):
        summary = main._meta_job_changelog({"title": "abc123", "done": 9})
        self.assertIn("元数据版本 abc123", summary)
        self.assertIn("9 个文件变更", summary)
        self.assertIn("无法还原具体作品、季度或分集差异", summary)

    def test_meta_job_keeps_real_catalog_diff(self):
        expected = "新增 1 部；修改 0 部；删除 0 部。"
        self.assertEqual(main._meta_job_changelog({"changelog": expected}), expected)


if __name__ == "__main__":
    unittest.main()
