import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_episode_thumbs_bangumi as B


class BangumiMappingThumbsTest(unittest.TestCase):
    def _build(self, episodes, season_no=1, subject="9001",
               rule=None, mapping=True):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        base = Path(d.name)
        meta = base / "meta"
        rel = "动漫/2026年-夏季番/测试作品 (2026)"
        work = meta / rel
        season_dir = work / ("Season %02d" % season_no)
        season_dir.mkdir(parents=True)
        for ep in episodes:
            (season_dir / ("Test - S%02dE%02d.nfo" % (season_no, ep["ep"]))).write_text(
                "<episodedetails/>", encoding="utf-8")
        catalog = {"works": [{
            "id": "w1", "title": "测试作品", "path": rel, "tmdb": "123",
            "seasons": [{"season": season_no, "episodes": episodes}],
        }]}
        (meta / "catalog.json.gz").write_bytes(
            gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
        (meta / "automation").mkdir(parents=True)
        (meta / "automation" / "bangumi-state.json").write_text(
            json.dumps({"subjects": {subject: {"work_id": "w1"}}}), encoding="utf-8")
        mdir = base / "mapping"
        mdir.mkdir()
        if mapping:
            r = rule or {"bangumiType": 0, "tmdbId": 123, "season": 1,
                         "start": 1, "end": 10, "episodeStart": 1}
            (mdir / ("%s.json" % subject)).write_text(
                json.dumps({"rules": [r]}), encoding="utf-8")
        return meta, catalog, mdir

    def _season(self, eps):
        return {"episodes": [
            {"episode_number": n, "air_date": a, "still_path": s, "overview": o}
            for n, a, s, o in eps]}

    def _collect(self, meta, mdir, seasons):
        return B.collect(meta, "k", mapping_dir=mdir, workers=1,
                         season_fn=lambda tid, sn: seasons[sn])

    def test_align_rule_maps_episode_numbers(self):
        cat = {1: {"aired": "2026-07-04"}, 2: {"aired": "2026-07-11"}}
        tmdb = B.parse_tmdb_eps(self._season([
            (1, "2026-07-04", "/a.jpg", ""), (2, "2026-07-11", "/b.jpg", "")]))
        mapping, reason, ev = B.align_rule(
            cat, tmdb, {"start": 1, "end": 10, "episodeStart": 1})
        self.assertEqual(reason, "ok")
        self.assertEqual(mapping, {1: 1, 2: 2})
        self.assertEqual(ev["overlap"], 2)

    def test_episode_start_offset_and_range(self):
        cat = {1: {"aired": "2026-07-04"}, 2: {"aired": "2026-07-11"}}
        tmdb = B.parse_tmdb_eps(self._season([
            (5, "2026-07-04", "", ""), (6, "2026-07-11", "", "")]))
        mapping, reason, _ = B.align_rule(
            cat, tmdb, {"start": 1, "end": 1, "episodeStart": 5})
        self.assertEqual(reason, "ok")
        self.assertEqual(mapping, {1: 5})

    def test_one_day_drift_accepted_but_week_conflict_rejected(self):
        cat = {1: {"aired": "2026-07-04"}, 2: {"aired": "2026-07-11"}}
        tmdb = B.parse_tmdb_eps(self._season([
            (1, "2026-07-05", "", ""), (2, "2026-07-12", "", "")]))
        mapping, reason, _ = B.align_rule(
            cat, tmdb, {"start": 1, "end": 10, "episodeStart": 1})
        self.assertEqual(reason, "ok")
        self.assertEqual(len(mapping), 2)
        tmdb_bad = B.parse_tmdb_eps(self._season([
            (1, "2026-07-12", "", ""), (2, "2026-07-19", "", "")]))
        self.assertEqual(
            B.align_rule(cat, tmdb_bad, {"start": 1, "end": 10, "episodeStart": 1})[1],
            "conflict")

    def test_no_overlap_without_dates(self):
        cat = {1: {"ep": 1}, 2: {"ep": 2}}
        tmdb = B.parse_tmdb_eps(self._season([(1, "", "/a.jpg", ""), (2, "", "/b.jpg", "")]))
        self.assertEqual(
            B.align_rule(cat, tmdb, {"start": 1, "end": 10, "episodeStart": 1})[1],
            "no_overlap")

    def test_collect_fills_thumb_and_chinese_plot_only(self):
        meta, _, mdir = self._build([
            {"ep": 1, "aired": "2026-07-05", "thumb": "Season 01/x.webp",
             "plot": "已有简介"},
            {"ep": 2, "aired": "2026-07-12"},
            {"ep": 3, "aired": "2026-07-19"},
        ])
        seasons = {1: self._season([
            (1, "2026-07-04", "/s1.jpg", "现有简介"),
            (2, "2026-07-11", "/s2.jpg", "中文分集简介内容。"),
            (3, "2026-07-18", "/s3.jpg", "日本語のあらすじです"),
        ])}
        res = self._collect(meta, mdir, seasons)
        thumbs = res["thumbs"]
        self.assertEqual([it["episode"] for it in thumbs], [2, 3])
        self.assertEqual(thumbs[0]["dest"],
                         str(meta / "动漫/2026年-夏季番/测试作品 (2026)"
                             / "Season 01" / "Test - S01E02-thumb.webp"))
        self.assertEqual(thumbs[0]["thumb"], "Season 01/Test - S01E02-thumb.webp")
        self.assertEqual(thumbs[0]["via"], "bangumi-tmdb")
        plots = res["plots"]
        self.assertEqual([it["episode"] for it in plots], [2])
        self.assertEqual(plots[0]["plot"], "中文分集简介内容。")

    def test_collect_skips_work_on_conflicting_dates(self):
        meta, _, mdir = self._build([
            {"ep": 1, "aired": "2026-07-04"},
            {"ep": 2, "aired": "2026-07-11"},
        ])
        seasons = {1: self._season([
            (1, "2026-07-12", "/s1.jpg", ""),
            (2, "2026-07-19", "/s2.jpg", ""),
        ])}
        res = self._collect(meta, mdir, seasons)
        self.assertEqual(res["items"], [])
        self.assertEqual(res["skipped"]["conflict"], 1)

    def test_collect_skips_missing_mapping_or_non_main_rule(self):
        meta, _, mdir = self._build([{"ep": 1, "aired": "2026-07-04"}], mapping=False)
        seasons = {1: self._season([(1, "2026-07-04", "/s1.jpg", "")])}
        res = self._collect(meta, mdir, seasons)
        self.assertEqual(res["skipped"]["no_mapping"], 1)
        meta2, _, mdir2 = self._build(
            [{"ep": 1, "aired": "2026-07-04"}],
            rule={"bangumiType": 1, "tmdbId": 123, "season": 1,
                  "start": 1, "end": 1, "episodeStart": 1})
        res2 = self._collect(meta2, mdir2, seasons)
        self.assertEqual(res2["skipped"]["no_rule"], 1)

    def test_apply_writes_catalog_and_provenance_idempotent(self):
        meta, catalog, _ = self._build([
            {"ep": 1, "aired": "2026-07-04", "thumb": "Season 01/old.webp"},
            {"ep": 2, "aired": "2026-07-11"},
        ])
        items = [
            {"work": "测试作品", "work_path": "动漫/2026年-夏季番/测试作品 (2026)",
             "tmdb": "123", "tmdb_season": 1, "season": 1, "episode": 2,
             "still": "/s2.jpg", "via": "bangumi-tmdb",
             "dest": str(meta / "动漫/2026年-夏季番/测试作品 (2026)"
                         / "Season 01" / "Test - S01E02-thumb.webp"),
             "thumb": "Season 01/Test - S01E02-thumb.webp"},
            {"work": "测试作品", "work_path": "动漫/2026年-夏季番/测试作品 (2026)",
             "tmdb": "123", "tmdb_season": 1, "season": 1, "episode": 1,
             "plot": "中文简介第二个", "via": "bangumi-tmdb"},
        ]
        written = []

        def fake_download(still):
            written.append(still)
            return b"\xff\xd8fake-jpeg"

        def fake_convert(data, dest):
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            Path(dest).write_bytes(b"RIFF1234WEBP" + data)

        stats = B.apply_all(meta, items, catalog,
                            download_fn=fake_download, convert_fn=fake_convert)
        self.assertEqual(stats["written"], 1)
        self.assertEqual(stats["thumbs_updated"], 1)
        self.assertEqual(stats["plots_updated"], 1)
        self.assertEqual(stats["errors"], [])
        out = json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))
        eps = out["works"][0]["seasons"][0]["episodes"]
        self.assertEqual(eps[0]["thumb"], "Season 01/old.webp")
        self.assertEqual(eps[0]["plot"], "中文简介第二个")
        self.assertEqual(eps[1]["thumb"], "Season 01/Test - S01E02-thumb.webp")
        prov = meta / "provenance" / "tmdb_episode_thumbs.json"
        added = B.merge_provenance(prov, items, ["still"])
        self.assertEqual(added, 2)
        rows = json.loads(prov.read_text(encoding="utf-8"))
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["mapping"] == "bangumi-tmdb" for r in rows))
        self.assertEqual(B.merge_provenance(prov, items, ["still"]), 0)
        stats2 = B.apply_all(meta, items, out,
                             download_fn=fake_download, convert_fn=fake_convert)
        self.assertEqual(stats2["reused"], 1)
        self.assertEqual(stats2["thumbs_updated"], 0)
        self.assertEqual(stats2["plots_updated"], 0)


if __name__ == "__main__":
    unittest.main()
