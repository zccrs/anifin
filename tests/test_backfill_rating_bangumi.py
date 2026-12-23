import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_rating_bangumi as R  # noqa: E402


NFO_TMPL = """<?xml version="1.0" encoding="utf-8"?>
<tv>
  <title>%s</title>
  <year>2025</year>
  <plot>简介</plot>
  <rating></rating>
  <genre>动画</genre>
</tv>
"""


def make_root(tmp, works, subjects=None, nfos=None):
    root = Path(tmp)
    (root / "automation").mkdir(parents=True, exist_ok=True)
    catalog = {"count": len(works), "works": works}
    R.save_catalog(root, catalog)
    state = {"subjects": {str(k): {"work_id": v} for k, v in (subjects or {}).items()}}
    (root / "automation" / "bangumi-state.json").write_text(
        json.dumps(state, ensure_ascii=False), encoding="utf-8")
    for rel, text in (nfos or {}).items():
        d = root / rel
        d.mkdir(parents=True, exist_ok=True)
        (d / "tvshow.nfo").write_text(text, encoding="utf-8")
    return root


def work(wid="w1", title="天相", rating="", path="动漫/2025年-秋季番/天相 (2025)"):
    return {"id": wid, "title": title, "rating": rating, "path": path,
            "year": "2025", "seasons": [{"season": 1, "episodes": [{"ep": 1}]}]}


class TitleCompatibleTest(unittest.TestCase):
    def test_numeric_and_zero_width_normalization(self):
        self.assertEqual(R.normalize_title("肥志百科 第七季"), R.normalize_title("肥志百科 第7季"))
        self.assertEqual(R.normalize_title("\u200b是王者啊？\u200b"), R.normalize_title("是王者啊"))
        self.assertEqual(R.normalize_title("暗芝居 第十期"), R.normalize_title("暗芝居 第10期"))

    def test_contains_token_and_lcs_rules(self):
        self.assertTrue(R.title_compatible("西行纪之大猿魂", ["大猿魂"]))
        self.assertTrue(R.title_compatible("向火而生", ["向火而生之探火篇"]))
        self.assertTrue(R.title_compatible("赘婿 第二季", ["赘婿 龙蛇篇"]))
        self.assertTrue(R.title_compatible(
            "Gavvtto动画！Sweety Days ～点心般的日常～",
            ["加布动画！Sweety Days ～零食般的日常～"]))
        self.assertTrue(R.title_compatible("如果历史是一群喵 第九季", ["如果历史是一群喵 五代十国篇"]))
        self.assertTrue(R.title_compatible("天相", ["天相"]))

    def test_mismatched_and_short_titles_rejected(self):
        self.assertFalse(R.title_compatible("给我来个小和尚", ["给我来个小狐狸"]))
        self.assertFalse(R.title_compatible("星", ["星"]))
        self.assertFalse(R.title_compatible("", ["天相"]))

    def test_subject_aliases_checked(self):
        self.assertTrue(R.title_compatible("魔法骑士雷阿斯", ["魔法騎士レイアース", "魔法骑士雷阿斯"]))


class ScoreValidationTest(unittest.TestCase):
    def test_valid_and_invalid_scores(self):
        self.assertEqual(R.valid_score(6), 6.0)
        self.assertEqual(R.valid_score("4.7"), 4.7)
        self.assertIsNone(R.valid_score(0))
        self.assertIsNone(R.valid_score(11))
        self.assertIsNone(R.valid_score(""))
        self.assertIsNone(R.valid_score(None))
        self.assertIsNone(R.valid_score(True))
        self.assertIsNone(R.valid_score("abc"))

    def test_format_score(self):
        self.assertEqual(R.format_score(6.0), "6")
        self.assertEqual(R.format_score(4.7), "4.7")
        self.assertEqual(R.format_score(8.25), "8.25")


class PlanTest(unittest.TestCase):
    def _subject(self, sid, score=6.0, total=10, name="天相", name_cn=""):
        return {"id": sid, "name": name, "name_cn": name_cn,
                "rating": {"score": score, "total": total}}

    def _plan(self, works, subjects, payloads, min_votes=5):
        with tempfile.TemporaryDirectory() as tmp:
            make_root(tmp, works, subjects)
            cands, stats, _ = R.plan(
                Path(tmp), min_votes=min_votes,
                get_json=lambda url: payloads[url.rsplit("/", 1)[-1]])
            return cands, stats

    def test_accepts_bound_missing_rating(self):
        cands, stats = self._plan(
            [work()], {"9001": "w1"}, {"9001": self._subject(9001)})
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["subject"], 9001)
        self.assertEqual(cands[0]["rating"], "6")
        self.assertEqual(cands[0]["total"], 10)
        self.assertEqual(stats["accepted"], 1)

    def test_skips_existing_rating_and_unbound(self):
        cands, stats = self._plan(
            [work("w1", rating="7.1"), work("w2", title="别的", path="动漫/x (2025)")],
            {"9001": "w1"},
            {"9001": self._subject(9001)})
        # w1 已有 rating 不处理；w2 没有绑定 subject 也不处理
        self.assertEqual(cands, [])
        self.assertEqual(stats["no_rating"], 1)
        self.assertEqual(stats["bound_subject"], 0)

    def test_skips_low_votes_and_title_mismatch(self):
        cands, stats = self._plan(
            [work("w1", title="给我来个小和尚", path="动漫/x (2025)"),
             work("w2", title="天相", path="动漫/y (2025)")],
            {"9001": "w1", "9002": "w2"},
            {"9001": self._subject(9001, total=3, name="给我来个小狐狸"),
             "9002": self._subject(9002, total=1, name="天相")})
        self.assertEqual(cands, [])
        self.assertEqual(stats["below_min_votes"], 2)

    def test_title_mismatch_counted_when_votes_ok(self):
        cands, stats = self._plan(
            [work("w1", title="给我来个小和尚", path="动漫/x (2025)")],
            {"9001": "w1"},
            {"9001": self._subject(9001, total=20, name="给我来个小狐狸")})
        self.assertEqual(cands, [])
        self.assertEqual(stats["title_mismatch"], 1)

    def test_missing_score_and_fetch_error_skipped(self):
        def boom(url):
            sid = url.rsplit("/", 1)[-1]
            if sid == "9002":
                raise RuntimeError("network down")
            return self._subject(9001, score=0)
        with tempfile.TemporaryDirectory() as tmp:
            make_root(tmp, [work("w1"), work("w2", path="动漫/y (2025)")],
                      {"9001": "w1", "9002": "w2"})
            cands, stats, _ = R.plan(Path(tmp), get_json=boom)
        self.assertEqual(cands, [])
        self.assertEqual(stats["no_score"], 1)
        self.assertEqual(stats["fetch_error"], 1)


class ApplyTest(unittest.TestCase):
    def _setup(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        rel = "动漫/2025年-秋季番/天相 (2025)"
        make_root(self.tmp.name, [work(path=rel)], {"9001": "w1"},
                  nfos={rel: NFO_TMPL % "天相"})
        payload = {"9001": {"id": 9001, "name": "天相", "name_cn": "",
                            "rating": {"score": 5.2, "total": 22}}}
        cands, _, catalog = R.plan(root, get_json=lambda url: payload["9001"])
        return root, rel, cands, catalog

    def test_apply_writes_catalog_nfo_and_provenance(self):
        root, rel, cands, catalog = self._setup()
        out = R.apply_plan(root, cands, catalog)
        self.assertEqual(out["catalog_updated"], 1)
        self.assertEqual(out["nfo_written"], 1)
        self.assertEqual(out["provenance_added"], 1)
        reloaded = R.load_catalog(root)
        self.assertEqual(reloaded["works"][0]["rating"], "5.2")
        nfo = (root / rel / "tvshow.nfo").read_text(encoding="utf-8")
        self.assertIn("<rating>5.2</rating>", nfo)
        prov = json.loads((root / R.PROVENANCE).read_text(encoding="utf-8"))
        self.assertEqual(len(prov), 1)
        self.assertEqual(prov[0]["subject"], 9001)
        self.assertEqual(prov[0]["value"], "5.2")
        self.assertEqual(prov[0]["votes"], 22)
        self.assertEqual(prov[0]["source"], "bangumi")
        # 二次执行不重复写、不覆盖
        cands2, stats2, catalog2 = R.plan(root, get_json=lambda url: payload_same())
        self.assertEqual(cands2, [])
        self.assertEqual(stats2["no_rating"], 0)
        out2 = R.apply_plan(root, [], catalog2)
        self.assertEqual(out2["catalog_updated"], 0)
        prov2 = json.loads((root / R.PROVENANCE).read_text(encoding="utf-8"))
        self.assertEqual(len(prov2), 1)
        nfo2 = (root / rel / "tvshow.nfo").read_text(encoding="utf-8")
        self.assertEqual(nfo2.count("<rating>5.2</rating>"), 1)

    def test_existing_nfo_rating_not_overwritten(self):
        root, rel, cands, catalog = self._setup()
        (root / rel / "tvshow.nfo").write_text(
            NFO_TMPL.replace("<rating></rating>", "<rating>9.9</rating>") % "天相",
            encoding="utf-8")
        out = R.apply_plan(root, cands, catalog)
        self.assertEqual(out["catalog_updated"], 1)
        self.assertEqual(out["nfo_written"], 0)
        self.assertEqual(out["nfo_skipped"].get("nfo_has_rating"), 1)
        self.assertIn("<rating>9.9</rating>", (root / rel / "tvshow.nfo").read_text(encoding="utf-8"))

    def test_missing_rating_tag_inserted_after_plot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            rel = "动漫/2025年-秋季番/天相 (2025)"
            make_root(str(root), [work(path=rel)], {"9001": "w1"})
            d = root / rel
            d.mkdir(parents=True)
            (d / "tvshow.nfo").write_text(
                "<tv>\n  <title>天相</title>\n  <plot>简介</plot>\n</tv>\n", encoding="utf-8")
            changed, reason = R.set_nfo_rating(d / "tvshow.nfo", "5.2")
            self.assertTrue(changed)
            text = (d / "tvshow.nfo").read_text(encoding="utf-8")
            self.assertIn("  <plot>简介</plot>\n  <rating>5.2</rating>", text)

    def test_missing_nfo_reported_not_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel = "动漫/2025年-秋季番/天相 (2025)"
            make_root(tmp, [work(path=rel)], {"9001": "w1"})
            payload = {"id": 9001, "name": "天相", "name_cn": "",
                       "rating": {"score": 5.2, "total": 22}}
            cands, _, catalog = R.plan(root, get_json=lambda url: payload)
            out = R.apply_plan(root, cands, catalog)
            self.assertEqual(out["catalog_updated"], 1)
            self.assertEqual(out["nfo_written"], 0)
            self.assertEqual(out["nfo_skipped"].get("no_nfo"), 1)

    def tearDown(self):
        tmp = getattr(self, "tmp", None)
        if tmp is not None:
            tmp.cleanup()


def payload_same():
    return {"id": 9001, "name": "天相", "name_cn": "",
            "rating": {"score": 5.2, "total": 22}}


if __name__ == "__main__":
    unittest.main()
