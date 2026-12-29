import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import main as A


class BiliSourceLinkTests(unittest.TestCase):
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
                     patch.object(A.video_manager.VideoManager, "existing_video_map",
                                  return_value=video_map), \
                     patch.object(A.library, "_work_root", return_value=str(meta / rel)):
                    with urllib.request.urlopen(
                            f"http://127.0.0.1:{server.server_port}/api/work?id=w1",
                            timeout=5) as resp:
                        payload = json.load(resp)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
            ep = payload["work"]["seasons"][0]["episodes"][0]
            self.assertEqual(ep["sources"][0]["quality"]["up"], "樱眠未醒")
            self.assertEqual(ep["videos"][0]["source_page_url"],
                             "https://www.bilibili.com/video/BV1test")


if __name__ == "__main__":
    unittest.main()
