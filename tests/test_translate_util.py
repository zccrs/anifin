import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import translate_util as U


def _translator(cache_path=None):
    t = object.__new__(U.Translator)
    t.url, t.key, t.model = "https://ai.example/v1", "k", "m"
    t.batch_size = 12
    t.cache_path = Path(cache_path) if cache_path else None
    t.cache = {}
    if t.cache_path and t.cache_path.exists():
        t.cache = json.loads(t.cache_path.read_text(encoding="utf-8"))
    return t


class AcceptableTest(unittest.TestCase):
    def test_rejects_short_or_non_chinese(self):
        src = "ルーデウスは冒険者として名を広める。" * 3
        self.assertFalse(U.acceptable(src, "12"))
        self.assertFalse(U.acceptable(src, "总作画监督：世良コータ"))
        self.assertFalse(U.acceptable(src, ""))
        self.assertTrue(U.acceptable(src, "鲁迪乌斯作为冒险者声名远扬。" * 3))
        # 短文本不受长度比例限制
        self.assertTrue(U.acceptable("abc", "你好"))


class ParseBatchTest(unittest.TestCase):
    def test_numbered_lines_map_by_number(self):
        out = U.Translator.parse_batch(["a", "b"], "1. 甲\n2. 乙")
        self.assertEqual(out, {"a": "甲", "b": "乙"})

    def test_out_of_order_numbers_map_by_number(self):
        out = U.Translator.parse_batch(["a", "b"], "2. 乙\n1. 甲")
        self.assertEqual(out, {"a": "甲", "b": "乙"})

    def test_missing_number_returns_empty_instead_of_misaligned(self):
        out = U.Translator.parse_batch(["a", "b", "c"], "1. 甲\n2. 乙\n3. 丙\n4. 丁")
        self.assertEqual(out, {})

    def test_plain_lines_only_when_count_matches(self):
        self.assertEqual(U.Translator.parse_batch(["a"], "甲"), {"a": "甲"})
        self.assertEqual(U.Translator.parse_batch(["a", "b"], "甲"), {})


class TranslateManyTest(unittest.TestCase):
    def test_bad_cache_entry_is_retried(self):
        with tempfile.TemporaryDirectory() as td:
            cp = Path(td) / "cache.json"
            src = "最終階層へと転移したルーデウスたちは、ついにゼニスの姿を確認する！" * 2
            cp.write_text(json.dumps({src: "12"}, ensure_ascii=False), encoding="utf-8")
            t = _translator(cp)
            with patch.object(U.Translator, "_call", return_value={src: "鲁迪乌斯一行终于转移到了最终阶层，确认了塞妮丝的身影！" * 2}) as call:
                got = t.translate_many([src])
            self.assertTrue(call.called)
            self.assertIn(src, got)
            self.assertEqual(json.loads(cp.read_text(encoding="utf-8"))[src], got[src])


    def test_multiline_text_uses_single_call(self):
        with tempfile.TemporaryDirectory() as td:
            t = _translator(Path(td) / "cache.json")
            src = "第一行。\n第二行。" + "あ" * 40
            with patch.object(U.Translator, "_call", side_effect=AssertionError("batch used")), \
                    patch.object(U.Translator, "_call_one", return_value="第一行中文。\n第二行中文。" + "中" * 30) as one:
                got = t.translate_many([src])
            self.assertTrue(one.called)
            self.assertIn(src, got)

    def test_misaligned_batch_is_not_cached(self):
        with tempfile.TemporaryDirectory() as td:
            cp = Path(td) / "cache.json"
            t = _translator(cp)
            src = "x" * 40
            with patch.object(U.Translator, "_call", side_effect=[{}, {"鲁迪乌斯": "ok"}]):
                with patch.object(U.Translator, "parse_batch", wrap=U.Translator.parse_batch):
                    got = t.translate_many([src])
            # 单条重试返回的短译文也被 acceptable 过滤（源文本很长）
            self.assertEqual(got, {})


if __name__ == "__main__":
    unittest.main()
