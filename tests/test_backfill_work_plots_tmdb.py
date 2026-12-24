import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_work_plots_tmdb as B  # noqa: E402

REL = "动漫/2025年-夏季番/测试作品 (2025)"
PLOT_ZH = "一个用来测试中文简介的示例故事，讲述少年与同伴相遇并踏上旅途。"
PLOT_EN = "A sample story used to test the English overview path for works."
NFO_NO_PLOT = (
    '<?xml version="1.0" encoding="utf-8"?>\n<tv>\n'
    "  <title>测试作品</title>\n  <year>2025</year>\n  <rating>7.5</rating>\n"
    '  <uniqueid type="tmdb" default="true">900</uniqueid>\n  <tmdbid>900</tmdbid>\n</tv>\n'
)
NFO_EMPTY_PLOT = NFO_NO_PLOT.replace(
    "  <rating>7.5</rating>", "  <plot>  </plot>\n  <rating>7.5</rating>")
NFO_WITH_PLOT = NFO_NO_PLOT.replace(
    "  <rating>7.5</rating>", "  <plot>已有简介</plot>\n  <rating>7.5</rating>")


def card_tv(names=("测试作品",), seasons=None, year=2025, overview=PLOT_ZH,
            overview_en="", kind="tv"):
    return {"kind": kind, "names": list(names),
            "seasons": seasons if seasons is not None
            else [{"season": 1, "year": 2025, "episodes": 12}],
            "year": year, "overview": overview, "overview_en": overview_en}


def make_work(**kw):
    work = {"id": "w1", "title": "测试作品", "year": "2025", "tmdb": "900",
            "plot": "", "path": REL, "library": "动漫"}
    work.update(kw)
    return work


class PlotAcceptTest(unittest.TestCase):
    def test_accepts_chinese_overview(self):
        self.assertTrue(B.acceptable_plot(PLOT_ZH))

    def test_rejects_english_kana_empty_placeholder_and_short(self):
        self.assertFalse(B.acceptable_plot(PLOT_EN))
        self.assertFalse(B.acceptable_plot("これはテスト用の日本語の説明です。"))
        self.assertFalse(B.acceptable_plot(""))
        self.assertFalse(B.acceptable_plot("   "))
        self.assertFalse(B.acceptable_plot("暂无简介"))
        self.assertFalse(B.acceptable_plot("很短"))
        self.assertFalse(B.acceptable_plot(PLOT_ZH + "x" * 5000))

    def test_plot_missing(self):
        self.assertTrue(B.plot_missing(""))
        self.assertTrue(B.plot_missing(None))
        self.assertTrue(B.plot_missing("暂无简介"))
        self.assertFalse(B.plot_missing(PLOT_ZH))


class FetchCardTest(unittest.TestCase):
    def _get(self, kind_404=(), overview=PLOT_ZH, overview_en=PLOT_EN):
        def get_json(url):
            lang = "en-US" if "language=en-US" in url else "zh-CN"
            if "/tv/" in url:
                if "tv" in kind_404:
                    raise RuntimeError("TMDB HTTP 404")
                return {"name": "测试作品", "first_air_date": "2025-07-05",
                        "overview": overview if lang == "zh-CN" else overview_en,
                        "seasons": [{"season_number": 1, "air_date": "2025-07-05",
                                     "episode_count": 12}]}
            if "movie" in kind_404:
                raise RuntimeError("TMDB HTTP 404")
            return {"title": "测试电影", "release_date": "2024-01-01",
                    "overview": overview if lang == "zh-CN" else overview_en}
        return get_json

    def test_tv_card_reads_overview_and_seasons(self):
        card = B.fetch_card("900", "k", get_json=self._get())
        self.assertEqual(card["kind"], "tv")
        self.assertEqual(card["overview"], PLOT_ZH)
        self.assertEqual(card["year"], 2025)
        self.assertEqual(card["seasons"], [{"season": 1, "year": 2025, "episodes": 12}])
        self.assertEqual(card["names"], ["测试作品"])

    def test_tv_404_falls_back_to_movie(self):
        card = B.fetch_card("900", "k", get_json=self._get(kind_404=("tv",)))
        self.assertEqual(card["kind"], "movie")
        self.assertEqual(card["year"], 2024)

    def test_non_404_error_propagates(self):
        def boom(url):
            raise RuntimeError("TMDB HTTP 500")
        with self.assertRaises(RuntimeError):
            B.fetch_card("900", "k", get_json=boom)

    def test_english_overview_captured_when_zh_missing(self):
        card = B.fetch_card("900", "k", get_json=self._get(overview=""))
        self.assertEqual(card["overview"], "")
        self.assertEqual(card["overview_en"], PLOT_EN)


class ClassifyTest(unittest.TestCase):
    def test_ok(self):
        reason, item = B.classify(make_work(), card_tv())
        self.assertEqual(reason, "ok")
        self.assertEqual(item["plot"], PLOT_ZH)
        self.assertEqual(item["path"], REL)
        self.assertFalse(item["translated"])

    def test_title_and_year_guards(self):
        self.assertEqual(B.classify(make_work(title="别的作品"), card_tv())[0],
                         "title_mismatch")
        self.assertEqual(B.classify(make_work(year="2019"), card_tv())[0],
                         "year_mismatch")

    def test_needs_translation(self):
        reason, item = B.classify(
            make_work(), card_tv(overview="", overview_en=PLOT_EN))
        self.assertEqual(reason, "needs_translation")
        self.assertEqual(item["source_plot"], PLOT_EN)
        self.assertEqual(item["plot"], "")

    def test_no_overview_and_no_card(self):
        self.assertEqual(B.classify(make_work(), card_tv(overview=""))[0],
                         "no_overview")
        self.assertEqual(B.classify(make_work(), None)[0], "no_tmdb_entry")


class CollectTest(unittest.TestCase):
    def _setup(self, works):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        meta = Path(d.name) / "meta"
        meta.mkdir()
        (meta / "catalog.json.gz").write_bytes(
            gzip.compress(json.dumps({"works": works}, ensure_ascii=False).encode()))
        return meta

    def _get(self, mapping):
        def get_json(url):
            if "language=en-US" in url:
                tid = url.split("?")[0].split("/")[-1]
                en = mapping.get(tid)
                if isinstance(en, dict) and en.get("overview_en") is not None:
                    return {"name": en.get("name", "测试作品"),
                            "first_air_date": en.get("first_air_date", "2025-07-05"),
                            "overview": en.get("overview_en", "")}
                return {"name": "测试作品", "first_air_date": "2025-07-05", "overview": ""}
            tid = url.split("?")[0].split("/")[-1]
            val = mapping.get(tid)
            if isinstance(val, Exception):
                raise val
            if val is not None:
                return val
            raise RuntimeError("TMDB HTTP 404")
        return get_json

    def test_skips_plotted_and_without_tmdb(self):
        meta = self._setup([
            make_work(),
            make_work(id="b", title="已有简介", tmdb="901", plot="已有内容", path=REL + "-b"),
            make_work(id="c", title="无 tmdb", tmdb="", path=REL + "-c"),
        ])
        plan = B.collect(meta, "k", get_json=self._get({"900": {
            "name": "测试作品", "first_air_date": "2025-07-05",
            "overview": PLOT_ZH}}), workers=1)
        self.assertEqual(plan["works_missing"], 1)
        self.assertEqual(plan["count"], 1)
        self.assertEqual(plan["items"][0]["plot"], PLOT_ZH)

    def test_shared_tmdb_plotted_is_skipped(self):
        meta = self._setup([
            make_work(id="a", title="测试作品", plot=PLOT_ZH, path=REL),
            make_work(id="b", title="测试作品 第2部分", path=REL + "-part2"),
        ])
        plan = B.collect(meta, "k", get_json=self._get({"900": {
            "name": "测试作品", "first_air_date": "2025-07-05",
            "overview": PLOT_ZH}}), workers=1)
        self.assertEqual(plan["count"], 0)
        self.assertEqual(plan["skipped"].get("shared_tmdb_plotted"), 1)

    def test_needs_translation_collected_separately(self):
        meta = self._setup([make_work()])
        plan = B.collect(meta, "k", get_json=self._get({"900": {
            "name": "测试作品", "first_air_date": "2025-07-05",
            "overview": "", "overview_en": PLOT_EN}}), workers=1)
        self.assertEqual(plan["count"], 0)
        self.assertEqual(len(plan["translate_candidates"]), 1)
        self.assertEqual(plan["translate_candidates"][0]["source_plot"], PLOT_EN)

    def test_counts_skip_reasons_and_errors(self):
        meta = self._setup([
            make_work(id="a", tmdb="900", path=REL + "-a"),
            make_work(id="b", title="别的作品", tmdb="901", path=REL + "-b"),
            make_work(id="c", year="2010", tmdb="902", path=REL + "-c"),
            make_work(id="d", tmdb="903", path=REL + "-d"),
            make_work(id="e", tmdb="904", path=REL + "-e"),
        ])
        plan = B.collect(meta, "k", get_json=self._get({
            "900": {"name": "测试作品", "first_air_date": "2025-07-05", "overview": PLOT_ZH},
            "901": {"name": "完全不相关", "first_air_date": "2025-07-05", "overview": PLOT_ZH},
            "902": {"name": "测试作品", "first_air_date": "2025-07-05", "overview": PLOT_ZH},
            "903": {"name": "测试作品", "first_air_date": "2025-07-05", "overview": ""},
            "904": RuntimeError("TMDB HTTP 500"),
        }), workers=1)
        self.assertEqual(plan["count"], 1)
        self.assertEqual(plan["skipped"].get("title_mismatch"), 1)
        self.assertEqual(plan["skipped"].get("year_mismatch"), 1)
        self.assertEqual(plan["skipped"].get("no_overview"), 1)
        self.assertEqual(len(plan["errors"]), 1)

    def test_limit(self):
        meta = self._setup([make_work(id="a", tmdb=str(n), path="p%d" % n)
                            for n in range(900, 903)])
        plan = B.collect(meta, "k", get_json=self._get({
            str(n): {"name": "测试作品", "first_air_date": "2025-07-05",
                     "overview": PLOT_ZH} for n in range(900, 903)}),
            workers=1, limit=2)
        self.assertEqual(plan["count"], 2)


class FakeTranslator:
    def __init__(self, mapping):
        self.mapping = mapping

    def translate_many(self, texts):
        return {t: self.mapping.get(t, "") for t in texts}


class TranslateTest(unittest.TestCase):
    def test_translate_plan_accepts_chinese_and_reports_failure(self):
        cands = [
            {"work_id": "a", "title": "甲", "year": "2025", "path": "p1",
             "tmdb": "900", "tmdb_type": "tv", "source_plot": PLOT_EN},
            {"work_id": "b", "title": "乙", "year": "2025", "path": "p2",
             "tmdb": "901", "tmdb_type": "tv", "source_plot": "Another english text."},
        ]
        items, failed = B.translate_plan(
            cands, FakeTranslator({PLOT_EN: PLOT_ZH, "Another english text.": "还是英文"}))
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["translated"])
        self.assertEqual(items[0]["plot"], PLOT_ZH)
        self.assertEqual(failed, ["乙"])


class NfoPlotTest(unittest.TestCase):
    def test_insert_after_year(self):
        text, reason = B.set_nfo_plot_text(NFO_NO_PLOT, PLOT_ZH)
        self.assertEqual(reason, "ok_ins")
        self.assertIn("  <year>2025</year>\n  <plot>%s</plot>\n  <rating>" % PLOT_ZH, text)

    def test_fill_empty_plot(self):
        text, reason = B.set_nfo_plot_text(NFO_EMPTY_PLOT, PLOT_ZH)
        self.assertEqual(reason, "ok")
        self.assertIn("<plot>%s</plot>" % PLOT_ZH, text)

    def test_existing_plot_not_overwritten(self):
        text, reason = B.set_nfo_plot_text(NFO_WITH_PLOT, PLOT_ZH)
        self.assertIsNone(text)
        self.assertEqual(reason, "nfo_has_plot")

    def test_escapes_xml(self):
        text, _ = B.set_nfo_plot_text(NFO_NO_PLOT, "A & B <tag> 测试中文简介内容")
        self.assertIn("&amp;", text)
        self.assertIn("&lt;tag&gt;", text)
        self.assertNotIn("<tag>", text)

    def test_insert_before_close_when_no_year(self):
        text = '<?xml version="1.0" encoding="utf-8"?>\n<movie>\n  <title>测试</title>\n</movie>\n'
        out, reason = B.set_nfo_plot_text(text, PLOT_ZH)
        self.assertEqual(reason, "ok_ins")
        self.assertIn("<plot>%s</plot>\n</movie>" % PLOT_ZH, out)


class ApplyTest(unittest.TestCase):
    def _setup(self, nfo=NFO_NO_PLOT, works=None):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        meta = Path(d.name) / "meta"
        (meta / REL).mkdir(parents=True)
        (meta / "catalog.json.gz").write_bytes(gzip.compress(json.dumps(
            {"count": 1, "works": works if works is not None else [make_work()]},
            ensure_ascii=False).encode()))
        if nfo is not None:
            (meta / REL / "tvshow.nfo").write_text(nfo, encoding="utf-8")
        return meta

    def _item(self, plot=PLOT_ZH, translated=False, source_plot=""):
        return {"work_id": "w1", "title": "测试作品", "year": "2025", "path": REL,
                "tmdb": "900", "tmdb_type": "tv", "plot": plot, "chars": len(plot),
                "translated": translated, "source_plot": source_plot, "source": "tmdb"}

    def test_apply_writes_catalog_nfo_backup_and_provenance(self):
        meta = self._setup()
        stats = B.apply_items(meta, [self._item()])
        self.assertEqual(stats["catalog"], 1)
        self.assertEqual(stats["nfo_written"], 1)
        cat = json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))
        self.assertEqual(cat["works"][0]["plot"], PLOT_ZH)
        nfo = (meta / REL / "tvshow.nfo").read_text(encoding="utf-8")
        self.assertIn("<plot>%s</plot>" % PLOT_ZH, nfo)
        self.assertTrue(Path(stats["backup_dir"]).is_dir())
        self.assertNotIn(str(meta), stats["backup_dir"])
        manifest = json.loads((Path(stats["backup_dir"]) / "manifest.json")
                              .read_text(encoding="utf-8"))
        self.assertIn("catalog.json.gz", [r["path"] for r in manifest["files"]])
        added = B.merge_provenance(meta / B.PROVENANCE, stats["applied"])
        self.assertEqual(added, 1)
        again = B.merge_provenance(meta / B.PROVENANCE, stats["applied"])
        self.assertEqual(again, 0)
        self.assertTrue(json.loads((meta / B.PROVENANCE).read_text(encoding="utf-8")))

    def test_apply_skips_work_with_existing_plot(self):
        meta = self._setup(works=[make_work(plot="已有简介")])
        stats = B.apply_items(meta, [self._item()])
        self.assertEqual(stats["catalog"], 0)
        cat = json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))
        self.assertEqual(cat["works"][0]["plot"], "已有简介")

    def test_apply_does_not_overwrite_nfo_plot(self):
        meta = self._setup(nfo=NFO_WITH_PLOT)
        stats = B.apply_items(meta, [self._item()])
        self.assertEqual(stats["catalog"], 1)
        self.assertEqual(stats["nfo_written"], 0)
        self.assertEqual(stats["nfo_skipped"].get("nfo_has_plot"), 1)
        self.assertIn("<plot>已有简介</plot>", (meta / REL / "tvshow.nfo").read_text(encoding="utf-8"))

    def test_apply_without_nfo_still_writes_catalog(self):
        meta = self._setup(nfo=None)
        stats = B.apply_items(meta, [self._item()])
        self.assertEqual(stats["catalog"], 1)
        self.assertEqual(stats["nfo_skipped"].get("no_nfo"), 1)

    def test_apply_is_idempotent(self):
        meta = self._setup()
        B.apply_items(meta, [self._item()])
        stats = B.apply_items(meta, [self._item()])
        self.assertEqual(stats["catalog"], 0)
        self.assertIsNone(stats["backup_dir"])

    def test_restore_backup(self):
        meta = self._setup()
        before = (meta / REL / "tvshow.nfo").read_text(encoding="utf-8")
        stats = B.apply_items(meta, [self._item()])
        self.assertEqual(B.restore_backup(stats["backup_dir"]), 2)
        self.assertEqual((meta / REL / "tvshow.nfo").read_text(encoding="utf-8"), before)
        cat = json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))
        self.assertEqual(cat["works"][0]["plot"], "")


if __name__ == "__main__":
    unittest.main()
