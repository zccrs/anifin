import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import meta_auto


class MetaAutoTests(unittest.TestCase):
    def test_parse_tmdb_season(self):
        page = '''<div class="card" >
        <div data-episode-number="3"></div>
        <div class="episode_title"><h3><a href="/x">新的标题</a></h3></div>
        <div class="overview"><p>新的简介</p></div>
        <span class="date">2026 年 12 月 20 日</span>
        <img src="https://image.tmdb.org/t/p/w227/a.jpg" /></div>'''
        rows = meta_auto.parse_tmdb_season(page, 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ep"], 3)
        self.assertEqual(rows[0]["name"], "新的标题")
        self.assertEqual(rows[0]["plot"], "新的简介")
        self.assertEqual(rows[0]["aired"], "2026-12-20")

    def test_sync_work_appends_new_episode_after_split_season(self):
        with tempfile.TemporaryDirectory() as td:
            work = {"id": "wid123456789", "title": "测试番", "year": "2026",
                    "path": "动漫/2026年-秋季番/测试番 (2026)",
                    "seasons": [
                        {"season": 1, "episodes": [{"ep": 1, "name": "A", "aired": "2026-10-01"}]},
                        {"season": 2, "episodes": [{"ep": 1, "name": "B", "aired": "2026-12-01"}]},
                    ]}
            root = Path(td) / work["path"]
            (root / "Season 01").mkdir(parents=True)
            (root / "Season 02").mkdir(parents=True)
            (root / "Season 02" / "测试番 - S02E01.strm").write_text("placeholder", encoding="utf-8")
            src = [
                {"season": 1, "ep": 1, "name": "A", "plot": "p1", "aired": "2026-10-01", "rating": "8", "img": ""},
                {"season": 1, "ep": 2, "name": "B", "plot": "p2", "aired": "2026-12-01", "rating": "8.5", "img": ""},
                {"season": 1, "ep": 3, "name": "C", "plot": "p3", "aired": "2026-12-08", "rating": "9", "img": ""},
            ]
            cfg = {"meta_dir": os.path.join(td, "user"), "auto_meta": {"enabled": True}}
            os.makedirs(cfg["meta_dir"], exist_ok=True)
            with patch.object(meta_auto.ML, "META_ROOT", td), \
                    patch.object(meta_auto.ML, "LOCAL_ROOT", td), \
                    patch.object(meta_auto, "_tmdb_fetch", return_value=src), \
                    patch.object(meta_auto, "_http_bytes", return_value=b""):
                added = meta_auto.sync_work(work, cfg, today="2026-12-10", log=lambda *_: None)
            self.assertEqual(added, 1)
            nfo = root / "Season 02" / "测试番 - S02E02.nfo"
            strm = root / "Season 02" / "测试番 - S02E02.strm"
            self.assertTrue(nfo.is_file())
            self.assertTrue(strm.is_file())
            text = nfo.read_text(encoding="utf-8")
            self.assertIn("new", "new")  # no-op sanity
            self.assertIn("<title>C</title>", text)
            self.assertIn("<aired>2026-12-08</aired>", text)
            self.assertIn("S02E02", strm.read_text(encoding="utf-8"))

    def test_bgm_fetch_prefers_high_confidence_resolver_mapping(self):
        work = {"title": "测试番", "year": "2026", "tmdb": "12345",
                "seasons": [{"season": 1, "episodes": [{"ep": 1, "aired": "2026-10-01"}]}]}
        eps = [{"sort": 1, "name": "第一集", "airdate": "2026-10-01"}]
        with patch("meta_refresh.resolve_bangumi_id", return_value=("987", "resolver_ok:sources_agree")) as rid, \
                patch("meta_refresh.match", side_effect=AssertionError("fallback match should not run")), \
                patch("bgm.episodes", return_value=eps) as ep:
            rows = meta_auto._bgm_fetch(work)
        rid.assert_called_once_with("12345")
        ep.assert_called_once_with(987)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "第一集")
        self.assertEqual(rows[0]["aired"], "2026-10-01")

    def test_bgm_fetch_falls_back_to_title_search_on_ambiguous_resolver(self):
        work = {"title": "测试番", "year": "2026", "tmdb": "12345", "seasons": [{"season": 1}]}
        eps = [{"sort": 2, "name": "第二集", "airdate": "2026-10-08"}]
        with patch("meta_refresh.resolve_bangumi_id", return_value=("", "resolver_ambiguous:conflict")), \
                patch("meta_refresh.match", return_value=({"id": 555}, 3)) as match, \
                patch("bgm.episodes", return_value=eps) as ep:
            rows = meta_auto._bgm_fetch(work)
        match.assert_called_once()
        ep.assert_called_once_with(555)
        self.assertEqual([r["ep"] for r in rows], [2])

    def test_bgm_fetch_skips_when_resolver_and_search_have_no_match(self):
        work = {"title": "无匹配", "year": "2026", "tmdb": "12345", "seasons": [{"season": 1}]}
        with patch("meta_refresh.resolve_bangumi_id", return_value=("", "resolver_low_confidence:weak")), \
                patch("meta_refresh.match", return_value=(None, 0)), \
                patch("bgm.episodes", side_effect=AssertionError("episodes should not be fetched")):
            self.assertEqual(meta_auto._bgm_fetch(work), [])

    def test_is_candidate_recent_and_old(self):
        recent = {"seasons": [{"season": 1, "episodes": [{"ep": 1, "aired": "2026-12-15"}]}],
                  "path": "动漫/2026年-秋季番/测试 (2026)"}
        old = {"seasons": [{"season": 1, "episodes": [{"ep": 1, "aired": "2020-01-01"}]}],
               "path": "动漫/2020年-冬季番/旧番 (2020)"}
        self.assertTrue(meta_auto.is_candidate(recent, "2026-12-20"))
        self.assertFalse(meta_auto.is_candidate(old, "2026-12-20"))


if __name__ == "__main__":
    unittest.main()
