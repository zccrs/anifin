"""Seeded scattered regression coverage for the current FUSE feature set.

The operation order is deliberately shuffled so the assertions do not only
exercise the most convenient layer or cache path first.  Set
ANIFIN_SCATTER_SEED to replay a different deterministic ordering.
"""
import hashlib
import json
import os
import random
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import meta_fuse


class TodayFeatureScatterTest(unittest.TestCase):
    @staticmethod
    def _read(fs, path):
        handle = fs.open(path, os.O_RDONLY)
        try:
            return fs.read(path, 128, 0, handle).decode("utf-8")
        finally:
            fs.release(path, handle)

    def test_scattered_layer_cache_and_mutation_sequences(self):
        seed = int(os.environ.get("ANIFIN_SCATTER_SEED", "20261227"))
        rng = random.Random(seed)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base, official, local, upper = (root / name for name in
                                             ("base", "official", "local", "upper"))
            cache = root / ".anifin-image-cache"
            for layer in (base, official, local, upper):
                layer.mkdir()
            state_path = root / "state.json"
            state_path.write_text(json.dumps({
                "years": {
                    "2024": {"meta_repo": "anifin-meta-2024",
                             "media_repo": "anifin-media-2024",
                             "media_commit": "scatter-test"},
                    "common": {"meta_repo": "anifin-meta-common",
                               "media_repo": "anifin-media-common",
                               "media_commit": "scatter-test"},
                },
            }), encoding="utf-8")

            # Scatter insertion order while keeping a clear priority oracle.
            order = ["base", "official", "local", "upper"]
            rng.shuffle(order)
            paths = {"base": base, "official": official, "local": local, "upper": upper}
            for layer in order:
                (paths[layer] / "priority.txt").write_text(layer, encoding="utf-8")
            (base / "read-only.txt").write_text("base-only", encoding="utf-8")
            (base / "kept.txt").write_text("visible", encoding="utf-8")
            poster = b"poster payload"
            rel = "动漫/2024年-冬季番/作品 (2024)/poster.webp"
            poster_dir = base / Path(rel).parent
            poster_dir.mkdir(parents=True)
            (poster_dir / "poster.webp.anifin-stat").write_text(json.dumps({
                "app": "anifin", "kind": "stat", "schema": 1,
                "path": rel, "size": len(poster), "mtime": 1700000000,
                "mode": 0o644, "sha256": hashlib.sha256(poster).hexdigest(),
                "content_type": "image/webp",
            }), encoding="utf-8")

            fetched = []

            def fetch(_url, destination):
                fetched.append(rel)
                Path(destination).write_bytes(poster)

            fs = meta_fuse.ImageFilesystem(
                base, lower_roots=[local, official, base], upper=upper,
                state_path=state_path, cache_dir=cache, fetch=fetch)

            checks = [
                lambda: self.assertEqual(fs.getattr("/" + rel)["st_size"], len(poster)),
                lambda: self.assertIn("kept.txt", fs.readdir("/")),
                lambda: self.assertEqual(self._read(fs, "/priority.txt"), "upper"),
                lambda: self.assertEqual(fetched, []),
            ]
            rng.shuffle(checks)
            for check in checks:
                check()
            self.assertEqual(fetched, [], f"seed={seed}: stat/readdir fetched an image")
            fs.unlink("/read-only.txt")
            self.assertNotIn("read-only.txt", fs.readdir("/"), f"seed={seed}: whiteout leaked")

            handle = fs.open("/" + rel, os.O_RDONLY)
            self.assertEqual(fs.read("/" + rel, len(poster), 0, handle), poster)
            fs.release("/" + rel, handle)
            self.assertEqual(fetched, [rel], f"seed={seed}: first image read should fetch once")
            self.assertTrue(any(p.is_file() for p in cache.rglob("*")))

            # Exercise the expiry switch at both ends: one day removes a
            # two-day-old cache entry, while zero means it is never swept.
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"image_cache_ttl_days": 1}), encoding="utf-8")
            old_cache = next(p for p in cache.rglob("*") if p.is_file())
            two_days_ago = time.time() - 2 * 86400
            os.utime(old_cache, (two_days_ago, two_days_ago))
            expiry_fs = meta_fuse.ImageFilesystem(
                base, lower_roots=[local, official, base], upper=upper,
                state_path=state_path, cache_dir=cache, config_path=config_path,
                fetch=fetch)
            expiry_fs._maybe_clean_image_cache(force=True)
            self.assertFalse(old_cache.exists(), f"seed={seed}: one-day expiry retained stale file")
            never_cache = cache / "never-expire"
            never_cache.write_bytes(b"keep")
            os.utime(never_cache, (two_days_ago, two_days_ago))
            config_path.write_text(json.dumps({"image_cache_ttl_days": 0}), encoding="utf-8")
            expiry_fs._maybe_clean_image_cache(force=True)
            self.assertTrue(never_cache.exists(), f"seed={seed}: never-expire removed cache")
            expiry_fs.close_all()

            # Scatter upper mutations and verify they stay in the writable layer.
            handle = fs.create("/user.txt", 0o644)
            fs.write("/user.txt", b"scattered-write", 0, handle)
            mutation_order = ["truncate", "rename"]
            rng.shuffle(mutation_order)
            current_path = "/user.txt"
            for op in mutation_order:
                if op == "truncate":
                    fs.truncate(current_path, 8)
                else:
                    fs.rename(current_path, "/renamed.txt")
                    current_path = "/renamed.txt"
            fs.release(current_path, handle)
            self.assertTrue((upper / "renamed.txt").is_file(), f"seed={seed}")
            self.assertFalse((base / "renamed.txt").exists())
            self.assertTrue(stat.S_ISREG(fs.getattr("/renamed.txt")["st_mode"]))
            fs.close_all()


if __name__ == "__main__":
    unittest.main()
