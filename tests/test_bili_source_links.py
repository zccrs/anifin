import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import main as A


class BiliSourceLinkTests(unittest.TestCase):
    def test_stale_ugc_sidecars_rebuild_all_pages_and_create_missing_episode(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "meta"
            rel = "动漫/作品"
            season_dir = root / rel / "Season 01"
            season_dir.mkdir(parents=True)
            side_items = []
            for ep in list(range(1, 6)) + list(range(7, 13)):
                old = {"source": "bilibili", "release_title": f"旧单P {ep}",
                       "bili_ep": {"bvid": f"BVold{ep}", "page": None, "cid": 0}}
                (season_dir / f"S01E{ep:02d}.ugc.sources.json").write_text(json.dumps({
                    "season": 1, "episode": ep, "sources": [old, {"source": "other", "title": "保留"}]
                }), encoding="utf-8")
                side_items.append({**old, "season": 1, "episode": ep})
            found = {(1, ep): [{"source": "bilibili", "release_title": f"新12P {ep}",
                               "bili_ep": {"bvid": "BV1ynWm6qExv", "page": ep,
                                           "cid": 9000 + ep, "ep_id": 0}}
                              for _ in [0]] for ep in range(1, 13)}
            work = {"id": "witch", "title": "世界最强的魔女",
                    "seasons": [{"season": 1, "episodes": [{"ep": ep} for ep in range(1, 13)]}]}
            with patch.object(A.vbili, "collect_for_work", return_value=(found, [])) as collect:
                A.bili_ugc_sources.clear_cache()
                written = A.bili_ugc_sources.expand_and_persist(
                    work, "", side_items, str(root), rel)
            self.assertEqual(written, 12)
            self.assertEqual(collect.call_count, 1)
            for ep in range(1, 13):
                path = season_dir / f"S01E{ep:02d}.ugc.sources.json"
                obj = json.loads(path.read_text(encoding="utf-8"))
                bili = [s for s in obj["sources"] if s.get("source") == "bilibili"]
                # c_469nqj additive-only refresh: E06 had no old sidecar,
                # all other episodes must keep both the stale UGC row and the new
                # parsed UGC row (deleting the old row must fail this test).
                self.assertEqual(len(bili), 1 if ep == 6 else 2)
                new_rows = [s for s in bili
                            if (s.get("bili_ep") or {}).get("bvid") == "BV1ynWm6qExv"]
                self.assertEqual(len(new_rows), 1)
                self.assertEqual(new_rows[0]["bili_ep"], {"bvid": "BV1ynWm6qExv", "page": ep,
                                                          "cid": 9000 + ep, "ep_id": 0})
                self.assertEqual(new_rows[0]["release_title"], f"新12P {ep}")
                if ep != 6:
                    old_rows = [s for s in bili
                                if (s.get("bili_ep") or {}).get("bvid") == f"BVold{ep}"]
                    self.assertEqual(len(old_rows), 1)
                    self.assertEqual(old_rows[0]["release_title"], f"旧单P {ep}")
                    self.assertEqual(old_rows[0]["bili_ep"],
                                     {"bvid": f"BVold{ep}", "page": None, "cid": 0})
                    self.assertTrue(any(s.get("source") == "other" for s in obj["sources"]))
            self.assertTrue((season_dir / "S01E06.ugc.sources.json").is_file())
            A.bili_ugc_sources.clear_cache()

    def test_source_page_url_bilibili_never_degrades_to_search(self):
        self.assertEqual(A._source_page_url("bilibili", "测试作品"), "")

    def test_sidecar_page_url_prefers_concrete_page_and_bili_ep(self):
        srcs = [
            {"source": "bilibili", "release_title": "测试作品 第1话",
             "page_url": "https://www.bilibili.com/bangumi/play/ep123"},
            {"source": "bilibili", "release_title": "测试作品 4K修复 第1话",
             "quality": {"group": "B站", "up": "樱眠未醒"},
             "page_url": "https://www.bilibili.com/video/BV1test"},
            {"source": "bilibili", "release_title": "无链接视频",
             "bili_ep": {"bvid": "BV1fallback", "ep_id": 0}},
        ]
        self.assertEqual(
            A._sidecar_page_url(srcs, "测试作品 4K修复 第1话", "bilibili"),
            "https://www.bilibili.com/video/BV1test")
        self.assertEqual(
            A._sidecar_page_url(srcs, "不存在的标题", "bilibili", "B站"),
            "https://www.bilibili.com/bangumi/play/ep123")
        self.assertEqual(
            A._sidecar_page_url([{"source": "bilibili", "bili_ep": {"bvid": "BV1only"}}], "", "bilibili"),
            "https://www.bilibili.com/video/BV1only")

    def test_work_detail_video_uses_sidecar_page_url_and_exposes_up(self):
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td) / "meta"
            rel = "动漫/2026年-秋季番/作品 (2026)"
            d = meta / rel / "Season 01"
            d.mkdir(parents=True)
            title = "作品 4K修复 第1话"
            (d / "作品 - S01E01.sources.json").write_text(json.dumps({
                "schema": 1, "season": 1, "episode": 1, "default_index": 0,
                "sources": [{
                    "source": "bilibili", "release_title": title,
                    "page_url": "https://www.bilibili.com/video/BV1test",
                    "direct": True, "episode": 1, "score": 20000,
                    "quality": {"platform": "bilibili", "group": "B站", "up": "樱眠未醒"},
                    "bili_ep": {"ep": 1, "bvid": "BV1test", "author": "樱眠未醒"},
                }],
            }, ensure_ascii=False), encoding="utf-8")
            work = {
                "id": "w1", "title": "作品", "path": rel, "library": "动漫",
                "year": "2026", "tmdb": "", "local": True,
                "seasons": [{"season": 1, "episodes": [{"ep": 1, "name": "第1集"}]}],
            }
            video_map = {(1, 1): {
                "path": str(meta / rel / "Season 01" / "S01E01 - 樱眠未醒.mkv"),
                "name": "S01E01 - 樱眠未醒.mkv", "size": 1,
                "videos": [{"name": "S01E01 - 樱眠未醒.mkv", "size": 1,
                            "path": str(meta / rel / "Season 01" / "S01E01 - 樱眠未醒.mkv")}],
            }}
            history = [{"work": "w1", "season": 1, "ep": 1, "status": "done",
                        "source": "bilibili", "name": title, "title": title}]
            server = A.ThreadingHTTPServer(("127.0.0.1", 0), A.H)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.object(A.C, "CFG_PATH", str(Path(td) / "config.json")), \
                     patch.object(A.C, "load", return_value={
                         "meta_dir": str(meta), "follow": [], "tasks": [], "history": history,
                         "sources": {}}), \
                     patch.object(A.library, "get", return_value=work), \
                     patch.object(A.library, "catalog_entry", return_value=None), \
                     patch.object(A.library, "attach_series_fields"), \
                     patch.object(A.library, "attach_season_meta"), \
                     patch.object(A.ML, "META_ROOT", str(Path(td) / "builtin")), \
                     patch.object(A.ML, "BUILTIN_ROOT", str(Path(td) / "builtin")), \
                     patch.object(A.library, "BUILTIN_DIR", str(Path(td) / "builtin")), \
                     patch("platforms.for_work", return_value=[]), \
                     patch.object(A.video_manager.VideoManager, "_scan_strm_existing_videos",
                                  side_effect=lambda _work, out: out.update(video_map)), \
                     patch.object(A.library, "_work_root", return_value=str(meta / rel)):
                    with urllib.request.urlopen(
                            f"http://127.0.0.1:{server.server_port}/api/work?id=w1",
                            timeout=5) as resp:
                        payload = json.load(resp)
                    deadline = time.time() + 3
                    while time.time() < deadline:
                        with urllib.request.urlopen(
                                f"http://127.0.0.1:{server.server_port}/api/work?id=w1",
                                timeout=5) as resp:
                            payload = json.load(resp)
                        if payload["work"]["seasons"][0]["episodes"][0].get("videos"):
                            break
                        time.sleep(0.02)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
            ep = payload["work"]["seasons"][0]["episodes"][0]
            self.assertEqual(ep["sources"][0]["quality"]["up"], "樱眠未醒")
            self.assertEqual(ep["videos"][0]["source_page_url"],
                             "https://www.bilibili.com/video/BV1test")

    def test_work_detail_is_local_only_and_does_not_expand_stale_ugc_sidecar(self):
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td) / "meta"
            rel = "动漫/2026年-秋季番/分P作品 (2026)"
            season_dir = meta / rel / "Season 01"
            season_dir.mkdir(parents=True)
            old_source = {
                "source": "bilibili", "episode": 1,
                "release_title": "[4K] 第1集 分P合集", "direct": True,
                "page_url": "https://www.bilibili.com/video/BVmultipart",
                "quality": {"group": "B站", "up": "测试UP"},
                "bili_ep": {"ep": 1, "ep_id": 0, "cid": 0, "bvid": "BVmultipart"},
            }
            (season_dir / "分P作品 - S01E01.sources.json").write_text(json.dumps({
                "schema": 1, "season": 1, "episode": 1, "default_index": 0,
                "sources": [old_source],
            }, ensure_ascii=False), encoding="utf-8")
            work = {
                "id": "multipart-work", "title": "分P作品", "path": rel,
                "library": "动漫", "year": "2026", "local": True,
                "seasons": [{"season": 1, "episodes": [{"ep": i} for i in range(1, 11)]}],
            }
            server = A.ThreadingHTTPServer(("127.0.0.1", 0), A.H)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            A.bili_ugc_sources.clear_cache()
            try:
                with patch.object(A.C, "CFG_PATH", str(Path(td) / "config.json")), \
                     patch.object(A.C, "load", return_value={
                         "meta_dir": str(meta), "follow": [], "tasks": [], "history": [],
                         "sources": {"bilibili": {"cookies": "test-cookie"}}}), \
                     patch.object(A.library, "get", return_value=work), \
                     patch.object(A.library, "catalog_entry", return_value=None), \
                     patch.object(A.library, "attach_series_fields"), \
                     patch.object(A.library, "attach_season_meta"), \
                     patch.object(A.ML, "META_ROOT", str(Path(td) / "builtin")), \
                     patch.object(A.ML, "BUILTIN_ROOT", str(Path(td) / "builtin")), \
                     patch.object(A.library, "BUILTIN_DIR", str(Path(td) / "builtin")), \
                     patch("platforms.for_work", return_value=[]), \
                     patch.object(A.video_manager.VideoManager, "_iter_target_records",
                                  side_effect=AssertionError("detail must not list cloud directories")), \
                     patch.object(A.bili_ugc_sources, "expand_and_persist",
                                  side_effect=AssertionError("detail must not refresh Bilibili")) as expand, \
                     patch.object(A.vbili, "collect_for_work",
                                  side_effect=AssertionError("detail must not collect Bilibili")) as collect, \
                     patch.object(A.library, "_work_root", return_value=str(meta / rel)):
                    with urllib.request.urlopen(
                            f"http://127.0.0.1:{server.server_port}/api/work?id=multipart-work",
                            timeout=5) as resp:
                        payload = json.load(resp)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
                A.bili_ugc_sources.clear_cache()
            eps = payload["work"]["seasons"][0]["episodes"]
            self.assertEqual(len(eps), 10)
            self.assertEqual(eps[0]["sources"][0]["bili_ep"]["cid"], 0)
            self.assertTrue(all("videos" not in ep for ep in eps))
            expand.assert_not_called()
            collect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
