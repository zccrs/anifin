import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from audit_reference_ids import compare, tmdb_id


class ReferenceAuditTests(unittest.TestCase):
    def test_comparison_only_flags_explicit_disagreement(self):
        catalog = {"works": [{"id": "w", "tmdb": "12", "title": "Title"}]}
        subjects = {"1": {"work_id": "w"}}
        result = compare(catalog, subjects, [{"bgm_id": "1", "tmdb_id": "tv/13/season/2"}],
                         {"5": {"bangumi": 1, "tmdb": 12, "bangumi_confidence": "STRONG"}},
                         [{"bangumiId": 1, "rules": [{"tmdbId": 12}]}],
                         [{"provider_refs": [{"provider": "bangumi", "entity": "subject", "id": "1"},
                                             {"provider": "tmdb", "entity": "tv", "id": "12"}]}])
        self.assertEqual(len(result["review"]), 1)
        self.assertEqual(result["review"][0]["source"], "BangumiExtLinker")
        self.assertEqual(result["counts"]["AnimeAtlas:checked"], 1)

    def test_ambiguous_subject_is_skipped(self):
        result = compare({"works": [{"id": "w", "tmdb": "12"}]},
                         {"1": {"work_id": "w"}, "2": {"work_id": "w"}},
                         [{"bgm_id": 1, "tmdb_id": 13}], {}, [], [])
        self.assertFalse(result["review"])
        self.assertEqual(tmdb_id("invalid"), "")
