import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_fanart_subject as F

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64


class Fixture:
    def __init__(self, tmp: Path):
        self.meta = tmp / "meta"
        self.mi = tmp / "mi"
        (self.meta / "automation").mkdir(parents=True)
        (self.meta / "动漫" / "测试番").mkdir(parents=True)
        self.mi.mkdir(parents=True)

    def write_catalog(self, works):
        with gzip.open(self.meta / "catalog.json.gz", "wt", encoding="utf-8") as f:
            json.dump({"count": len(works), "works": works}, f, ensure_ascii=False)

    def write_state(self, subjects):
        (self.meta / "automation" / "bangumi-state.json").write_text(
            json.dumps({"subjects": subjects}, ensure_ascii=False), encoding="utf-8")

    def write_idmap(self, idmap):
        (self.mi / "id-map.json").write_text(json.dumps(idmap, ensure_ascii=False), encoding="utf-8")

    def write_entry(self, aid, detail):
        p = self.mi / "anime" / str(int(aid) // 1000) / str(aid) / "index.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(detail, ensure_ascii=False), encoding="utf-8")


def make_work(**kw):
    w = {"id": "w1", "title": "测试番", "year": "2024", "episodes": 12,
         "path": "动漫/测试番",
         "seasons": [{"season": 1, "episodes": [{"ep": i} for i in range(1, 13)]}]}
    w.update(kw)
    return w


def make_entry(**kw):
    d = {"ids": {"anilist": 100}, "titles": {"romaji": "Test Show", "english": "Test Show"},
         "bangumi": {"name_cn": "测试番", "name": "测试番"},
         "season_year": 2024, "episodes": 12,
         "images": {"banner": "https://s4.anilist.co/file/anilistcdn/banner/100.jpg"}}
    d.update(kw)
    return d


def make_idmap(confidence="STRONG", bangumi=555, **extra):
    row = {"tmdb": 1, "tmdb_type": "tv", "bangumi": bangumi,
           "bangumi_confidence": confidence}
    row.update(extra)
    return {"100": row}


class SubjectFanartTest(unittest.TestCase):
    def test_accepts_unique_strong_subject(self):
        with tempfile.TemporaryDirectory() as d:
            fx = Fixture(Path(d))
            fx.write_catalog([make_work()])
            fx.write_state({"555": {"work_id": "w1"}})
            fx.write_idmap(make_idmap())
            fx.write_entry(100, make_entry())
            plan, skips = F.build_plan(fx.meta, fx.mi)
            self.assertEqual(len(plan), 1)
            self.assertEqual(plan[0]["anilist"], 100)
            self.assertEqual(plan[0]["subject"], "555")

    def test_skips_existing_fanart(self):
        with tempfile.TemporaryDirectory() as d:
            fx = Fixture(Path(d))
            (fx.meta / "动漫" / "测试番" / "fanart.jpg").write_bytes(JPEG)
            fx.write_catalog([make_work()])
            fx.write_state({"555": {"work_id": "w1"}})
            fx.write_idmap(make_idmap())
            fx.write_entry(100, make_entry())
            plan, skips = F.build_plan(fx.meta, fx.mi)
            self.assertEqual(plan, [])
            self.assertEqual(skips["has_fanart"], 1)

    def test_skips_multi_subject_and_no_subject(self):
        with tempfile.TemporaryDirectory() as d:
            fx = Fixture(Path(d))
            fx.write_catalog([make_work()])
            fx.write_state({"555": {"work_id": "w1"}, "556": {"work_id": "w1"}})
            fx.write_idmap(make_idmap())
            fx.write_entry(100, make_entry())
            plan, skips = F.build_plan(fx.meta, fx.mi)
            self.assertEqual(plan, [])
            self.assertEqual(skips["multi_subject"], 1)

    def test_skips_ambiguous_and_non_strong_mapping(self):
        with tempfile.TemporaryDirectory() as d:
            fx = Fixture(Path(d))
            fx.write_catalog([make_work()])
            fx.write_state({"555": {"work_id": "w1"}})
            idmap = make_idmap()
            idmap["101"] = {"bangumi": 555, "bangumi_confidence": "STRONG"}
            fx.write_idmap(idmap)
            fx.write_entry(100, make_entry())
            fx.write_entry(101, make_entry())
            plan, skips = F.build_plan(fx.meta, fx.mi)
            self.assertEqual(plan, [])
            self.assertEqual(skips["ambiguous_mapping"], 1)

        with tempfile.TemporaryDirectory() as d:
            fx = Fixture(Path(d))
            fx.write_catalog([make_work()])
            fx.write_state({"555": {"work_id": "w1"}})
            fx.write_idmap(make_idmap(confidence="WEAK"))
            fx.write_entry(100, make_entry())
            plan, skips = F.build_plan(fx.meta, fx.mi)
            self.assertEqual(plan, [])
            self.assertEqual(skips["no_mapping"], 1)

    def test_skips_title_and_year_mismatch(self):
        with tempfile.TemporaryDirectory() as d:
            fx = Fixture(Path(d))
            fx.write_catalog([make_work(title="完全不同的作品")])
            fx.write_state({"555": {"work_id": "w1"}})
            fx.write_idmap(make_idmap())
            fx.write_entry(100, make_entry())
            plan, skips = F.build_plan(fx.meta, fx.mi)
            self.assertEqual(plan, [])
            self.assertEqual(skips["title_mismatch"], 1)

        with tempfile.TemporaryDirectory() as d:
            fx = Fixture(Path(d))
            fx.write_catalog([make_work()])
            fx.write_state({"555": {"work_id": "w1"}})
            fx.write_idmap(make_idmap())
            fx.write_entry(100, make_entry(season_year=2020))
            plan, skips = F.build_plan(fx.meta, fx.mi)
            self.assertEqual(plan, [])
            self.assertEqual(skips["year_mismatch"], 1)

            # 相差 1 年可接受（跨年播出）
            fx.write_entry(100, make_entry(season_year=2023))
            plan, _ = F.build_plan(fx.meta, fx.mi)
            self.assertEqual(len(plan), 1)

    def test_episode_conflict_and_unknown_counts(self):
        with tempfile.TemporaryDirectory() as d:
            fx = Fixture(Path(d))
            fx.write_catalog([make_work(episodes=13)])
            fx.write_state({"555": {"work_id": "w1"}})
            fx.write_idmap(make_idmap())
            fx.write_entry(100, make_entry(episodes=12))
            plan, skips = F.build_plan(fx.meta, fx.mi)
            self.assertEqual(plan, [])
            self.assertEqual(skips["episode_conflict"], 1)

            # 在播：作品已播 11 集 <= 条目 12 集；条目未给集数也接受
            fx.write_catalog([make_work(episodes=11)])
            plan, _ = F.build_plan(fx.meta, fx.mi)
            self.assertEqual(len(plan), 1)
            fx.write_entry(100, make_entry(episodes=None))
            plan, _ = F.build_plan(fx.meta, fx.mi)
            self.assertEqual(len(plan), 1)

    def test_skips_bad_banner_url_and_multi_season(self):
        with tempfile.TemporaryDirectory() as d:
            fx = Fixture(Path(d))
            fx.write_catalog([make_work()])
            fx.write_state({"555": {"work_id": "w1"}})
            fx.write_idmap(make_idmap())
            fx.write_entry(100, make_entry(images={"banner": "https://evil.example/x.jpg"}))
            plan, skips = F.build_plan(fx.meta, fx.mi)
            self.assertEqual(plan, [])
            self.assertEqual(skips["bad_banner_url"], 1)

        with tempfile.TemporaryDirectory() as d:
            fx = Fixture(Path(d))
            two = [{"season": 1, "episodes": [{"ep": 1}]},
                   {"season": 2, "episodes": [{"ep": 1}]}]
            fx.write_catalog([make_work(seasons=two)])
            fx.write_state({"555": {"work_id": "w1"}})
            fx.write_idmap(make_idmap())
            fx.write_entry(100, make_entry())
            plan, skips = F.build_plan(fx.meta, fx.mi)
            self.assertEqual(plan, [])
            self.assertEqual(skips["multi_season"], 1)

    def test_apply_writes_fanart_and_provenance_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            fx = Fixture(Path(d))
            fx.write_catalog([make_work()])
            fx.write_state({"555": {"work_id": "w1"}})
            fx.write_idmap(make_idmap())
            fx.write_entry(100, make_entry())
            plan, _ = F.build_plan(fx.meta, fx.mi)
            stats = F.apply_plan(fx.meta, plan, workers=1, fetch=lambda url: JPEG)
            self.assertEqual(stats["written"], 1)
            self.assertEqual(stats["bytes"], len(JPEG))
            dest = fx.meta / "动漫" / "测试番" / "fanart.jpg"
            self.assertEqual(dest.read_bytes(), JPEG)
            prov = json.loads((fx.meta / F.PROVENANCE).read_text(encoding="utf-8"))
            self.assertEqual(len(prov["records"]), 1)
            self.assertEqual(prov["records"][0]["anilist"], 100)
            self.assertEqual(prov["records"][0]["subject"], "555")
            # 再跑不重复下载
            plan2, skips2 = F.build_plan(fx.meta, fx.mi)
            self.assertEqual(plan2, [])
            self.assertEqual(skips2["has_fanart"], 1)

    def test_apply_rejects_non_jpeg(self):
        with tempfile.TemporaryDirectory() as d:
            fx = Fixture(Path(d))
            fx.write_catalog([make_work()])
            fx.write_state({"555": {"work_id": "w1"}})
            fx.write_idmap(make_idmap())
            fx.write_entry(100, make_entry())
            plan, _ = F.build_plan(fx.meta, fx.mi)
            stats = F.apply_plan(fx.meta, plan, workers=1, fetch=lambda url: b"<html>nope")
            self.assertEqual(stats["written"], 0)
            self.assertEqual(stats["failed"], 1)
            self.assertFalse((fx.meta / "动漫" / "测试番" / "fanart.jpg").exists())
            self.assertFalse((fx.meta / F.PROVENANCE).exists())


if __name__ == "__main__":
    unittest.main()
