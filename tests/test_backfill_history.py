"""历史季度元信息补全：扫描缺失 / 幂等 / 不污染官方层 / 失败重试 / API 路由。"""
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import backfill_history as BH
import config as C


REL = "动漫/2024年-秋季番/青之箱 (2024)"


def _work(wid="w1", seasons=None, rel=REL, tmdb=""):
    if seasons is None:
        seasons = [
            {"season": 1, "episodes": [
                {"ep": 1, "name": "A", "plot": "p1", "aired": "2024-10-03", "rating": "8.1",
                 "thumb": "Season 01/青之箱 - S01E01 - Foo-thumb.webp"}]},
            {"season": 2, "episodes": [
                {"ep": 1, "name": "B", "plot": "p2", "aired": "2025-01-02", "rating": "8.2",
                 "thumb": ""}]},
        ]
    return {"id": wid, "title": "青之箱", "path": rel, "year": "2024",
            "tmdb": tmdb, "seasons": seasons}


def _tree_sig(root):
    out = {}
    base = Path(root)
    if not base.exists():
        return out
    for p in sorted(base.rglob("*")):
        if p.is_file() and not p.is_symlink():
            out[str(p.relative_to(base))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


class BackfillHistoryTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.builtin = self.root / "builtin"
        self.official = self.root / "official"
        self.upper = self.root / "upper"
        self.meta = self.root / "meta"
        for p in (self.builtin, self.official, self.upper, self.meta):
            p.mkdir(parents=True, exist_ok=True)
        self.patches = [
            patch.object(BH.ML, "BUILTIN_ROOT", str(self.builtin)),
            patch.object(BH.ML, "OFFICIAL_ROOT", str(self.official)),
            patch.object(BH.ML, "USER_LAYER_ROOT", str(self.upper)),
            patch.object(BH.ML, "META_ROOT", str(self.meta)),
            patch.object(BH.C, "CFG_PATH", str(self.root / "config.json")),
            patch.object(BH.C, "load", return_value={
                "meta_dir": str(self.meta), "meta_sync": {"priority": "local"}}),
        ]
        for p in self.patches:
            p.start()
        BH.reset_memory()

    def tearDown(self):
        BH.reset_memory()
        for p in reversed(self.patches):
            p.stop()
        self.td.cleanup()

    def _cfg(self, follow):
        return {"meta_dir": str(self.meta), "follow": follow,
                "meta_sync": {"priority": "local"}}

    def _scan(self, work_list, follow):
        with patch.object(BH.library, "get", side_effect=lambda meta, wid: next(
                (dict(w) for w in work_list if str(w["id"]) == str(wid)), None)), \
             patch.object(BH.library, "catalog_entry", side_effect=lambda wid: next(
                (dict(w) for w in work_list if str(w["id"]) == str(wid)), None)):
            return BH.scan_missing(self._cfg(follow), meta_dir=str(self.meta))

    def _start(self, work_list, follow, **kw):
        with patch.object(BH.library, "get", side_effect=lambda meta, wid: next(
                (dict(w) for w in work_list if str(w["id"]) == str(wid)), None)), \
             patch.object(BH.library, "catalog_entry", side_effect=lambda wid: next(
                (dict(w) for w in work_list if str(w["id"]) == str(wid)), None)):
            return BH.start(self._cfg(follow), background=False, **kw)

    def test_scan_missing_history_seasons_dedup_and_skip_present(self):
        work = _work()
        work["seasons"].append({"season": 3, "episodes": [
            {"ep": 1, "name": "C", "aired": "2025-04-01"}]})
        single = _work("w2", seasons=[
            {"season": 1, "episodes": [{"ep": 1, "name": "only", "aired": "2024-10-01"}]}])
        # season 1 已在用户层完整存在；season 3 是最新季不算历史季，season 2 缺失
        d = self.upper / REL / "Season 01"
        d.mkdir(parents=True)
        (d / "ep1.nfo").write_text("<episodedetails/>", encoding="utf-8")
        res = self._scan([work, single], [{"id": "w1"}, {"id": "w1"}, {"id": "w2"}])
        self.assertTrue(res["ok"])
        self.assertEqual(res["total"], 1)
        item = res["missing"][0]
        self.assertEqual((item["work_id"], item["season"]), ("w1", 2))
        self.assertEqual(item["season_dir"], "Season 02")
        self.assertIn("2025年-冬季番", item["quarters"])
        # follow 里的未知作品只记 unresolved，不崩溃
        res2 = self._scan([work], [{"id": "missing"}])
        self.assertEqual(res2["total"], 0)
        self.assertEqual(res2["unresolved"], ["missing"])

    def test_movie_poster_fallback_does_not_rename_or_copy_episode_metadata(self):
        rel = "电影/章鱼哔的原罪 -谢谢你，明天见- (2026)"
        work = {"id": "e9f4b3b7410f", "title": "章鱼哔的原罪 -谢谢你，明天见-",
                "path": rel, "library": "电影",
                "seasons": [{"season": 1, "episodes": [
                    {"ep": 1, "name": "正片", "thumb": "poster.jpg",
                     "_thumb_poster_fallback": True},
                    {"ep": 2, "name": "正片2", "thumb": "poster.jpg"}]}]}
        self.assertEqual(BH._episode_base_name(
            work, 1, {"ep": 1, "thumb": "poster.jpg", "_thumb_poster_fallback": True}),
            "章鱼哔的原罪 -谢谢你，明天见- - S01E01")
        self.assertEqual(BH._episode_base_name(work, 1, {"ep": 2, "thumb": "poster.jpg"}),
                         "poster")
        self.assertEqual(BH._episode_base_name(
            work, 1, {"ep": 2, "thumb": "Season 01/foo-thumb.webp"}), "foo")
        rows = BH._catalog_season_rows(work, 1)
        self.assertEqual(rows[0]["thumb"], "")
        self.assertEqual(rows[1]["thumb"], "poster.jpg")
        src = self.builtin / rel
        src.mkdir(parents=True)
        (src / "poster.jpg").write_bytes(b"poster")
        dst = self.upper / rel / "Season 01"
        dst.mkdir(parents=True)
        self.assertFalse(BH._copy_thumb_for_row(
            rel, {"thumb": "poster.jpg", "_thumb_poster_fallback": True},
            str(dst), str(self.upper)))
        self.assertTrue(BH._copy_thumb_for_row(
            rel, {"thumb": "poster.jpg"}, str(dst), str(self.upper)))

    def test_anime_poster_fallback_does_not_rename_or_copy_episode_metadata(self):
        rel = "动漫/2019年-夏季番/宝贝赳赳 (2019)"
        work = {"id": "1cbb7f58c15e", "title": "宝贝赳赳", "path": rel,
                "library": "动漫",
                "seasons": [{"season": 1, "episodes": [
                    {"ep": 1, "name": "第1集", "thumb": "poster.jpg",
                     "_thumb_poster_fallback": True},
                    {"ep": 2, "name": "第2集", "thumb": "Season 01/E02-thumb.webp"}]}]}
        self.assertEqual(BH._episode_base_name(
            work, 1, {"ep": 1, "thumb": "poster.jpg", "_thumb_poster_fallback": True}),
            "宝贝赳赳 - S01E01")
        self.assertEqual(BH._episode_base_name(
            work, 1, {"ep": 2, "thumb": "Season 01/E02-thumb.webp"}), "E02")
        rows = BH._catalog_season_rows(work, 1)
        self.assertEqual(rows[0]["thumb"], "")
        self.assertEqual(rows[1]["thumb"], "Season 01/E02-thumb.webp")
        src = self.builtin / rel
        src.mkdir(parents=True)
        (src / "poster.jpg").write_bytes(b"poster")
        explicit = src / "Season 01" / "E02-thumb.webp"
        explicit.parent.mkdir(parents=True)
        explicit.write_bytes(b"thumb")
        dst = self.upper / rel / "Season 01"
        dst.mkdir(parents=True)
        self.assertFalse(BH._copy_thumb_for_row(
            rel, {"thumb": "poster.jpg", "_thumb_poster_fallback": True},
            str(dst), str(self.upper)))
        self.assertTrue(BH._copy_thumb_for_row(
            rel, {"thumb": "Season 01/E02-thumb.webp"}, str(dst), str(self.upper)))

    def test_fill_is_idempotent_and_never_overwrites_user_files(self):
        work = _work()
        # 让 season 1 需要 2 个 nfo；用户层已有第 1 集（带用户修改）
        work["seasons"][0]["episodes"].append(
            {"ep": 2, "name": "A2", "plot": "p1b", "aired": "2024-10-10", "rating": "8"})
        upper_season = self.upper / REL / "Season 01"
        upper_season.mkdir(parents=True)
        user_nfo = upper_season / "青之箱 - S01E01 - Foo.nfo"
        user_nfo.write_text("USER EDIT", encoding="utf-8")
        # 只读官方 lower 缺 S01E01 但有 S01E02 元数据
        src_official = self.official / REL / "Season 01"
        src_official.mkdir(parents=True)
        (src_official / "青之箱 - S01E02 - Foo.nfo").write_text("OFFICIAL NFO", encoding="utf-8")
        (src_official / "青之箱 - S01E02 - Foo-thumb.webp").write_bytes(b"thumb")
        (self.official / REL / "tvshow.nfo").write_text("OFFICIAL TVSHOW", encoding="utf-8")

        r1 = self._start([work], [{"id": "w1"}])
        self.assertTrue(r1["ok"])
        job1 = r1["job"]
        self.assertEqual(job1["status"], "done")
        self.assertEqual(job1["filled"], 1)
        self.assertEqual(len(self._scan([work], [{"id": "w1"}])["missing"]), 0)
        self.assertEqual(user_nfo.read_text(encoding="utf-8"), "USER EDIT")
        self.assertTrue((upper_season / "青之箱 - S01E02 - Foo.nfo").is_file())
        self.assertTrue((self.upper / REL / "tvshow.nfo").is_file())

        sig_before = _tree_sig(self.upper)
        r2 = self._start([work], [{"id": "w1"}])
        self.assertTrue(r2["ok"])
        self.assertNotEqual(r1["job"]["id"], r2["job"]["id"])
        self.assertEqual(r2["job"]["total"], 0)
        self.assertEqual(r2["job"]["status"], "done")
        self.assertEqual(_tree_sig(self.upper), sig_before)

    def test_writes_only_upper_and_does_not_pollute_official_or_builtin(self):
        work = _work()
        for layer, name in ((self.builtin, "BUILTIN"), (self.official, "OFFICIAL")):
            sdir = layer / REL / "Season 01"
            sdir.mkdir(parents=True)
            (sdir / "ep.nfo").write_text(name, encoding="utf-8")
            (sdir / "ep-thumb.webp").write_bytes(name.encode())
            (layer / REL / "tvshow.nfo").write_text(name, encoding="utf-8")
        before = {n: _tree_sig(p) for n, p in (
            ("builtin", self.builtin), ("official", self.official))}
        res = self._start([work], [{"id": "w1"}])
        job = res["job"]
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["items"][0]["source"], "official")
        dst = self.upper / REL / "Season 01"
        self.assertEqual((dst / "ep.nfo").read_text(encoding="utf-8"), "OFFICIAL")
        self.assertEqual((self.upper / REL / "tvshow.nfo").read_text(encoding="utf-8"), "OFFICIAL")
        after = {n: _tree_sig(p) for n, p in (
            ("builtin", self.builtin), ("official", self.official))}
        self.assertEqual(before, after)
        self.assertFalse((self.builtin / REL / "Season 02").exists())
        self.assertFalse((self.official / REL / "Season 02").exists())

    def test_unfillable_marked_and_status_persisted(self):
        work = _work("w9", seasons=[
            {"season": 1, "episodes": []},
            {"season": 2, "episodes": [{"ep": 1, "name": "B", "aired": "2025-01-02"}]}])
        res = self._start([work], [{"id": "w9"}])
        job = res["job"]
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["unfillable"], 1)
        self.assertEqual(job["items"][0]["status"], "unfillable")
        self.assertEqual(job["filled"], 0)
        # 持久化状态可通过 status 轮询
        st = BH.status(job["id"])
        self.assertTrue(st["ok"])
        self.assertEqual(st["job"]["id"], job["id"])
        self.assertEqual(st["job"]["items"][0]["status"], "unfillable")
        self.assertEqual(BH.status()["job"]["id"], job["id"])
        state_file = self.root / "backfill_history.json"
        self.assertTrue(state_file.is_file())
        data = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(data["current"]["id"], job["id"])

    def test_failed_item_can_be_retried(self):
        work = _work("w4", tmdb="999", seasons=[
            {"season": 1, "episodes": []},
            {"season": 2, "episodes": [{"ep": 1, "name": "B", "aired": "2025-01-02"}]}])
        rows = [{"ep": 1, "name": "第一集", "plot": "简介", "aired": "2024-10-03",
                 "rating": "8.0", "thumb": ""}]
        with patch.object(BH, "_fetch_external_rows", side_effect=[RuntimeError("network down"), rows]):
            r1 = self._start([work], [{"id": "w4"}])
            job1 = r1["job"]
            self.assertEqual(job1["status"], "failed")
            self.assertEqual(job1["failed"], 1)
            self.assertEqual(job1["items"][0]["status"], "failed")
            self.assertEqual(job1["items"][0]["attempts"], 1)
            self.assertFalse((self.upper / REL / "Season 01").exists())
            r2 = self._start([work], [{"id": "w4"}], retry=True, retry_of=job1["id"])
            job2 = r2["job"]
            self.assertEqual(job2["status"], "done")
            self.assertEqual(job2["filled"], 1)
            self.assertEqual(job2["retry_of"], job1["id"])
            self.assertEqual(job2["items"][0]["attempts"], 2)
            nfo = self.upper / REL / "Season 01" / "青之箱 - S01E01.nfo"
            self.assertTrue(nfo.is_file())
            self.assertIn("<title>第一集</title>", nfo.read_text(encoding="utf-8"))

    def _wuzhuan_works(self):
        def mk(wid, title, year, quarter):
            rel = f"动漫/{year}年-{quarter}/{title} ({year})"
            return {
                "id": wid, "title": title, "year": year, "path": rel,
                "tmdb": "94664", "series_id": "tmdb:94664", "series_title": "无职转生",
                "season_number": 1,
                "seasons": [{"season": 1, "episodes": [
                    {"ep": 1, "name": "x", "aired": f"{year}-07-01"}]}],
            }
        return [
            mk("w2", "无职转生 第二季 ～到了异世界就拿出真本事～", "2023", "夏季番"),
            mk("w2b", "无职转生 第二季 ～到了异世界就拿出真本事～ 第2部分", "2024", "春季番"),
            mk("w3", "无职转生 第三季 ～到了异世界就拿出真本事～", "2026", "夏季番"),
        ]

    def _wuzhuan_seasons(self):
        return [
            {"season": 1, "name": "第一季", "air_date": "2021-01-10", "episode_count": 23},
            {"season": 2, "name": "第二季", "air_date": "2023-07-03", "episode_count": 13},
            {"season": 3, "name": "第三季", "air_date": "2026-07-05", "episode_count": 14},
        ]

    def test_series_group_detects_missing_history_season_from_tmdb(self):
        works = self._wuzhuan_works()
        follow = [{"id": w["id"]} for w in works]
        with patch.object(BH, "_fetch_series_seasons", return_value=self._wuzhuan_seasons()) as fss:
            res = self._scan(works, follow)
        self.assertTrue(res["ok"])
        self.assertEqual(res["total"], 1)
        item = res["missing"][0]
        self.assertEqual(item["season"], 1)
        self.assertEqual(item["season_label"], "第一季")
        self.assertTrue(item["missing_season"])
        self.assertEqual(item["title"], "无职转生")
        self.assertIn("第一季", item["display_title"])
        self.assertEqual(item["tmdb"], "94664")
        self.assertEqual(item["target_season"], 1)
        self.assertEqual(item["tmdb_season"], 1)
        self.assertEqual(item["expected_episodes"], 23)
        self.assertIn("2021年-冬季番", item["path"])
        self.assertEqual(item["work_id"], "w2")
        fss.assert_called_once()

    def test_missing_series_season_fill_reuses_external_writer_and_records_names(self):
        works = self._wuzhuan_works()
        follow = [{"id": w["id"]} for w in works]
        seasons = self._wuzhuan_seasons()
        seasons[0]["episode_count"] = 2
        rows = [
            {"ep": 1, "name": "转生", "plot": "p1", "aired": "2021-01-10", "rating": "8.0", "thumb": ""},
            {"ep": 2, "name": "师父", "plot": "p2", "aired": "2021-01-17", "rating": "8.1", "thumb": ""},
        ]
        with patch.object(BH, "_fetch_series_seasons", return_value=seasons), \
             patch.object(BH, "_fetch_external_rows", return_value=rows) as fer:
            r = self._start(works, follow)
        self.assertTrue(r["ok"])
        job = r["job"]
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["total"], 1)
        self.assertEqual(job["filled"], 1)
        item = job["items"][0]
        self.assertEqual(item["status"], "filled")
        self.assertEqual(item["work_id"], "w2")
        self.assertEqual(item["title"], "无职转生")
        self.assertEqual(item["season"], 1)
        self.assertIn("第一季", item["display_title"])
        self.assertEqual(job["last_item"]["work_id"], "w2")
        self.assertEqual(job["last_item"]["season"], 1)
        self.assertIn("第一季", job["last_item"]["display_title"])
        self.assertEqual(job["current_title"], "无职转生")
        self.assertEqual(job["current_season"], 1)
        self.assertEqual(fer.call_args[0][1], 1)
        out_dir = self.upper / "动漫" / "2021年-冬季番" / "无职转生 第一季 (2021)"
        self.assertTrue((out_dir / "Season 01").is_dir())
        nfo1 = out_dir / "Season 01" / "无职转生 第一季 - S01E01.nfo"
        nfo2 = out_dir / "Season 01" / "无职转生 第一季 - S01E02.nfo"
        self.assertTrue(nfo1.is_file())
        self.assertTrue(nfo2.is_file())
        self.assertTrue((out_dir / "tvshow.nfo").is_file())
        text = nfo1.read_text(encoding="utf-8")
        self.assertIn("<title>转生</title>", text)
        self.assertIn("<season>1</season>", text)
        self.assertIn("<showtitle>无职转生 第一季</showtitle>", text)
        st = BH.status(job["id"])
        self.assertEqual(st["job"]["last_item"]["work_id"], "w2")
        self.assertEqual(st["job"]["last_item"]["season"], 1)
        self.assertIn("第一季", st["job"]["last_item"]["display_title"])
        with patch.object(BH, "_fetch_series_seasons", return_value=seasons):
            res2 = self._scan(works, follow)
        self.assertEqual(res2["total"], 0)

    def test_single_season_series_group_has_no_missing_history(self):
        work = _work("w5", seasons=[{"season": 1, "episodes": [
            {"ep": 1, "aired": "2024-10-03"}]}])
        work.update({"series_id": "tmdb:555", "series_title": "青之箱", "tmdb": "555"})
        with patch.object(BH, "_fetch_series_seasons") as fss:
            res = self._scan([work], [{"id": "w5"}])
        self.assertEqual(res["total"], 0)
        fss.assert_not_called()

    def _real_split_single_season_works(self):
        """真实 catalog 字段（builtin_meta 2026-12-25）：结构季号 1，真实季号 2/3。"""
        def mk(wid, title, year, quarter, season_number, label, ep_count):
            rel = f"动漫/{year}年-{quarter}/{title} ({year})"
            return {
                "id": wid, "title": title, "year": year, "library": "动漫",
                "path": rel, "tmdb": "94664", "series_id": "tmdb:94664",
                "series_title": "无职转生", "season_number": season_number,
                "season_label": label, "episodes": ep_count,
                "seasons": [{"season": 1, "episodes": [
                    {"ep": i, "name": "x", "aired": f"{year}-07-{i:02d}"}
                    for i in range(1, ep_count + 1)]}],
            }
        return [
            mk("c7b03755ca45", "无职转生 第二季 ～到了异世界就拿出真本事～",
               "2023", "夏季番", 2, "第二季", 13),
            mk("162cea2a9801", "无职转生 第二季 ～到了异世界就拿出真本事～ 第2部分",
               "2024", "春季番", 2, "第二季", 12),
            mk("6c7a0c58a833", "无职转生 第三季 ～到了异世界就拿出真本事～",
               "2026", "夏季番", 3, "第三季", 14),
        ]

    def test_real_split_single_season_fixture_detects_missing_first_season(self):
        works = self._real_split_single_season_works()
        self.assertEqual(BH._series_season_of_work(works[0]), 2)
        self.assertEqual(BH._series_season_of_work(works[1]), 2)
        self.assertEqual(BH._series_season_of_work(works[2]), 3)
        seasons = [
            {"season": 1, "name": "第一季", "air_date": "2021-01-10", "episode_count": 23},
            {"season": 2, "name": "第二季", "air_date": "2023-07-03", "episode_count": 13},
            {"season": 3, "name": "第三季", "air_date": "2026-07-05", "episode_count": 14},
        ]
        follow = [{"id": w["id"]} for w in works]
        with patch.object(BH, "_fetch_series_seasons", return_value=seasons) as fss:
            res = self._scan(works, follow)
        self.assertEqual(res["total"], 1)
        item = res["missing"][0]
        self.assertEqual(item["season"], 1)
        self.assertEqual(item["season_label"], "第一季")
        self.assertEqual(item["display_title"], "无职转生 第一季")
        self.assertEqual(item["work_id"], "c7b03755ca45")
        self.assertEqual(item["series_id"], "tmdb:94664")
        self.assertEqual(item["series_title"], "无职转生")
        self.assertEqual(item["tmdb"], "94664")
        self.assertEqual(item["path"], "动漫/2021年-冬季番/无职转生 第一季 (2021)")
        self.assertEqual(item["expected_episodes"], 23)
        self.assertEqual(item["target_season"], 1)
        self.assertEqual(item["tmdb_season"], 1)
        self.assertTrue(item["missing_season"])
        fss.assert_called_once()

    def test_work_id_target_scans_series_even_when_not_followed(self):
        works = self._real_split_single_season_works()
        seasons = [
            {"season": 1, "name": "第一季", "air_date": "2021-01-10", "episode_count": 23},
            {"season": 2, "name": "第二季", "air_date": "2023-07-03", "episode_count": 13},
            {"season": 3, "name": "第三季", "air_date": "2026-07-05", "episode_count": 14},
        ]
        with patch.object(BH.library, "get", side_effect=lambda meta, wid: next(
                (dict(w) for w in works if str(w["id"]) == str(wid)), None)), \
             patch.object(BH.library, "catalog_entry", side_effect=lambda wid: next(
                (dict(w) for w in works if str(w["id"]) == str(wid)), None)), \
             patch.object(BH, "_fetch_series_seasons", return_value=seasons) as fss:
            res = BH.scan_missing(self._cfg([]), meta_dir=str(self.meta),
                                  work_ids=["c7b03755ca45"])
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["missing"][0]["season"], 1)
        self.assertEqual(res["targets"][0]["work_id"], "c7b03755ca45")
        self.assertIn("无职转生", res["targets"][0]["display_title"])
        fss.assert_called_once()

    def test_start_target_records_context_and_hides_legacy_empty_job(self):
        work = {"id": "w-target", "title": "测试番 第一季", "path": "动漫/2026年-冬季番/测试番 第一季 (2026)",
                "year": "2026", "series_id": "tmdb:1", "series_title": "测试番",
                "season_number": 1, "seasons": [{"season": 1, "episodes": [{"ep": 1}]}]}
        with patch.object(BH.library, "get", return_value=dict(work)), \
             patch.object(BH.library, "catalog_entry", return_value=dict(work)):
            r = BH.start(self._cfg([]), background=False, work_ids=["w-target"])
        self.assertTrue(r["ok"])
        job = r["job"]
        self.assertEqual(job["total"], 0)
        self.assertEqual(job["target_work_id"], "w-target")
        self.assertIn("测试番", job["target_display"])
        # 旧版无 target 的 0/0 记录不再出现在 status 中
        sp = BH._default_state_path()
        data = BH._read_state(sp)
        data["current"] = {"id": "old-empty", "kind": "backfill_history", "status": "done",
                           "total": 0, "items": [], "started": 1, "ended": 2}
        data["history"] = [dict(data["current"])]
        BH._write_state(sp, data)
        st = BH.status(state_path=sp)
        self.assertIsNone(st.get("job"))
        self.assertEqual(st.get("history"), [])

    def test_real_single_season_season_number_only_fixture_detects_missing_seasons(self):
        # builtin_meta：全职法师 (2026) 只有一季（结构 Season 07），标题不带季号，
        # 真实季号只来自显式 season_number=7。
        eps = [{"ep": i, "name": f"第{i}集", "aired": f"2026-05-{i + 7:02d}"} for i in range(1, 13)]
        work = {
            "id": "2471d88021fb", "title": "全职法师", "year": "2026", "library": "动漫",
            "path": "动漫/2026年-春季番/全职法师 (2026)", "tmdb": "70311",
            "series_id": "tmdb:70311", "series_title": "全职法师",
            "season_number": 7, "season_label": "第七季", "episodes": 12,
            "seasons": [{"season": 7, "episodes": eps}],
        }
        self.assertEqual(BH._series_season_of_work(work), 7)
        labels = ["第一季", "第二季", "第三季", "第四季", "第五季", "第六季", "第七季"]
        starts = ["2016-09-02", "2017-09-01", "2018-09-01", "2019-09-01",
                  "2020-09-01", "2021-09-01", "2026-05-13"]
        infos = [{"season": i + 1, "name": labels[i], "air_date": starts[i], "episode_count": 12}
                 for i in range(7)]
        with patch.object(BH, "_fetch_series_seasons", return_value=infos) as fss:
            res = self._scan([work], [{"id": "2471d88021fb"}])
        self.assertEqual(res["total"], 6)
        self.assertEqual([x["season"] for x in res["missing"]], [1, 2, 3, 4, 5, 6])
        first = res["missing"][0]
        self.assertEqual(first["season_label"], "第一季")
        self.assertEqual(first["display_title"], "全职法师 第一季")
        self.assertEqual(first["path"], "动漫/2016年-夏季番/全职法师 第一季 (2016)")
        self.assertEqual(first["quarters"], ["2016年-夏季番"])
        self.assertEqual(first["work_id"], "2471d88021fb")
        self.assertEqual(first["series_id"], "tmdb:70311")
        self.assertEqual(first["tmdb"], "70311")
        self.assertEqual(first["target_season"], 1)
        self.assertEqual(first["expected_episodes"], 12)
        self.assertTrue(all(x["missing_season"] for x in res["missing"]))
        self.assertEqual(res["missing"][-1]["path"], "动漫/2021年-夏季番/全职法师 第六季 (2021)")
        fss.assert_called_once()
        # 用户层已有第一季完整元数据时不再报第一季
        sdir = self.upper / "动漫/2016年-夏季番/全职法师 第一季 (2016)/Season 01"
        sdir.mkdir(parents=True)
        for i in range(1, 13):
            (sdir / f"ep{i}.nfo").write_text("<episodedetails/>", encoding="utf-8")
        with patch.object(BH, "_fetch_series_seasons", return_value=infos):
            res2 = self._scan([work], [{"id": "2471d88021fb"}])
        self.assertEqual([x["season"] for x in res2["missing"]], [2, 3, 4, 5, 6])

    def test_strict_title_season_ignores_part_suffix_and_prefers_explicit_fields(self):
        self.assertEqual(BH._season_from_title_strict("无职转生 第二季 ～到了异世界～ 第2部分"), 2)
        self.assertEqual(BH._season_from_title_strict("某番 第2部分"), 0)
        self.assertEqual(BH._season_from_title_strict("某番 Season 2"), 2)
        self.assertEqual(BH._season_from_title_strict("某番 S02"), 2)
        work = {"title": "无职转生 第二季", "season_number": 2,
                "seasons": [{"season": 1, "episodes": [{"ep": 1}]}]}
        self.assertEqual(BH._series_season_of_work(work), 2)
        no_marker = {"title": "全职法师", "season_number": 7,
                     "seasons": [{"season": 7, "episodes": [{"ep": 1}]}]}
        self.assertEqual(BH._series_season_of_work(no_marker), 7)
        multi = {"title": "某番", "season_number": 2,
                 "seasons": [{"season": 1, "episodes": []}, {"season": 2, "episodes": []}]}
        self.assertEqual(BH._series_season_of_work(multi), 0)
        self.assertEqual(BH._series_identity(work, {"series_id": "ref:sid"}),
                         ("id:ref:sid", "ref:sid", "无职转生 第二季"))
        self.assertEqual(BH._series_identity({**work, "series_id": "tmdb:94664",
                                              "series_title": "无职转生"}),
                         ("id:tmdb:94664", "tmdb:94664", "无职转生"))
        self.assertEqual(BH._series_identity({"series_title": "某系列"}), ("title:某系列", "", "某系列"))
        self.assertEqual(BH._series_identity({}), ("", "", ""))

    def test_concurrent_start_dedupes_active_job(self):
        work = _work()
        gate = threading.Event()
        started = threading.Event()

        def slow_fill(item, w, upper_root, log=None):
            started.set()
            gate.wait(timeout=5)
            return "skipped", "test", "", 0

        with patch.object(BH, "_fill_item", side_effect=slow_fill), \
             patch.object(BH.library, "get", return_value=work), \
             patch.object(BH.library, "catalog_entry", return_value=work):
            r1 = BH.start(self._cfg([{"id": "w1"}]), background=True)
            self.assertTrue(r1["ok"])
            self.assertTrue(started.wait(timeout=5))
            r2 = BH.start(self._cfg([{"id": "w1"}]), background=True)
            self.assertTrue(r2["ok"])
            self.assertTrue(r2["deduped"])
            self.assertEqual(r2["job"]["id"], r1["job"]["id"])
            gate.set()
            for _ in range(100):
                st = BH.status(r1["job"]["id"])
                if st["job"] and st["job"]["status"] not in ("queued", "running"):
                    break
                time.sleep(0.02)
            self.assertEqual(BH.status(r1["job"]["id"])["job"]["status"], "done")


class BackfillHistoryApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import main as A
        cls.A = A
        cls.tmp = tempfile.TemporaryDirectory()
        cls.patch_cfg = patch.object(A.C, "CFG_PATH", cls.tmp.name + "/config.json")
        cls.patch_cfg.start()
        cls.ready = A._LAYOUT_READY.is_set()
        A._LAYOUT_READY.set()
        cls.server = A.ThreadingHTTPServer(("127.0.0.1", 0), A.H)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = "http://127.0.0.1:%d" % cls.server.server_port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.patch_cfg.stop()
        if not cls.ready:
            cls.A._LAYOUT_READY.clear()
        cls.tmp.cleanup()

    def call(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data,
            headers={"Content-Type": "application/json"} if data else {})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)

    def test_meta_job_history_includes_backfill_target_name_and_season(self):
        A = self.A
        item = {"work_id": "w2", "title": "无职转生", "display_title": "无职转生 第一季",
                "season": 1, "season_label": "第一季", "status": "filled"}
        hist_job = {"id": "bh1", "status": "done", "total": 1, "filled": 1,
                    "started": 1, "ended": 2, "items": [item], "last_item": item}
        with patch.object(A.backfill_history, "status", return_value={
                "ok": True, "current": None, "history": [hist_job]}), \
             patch.object(A.metajobs, "snapshot", return_value={"history": [], "labels": {}}):
            r = self.call("/api/meta/job")
        entry = next(x for x in r["history"] if x.get("kind") == "backfill_history")
        self.assertEqual(entry["work_id"], "w2")
        self.assertEqual(entry["season"], 1)
        self.assertEqual(entry["season_label"], "第一季")
        self.assertIn("无职转生 第一季", entry["title"])
        self.assertEqual(entry["targets"][0]["display_title"], "无职转生 第一季")

    def test_status_start_retry_and_missing_routes(self):
        A = self.A
        with patch.object(A.backfill_history, "status", return_value={
                "ok": True, "job": {"id": "j1", "status": "done"}, "status": "done"}) as st:
            r = self.call("/api/meta/backfill_history/status?job_id=j1")
            self.assertTrue(r["ok"])
            self.assertEqual(r["job"]["id"], "j1")
            st.assert_called_once_with("j1")
        with patch.object(A.backfill_history, "start", return_value={
                "ok": True, "deduped": False, "job": {"id": "j2"}}) as start:
            r = self.call("/api/meta/backfill_history/start", {})
            self.assertTrue(r["ok"] and r["started"])
            self.assertEqual(r["job"]["id"], "j2")
            self.assertFalse(start.call_args.kwargs.get("retry", False))
        with patch.object(A.backfill_history, "start", return_value={
                "ok": True, "deduped": False, "job": {"id": "j3", "retry_of": "j2"}}) as start:
            r = self.call("/api/meta/backfill_history/retry", {"job_id": "j2"})
            self.assertTrue(r["ok"] and r["started"])
            self.assertTrue(start.call_args.kwargs.get("retry"))
            self.assertEqual(start.call_args.kwargs.get("retry_of"), "j2")
        with patch.object(A.backfill_history, "scan_missing", return_value={
                "ok": True, "missing": [], "total": 0}) as scan:
            r = self.call("/api/meta/backfill_history/missing")
            self.assertTrue(r["ok"])
            self.assertEqual(r["total"], 0)
            scan.assert_called_once()


if __name__ == "__main__":
    unittest.main()
