import gzip
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import meta_manifest as MM


MANIFEST = {
    "schema": 1,
    "stat_suffix": ".anifin-stat",
    "meta_layout": "meta/<year>",
    "media_path_root": "",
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
    },
    "common": {
        "meta_repo": "anifin-meta-common",
        "meta_commit": "mcommon",
        "media_repo": "anifin-media-common",
        "media_commit": "imgcommon",
    },
}


class MetaManifestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "manifest.json").write_text(
            json.dumps(MANIFEST, ensure_ascii=False), encoding="utf-8")

    def test_load_and_year_entries(self):
        data = MM.load_manifest(str(self.root), refresh=True)
        self.assertEqual(data["schema"], 1)
        self.assertEqual(data["stat_suffix"], ".anifin-stat")
        self.assertEqual(data["years"]["2024"]["meta_repo"], "anifin-meta-2024")
        self.assertEqual(data["years"]["2024"]["media_commit"], "img2024commit")
        self.assertEqual(data["common"]["media_repo"], "anifin-media-common")
        self.assertEqual(MM.year_for_path("动漫/2024年-夏季番/作品 (2024)/poster.webp"), "2024")
        self.assertEqual(MM.year_for_path("电视剧/2026年-冬季番/剧/poster.webp"), "2026")
        self.assertEqual(MM.year_for_path("cast/abc.webp"), "common")
        self.assertEqual(MM.year_for_path("meta/2024/动漫/2024年-夏季番/poster.webp"), "2024")
        self.assertEqual(MM.year_for_path("provenance/x.json"), "")
        year, entry = MM.entry_for_path("动漫/2024年-夏季番/作品 (2024)/poster.webp", data)
        self.assertEqual(year, "2024")
        self.assertEqual(entry["media_repo"], "anifin-media-2024")
        year, entry = MM.entry_for_path("cast/abc.webp", data)
        self.assertEqual(year, "common")
        self.assertEqual(entry["media_commit"], "imgcommon")
        self.assertEqual(MM.entry_for_path("动漫/2019年-冬季番/x/poster.webp", data), (None, None))

    def test_raw_urls_use_manifest_commit_and_encode_path(self):
        rel = "动漫/2024年-夏季番/作品 (2024)/poster.webp"
        enc = quote(rel, safe="/")
        url = MM.raw_url(rel, manifest=MM.load_manifest(str(self.root)), owner="zccrs")
        self.assertEqual(
            url,
            f"https://raw.githubusercontent.com/zccrs/anifin-media-2024/img2024commit/{enc}")
        common = MM.raw_url("cast/abc.webp", manifest=MM.load_manifest(str(self.root)), owner="fork")
        self.assertEqual(
            common,
            "https://raw.githubusercontent.com/fork/anifin-media-common/imgcommon/cast/abc.webp")
        self.assertEqual(MM.raw_url("动漫/2019年-冬季番/x/poster.webp",
                                    manifest=MM.load_manifest(str(self.root)), owner="zccrs"), "")

    def test_owner_fork_and_mirror_candidates(self):
        self.assertEqual(MM.owner_from_repo("zccrs/anifin-meta"), "zccrs")
        self.assertEqual(MM.owner_from_repo("https://github.com/fork/anifin-meta.git"), "fork")
        self.assertEqual(MM.owner_from_repo("git@github.com:someone/anifin-meta.git"), "someone")
        self.assertEqual(MM.owner_from_repo("/tmp/local-repo", default="d"), "d")
        cfg = self.root / "config.json"
        cfg.write_text(json.dumps({"meta_sync": {"repo": "fork/anifin-meta",
                                                "mirror": "ghproxy"}}), encoding="utf-8")
        with patch.dict(os.environ, {"CHASEANIME_CFG": str(cfg)}):
            self.assertEqual(MM.configured_owner(), "fork")
            mirror, mirror_url = MM.configured_network()
        self.assertEqual((mirror, mirror_url), ("ghproxy", ""))
        manifest = MM.load_manifest(str(self.root))
        rel = "动漫/2024年-夏季番/作品 (2024)/poster.webp"
        raw = MM.raw_url(rel, manifest=manifest, owner="zccrs")
        urls = MM.raw_urls(rel, manifest=manifest, owner="zccrs", mirror="ghproxy")
        self.assertEqual(urls[0], "https://gh-proxy.com/" + raw)
        self.assertEqual(urls[1], raw)
        custom = MM.raw_urls(rel, manifest=manifest, owner="zccrs",
                             mirror="custom", mirror_url="https://mirror.test/{url}")
        self.assertEqual(custom[0], "https://mirror.test/" + raw)
        self.assertEqual(MM.raw_urls(rel, manifest=manifest, owner="zccrs", mirror="custom"), [raw])

    def test_catalog_path_year_longest_prefix_overrides_directory_year(self):
        rel = "动漫/2024年-秋季番/乱马1／2 (2026)/Season 03/poster.webp"
        work = "动漫/2024年-秋季番/乱马1／2 (2026)"
        (self.root / "catalog.json.gz").write_bytes(gzip.compress(json.dumps({
            "count": 2,
            "works": [
                {"path": "动漫/2024年-秋季番", "year": "2024"},
                {"path": work, "year": "2026"},
                {"path": "动漫/2024年-秋季番/bad-year", "year": ""},
            ],
        }, ensure_ascii=False).encode("utf-8"), mtime=0))
        data = MM.load_manifest(str(self.root), refresh=True)
        self.assertEqual(MM.year_for_path(rel), "2024")
        self.assertEqual(MM.year_for_path(rel, catalog_roots=[self.root]), "2026")
        self.assertEqual(
            MM.year_for_path("meta/2024/" + rel, catalog_roots=[self.root]), "2026")
        self.assertEqual(MM.year_for_path("meta/2024/" + rel), "2024")
        year, entry = MM.entry_for_path(rel, data, catalog_roots=[self.root])
        self.assertEqual(year, "2026")
        self.assertEqual(entry["media_repo"], "anifin-media-2026")
        self.assertEqual(
            MM.raw_url(rel, manifest=data, owner="zccrs", catalog_roots=[self.root]),
            "https://raw.githubusercontent.com/zccrs/anifin-media-2026/img2026commit/"
            + quote(rel, safe="/"))
        # A path inside a work whose catalog year is absent falls back to path year.
        fallback = "动漫/2024年-秋季番/bad-year/poster.webp"
        self.assertEqual(MM.year_for_path(fallback, catalog_roots=[self.root]), "2024")
        # State pairing must use the catalog year key 2026, not directory year 2024.
        state = {
            "years": {
                "2024": {"meta_commit": "m2024commit", "media_repo": "anifin-media-2024",
                         "media_commit": "media2024"},
                "2026": {"meta_commit": "mold2026", "media_repo": "anifin-media-2026",
                         "media_commit": "state2026"},
            },
        }
        resolved = MM.resolve_media_entry(rel, data, state, catalog_roots=[self.root])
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

    def test_missing_or_invalid_manifest(self):
        empty = self.root / "empty"
        empty.mkdir()
        self.assertIsNone(MM.load_manifest(str(empty)))
        self.assertEqual(MM.find_manifest(str(empty)), "")
        bad = self.root / "bad"
        bad.mkdir()
        (bad / "manifest.json").write_text("not-json", encoding="utf-8")
        self.assertIsNone(MM.load_manifest(str(bad), refresh=True))
        (bad / "manifest.json").write_text(json.dumps({"schema": 1}), encoding="utf-8")
        self.assertIsNone(MM.load_manifest(str(bad), refresh=True))

    def test_resolve_media_commit_from_git_show_history(self):
        old_manifest = json.loads(json.dumps(MANIFEST))
        old_manifest["years"]["2024"].update(meta_commit="m-old", media_commit="media-old")
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "root"
            repo.mkdir()
            (repo / "manifest.json").write_text(json.dumps(old_manifest), encoding="utf-8")
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "test"], cwd=repo, check=True)
            subprocess.run(["git", "add", "manifest.json"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "old"], cwd=repo, check=True)
            root_commit = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=repo).decode().strip()
            current = MM.normalize_manifest(MANIFEST)
            state = {
                "years": {"2024": {"meta_repo": "anifin-meta-2024", "meta_commit": "m-old",
                                   "media_repo": "anifin-media-2024", "media_commit": "",
                                   "root_commit": root_commit}},
                "manifest_history": [],
            }
            rel = "动漫/2024年-夏季番/作品 (2024)/poster.webp"
            entry = MM.resolve_media_entry(rel, current, state, git_dirs=[repo])
            self.assertEqual(entry["meta_commit"], "m-old")
            self.assertEqual(entry["media_commit"], "media-old")
            self.assertEqual(entry["media_repo"], "anifin-media-2024")

    def test_manifest_cache_refreshes_on_change(self):
        first = MM.load_manifest(str(self.root), refresh=True)
        self.assertEqual(first["years"]["2024"]["media_commit"], "img2024commit")
        updated = dict(MANIFEST)
        updated["years"] = dict(MANIFEST["years"])
        updated["years"]["2024"] = dict(MANIFEST["years"]["2024"], media_commit="newcommit")
        p = self.root / "manifest.json"
        p.write_text(json.dumps(updated, ensure_ascii=False) + " ", encoding="utf-8")
        second = MM.load_manifest(str(self.root))
        self.assertEqual(second["years"]["2024"]["media_commit"], "newcommit")


if __name__ == "__main__":
    unittest.main()
