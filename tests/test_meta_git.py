import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "deploy"))

import community
import config as C
import meta_git
import meta_layout as ML
import overlay_supervisor as supervisor


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode()


class MetaGitTests(unittest.TestCase):
    def test_default_meta_interval_is_one_hour(self):
        self.assertEqual(meta_git.DEFAULT_SETTINGS["interval_minutes"], 60)
        self.assertEqual(meta_git.settings({})["interval_minutes"], 60)
        self.assertEqual(meta_git.settings({"meta_sync": {"interval_minutes": ""}})["interval_minutes"], 60)
        self.assertEqual(C.DEFAULTS["meta_sync"]["interval_minutes"], 60)

    def test_legacy_local_mode_is_normalized_to_official_git(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text(json.dumps({"meta_sync": {"mode": "local", "priority": "local"}}),
                                encoding="utf-8")
            with patch.object(C, "CFG_PATH", str(cfg_path)):
                settings = C.load()["meta_sync"]
            self.assertEqual(settings["mode"], "git")
            self.assertEqual(settings["priority"], "official")

    def test_config_load_drops_legacy_repository_and_mirror_options(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text('{"meta_sync":{"repo":"https://custom.example/meta.git",'
                                '"token":"secret","mirror":"custom",'
                                '"mirror_url":"https://mirror.example/"}}', encoding="utf-8")
            with patch.object(C, "CFG_PATH", str(cfg_path)):
                ms = C.load()["meta_sync"]
            for key in ("repo", "token"):
                self.assertNotIn(key, ms)
            self.assertEqual(ms["mirror"], "custom")
            self.assertEqual(ms["mirror_url"], "https://mirror.example/")

    def test_settings_ignore_legacy_repository_and_mirror_options(self):
        env = {key: "" for key in ("ANIFIN_GITHUB_OWNER", "ANIFIN_GITHUB_REPO",
                                   "ANIFIN_META_REPO", "ANIFIN_META_OWNER",
                                   "GITHUB_REPOSITORY_OWNER", "GITHUB_REPOSITORY")}
        env["ANIFIN_GITHUB_OWNER"] = "acme"
        with patch.dict(os.environ, env):
            s = meta_git.settings({"meta_sync": {
                "repo": "https://custom.example/meta.git", "token": "secret",
                "mirror": "custom", "mirror_url": "https://mirror.example/{url}",
                "enabled": False, "interval_minutes": 45, "priority": "official",
            }})
        self.assertEqual(s["repo"], "acme/anifin-meta")
        self.assertNotIn("token", s)
        self.assertEqual(s["mirror"], "custom")
        self.assertEqual(s["mirror_url"], "https://mirror.example/{url}")
        self.assertFalse(s["enabled"])
        self.assertEqual(s["interval_minutes"], 45)
        self.assertEqual(s["priority"], "official")
        status = meta_git.status({"meta_sync": {"repo": "https://custom.example/meta.git",
                                                  "mirror_url": "https://mirror.example/"}})
        self.assertNotIn("repo", status["settings"])
        self.assertEqual(status["settings"]["mirror"], "github")
        self.assertEqual(status["mirror_url"], "https://mirror.example/")
        self.assertEqual([x["id"] for x in status["mirrors"]],
                         ["github", "ghproxy", "ghfast", "kkgithub", "ghproxynet", "custom"])

    def test_status_reports_git_base_and_ensure_initializes_official_repo(self):
        with tempfile.TemporaryDirectory() as td:
            remote = self._remote(Path(td))
            commit = git(remote, "rev-parse", "HEAD").strip()
            base_root = Path(td) / "meta_git"
            base_root.mkdir()
            subprocess.run(["git", "clone", "--bare", str(remote), str(base_root / "base.git")],
                           check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            (base_root / "BASE_COMMIT").write_text(commit, encoding="utf-8")
            official = Path(td) / "official"
            builtin = Path(td) / "builtin"
            builtin.mkdir()
            with patch.object(meta_git, "BASE_ROOT", str(base_root)), \
                 patch.object(meta_git, "OFFICIAL_ROOT", str(official)), \
                 patch.dict(os.environ, {"ANIFIN_BUILTIN_ROOT": str(builtin)}):
                status = meta_git.status({"meta_sync": {}})
                self.assertTrue(status["has_git_base"])
                self.assertEqual(meta_git.base_commit(), commit)
                result = meta_git.ensure_image_base(base_root=str(base_root),
                                                    official_root=str(official))
                self.assertTrue(result["ok"], result)
                self.assertTrue(result["reset"])
                self.assertEqual(result["base_commit"], commit)
                self.assertTrue((official / "repos/root.git").is_dir())
                self.assertTrue((official / "worktree").is_dir())
                state = json.loads((official / "state.json").read_text(encoding="utf-8"))
                self.assertEqual(state["base_commit"], commit)
                status2 = meta_git.status({"meta_sync": {}})
                self.assertEqual(status2["base_commit"], commit[:12])
                self.assertEqual(status2["active_commit"], commit[:12])
        with tempfile.TemporaryDirectory() as td:
            base_root = Path(td) / "meta_git"
            base_root.mkdir()
            with patch.object(meta_git, "BASE_ROOT", str(base_root)), \
                 patch.object(meta_git, "OFFICIAL_ROOT", str(Path(td) / "official")):
                self.assertFalse(meta_git.status({"meta_sync": {}})["has_git_base"])
                with self.assertRaises(meta_git.GitError):
                    meta_git.base_commit()

    def test_status_finds_base_git_in_legacy_nested_package_layout(self):
        commit = "b" * 40
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "meta_git"
            nested = root / "meta_git" / "meta_git" / "meta_git"
            (nested / "base.git").mkdir(parents=True)
            (nested / "BASE_COMMIT").write_text(commit, encoding="utf-8")
            with patch.object(meta_git, "BASE_ROOT", str(root)):
                status = meta_git.status({"meta_sync": {}})
                self.assertTrue(status["has_git_base"])
                self.assertEqual(meta_git.base_commit(), commit)

    def test_settings_repo_env_owner_and_custom_meta_repo(self):
        clean = {key: "" for key in ("ANIFIN_GITHUB_OWNER", "ANIFIN_GITHUB_REPO",
                                     "ANIFIN_META_REPO", "ANIFIN_META_OWNER",
                                     "GITHUB_REPOSITORY_OWNER", "GITHUB_REPOSITORY")}
        with patch.dict(os.environ, clean | {"ANIFIN_GITHUB_OWNER": "acme"}):
            self.assertEqual(meta_git.settings({})["repo"], "acme/anifin-meta")
            self.assertEqual(
                meta_git._year_repo_spec(meta_git.settings({})["repo"], "anifin-meta-2024"),
                "acme/anifin-meta-2024")
            self.assertEqual(
                meta_git._year_repo_spec(meta_git.settings({})["repo"], "anifin-meta-common"),
                "acme/anifin-meta-common")
        with patch.dict(os.environ, clean | {"ANIFIN_META_REPO": "team/custom-meta"}):
            self.assertEqual(meta_git.settings({})["repo"], "team/custom-meta")
        with patch.dict(os.environ, clean | {"ANIFIN_META_REPO": "renamed-meta",
                                             "ANIFIN_GITHUB_OWNER": "team"}):
            self.assertEqual(meta_git.settings({})["repo"], "team/renamed-meta")
            self.assertEqual(
                meta_git._year_repo_spec(meta_git.settings({})["repo"], "anifin-meta-2024"),
                "team/anifin-meta-2024")

    def test_large_delta_uses_filtered_pack(self):
        with tempfile.TemporaryDirectory() as td:
            remote = self._remote(td)
            base = Path(td) / "base.git"
            subprocess.run(["git", "clone", "--filter=blob:none", "--bare", "--depth=1",
                            f"file://{remote}", str(base)], check=True, capture_output=True)
            git(base, "config", "gc.auto", "0")
            git(base, "config", "maintenance.auto", "false")
            folder = remote / "new"
            folder.mkdir()
            for i in range(1001):
                (folder / str(i)).write_text(f"new content {i}")
            git(remote, "add", ".")
            git(remote, "commit", "-qm", "large delta")
            target = git(remote, "rev-parse", "HEAD").strip()
            subprocess.run(["git", "--git-dir", str(base), "fetch", "--filter=blob:none",
                            "origin", target], check=True, capture_output=True)
            rows = subprocess.check_output(["git", "--git-dir", str(base), "ls-tree",
                                            "-r", target, "new"]).decode().splitlines()
            shas = [row.split()[2] for row in rows]
            meta_git._prefetch_blobs(base, shas, lambda *_: None, target=target)
            self.assertEqual(meta_git._missing_blobs(base, shas), [])

    def test_small_delta_prefetch_uses_single_batch_fetch(self):
        with tempfile.TemporaryDirectory() as td:
            remote = self._remote(td)
            base = Path(td) / "base.git"
            subprocess.run(["git", "clone", "--filter=blob:none", "--bare", "--depth=1",
                            f"file://{remote}", str(base)],
                           check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            rows = subprocess.check_output(["git", "--git-dir", str(base), "ls-tree",
                                            "-r", "HEAD"]).decode().splitlines()
            shas = [row.split()[2] for row in rows if row.split()[1] == "blob"]
            self.assertGreaterEqual(len(shas), 3)
            counter = Path(td) / "upload-pack.calls"
            wrapper = Path(td) / "upload-pack.sh"
            wrapper.write_text(
                "#!/bin/sh\n"
                f"echo call >> '{counter}'\n"
                f"if [ \"$(wc -l < '{counter}')\" -gt 1 ]; then\n"
                "  echo 'simulated transient remote failure' >&2\n"
                "  exit 128\n"
                "fi\n"
                "exec git-upload-pack \"$@\"\n",
                encoding="utf-8")
            wrapper.chmod(0o755)
            git(base, "config", "remote.origin.uploadpack", str(wrapper))
            meta_git._prefetch_blobs(base, shas, lambda *_: None, target=None)
            self.assertEqual(meta_git._missing_blobs(base, shas), [])
            self.assertEqual(
                len(counter.read_text(encoding="utf-8").splitlines()), 1)

    def test_git_checkout_removes_deleted_work_and_directories(self):
        with tempfile.TemporaryDirectory() as td:
            remote = self._remote(Path(td))
            old_commit = git(remote, "rev-parse", "HEAD").strip()
            work = remote / "动漫/2026年-秋季番/测试番 (2026)"
            shutil.rmtree(work)
            new = remote / "动漫/2026年-秋季番/新番 (2026)"
            new.mkdir()
            (new / "tvshow.nfo").write_text("new", encoding="utf-8")
            git(remote, "add", "-A")
            git(remote, "commit", "-qm", "remove stale work")
            target = git(remote, "rev-parse", "HEAD").strip()
            repo = Path(td) / "root.git"
            subprocess.run(["git", "clone", "--bare", str(remote), str(repo)], check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            tree = Path(td) / "worktree"
            meta_git._checkout_tree(repo, old_commit, tree, lambda *_: None)
            meta_git._checkout_tree(repo, target, tree, lambda *_: None,
                                    previous=old_commit)
            self.assertFalse((tree / "动漫/2026年-秋季番/测试番 (2026)").exists())
            self.assertEqual((tree / "动漫/2026年-秋季番/新番 (2026)/tvshow.nfo").read_text(), "new")
            self.assertFalse(any(p.name.startswith(".wh.") for p in tree.rglob("*")))

    def test_failed_atomic_reload_keeps_previous_worktree(self):
        with tempfile.TemporaryDirectory() as td:
            remote = self._remote(Path(td))
            base = git(remote, "rev-parse", "HEAD").strip()
            work = remote / "动漫/2026年-秋季番/测试番 (2026)"
            (work / "tvshow.nfo").write_text("v2", encoding="utf-8")
            git(remote, "add", "-A")
            git(remote, "commit", "-qm", "update")
            target = git(remote, "rev-parse", "HEAD").strip()
            repo = Path(td) / "root.git"
            subprocess.run(["git", "clone", "--bare", str(remote), str(repo)], check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            root = Path(td) / "meta-git"
            old = root / "worktrees/old"
            old.parent.mkdir(parents=True)
            meta_git._checkout_tree(repo, base, old, lambda *_: None)
            (root / "worktree").symlink_to("worktrees/old")
            (root / "state.json").write_text(
                json.dumps({"active_commit": base, "years": {}}), encoding="utf-8")
            real_is_dir = Path.is_dir
            def is_dir(path):
                if str(path) == "/data/.anifin-overlay":
                    return True
                return real_is_dir(path)
            with patch.object(Path, "is_dir", is_dir), \
                 patch.object(meta_git, "_reload_overlay", return_value=False):
                with self.assertRaises(meta_git.GitError):
                    meta_git._publish_generation(root, repo, target, {}, lambda *_: None)
            self.assertEqual(os.path.realpath(root / "worktree"), str(old))
            self.assertEqual((root / "worktree/动漫/2026年-秋季番/测试番 (2026)/tvshow.nfo").read_text(), "v1")

    def _remote(self, root):
        remote = Path(root) / "remote"
        remote.mkdir()
        git(remote, "init", "-q", "-b", "master")
        git(remote, "config", "user.email", "a@b.c")
        git(remote, "config", "user.name", "test")
        git(remote, "config", "uploadpack.allowFilter", "true")
        git(remote, "config", "uploadpack.allowAnySHA1InWant", "true")
        w = remote / "动漫/2026年-秋季番/测试番 (2026)"
        (w / "Season 01").mkdir(parents=True)
        (w / "tvshow.nfo").write_text("v1", encoding="utf-8")
        (w / "Season 01/测试番 - S01E01.nfo").write_text("ep1", encoding="utf-8")
        (w / "Season 01/测试番 - S01E02.nfo").write_text("ep2", encoding="utf-8")
        git(remote, "add", ".")
        git(remote, "commit", "-qm", "base")
        return remote

    def test_repo_url_and_token(self):
        self.assertEqual(meta_git.repo_url("zccrs/anifin-meta"), "https://github.com/zccrs/anifin-meta.git")
        self.assertIn("x-access-token:" + "abc" + "@" + "github.com",
                      meta_git.repo_url("zccrs/anifin-meta", "abc"))

    def test_repo_urls_fallback_order_matches_displayed_mirrors(self):
        out = meta_git.repo_urls("zccrs/anifin-meta", "", "github", "")
        self.assertEqual([pid for pid, _, _ in out],
                         ["github", "ghproxy", "ghfast", "kkgithub", "ghproxynet"])
        out = meta_git.repo_urls("zccrs/anifin-meta", "", "ghproxy", "")
        self.assertEqual([pid for pid, _, _ in out],
                         ["ghproxy", "github", "ghfast", "kkgithub", "ghproxynet"])
        # 非 GitHub 完整地址不使用任何 GitHub 加速镜像
        out = meta_git.repo_urls("https://git.example.com/team/meta.git", "", "github", "")
        self.assertEqual([pid for pid, _, _ in out], ["custom"])
        self.assertEqual(out[0][2], "https://git.example.com/team/meta.git")

    def test_probe_mirrors_parallel_and_recommends_fastest(self):
        calls = []

        def fake_run(cmd, *args, **kwargs):
            url = cmd[-1]
            calls.append((url, kwargs.get("timeout")))
            if "gh-proxy.com" in url:
                time.sleep(0.06)
                return subprocess.CompletedProcess(cmd, 0, b"abc\trefs/heads/master\n", b"")
            if "ghfast.top" in url:
                time.sleep(0.005)
                return subprocess.CompletedProcess(cmd, 0, b"abc\trefs/heads/master\n", b"")
            if "kkgithub.com" in url:
                raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))
            if "ghproxy.net" in url:
                return subprocess.CompletedProcess(cmd, 128, b"", b"fatal: remote error\n")
            time.sleep(0.03)
            return subprocess.CompletedProcess(cmd, 0, b"abc\trefs/heads/master\n", b"")

        with patch.object(meta_git.subprocess, "run", side_effect=fake_run):
            out = meta_git.probe_mirrors("zccrs/anifin-meta", timeout=5)
        self.assertTrue(out.get("ok"), out)
        self.assertEqual([r["id"] for r in out["results"]],
                         ["github", "ghproxy", "ghfast", "kkgithub", "ghproxynet"])
        by_id = {r["id"]: r for r in out["results"]}
        self.assertTrue(by_id["github"]["ok"])
        self.assertTrue(by_id["ghproxy"]["ok"])
        self.assertTrue(by_id["ghfast"]["ok"])
        self.assertFalse(by_id["kkgithub"]["ok"])
        self.assertIn("超时", by_id["kkgithub"]["error"])
        self.assertFalse(by_id["ghproxynet"]["ok"])
        self.assertIn("remote error", by_id["ghproxynet"]["error"])
        self.assertEqual(out["recommended"], "ghfast")
        self.assertTrue(all(timeout == 5 for _, timeout in calls))
        urls = [url for url, _ in calls]
        self.assertIn("https://github.com/zccrs/anifin-meta.git", urls)
        self.assertTrue(any("gh-proxy.com/https://github.com/zccrs/anifin-meta.git" in u for u in urls))
        self.assertTrue(any("ghfast.top/https://github.com/zccrs/anifin-meta.git" in u for u in urls))
        self.assertTrue(any("kkgithub.com/zccrs/anifin-meta.git" in u for u in urls))
        self.assertTrue(any("ghproxy.net/https://github.com/zccrs/anifin-meta.git" in u for u in urls))

    def test_probe_mirrors_recommends_github_when_only_available(self):
        def fake_run(cmd, *args, **kwargs):
            if cmd[-1] == "https://github.com/zccrs/anifin-meta.git":
                return subprocess.CompletedProcess(cmd, 0, b"abc\trefs/heads/master\n", b"")
            return subprocess.CompletedProcess(cmd, 128, b"", b"fatal: unavailable\n")

        with patch.object(meta_git.subprocess, "run", side_effect=fake_run):
            out = meta_git.probe_mirrors("zccrs/anifin-meta")
        self.assertEqual(out["recommended"], "github")
        self.assertTrue(next(r for r in out["results"] if r["id"] == "github")["ok"])
        self.assertFalse(next(r for r in out["results"] if r["id"] == "ghproxy")["ok"])


class TwoLayerTests(unittest.TestCase):
    def test_layer_sources_ignore_retired_local_root(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "base"; base.mkdir()
            local = Path(td) / "local"; local.mkdir()
            official = Path(td) / "official"; official.mkdir()
            src = supervisor._layer_sources(base, local, official, "local")
            self.assertEqual([n for n, _ in src], ["git"])
            self.assertEqual(src[0][1], str(official))
            src = supervisor._layer_sources(base, local, official, "official")
            self.assertEqual([n for n, _ in src], ["git"])
            official.rmdir()
            src = supervisor._layer_sources(base, local, official, "official")
            self.assertEqual(len(src), 1)
            self.assertEqual(src[0][1], str(base))

    def test_contribution_reads_upper_metadata_but_excludes_strm(self):
        with tempfile.TemporaryDirectory() as td:
            view = Path(td) / "view"; local = Path(td) / "local"
            rel = "动漫/2026年-秋季番/测试番 (2026)"
            (view / rel / "Season 01").mkdir(parents=True)
            (view / rel / "tvshow.nfo").write_text("view", encoding="utf-8")
            (view / rel / "Season 01/测试番 - S01E01.strm").write_text("https://user@video", encoding="utf-8")
            (local / rel / "Season 01").mkdir(parents=True)
            (local / rel / "tvshow.nfo").write_text("local", encoding="utf-8")
            (local / rel / "Season 01/测试番 - S01E01.nfo").write_text("ep", encoding="utf-8")
            work = {"id": "wid1", "title": "测试番", "path": rel}
            captured = {}
            def fake_draft(uid, title, description, files, **kw):
                captured["files"] = files
                return {"ok": True, "draft_id": "d1"}
            with patch.object(ML, "USER_LAYER_ROOT", str(local)), \
                 patch.object(community, "_account", return_value={"token": "t"}), \
                 patch.object(community, "_head", return_value=("master", "head")), \
                 patch.object(community, "api", side_effect=ValueError("HTTP 404")), \
                 patch("library.get", return_value=work), \
                 patch.object(community, "draft_pr", side_effect=fake_draft):
                r = community.auto_draft_pr("u", "wid1", meta_dir=str(view))
            self.assertTrue(r.get("ok"))
            paths = [f["path"] for f in captured["files"]]
            self.assertIn(rel + "/tvshow.nfo", paths)
            self.assertIn(rel + "/Season 01/测试番 - S01E01.nfo", paths)
            self.assertFalse(any(p.endswith(".strm") for p in paths))

    def test_translations_store_in_writable_upper(self):
        import translations
        with tempfile.TemporaryDirectory() as td:
            with patch.object(ML, "USER_LAYER_ROOT", td), patch.dict(os.environ, {"CHASEANIME_TRANSLATIONS": ""}):
                self.assertEqual(translations.store_path(), os.path.join(td, ".anifin", "translations.json"))


class SplitMetaSyncTests(unittest.TestCase):
    def _init(self, path):
        path.mkdir(parents=True, exist_ok=True)
        git(path, "init", "-q", "-b", "master")
        git(path, "config", "user.email", "a@b.c")
        git(path, "config", "user.name", "test")
        git(path, "config", "uploadpack.allowFilter", "true")
        git(path, "config", "uploadpack.allowAnySHA1InWant", "true")
        return path

    def _commit(self, repo, message):
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", message)
        return git(repo, "rev-parse", "HEAD").strip()

    def _gitlink(self, repo, rel, sha):
        (repo / rel).mkdir(parents=True, exist_ok=True)
        git(repo, "update-index", "--add", "--cacheinfo", f"160000,{sha},{rel}")

    def _media_submodule(self, repo, key, sha):
        media_repo = "anifin-media-common" if key == "common" else f"anifin-media-{key}"
        (repo / ".gitmodules").write_text(
            '[submodule "media"]\n\tpath = media\n'
            f'\turl = ../{media_repo}.git\n\tupdate = none\n', encoding="utf-8")
        self._gitlink(repo, "media", sha)

    M24_1 = "1" * 40
    M26_1 = "2" * 40
    MC_1 = "3" * 40
    M24_2 = "4" * 40
    M26_2 = "5" * 40

    @staticmethod
    def _catalog(works):
        raw = json.dumps({"count": len(works), "works": works},
                         ensure_ascii=False, separators=(",", ":")).encode()
        return gzip.compress(raw, mtime=0)

    def _settings_patch(self, fx, **extra):
        real_settings = meta_git.settings

        def fake(cfg):
            out = real_settings(cfg)
            out.update({"repo": f"file://{fx['root']}", "token": "",
                        "mirror": "github", "mirror_url": ""})
            out.update(extra)
            return out

        return patch.object(meta_git, "settings", side_effect=fake)

    def _work_dir(self, repo, year, title):
        rel = f"动漫/{year}年-冬季番/{title} ({year})"
        d = repo / rel
        (d / "Season 01").mkdir(parents=True, exist_ok=True)
        return rel, d

    def _sidecar(self, path, rel, data=b"webp"):
        import hashlib
        doc = {"app": "anifin", "kind": "stat", "schema": 1, "path": rel,
               "size": len(data), "mtime": 1700000000, "mode": 0o644,
               "sha256": hashlib.sha256(data).hexdigest(), "content_type": "image/webp"}
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    def _fixture(self, td):
        root = self._init(Path(td) / "anifin-meta")
        y2024 = self._init(Path(td) / "anifin-meta-2024")
        y2026 = self._init(Path(td) / "anifin-meta-2026")
        common = self._init(Path(td) / "anifin-meta-common")

        rel24, w24 = self._work_dir(y2024, 2024, "作品")
        (w24 / "tvshow.nfo").write_text("<tvshow><title>旧</title></tvshow>", encoding="utf-8")
        (w24 / "Season 01/作品 - S01E01.nfo").write_text("ep1", encoding="utf-8")
        (w24 / "Season 01/作品 - S01E02.nfo").write_text("ep2", encoding="utf-8")
        (w24 / "poster.webp").write_bytes(b"OLD-IMAGE-BINARY")
        self._sidecar(w24 / "poster.webp.anifin-stat", rel24 + "/poster.webp")
        (y2024 / "catalog.json.gz").write_bytes(self._catalog([
            {"title": "2024旧", "year": "2024", "path": rel24}]))
        self._media_submodule(y2024, "2024", self.M24_1)
        c24_1 = self._commit(y2024, "2024 base")

        rel26, w26 = self._work_dir(y2026, 2026, "作品")
        (w26 / "tvshow.nfo").write_text("<tvshow><title>2026旧</title></tvshow>", encoding="utf-8")
        (y2026 / "catalog.json.gz").write_bytes(self._catalog([
            {"title": "2026旧", "year": "2026", "path": rel26}]))
        self._media_submodule(y2026, "2026", self.M26_1)
        c26_1 = self._commit(y2026, "2026 base")

        (common / "cast").mkdir()
        (common / "cast/actor.webp").write_bytes(b"CAST-IMAGE")
        self._sidecar(common / "cast/actor.webp.anifin-stat", "cast/actor.webp", b"CAST-IMAGE")
        self._media_submodule(common, "common", self.MC_1)
        cc_1 = self._commit(common, "common base")

        (root / ".gitmodules").write_text(
            '[submodule "meta/2024"]\n\tpath = meta/2024\n'
            '\turl = ../anifin-meta-2024.git\n'
            '[submodule "meta/2026"]\n\tpath = meta/2026\n'
            '\turl = ../anifin-meta-2026.git\n'
            '[submodule "meta/common"]\n\tpath = meta/common\n'
            '\turl = ../anifin-meta-common.git\n', encoding="utf-8")
        self._gitlink(root, "meta/2024", c24_1)
        self._gitlink(root, "meta/2026", c26_1)
        self._gitlink(root, "meta/common", cc_1)
        (root / "platforms.json").write_text('{"v":1}', encoding="utf-8")
        r1 = self._commit(root, "root base")

        base_root = Path(td) / "meta_git"
        base_root.mkdir()
        subprocess.run(["git", "clone", "--filter=blob:none", "--bare", "--depth=1",
                        f"file://{root}", str(base_root / "base.git")],
                       check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        (base_root / "BASE_COMMIT").write_text(r1, encoding="utf-8")
        builtin = Path(td) / "builtin"
        builtin.mkdir()
        (builtin / "catalog.json.gz").write_bytes(self._catalog([
            {"title": "2024旧", "year": "2024", "path": rel24},
            {"title": "2026旧", "year": "2026", "path": rel26},
        ]))
        ignore = shutil.ignore_patterns("*.webp")
        shutil.copytree(w24, builtin / rel24, dirs_exist_ok=True, ignore=ignore)
        shutil.copytree(w26, builtin / rel26, dirs_exist_ok=True, ignore=ignore)
        shutil.copytree(common / "cast", builtin / "cast",
                        dirs_exist_ok=True, ignore=ignore)
        return {
            "root": root, "y2024": y2024, "y2026": y2026, "common": common,
            "base_root": base_root, "builtin": builtin,
            "official": Path(td) / "official", "rel24": rel24, "rel26": rel26,
            "c24_1": c24_1, "c26_1": c26_1, "cc_1": cc_1, "r1": r1,
        }

    def test_annual_worktrees_publish_as_one_lower_and_remove_deleted_directory(self):
        with tempfile.TemporaryDirectory() as td:
            fx = self._fixture(td)
            cfg = {"meta_sync": {"branch": "master"}}
            with self._settings_patch(fx):
                first = meta_git.check_once(cfg, log=lambda *_: None,
                    base_root=str(fx["base_root"]), official_root=str(fx["official"]),
                    trigger_reload=False, builtin_root=str(fx["builtin"]))
            self.assertTrue(first.get("ok"), first)
            self.assertEqual(first.get("layout"), "git-worktree")
            lower = fx["official"] / "worktree"
            self.assertEqual((lower / fx["rel24"] / "tvshow.nfo").read_text(),
                             "<tvshow><title>旧</title></tvshow>")
            self.assertFalse((lower / fx["rel24"] / "poster.webp").exists())
            self.assertTrue((lower / fx["rel24"] / "poster.webp.anifin-stat").is_file())

            shutil.rmtree(fx["y2024"] / fx["rel24"])
            new_rel, new_dir = self._work_dir(fx["y2024"], 2024, "新作品")
            (new_dir / "tvshow.nfo").write_text("new", encoding="utf-8")
            (fx["y2024"] / "catalog.json.gz").write_bytes(self._catalog([
                {"title": "新作品", "year": "2024", "path": new_rel}]))
            c24_2 = self._commit(fx["y2024"], "replace deleted work")
            self._gitlink(fx["root"], "meta/2024", c24_2)
            self._commit(fx["root"], "update annual gitlink")
            with self._settings_patch(fx):
                second = meta_git.check_once(cfg, log=lambda *_: None,
                    base_root=str(fx["base_root"]), official_root=str(fx["official"]),
                    trigger_reload=False, builtin_root=str(fx["builtin"]))
            self.assertTrue(second.get("ok"), second)
            self.assertFalse((lower / fx["rel24"]).exists())
            self.assertEqual((lower / new_rel / "tvshow.nfo").read_text(), "new")
            catalog = json.loads(gzip.decompress((lower / "catalog.json.gz").read_bytes()))
            titles = {work["title"] for work in catalog["works"]}
            self.assertIn("新作品", titles)
            self.assertIn("2026旧", titles)
            self.assertNotIn("2024旧", titles)


    def test_checkout_skips_missing_unchanged_blobs(self):
        with tempfile.TemporaryDirectory() as td:
            remote = self._init(Path(td) / "remote")
            (remote / ".gitignore").write_text("ignored\n", encoding="utf-8")
            (remote / "data.txt").write_text("v1", encoding="utf-8")
            base = self._commit(remote, "base")
            (remote / "data.txt").write_text("v2", encoding="utf-8")
            target = self._commit(remote, "update data")
            gitignore_sha = git(remote, "rev-parse", base + ":.gitignore").strip()
            repo = Path(td) / "root.git"
            subprocess.run(["git", "clone", "--filter=blob:none", "--bare",
                            f"file://{remote}", str(repo)],
                           check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            tree = Path(td) / "worktree"
            (tree / "data.txt").parent.mkdir(parents=True)
            (tree / "data.txt").write_text("v1", encoding="utf-8")
            meta_git._checkout_tree(repo, target, tree, lambda *_: None,
                                    previous=base)
            self.assertEqual((tree / "data.txt").read_text(), "v2")
            self.assertFalse((tree / ".gitignore").exists())
            self.assertIn(gitignore_sha,
                          meta_git._missing_blobs(repo, [gitignore_sha]))

    def test_ensure_image_base_reuses_builtin_tree_without_copy_or_fetch(self):
        with tempfile.TemporaryDirectory() as td:
            fx = self._fixture(td)
            years = fx["base_root"] / "years"
            years.mkdir()
            for key, src in (("2024", fx["y2024"]), ("2026", fx["y2026"]),
                             ("common", fx["common"])):
                dest = years / (key + ".git")
                subprocess.run(["git", "clone", "--bare", str(src), str(dest)],
                               check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                git(dest, "config", "uploadpack.allowFilter", "false")
            official = fx["official"]
            (official / "repos").mkdir(parents=True)
            shutil.copytree(fx["base_root"] / "base.git", official / "repos/root.git")
            subprocess.run(["git", "init", "--bare", str(official / "repos/2024.git")],
                           check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            stale = official / "worktrees/bdcab-partial"
            stale.mkdir(parents=True)
            (stale / "partial").write_text("old", encoding="utf-8")
            with patch.dict(os.environ, {"ANIFIN_BUILTIN_ROOT": str(fx["builtin"])}), \
                 patch.object(meta_git, "_prefetch_blobs",
                              side_effect=AssertionError("startup must not fetch blobs")):
                result = meta_git.ensure_image_base(
                    base_root=str(fx["base_root"]), official_root=str(official),
                    log=lambda *_: None)
            self.assertTrue(result["ok"], result)
            self.assertTrue((official / "worktree").is_symlink())
            self.assertEqual(os.path.realpath(official / "worktree"),
                             os.path.realpath(fx["builtin"]))
            self.assertTrue(stale.exists())
            state = json.loads((official / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["base_commit"], fx["r1"])
            self.assertEqual(state["active_commit"], fx["r1"])
            self.assertEqual(state["years"]["2024"]["meta_commit"], fx["c24_1"])
            self.assertEqual(state["years"]["2024"]["media_commit"], self.M24_1)
            self.assertEqual(state["years"]["common"]["media_commit"], self.MC_1)
            state["years"]["2024"]["media_commit"] = ""
            (official / "state.json").write_text(json.dumps(state), encoding="utf-8")
            with patch.dict(os.environ, {"ANIFIN_BUILTIN_ROOT": str(fx["builtin"])}):
                again = meta_git.ensure_image_base(
                    base_root=str(fx["base_root"]), official_root=str(official),
                    log=lambda *_: None)
            self.assertTrue(again["ok"], again)
            state = json.loads((official / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["years"]["2024"]["media_commit"], self.M24_1)

    def test_offline_sync_failure_keeps_image_lower_readable(self):
        with tempfile.TemporaryDirectory() as td:
            fx = self._fixture(td)
            with patch.dict(os.environ, {"ANIFIN_BUILTIN_ROOT": str(fx["builtin"])}):
                init = meta_git.ensure_image_base(
                    base_root=str(fx["base_root"]), official_root=str(fx["official"]),
                    log=lambda *_: None)
            self.assertTrue(init["ok"], init)
            lower = fx["official"] / "worktree"
            real_settings = meta_git.settings

            def offline(cfg):
                out = real_settings(cfg)
                out.update({"repo": f"file://{Path(td) / 'missing-remote'}",
                            "token": "", "mirror": "github", "mirror_url": ""})
                return out

            with patch.object(meta_git, "settings", side_effect=offline):
                failed = meta_git.check_once(
                    {"meta_sync": {"branch": "master"}}, log=lambda *_: None,
                    base_root=str(fx["base_root"]), official_root=str(fx["official"]),
                    trigger_reload=False, builtin_root=str(fx["builtin"]))
            self.assertFalse(failed.get("ok"))
            self.assertEqual((lower / fx["rel24"] / "tvshow.nfo").read_text(),
                             "<tvshow><title>旧</title></tvshow>")
            state = json.loads((fx["official"] / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["active_commit"], fx["r1"])

    def test_changed_year_updates_only_that_year_generation(self):
        with tempfile.TemporaryDirectory() as td:
            fx = self._fixture(td)
            cfg = {"meta_sync": {"branch": "master"}}
            with patch.dict(os.environ, {"ANIFIN_BUILTIN_ROOT": str(fx["builtin"])}), \
                 self._settings_patch(fx):
                first = meta_git.check_once(
                    cfg, log=lambda *_: None, base_root=str(fx["base_root"]),
                    official_root=str(fx["official"]), trigger_reload=False,
                    builtin_root=str(fx["builtin"]))
                self.assertTrue(first.get("ok"), first)
                shutil.rmtree(fx["y2024"] / fx["rel24"])
                new_rel, new_dir = self._work_dir(fx["y2024"], 2024, "新作品")
                (new_dir / "tvshow.nfo").write_text("new", encoding="utf-8")
                (fx["y2024"] / "catalog.json.gz").write_bytes(self._catalog([
                    {"title": "新作品", "year": "2024", "path": new_rel}]))
                c24_2 = self._commit(fx["y2024"], "replace deleted work")
                self._gitlink(fx["root"], "meta/2024", c24_2)
                self._commit(fx["root"], "update annual gitlink")
                checked = []
                original = meta_git._checkout_tree

                def record(repo, commit, path, log, **kw):
                    checked.append(Path(repo).name)
                    return original(repo, commit, path, log, **kw)

                with patch.object(meta_git, "_checkout_tree", side_effect=record):
                    second = meta_git.check_once(
                        cfg, log=lambda *_: None, base_root=str(fx["base_root"]),
                        official_root=str(fx["official"]), trigger_reload=False,
                        builtin_root=str(fx["builtin"]))
            self.assertTrue(second.get("ok"), second)
            self.assertIn("2024.git", checked)
            self.assertNotIn("2026.git", checked)
            self.assertNotIn("common.git", checked)
            lower = fx["official"] / "worktree"
            self.assertFalse((lower / fx["rel24"]).exists())
            self.assertEqual((lower / new_rel / "tvshow.nfo").read_text(), "new")

    def test_state_ahead_of_published_tree_repairs_year_checkout(self):
        """A state.json advanced without publishing must still materialize the year."""
        with tempfile.TemporaryDirectory() as td:
            fx = self._fixture(td)
            cfg = {"meta_sync": {"branch": "master"}}
            with patch.dict(os.environ, {"ANIFIN_BUILTIN_ROOT": str(fx["builtin"])}), \
                 self._settings_patch(fx):
                first = meta_git.check_once(
                    cfg, log=lambda *_: None, base_root=str(fx["base_root"]),
                    official_root=str(fx["official"]), trigger_reload=False,
                    builtin_root=str(fx["builtin"]))
                self.assertTrue(first.get("ok"), first)

                shutil.rmtree(fx["y2024"] / fx["rel24"])
                new_rel, new_dir = self._work_dir(fx["y2024"], 2024, "闵勇")
                (new_dir / "tvshow.nfo").write_text("<tv><title>MIGNON</title></tv>", encoding="utf-8")
                (new_dir / "Season 01/闵勇 - S01E01.nfo").write_text("第1集", encoding="utf-8")
                (fx["y2024"] / "catalog.json.gz").write_bytes(self._catalog([
                    {"title": "闵勇", "year": "2024", "path": new_rel}]))
                c24_2 = self._commit(fx["y2024"], "correct 2024 metadata")
                self._gitlink(fx["root"], "meta/2024", c24_2)
                r2 = self._commit(fx["root"], "advance 2024 gitlink")

                # Simulate state.json advancing while the worktree stayed on r1/c24_1.
                state_path = fx["official"] / "state.json"
                state = json.loads(state_path.read_text(encoding="utf-8"))
                state["active_commit"] = r2
                state["version"] = r2[:12]
                state["years"]["2024"]["meta_commit"] = c24_2
                state_path.write_text(json.dumps(state), encoding="utf-8")

                second = meta_git.check_once(
                    cfg, log=lambda *_: None, base_root=str(fx["base_root"]),
                    official_root=str(fx["official"]), trigger_reload=False,
                    builtin_root=str(fx["builtin"]))
                self.assertTrue(second.get("ok"), second)
                self.assertTrue(second.get("updated"), second)
                lower = fx["official"] / "worktree"
                self.assertEqual((lower / new_rel / "tvshow.nfo").read_text(),
                                 "<tv><title>MIGNON</title></tv>")
                self.assertEqual((lower / new_rel / "Season 01/闵勇 - S01E01.nfo").read_text(),
                                 "第1集")
                self.assertFalse((lower / fx["rel24"]).exists())
                catalog = json.loads(gzip.decompress((lower / "catalog.json.gz").read_bytes()))
                titles = {work["title"] for work in catalog["works"]}
                self.assertIn("闵勇", titles)
                self.assertNotIn("2024旧", titles)
                generation = json.loads(
                    (fx["official"] / "generation.json").read_text(encoding="utf-8"))
                self.assertEqual(generation["active_commit"], r2)
                self.assertEqual(generation["years"]["2024"], c24_2)

                third = meta_git.check_once(
                    cfg, log=lambda *_: None, base_root=str(fx["base_root"]),
                    official_root=str(fx["official"]), trigger_reload=False,
                    builtin_root=str(fx["builtin"]))
                self.assertTrue(third.get("up_to_date"), third)

    def test_legacy_worktree_with_advanced_state_repairs_missing_and_stale_files(self):
        """Legacy lower with no generation manifest must converge to state commits."""
        with tempfile.TemporaryDirectory() as td:
            fx = self._fixture(td)
            cfg = {"meta_sync": {"branch": "master"}}
            with patch.dict(os.environ, {"ANIFIN_BUILTIN_ROOT": str(fx["builtin"])}), \
                 self._settings_patch(fx):
                first = meta_git.check_once(
                    cfg, log=lambda *_: None, base_root=str(fx["base_root"]),
                    official_root=str(fx["official"]), trigger_reload=False,
                    builtin_root=str(fx["builtin"]))
                self.assertTrue(first.get("ok"), first)

                shutil.rmtree(fx["y2024"] / fx["rel24"])
                new_rel, new_dir = self._work_dir(fx["y2024"], 2024, "闵勇")
                (new_dir / "tvshow.nfo").write_text("<tv><title>MIGNON</title></tv>", encoding="utf-8")
                (new_dir / "Season 01/闵勇 - S01E01.nfo").write_text("第1集", encoding="utf-8")
                (fx["y2024"] / "catalog.json.gz").write_bytes(self._catalog([
                    {"title": "闵勇", "year": "2024", "path": new_rel}]))
                c24_2 = self._commit(fx["y2024"], "fix 2024 metadata")
                self._gitlink(fx["root"], "meta/2024", c24_2)
                (fx["root"] / "platforms.json").write_text('{"v":2}', encoding="utf-8")
                r2 = self._commit(fx["root"], "advance 2024 gitlink")

                # The deployed lower has old files and no generation manifest,
                # while state.json already claims the new commits.
                (fx["official"] / "generation.json").unlink()
                state_path = fx["official"] / "state.json"
                state = json.loads(state_path.read_text(encoding="utf-8"))
                state["active_commit"] = r2
                state["version"] = r2[:12]
                state["years"]["2024"]["meta_commit"] = c24_2
                state_path.write_text(json.dumps(state), encoding="utf-8")

                second = meta_git.check_once(
                    cfg, log=lambda *_: None, base_root=str(fx["base_root"]),
                    official_root=str(fx["official"]), trigger_reload=False,
                    builtin_root=str(fx["builtin"]))
                self.assertTrue(second.get("ok"), second)
                self.assertTrue(second.get("updated"), second)
                lower = fx["official"] / "worktree"
                self.assertFalse((lower / fx["rel24"]).exists())
                self.assertEqual((lower / "platforms.json").read_text(), '{"v":2}')
                self.assertEqual((lower / new_rel / "tvshow.nfo").read_text(),
                                 "<tv><title>MIGNON</title></tv>")
                self.assertEqual((lower / new_rel / "Season 01/闵勇 - S01E01.nfo").read_text(),
                                 "第1集")
                catalog = json.loads(gzip.decompress((lower / "catalog.json.gz").read_bytes()))
                self.assertIn("闵勇", {work["title"] for work in catalog["works"]})
                self.assertNotIn("2024旧", {work["title"] for work in catalog["works"]})
                third = meta_git.check_once(
                    cfg, log=lambda *_: None, base_root=str(fx["base_root"]),
                    official_root=str(fx["official"]), trigger_reload=False,
                    builtin_root=str(fx["builtin"]))
                self.assertTrue(third.get("up_to_date"), third)

    def test_unreusable_worktree_publishes_full_tree(self):
        """A generation manifest must not skip unchanged files when the old tree cannot be reused."""
        with tempfile.TemporaryDirectory() as td:
            fx = self._fixture(td)
            cfg = {"meta_sync": {"branch": "master"}}
            with patch.dict(os.environ, {"ANIFIN_BUILTIN_ROOT": str(fx["builtin"])}), \
                 self._settings_patch(fx):
                first = meta_git.check_once(
                    cfg, log=lambda *_: None, base_root=str(fx["base_root"]),
                    official_root=str(fx["official"]), trigger_reload=False,
                    builtin_root=str(fx["builtin"]))
                self.assertTrue(first.get("ok"), first)
                (fx["official"] / "worktree").unlink()
                (fx["official"] / "state.json").unlink()
                empty_builtin = Path(td) / "empty-builtin"
                empty_builtin.mkdir()
                second = meta_git.check_once(
                    cfg, log=lambda *_: None, base_root=str(fx["base_root"]),
                    official_root=str(fx["official"]), trigger_reload=False,
                    builtin_root=str(empty_builtin))
                self.assertTrue(second.get("ok"), second)
                lower = fx["official"] / "worktree"
                self.assertTrue((lower / "platforms.json").is_file())
                self.assertTrue((lower / fx["rel24"] / "tvshow.nfo").is_file())
                self.assertTrue((lower / fx["rel26"] / "tvshow.nfo").is_file())
                generation = json.loads(
                    (fx["official"] / "generation.json").read_text(encoding="utf-8"))
                self.assertEqual(generation["years"]["2024"], fx["c24_1"])
                self.assertEqual(generation["years"]["2026"], fx["c26_1"])

    def test_legacy_repair_keeps_year_whose_commit_is_missing(self):
        """Pruning must not delete files of a year whose target commit is unavailable."""
        with tempfile.TemporaryDirectory() as td:
            fx = self._fixture(td)
            cfg = {"meta_sync": {"branch": "master"}}
            with patch.dict(os.environ, {"ANIFIN_BUILTIN_ROOT": str(fx["builtin"])}), \
                 self._settings_patch(fx):
                first = meta_git.check_once(
                    cfg, log=lambda *_: None, base_root=str(fx["base_root"]),
                    official_root=str(fx["official"]), trigger_reload=False,
                    builtin_root=str(fx["builtin"]))
                self.assertTrue(first.get("ok"), first)
                (fx["official"] / "generation.json").unlink()
                state = json.loads((fx["official"] / "state.json").read_text(encoding="utf-8"))
                year_entries = {
                    "2024": {"meta_commit": "9" * 40},
                    "2026": dict(state["years"]["2026"]),
                    "common": dict(state["years"]["common"]),
                }
                meta_git._publish_generation(
                    fx["official"], fx["official"] / "repos/root.git", fx["r1"], state,
                    lambda *_: None, trigger_reload=False, builtin_root=str(fx["builtin"]),
                    year_entries=year_entries)
                lower = fx["official"] / "worktree"
                self.assertEqual((lower / fx["rel24"] / "tvshow.nfo").read_text(),
                                 "<tvshow><title>旧</title></tvshow>")
                generation = json.loads(
                    (fx["official"] / "generation.json").read_text(encoding="utf-8"))
                self.assertNotIn("2024", generation["years"])

                shutil.rmtree(fx["y2024"] / fx["rel24"])
                new_rel, new_dir = self._work_dir(fx["y2024"], 2024, "闵勇")
                (new_dir / "tvshow.nfo").write_text("<tv><title>MIGNON</title></tv>", encoding="utf-8")
                (fx["y2024"] / "catalog.json.gz").write_bytes(self._catalog([
                    {"title": "闵勇", "year": "2024", "path": new_rel}]))
                c24_2 = self._commit(fx["y2024"], "recover 2024 metadata")
                self._gitlink(fx["root"], "meta/2024", c24_2)
                self._commit(fx["root"], "advance 2024 gitlink")
                state_path = fx["official"] / "state.json"
                state = json.loads(state_path.read_text(encoding="utf-8"))
                state["years"]["2024"]["meta_commit"] = c24_2
                state_path.write_text(json.dumps(state), encoding="utf-8")
                recovered = meta_git.check_once(
                    cfg, log=lambda *_: None, base_root=str(fx["base_root"]),
                    official_root=str(fx["official"]), trigger_reload=False,
                    builtin_root=str(fx["builtin"]))
                self.assertTrue(recovered.get("ok"), recovered)
                lower = fx["official"] / "worktree"
                self.assertFalse((lower / fx["rel24"]).exists())
                self.assertEqual((lower / new_rel / "tvshow.nfo").read_text(),
                                 "<tv><title>MIGNON</title></tv>")
                generation = json.loads(
                    (fx["official"] / "generation.json").read_text(encoding="utf-8"))
                self.assertEqual(generation["years"]["2024"], c24_2)

    def test_untrusted_generation_manifest_repairs_stale_content(self):
        """A generation written without the current schema must be re-verified."""
        with tempfile.TemporaryDirectory() as td:
            fx = self._fixture(td)
            cfg = {"meta_sync": {"branch": "master"}}
            with patch.dict(os.environ, {"ANIFIN_BUILTIN_ROOT": str(fx["builtin"])}), \
                 self._settings_patch(fx):
                first = meta_git.check_once(
                    cfg, log=lambda *_: None, base_root=str(fx["base_root"]),
                    official_root=str(fx["official"]), trigger_reload=False,
                    builtin_root=str(fx["builtin"]))
                self.assertTrue(first.get("ok"), first)
                gen_path = fx["official"] / "generation.json"
                generation = json.loads(gen_path.read_text(encoding="utf-8"))
                generation.pop("schema", None)
                gen_path.write_text(json.dumps(generation), encoding="utf-8")
                lower = fx["official"] / "worktree"
                (lower / fx["rel24"] / "tvshow.nfo").write_text("stale", encoding="utf-8")

                second = meta_git.check_once(
                    cfg, log=lambda *_: None, base_root=str(fx["base_root"]),
                    official_root=str(fx["official"]), trigger_reload=False,
                    builtin_root=str(fx["builtin"]))
                self.assertTrue(second.get("ok"), second)
                self.assertTrue(second.get("updated"), second)
                self.assertEqual((lower / fx["rel24"] / "tvshow.nfo").read_text(),
                                 "<tvshow><title>旧</title></tvshow>")
                generation = json.loads(gen_path.read_text(encoding="utf-8"))
                self.assertEqual(generation.get("schema"), meta_git.GENERATION_SCHEMA)
                third = meta_git.check_once(
                    cfg, log=lambda *_: None, base_root=str(fx["base_root"]),
                    official_root=str(fx["official"]), trigger_reload=False,
                    builtin_root=str(fx["builtin"]))
                self.assertTrue(third.get("up_to_date"), third)

    def test_prune_keeps_known_symlink_prefix_and_removes_stale(self):
        with tempfile.TemporaryDirectory() as td:
            final = Path(td)
            (final / "动漫/2023年-夏季番/别名").mkdir(parents=True)
            (final / "动漫/2023年-夏季番/旧作").mkdir(parents=True)
            (final / "动漫/2023年-夏季番/旧作/tvshow.nfo").write_text("old", encoding="utf-8")
            (final / "动漫/别名").symlink_to("2023年-夏季番/别名")
            known = {"动漫/2023年-夏季番/别名", "动漫/别名"}
            meta_git._prune_stale_year_paths(final, known, lambda *_: None)
            self.assertTrue((final / "动漫/别名").is_symlink())
            self.assertFalse((final / "动漫/2023年-夏季番/旧作").exists())

    def test_year_repo_spec_preserves_custom_repo_and_mirror(self):
        self.assertEqual(meta_git._year_repo_spec("zccrs/anifin-meta", "anifin-meta-2024"),
                         "zccrs/anifin-meta-2024")
        self.assertEqual(meta_git._year_repo_spec("https://github.com/fork/anifin-meta.git",
                                                  "anifin-meta-2024"),
                         "https://github.com/fork/anifin-meta-2024.git")
        self.assertEqual(meta_git._year_repo_spec("git@github.com:fork/anifin-meta.git",
                                                  "anifin-meta-2024"),
                         "git@github.com:fork/anifin-meta-2024.git")
        self.assertEqual(meta_git._year_repo_spec("/tmp/x/anifin-meta", "anifin-meta-2024"),
                         "/tmp/x/anifin-meta-2024")
        self.assertEqual(meta_git._year_repo_spec("file:///tmp/x/anifin-meta", "anifin-meta-2024"),
                         "file:///tmp/x/anifin-meta-2024")
        self.assertEqual(meta_git._year_repo_spec("https://git.example.com/team/meta.git",
                                                  "anifin-meta-2024"),
                         "https://git.example.com/team/anifin-meta-2024.git")
        self.assertEqual(meta_git._year_repo_spec("zccrs/anifin-meta", "some/fork-meta"),
                         "some/fork-meta")
        urls = meta_git.repo_urls(
            meta_git._year_repo_spec("https://github.com/fork/anifin-meta.git", "anifin-meta-2024"),
            "tok", primary="ghproxy", mirror_url="")
        self.assertEqual(urls[0][2], "https://gh-proxy.com/https://github.com/fork/anifin-meta-2024.git")
        self.assertEqual(urls[1][2], "https://x-access-token:tok@github.com/fork/anifin-meta-2024.git")
