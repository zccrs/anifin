import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_episode_thumbs_tmdb as B


class TmdbEpisodeThumbsTest(unittest.TestCase):
    def _build(self, episodes, season_no=1):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        meta = Path(d.name) / "meta"
        rel = "动漫/2026年-夏季番/测试作品 (2026)"
        work = meta / rel
        season_dir = work / ("Season %02d" % season_no)
        season_dir.mkdir(parents=True)
        for ep in episodes:
            (season_dir / ("Test - S%02dE%02d.nfo" % (season_no, ep["ep"]))).write_text(
                "<episodedetails/>", encoding="utf-8")
        catalog = {"works": [{
            "id": "w1", "title": "测试作品", "path": rel, "tmdb": "900",
            "seasons": [{"season": season_no, "episodes": episodes}],
        }]}
        (meta / "catalog.json.gz").write_bytes(
            gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
        return meta, catalog

    def _collect(self, meta, detail, seasons, key="k"):
        return B.collect(
            meta, key,
            detail_fn=lambda tid: detail,
            season_fn=lambda tid, sn: seasons[sn],
            workers=1)

    def test_matches_correct_tmdb_season_by_air_dates(self):
        meta, _ = self._build([
            {"ep": 1, "aired": "2026-07-04"},
            {"ep": 2, "aired": "2026-07-11"},
            {"ep": 3, "aired": "2026-07-18"},
        ])
        detail = {"seasons": [
            {"season_number": 1, "air_date": "2021-01-10", "episode_count": 23},
            {"season_number": 2, "air_date": "2023-07-02", "episode_count": 24},
            {"season_number": 3, "air_date": "2026-07-03", "episode_count": 3},
        ]}
        seasons = {
            1: {"episodes": [{"episode_number": 1, "air_date": "2021-01-10", "still_path": "/s1.jpg"}]},
            2: {"episodes": [{"episode_number": 1, "air_date": "2026-07-04", "still_path": "/s2.jpg"}]},
            3: {"episodes": [
                {"episode_number": 1, "air_date": "2026-07-04", "still_path": "/s3e1.jpg"},
                {"episode_number": 2, "air_date": "2026-07-11", "still_path": "/s3e2.jpg"},
                {"episode_number": 3, "air_date": "2026-07-18", "still_path": "/s3e3.jpg"},
            ]},
        }
        res = self._collect(meta, detail, seasons)
        self.assertEqual(res["count"], 3)
        self.assertEqual([it["tmdb_season"] for it in res["items"]], [3, 3, 3])
        self.assertEqual([it["still"] for it in res["items"]], ["/s3e1.jpg", "/s3e2.jpg", "/s3e3.jpg"])
        self.assertEqual(res["items"][0]["thumb"],
                         "Season 01/Test - S01E01-thumb.webp")

    def test_batch_same_date_maps_by_episode_number(self):
        meta, _ = self._build([
            {"ep": 1, "aired": "2026-10-20"},
            {"ep": 2, "aired": "2026-10-20"},
            {"ep": 3, "aired": "2026-10-20"},
        ])
        detail = {"seasons": [{"season_number": 1, "air_date": "2026-10-20", "episode_count": 3}]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2026-10-20", "still_path": "/b1.jpg"},
            {"episode_number": 2, "air_date": "2026-10-20", "still_path": "/b2.jpg"},
            {"episode_number": 3, "air_date": "2026-10-20", "still_path": "/b3.jpg"},
        ]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual([it["still"] for it in res["items"]], ["/b1.jpg", "/b2.jpg", "/b3.jpg"])

    def test_skips_when_no_air_date_corroboration(self):
        meta, _ = self._build([{"ep": 1, "aired": "2026-07-04"}])
        detail = {"seasons": [{"season_number": 1, "air_date": "2020-01-01", "episode_count": 1}]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2020-01-01", "still_path": "/old.jpg"}]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual(res["count"], 0)

    def test_does_not_touch_existing_thumb_or_missing_nfo(self):
        meta, _ = self._build([
            {"ep": 1, "aired": "2026-07-04", "thumb": "Season 01/old-thumb.webp"},
            {"ep": 2, "aired": "2026-07-11"},
        ])
        # E02 的 NFO 删除 → 不应列出
        (meta / "动漫/2026年-夏季番/测试作品 (2026)/Season 01/Test - S01E02.nfo").unlink()
        detail = {"seasons": [{"season_number": 1, "air_date": "2026-07-04", "episode_count": 2}]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2026-07-04", "still_path": "/e1.jpg"},
            {"episode_number": 2, "air_date": "2026-07-11", "still_path": "/e2.jpg"},
        ]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual(res["count"], 0)

    def test_apply_writes_webp_updates_catalog_and_is_idempotent(self):
        meta, _ = self._build([
            {"ep": 1, "aired": "2026-07-04"},
            {"ep": 2, "aired": "2026-07-11"},
        ])
        detail = {"seasons": [{"season_number": 1, "air_date": "2026-07-04", "episode_count": 2}]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2026-07-04", "still_path": "/e1.jpg"},
            {"episode_number": 2, "air_date": "2026-07-11", "still_path": "/e2.jpg"},
        ]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual(res["count"], 2)
        downloads = []

        def fake_download(still):
            downloads.append(still)
            return b"FAKEIMAGE"

        def fake_convert(data, dest):
            self.assertEqual(data, b"FAKEIMAGE")
            Path(dest).write_bytes(b"RIFFxxxxWEBP")

        catalog = B.load_catalog(meta)
        stats = B.apply_all(meta, res["items"], catalog,
                            download_fn=fake_download, convert_fn=fake_convert)
        self.assertEqual(stats["written"], 2)
        self.assertEqual(stats["updated_fields"], 2)
        self.assertEqual(stats["errors"], [])
        self.assertEqual(downloads, ["/e1.jpg", "/e2.jpg"])
        cat = B.load_catalog(meta)
        eps = cat["works"][0]["seasons"][0]["episodes"]
        self.assertEqual(eps[0]["thumb"], "Season 01/Test - S01E01-thumb.webp")
        self.assertEqual(eps[1]["thumb"], "Season 01/Test - S01E02-thumb.webp")
        self.assertTrue((meta / "动漫/2026年-夏季番/测试作品 (2026)/Season 01/Test - S01E01-thumb.webp").is_file())
        # 幂等：第二次 collect 不再有待补
        self.assertEqual(self._collect(meta, detail, seasons)["count"], 0)
        # 已有文件时复用，不重复下载
        catalog2 = B.load_catalog(meta)
        items2 = [dict(it, work_path="动漫/2026年-夏季番/测试作品 (2026)") for it in res["items"]]
        catalog2["works"][0]["seasons"][0]["episodes"][0]["thumb"] = ""
        catalog2["works"][0]["seasons"][0]["episodes"][1]["thumb"] = ""
        stats2 = B.apply_all(meta, items2, catalog2, download_fn=fake_download, convert_fn=fake_convert)
        self.assertEqual(stats2["reused"], 2)
        self.assertEqual(stats2["written"], 0)
        self.assertEqual(len(downloads), 2)

    def test_map_missing_skips_conflicting_date(self):
        cat = [(1, "2026-07-04", True), (2, "2026-07-11", True)]
        tmdb = [(1, "2026-07-04", "/a.jpg"), (2, "2026-07-12", "/b.jpg")]
        self.assertEqual(B.map_missing_thumbs(cat, tmdb), {1: "/a.jpg"})

    def test_provenance_merge_dedupes(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "prov.json"
            items = [
                {"work_path": "w", "tmdb": "9", "season": 1, "episode": 1,
                 "tmdb_season": 1, "still": "/a.jpg"},
                {"work_path": "w", "tmdb": "9", "season": 1, "episode": 2,
                 "tmdb_season": 1, "still": "/b.jpg"},
            ]
            self.assertEqual(B.merge_provenance(p, d, items), 2)
            self.assertEqual(B.merge_provenance(p, d, items), 0)
            rows = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["tmdb"], 9)


if __name__ == "__main__":
    unittest.main()
