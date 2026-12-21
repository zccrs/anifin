import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import library as L


def _w(wid, title, year, eps, tmdb="", plot="简介", path=None):
    return {"id": wid, "title": title, "year": str(year), "tmdb": tmdb, "plot": plot,
            "episodes": len(eps), "path": path or f"动漫/{title} ({year})",
            "seasons": [{"season": 1, "episodes": [{"ep": i + 1, "name": n} for i, n in enumerate(eps)]}]}


class LibraryDedupeTest(unittest.TestCase):
    def test_exact_duplicate_removed_by_episode_overlap(self):
        a = _w("a", "YouTu喵", 2023, ["咬紧牙关", "付之一炬"], path="动漫/2023年-春季番/YouTu喵 (2023)")
        b = _w("b", "YouTu喵", 2024, ["咬紧牙关", "付之一炬"], path="动漫/2024年-春季番/YouTu喵 (2024)")
        out = L._dedupe_and_disambiguate([a, b], {"follow": []})
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["id"], "a")
        self.assertEqual(L._DUP_ALIAS.get("b"), "a")

    def test_distinct_seasons_same_title_kept_and_numbered(self):
        a = _w("a", "胆大党 第二季", 2024, ["甲", "乙"], plot="简介一")
        a["seasons"][0]["season"] = 1
        b = _w("b", "胆大党 第二季", 2025, ["丙", "丁"], plot="简介二")
        b["seasons"][0]["season"] = 2
        out = L._dedupe_and_disambiguate([a, b], {"follow": []})
        titles = {x["id"]: x["title"] for x in out}
        self.assertEqual(titles, {"a": "胆大党", "b": "胆大党 第二季"})

    def test_same_title_different_content_gets_season_suffix(self):
        a = _w("a", "药屋少女的呢喃", 2023, ["第1集"], plot="甲")
        b = _w("b", "药屋少女的呢喃", 2025, ["第1集"], plot="乙")
        c = _w("c", "药屋少女的呢喃 第三季", 2026, ["第1集"], plot="丙")
        out = L._dedupe_and_disambiguate([a, b, c], {"follow": []})
        titles = {x["id"]: x["title"] for x in out}
        self.assertEqual(titles["a"], "药屋少女的呢喃")
        self.assertEqual(titles["b"], "药屋少女的呢喃 第二季")
        self.assertEqual(titles["c"], "药屋少女的呢喃 第三季")
        left = [L._norm_title_key(x["title"]) for x in out]
        self.assertEqual(len(left), len(set(left)))


if __name__ == "__main__":
    unittest.main()
