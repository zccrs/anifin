import importlib
import os
import re
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ENV_KEYS = (
    "ANIFIN_GITHUB_OWNER", "ANIFIN_GITHUB_REPO", "ANIFIN_META_REPO",
    "GITHUB_REPOSITORY_OWNER", "GITHUB_REPOSITORY",
    "ANIFIN_IMAGE", "ANIFIN_META_IMAGE", "ANIFIN_TEST_PUBLIC",
)

EXPECTED_PUBLIC_PATH = [
    "- /jellyfin", "- /v/signed", "- /mcp", "- /skill", "- /api/assistant/status",
]
FORBIDDEN_PUBLIC_PATH = (
    "- /", "- /skills", "- /api", "- /admin", "- /v/signed/",
    "- /settings", "- /data",
    "- /api/assistant/connect", "- /api/assistant/disconnect",
    "- /api/assistant/ping", "- /api/assistant/test",
    "- /api/assistant/client-status",
)


def clean_env(**extra):
    return {key: "" for key in ENV_KEYS} | extra


class BuildLpkOwnerEnvTests(unittest.TestCase):
    def load_with_env(self, env):
        import build_lpk
        with patch.dict(os.environ, clean_env(**env)):
            return importlib.reload(build_lpk)

    @staticmethod
    def public_path_lines(text):
        match = re.search(r"(?m)^  public_path:\n((?:    - .*\n?)*)", text)
        if not match:
            return []
        return [line.strip() for line in match.group(1).splitlines() if line.strip()]

    def tearDown(self):
        import build_lpk
        importlib.reload(build_lpk)

    def test_owner_env_drives_images_and_manifest_env(self):
        mod = self.load_with_env({
            "ANIFIN_GITHUB_OWNER": "acme",
            "ANIFIN_GITHUB_REPO": "acme/AnifinFork",
            "ANIFIN_META_REPO": "acme/anifin-meta",
        })
        self.assertEqual(mod.GITHUB_OWNER, "acme")
        self.assertEqual(mod.META_IMAGE, "ghcr.io/acme/anifin-meta:latest")
        self.assertEqual(
            mod.REMOTE_IMAGE,
            "registry.lazycat.cloud/acme/acme/anifin:c61f4b3ea063ee33")
        self.assertEqual(mod.RUNTIME_OWNER, "acme")
        self.assertEqual(mod.RUNTIME_CODE_REPO, "acme/AnifinFork")
        self.assertEqual(mod.RUNTIME_META_REPO, "acme/anifin-meta")
        with tempfile.TemporaryDirectory() as td:
            mod.step_write_manifest(Path(td), {"image_id": "sha256:test"})
            text = (Path(td) / "manifest.yml").read_text(encoding="utf-8")
        self.assertIn("ANIFIN_GITHUB_OWNER=acme", text)
        self.assertIn("ANIFIN_GITHUB_REPO=acme/AnifinFork", text)
        self.assertIn("ANIFIN_META_REPO=acme/anifin-meta", text)
        self.assertIn("image: ghcr.io/acme/anifin-meta:latest", text)

    def test_explicit_image_env_wins(self):
        mod = self.load_with_env({
            "ANIFIN_GITHUB_OWNER": "acme",
            "ANIFIN_IMAGE": "registry.example/custom:code",
            "ANIFIN_META_IMAGE": "ghcr.io/custom/meta:tag",
        })
        self.assertEqual(mod.REMOTE_IMAGE, "registry.example/custom:code")
        self.assertEqual(mod.META_IMAGE, "ghcr.io/custom/meta:tag")

    def test_no_owner_env_falls_back_to_original_default(self):
        mod = self.load_with_env({})
        self.assertEqual(mod.GITHUB_OWNER, "")
        self.assertEqual(mod.META_IMAGE, "ghcr.io/zccrs/anifin-meta:latest")
        self.assertEqual(
            mod.REMOTE_IMAGE,
            "registry.lazycat.cloud/zccrs/zccrs/anifin:c61f4b3ea063ee33")
        self.assertEqual(mod.RUNTIME_OWNER, "zccrs")

    def test_github_actions_repository_owner_env(self):
        mod = self.load_with_env({
            "GITHUB_REPOSITORY_OWNER": "ghowner",
            "GITHUB_REPOSITORY": "ghowner/anifin",
        })
        self.assertEqual(mod.GITHUB_OWNER, "ghowner")
        self.assertEqual(mod.META_IMAGE, "ghcr.io/ghowner/anifin-meta:latest")
        self.assertEqual(mod.RUNTIME_CODE_REPO, "ghowner/anifin")
        self.assertEqual(mod.RUNTIME_META_REPO, "ghowner/anifin-meta")

    def test_public_path_root_only_with_test_public_switch(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, clean_env()):
            mod = self.load_with_env({})
            mod.step_write_manifest(Path(td), {"image_id": "sha256:test"})
            embedded = (Path(td) / "manifest.yml").read_text(encoding="utf-8")
            mod.step_write_manifest_remote(Path(td))
            remote = (Path(td) / "manifest.yml").read_text(encoding="utf-8")
        for text in (embedded, remote):
            lines = self.public_path_lines(text)
            self.assertCountEqual(lines, EXPECTED_PUBLIC_PATH)
            self.assertNotIn("- /", lines)

        with tempfile.TemporaryDirectory() as td, patch.dict(
                os.environ, clean_env(ANIFIN_TEST_PUBLIC="1")):
            mod = self.load_with_env({"ANIFIN_TEST_PUBLIC": "1"})
            mod.step_write_manifest(Path(td), {"image_id": "sha256:test"})
            embedded = (Path(td) / "manifest.yml").read_text(encoding="utf-8")
            mod.step_write_manifest_remote(Path(td))
            remote = (Path(td) / "manifest.yml").read_text(encoding="utf-8")
        for text in (embedded, remote):
            lines = self.public_path_lines(text)
            self.assertCountEqual(lines, EXPECTED_PUBLIC_PATH + ["- /"])

    def test_mcp_exemption_covers_exported_endpoint_without_widening_access(self):
        """c_7jyczp：/mcp 必须精确豁免（SSO 委托携带票据），且不得开放根/管理/文件接口。"""
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, clean_env()):
            mod = self.load_with_env({})
            td_path = Path(td)
            mod.step_write_exports(td_path)
            endpoint = (td_path / "exports" / "mcp-providers" / "default" / "mcp.yml").read_text(
                encoding="utf-8").strip().removeprefix("endpoint: ")
            mcp_path = urllib.parse.urlparse(endpoint).path
            self.assertEqual(mcp_path, "/mcp")

            mod.step_write_manifest(td_path, {"image_id": "sha256:test"})
            embedded = (td_path / "manifest.yml").read_text(encoding="utf-8")
            mod.step_write_manifest_remote(td_path)
            remote = (td_path / "manifest.yml").read_text(encoding="utf-8")

        for text in (embedded, remote, (ROOT / "lzc-manifest.yml").read_text(encoding="utf-8")):
            lines = self.public_path_lines(text)
            self.assertEqual(lines, EXPECTED_PUBLIC_PATH)
            self.assertIn("- " + mcp_path, lines)
            for forbidden in FORBIDDEN_PUBLIC_PATH:
                self.assertNotIn(forbidden, lines)

    def test_skill_and_status_exemptions_are_exact_and_exclude_plural_skills(self):
        """c_l520nv：只豁免 /skill 与 /api/assistant/status；平台导出 skill 走本地资源投影，无 /skills HTTP 入口。"""
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, clean_env()):
            mod = self.load_with_env({})
            td_path = Path(td)
            mod.step_write_exports(td_path)
            skill_md = (td_path / "exports" / "skills" / "anifin" / "SKILL.md").read_text(
                encoding="utf-8")
            self.assertIn("GET <public_base>/skill", skill_md)
            self.assertIn("/api/assistant/status", skill_md)
            self.assertNotIn("/skills", skill_md)
            self.assertNotIn("/api/assistant/client-status", skill_md)

            # 运行时 /skill 副本、lzc-build.yml resource_exports 副本与 LPK 导出副本必须一致
            runtime_skill = (ROOT / "skills" / "anifin" / "SKILL.md").read_text(encoding="utf-8")
            exported_src = (ROOT / "resources" / "skills" / "anifin" / "SKILL.md").read_text(
                encoding="utf-8")
            self.assertEqual(runtime_skill, exported_src)
            self.assertEqual(runtime_skill, skill_md)
            # 文档里推荐的 <base>/<public_base> 路径都必须已豁免，否则小龙猫会命中 SSO 重定向
            allowed_paths = {line[2:] for line in EXPECTED_PUBLIC_PATH}
            for doc_path in re.findall(r"<(?:base|public_base)>(/[A-Za-z0-9_/-]+)", skill_md):
                self.assertIn(doc_path, allowed_paths)

            mod.step_write_manifest(td_path, {"image_id": "sha256:test"})
            embedded = (td_path / "manifest.yml").read_text(encoding="utf-8")
            mod.step_write_manifest_remote(td_path)
            remote = (td_path / "manifest.yml").read_text(encoding="utf-8")

        for text in (embedded, remote, (ROOT / "lzc-manifest.yml").read_text(encoding="utf-8")):
            lines = self.public_path_lines(text)
            self.assertEqual(lines, EXPECTED_PUBLIC_PATH)
            self.assertIn("- /skill", lines)
            self.assertIn("- /api/assistant/status", lines)
            self.assertNotIn("- /skills", lines)
            for forbidden in FORBIDDEN_PUBLIC_PATH:
                self.assertNotIn(forbidden, lines)


if __name__ == "__main__":
    unittest.main()
