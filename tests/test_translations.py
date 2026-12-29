import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import translations


class TranslationPlotSafetyTest(unittest.TestCase):
    def test_english_overlay_does_not_replace_chinese_catalog_plots(self):
        original = {
            "id": "w1",
            "plot": "作品中文简介，保留原有中文内容。",
            "seasons": [{"season": 2, "episodes": [
                {"ep": 1, "plot": "第二季第一集原有中文简介。"}
            ]}],
        }
        overlay = {
            "plot": "A long English synopsis that should never displace the Chinese catalog plot.",
            "episodes": [{"season": 2, "ep": 1,
                          "plot": "Gray skies mirror the group's uneasy mood as the story begins."}],
        }
        with patch.object(translations, "get_work", return_value=overlay):
            result = translations.apply_work(original)
        self.assertEqual(result["plot"], "作品中文简介，保留原有中文内容。")
        self.assertEqual(result["seasons"][0]["episodes"][0]["plot"], "第二季第一集原有中文简介。")

    def test_save_work_ignores_english_plot_inputs(self):
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td) / "translations.json")
            with patch.object(translations, "store_path", return_value=path):
                result = translations.save_work(
                    "w1", plot="Gray skies mirror the group's uneasy mood as the story begins.",
                    episodes=[{"season": 2, "ep": 1,
                               "plot": "Gray skies mirror the group's uneasy mood as the story begins."}],
                )
        self.assertTrue(result["ok"])
        self.assertNotIn("plot", result["work"])
        self.assertNotIn("plot", result["work"]["episodes"][0])


if __name__ == "__main__":
    unittest.main()
