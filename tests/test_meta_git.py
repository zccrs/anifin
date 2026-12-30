import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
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
    def test_deleted_last_files_whiteout_empty_work_directory_only(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "empty.git"
            subprocess.run(["git", "init", "--bare", str(repo)], check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            work = "动漫/2023年-夏季番/百姓贵族 第二季 (2023)"
            other = "动漫/2023年-夏季番/其他作品 (2023)"
            paths = [work + "/tvshow.nfo", work + "/Season 01/episode.nfo"]
            entries = {
                other + "/tvshow.nfo": ("100644", "blob", "0" * 40),
                other + "/Season 01/episode.nfo": ("100644", "blob", "1" * 40),
            }
            whiteouts = []
            def record_whiteout(path, _log):
                whiteouts.append(Path(path).relative_to(root / "upper").as_posix())
                return True

            with patch.object(meta_git, "_make_whiteout", side_effect=record_whiteout):
                written, failed = meta_git._materialize_changes(
                    repo, [("D", path) for path in paths], entries,
                    root / "upper", lambda *_: None, prefetch=False)

            self.assertEqual((written, failed), (0, 0))
            self.assertEqual(whiteouts[-1], work)
            self.assertEqual(whiteouts[:2], paths)

    def test_startup_prunes_only_directories_made_of_whiteouts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "current"
            stale = root / "动漫/2023年-夏季番/百姓贵族 第二季 (2023)"
            (stale / "Season 01").mkdir(parents=True)
            (stale / "tvshow.nfo").touch()
            (stale / "Season 01/episode.nfo").touch()
            kept = root / "动漫/2023年-夏季番/其他作品 (2023)"
            kept.mkdir(parents=True)
            (kept / "tvshow.nfo").write_text("visible", encoding="utf-8")
            whiteouts = {stale / "tvshow.nfo", stale / "Season 01/episode.nfo"}
            made = []

            def fake_whiteout(path, _log):
                path = Path(path)
                made.append(path)
                path.write_text("whiteout", encoding="utf-8")
                whiteouts.add(path)
                return True

            def fake_is_whiteout(path):
                path = Path(path)
                return path in whiteouts or (path.is_file() and
                                             path.read_text(encoding="utf-8") == "whiteout")

            with patch.object(meta_git, "_is_whiteout", side_effect=fake_is_whiteout), \
                    patch.object(meta_git, "_make_whiteout", side_effect=fake_whiteout):
                count = meta_git._prune_whiteout_only_dirs(root, lambda *_: None)

            self.assertEqual(count, 2)
            self.assertIn(stale, made)
            self.assertTrue(fake_is_whiteout(stale))
            self.assertTrue((kept / "tvshow.nfo").is_file())

    def test_repairs_only_demon_slayer_whiteouts_with_builtin_counterparts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rel = Path("动漫/2024年-春季番/鬼灭之刃 柱训练篇 (2024)/Season 01")
            swordsmith = Path("动漫/2023年-春季番/鬼灭之刃 刀匠村篇 (2023)/Season 01")
            official = root / "official"
            current = official / "current"
            current.mkdir(parents=True)
            builtin = root / "builtin"
            (builtin / rel).mkdir(parents=True)
            (builtin / swordsmith).mkdir(parents=True)
            (builtin / rel / "鬼灭之刃 柱训练篇 - S01E07.strm").write_text("stream")
            (builtin / swordsmith / "鬼灭之刃 刀匠村篇 - S01E07.strm").write_text("stream")
            stale = current / rel / "鬼灭之刃 柱训练篇 - S01E07.strm"
            other = current / rel / "鬼灭之刃 柱训练篇 - S05E07.strm"
            stale.parent.mkdir(parents=True)
            stale.touch()
            other.touch()
            swordsmith_stale = current / swordsmith / "鬼灭之刃 刀匠村篇 - S01E07.strm"
            swordsmith_stale.parent.mkdir(parents=True)
            swordsmith_stale.touch()
            real_lstat = Path.lstat
            def fake_lstat(path):
                if path in (stale, other, swordsmith_stale):
                    return SimpleNamespace(st_mode=0o20000, st_rdev=os.makedev(0, 0))
                return real_lstat(path)

            with patch.object(Path, "lstat", fake_lstat):
                repaired = meta_git._repair_demon_slayer_whiteouts(
                    official, builtin, lambda *_: None)

            self.assertEqual(repaired, 2)
            self.assertFalse(stale.exists())
            self.assertFalse(swordsmith_stale.exists())
            self.assertTrue(other.exists())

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
        commit = "a" * 40
        with tempfile.TemporaryDirectory() as td:
            base_root = Path(td) / "meta_git"
            (base_root / "base.git").mkdir(parents=True)
            (base_root / "BASE_COMMIT").write_text(commit, encoding="utf-8")
            official = Path(td) / "official"
            with patch.object(meta_git, "BASE_ROOT", str(base_root)), \
                 patch.object(meta_git, "OFFICIAL_ROOT", str(official)), \
                 patch.object(meta_git, "_seed_state_from_base_submodules"):
                status = meta_git.status({"meta_sync": {}})
                self.assertTrue(status["has_git_base"])
                self.assertEqual(meta_git.base_commit(), commit)
                result = meta_git.ensure_image_base(base_root=str(base_root),
                                                    official_root=str(official))
                self.assertTrue(result["ok"], result)
                self.assertTrue(result["reset"])
                self.assertEqual(result["base_commit"], commit)
                self.assertTrue((official / "repo.git").is_dir())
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

    def test_single_commit_delta_sync(self):
        with tempfile.TemporaryDirectory() as td:
            remote = self._remote(td)
            base_root = Path(td) / "meta_git"
            base_root.mkdir()
            base_sha = git(remote, "rev-parse", "HEAD").strip()
            subprocess.run(["git", "clone", "--filter=blob:none", "--bare", "--depth=1",
                            f"file://{remote}", str(base_root / "base.git")],
                           check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            (base_root / "BASE_COMMIT").write_text(base_sha, encoding="utf-8")
            official = Path(td) / "meta-official"
            cfg = {"meta_sync": {"mode": "git", "repo": f"file://{remote}", "branch": "master",
                                 "priority": "local"}}
            # 首次：基座 commit 即目标 -> up_to_date
            real_settings = meta_git.settings
            with patch.object(meta_git, "settings", side_effect=lambda c: {
                    **real_settings(c), "repo": f"file://{remote}"}):
                r = meta_git.check_once(cfg, log=lambda *_: None, base_root=str(base_root),
                                        official_root=str(official), trigger_reload=False)
            self.assertTrue(r.get("ok"), r)
            self.assertTrue(r.get("up_to_date"), r)

            # 第二个 commit：修改、增加、删除文件
            w = remote / "动漫/2026年-秋季番/测试番 (2026)"
            (w / "tvshow.nfo").write_text("v2", encoding="utf-8")
            (w / "Season 01/测试番 - S01E03.nfo").write_text("ep3", encoding="utf-8")
            (w / "Season 01/测试番 - S01E02.nfo").unlink()
            git(remote, "add", "-A")
            git(remote, "commit", "-qm", "update")
            target = git(remote, "rev-parse", "HEAD").strip()

            with patch.object(meta_git, "_make_whiteout", return_value=True) as wo:
                real_settings = meta_git.settings
                with patch.object(meta_git, "settings", side_effect=lambda c: {
                        **real_settings(c), "repo": f"file://{remote}"}):
                    r = meta_git.check_once(cfg, log=lambda *_: None, base_root=str(base_root),
                                            official_root=str(official), trigger_reload=False)
            self.assertTrue(r.get("ok"), r)
            self.assertTrue(r.get("updated"), r)
            self.assertEqual(r.get("version"), target[:12])
            self.assertEqual(r.get("files"), 2)
            wo.assert_called_once()
            ver = official / "versions" / target[:16]
            self.assertEqual((ver / "动漫/2026年-秋季番/测试番 (2026)/tvshow.nfo").read_text(), "v2")
            self.assertEqual((ver / "动漫/2026年-秋季番/测试番 (2026)/Season 01/测试番 - S01E03.nfo").read_text(), "ep3")
            # 未变化文件不应复制进增量层
            self.assertFalse((ver / "动漫/2026年-秋季番/测试番 (2026)/Season 01/测试番 - S01E01.nfo").exists())
            self.assertEqual(os.path.realpath(official / "current"), os.path.realpath(ver))

    def test_sync_drops_fetched_history_and_repo_size_stays_bounded(self):
        with tempfile.TemporaryDirectory() as td:
            remote = self._remote(td)
            base_root = Path(td) / "meta_git"
            base_root.mkdir()
            base_sha = git(remote, "rev-parse", "HEAD").strip()
            subprocess.run(["git", "clone", "--filter=blob:none", "--bare", "--depth=1",
                            f"file://{remote}", str(base_root / "base.git")],
                           check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            (base_root / "BASE_COMMIT").write_text(base_sha, encoding="utf-8")
            official = Path(td) / "meta-official"
            cfg = {"meta_sync": {"mode": "git", "repo": f"file://{remote}", "branch": "master",
                                 "priority": "local"}}
            real_settings = meta_git.settings

            def sync():
                with patch.object(meta_git, "settings", side_effect=lambda c: {
                        **real_settings(c), "repo": f"file://{remote}"}):
                    return meta_git.check_once(cfg, log=lambda *_: None, base_root=str(base_root),
                                               official_root=str(official), trigger_reload=False)

            r = sync()
            self.assertTrue(r.get("ok"), r)
            base_size = meta_git._dir_size(base_root / "base.git")
            repo = official / "repo.git"
            w = remote / "动漫/2026年-秋季番/测试番 (2026)"
            for i in range(4):
                (w / "tvshow.nfo").write_text(f"v{i + 2}", encoding="utf-8")
                git(remote, "add", "-A")
                git(remote, "commit", "-qm", f"update {i}")
                target = git(remote, "rev-parse", "HEAD").strip()
                r = sync()
                self.assertTrue(r.get("ok"), r)
                self.assertTrue(r.get("updated"), r)
                self.assertFalse((repo / "FETCH_HEAD").exists())
                probe = subprocess.run(["git", "--git-dir", str(repo), "cat-file", "-e", target],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
                self.assertNotEqual(probe.returncode, 0, "fetched commit must be pruned")
                self.assertEqual(meta_git._dir_size(repo), base_size)
                self.assertGreater(r.get("cleaned", {}).get("git_freed_bytes", 0), 0)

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
            self.assertEqual([n for n, _ in src], ["official", "base"])
            src = supervisor._layer_sources(base, local, official, "official")
            self.assertEqual([n for n, _ in src], ["official", "base"])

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
        return {
            "root": root, "y2024": y2024, "y2026": y2026, "common": common,
            "base_root": base_root, "builtin": builtin,
            "official": Path(td) / "official", "rel24": rel24, "rel26": rel26,
            "c24_1": c24_1, "c26_1": c26_1, "cc_1": cc_1, "r1": r1,
        }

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

    def test_image_suffix_skip_list(self):
        for suffix in (".webp", ".jpg", ".jpeg", ".png", ".avif", ".WEBP", ".JPG"):
            self.assertTrue(meta_git._year_split_skip("动漫/2024年-冬季番/a/poster" + suffix), suffix)
        self.assertFalse(meta_git._year_split_skip("动漫/2024年-冬季番/a/poster.webp.anifin-stat"))
        self.assertFalse(meta_git._year_split_skip("动漫/2024年-冬季番/a/tvshow.nfo"))
        self.assertFalse(meta_git._year_split_skip("动漫/2024年-冬季番/a/ep.sources.json"))

    def test_split_sync_only_changed_years_and_keeps_previous_delta(self):
        with tempfile.TemporaryDirectory() as td:
            fx = self._fixture(td)
            cfg = {"meta_sync": {"mode": "git", "repo": f"file://{fx['root']}",
                                 "branch": "master", "priority": "local"}}
            log = lambda *_: None
            # 首次：基座 commit 即目标，从年度仓库读取 media submodule 配对。
            with patch.dict(os.environ, {"ANIFIN_BUILTIN_ROOT": str(fx["builtin"])}), \
                 self._settings_patch(fx):
                r = meta_git.check_once(cfg, log=log, base_root=str(fx["base_root"]),
                                        official_root=str(fx["official"]),
                                        trigger_reload=False, builtin_root=str(fx["builtin"]))
            self.assertTrue(r.get("ok"), r)
            self.assertTrue(r.get("up_to_date"), r)
            state = json.loads((fx["official"] / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["years"]["2024"]["meta_commit"], fx["c24_1"])
            self.assertEqual(state["years"]["2024"]["media_commit"], self.M24_1)
            self.assertEqual(state["years"]["2026"]["meta_commit"], fx["c26_1"])
            self.assertEqual(state["years"]["2026"]["media_commit"], self.M26_1)
            self.assertEqual(state["years"]["common"]["meta_commit"], fx["cc_1"])
            self.assertEqual(state["years"]["common"]["media_commit"], self.MC_1)

            # 只更新 2024：改文本、加集、删集、改 sidecar，并夹带图片二进制（应跳过）。
            rel24, w24 = fx["rel24"], fx["y2024"] / fx["rel24"]
            (w24 / "tvshow.nfo").write_text("<tvshow><title>新</title></tvshow>", encoding="utf-8")
            (w24 / "Season 01/作品 - S01E03.nfo").write_text("ep3", encoding="utf-8")
            (w24 / "Season 01/作品 - S01E02.nfo").unlink()
            (w24 / "poster.webp").write_bytes(b"NEW-IMAGE-BINARY")
            (w24 / "fanart.jpg").write_bytes(b"FANART-IMAGE")
            self._sidecar(w24 / "poster.webp.anifin-stat", rel24 + "/poster.webp", b"NEW-SIDECAR-DATA")
            (fx["y2024"] / "catalog.json.gz").write_bytes(self._catalog([
                {"title": "2024新", "year": "2024", "path": rel24}]))
            self._gitlink(fx["y2024"], "media", self.M24_2)
            c24_2 = self._commit(fx["y2024"], "2024 update")
            (fx["root"] / "platforms.json").write_text('{"v":2}', encoding="utf-8")
            self._gitlink(fx["root"], "meta/2024", c24_2)
            r2 = self._commit(fx["root"], "root update 2024")

            with patch.object(meta_git, "_make_whiteout", return_value=True), \
                 self._settings_patch(fx):
                r = meta_git.check_once(cfg, log=log, base_root=str(fx["base_root"]),
                                        official_root=str(fx["official"]),
                                        trigger_reload=False, builtin_root=str(fx["builtin"]))
            self.assertTrue(r.get("ok"), r)
            self.assertTrue(r.get("updated"), r)
            self.assertEqual(r.get("layout"), "split")
            self.assertEqual(r.get("years_synced"), ["2024"])
            self.assertEqual(set(r.get("year_sources") or {}), {"2024"})
            self.assertEqual(r.get("version"), r2[:12])
            self.assertTrue((fx["official"] / "repos/2024.git").exists())
            cur = fx["official"] / "current"
            self.assertIn("新", (cur / rel24 / "tvshow.nfo").read_text(encoding="utf-8"))
            self.assertEqual((cur / rel24 / "Season 01/作品 - S01E03.nfo").read_text(), "ep3")
            self.assertTrue((cur / (rel24 + "/poster.webp.anifin-stat")).is_file())
            self.assertFalse((cur / rel24 / "poster.webp").exists())
            self.assertFalse((cur / rel24 / "fanart.jpg").exists())
            self.assertEqual((cur / "platforms.json").read_text(), '{"v":2}')
            cat = json.loads(gzip.decompress((cur / "catalog.json.gz").read_bytes()))
            titles = [w["title"] for w in cat["works"]]
            self.assertIn("2024新", titles)
            self.assertIn("2026旧", titles)
            self.assertNotIn("2024旧", titles)
            state = json.loads((fx["official"] / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["active_commit"], r2)
            self.assertEqual(state["years"]["2024"]["meta_commit"], c24_2)
            self.assertEqual(state["years"]["2024"]["media_commit"], self.M24_2)
            self.assertEqual(state["years"]["2026"]["meta_commit"], fx["c26_1"])
            self.assertEqual(state["years"]["2026"]["media_commit"], self.M26_1)

            # 只更新 2026，并删掉 2024 远端仓库：应基于上一官方层增量，无需再拉 2024。
            w26 = fx["y2026"] / fx["rel26"]
            (w26 / "tvshow.nfo").write_text("<tvshow><title>2026新</title></tvshow>", encoding="utf-8")
            (w26 / "poster.avif").write_bytes(b"AVIF-IMAGE")
            (fx["y2026"] / "catalog.json.gz").write_bytes(self._catalog([
                {"title": "2026新", "year": "2026", "path": fx["rel26"]}]))
            self._gitlink(fx["y2026"], "media", self.M26_2)
            c26_2 = self._commit(fx["y2026"], "2026 update")
            self._gitlink(fx["root"], "meta/2026", c26_2)
            r3 = self._commit(fx["root"], "root update 2026")
            shutil.rmtree(fx["y2024"])

            with self._settings_patch(fx):
                r = meta_git.check_once(cfg, log=log, base_root=str(fx["base_root"]),
                                        official_root=str(fx["official"]),
                                        trigger_reload=False, builtin_root=str(fx["builtin"]))
            self.assertTrue(r.get("ok"), r)
            self.assertTrue(r.get("updated"), r)
            self.assertEqual(r.get("years_synced"), ["2026"])
            self.assertEqual(r.get("version"), r3[:12])
            cur = fx["official"] / "current"
            # 2024 增量从上一官方层保留，未重新拉取。
            self.assertIn("新", (cur / rel24 / "tvshow.nfo").read_text(encoding="utf-8"))
            self.assertTrue((cur / (rel24 + "/poster.webp.anifin-stat")).is_file())
            self.assertIn("2026新", (cur / fx["rel26"] / "tvshow.nfo").read_text(encoding="utf-8"))
            self.assertFalse((cur / fx["rel26"] / "poster.avif").exists())
            cat = json.loads(gzip.decompress((cur / "catalog.json.gz").read_bytes()))
            titles = [w["title"] for w in cat["works"]]
            self.assertIn("2024新", titles)
            self.assertIn("2026新", titles)
            self.assertNotIn("2026旧", titles)
            state = json.loads((fx["official"] / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["years"]["2024"]["meta_commit"], c24_2)
            self.assertEqual(state["years"]["2026"]["meta_commit"], c26_2)
            self.assertEqual(state["years"]["2024"]["media_commit"], self.M24_2)
            self.assertEqual(state["years"]["2026"]["media_commit"], self.M26_2)

    def test_split_sync_reads_root_gitlinks_and_media_submodule_without_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = self._init(base / "anifin-meta")
            y2024 = self._init(base / "anifin-meta-2024")
            y2026 = self._init(base / "anifin-meta-2026")
            common = self._init(base / "anifin-meta-common")

            rel24, w24 = self._work_dir(y2024, 2024, "作品")
            (w24 / "tvshow.nfo").write_text("<tvshow>2024旧</tvshow>", encoding="utf-8")
            (y2024 / "catalog.json.gz").write_bytes(self._catalog([
                {"title": "2024旧", "year": "2024", "path": rel24}]))
            c24_1 = self._commit(y2024, "2024 base")

            rel26, w26 = self._work_dir(y2026, 2026, "作品")
            (w26 / "tvshow.nfo").write_text("<tvshow>2026旧</tvshow>", encoding="utf-8")
            (y2026 / "catalog.json.gz").write_bytes(self._catalog([
                {"title": "2026旧", "year": "2026", "path": rel26}]))
            self._media_submodule(y2026, "2026", self.M26_1)
            c26_1 = self._commit(y2026, "2026 base")

            (common / "cast").mkdir()
            (common / "cast/a.webp.anifin-stat").write_text("{}", encoding="utf-8")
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
            r1 = self._commit(root, "root base without manifest")
            self.assertFalse((root / "manifest.json").exists())

            base_root = base / "meta_git"
            base_root.mkdir()
            subprocess.run(["git", "clone", "--filter=blob:none", "--bare", "--depth=1",
                            f"file://{root}", str(base_root / "base.git")],
                           check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            (base_root / "BASE_COMMIT").write_text(r1, encoding="utf-8")

            builtin = base / "builtin"
            builtin.mkdir()
            (builtin / "catalog.json.gz").write_bytes(self._catalog([
                {"title": "2024旧", "year": "2024", "path": rel24},
                {"title": "2026旧", "year": "2026", "path": rel26},
            ]))

            (w24 / "tvshow.nfo").write_text("<tvshow>2024新</tvshow>", encoding="utf-8")
            (y2024 / "catalog.json.gz").write_bytes(self._catalog([
                {"title": "2024新", "year": "2024", "path": rel24}]))
            media_sha = "e" * 40
            (y2024 / ".gitmodules").write_text(
                '[submodule "media"]\n\tpath = media\n'
                '\turl = ../anifin-media-2024.git\n\tupdate = none\n', encoding="utf-8")
            self._gitlink(y2024, "media", media_sha)
            c24_2 = self._commit(y2024, "2024 media submodule update")
            self._gitlink(root, "meta/2024", c24_2)
            r2 = self._commit(root, "root update without manifest")

            cfg = {"meta_sync": {"mode": "git", "repo": f"file://{root}",
                                 "branch": "master", "priority": "local"}}
            log = lambda *_: None
            real_settings = meta_git.settings

            def fake_settings(cfg_):
                out = real_settings(cfg_)
                out.update({"repo": f"file://{root}", "token": "",
                            "mirror": "github", "mirror_url": ""})
                return out

            with patch.dict(os.environ, {"ANIFIN_BUILTIN_ROOT": str(builtin)}), \
                 patch.object(meta_git, "settings", side_effect=fake_settings), \
                 patch.object(meta_git, "_make_whiteout", return_value=True):
                r = meta_git.check_once(cfg, log=log, base_root=str(base_root),
                                        official_root=str(base / "official"),
                                        trigger_reload=False, builtin_root=str(builtin))
            self.assertTrue(r.get("ok"), r)
            self.assertTrue(r.get("updated"), r)
            self.assertEqual(r.get("layout"), "split")
            self.assertEqual(r.get("years_synced"), ["2024"])
            self.assertEqual(r.get("version"), r2[:12])
            self.assertTrue((base / "official/repos/2024.git").exists())
            self.assertTrue((base / "official/repos/2026.git").exists())
            self.assertTrue((base / "official/repos/common.git").exists())
            cur = base / "official/current"
            self.assertIn("2024新", (cur / rel24 / "tvshow.nfo").read_text(encoding="utf-8"))
            state = json.loads((base / "official/state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["years"]["2024"]["meta_commit"], c24_2)
            self.assertEqual(state["years"]["2024"]["media_commit"], media_sha)
            self.assertEqual(state["years"]["2024"]["media_repo"], "anifin-media-2024")
            self.assertEqual(state["years"]["2026"]["meta_commit"], c26_1)
            self.assertEqual(state["years"]["2026"]["media_commit"], self.M26_1)
            self.assertEqual(state["years"]["common"]["media_commit"], self.MC_1)

    def test_split_sync_failure_keeps_previous_state(self):
        with tempfile.TemporaryDirectory() as td:
            fx = self._fixture(td)
            cfg = {"meta_sync": {"mode": "git", "repo": f"file://{fx['root']}",
                                 "branch": "master", "priority": "local"}}
            log = lambda *_: None
            with self._settings_patch(fx):
                meta_git.check_once(cfg, log=log, base_root=str(fx["base_root"]),
                                    official_root=str(fx["official"]),
                                    trigger_reload=False, builtin_root=str(fx["builtin"]))
            # 2026 指向不存在的 commit，远端仓库又缺失 -> 同步失败且状态不推进。
            before = json.loads((fx["official"] / "state.json").read_text(encoding="utf-8"))
            self._gitlink(fx["root"], "meta/2026", "f" * 40)
            self._commit(fx["root"], "root broken")
            shutil.rmtree(fx["y2026"])
            with self._settings_patch(fx):
                r = meta_git.check_once(cfg, log=log, base_root=str(fx["base_root"]),
                                        official_root=str(fx["official"]),
                                        trigger_reload=False, builtin_root=str(fx["builtin"]))
            self.assertFalse(r.get("ok"), r)
            after = json.loads((fx["official"] / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(after["active_commit"], before["active_commit"])
            self.assertEqual(after["years"], before["years"])


if __name__ == "__main__":
    unittest.main()
