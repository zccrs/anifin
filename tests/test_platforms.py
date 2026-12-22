import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import platforms
import meta_layout


class PlatformTests(unittest.TestCase):
    def test_live_view_precedes_builtin_and_refreshes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            view, builtin = root / "view", root / "builtin"
            view.mkdir()
            builtin.mkdir()
            def write(path, url):
                (path / "platforms.json").write_text(json.dumps(
                    {"1": {"platforms": [{"url": url}, {"url": "javascript:alert(1)"}]}}))
            write(builtin, "https://old.example/")
            write(view, "https://new.example/")
            with patch.object(meta_layout, "META_ROOT", str(view)), \
                 patch.object(platforms.library, "builtin_dir", return_value=str(builtin)):
                self.assertEqual(platforms.for_work(1), [{"url": "https://new.example/"}])
                write(view, "https://updated.example/")
                self.assertEqual(platforms.for_work(1), [{"url": "https://updated.example/"}])
                (view / "platforms.json").write_text(json.dumps(
                    {"1": {"needs_review": True, "platforms": [{"url": "https://wrong.example/"}]}}))
                self.assertEqual(platforms.for_work(1), [])

    def test_unsafe_urls(self):
        for url in ("javascript:alert(1)", "file:///tmp/x", "https://user@host/", "https://host/\n"):
            self.assertFalse(platforms._safe_link(url))
        self.assertTrue(platforms._safe_link("https://example.org/watch"))
