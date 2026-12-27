import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ENV_KEYS = (
    "ANIFIN_GITHUB_OWNER", "ANIFIN_GITHUB_REPO", "ANIFIN_META_REPO",
    "GITHUB_REPOSITORY_OWNER", "GITHUB_REPOSITORY",
    "ANIFIN_IMAGE", "ANIFIN_META_IMAGE",
)


def clean_env(**extra):
    return {key: "" for key in ENV_KEYS} | extra


class BuildLpkOwnerEnvTests(unittest.TestCase):
    def load_with_env(self, env):
        import build_lpk
        with patch.dict(os.environ, clean_env(**env)):
            return importlib.reload(build_lpk)

    def tearDown(self):
        import build_lpk
        with patch.dict(os.environ, clean_env()):
            importlib.reload(build_lpk)

    def test_owner_env_drives_images_and_manifest_env(self):
        mod = self.load_with_env({
            "ANIFIN_GITHUB_OWNER": "acme",
            "ANIFIN_GITHUB_REPO": "acme/AnifinFork",
            "ANIFIN_META_REPO": "acme/anifin-meta",
        })
        self.assertEqual(mod.GITHUB_OWNER, "acme")
        self.assertEqual(mod.META_IMAGE, "ghcr.io/acme/anifin:meta-20261225")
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
        self.assertIn("image: ghcr.io/acme/anifin:meta-20261225", text)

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
        self.assertEqual(mod.META_IMAGE, "ghcr.io/zccrs/anifin:meta-20261225")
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
        self.assertEqual(mod.META_IMAGE, "ghcr.io/ghowner/anifin:meta-20261225")
        self.assertEqual(mod.RUNTIME_CODE_REPO, "ghowner/anifin")
        self.assertEqual(mod.RUNTIME_META_REPO, "ghowner/anifin-meta")


if __name__ == "__main__":
    unittest.main()
