import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import translate_untranslated as T


class SplitSourceTest(unittest.TestCase):
    def test_chinese_is_ready(self):
        r = T.split_source("这是中文简介。")
        self.assertEqual(r["kind"], "ready")
        self.assertEqual(r["value"], "这是中文简介。")

    def test_japanese_needs_translation(self):
        r = T.split_source("ルーデウスは冒険者として名を広める。")
        self.assertEqual(r["kind"], "translate")
        self.assertEqual(r["src"], "ルーデウスは冒険者として名を広める。")

    def test_complete_chinese_prefix_drops_duplicate_japanese(self):
        zh = "尽管与鲁迪乌斯结合，但深感自己尚未成熟的艾莉丝离开了他的身边，并前往剑之圣地修行。"
        r = T.split_source(zh + "\nルーデウスと結ばれたものの、エリスは剣の聖地へ向かった。")
        self.assertEqual(r["kind"], "ready")
        self.assertEqual(r["value"], zh)

    def test_staff_block_dropped_before_translation(self):
        text = ("A desperate call drags Weak back into danger.\r\n\r\nSTAFF\r\n"
                "STORY LEAD: BARTOSZ SZTYBOR\r\nSCRIPT BY: MASAHIKO OTSUKA")
        r = T.split_source(text)
        self.assertEqual(r["kind"], "translate")
        self.assertEqual(r["src"], "A desperate call drags Weak back into danger.")
        self.assertNotIn("STAFF", r["src"])
        self.assertNotIn("BARTOSZ", r["src"])

    def test_symbolic_name_needs_no_translation(self):
        r = T.split_source("0+2=1")
        self.assertEqual(r["kind"], "ready")
        self.assertEqual(r["value"], "0+2=1")

    def test_truncated_chinese_prefix_is_replaced_by_translation(self):
        text = "34岁，没工作又足不出户的男人，终于在某个雨天被赶出家门…一度\r\r\r[简介原文]\r\n34歳・無職の男は家を追い出された。"
        r = T.split_source(text)
        self.assertEqual(r["kind"], "translate")
        self.assertIn("34歳", r["src"])
        self.assertNotIn("34岁", r["src"])
        self.assertEqual(r["suffix"], "")


class FakeTranslator:
    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = []

    def translate_many(self, texts):
        self.calls.append(list(texts))
        return {t: self.mapping.get(t, "") for t in texts}


class PlanApplyTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.root = self.base / "builtin_meta"
        self.root.mkdir()
        self.rel = "动漫/2023年-夏季番/某番 第二季 (2023)"
        self.work = {
            "id": "w1", "title": "某番 第二季", "year": "2023", "path": self.rel,
            "plot": "34岁，没工作又足不出户的男人，一度\r\r[简介原文]\r\n34歳・無職の男は家を追い出された。",
            "untranslated": ["plot"], "episodes": 2,
            "seasons": [{"season": 1, "episodes": [
                {"ep": 1, "name": "第一话", "plot": "ルーデウスは冒険者になる。", "untranslated": ["plot"]},
                {"ep": 2, "name": "第二话",
                 "plot": "这是已经有中文译文的分集简介，长度足够用来判断完整性，所以应该直接采用这一段。\nルーデウスは次の話へ進む。",
                 "untranslated": ["plot"]},
            ]}],
        }
        cat = {"count": 1, "works": [self.work]}
        self.cat_path = self.root / "catalog.json.gz"
        self.cat_path.write_bytes(gzip.compress(
            json.dumps(cat, ensure_ascii=False).encode("utf-8"), mtime=0))
        wdir = self.root / self.rel
        sdir = wdir / "Season 01"
        sdir.mkdir(parents=True)
        (wdir / "tvshow.nfo").write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n<tv>\n  <title>某番 第二季</title>\n'
            '  <plot>旧简介</plot>\n</tv>\n', encoding="utf-8")
        for ep in (1, 2):
            (sdir / f"某番 第二季 - S01E{ep:02d}.nfo").write_text(
                '<?xml version="1.0" encoding="utf-8"?>\n<episodedetails>\n'
                f'  <title>第{ep}话</title>\n  <plot>旧剧情{ep}</plot>\n</episodedetails>\n',
                encoding="utf-8")
        self.originals = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def tearDown(self):
        self.td.cleanup()

    def test_dry_run_plan_does_not_modify_files(self):
        fs = FakeTranslator({"34歳・無職の男は家を追い出された。": "34岁无职男被赶出家门。",
                             "ルーデウスは冒険者になる。": "鲁迪乌斯成为冒险者。"})
        plan = T.build_plan(self.root, fs)
        self.assertEqual(len(plan["changes"]), 3)
        self.assertEqual(plan["pending"], [])
        # 批量翻译只发真正需要翻译的源文本
        self.assertEqual(sorted(fs.calls[0]),
                         sorted(["34歳・無職の男は家を追い出された。", "ルーデウスは冒険者になる。"]))
        for p, data in self.originals.items():
            self.assertEqual(p.read_bytes(), data)

    def test_apply_updates_catalog_nfo_and_backup_restores(self):
        fs = FakeTranslator({"34歳・無職の男は家を追い出された。": "34岁无职男被赶出家门。",
                             "ルーデウスは冒険者になる。": "鲁迪乌斯成为冒险者。"})
        plan = T.build_plan(self.root, fs)
        backup = self.base / "backup"
        manifest = T.apply_plan(self.root, plan, backup)
        self.assertEqual(len(manifest["files"]), 4)  # catalog + tvshow + 2 集 nfo
        self.assertEqual(manifest["remaining_marked_fields"], 0)
        cat = json.loads(gzip.decompress(self.cat_path.read_bytes()).decode("utf-8"))
        w = cat["works"][0]
        self.assertEqual(w["plot"], "34岁无职男被赶出家门。")
        self.assertNotIn("untranslated", w)
        self.assertEqual(w["seasons"][0]["episodes"][0]["plot"], "鲁迪乌斯成为冒险者。")
        self.assertNotIn("untranslated", w["seasons"][0]["episodes"][0])
        ep2 = w["seasons"][0]["episodes"][1]
        self.assertTrue(ep2["plot"].startswith("这是已经有中文译文的分集简介"))
        self.assertNotRegex(ep2["plot"], r"[\u3040-\u30ff]")
        self.assertNotIn("untranslated", ep2)
        tv = (self.root / self.rel / "tvshow.nfo").read_text(encoding="utf-8")
        self.assertIn("34岁无职男被赶出家门。", tv)
        ep1 = (self.root / self.rel / "Season 01" / "某番 第二季 - S01E01.nfo").read_text(encoding="utf-8")
        self.assertIn("鲁迪乌斯成为冒险者。", ep1)
        # 备份可恢复
        res = T.restore(backup / "manifest.json")
        self.assertEqual(res["count"], 4)
        for p, data in self.originals.items():
            self.assertEqual(p.read_bytes(), data)

    def test_failed_translation_keeps_marker(self):
        fs = FakeTranslator({})
        plan = T.build_plan(self.root, fs)
        self.assertEqual(len(plan["changes"]), 1)  # 仅 ep2 直接可用
        self.assertEqual(len(plan["pending"]), 2)
        manifest = T.apply_plan(self.root, plan, self.base / "backup")
        self.assertEqual(manifest["remaining_marked_fields"], 2)
        cat = json.loads(gzip.decompress(self.cat_path.read_bytes()).decode("utf-8"))
        w = cat["works"][0]
        self.assertEqual(w["untranslated"], ["plot"])
        self.assertIn("34歳", w["plot"])
        self.assertEqual(w["seasons"][0]["episodes"][0]["untranslated"], ["plot"])
        self.assertNotIn("untranslated", w["seasons"][0]["episodes"][1])


if __name__ == "__main__":
    unittest.main()
