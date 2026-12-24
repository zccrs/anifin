import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_episode_tmdb_offset as B


class TmdbOffsetTest(unittest.TestCase):
    def _build(self, rule=None, work_tmdb="69346", names=None, plots=None,
               aired=None, season_no=1):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        meta = Path(d.name) / "meta"
        rel = "动漫/2026年-夏季番/迷你幼女战记2 (2026)"
        work_dir = meta / rel
        season_dir = work_dir / ("Season %02d" % season_no)
        season_dir.mkdir(parents=True)
        meta.joinpath("automation").mkdir(parents=True)
        meta.joinpath("provenance").mkdir(parents=True)
        dates = aired or ["2026-%02d-%02d" % (7 + (i // 4), 8 + 7 * (i % 4)) for i in range(12)]
        eps = []
        for i in range(12):
            n = i + 1
            name = (names if names is not None else ["莱茵的恶魔"] * 12)[i]
            plot = (plots if plots is not None else ["旧简介"] * 12)[i]
            eps.append({"ep": n, "name": name, "plot": plot, "aired": dates[i],
                        "rating": "", "thumb": "Season 01/w1-S%02dE%02d-tmdb.webp" % (season_no, n)})
            (season_dir / ("Youjo Shenki 2 - S%02dE%02d.nfo" % (season_no, n))).write_text(
                '<?xml version="1.0" encoding="utf-8"?>\n<episodedetails>\n'
                '  <title>%s</title>\n  <plot>%s</plot>\n  <aired>%s</aired>\n'
                '</episodedetails>' % (eps[-1]["name"], eps[-1]["plot"], dates[i]),
                encoding="utf-8")
            (season_dir / ("w1-S%02dE%02d-tmdb.webp" % (season_no, n))).write_bytes(b"RIFFold")
        catalog = {"works": [{
            "id": "w1", "title": "迷你幼女战记2", "year": "2026", "path": rel,
            "tmdb": work_tmdb,
            "seasons": [{"season": season_no, "episodes": eps}],
        }]}
        (meta / "catalog.json.gz").write_bytes(
            gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
        meta.joinpath("automation", "bangumi-state.json").write_text(
            json.dumps({"subjects": {"658254": {"work_id": "w1"}}}), encoding="utf-8")
        rules = rule if rule is not None else [{
            "bangumiType": 0, "start": 1, "end": 12, "episodeStart": 18,
            "season": 0, "tmdbId": 69346}]
        meta.joinpath("bangumi_tmdb.json").write_text(json.dumps({
            "658254": {"bangumiId": 658254, "targets": [{"type": "tv", "id": 69346, "season": 0}],
                       "rules": rules}}), encoding="utf-8")
        return meta, rel, dates

    def _season(self, dates, season_no=0, ep_start=18):
        eps = []
        for i in range(12):
            n = i + 1
            eps.append({
                "episode_number": ep_start + i,
                "name": "迷你幼女战记2 #%02d" % n if n < 12 else "第 29 集",
                "overview": "沙罗曼达战斗群已经组建了新成员。" if n < 12 else "",
                "air_date": dates[i],
                "still_path": "/still%02d.jpg" % n if n < 12 else "",
            })
        return {"season_number": season_no, "episodes": eps}

    def _plan(self, meta, payload):
        return B.plan(meta, "k", season_fn=lambda tid, sn: payload)

    def test_plan_maps_offset_and_guards_placeholder(self):
        meta, rel, dates = self._build(names=["莱茵的恶魔"] * 12, plots=["旧简介"] * 12)
        res = self._plan(meta, self._season(dates))
        self.assertEqual(res["count"], 1)
        item = res["items"][0]
        self.assertEqual((item["tmdb"], item["tmdb_season"], item["episode_start"]),
                         ("69346", 0, 18))
        rows = item["episodes"]
        self.assertEqual(rows[0]["tmdb_ep"], 18)
        self.assertEqual(rows[0]["name"], "迷你幼女战记2 #01")
        self.assertIn("沙罗曼达战斗群", rows[0]["plot"])
        # TMDB 占位名「第 29 集」不采用，回落 catalog 占位；无简介则清空旧串味简介
        self.assertEqual(rows[11]["tmdb_ep"], 29)
        self.assertEqual(rows[11]["name"], "第12集")
        self.assertEqual(rows[11]["plot"], "")

    def test_plan_skips_identity_rule(self):
        meta, _, dates = self._build(rule=[{
            "start": 1, "end": 12, "episodeStart": 1, "season": 1, "tmdbId": 69346}])
        res = self._plan(meta, self._season(dates, ep_start=1))
        self.assertEqual(res["count"], 0)
        self.assertEqual(res["skipped"].get("identity"), 1)

    def test_plan_skips_date_mismatch(self):
        meta, _, dates = self._build()
        payload = self._season(dates)
        payload["episodes"][3]["air_date"] = "2020-01-01"
        res = self._plan(meta, payload)
        self.assertEqual(res["count"], 0)
        self.assertEqual(res["skipped"].get("date_mismatch"), 1)

    def test_plan_skips_tmdb_mismatch_and_multi_rule(self):
        meta, _, dates = self._build(work_tmdb="999")
        res = self._plan(meta, self._season(dates))
        self.assertEqual(res["skipped"].get("tmdb_mismatch"), 1)
        meta2, _, dates2 = self._build(rule=[
            {"start": 1, "end": 6, "episodeStart": 18, "season": 0, "tmdbId": 69346},
            {"start": 7, "end": 12, "episodeStart": 24, "season": 0, "tmdbId": 69346}])
        res2 = self._plan(meta2, self._season(dates2))
        self.assertEqual(res2["skipped"].get("multi_rule"), 1)

    def test_plan_skips_unchanged(self):
        dates = ["2026-07-08", "2026-07-15", "2026-07-22", "2026-07-29",
                 "2026-08-05", "2026-08-12", "2026-08-19", "2026-08-26",
                 "2026-09-02", "2026-09-09", "2026-09-16", "2026-09-23"]
        names = ["迷你幼女战记2 #%02d" % i if i < 12 else "第12集" for i in range(1, 13)]
        plots = ["沙罗曼达战斗群已经组建了新成员。"] * 11 + [""]
        meta, _, _ = self._build(names=names, plots=plots, aired=dates)
        res = self._plan(meta, self._season(dates))
        self.assertEqual(res["count"], 0)
        self.assertEqual(res["skipped"].get("unchanged"), 1)

    def test_plan_single_rule_but_not_covering_all_eps(self):
        meta, _, dates = self._build(rule=[{
            "start": 1, "end": 6, "episodeStart": 18, "season": 0, "tmdbId": 69346}])
        res = self._plan(meta, self._season(dates))
        self.assertEqual(res["skipped"].get("episode_range"), 1)

    def test_apply_updates_catalog_nfo_thumbs_and_provenance(self):
        meta, rel, dates = self._build()
        res = self._plan(meta, self._season(dates))
        downloaded = []

        def download(still):
            downloaded.append(still)
            return b"RIFFnew" + still.encode()

        def convert(data, dest):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)

        stats = B.apply_plan(meta, res, download_fn=download, convert_fn=convert)
        self.assertEqual(stats["works"], 1)
        self.assertEqual(stats["episodes"], 12)
        self.assertEqual(stats["thumbs"], 11)
        self.assertEqual(len(downloaded), 11)
        catalog = json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))
        eps = catalog["works"][0]["seasons"][0]["episodes"]
        self.assertEqual(eps[0]["name"], "迷你幼女战记2 #01")
        self.assertEqual(eps[11]["name"], "第12集")
        self.assertEqual(eps[11]["plot"], "")
        self.assertEqual(eps[0]["aired"], dates[0])
        nfo = (meta / rel / "Season 01" / "Youjo Shenki 2 - S01E01.nfo").read_text(encoding="utf-8")
        self.assertIn("<title>迷你幼女战记2 #01</title>", nfo)
        self.assertIn("沙罗曼达战斗群", nfo)
        thumb = meta / rel / "Season 01" / "w1-S01E01-tmdb.webp"
        self.assertTrue(thumb.read_bytes().startswith(b"RIFFnew"))
        prov = json.loads((meta / "provenance" / B.PROV_OFFSETS).read_text(encoding="utf-8"))
        self.assertEqual(prov[0]["tmdb_season"], 0)
        self.assertEqual(prov[0]["episode_start"], 18)
        plots = json.loads((meta / "provenance" / B.PROV_PLOTS).read_text(encoding="utf-8"))
        self.assertEqual(len(plots), 12)
        self.assertEqual(plots[0]["tmdb_season"], 0)
        # 二次 plan 应识别 already_fixed
        again = self._plan(meta, self._season(dates))
        self.assertEqual(again["skipped"].get("already_fixed"), 1)

    def test_apply_accepts_only_chinese_plot(self):
        meta, _, dates = self._build(plots=["旧简介"] * 12)
        payload = self._season(dates)
        for e in payload["episodes"][:3]:
            e["overview"] = "English overview only"
        res = self._plan(meta, payload)
        rows = res["items"][0]["episodes"]
        self.assertEqual(rows[0]["plot"], "")
        self.assertTrue(rows[3]["plot"])

    def test_backup_copies_catalog_work_and_provenance(self):
        meta, rel, dates = self._build()
        res = self._plan(meta, self._season(dates))
        (meta / "provenance" / B.PROV_PLOTS).write_text("[]", encoding="utf-8")
        bdir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(bdir, ignore_errors=True))
        B.backup(meta, res["items"], bdir)
        self.assertTrue((bdir / "catalog.json.gz").is_file())
        self.assertTrue((bdir / "tree" / rel / "Season 01").is_dir())
        self.assertTrue((bdir / "provenance" / B.PROV_PLOTS).is_file())


if __name__ == "__main__":
    unittest.main()
