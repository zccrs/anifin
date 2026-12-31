import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import engine


class FakeAdapter:
    def __init__(self):
        self.tree = {
            "root": [{"id": "anime", "name": "动漫", "dir": True}],
            "anime": [{"id": "series", "name": "测试作品 (2026)", "dir": True}],
            "series": [{"id": "season", "name": "Season 03", "dir": True}],
            "season": [{"id": "f123", "name": "测试作品 - S03E01.mp4", "dir": False}],
        }
        self.renamed = []

    def entries(self, parent):
        return self.tree.get(parent, [])

    def rename(self, fid, name):
        self.renamed.append((fid, name))


class BiliHistoryRepairTests(unittest.TestCase):
    def test_relabels_existing_115_file_and_updates_history_and_strm(self):
        with tempfile.TemporaryDirectory() as td:
            strm = Path(td) / "S03E01.strm"
            strm.write_text("http://example.test/v/115/m1~f123/测试作品%20-%20S03E01.mp4",
                            encoding="utf-8")
            record = {"work": "w1", "season": 3, "ep": 1, "status": "done",
                      "bili_job": "bili-w1-3-1", "bili_kind": "115",
                      "bili_mount_id": "m1", "bili_cid": "root",
                      "bili_dir_parts": ["动漫", "测试作品 (2026)", "Season 03"],
                      "bili_ep": {"ep_id": 101, "cid": 201}, "strm": str(strm)}
            cfg = {"meta_dir": td, "history": [record]}
            adapter = FakeAdapter()
            work = {"id": "w1", "title": "测试作品", "year": "2026", "tmdb": "1",
                    "library": "动漫", "path": "动漫/2026年-秋季番/测试作品 (2026)"}
            def _run_update(fn):
                cur = {"history": [record]}
                fn(cur)
                return cur
            with patch.object(engine.library, "get", return_value=work), \
                 patch.object(engine.video_manager.VideoManager, "cloud_adapter", return_value=adapter), \
                 patch.object(engine.vbili, "playurl",
                              return_value={"height": 1080, "codecs": "avc1.640032"}), \
                 patch.object(engine, "_write_strm", return_value=str(strm)), \
                 patch.object(engine.C, "update", side_effect=_run_update) as upd:
                result = engine.repair_bili_history_name(cfg, "w1", 3, 1,
                                                         log=lambda *_: None)
            self.assertTrue(result["ok"])
            self.assertEqual(adapter.renamed,
                             [("f123", "测试作品 - S03E01 - B站官方 中字 1080p 8bit AVC.mp4")])
            self.assertEqual(record["bili_filename"], adapter.renamed[0][1])
            self.assertEqual(record["bili_variant"], "B站官方 中字 1080p 8bit AVC")
            upd.assert_called_once()


if __name__ == "__main__":
    unittest.main()
