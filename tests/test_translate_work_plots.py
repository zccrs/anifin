import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import translate_work_plots as T

JP = "霊媒師の家系に生まれた女子高生・モモと、同級生でオカルトマニアのオカルン。\n「幽霊は信じているが宇宙人否定派」のモモと口論に。"
EN = "RPG player Makoto Takatsuki is hurled into another world with awful skills and stats. But everything changes when he meets a goddess."
ZH = "世界级的葡萄酒评论家辞世后，留下了一批葡萄酒收藏。他留下遗嘱，谁能答对十二瓶酒即可继承遗产。"
BILINGUAL = ZH + "\n\n世界的ワイン評論家がこの世を去り、時価120億円を超えるワインコレクションが遺された。"
ZH_KATA = "这是中文简介，里面有片假名人名如ヴィンテージ与ルビー，但主体仍是中文叙述。\n第二行继续中文。"


class FakeTranslator:
    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = []

    def translate_many(self, texts):
        self.calls.append(list(texts))
        return {t: self.mapping.get(t, "") for t in texts}


class ClassifyTest(unittest.TestCase):
    def test_chinese_skipped(self):
        self.assertEqual(T.classify_plot(ZH), "chinese")
        self.assertEqual(T.classify_plot(ZH_KATA), "chinese")

    def test_chinese_with_japanese_names_is_chinese(self):
        t = "——白白软软的小小狗“じょせまる”上班、搞砸、睡回笼觉、吃甜甜圈，拼命地活着。真不错。"
        self.assertEqual(T.classify_plot(t), "chinese")

    def test_japanese_detected(self):
        self.assertEqual(T.classify_plot(JP), "japanese")
        # 纯片假名标题 + 汉字制作名单（无平假名）也视为日文
        self.assertEqual(T.classify_plot("アニメーション制作：FLAT STUDIO\n監督：loundraw"), "japanese")

    def test_english_detected(self):
        self.assertEqual(T.classify_plot(EN), "english")

    def test_bilingual_with_chinese_section_skipped(self):
        self.assertEqual(T.classify_plot(BILINGUAL), "chinese")

    def test_empty_and_placeholder(self):
        self.assertEqual(T.classify_plot(""), "empty")
        self.assertEqual(T.classify_plot("暂无简介"), "empty")
        self.assertEqual(T.classify_plot("N/A"), "empty")


class AcceptTest(unittest.TestCase):
    def test_chinese_accepted(self):
        self.assertTrue(T.acceptable_translation(JP, ZH))

    def test_japanese_output_rejected(self):
        self.assertFalse(T.acceptable_translation(JP, "霊媒師の家系に生まれた女子高生・モモはオカルンと出会う。"))

    def test_too_short_rejected(self):
        self.assertFalse(T.acceptable_translation(EN, "转生异世界。"))

    def test_same_as_source_and_placeholder_rejected(self):
        self.assertFalse(T.acceptable_translation(ZH, ZH))
        self.assertFalse(T.acceptable_translation(JP, "暂无简介"))


class PlanApplyTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.root = self.base / "builtin_meta"
        self.root.mkdir()
        self.rel = "动漫/2025年-冬季番/胆大党 第二季 (2025)"
        wdir = self.root / self.rel
        wdir.mkdir(parents=True)
        (wdir / "tvshow.nfo").write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n<tv>\n  <title>胆大党 第二季</title>\n'
            '  <plot>%s</plot>\n  <year>2025</year>\n</tv>\n' % JP, encoding="utf-8")
        self.works = [
            {"id": "w1", "title": "胆大党 第二季", "year": "2025", "path": self.rel, "plot": JP},
            {"id": "w2", "title": "中文作品", "year": "2024", "path": "动漫/2024年-冬季番/中文作品 (2024)", "plot": ZH},
            {"id": "w3", "title": "英文作品", "year": "2024", "path": "动漫/2024年-冬季番/英文作品 (2024)", "plot": EN},
        ]
        self.catalog = {"count": 3, "works": self.works}
        (self.root / "catalog.json.gz").write_bytes(gzip.compress(
            json.dumps(self.catalog, ensure_ascii=False).encode("utf-8"), mtime=0))

    def tearDown(self):
        self.td.cleanup()

    def test_select_candidates_only_foreign(self):
        got = T.select_candidates(self.catalog)
        self.assertEqual([c["work"]["id"] for c in got], ["w1", "w3"])

    def test_build_plan_translates_and_records_pending(self):
        ft = FakeTranslator({JP: ZH, EN: "被卷入异世界的高中生获得糟糕技能，却因遇见女神而改变命运。"})
        plan = T.build_plan(self.root, ft)
        self.assertEqual(plan["candidates"], 2)
        self.assertEqual([it["work"]["id"] for it in plan["items"]], ["w1", "w3"])
        self.assertEqual(plan["pending"], [])

    def test_build_plan_rejects_bad_translation(self):
        ft = FakeTranslator({JP: JP, EN: "嗯"})
        plan = T.build_plan(self.root, ft)
        self.assertEqual(plan["items"], [])
        self.assertEqual(len(plan["pending"]), 2)

    def test_apply_writes_catalog_nfo_provenance_and_is_idempotent(self):
        ft = FakeTranslator({JP: ZH, EN: "被卷入异世界的高中生获得糟糕技能，却因遇见女神而改变命运。"})
        plan = T.build_plan(self.root, ft)
        res = T.apply_plan(self.root, plan)
        self.assertEqual(res["applied"], 2)
        self.assertEqual(res["prov_added"], 2)
        self.assertEqual(res["remaining_candidates"], 0)
        backup = Path(res["backup_dir"])
        self.assertTrue((backup / "manifest.json").is_file())
        self.assertFalse(str(backup).startswith(str(self.root)))

        cat = T.load_catalog(self.root)
        byid = {w["id"]: w for w in cat["works"]}
        self.assertEqual(byid["w1"]["plot"], ZH)
        self.assertEqual(byid["w2"]["plot"], ZH)
        self.assertTrue(byid["w3"]["plot"].startswith("被卷入异世界"))
        nfo = (self.root / self.rel / "tvshow.nfo").read_text(encoding="utf-8")
        self.assertIn("<title>胆大党 第二季</title>", nfo)
        self.assertIn("<year>2025</year>", nfo)
        self.assertIn("<plot>%s</plot>" % ZH, nfo)
        prov = json.loads((self.root / "provenance" / "translated_work_plots.json").read_text(encoding="utf-8"))
        self.assertEqual({r["work_id"] for r in prov}, {"w1", "w3"})
        # 幂等：复跑无候选
        plan2 = T.build_plan(self.root, ft)
        self.assertEqual(plan2["items"], [])
        # 恢复
        restored = T.restore(backup / "manifest.json")
        self.assertIn("catalog.json.gz", restored["restored"])
        cat2 = T.load_catalog(self.root)
        self.assertEqual({w["id"]: w["plot"] for w in cat2["works"]}["w1"], JP)

    def test_apply_plan_no_items_returns_consistent_counts(self):
        ft = FakeTranslator({JP: JP, EN: "嗯"})
        plan = T.build_plan(self.root, ft)
        self.assertEqual(plan["items"], [])
        before = (self.root / "catalog.json.gz").read_bytes()
        res = T.apply_plan(self.root, plan)
        self.assertEqual(res["applied"], 0)
        self.assertEqual(res["files"], 0)
        self.assertEqual(res["prov_added"], 0)
        self.assertEqual(res["remaining_candidates"], 2)
        self.assertIsNone(res["backup_dir"])
        self.assertEqual((self.root / "catalog.json.gz").read_bytes(), before)

    def test_main_apply_all_rejected_prints_summary(self):
        import io
        from contextlib import redirect_stdout
        import translate_util
        old_tr, old_bp = translate_util.Translator, T.build_plan
        try:
            translate_util.Translator = lambda **kw: None
            T.build_plan = lambda root, tr, limit=0: {
                "root": str(root), "catalog": T.load_catalog(root), "items": [],
                "pending": [{"title": "某番", "lang": "japanese", "reason": "rejected"}],
                "candidates": 1,
            }
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = T.main(["--root", str(self.root), "--apply"])
        finally:
            translate_util.Translator, T.build_plan = old_tr, old_bp
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("待译 1 部，已写入 0 部，文件 0 个，provenance +0，剩余待译候选 2", out)
        self.assertIn("未采用 某番", out)

    def test_missing_tvshow_nfo_tolerated(self):
        ft = FakeTranslator({EN: "被卷入异世界的高中生获得糟糕技能，却因遇见女神而改变命运。"})
        works = [w for w in self.works if w["id"] == "w3"]
        cat = {"count": 1, "works": works}
        (self.root / "catalog.json.gz").write_bytes(gzip.compress(
            json.dumps(cat, ensure_ascii=False).encode("utf-8"), mtime=0))
        plan = T.build_plan(self.root, ft)
        res = T.apply_plan(self.root, plan)
        self.assertEqual(res["applied"], 1)
        self.assertEqual(res["files"], 1)  # 只有 catalog.json.gz


class MainDryRunTest(unittest.TestCase):
    def test_main_dry_run_does_not_write(self):
        import io
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "builtin_meta"
            root.mkdir()
            cat = {"count": 1, "works": [{"id": "w1", "title": "某番", "path": "动漫/某番", "plot": JP}]}
            (root / "catalog.json.gz").write_bytes(gzip.compress(json.dumps(cat, ensure_ascii=False).encode()))
            before = (root / "catalog.json.gz").read_bytes()
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = T.main(["--root", str(root)])
            self.assertEqual(rc, 0)
            self.assertIn("待译作品简介 1 部", buf.getvalue())
            self.assertEqual((root / "catalog.json.gz").read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
