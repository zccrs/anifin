import base64
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import download_sources as DS
import engine


class DownloadSourcesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.old_env = os.environ.get("CHASEANIME_DOWNLOAD_SOURCES_ROOT")
        os.environ["CHASEANIME_DOWNLOAD_SOURCES_ROOT"] = str(self.root)
        DS._cat_cache.update(path="", mtime=0.0, map=None)

    def tearDown(self):
        if self.old_env is None:
            os.environ.pop("CHASEANIME_DOWNLOAD_SOURCES_ROOT", None)
        else:
            os.environ["CHASEANIME_DOWNLOAD_SOURCES_ROOT"] = self.old_env
        DS._cat_cache.update(path="", mtime=0.0, map=None)

    def test_per_episode_source_file(self):
        wd = self.root / "动漫" / "测试作品 (2024) {tmdb-1}" / "Season 01"
        wd.mkdir(parents=True)
        ep = {
            "schema": 1, "work_id": "w1", "title": "测试作品", "season": 1, "episode": 1,
            "default_index": 0,
            "sources": [
                {"source": "mikan_cn", "release_title": "[组] 测试 - 01 [1080p 10bit]",
                 "torrent_url": "https://x/a.torrent", "magnet": "", "score": 660},
                {"source": "dmhy", "release_title": "[组] 测试 - 01 [720p]",
                 "magnet": "magnet:?xt=urn:btih:" + "a" * 40, "score": 150},
            ],
        }
        (wd / "测试作品 S01E01.sources.json").write_text(json.dumps(ep, ensure_ascii=False), encoding="utf-8")
        defs = DS.defaults_for_work("w1", meta_dir=str(self.root), rel_path="动漫/测试作品 (2024) {tmdb-1}")
        self.assertIn((1, 1), defs)
        c = defs[(1, 1)]
        self.assertEqual(c["source"], "mikan_cn")
        self.assertEqual(c["torrent_url"], "https://x/a.torrent")
        self.assertEqual(c["ep"], 1)
        self.assertEqual(c["season"], 1)
        self.assertTrue(DS.summary("w1", meta_dir=str(self.root), rel_path="动漫/测试作品 (2024) {tmdb-1}")["ok"])

    def test_batch_entry_is_preserved_and_default_prefers_single(self):
        wd = self.root / "动漫" / "测试作品 (2024) {tmdb-1}" / "Season 01"
        wd.mkdir(parents=True)
        ep = {
            "schema": 1, "work_id": "w1", "title": "测试作品", "season": 1, "episode": 1,
            "default_index": 0,
            "sources": [
                {"source": "mikan_cn", "release_title": "[组] 测试作品 合集 [1080p]",
                 "batch": True, "episode_range": None,
                 "magnet": "magnet:?xt=urn:btih:" + "b" * 40, "score": 900},
                {"source": "dmhy", "release_title": "[组] 测试作品 - 01 [720p]",
                 "episode": 1, "magnet": "magnet:?xt=urn:btih:" + "a" * 40, "score": 150},
            ],
        }
        (wd / "测试作品 S01E01.sources.json").write_text(
            json.dumps(ep, ensure_ascii=False), encoding="utf-8")
        rel = "动漫/测试作品 (2024) {tmdb-1}"
        all_sources = DS.sources_for_work("w1", meta_dir=str(self.root), rel_path=rel)
        batch = [s for s in all_sources if s.get("batch")]
        single = [s for s in all_sources if not s.get("batch")]
        self.assertEqual(len(batch), 1)
        self.assertTrue(batch[0]["batch"])
        self.assertIsNone(batch[0]["episode_range"])
        self.assertNotIn("episode", batch[0])
        self.assertEqual(single[0]["episode"], 1)
        defs = DS.defaults_for_work("w1", meta_dir=str(self.root), rel_path=rel)
        self.assertEqual(defs[(1, 1)]["source"], "dmhy")
        self.assertFalse(defs[(1, 1)].get("batch"))
        # 没有单集候选时默认才回退到合集候选，并保留 batch 标记。
        ep["sources"] = [ep["sources"][0]]
        (wd / "测试作品 S01E01.sources.json").write_text(
            json.dumps(ep, ensure_ascii=False), encoding="utf-8")
        defs = DS.defaults_for_work("w1", meta_dir=str(self.root), rel_path=rel)
        self.assertTrue(defs[(1, 1)].get("batch"))
        self.assertIsNone(defs[(1, 1)].get("episode_range"))

    def test_missing_file_is_empty(self):
        self.assertEqual(DS.defaults_for_work("nope", meta_dir=str(self.root), rel_path="无此作品"), {})
        self.assertFalse(DS.summary("nope", meta_dir=str(self.root), rel_path="无此作品")["ok"])

    def test_dedupe_collapses_mirror_hosts_and_infohash_forms(self):
        ih = "a" * 40
        b32 = base64.b32encode(bytes.fromhex(ih)).decode()
        rows = [
            {"title": "【异域字幕组】★[美少女战士Crystal][01][720p][繁体]",
             "torrent": f"https://mikanime.tv/Download/20160406/{ih}.torrent",
             "season": 1, "episode": 1},
            {"title": "【异域字幕组】★[美少女战士Crystal][01][720p][繁体]",
             "torrent": f"https://mikanani.me/Download/20160406/{ih}.torrent",
             "season": 1, "episode": 1},
            {"title": "【異域字幕組】★[美少女戰士Crystal][01][720p][繁體]",
             "torrent": "magnet:?xt=urn:btih:" + b32,
             "season": 1, "episode": 1},
            {"title": "【异域字幕组】★[美少女战士Crystal][01][720p][繁体]",
             "torrent": f"https://mikanime.tv/Download/20160406/{'b' * 40}.torrent",
             "season": 1, "episode": 1},
        ]
        out = DS.dedupe_candidates(rows)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["torrent"], rows[0]["torrent"])
        self.assertEqual(out[1]["torrent"], rows[3]["torrent"])

    def test_dedupe_does_not_merge_on_conflicting_infohash_or_query(self):
        rows = [
            {"title": "[组A] 作品 - 01", "torrent": "https://host1/Download/123.torrent",
             "infohash": "a" * 40, "season": 1, "episode": 1},
            {"title": "[组B] 作品 - 01", "torrent": "https://host2/Download/123.torrent",
             "infohash": "b" * 40, "season": 1, "episode": 1},
            {"title": "[组A] 作品 - 02", "torrent": "https://host1/download?id=1",
             "season": 1, "episode": 1},
            {"title": "[组A] 作品 - 03", "torrent": "https://host1/download?id=2",
             "season": 1, "episode": 1},
        ]
        self.assertEqual(len(DS.dedupe_candidates(rows)), 4)

    def test_merge_rewrites_untouched_episode_deduped(self):
        rel = "动漫/整季重写 (2024) {tmdb-1}"
        wd = self.root / rel / "Season 01"
        wd.mkdir(parents=True)
        ih = "c" * 40
        for ep in (1, 2):
            sources = [{"title": f"[组A] 作品 - 0{ep}", "infohash": ih,
                        "torrent": f"https://mikanime.tv/Download/2024010{ep}/{ih}.torrent",
                        "season": 1, "episode": ep}]
            if ep == 2:
                sources.append({"title": "[组A] 作品 - 02", "infohash": ih,
                                "torrent": f"https://mikanani.me/Download/20240102/{ih}.torrent",
                                "season": 1, "episode": 2})
            (wd / f"S01E0{ep}.sources.json").write_text(json.dumps({
                "season": 1, "episode": ep, "default_index": 0, "sources": sources,
            }, ensure_ascii=False), encoding="utf-8")
        DS.merge_and_write_sidecars(
            {"id": "w1", "title": "整季重写", "year": "2024", "path": rel},
            str(self.root), rel, 1,
            {1: [{"title": "[组A] 作品 - 01", "infohash": ih,
                  "torrent": f"https://mikanani.me/Download/20240101/{ih}.torrent",
                  "season": 1, "episode": 1}]})
        ep2 = json.loads((wd / "S01E02.sources.json").read_text(encoding="utf-8"))
        self.assertEqual(len(ep2["sources"]), 1)
        ep1 = json.loads((wd / "S01E01.sources.json").read_text(encoding="utf-8"))
        self.assertEqual(len(ep1["sources"]), 1)

    def test_sources_for_work_dedupes_legacy_sidecar_and_remaps_default(self):
        rel = "动漫/测试作品 (2024) {tmdb-1}"
        wd = self.root / rel / "Season 01"
        wd.mkdir(parents=True)
        ih = "c" * 40
        ep = {"season": 1, "episode": 1, "default_index": 1, "sources": [
            {"title": "【组A】作品 - 01 [720p]",
             "torrent": f"https://mikanime.tv/Download/20240101/{ih}.torrent", "season": 1},
            {"title": "【组A】作品 - 01 [720p]",
             "torrent": f"https://mikanani.me/Download/20240101/{ih}.torrent", "season": 1},
            {"title": "【组A】作品 - 02 [720p]",
             "torrent": f"https://mikanime.tv/Download/20240102/{'d' * 40}.torrent", "season": 1},
        ]}
        (wd / "S01E01.sources.json").write_text(json.dumps(ep, ensure_ascii=False), encoding="utf-8")
        rows = DS.sources_for_work("w1", meta_dir=str(self.root), rel_path=rel)
        self.assertEqual(len(rows), 2)
        by_ep = DS.episode_sources(str(self.root / rel))
        self.assertEqual(len(by_ep[(1, 1)]["sources"]), 2)
        self.assertEqual(by_ep[(1, 1)]["default_index"], 0)
        self.assertEqual(by_ep[(1, 1)]["sources"][0]["torrent"], ep["sources"][0]["torrent"])

    def test_sources_for_work_collapses_repeated_batch_rows(self):
        rel = "动漫/测试作品 (2024) {tmdb-1}"
        wd = self.root / rel / "Season 01"
        wd.mkdir(parents=True)
        batch = {"source": "dmhy", "release_title": "[组] 测试作品 合集 [1080p]",
                 "batch": True, "episode_range": [1, 2],
                 "magnet": "magnet:?xt=urn:btih:" + "a" * 40}
        for ep in (1, 2):
            (wd / f"S01E0{ep}.sources.json").write_text(json.dumps({
                "season": 1, "episode": ep, "default_index": 0,
                "sources": [batch, {"source": "dmhy",
                                    "release_title": f"[组] 测试作品 - 0{ep} [720p]",
                                    "magnet": "magnet:?xt=urn:btih:" + str(ep) * 40}],
            }, ensure_ascii=False), encoding="utf-8")
        rows = DS.sources_for_work("w1", meta_dir=str(self.root), rel_path=rel)
        self.assertEqual(len(rows), 3)
        self.assertEqual(sum(1 for r in rows if r.get("batch")), 1)

    def test_concurrent_ugc_and_live_writers_do_not_lose_sources(self):
        rel = "动漫/并发作品 (2024) {tmdb-1}"
        wd = self.root / rel / "Season 01"
        wd.mkdir(parents=True)
        sidecar = wd / "S01E01.sources.json"
        sidecar.write_text(json.dumps({
            "season": 1, "episode": 1, "default_index": 0,
            "sources": [{"source": "legacy", "title": "[legacy] 01",
                         "infohash": "a" * 40, "season": 1, "episode": 1}],
        }, ensure_ascii=False), encoding="utf-8")
        orig_scan = DS._scan_sidecars
        started, proceed = threading.Event(), threading.Event()

        def slow_scan(root):
            started.set()
            proceed.wait(2)
            return orig_scan(root)

        live_done = threading.Event()
        errors = []

        def run_ugc():
            try:
                DS.persist_ugc_bili_sources("w1", str(self.root), rel, [{
                    "source": "bilibili", "title": "[B站] 01", "season": 1, "episode": 1,
                    "bili_ep": {"bvid": "BV1", "page": 1, "cid": 9}}])
            except Exception as exc:
                errors.append(exc)

        def run_live():
            try:
                DS.merge_and_write_sidecars(
                    {"id": "w1", "title": "并发作品", "year": "2024", "path": rel},
                    str(self.root), rel, 1,
                    {1: [{"source": "mikan", "title": "[live] 01",
                          "infohash": "b" * 40, "season": 1, "episode": 1}]})
            except Exception as exc:
                errors.append(exc)
            finally:
                live_done.set()

        with patch.object(DS, "_scan_sidecars", side_effect=slow_scan):
            ugc_thread = threading.Thread(target=run_ugc)
            live_thread = threading.Thread(target=run_live)
            ugc_thread.start()
            self.assertTrue(started.wait(2))
            live_thread.start()
            time.sleep(0.15)
            self.assertFalse(live_done.is_set(), "live writer must wait for UGC lock")
            proceed.set()
            ugc_thread.join(5)
            live_thread.join(5)
        self.assertFalse(errors)
        saved = json.loads(sidecar.read_text(encoding="utf-8"))
        infohashes = {s.get("infohash") for s in saved["sources"]}
        sources = {str(s.get("source") or "") for s in saved["sources"]}
        self.assertIn("a" * 40, infohashes)
        self.assertIn("b" * 40, infohashes)
        self.assertIn("bilibili", sources)

    def test_ugc_bili_refresh_keeps_existing_bilibili_and_local_sources(self):
        """c_469nqj: B站刷新必须只增不删，保留元数据/本地同名来源。"""
        rel = "动漫/增量作品 (2024) {tmdb-1}"
        wd = self.root / rel / "Season 01"
        wd.mkdir(parents=True)
        sidecar = wd / "S01E01.sources.json"
        before = [
            {"source": "bilibili", "release_title": "[元数据B站] 01",
             "bili_ep": {"bvid": "BVOLD", "page": 1, "cid": 1}, "season": 1, "episode": 1},
            {"source": "dmhy", "release_title": "[本地] 01",
             "infohash": "a" * 40, "season": 1, "episode": 1},
        ]
        sidecar.write_text(json.dumps({
            "season": 1, "episode": 1, "default_index": 0, "sources": before,
        }, ensure_ascii=False), encoding="utf-8")
        DS.persist_ugc_bili_sources("w1", str(self.root), rel, [{
            "source": "bilibili", "release_title": "[新B站] 01", "season": 1, "episode": 1,
            "bili_ep": {"bvid": "BVNEW", "page": 1, "cid": 2},
        }])
        saved = json.loads(sidecar.read_text(encoding="utf-8"))["sources"]
        bvids = {(s.get("bili_ep") or {}).get("bvid") for s in saved}
        self.assertIn("BVOLD", bvids)
        self.assertIn("BVNEW", bvids)
        self.assertIn("a" * 40, {s.get("infohash") for s in saved})

    def test_merge_and_write_sidecars_invalid_season_returns_counts(self):
        self.assertEqual(
            DS.merge_and_write_sidecars({"id": "w1"}, str(self.root), "rel", "S1", {1: []}),
            (0, 0))

    def test_resolve_infohash_from_magnet_and_b64(self):
        h = "b" * 40
        self.assertEqual(engine._resolve_infohash({"magnet": "magnet:?xt=urn:btih:" + h}), h)
        with patch.object(engine, "infohash_of_torrent", lambda raw: "c" * 40):
            self.assertEqual(engine._resolve_infohash({"torrent_b64": "ZDQ6aW5mbw=="}), "c" * 40)


    def test_season_and_audiobook_candidates_are_filtered(self):
        rel = "动漫/2021年-冬季番/无职转生～到了异世界就拿出真本事～ (2021)"
        wd = self.root / rel / "Season 01"
        wd.mkdir(parents=True)
        payload = {
            "schema": 1, "work_id": "212bcb8bcc2f", "season": 1, "episode": 10,
            "default_index": 0,
            "sources": [
                {"source": "bilibili", "release_title": "《无职转生》全集有声书｜AI精准校订 P10",
                 "episode": 10, "direct": True},
                {"source": "mikan_cn", "release_title": "[黒] 无职转生～到了异世界就拿出真本事～第三季 - 10",
                 "episode": 10, "torrent_url": "https://x/s3.torrent"},
                {"source": "mikan_cn", "release_title": "[桜都字幕组] 无职转生～到了异世界就拿出真本事～ [10]",
                 "episode": 10, "torrent_url": "https://x/s1.torrent"},
                {"source": "mikan_cn",
                 "release_title": "[组] 无职转生 第二季 ～到了异世界就拿出真本事～ [13]",
                 "episode": 10, "torrent_url": "https://x/s2.torrent"},
            ],
        }
        (wd / "无职转生 S01E10.sources.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        work = {
            "id": "212bcb8bcc2f", "title": "无职转生～到了异世界就拿出真本事～",
            "series_title": "无职转生", "season_number": 1,
            "seasons": [{"season": 1, "episodes": [{"ep": 10}]}],
        }
        rows = DS.sources_for_work("212bcb8bcc2f", meta_dir=str(self.root),
                                   rel_path=rel, work=work)
        self.assertEqual([r["release_title"] for r in rows],
                         ["[桜都字幕组] 无职转生～到了异世界就拿出真本事～ [10]"])
        eps = DS.episode_sources(str(self.root / rel), work=work)
        self.assertEqual([r["release_title"] for r in eps[(1, 10)]["sources"]],
                         ["[桜都字幕组] 无职转生～到了异世界就拿出真本事～ [10]"])
        kept = engine._normalize_season_items(
            [dict(r, season=1, ep=10) for r in payload["sources"]], work, 1)
        self.assertEqual([r["release_title"] for r in kept],
                         ["[桜都字幕组] 无职转生～到了异世界就拿出真本事～ [10]"])
        s2 = {
            "id": "162cea2a9801", "title": "无职转生 第二季 ～到了异世界就拿出真本事～ 第2部分",
            "series_title": "无职转生", "season_number": 2,
            "seasons": [{"season": 1, "episodes": [{"ep": 10}]}],
        }
        s2rows = DS.sources_for_work("162cea2a9801", meta_dir=str(self.root),
                                     rel_path=rel, work=s2)
        s2titles = [r["release_title"] for r in s2rows]
        self.assertIn("[组] 无职转生 第二季 ～到了异世界就拿出真本事～ [13]", s2titles)
        self.assertFalse(any("第三季" in t or "有声书" in t for t in s2titles))

    def test_movie_sidecar_is_written_next_to_root_strm(self):
        # 卡片 c_5w0ci1：电影根目录 strm 的 sidecar 不应落到 Season 01/。
        rel = "电影/测试电影 (2026)"
        wd = self.root / rel
        wd.mkdir(parents=True)
        (wd / "测试电影 (2026).strm").write_text("x", encoding="utf-8")
        work = {"id": "m1", "title": "测试电影", "year": "2026",
                "library": "电影", "path": rel,
                "seasons": [{"season": 1, "episodes": [{"ep": 1}]}]}
        rows, eps = DS.merge_and_write_sidecars(
            work, str(self.root), rel, 1,
            {1: [{"source": "dmhy", "release_title": "测试电影 1080p",
                  "torrent_url": "https://x/m.torrent",
                  "season": 1, "episode": 1}]})
        self.assertEqual((rows, eps), (1, 1))
        sidecar = wd / "测试电影 (2026).sources.json"
        self.assertTrue(sidecar.is_file())
        self.assertFalse((wd / "Season 01").exists())
        saved = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertEqual((saved["season"], saved["episode"]), (1, 1))
        rows = DS.sources_for_work("m1", meta_dir=str(self.root),
                                   rel_path=rel, work=work)
        self.assertEqual([r["release_title"] for r in rows], ["测试电影 1080p"])
        defs = DS.defaults_for_work("m1", meta_dir=str(self.root), rel_path=rel)
        self.assertEqual(defs[(1, 1)]["source"], "dmhy")

    def test_movie_ugc_sidecar_is_written_next_to_root_strm(self):
        rel = "电影/测试电影 (2026)"
        wd = self.root / rel
        wd.mkdir(parents=True)
        (wd / "测试电影 (2026).strm").write_text("x", encoding="utf-8")
        written = DS.persist_ugc_bili_sources("m1", str(self.root), rel, [{
            "source": "bilibili", "season": 1, "episode": 1,
            "release_title": "测试电影 剧场版", "direct": True,
            "bili_ep": {"ep": 1, "ep_id": 0, "cid": 9, "bvid": "BVmovie",
                        "page": 1, "title": "测试电影 剧场版"},
        }])
        self.assertEqual(written, 1)
        sidecar = wd / "测试电影 (2026).ugc.sources.json"
        self.assertTrue(sidecar.is_file())
        self.assertFalse((wd / "Season 01").exists())
        saved = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertEqual(saved["sources"][0]["bili_ep"]["bvid"], "BVmovie")

    def test_movie_sidecar_without_root_strm_uses_work_dir_name(self):
        rel = "电影/测试电影 (2026)"
        wd = self.root / rel
        wd.mkdir(parents=True)
        work = {"id": "m2", "title": "测试电影", "year": "2026",
                "library": "电影", "path": rel,
                "seasons": [{"season": 1, "episodes": [{"ep": 1}]}]}
        rows, eps = DS.merge_and_write_sidecars(
            work, str(self.root), rel, 1,
            {1: [{"source": "dmhy", "release_title": "测试电影 1080p",
                  "torrent_url": "https://x/m.torrent",
                  "season": 1, "episode": 1}]})
        self.assertEqual((rows, eps), (1, 1))
        self.assertTrue((wd / "测试电影 (2026).sources.json").is_file())
        self.assertFalse((wd / "Season 01").exists())

    def _fuse_shadow_layers(self, rel, work):
        """Build visible FUSE shadow + upper + metadata lower work layers."""
        import meta_layout as ML
        meta = self.root
        upper = self.root / "upper"
        lower = self.root / "lower"
        vis_dir = meta / rel / "Season 01"
        up_dir = upper / rel / "Season 01"
        low_dir = lower / rel / "Season 01"
        for d in (vis_dir, up_dir, low_dir):
            d.mkdir(parents=True, exist_ok=True)
        subset = [
            {"source": "dmhy", "release_title": "[其他] 魂环 - 01",
             "infohash": "c" * 40, "season": 1, "episode": 1},
            {"source": "bilibili", "release_title": "魂环 P1",
             "season": 1, "episode": 1,
             "bili_ep": {"bvid": "BVOLD", "page": 1, "cid": 1}},
        ]
        meta_rows = [
            {"source": "mikan_cn", "release_title": "[元数据] 魂环 - 01",
             "infohash": "a" * 40, "season": 1, "episode": 1},
            {"source": "anime_garden", "release_title": "[元数据字幕组] 魂环 - 01",
             "infohash": "b" * 40, "season": 1, "episode": 1},
        ]
        ep2_row = {"source": "mikan_cn", "release_title": "[元数据] 魂环 - 02",
                   "infohash": "e" * 40, "season": 1, "episode": 2}
        for d, rows in ((vis_dir, subset), (up_dir, subset)):
            (d / "S01E01.sources.json").write_text(json.dumps({
                "season": 1, "episode": 1, "default_index": 1, "sources": rows,
            }, ensure_ascii=False), encoding="utf-8")
        (low_dir / "S01E01.sources.json").write_text(json.dumps({
            "season": 1, "episode": 1, "default_index": 0, "sources": meta_rows,
        }, ensure_ascii=False), encoding="utf-8")
        (low_dir / "S01E02.sources.json").write_text(json.dumps({
            "season": 1, "episode": 2, "default_index": 0, "sources": [ep2_row],
        }, ensure_ascii=False), encoding="utf-8")
        patches = [
            patch.object(ML, "writable_meta_root", return_value=str(upper)),
            patch.object(ML, "is_fuse_view_path", return_value=True),
            patch.object(ML, "META_ROOT", str(meta)),
            patch.object(ML, "OFFICIAL_ROOT", str(lower)),
            patch.object(ML, "BUILTIN_ROOT", str(self.root / "missing-builtin")),
            patch.object(ML, "LOCAL_ROOT", str(self.root / "missing-local")),
        ]
        return meta, upper, lower, patches

    def test_fuse_shadowed_metadata_sources_survive_refresh_and_read(self):
        """FUSE upper sidecar shadowing lower must not drop metadata sources."""
        rel = "动漫/2027年-冬季番/魂环 (2027)"
        work = {
            "id": "w1", "title": "魂环", "year": "2027", "path": rel,
            "seasons": [{"season": 1, "episodes": [{"ep": 1}, {"ep": 2}]}],
        }
        meta, upper, lower, patches = self._fuse_shadow_layers(rel, work)
        for p in patches:
            p.start()
        try:
            new_row = {"source": "mikan_cn", "release_title": "[刷新] 魂环 - 01",
                       "infohash": "d" * 40, "season": 1, "episode": 1}
            DS.merge_and_write_sidecars(work, str(meta), rel, 1, {1: [new_row]})
            saved_obj = json.loads((upper / rel / "Season 01" / "S01E01.sources.json")
                                   .read_text(encoding="utf-8"))
            saved = saved_obj["sources"]
            saved_hashes = {s.get("infohash") for s in saved}
            self.assertTrue({"a" * 40, "b" * 40, "c" * 40, "d" * 40} <= saved_hashes,
                            saved_hashes)
            self.assertEqual(len(saved), 5, saved)
            self.assertEqual(len(saved_hashes), len(saved), "merged rows must be deduped")
            self.assertEqual(len({s.get("release_title") for s in saved}), len(saved))
            default_idx = saved_obj.get("default_index")
            self.assertIsInstance(default_idx, int)
            self.assertTrue(0 <= default_idx < len(saved), saved_obj)
            # The read path must also merge the shadowed metadata lower rows,
            # including the upper file written by the refresh above.
            rows = DS.sources_for_work("w1", meta_dir=str(meta), rel_path=rel, work=work)
            row_hashes = {s.get("infohash") for s in rows}
            self.assertTrue({"a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40} <= row_hashes,
                            row_hashes)
            self.assertEqual(len(rows), 6, rows)
            eps = DS.episode_sources(str(meta / rel), work=work)
            ep_hashes = {s.get("infohash") for s in eps[(1, 1)]["sources"]}
            self.assertTrue({"a" * 40, "b" * 40, "c" * 40, "d" * 40} <= ep_hashes, ep_hashes)
            self.assertEqual(len(eps[(1, 1)]["sources"]), 5)
            ep_default_idx = eps[(1, 1)]["default_index"]
            self.assertEqual(ep_default_idx, 1)
            self.assertEqual(
                (eps[(1, 1)]["sources"][ep_default_idx].get("bili_ep") or {}).get("bvid"),
                "BVOLD")
            all_eps = DS.episode_sources(
                str(meta / rel), work=work,
                extra_roots=DS.work_layer_dirs("w1", meta_dir=str(meta), rel_path=rel))
            all_hashes = {s.get("infohash") for s in all_eps[(1, 1)]["sources"]}
            self.assertTrue({"a" * 40, "b" * 40, "c" * 40, "d" * 40} <= all_hashes, all_hashes)
            defs = DS.defaults_for_work("w1", meta_dir=str(meta), rel_path=rel)
            self.assertIn((1, 2), defs)
            self.assertEqual((defs[(1, 1)].get("bili_ep") or {}).get("bvid"), "BVOLD")
            summary = DS.summary("w1", meta_dir=str(meta), rel_path=rel)
            self.assertEqual(summary["files"], 2, summary)
        finally:
            for p in reversed(patches):
                p.stop()

    def test_fuse_shadowed_metadata_sources_survive_ugc_refresh(self):
        """Bilibili UGC refresh must also merge lower metadata sidecars."""
        rel = "动漫/2027年-冬季番/魂环 (2027)"
        work = {
            "id": "w1", "title": "魂环", "year": "2027", "path": rel,
            "seasons": [{"season": 1, "episodes": [{"ep": 1}]}],
        }
        meta, upper, _lower, patches = self._fuse_shadow_layers(rel, work)
        for p in patches:
            p.start()
        try:
            DS.persist_ugc_bili_sources("w1", str(meta), rel, [{
                "source": "bilibili", "release_title": "[新B站] 魂环 P1",
                "season": 1, "episode": 1,
                "bili_ep": {"bvid": "BVNEW", "page": 1, "cid": 2},
            }])
            saved = json.loads((upper / rel / "Season 01" / "S01E01.sources.json")
                               .read_text(encoding="utf-8"))["sources"]
            hashes = {s.get("infohash") for s in saved}
            self.assertTrue({"a" * 40, "b" * 40, "c" * 40} <= hashes, hashes)
            self.assertEqual(len(saved), 5, saved)
            self.assertEqual(len({s.get("release_title") for s in saved}), len(saved))
            bvids = {(s.get("bili_ep") or {}).get("bvid") for s in saved}
            self.assertTrue({"BVOLD", "BVNEW"} <= bvids, bvids)
        finally:
            for p in reversed(patches):
                p.stop()

    def test_ugc_refresh_does_not_cross_copy_sources_between_sidecar_names(self):
        """Per-target merge must not copy one sidecar's rows into another path."""
        rel = "动漫/2027年-冬季番/魂环 (2027)"
        wd = self.root / rel / "Season 01"
        wd.mkdir(parents=True)
        for name in ("S01E01.sources.json", "S01E01.ugc.sources.json"):
            (wd / name).write_text(json.dumps({
                "season": 1, "episode": 1, "default_index": 0,
                "sources": [{"source": "mikan_cn", "release_title": "[旧] 魂环 - 01",
                             "infohash": "a" * 40, "season": 1, "episode": 1}],
            }, ensure_ascii=False), encoding="utf-8")

        def fake_read(path):
            name = os.path.basename(path)
            ih = "1" * 40 if name.endswith(".ugc.sources.json") else "2" * 40
            return [{"source": "local", "release_title": "[extra " + name + "]",
                     "infohash": ih, "season": 1, "episode": 1}]

        with patch.object(DS, "_read_sidecar_sources", side_effect=fake_read):
            DS.persist_ugc_bili_sources("w1", str(self.root), rel, [{
                "source": "bilibili", "release_title": "[新B站] 魂环 P1",
                "season": 1, "episode": 1,
                "bili_ep": {"bvid": "BVNEW", "page": 1, "cid": 2},
            }])
        for name in ("S01E01.sources.json", "S01E01.ugc.sources.json"):
            saved = json.loads((wd / name).read_text(encoding="utf-8"))["sources"]
            titles = {s.get("release_title") for s in saved}
            own = "[extra " + name + "]"
            other = "[extra " + (
                "S01E01.ugc.sources.json" if name == "S01E01.sources.json"
                else "S01E01.sources.json") + "]"
            self.assertIn(own, titles)
            self.assertNotIn(other, titles, "must not cross-copy another sidecar's rows")
            self.assertIn("a" * 40, {s.get("infohash") for s in saved})
            self.assertIn("BVNEW", {(s.get("bili_ep") or {}).get("bvid") for s in saved})

    def test_layer_path_judgement_without_mocking_fuse_views(self):
        """Real mountpoint parsing and non-FUSE temp dirs must be distinguished."""
        import meta_layout as ML
        rel = "动漫/2027年-冬季番/魂环 (2027)"
        self.assertTrue(ML.is_fuse_view_path("/data/meta-view/" + rel))
        self.assertTrue(ML.is_fuse_view_path("/data/user-library/" + rel))
        self.assertTrue(ML.is_fuse_view_path("/data/quarter-library/" + rel))
        self.assertFalse(ML.is_fuse_view_path(str(self.root / rel)))
        self.assertEqual(DS._fuse_view_rel("/data/meta-view/" + rel), rel)
        self.assertEqual(DS._fuse_view_rel("/data/user-library/" + rel), rel)
        self.assertEqual(DS._fuse_view_rel("/data/quarter-library/" + rel), rel)
        meta = self.root / "meta"
        lower = self.root / "lower"
        (meta / rel).mkdir(parents=True)
        (lower / rel).mkdir(parents=True)
        with patch.object(ML, "OFFICIAL_ROOT", str(lower)), \
             patch.object(ML, "BUILTIN_ROOT", str(self.root / "missing-builtin")), \
             patch.object(ML, "LOCAL_ROOT", str(self.root / "missing-local")):
            dirs = DS.work_layer_dirs("w1", meta_dir=str(meta), rel_path=rel)
        self.assertEqual([os.path.realpath(d) for d in dirs],
                         [os.path.realpath(meta / rel)])


if __name__ == "__main__":
    unittest.main()
