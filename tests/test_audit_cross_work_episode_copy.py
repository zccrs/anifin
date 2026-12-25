import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from audit_cross_work_episode_copy import (
    audit,
    candidate_pairs,
    episode_signature,
    franchise_key,
    norm,
    pair_overlap,
)


def work(wid, title, year, tmdb="", episodes=(), season=1):
    return {
        "id": wid, "title": title, "year": year, "tmdb": tmdb,
        "seasons": [{"season": season, "episodes": list(episodes)}],
    }


def eps(pairs):
    return [{"ep": i + 1, "name": name, "aired": aired}
            for i, (name, aired) in enumerate(pairs)]


class SignatureTests(unittest.TestCase):
    def test_norm_strips_punctuation_and_case(self):
        self.assertEqual(norm("Hello, World！"), "helloworld")

    def test_franchise_key_uses_first_token(self):
        self.assertEqual(franchise_key("胆大党 第二季"), "胆大党")
        self.assertEqual(franchise_key("牧神记3"), "牧神记")

    def test_episode_signature_requires_name_and_date(self):
        self.assertIsNone(episode_signature({"ep": 1, "name": "", "aired": "2024-01-01"}))
        self.assertIsNone(episode_signature({"ep": 1, "name": "A", "aired": ""}))
        self.assertEqual(episode_signature({"ep": 1, "name": "A", "aired": "2024-01-01"}),
                         ("a", "2024-01-01"))


class CandidatePairTests(unittest.TestCase):
    def test_same_tmdb_pairs_with_tmdb_marker(self):
        catalog = {"works": [
            work("a", "胆大党 第一季", "2024", "111", episodes=eps([("A", "2024-01-01")])),
            work("b", "胆大党 第二季", "2025", "111", episodes=eps([("A", "2024-01-01")])),
        ]}
        pairs = candidate_pairs(catalog)
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0][2], "tmdb")

    def test_same_franchise_title_without_tmdb_pairs_by_title(self):
        catalog = {"works": [
            work("a", "牧神记", "2024", "", episodes=eps([("A", "2024-01-01")])),
            work("b", "牧神记3", "2025", "", episodes=eps([("A", "2024-01-01")])),
        ]}
        pairs = candidate_pairs(catalog)
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0][2], "title")

    def test_unrelated_works_are_not_paired(self):
        catalog = {"works": [
            work("a", "作品甲", "2024", "1", episodes=eps([("A", "2024-01-01")])),
            work("b", "完全不同的作品", "2025", "2", episodes=eps([("B", "2025-01-01")])),
        ]}
        self.assertEqual(candidate_pairs(catalog), [])


class OverlapTests(unittest.TestCase):
    def test_full_copy_is_flagged(self):
        a = work("a", "S", "2023", episodes=eps([("A", "2023-01-01"), ("B", "2023-01-08")]))
        b = work("b", "S 第二季", "2024", episodes=eps([("A", "2023-01-01"), ("B", "2023-01-08")]))
        info = pair_overlap(a, b)
        self.assertEqual(info["shared"], 2)
        self.assertEqual(info["ratio"], 1.0)
        self.assertTrue(info["full_copy"])
        self.assertEqual(info["samples"][0]["a"], [1])

    def test_partial_overlap_ratio_and_examples(self):
        a = work("a", "S", "2022",
                 episodes=eps([("A", "2022-01-01")] + [(f"X{i}", f"2022-02-{i:02d}") for i in range(1, 10)]))
        b = work("b", "S 第二季", "2025", episodes=eps([("A", "2022-01-01"), ("Other", "2025-01-01")]))
        info = pair_overlap(a, b)
        self.assertEqual(info["shared"], 1)
        self.assertFalse(info["full_copy"])
        self.assertAlmostEqual(info["ratio"], 0.5)

    def test_episodes_without_date_are_ignored(self):
        a = work("a", "S", "2022", episodes=[{"ep": 1, "name": "A", "aired": ""}])
        b = work("b", "S 第二季", "2023", episodes=[{"ep": 1, "name": "A", "aired": ""}])
        self.assertEqual(pair_overlap(a, b)["shared"], 0)


class AuditTests(unittest.TestCase):
    def catalog(self):
        return {"works": [
            work("a", "胆大党 第一季", "2024", "111",
                 episodes=eps([("A", "2024-01-01"), ("B", "2024-01-08")])),
            work("b", "胆大党 第二季", "2025", "111",
                 episodes=eps([("A", "2024-01-01"), ("C", "2025-01-01")])),
            work("c", "牧神记", "2024", "",
                 episodes=eps([("A2", "2024-05-01"), ("B2", "2024-05-08")])),
            work("d", "牧神记3", "2025", "",
                 episodes=eps([("A2", "2024-05-01"), ("B2", "2024-05-08")])),
            work("e", "无关作品", "2026", "999", episodes=eps([("Z", "2026-01-01")])),
        ]}

    def test_audit_counts_pairs_and_shared_episodes(self):
        result = audit(self.catalog())
        self.assertEqual(result["pair_count"], 2)
        self.assertEqual(result["shared_episodes"], 3)
        self.assertEqual(result["full_copy_pairs"], 1)
        # 按 shared 降序：牧神记整季复制（2 集）排在前面
        self.assertEqual(result["pairs"][0]["a"]["title"], "牧神记")

    def test_min_shared_filters_small_overlaps(self):
        result = audit(self.catalog(), min_shared=2)
        self.assertEqual(result["pair_count"], 1)
        self.assertEqual(result["pairs"][0]["shared"], 2)

    def test_min_ratio_filters_partial_copies(self):
        result = audit(self.catalog(), min_ratio=1.0)
        self.assertEqual(result["pair_count"], 1)
        self.assertTrue(all(p["full_copy"] for p in result["pairs"]))


if __name__ == "__main__":
    unittest.main()
