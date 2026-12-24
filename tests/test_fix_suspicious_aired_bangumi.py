import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import fix_suspicious_aired_bangumi as F  # noqa: E402
import sync_episode_nfo_plots as SY  # noqa: E402


def _nfo(aired=""):
    tag = ("<aired>%s</aired>" % aired) if aired else "<aired></aired>"
    return ("<episodedetails>\n  <title>t</title>\n  %s\n</episodedetails>\n" % tag)


def _raw(ep, airdate):
    return {"ep": ep, "sort": ep, "airdate": airdate, "type": 0}


class SuspiciousAiredBangumiTest(unittest.TestCase):
    def _build(self, episodes, season_no=1, title="测试作品", year=2026,
               subject="574794", nfo_dates=None, nfo_missing=()):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        base = Path(d.name)
        meta = base / "meta"
        rel = "动漫/2026年-夏季番/%s (%s)" % (title, year)
        sdir = meta / rel / ("Season %02d" % season_no)
        sdir.mkdir(parents=True)
        for ep in episodes:
            if ep["ep"] in nfo_missing:
                continue
            date = (nfo_dates or {}).get(ep["ep"], ep.get("aired", ""))
            (sdir / ("Test - S%02dE%02d.nfo" % (season_no, ep["ep"]))).write_text(
                _nfo(date), encoding="utf-8")
        catalog = {"works": [{
            "id": "w1", "title": title, "year": str(year), "path": rel,
            "seasons": [{"season": season_no, "episodes": episodes}],
        }]}
        (meta / "catalog.json.gz").write_bytes(
            gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
        state = {"subjects": {subject: {"work_id": "w1"}}}
        (meta / "automation").mkdir(parents=True, exist_ok=True)
        (meta / "automation" / "bangumi-state.json").write_text(
            json.dumps(state), encoding="utf-8")
        return meta, catalog

    def _episodes(self):
        return [
            {"ep": 1, "aired": "2026-07-23", "plot": "p", "name": "a"},
            {"ep": 2, "aired": "2022-03-18", "plot": "p", "name": "b"},
            {"ep": 3, "aired": "2022-03-18", "plot": "p", "name": "c"},
        ]

    def test_suspicious_numbers_flags_early_year(self):
        work = {"id": "w1", "year": "2026"}
        season = {"season": 1, "episodes": self._episodes()}
        self.assertEqual(F.suspicious_numbers(work, season, []), {2, 3})

    def test_season_plan_fixes_only_suspicious_episodes(self):
        meta, _ = self._build(self._episodes())
        catalog = F.load_catalog(meta)
        work = catalog["works"][0]
        season = work["seasons"][0]
        sus = F.suspicious_numbers(work, season, [])
        dates = {1: "2026-07-23", 2: "2026-07-30", 3: ""}
        items, reason = F.season_plan(work, season, sus, dates)
        self.assertEqual(reason, "")
        self.assertEqual(len(items), 1)
        self.assertEqual((items[0]["episode"], items[0]["old"], items[0]["aired"]),
                         (2, "2022-03-18", "2026-07-30"))

    def test_season_plan_anchor_conflict_skips_season(self):
        meta, _ = self._build(self._episodes())
        work = F.load_catalog(meta)["works"][0]
        season = work["seasons"][0]
        sus = F.suspicious_numbers(work, season, [])
        dates = {1: "2026-07-24", 2: "2026-07-30", 3: "2026-08-06"}
        _, reason = F.season_plan(work, season, sus, dates)
        self.assertEqual(reason, "anchor_conflict")

    def test_season_plan_requires_structure_subset(self):
        meta, _ = self._build(self._episodes())
        work = F.load_catalog(meta)["works"][0]
        season = work["seasons"][0]
        sus = F.suspicious_numbers(work, season, [])
        dates = {1: "2026-07-23", 2: "2026-07-30"}  # 缺第 3 集的 Bangumi 记录
        _, reason = F.season_plan(work, season, sus, dates)
        self.assertEqual(reason, "structure")

    def test_season_plan_allows_extra_bangumi_episodes(self):
        meta, _ = self._build(self._episodes())
        work = F.load_catalog(meta)["works"][0]
        season = work["seasons"][0]
        sus = F.suspicious_numbers(work, season, [])
        # Bangumi 多出第 4 集（连载作品已排整季集数）
        dates = {1: "2026-07-23", 2: "2026-07-30", 3: "2026-08-06", 4: "2026-08-13"}
        items, reason = F.season_plan(work, season, sus, dates)
        self.assertEqual(reason, "")
        self.assertEqual([it["episode"] for it in items], [2, 3])

    def test_season_plan_rejects_year_mismatch_and_invalid_dates(self):
        meta, _ = self._build(self._episodes())
        work = F.load_catalog(meta)["works"][0]
        season = work["seasons"][0]
        sus = F.suspicious_numbers(work, season, [])
        # 2019 / 2099 / 空 都不是合法可写日期
        dates = {1: "2026-07-23", 2: "2019-01-01", 3: "2099"}
        items, reason = F.season_plan(work, season, sus, dates)
        self.assertEqual(items, [])
        self.assertEqual(reason, "no_fixable")

    def test_season_plan_no_anchor_skips(self):
        eps = [
            {"ep": 1, "aired": "2022-01-01"},
            {"ep": 2, "aired": "2022-01-02"},
        ]
        meta, _ = self._build(eps)
        work = F.load_catalog(meta)["works"][0]
        season = work["seasons"][0]
        sus = F.suspicious_numbers(work, season, [])
        self.assertEqual(sus, {1, 2})
        dates = {1: "2026-01-01", 2: "2026-01-02"}
        _, reason = F.season_plan(work, season, sus, dates)
        self.assertEqual(reason, "no_anchor")

    def test_collect_skips_work_with_multiple_subjects(self):
        meta, _ = self._build(self._episodes())
        p = meta / "automation" / "bangumi-state.json"
        p.write_text(json.dumps({"subjects": {
            "574794": {"work_id": "w1"}, "574795": {"work_id": "w1"}}}),
            encoding="utf-8")
        res = F.collect(meta, fetch=lambda sid: [_raw(1, "2026-07-23"),
                                                 _raw(2, "2026-07-30"),
                                                 _raw(3, "2026-08-06")])
        self.assertEqual(res["count"], 0)
        self.assertEqual(res["works"], 0)

    def test_collect_skips_conflicting_episode_map(self):
        meta, _ = self._build(self._episodes())
        raws = [_raw(1, "2026-07-23"), _raw(1, "2026-07-30"),
                _raw(2, "2026-07-30"), _raw(3, "2026-08-06")]
        res = F.collect(meta, fetch=lambda sid: raws)
        self.assertEqual(res["count"], 0)
        self.assertEqual(res["skipped"].get("bgm_conflict"), 1)

    def test_collect_and_apply_update_catalog_and_nfo(self):
        meta, _ = self._build(self._episodes())
        raws = [_raw(1, "2026-07-23"), _raw(2, "2026-07-30"), _raw(3, "2099")]
        res = F.collect(meta, fetch=lambda sid: raws)
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["items"][0]["aired"], "2026-07-30")

        catalog = F.load_catalog(meta)
        stats = F.apply_all(meta, res["items"], catalog)
        self.assertEqual(stats["updated_fields"], 1)
        self.assertEqual(stats["nfo_written"], 1)
        self.assertEqual(stats["nfo_missing"], 0)
        saved = F.load_catalog(meta)
        eps = saved["works"][0]["seasons"][0]["episodes"]
        self.assertEqual(eps[1]["aired"], "2026-07-30")
        self.assertEqual(eps[2]["aired"], "2022-03-18")  # 没证据的集不动
        nfo = next((meta / "动漫" / "2026年-夏季番" / "测试作品 (2026)" /
                    "Season 01").glob("*E02.nfo"))
        self.assertIn("<aired>2026-07-30</aired>", nfo.read_text(encoding="utf-8"))
        self.assertTrue(Path(stats["backup_dir"]).is_dir())
        self.assertNotIn("meta", Path(stats["backup_dir"]).relative_to(meta.parent).parts)

        added = F.merge_provenance(meta / F.PROVENANCE, res["items"])
        self.assertEqual(added, 1)
        rows = json.loads((meta / F.PROVENANCE).read_text(encoding="utf-8"))
        self.assertEqual(rows[0]["subject"], 574794)
        self.assertEqual(rows[0]["source"], "bangumi")
        self.assertEqual(F.merge_provenance(meta / F.PROVENANCE, res["items"]), 0)

        # 幂等：再 collect 已无可纠正项（剩下第 3 集无可用日期）
        res2 = F.collect(meta, fetch=lambda sid: raws)
        self.assertEqual(res2["count"], 0)

    def test_apply_skips_concurrently_changed_episode(self):
        meta, _ = self._build(self._episodes())
        items = [{"work": "测试作品", "work_id": "w1",
                  "work_path": "动漫/2026年-夏季番/测试作品 (2026)",
                  "subject": "574794", "season": 1, "episode": 2,
                  "old": "2022-03-18", "aired": "2026-07-30"}]
        catalog = F.load_catalog(meta)
        catalog["works"][0]["seasons"][0]["episodes"][1]["aired"] = "2026-07-31"
        stats = F.apply_all(meta, items, catalog)
        self.assertEqual(stats["updated_fields"], 0)
        self.assertEqual(stats["nfo_written"], 0)

    def test_apply_counts_missing_nfo(self):
        meta, _ = self._build(self._episodes(), nfo_missing=(2,))
        items = [{"work": "测试作品", "work_id": "w1",
                  "work_path": "动漫/2026年-夏季番/测试作品 (2026)",
                  "subject": "574794", "season": 1, "episode": 2,
                  "old": "2022-03-18", "aired": "2026-07-30"}]
        catalog = F.load_catalog(meta)
        stats = F.apply_all(meta, items, catalog)
        self.assertEqual(stats["updated_fields"], 1)
        self.assertEqual(stats["nfo_written"], 0)
        self.assertEqual(stats["nfo_missing"], 1)
        self.assertEqual(F.load_catalog(meta)["works"][0]["seasons"][0]["episodes"][1]["aired"],
                         "2026-07-30")

    def test_restore_puts_back_catalog_and_nfo(self):
        meta, _ = self._build(self._episodes())
        raws = [_raw(1, "2026-07-23"), _raw(2, "2026-07-30"), _raw(3, "2026-08-06")]
        res = F.collect(meta, fetch=lambda sid: raws)
        before = F.load_catalog(meta)
        before_nfo = next((meta / "动漫" / "2026年-夏季番" / "测试作品 (2026)" /
                           "Season 01").glob("*E02.nfo")).read_text(encoding="utf-8")
        catalog = F.load_catalog(meta)
        stats = F.apply_all(meta, res["items"], catalog)
        self.assertEqual(stats["updated_fields"], 2)
        F.restore(meta, stats["backup_dir"])
        after = F.load_catalog(meta)
        self.assertEqual(after, before)
        after_nfo = next((meta / "动漫" / "2026年-夏季番" / "测试作品 (2026)" /
                          "Season 01").glob("*E02.nfo")).read_text(encoding="utf-8")
        self.assertEqual(after_nfo, before_nfo)

    def test_nfo_set_aired_inserts_and_replaces(self):
        self.assertIsNone(F._nfo_set_aired(_nfo(""), "bad"))
        replaced = F._nfo_set_aired(_nfo("2019-01-01"), "2026-07-30")
        self.assertIn("<aired>2026-07-30</aired>", replaced)
        untouched = "<episodedetails>\n  <title>x</title>\n</episodedetails>\n"
        inserted = F._nfo_set_aired(untouched, "2026-07-30")
        self.assertIn("  <aired>2026-07-30</aired>\n</episodedetails>", inserted)


if __name__ == "__main__":
    unittest.main()
