import tempfile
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

    def test_catalog_change_summary_normalizes_file_count_inputs(self):
        for value, expected in ((None, 0), ("4", 4), (-3, 0), ("invalid", 0)):
            with self.subTest(value=value):
                summary = main._catalog_change_summary([], [], files=value)
                self.assertIn(f"更改 {expected} 个文件", summary)
        self.assertIn("更改 0 个文件", main._catalog_change_summary([], []))

    def test_legacy_meta_job_gets_truthful_chinese_explanation(self):
        summary = main._meta_job_changelog({"title": "abc123", "done": 9})
        self.assertIn("元数据版本 abc123", summary)
        self.assertIn("更改 9 个文件", summary)
        self.assertIn("无法还原具体作品、季度或分集差异", summary)

    def test_meta_job_adds_file_count_to_existing_summary_when_missing(self):
        expected = "新增 1 部；修改 0 部；删除 0 部。"
        summary = main._meta_job_changelog({"changelog": expected, "done": "6"})
        self.assertEqual(summary, "新增 1 部；修改 0 部；删除 0 部；更改 6 个文件。")

    def test_meta_job_replaces_negative_file_count_in_existing_summary(self):
        existing = "新增 0 部；修改 0 部；删除 0 部；更改 -2 个文件。"
        summary = main._meta_job_changelog({"changelog": existing, "done": 5})
        self.assertEqual(summary, "新增 0 部；修改 0 部；删除 0 部；更改 5 个文件。")
        self.assertNotIn("-2 个文件", summary)

        summary = main._meta_job_changelog({"changelog": existing, "done": -1})
        self.assertIn("更改 0 个文件", summary)
        self.assertNotIn("-2 个文件", summary)

    def test_meta_job_preserves_existing_file_count_and_normalizes_legacy_done(self):
        existing = "新增 1 部；修改 0 部；删除 0 部；更改 2 个文件。"
        self.assertEqual(main._meta_job_changelog({"changelog": existing, "done": 8}), existing)
        for value, expected in ((None, 0), ("invalid", 0), (-1, 0), ("4", 4)):
            with self.subTest(value=value):
                summary = main._meta_job_changelog({"title": "old", "done": value})
                self.assertIn(f"更改 {expected} 个文件", summary)

    def test_meta_job_total_works_prefers_stored_and_falls_back_for_legacy(self):
        self.assertEqual(main._meta_job_total_works({"total_works": 12}, fallback=99), 12)
        self.assertEqual(main._meta_job_total_works({"total_works": 0}, fallback=99), 0)
        self.assertEqual(main._meta_job_total_works({"title": "old"}, fallback=99), 99)
        self.assertEqual(main._meta_job_total_works({"total_works": "bad"}, fallback=7), 7)
        self.assertEqual(main._meta_job_total_works({"total_works": -3}, fallback=7), 7)
        self.assertEqual(main._meta_job_total_works(None, fallback="invalid"), 0)

    def test_after_meta_git_update_records_catalog_total_in_history(self):
        works = [{"path": "a", "title": "作品甲"}, {"path": "b", "title": "作品乙"}]
        with tempfile.TemporaryDirectory() as directory:
            jobs_path = str(Path(directory) / "meta_jobs.json")
            with patch.object(main.metajobs, "PATH", jobs_path), \
                 patch.object(main.metajobs, "record") as record, \
                 patch.object(main.library, "catalog", return_value=works), \
                 patch.object(main.library, "invalidate"), \
                 patch.object(main.events, "publish"), \
                 patch.object(main, "_sync_metadata_libraries"), \
                 patch.object(main.C, "load", return_value={}):
                main._after_meta_git_update({
                    "updated": True, "version": "abc123", "files": 0,
                })

        kwargs = record.call_args.kwargs
        self.assertEqual(kwargs["total_works"], 2)
        self.assertEqual(kwargs["done"], 0)
        self.assertIn("本次尚无上次目录快照", kwargs["changelog"])

    def test_after_meta_git_update_keeps_empty_snapshot_file_count_summary(self):
        for value, expected in ((None, 0), ("5", 5), ("invalid", 0), (-2, 0)):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                jobs_path = str(Path(directory) / "meta_jobs.json")
                with patch.object(main.metajobs, "PATH", jobs_path), \
                     patch.object(main.metajobs, "record") as record, \
                     patch.object(main.library, "catalog", return_value=[]), \
                     patch.object(main.library, "invalidate"), \
                     patch.object(main.events, "publish"), \
                     patch.object(main, "_sync_metadata_libraries"), \
                     patch.object(main.C, "load", return_value={}):
                    main._after_meta_git_update({
                        "updated": True, "version": "abc123", "files": value,
                    })

                self.assertTrue(record.called)
                kwargs = record.call_args.kwargs
                self.assertEqual(kwargs["done"], expected)
                self.assertEqual(kwargs["total_works"], 0)
                self.assertIn(f"涉及 {expected} 个文件", kwargs["changelog"])
                self.assertIn("本次尚无上次目录快照", kwargs["changelog"])


if __name__ == "__main__":
    unittest.main()
