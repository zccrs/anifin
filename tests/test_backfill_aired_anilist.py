import gzip
import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_aired_anilist as B  # noqa: E402

JST_TS = {  # ep -> airingAt（JST 口径的 2022-06-05 起每天一集）
    1: 1654394400,   # 2022-06-05 11:00 JST
    2: 1654480800,   # 2022-06-06
    3: 1654567200,   # 2022-06-07
    4: 1654653600,   # 2022-06-08
}


def media(aid, episodes, dates, extra_nodes=None):
    nodes = [{"episode": ep, "airingAt": ts} for ep, ts in dates.items()]
    nodes += list(extra_nodes or [])
    return {"id": aid, "episodes": episodes, "airingSchedule": {"nodes": nodes}}


class AiredAnilistHelpersTest(unittest.TestCase):
    def test_jst_date_conversion(self):
        self.assertEqual(B.jst_date(1654394400), "2022-06-05")
        # 15:30 UTC = 次日 00:30 JST → 按 JST 归日（不是 UTC 的 06-05）
        ts = int(datetime(2022, 6, 5, 15, 30, tzinfo=timezone.utc).timestamp())
        self.assertEqual(B.jst_date(ts), "2022-06-06")
        for bad in (None, "", 0, -1, "abc", []):
            self.assertEqual(B.jst_date(bad), "")

    def test_parse_nodes_keeps_first_and_skips_bad(self):
        m = media(1, 4, {1: JST_TS[1], 2: 0}, extra_nodes=[
            {"episode": 1, "airingAt": JST_TS[3]},
            {"episode": "x", "airingAt": JST_TS[3]},
            {"episode": 0, "airingAt": JST_TS[3]},
            {"episode": 3, "airingAt": None},
            "junk",
        ])
        self.assertEqual(B.parse_nodes(m), {1: "2022-06-05"})
        self.assertEqual(B.parse_nodes({}), {})

    def test_lookups_filter_by_confidence(self):
        id_map = {
            "10": {"tmdb": 900, "confidence": "MAPPED", "bangumi": 5, "bangumi_confidence": "STRONG"},
            "11": {"tmdb": 901, "confidence": "LOW", "bangumi": 6, "bangumi_confidence": "WEAK"},
        }
        by_tmdb, by_bgm = B.build_lookups(id_map)
        self.assertEqual(by_tmdb.get("900"), {10})
        self.assertNotIn("901", by_tmdb)
        self.assertEqual(by_bgm.get("5"), {10})
        self.assertNotIn("6", by_bgm)


class AiredAnilistEvaluateTest(unittest.TestCase):
    TODAY = date(2026, 12, 25)

    def _work(self, eps, year="2022"):
        return {"id": "w1", "title": "测试", "year": year, "path": "动漫/x (2022)"}

    def _season(self, aired_map):
        return {"season": 1, "episodes": [
            {"ep": n, "aired": aired_map.get(n, "")} for n in sorted(aired_map) or range(1, 5)
        ]}

    def test_fills_missing_when_one_agrees(self):
        season = {"season": 1, "episodes": [
            {"ep": 1, "aired": "2022-06-05"}, {"ep": 2, "aired": ""},
            {"ep": 3, "aired": ""}, {"ep": 4, "aired": ""}]}
        fills, reason, extra = B.evaluate(
            self._work([]), season, media(1, 4, JST_TS), self.TODAY)
        self.assertEqual(reason, "")
        self.assertEqual(fills, [(2, "2022-06-06"), (3, "2022-06-07"), (4, "2022-06-08")])
        self.assertEqual(extra["agree"], 1)

    def test_conflict_rejects_whole_work(self):
        season = {"season": 1, "episodes": [
            {"ep": 1, "aired": "2022-06-04"}, {"ep": 2, "aired": ""}]}
        fills, reason, extra = B.evaluate(self._work([]), season,
                                          media(1, 2, {1: JST_TS[1], 2: JST_TS[2]}), self.TODAY)
        self.assertEqual(fills, [])
        self.assertEqual(reason, "conflict")
        self.assertEqual(extra["conflicts"], [1])

    def test_no_agreement_rejected(self):
        season = {"season": 1, "episodes": [
            {"ep": 1, "aired": ""}, {"ep": 2, "aired": ""}]}
        fills, reason, extra = B.evaluate(self._work([]), season,
                                          media(1, 2, {1: JST_TS[1], 2: JST_TS[2]}), self.TODAY)
        self.assertEqual(reason, "no_agree")
        self.assertEqual(fills, [])
        self.assertEqual(extra["agree"], 0)

    def test_min_agree_threshold(self):
        season = {"season": 1, "episodes": [
            {"ep": 1, "aired": "2022-06-05"}, {"ep": 2, "aired": ""}]}
        _, reason, _ = B.evaluate(self._work([]), season,
                                  media(1, 2, {1: JST_TS[1], 2: JST_TS[2]}), self.TODAY,
                                  min_agree=2)
        self.assertEqual(reason, "no_agree")

    def test_episode_count_mismatch(self):
        season = {"season": 1, "episodes": [
            {"ep": 1, "aired": "2022-06-05"}, {"ep": 2, "aired": ""}]}
        _, reason, extra = B.evaluate(self._work([]), season,
                                      media(1, 12, {1: JST_TS[1], 2: JST_TS[2]}), self.TODAY)
        self.assertEqual(reason, "episodes_mismatch")
        self.assertEqual(extra["media_episodes"], 12)

    def test_out_of_order_rejected(self):
        season = {"season": 1, "episodes": [
            {"ep": 1, "aired": "2022-06-05"}, {"ep": 2, "aired": ""},
            {"ep": 3, "aired": ""}]}
        m = media(1, 3, {1: JST_TS[1], 2: JST_TS[3], 3: JST_TS[2]})
        _, reason, _ = B.evaluate(self._work([]), season, m, self.TODAY)
        self.assertEqual(reason, "out_of_order")

    def test_future_dates_dropped(self):
        season = {"season": 1, "episodes": [
            {"ep": 1, "aired": "2022-06-05"}, {"ep": 2, "aired": ""}]}
        _, reason, extra = B.evaluate(self._work([]), season,
                                      media(1, 2, {1: JST_TS[1], 2: JST_TS[2]}),
                                      date(2022, 6, 5))
        self.assertEqual(reason, "no_fill")
        self.assertEqual(extra["skipped_future"], 1)

    def test_year_guard_drops_far_dates(self):
        season = {"season": 1, "episodes": [
            {"ep": 1, "aired": "2022-06-05"}, {"ep": 2, "aired": ""}]}
        _, reason, extra = B.evaluate(self._work([], year="2020"), season,
                                      media(1, 2, {1: JST_TS[1], 2: JST_TS[2]}), self.TODAY)
        self.assertEqual(reason, "no_fill")
        self.assertEqual(extra["skipped_year"], 1)


class AiredAnilistPlanApplyTest(unittest.TestCase):
    def _meta(self, works, id_map=None, subjects=None, offset=None):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        base = Path(d.name)
        meta = base / "meta"
        (meta / "automation").mkdir(parents=True)
        (meta / "provenance").mkdir(parents=True)
        (meta / "catalog.json.gz").write_bytes(
            gzip.compress(json.dumps({"works": works}, ensure_ascii=False).encode("utf-8")))
        (meta / "automation" / "bangumi-state.json").write_text(
            json.dumps({"subjects": subjects or {}}), encoding="utf-8")
        if offset:
            (meta / "provenance" / "tmdb_season_offset_fixes.json").write_text(
                json.dumps([{"path": p} for p in offset], ensure_ascii=False), encoding="utf-8")
        mi = base / "media-index"
        mi.mkdir()
        (mi / "id-map.json").write_text(json.dumps(id_map or {}), encoding="utf-8")
        return meta, mi

    def _work(self, wid="w1", eps=None, seasons=None, path="动漫/2022年-夏季番/测试 (2022)"):
        eps = eps if eps is not None else [
            {"ep": 1, "aired": "2022-06-05"}, {"ep": 2, "aired": ""},
            {"ep": 3, "aired": ""}]
        return {"id": wid, "title": "测试", "year": "2022", "path": path, "tmdb": "900",
                "seasons": seasons if seasons is not None else [{"season": 1, "episodes": eps}]}

    def test_plan_maps_via_tmdb_and_bangumi(self):
        works = [self._work("w1")]
        id_map = {"10": {"tmdb": 900, "confidence": "MAPPED"}}
        meta, mi = self._meta(works, id_map)
        res = B.plan(meta, mi, today=date(2026, 12, 25),
                     media_fn=lambda ids: {10: media(10, 3, JST_TS)})
        self.assertEqual(res["works"], 1)
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["items"][0]["via"], "tmdb")
        self.assertEqual([(x["ep"], x["aired"]) for x in res["items"][0]["episodes"]],
                         [(2, "2022-06-06"), (3, "2022-06-07")])

        id_map2 = {"11": {"bangumi": 77, "bangumi_confidence": "STRONG"}}
        works2 = [dict(self._work("w2"), tmdb="")]
        meta2, mi2 = self._meta(works2, id_map2, subjects={"77": {"work_id": "w2"}})
        res2 = B.plan(meta2, mi2, today=date(2026, 12, 25),
                      media_fn=lambda ids: {11: media(11, 3, JST_TS)})
        self.assertEqual(res2["items"][0]["via"], "bangumi")

    def test_plan_skips_multi_season_offset_and_ambiguous(self):
        multi = self._work("w1", seasons=[
            {"season": 1, "episodes": [{"ep": 1, "aired": ""}]},
            {"season": 2, "episodes": [{"ep": 1, "aired": ""}]}])
        offset_work = self._work("w2", path="动漫/2022年-夏季番/偏移 (2022)")
        amb = self._work("w3", path="动漫/2022年-夏季番/歧义 (2022)")
        id_map = {
            "10": {"tmdb": 900, "confidence": "MAPPED"},
            "11": {"tmdb": 900, "confidence": "HIGH"},
        }
        meta, mi = self._meta([multi, offset_work, amb], id_map,
                              offset=["动漫/2022年-夏季番/偏移 (2022)"])
        res = B.plan(meta, mi, today=date(2026, 12, 25),
                     media_fn=lambda ids: {})
        self.assertEqual(res["items"], [])
        self.assertEqual(res["stats"].get("skipped_multi_season"), 1)
        self.assertEqual(res["stats"].get("skipped_offset_fixed"), 1)
        self.assertEqual(res["stats"].get("skipped_ambiguous"), 1)

    def test_apply_writes_catalog_and_provenance_and_is_idempotent(self):
        meta, mi = self._meta([self._work()], {"10": {"tmdb": 900, "confidence": "MAPPED"}})
        res = B.plan(meta, mi, today=date(2026, 12, 25),
                     media_fn=lambda ids: {10: media(10, 3, JST_TS)})
        rows = []
        written = B.apply_plan(meta, res["items"], rows)
        self.assertEqual(written, 2)
        self.assertEqual(len(rows), 2)
        added = B.merge_provenance(meta / B.PROVENANCE, rows)
        self.assertEqual(added, 2)
        self.assertEqual(B.merge_provenance(meta / B.PROVENANCE, rows), 0)
        prov = json.loads((meta / B.PROVENANCE).read_text(encoding="utf-8"))
        self.assertEqual(prov[0]["source"], "anilist")
        self.assertEqual(prov[0]["aired"], "2022-06-06")
        catalog = B.load_catalog(meta)
        eps = catalog["works"][0]["seasons"][0]["episodes"]
        self.assertEqual([e["aired"] for e in eps], ["2022-06-05", "2022-06-06", "2022-06-07"])
        # 二次扫描无候选（幂等）
        res2 = B.plan(meta, mi, today=date(2026, 12, 25),
                      media_fn=lambda ids: {10: media(10, 3, JST_TS)})
        self.assertEqual(res2["items"], [])

    def test_apply_never_overwrites_existing_aired(self):
        meta, _ = self._meta([self._work()])
        items = [{"work_id": "w1", "path": "动漫/2022年-夏季番/测试 (2022)", "anilist": 10,
                  "season": 1, "episodes": [{"ep": 1, "aired": "2020-01-01"},
                                             {"ep": 2, "aired": "2022-06-06"}]}]
        written = B.apply_plan(meta, items)
        self.assertEqual(written, 1)
        eps = B.load_catalog(meta)["works"][0]["seasons"][0]["episodes"]
        self.assertEqual(eps[0]["aired"], "2022-06-05")
        self.assertEqual(eps[1]["aired"], "2022-06-06")

    def test_backup_files_copies_catalog_and_provenance(self):
        meta, _ = self._meta([self._work()])
        (meta / B.PROVENANCE).write_text("[]\n", encoding="utf-8")
        dest = B.backup_files(meta, stamp="20261225-120000")
        self.assertTrue((dest / "catalog.json.gz").is_file())
        self.assertTrue((dest / "anilist_aired.json").is_file())
        self.assertEqual(dest.name, "backfill-aired-anilist-backup-20261225-120000")

    def test_fetch_media_isolates_batch_errors(self):
        calls = []

        def post(payload):
            calls.append(payload["variables"]["ids"])
            if len(calls) == 1:
                raise RuntimeError("AniList request failed: RemoteDisconnected")
            return {"data": {"Page": {"media": [{"id": 12, "episodes": 1}]}}}

        errors = []
        out = B.fetch_media([11, 12], post_json=post, batch=1, errors=errors)
        self.assertEqual(list(out), [12])
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["ids"], [11])


if __name__ == "__main__":
    unittest.main()
