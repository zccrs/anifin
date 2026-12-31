"""Config read-modify-write must be atomic across concurrent writers."""
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import config as C
import engine


class ConfigAtomicityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = patch.object(C, "CFG_PATH", str(Path(self.tmp.name) / "config.json"))
        p.start()
        self.addCleanup(p.stop)

    def test_update_does_not_lose_concurrent_patch(self):
        C.patch({"follow": [{"id": "w1", "name": "A"}]})
        entered = threading.Event()

        def mutator(cur):
            entered.set()
            time.sleep(0.1)
            return cur

        t = threading.Thread(target=C.update, args=(mutator,))
        t.start()
        self.assertTrue(entered.wait(2))
        C.patch({"follow": [{"id": "w1", "name": "A"}, {"id": "w2", "name": "B"}]})
        t.join(2)
        self.assertFalse(t.is_alive())
        self.assertEqual([x["id"] for x in C.load()["follow"]], ["w1", "w2"])

    def test_engine_save_merges_follow_changes_with_concurrent_follow_patch(self):
        C.patch({"follow": [{"id": "w1", "name": "A"}]})
        before = C.load()
        after = C.load()
        after["follow"][0]["last_check"] = 123456
        self.assertNotEqual(before["follow"], after["follow"])
        # 引擎运行期间用户新增追番 w2
        C.patch({"follow": [{"id": "w1", "name": "A"}, {"id": "w2", "name": "B"}]})
        engine.save_engine_changes(before, after)
        follow = C.load()["follow"]
        self.assertEqual([x["id"] for x in follow], ["w1", "w2"])
        self.assertEqual(follow[0].get("last_check"), 123456)
        self.assertEqual(follow[1].get("name"), "B")

    def test_engine_save_does_not_resurrect_removed_follow(self):
        C.patch({"follow": [{"id": "w1", "name": "A"}]})
        before = C.load()
        after = C.load()
        after["follow"][0]["last_check"] = 999
        self.assertNotEqual(before["follow"], after["follow"])
        # 引擎运行期间用户删除了 w1
        C.patch({"follow": []})
        engine.save_engine_changes(before, after)
        self.assertEqual(C.load()["follow"], [])

    def test_engine_save_does_not_restore_deleted_follow_field(self):
        """回归：已有追番的字段被并发删除后，引擎保存不能用旧快照写回（5c220f46 残留）。"""
        C.patch({"follow": [{"id": "w1", "name": "A",
                             "source_groups": {"1": "G1"}}]})
        before = C.load()
        after = C.load()
        after["follow"][0]["source_groups"] = {"1": "G2"}
        after["follow"][0]["last_check"] = 999
        self.assertNotEqual(before["follow"], after["follow"])
        # 引擎运行期间用户删除了 w1 的 source_groups 字段
        C.patch({"follow": [{"id": "w1", "name": "A"}]})
        engine.save_engine_changes(before, after)
        follow = C.load()["follow"]
        self.assertEqual(len(follow), 1)
        self.assertNotIn("source_groups", follow[0])
        self.assertEqual(follow[0].get("last_check"), 999)
        self.assertEqual(follow[0].get("name"), "A")

    def test_engine_save_does_not_restore_deleted_nested_follow_field(self):
        """回归：嵌套字典中的子字段被并发删除后，也不能被引擎变更后的旧字典整体写回。"""
        C.patch({"follow": [{"id": "w1", "name": "A",
                             "source_groups": {"1": "G1", "2": "G2"}}]})
        before = C.load()
        after = C.load()
        after["follow"][0]["source_groups"]["2"] = "G3"
        self.assertNotEqual(before["follow"], after["follow"])
        # 引擎运行期间用户删除了第 1 季来源偏好，保留第 2 季
        C.patch({"follow": [{"id": "w1", "name": "A",
                             "source_groups": {"2": "G2"}}]})
        engine.save_engine_changes(before, after)
        follow = C.load()["follow"]
        self.assertEqual(follow[0].get("source_groups"), {"2": "G3"})

    def test_download_source_season_preserves_concurrent_config_change(self):
        import download_manager as DM
        import library
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        meta = Path(td.name) / "meta"
        rel = "动漫/2026年-春季番/Test (2026)"
        (meta / rel).mkdir(parents=True)
        work = {"id": "w1", "title": "Test", "library": "动漫", "path": rel,
                "seasons": [{"season": 1, "episodes": [{"ep": 1}]}]}
        C.patch({"meta_dir": str(meta)})
        side = [{"title": "[G1] Test - 01", "release_title": "[G1] Test - 01",
                 "magnet": "magnet:?xt=urn:btih:" + "a" * 40,
                 "infohash": "a" * 40, "score": 100, "season": 1, "episode": 1,
                 "source": "mikan", "quality": {"group": "G1"}}]
        task = {"hash": "a" * 40, "work": "w1", "season": 1, "ep": 1, "title": "Test"}

        def add_and_patch(cfg, args, log=None):
            # 模拟保存期间另一处写入配置
            C.patch({"follow": [{"id": "w9", "name": "并发加入"}]})
            return {"ok": True, "task": dict(task)}

        cfg = C.load()
        with patch.object(library, "get", return_value=work), \
             patch.object(DM.DS, "sources_for_work", return_value=side), \
             patch.object(DM.BUS, "expand_and_persist", return_value=False), \
             patch.object(engine, "add_video_download", side_effect=add_and_patch):
            r = DM.download_source_season(cfg, "w1", season=1, source="mikan",
                                          group="G1", log=lambda *a: None)
        self.assertTrue(r["ok"], r)
        saved = C.load()
        self.assertEqual([x["id"] for x in saved["follow"]], ["w9"])
        self.assertEqual([t.get("hash") for t in saved["tasks"]], ["a" * 40])

    def test_repair_bili_history_preserves_concurrent_config_change(self):
        import engine as E
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        strm = Path(td.name) / "S03E01.strm"
        strm.write_text("http://example.test/v/115/m1~f123/x.mp4", encoding="utf-8")
        record = {"work": "w1", "season": 3, "ep": 1, "status": "done",
                  "bili_job": "bili-w1-3-1", "bili_kind": "115",
                  "bili_mount_id": "m1", "bili_cid": "root",
                  "bili_dir_parts": ["动漫", "测试作品 (2026)", "Season 03"],
                  "bili_ep": {"ep_id": 101, "cid": 201}, "strm": str(strm)}
        C.patch({"meta_dir": td.name, "history": [record]})
        cfg = C.load()

        class Adapter:
            def __init__(self):
                self.tree = {
                    "root": [{"id": "anime", "name": "动漫", "dir": True}],
                    "anime": [{"id": "series", "name": "测试作品 (2026)", "dir": True}],
                    "series": [{"id": "season", "name": "Season 03", "dir": True}],
                    "season": [{"id": "f123", "name": "测试作品 - S03E01.mp4", "dir": False}],
                }

            def entries(self, parent):
                return self.tree.get(parent, [])

            def rename(self, fid, name):
                pass

        work = {"id": "w1", "title": "测试作品", "year": "2026", "tmdb": "1",
                "library": "动漫", "path": "动漫/2026年-秋季番/测试作品 (2026)"}

        def playurl_and_patch(*a, **kw):
            # 模拟重命名期间另一处写入配置
            C.patch({"follow": [{"id": "w9", "name": "并发加入"}]})
            return {"height": 1080, "codecs": "avc1.640032"}

        with patch.object(E.library, "get", return_value=work), \
             patch.object(E.video_manager.VideoManager, "cloud_adapter",
                          return_value=Adapter()), \
             patch.object(E.vbili, "playurl", side_effect=playurl_and_patch), \
             patch.object(E, "_write_strm", return_value=str(strm)):
            result = E.repair_bili_history_name(cfg, "w1", 3, 1, log=lambda *a: None)
        self.assertTrue(result["ok"])
        saved = C.load()
        self.assertEqual([x["id"] for x in saved["follow"]], ["w9"])
        hist = [h for h in saved["history"] if h.get("bili_job") == "bili-w1-3-1"]
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0].get("bili_filename"), result["filename"])


if __name__ == "__main__":
    unittest.main()
