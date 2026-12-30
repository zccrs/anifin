import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import video_manager


class BiliDuplicateStrmTests(unittest.TestCase):
    def test_same_115_fid_in_overlay_and_meta_roots_maps_once(self):
        with tempfile.TemporaryDirectory() as td:
            upper = Path(td) / "upper"
            meta = Path(td) / "meta"
            work = {"id": "w123456", "title": "测试作品", "year": "2026",
                    "library": "动漫", "path": "动漫/2026年-秋季番/测试作品 (2026)"}
            fname = "测试作品 - S01E01.mp4"
            url = "http://example.test/v/115/m1~f123/测试作品%20-%20S01E01.mp4"
            for root in (upper, meta):
                d = root / work["path"] / "Season 01"
                d.mkdir(parents=True)
                (d / "测试作品 - S01E01.strm").write_text(url, encoding="utf-8")
            cfg = {"meta_dir": str(meta),
                   "video_target": {"mount_id": "m1", "type": "115", "cid": "root",
                                    "virtual": "/115/视频"}}
            with patch("meta_layout.USER_LAYER_ROOT", str(upper)), \
                 patch("meta_layout.META_ROOT", str(meta)):
                result = video_manager.VideoManager(cfg).existing_video_map(work)
            videos = result[(1, 1)]["videos"]
            self.assertEqual([v["name"] for v in videos], [fname])


if __name__ == "__main__":
    unittest.main()
