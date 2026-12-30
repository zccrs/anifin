"""追番来源/默认季：单季拆分后的真实季号、sidecar 选源与 ensure_follow_source。"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import download_sources as DS
import follow_ops as F
import library


def split_work(eps=2, season_number=2):
    """拆分后的单季作品：目录结构 Season 01，真实季号写在 season_number。"""
    return {
        "id": "w2",
        "title": "无职转生 第二季",
        "path": "动漫/2023年-夏季番/无职转生 第二季 (2023)",
        "library": "动漫",
        "series_id": "tmdb:94664",
        "series_title": "无职转生",
        "season_number": season_number,
        "season_label": "第二季",
        "seasons": [{"season": 1, "episodes": [
            {"ep": i, "aired": f"2023-07-{i + 2:02d}"} for i in range(1, eps + 1)]}],
    }


def multi_work():
    return {
        "id": "wm",
        "title": "冰之城墙",
        "path": "动漫/2024年-冬季番/冰之城墙 (2024)",
        "library": "动漫",
        "seasons": [
            {"season": 1, "episodes": [{"ep": 1}, {"ep": 2}]},
            {"season": 2, "episodes": [{"ep": 1}, {"ep": 2}]},
        ],
    }


def sidecars(season=1, groups=("GroupA",), eps=(1, 2)):
    out = []
    for ep in eps:
        for group in groups:
            title = f"[{group}] 作品 - {ep:02d} 1080p"
            out.append({
                "season": season, "episode": ep, "release_title": title, "title": title,
                "quality": {"group": group}, "score": 800, "source": "mikan",
                "magnet": "magnet:?xt=urn:btih:" + "a" * 40,
            })
    return out


class FollowDefaultSeasonsTests(unittest.TestCase):
    def test_split_single_season_work_defaults_to_structural_season(self):
        work = split_work()
        self.assertEqual(F._default_follow_seasons({"engine": {"favorite_download_mode": "latest"}}, work), [1])
        self.assertEqual(F._default_follow_seasons({"engine": {"favorite_download_mode": "all"}}, work), [1])

    def test_multi_season_defaults_to_latest_and_ignores_legacy_mode(self):
        work = multi_work()
        self.assertEqual(F._default_follow_seasons({}, work), [2])
        self.assertEqual(F._default_follow_seasons({"engine": {"favorite_download_mode": "latest"}}, work), [2])
        # 旧配置的 favorite_download_mode=all 仅兼容读取，不再改变默认下载范围。
        self.assertEqual(F._default_follow_seasons({"engine": {"favorite_download_mode": "all"}}, work), [2])
        self.assertEqual(F._default_follow_seasons({}, {}), [1])
        no_season_field = {"seasons": [{"episodes": [{"ep": 1}]}, {"episodes": [{"ep": 1}]}]}
        self.assertEqual(F._default_follow_seasons({"engine": {"favorite_download_mode": "all"}}, no_season_field),
                         [2])


class EnsureFollowSourceTests(unittest.TestCase):
    def test_default_source_for_split_work_uses_structural_sidecar(self):
        work, rec, cfg = split_work(), {"id": "w2", "seasons": [1]}, {}
        with patch.object(DS, "sources_for_work", return_value=sidecars(1, ("GroupA", "GroupB"))) as sfw:
            group = F.ensure_follow_source(cfg, rec, work)
        self.assertEqual(group, "GroupA")
        self.assertEqual(sfw.call_args.kwargs["rel_path"], work["path"])
        # 结构季号与真实季号 key 同步，兼容迁移后的记录与前端结构季号读取
        self.assertEqual(rec["source_groups"], {"1": "GroupA", "2": "GroupA"})
        self.assertEqual(rec["source_group"], "GroupA")
        self.assertEqual(cfg["source_prefs"]["w2"]["1"], {"source": "", "group": "GroupA"})
        self.assertEqual(cfg["source_prefs"]["w2"]["2"], {"source": "", "group": "GroupA"})

    def test_real_season_arg_maps_to_structural_season_and_explicit_wins(self):
        work, rec, cfg = split_work(), {"id": "w2", "seasons": [1]}, {}
        with patch.object(DS, "sources_for_work", return_value=sidecars(1, ("GroupA",))):
            group = F.ensure_follow_source(cfg, rec, work, season=2, explicit="GroupB", source="dmhy")
        self.assertEqual(group, "GroupB")
        self.assertEqual(rec["source_groups"], {"1": "GroupB", "2": "GroupB"})
        self.assertEqual(rec["source_group"], "GroupB")
        self.assertEqual(cfg["source_prefs"]["w2"]["1"], {"source": "dmhy", "group": "GroupB"})
        self.assertEqual(cfg["source_prefs"]["w2"]["2"], {"source": "dmhy", "group": "GroupB"})

    def test_multi_season_keeps_requested_season_key_and_no_single_source_group(self):
        work, rec, cfg = multi_work(), {"id": "wm", "seasons": [1, 2]}, {}
        group = F.ensure_follow_source(cfg, rec, work, season=2, explicit="G2", source="dmhy")
        self.assertEqual(group, "G2")
        self.assertEqual(rec["source_groups"], {"2": "G2"})
        self.assertNotIn("source_group", rec)
        self.assertEqual(cfg["source_prefs"]["wm"], {"2": {"source": "dmhy", "group": "G2"}})

    def test_migrated_real_season_keys_are_read_and_normalized(self):
        work = split_work()
        rec = {"id": "w2", "seasons": [2], "source_groups": {"2": "GroupB"},
               "source_group": "GroupB"}
        cfg = {}
        with patch.object(DS, "sources_for_work") as sfw:
            group = F.ensure_follow_source(cfg, rec, work)
        self.assertEqual(group, "GroupB")
        sfw.assert_not_called()
        self.assertEqual(rec["source_groups"], {"2": "GroupB", "1": "GroupB"})
        self.assertEqual(rec["source_group"], "GroupB")
        self.assertEqual(cfg["source_prefs"]["w2"]["1"], {"source": "", "group": "GroupB"})
        self.assertEqual(cfg["source_prefs"]["w2"]["2"], {"source": "", "group": "GroupB"})

    def test_pending_source_pref_group_and_source_are_preserved(self):
        work = split_work()
        rec = {"id": "w2", "seasons": [1]}
        cfg = {"source_prefs": {"w2": {"2": {"source": "bilibili", "group": "PendingGroup"}}}}
        with patch.object(DS, "sources_for_work") as sfw:
            group = F.ensure_follow_source(cfg, rec, work)
        self.assertEqual(group, "PendingGroup")
        sfw.assert_not_called()
        self.assertEqual(rec["source_groups"]["1"], "PendingGroup")
        self.assertEqual(rec["source_group"], "PendingGroup")
        self.assertEqual(cfg["source_prefs"]["w2"]["1"],
                         {"source": "bilibili", "group": "PendingGroup"})
        self.assertEqual(cfg["source_prefs"]["w2"]["2"],
                         {"source": "bilibili", "group": "PendingGroup"})

    def test_no_candidates_returns_empty_without_mutating(self):
        work, rec, cfg = split_work(), {"id": "w2", "seasons": [1]}, {}
        with patch.object(DS, "sources_for_work", return_value=[]):
            group = F.ensure_follow_source(cfg, rec, work)
        self.assertEqual(group, "")
        self.assertNotIn("source_groups", rec)
        self.assertNotIn("source_prefs", cfg)

    def test_select_default_source_group_maps_real_season_and_filters_other_season(self):
        work = split_work()
        with patch.object(DS, "sources_for_work", return_value=sidecars(1, ("GroupA",))):
            self.assertEqual(F.select_default_source_group({}, work, 2), "GroupA")
        # 结构季号是 1，sidecar 写成真实季号 2 时不会误当成第 1 季候选
        with patch.object(DS, "sources_for_work", return_value=sidecars(2, ("GroupWrong",))):
            self.assertEqual(F.select_default_source_group({}, work, 2), "")
            self.assertEqual(F.select_default_source_group({}, work, 1), "")

    def test_single_season_work_with_retained_season_seven_uses_key_seven(self):
        work = {
            "id": "w7", "title": "全职法师",
            "path": "动漫/2026年-春季番/全职法师 (2026)", "library": "动漫",
            "series_id": "tmdb:70311", "season_number": 7, "season_label": "第七季",
            "seasons": [{"season": 7, "episodes": [{"ep": 1}, {"ep": 2}]}],
        }
        rec, cfg = {"id": "w7", "seasons": [7]}, {}
        with patch.object(DS, "sources_for_work", return_value=sidecars(7, ("Group7",))):
            group = F.ensure_follow_source(cfg, rec, work)
        self.assertEqual(group, "Group7")
        self.assertEqual(rec["source_groups"], {"7": "Group7"})
        self.assertEqual(rec["source_group"], "Group7")
        self.assertEqual(cfg["source_prefs"]["w7"], {"7": {"source": "", "group": "Group7"}})


class JellyfinFollowEventTests(unittest.TestCase):
    def test_follow_from_jellyfin_split_work_writes_structural_season_and_source(self):
        work = split_work()
        cfg = {"jellyfin": {"url": "url", "api_key": "key", "user_id": "uid"}, "meta_dir": "/meta", "follow": []}
        item = {"Path": "/media/anif/meta-view/" + work["path"], "Type": "Series", "Name": work["title"]}
        with patch.object(F.ML, "META_ROOT", "/meta"), \
             patch.object(F.C, "load", return_value=cfg), \
             patch.object(F.jelly, "_req", return_value=(200, item)), \
             patch.object(F.library, "work_at_path", return_value=work), \
             patch.object(F, "ensure_meta_reference", return_value={"ok": True, "copied": False}), \
             patch.object(F, "queue_favorite_transfer") as queue, \
             patch.object(F, "list_effective_follows", return_value=[]), \
             patch.object(F, "save_follow_records") as save, \
             patch.object(DS, "sources_for_work", return_value=sidecars(1, ("GroupA",))), \
             patch("os.path.isdir", return_value=False):
            res = F.follow_from_jellyfin("item-id", "uid")
        self.assertTrue(res["ok"])
        payload = save.call_args.args[0]
        rec = payload[0]
        self.assertEqual(rec["id"], "w2")
        self.assertEqual(rec["seasons"], [1])
        self.assertEqual(rec["source_groups"], {"1": "GroupA", "2": "GroupA"})
        self.assertEqual(rec["source_group"], "GroupA")
        self.assertEqual(rec["source_groups"]["1"], "GroupA")
        queue.assert_called_once()

    def test_unfollow_from_jellyfin_removes_follow_and_cancels_transfer(self):
        work = split_work()
        cfg = {"jellyfin": {"url": "url", "api_key": "key", "user_id": "uid"}, "meta_dir": "/meta",
               "follow_meta": {"w2": {"name": work["title"], "seasons": [1]}}}
        item = {"Path": "/media/anif/meta-view/" + work["path"], "Type": "Series"}
        with patch.object(F.C, "load", return_value=cfg), \
             patch.object(F.jelly, "_req", return_value=(200, item)), \
             patch.object(F.library, "work_at_path", return_value=work), \
             patch.object(F, "list_effective_follows", return_value=[{"id": "w2", "name": work["title"], "seasons": [1]}]), \
             patch.object(F, "save_follow_records") as save, \
             patch.object(F, "cancel_favorite_transfer") as cancel:
            res = F.unfollow_from_jellyfin("item-id", "uid")
        self.assertTrue(res["ok"])
        self.assertTrue(res["removed"])
        self.assertEqual(res["id"], "w2")
        self.assertEqual(save.call_args.args[0], [])
        cancel.assert_called_once_with("w2")

        cfg2 = dict(cfg, follow=[{"id": "other", "name": "其他"}])
        with patch.object(F.C, "load", return_value=cfg2), \
             patch.object(F.jelly, "_req", return_value=(200, item)), \
             patch.object(F.library, "work_at_path", return_value=work), \
             patch.object(F, "list_effective_follows", return_value=[{"id": "other"}]), \
             patch.object(F, "save_follow_records") as save2, \
             patch.object(F, "cancel_favorite_transfer") as cancel2:
            res2 = F.unfollow_from_jellyfin("item-id", "uid")
        self.assertTrue(res2["ok"])
        self.assertFalse(res2["removed"])
        save2.assert_not_called()
        cancel2.assert_not_called()


if __name__ == "__main__":
    unittest.main()
