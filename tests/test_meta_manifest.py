import gzip
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import meta_manifest as MM

OWNER_ENV_KEYS = (
    "ANIFIN_GITHUB_OWNER", "ANIFIN_GITHUB_REPO", "ANIFIN_META_REPO",
    "ANIFIN_META_OWNER", "GITHUB_REPOSITORY_OWNER", "GITHUB_REPOSITORY",
    "ANIFIN_META_STATE",
)


def clean_owner_env(**extra):
    return {key: "" for key in OWNER_ENV_KEYS} | extra


STATE = {
    "years": {
        "2024": {
            "meta_repo": "anifin-meta-2024",
            "meta_commit": "m2024commit",
            "media_repo": "anifin-media-2024",
            "media_commit": "img2024commit",
        },
        "2026": {
            "meta_repo": "anifin-meta-2026",
            "meta_commit": "m2026commit",
            "media_repo": "anifin-media-2026",
            "media_commit": "img2026commit",
        },
        "common": {
            "meta_repo": "anifin-meta-common",
            "meta_commit": "mcommon",
            "media_repo": "anifin-media-common",
            "media_commit": "imgcommon",
        },
    },
}


class MetaManifestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state_path = self.root / "state.json"
        self.state_path.write_text(json.dumps(STATE, ensure_ascii=False), encoding="utf-8")

    def test_load_state_and_year_paths(self):
        data = MM.load_state(str(self.state_path))
        self.assertEqual(data["years"]["2024"]["media_commit"], "img2024commit")
        self.assertEqual(data["years"]["common"]["media_repo"], "anifin-media-common")
        self.assertEqual(MM.year_for_path("动漫/2024年-夏季番/作品 (2024)/poster.webp"), "2024")
        self.assertEqual(MM.year_for_path("电视剧/2026年-冬季番/剧/poster.webp"), "2026")
        self.assertEqual(MM.year_for_path("cast/abc.webp"), "common")
        self.assertEqual(MM.year_for_path("meta/2024/动漫/2024年-夏季番/poster.webp"), "2024")
        self.assertEqual(MM.year_for_path("provenance/x.json"), "")
        entry = MM.resolve_media_entry("动漫/2024年-夏季番/作品 (2024)/poster.webp", data)
        self.assertEqual(entry["media_repo"], "anifin-media-2024")
        self.assertEqual(entry["media_commit"], "img2024commit")
        entry = MM.resolve_media_entry("cast/abc.webp", data)
        self.assertEqual(entry["media_commit"], "imgcommon")
        self.assertIsNone(MM.resolve_media_entry("动漫/2019年-冬季番/x/poster.webp", data))
        entry = MM.resolve_media_entry("anything", data, media_repo="anifin-media-2026")
        self.assertEqual(entry["media_commit"], "img2026commit")

    def test_raw_urls_use_state_commit_and_encode_path(self):
        state = MM.load_state(str(self.state_path))
        rel = "动漫/2024年-夏季番/作品 (2024)/poster.webp"
        enc = quote(rel, safe="/")
        url = MM.raw_url(rel, owner="zccrs", state=state)
        self.assertEqual(
            url,
            f"https://raw.githubusercontent.com/zccrs/anifin-media-2024/img2024commit/{enc}")
        common = MM.raw_url("cast/abc.webp", owner="fork", state=state)
        self.assertEqual(
            common,
            "https://raw.githubusercontent.com/fork/anifin-media-common/imgcommon/cast/abc.webp")
        self.assertEqual(MM.raw_url("动漫/2019年-冬季番/x/poster.webp",
                                    owner="zccrs", state=state), "")

    def test_owner_fork_and_mirror_candidates(self):
        self.assertEqual(MM.owner_from_repo("zccrs/anifin-meta"), "zccrs")
        self.assertEqual(MM.owner_from_repo("https://github.com/fork/anifin-meta.git"), "fork")
        self.assertEqual(MM.owner_from_repo("git@github.com:someone/anifin-meta.git"), "someone")
        self.assertEqual(MM.owner_from_repo("/tmp/local-repo", default="d"), "d")
        cfg = self.root / "config.json"
        cfg.write_text(json.dumps({"meta_sync": {"repo": "fork/anifin-meta",
                                                "mirror": "ghproxy"}}), encoding="utf-8")
        with patch.dict(os.environ, clean_owner_env(CHASEANIME_CFG=str(cfg))):
            self.assertEqual(MM.configured_owner(), "fork")
            mirror, mirror_url = MM.configured_network()
        self.assertEqual((mirror, mirror_url), ("ghproxy", ""))
        state = MM.load_state(str(self.state_path))
        rel = "动漫/2024年-夏季番/作品 (2024)/poster.webp"
        raw = MM.raw_url(rel, owner="zccrs", state=state)
        urls = MM.raw_urls(rel, owner="zccrs", mirror="ghproxy", state=state)
        self.assertEqual(urls[0], "https://gh-proxy.com/" + raw)
        self.assertEqual(urls[1], raw)
        custom = MM.raw_urls(rel, owner="zccrs", mirror="custom",
                             mirror_url="https://mirror.test/{url}", state=state)
        self.assertEqual(custom[0], "https://mirror.test/" + raw)
        self.assertEqual(MM.raw_urls(rel, owner="zccrs", mirror="custom", state=state), [raw])

    def test_owner_and_repo_env_overrides(self):
        self.assertNotEqual(MM.DEFAULT_OWNER, "zccrs")
        state = MM.load_state(str(self.state_path))
        rel = "动漫/2024年-夏季番/作品 (2024)/poster.webp"
        with patch.dict(os.environ, clean_owner_env(
                ANIFIN_GITHUB_OWNER="acme",
                ANIFIN_GITHUB_REPO="acme/anifin-fork",
                ANIFIN_META_REPO="acme/custom-meta")):
            self.assertEqual(MM.configured_owner(), "acme")
            self.assertEqual(MM.configured_code_repo(), "acme/anifin-fork")
            self.assertEqual(MM.configured_meta_repo(), "acme/custom-meta")
            self.assertEqual(
                MM.raw_url(rel, state=state),
                "https://raw.githubusercontent.com/acme/anifin-media-2024/img2024commit/"
                + quote(rel, safe="/"))
        with patch.dict(os.environ, clean_owner_env(ANIFIN_GITHUB_OWNER="acme")):
            self.assertEqual(MM.configured_meta_repo(), "acme/anifin-meta")
            self.assertEqual(MM.configured_code_repo(), "acme/anifin")
        with patch.dict(os.environ, clean_owner_env(ANIFIN_META_REPO="fork/custom-meta")):
            self.assertEqual(MM.configured_owner(), "fork")
            self.assertEqual(MM.configured_meta_repo(), "fork/custom-meta")
        with patch.dict(os.environ, clean_owner_env(ANIFIN_GITHUB_REPO="org/AnifinFork")):
            self.assertEqual(MM.configured_owner(), "org")
            self.assertEqual(MM.configured_code_repo(), "org/AnifinFork")
            self.assertEqual(
                MM.github_html_url(MM.configured_code_repo()),
                "https://github.com/org/AnifinFork")
        with patch.dict(os.environ, clean_owner_env(GITHUB_REPOSITORY_OWNER="ghorg",
                                                    GITHUB_REPOSITORY="ghorg/repo")):
            self.assertEqual(MM.configured_owner(), "ghorg")
            self.assertEqual(MM.configured_meta_repo(), "ghorg/anifin-meta")
        with patch.dict(os.environ, clean_owner_env()):
            self.assertEqual(MM.configured_owner(), MM.DEFAULT_OWNER)
            self.assertEqual(MM.configured_meta_repo(), MM.DEFAULT_OWNER + "/anifin-meta")
            self.assertEqual(MM.configured_code_repo(), MM.DEFAULT_OWNER + "/anifin")

    def test_catalog_path_year_longest_prefix_overrides_directory_year(self):
        rel = "动漫/2024年-秋季番/乱马1／2 (2026)/Season 03/poster.webp"
        work = "动漫/2024年-秋季番/乱马1／2 (2026)"
        (self.root / "catalog.json.gz").write_bytes(gzip.compress(json.dumps({
            "count": 3,
            "works": [
                {"path": "动漫/2024年-秋季番", "year": "2024"},
                {"path": work, "year": "2026"},
                {"path": "动漫/2024年-秋季番/bad-year", "year": ""},
            ],
        }, ensure_ascii=False).encode("utf-8"), mtime=0))
        data = MM.load_state(str(self.state_path))
        self.assertEqual(MM.year_for_path(rel), "2024")
        self.assertEqual(MM.year_for_path(rel, catalog_roots=[self.root]), "2026")
        self.assertEqual(
            MM.year_for_path("meta/2024/" + rel, catalog_roots=[self.root]), "2026")
        self.assertEqual(MM.year_for_path("meta/2024/" + rel), "2024")
        self.assertEqual(
            MM.raw_url(rel, owner="zccrs", state=data, catalog_roots=[self.root]),
            "https://raw.githubusercontent.com/zccrs/anifin-media-2026/img2026commit/"
            + quote(rel, safe="/"))
        fallback = "动漫/2024年-秋季番/bad-year/poster.webp"
        self.assertEqual(MM.year_for_path(fallback, catalog_roots=[self.root]), "2024")
        state = {
            "years": {
                "2024": {"meta_commit": "m2024commit", "media_repo": "anifin-media-2024",
                         "media_commit": "media2024"},
                "2026": {"meta_commit": "mold2026", "media_repo": "anifin-media-2026",
                         "media_commit": "state2026"},
            },
        }
        resolved = MM.resolve_media_entry(rel, state, catalog_roots=[self.root])
        self.assertEqual(resolved["media_commit"], "state2026")
        self.assertEqual(resolved["media_repo"], "anifin-media-2026")

    def test_catalog_meta_year_directory_is_scanned(self):
        layered = self.root / "layered"
        (layered / "meta/2026").mkdir(parents=True)
        work = "动漫/2024年-秋季番/作品 (2026)"
        rel = work + "/poster.webp"
        (layered / "meta/2026/catalog.json.gz").write_bytes(gzip.compress(json.dumps({
            "count": 1,
            "works": [{"path": work, "year": "2026"}],
        }, ensure_ascii=False).encode("utf-8"), mtime=0))
        self.assertEqual(MM.year_for_path(rel), "2024")
        self.assertEqual(MM.year_for_path(rel, catalog_roots=[layered]), "2026")

    def test_state_missing_or_invalid_and_unpaired_media(self):
        missing = self.root / "missing-state.json"
        self.assertEqual(MM.load_state(str(missing)), {})
        self.assertEqual(MM.normalize_state("bad"), {})
        bad = self.root / "bad-state.json"
        bad.write_text("not-json", encoding="utf-8")
        self.assertEqual(MM.load_state(str(bad)), {})
        state = {"years": {"2024": {"meta_commit": "m", "media_repo": "anifin-media-2024",
                                    "media_commit": ""}}}
        self.assertIsNone(MM.resolve_media_entry("动漫/2024年-冬季番/x/poster.webp", state))
        self.assertEqual(MM.raw_url("动漫/2024年-冬季番/x/poster.webp", state=state), "")

    def test_state_normalization_and_cache_refresh(self):
        raw = dict(STATE)
        raw["manifest_history"] = [{"root_commit": "x", "manifest": {}}]
        normalized = MM.normalize_state(raw)
        self.assertNotIn("manifest_history", normalized)
        self.assertEqual(normalized["years"]["2024"]["meta_commit"], "m2024commit")
        first = MM.load_state(str(self.state_path))
        self.assertEqual(first["years"]["2024"]["media_commit"], "img2024commit")
        updated = json.loads(json.dumps(STATE))
        updated["years"]["2024"]["media_commit"] = "newcommit"
        self.state_path.write_text(json.dumps(updated, ensure_ascii=False) + " ",
                                   encoding="utf-8")
        second = MM.load_state(str(self.state_path))
        self.assertEqual(second["years"]["2024"]["media_commit"], "newcommit")


if __name__ == "__main__":
    unittest.main()
