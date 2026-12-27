import os
import subprocess
import sys
import tempfile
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
    def test_config_load_drops_legacy_repository_and_mirror_options(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text('{"meta_sync":{"repo":"https://custom.example/meta.git",'
                                '"token":"secret","mirror":"custom",'
                                '"mirror_url":"https://mirror.example/"}}', encoding="utf-8")
            with patch.object(C, "CFG_PATH", str(cfg_path)):
                ms = C.load()["meta_sync"]
            for key in ("repo", "token", "mirror", "mirror_url"):
                self.assertNotIn(key, ms)

    def test_settings_ignore_legacy_repository_and_mirror_options(self):
        s = meta_git.settings({"meta_sync": {
            "repo": "https://custom.example/meta.git", "token": "secret",
            "mirror": "custom", "mirror_url": "https://mirror.example/{url}",
            "enabled": False, "interval_minutes": 45, "priority": "official",
        }})
        self.assertEqual(s["repo"], "zccrs/anifin-meta")
        self.assertNotIn("token", s)
        self.assertNotIn("mirror", s)
        self.assertNotIn("mirror_url", s)
        self.assertFalse(s["enabled"])
        self.assertEqual(s["interval_minutes"], 45)
        self.assertEqual(s["priority"], "official")
        status = meta_git.status({"meta_sync": {"repo": "https://custom.example/meta.git",
                                                  "mirror_url": "https://mirror.example/"}})
        self.assertNotIn("repo", status["settings"])
        self.assertNotIn("mirror_url", status)
        self.assertNotIn("mirrors", status)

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


class FourLayerTests(unittest.TestCase):
    def test_layer_priority_order(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "base"; base.mkdir()
            local = Path(td) / "local"; local.mkdir()
            official = Path(td) / "official"; official.mkdir()
            src = supervisor._layer_sources(base, local, official, "local")
            self.assertEqual([n for n, _ in src], ["local", "official", "base"])
            src = supervisor._layer_sources(base, local, official, "official")
            self.assertEqual([n for n, _ in src], ["official", "local", "base"])

    def test_contribution_only_reads_local_update_layer(self):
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
            with patch.object(ML, "LOCAL_ROOT", str(local)), \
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

    def test_translations_store_in_local_layer(self):
        import translations
        with tempfile.TemporaryDirectory() as td:
            with patch.object(ML, "LOCAL_ROOT", td), patch.dict(os.environ, {"CHASEANIME_TRANSLATIONS": ""}):
                self.assertEqual(translations.store_path(), os.path.join(td, ".anifin", "translations.json"))


if __name__ == "__main__":
    unittest.main()
