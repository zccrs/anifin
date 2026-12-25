import gzip
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_cast_tmdb as B


class CastTmdbKeyTest(unittest.TestCase):
    def test_env_key_takes_precedence(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.json"
            cfg.write_text(json.dumps({"tmdb": {"api_key": "from-config"}}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"TMDB_API_KEY": "from-env"}, clear=False):
                self.assertEqual(B.tmdb_api_key(str(cfg)), "from-env")

    def test_config_key_when_env_missing(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.json"
            cfg.write_text(json.dumps({"tmdb": {"api_key": " cfg-key "}}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"TMDB_API_KEY": ""}, clear=False):
                self.assertEqual(B.tmdb_api_key(str(cfg)), "cfg-key")

    def test_missing_key_returns_empty(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict(os.environ, {"TMDB_API_KEY": ""}, clear=False):
                self.assertEqual(B.tmdb_api_key(str(Path(d) / "none.json")), "")


class NormalizeCastTest(unittest.TestCase):
    def test_maps_roles_dedupes_and_names_avatar(self):
        cast = [
            {"id": 11, "name": "张三", "roles": [{"character": "主角"}], "profile_path": "/a.jpg"},
            {"id": 11, "name": "张三", "roles": [{"character": "主角"}], "profile_path": "/a.jpg"},
            {"id": 12, "name": "李四", "roles": [{"character": ""}], "character": "配角 (voice)", "profile_path": ""},
            {"id": 13, "name": "", "roles": [{"character": "无名"}]},
            {"id": 14, "name": "王五", "roles": [{"character": "旁白"}], "profile_path": "/b.jpg"},
        ]
        actors = B.normalize_cast(cast)
        self.assertEqual([(a["name"], a["role"]) for a in actors],
                         [("张三", "主角"), ("李四", "配角"), ("王五", "旁白")])
        self.assertEqual(actors[0]["_path"], "cast/11-tmdb.webp")
        self.assertTrue(actors[0]["image"].startswith("/api/img?path=cast%2F11-tmdb.webp"))
        self.assertEqual(actors[1]["image"], "")

    def test_caps_actor_count(self):
        cast = [{"id": i, "name": "A%d" % i, "roles": [{"character": "C"}]} for i in range(50)]
        self.assertEqual(len(B.normalize_cast(cast, max_actors=30)), 30)

    def test_non_digit_person_id_uses_hash(self):
        actors = B.normalize_cast([{"id": "", "name": "测试", "roles": [{"character": "C"}]}])
        self.assertRegex(actors[0]["_path"], r"^cast/h[0-9a-f]{12}-tmdb\.webp$")


class CollectApplyTest(unittest.TestCase):
    def _meta(self, d):
        root = Path(d) / "meta"
        root.mkdir()
        catalog = {"works": [
            {"id": "w1", "title": "甲", "path": "动漫/甲", "tmdb": "101", "library": "动漫"},
            {"id": "w2", "title": "乙", "path": "动漫/乙", "tmdb": "102", "library": "动漫"},
            {"id": "w3", "title": "丙", "path": "动漫/丙", "tmdb": "", "library": "动漫"},
            {"id": "w4", "title": "丁", "path": "电影/丁", "tmdb": "104", "library": "电影"},
            {"id": "w5", "title": "戊", "path": "动漫/戊", "tmdb": "105", "library": "动漫"},
        ]}
        (root / "catalog.json.gz").write_bytes(gzip.compress(json.dumps(catalog, ensure_ascii=False).encode()))
        (root / "动漫/乙").mkdir(parents=True)
        (root / "动漫/乙/cast.json").write_text("{}", encoding="utf-8")
        (root / "动漫/甲").mkdir(parents=True)
        (root / "动漫/戊").mkdir(parents=True)
        return root

    def test_collect_skips_existing_and_other_kinds(self):
        with tempfile.TemporaryDirectory() as d:
            root = self._meta(d)
            calls = []

            def credits(tid):
                calls.append(tid)
                if tid == "105":
                    raise RuntimeError("TMDB HTTP 500")
                return [{"id": 21, "name": "演员甲", "roles": [{"character": "角色"}], "profile_path": "/p.jpg"}]

            res = B.collect(root, "KEY", credits_fn=credits)
            self.assertEqual([i["work_id"] for i in res["items"]], ["w1"])
            self.assertEqual(calls, ["101", "105"])
            self.assertEqual(res["works_missing"], 2)
            self.assertEqual(len(res["errors"]), 1)

    def test_apply_writes_cast_and_avatar_and_skips_existing(self):
        with tempfile.TemporaryDirectory() as d:
            root = self._meta(d)
            item = {
                "work_id": "w1", "title": "甲", "path": "动漫/甲", "tmdb": "101",
                "actors": [{"name": "演员甲", "role": "角色", "profile_path": "/p.jpg",
                            "_path": "cast/21-tmdb.webp",
                            "image": "/api/img?path=cast%2F21-tmdb.webp"}],
            }
            converted = []

            def convert(raw, dest, **kw):
                converted.append((raw, Path(dest).name))
                Path(dest).parent.mkdir(parents=True, exist_ok=True)
                Path(dest).write_bytes(b"RIFFWEBP")

            stats = B.apply_items(root, [item], "KEY", get_bytes=lambda url: b"IMG",
                                  convert=convert)
            self.assertEqual(stats["cast_written"], 1)
            self.assertEqual(stats["images_written"], 1)
            self.assertEqual(stats["actors"], 1)
            data = json.loads((root / "动漫/甲/cast.json").read_text(encoding="utf-8"))
            self.assertEqual(data["source"], "tmdb")
            self.assertEqual(data["subject_id"], 101)
            self.assertEqual(data["actors"][0]["image"], "/api/img?path=cast%2F21-tmdb.webp")
            self.assertNotIn("profile_path", data["actors"][0])
            self.assertEqual(converted, [(b"IMG", "21-tmdb.webp")])
            # 已存在 cast.json 的乙不会被覆盖
            stats2 = B.apply_items(root, [item], "KEY", get_bytes=lambda url: b"IMG", convert=convert)
            self.assertEqual(stats2["skipped_existing"], 1)
            self.assertEqual(stats2["cast_written"], 0)

    def test_failed_avatar_download_clears_image(self):
        with tempfile.TemporaryDirectory() as d:
            root = self._meta(d)
            item = {
                "work_id": "w1", "title": "甲", "path": "动漫/甲", "tmdb": "101",
                "actors": [{"name": "演员甲", "role": "角色", "profile_path": "/p.jpg",
                            "_path": "cast/21-tmdb.webp",
                            "image": "/api/img?path=cast%2F21-tmdb.webp"}],
            }

            def boom(url):
                raise RuntimeError("image download failed")

            stats = B.apply_items(root, [item], "KEY", get_bytes=boom, convert=lambda *a, **k: None)
            self.assertEqual(stats["images_failed"], 1)
            data = json.loads((root / "动漫/甲/cast.json").read_text(encoding="utf-8"))
            self.assertEqual(data["actors"][0]["image"], "")


class ProvenanceTest(unittest.TestCase):
    def test_write_provenance_merges_and_counts_images(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "meta"
            root.mkdir()
            for rel in ("动漫/甲", "动漫/乙", "动漫/丙"):
                (root / rel).mkdir(parents=True)
            (root / "动漫/甲/cast.json").write_text(json.dumps({
                "source": "tmdb", "subject_id": 101,
                "actors": [{"name": "A", "role": "r", "image": "/i/1"},
                           {"name": "B", "role": "r", "image": ""}],
            }, ensure_ascii=False), encoding="utf-8")
            (root / "动漫/乙/cast.json").write_text(json.dumps({
                "source": "bangumi", "subject_id": 7, "actors": [{"name": "C", "role": "r", "image": ""}],
            }, ensure_ascii=False), encoding="utf-8")
            prov = root / "provenance" / "tmdb_cast.json"
            prov.parent.mkdir()
            prov.write_text(json.dumps([{"path": "动漫/旧", "tmdb": 9, "actors": 1, "with_image": 1},
                                        {"path": "动漫/甲", "tmdb": 101, "actors": 1, "with_image": 1}],
                                       ensure_ascii=False), encoding="utf-8")
            items = [{"path": "动漫/甲", "tmdb": "101"}, {"path": "动漫/乙", "tmdb": "102"},
                     {"path": "动漫/丙", "tmdb": "103"}]
            n = B.write_provenance(root, items)
            rows = {r["path"]: r for r in json.loads(prov.read_text(encoding="utf-8"))}
            self.assertEqual(n, 2)
            self.assertEqual(rows["动漫/旧"]["tmdb"], 9)
            self.assertEqual(rows["动漫/甲"], {"path": "动漫/甲", "tmdb": 101, "actors": 2, "with_image": 1})
            self.assertNotIn("动漫/乙", rows)
            self.assertNotIn("动漫/丙", rows)
            # 幂等
            self.assertEqual(B.write_provenance(root, items), 2)


class CastAvatarBytesTest(unittest.TestCase):
    def test_get_bytes_delegates_to_tmdb_http(self):
        with mock.patch.object(B.tmdb_http, "get_bytes", return_value=b"IMG") as gb:
            self.assertEqual(B._get_bytes("https://image.tmdb.org/t/p/w185/a.jpg"), b"IMG")
        self.assertEqual(gb.call_args.args[0], "https://image.tmdb.org/t/p/w185/a.jpg")
        self.assertEqual(gb.call_args.kwargs.get("max_bytes"), B.IMAGE_MAX_BYTES)

    def test_get_bytes_wraps_failure_as_runtime_error(self):
        with mock.patch.object(B.tmdb_http, "get_bytes", side_effect=RuntimeError("TMDB HTTP 502")):
            with self.assertRaises(RuntimeError) as cm:
                B._get_bytes("https://image.tmdb.org/x.jpg")
        self.assertIn("image download failed", str(cm.exception))

    def test_get_bytes_too_large_is_runtime_error(self):
        with mock.patch.object(B.tmdb_http, "get_bytes", side_effect=ValueError("image too large")):
            with self.assertRaises(RuntimeError) as cm:
                B._get_bytes("https://image.tmdb.org/x.jpg")
        self.assertIn("too large", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
