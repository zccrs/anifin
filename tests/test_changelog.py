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
        summary = main._catalog_change_summary(previous, current)
        self.assertIn("新增 1 部", summary)
        self.assertIn("修改 1 部", summary)
        self.assertIn("删除 1 部", summary)
        self.assertIn("新增作品", summary)
        self.assertIn("删除作品", summary)
        self.assertIn("新名", summary)


if __name__ == "__main__":
    unittest.main()
