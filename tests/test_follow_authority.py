"""Selected Jellyfin account is the only follow membership authority."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import follow_ops as F


class FollowAuthorityTests(unittest.TestCase):
    def test_migration_keeps_legacy_metadata_and_preferences(self):
        cfg = {"follow": [{"id": "w1", "added": 123, "source_group": "Fansub",
                           "baseline_ep": 4, "channels": ["mikan"]}],
               "source_prefs": {"w1": {"1": {"source": "mikan", "group": "Fansub"}}}}
        with patch.object(F.C, "patch") as save:
            meta = F._migrate_follow_meta(cfg)
        self.assertEqual(meta["w1"]["added"], 123)
        self.assertEqual(meta["w1"]["source_group"], "Fansub")
        self.assertEqual(meta["w1"]["baseline_ep"], 4)
        self.assertIn("source_prefs", meta["w1"])
        save.assert_not_called()
        self.assertEqual(cfg["follow_meta"]["w1"]["added"], 123)

    def test_effective_list_is_favorite_membership_joined_with_meta(self):
        cfg = {"follow_meta": {"w1": {"added": 123, "channels": ["mikan"]}},
               "jellyfin": {"user_id": "selected"}}
        with patch.object(F, "_favorite_works", return_value={
                "w1": {"id": "w1", "title": "One", "path": "a"},
                "w2": {"id": "w2", "title": "Two", "path": "b"}}):
            rows = F.list_effective_follows(cfg)
        self.assertEqual({x["id"] for x in rows}, {"w1", "w2"})
        self.assertEqual(next(x for x in rows if x["id"] == "w1")["added"], 123)
        self.assertTrue(all(x["favorite"] for x in rows))


if __name__ == "__main__":
    unittest.main()
