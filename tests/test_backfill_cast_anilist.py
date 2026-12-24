import gzip
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_cast_anilist as B


def _media(aid=1, edges=None):
    return {"id": aid, "title": {"romaji": "T", "native": "T"},
            "characters": {"edges": edges or []}}


def _edge(role, actors):
    return {"role": "MAIN", "node": {"id": 1, "name": {"full": role, "native": role}},
            "voiceActors": actors}


class IndexMapTest(unittest.TestCase):
    def test_tmdb_confidence_and_ambiguity(self):
        entries = {
            "11": {"tmdb": 100, "confidence": "MAPPED"},
            "12": {"tmdb": 100, "confidence": "HIGH"},
            "13": {"tmdb": 101, "confidence": "LOW"},
            "14": {"tmdb": 102, "confidence": "HIGH"},
        }
        out = B._index_map(entries, "tmdb")
        self.assertIsNone(out.get("100"))
        self.assertNotIn("101", out)
        self.assertEqual(out.get("102"), 14)

    def test_bangumi_confidence_gate(self):
        entries = {
            "21": {"bangumi": 500, "bangumi_confidence": "STRONG"},
            "22": {"bangumi": 501, "bangumi_confidence": "WEAK"},
            "23": {"bangumi": 502, "bangumi_confidence": "OVERRIDE"},
        }
        out = B._index_map(entries, "bangumi")
        self.assertEqual(out.get("500"), 21)
        self.assertNotIn("501", out)
        self.assertEqual(out.get("502"), 23)


class NormalizeActorsTest(unittest.TestCase):
    def test_dedupes_and_prefers_native_names(self):
        media = _media(edges=[
            _edge("角色A", [{"id": 5, "name": {"full": "Actor One", "native": "演员一"},
                             "image": {"large": "https://x/a.jpg"}},
                            {"id": 5, "name": {"full": "Actor One", "native": "演员一"},
                             "image": {"large": "https://x/a.jpg"}}]),
            _edge("角色B", [{"id": 6, "name": {"full": "Actor Two"},
                             "image": {"large": "https://x/b.jpg"}}]),
            _edge("角色C", [{"id": 7, "name": {"full": "Actor Three"},
                             "image": {"large": "https://s4.anilist.co/file/anilistcdn/staff/large/default.jpg"}}]),
        ])
        actors = B.normalize_actors(media)
        self.assertEqual([(a["name"], a["role"]) for a in actors],
                         [("演员一", "角色A"), ("Actor Two", "角色B"), ("Actor Three", "角色C")])
        self.assertEqual(actors[0]["_path"], "cast/5-anilist.webp")
        self.assertTrue(actors[0]["image"].startswith("/api/img?path=cast%2F5-anilist.webp"))
        self.assertEqual(actors[2]["image"], "")  # default.jpg 占位头像不算
        self.assertEqual(actors[2]["_url"], "")

    def test_skips_actor_without_name_and_caps(self):
        edges = [_edge("角色", [{"id": 8, "name": {}, "image": {"large": "u"}}])]
        self.assertEqual(B.normalize_actors(_media(edges=edges)), [])
        many = [_edge("R%d" % i, [{"id": i, "name": {"full": "A%d" % i}}]) for i in range(50)]
        self.assertEqual(len(B.normalize_actors(_media(edges=many), max_actors=30)), 30)

    def test_non_digit_staff_id_uses_hash(self):
        media = _media(edges=[_edge("角色", [{"id": "", "name": {"full": "某人"}}])])
        actors = B.normalize_actors(media)
        self.assertRegex(actors[0]["_path"], r"^cast/h[0-9a-f]{12}-anilist\.webp$")


class FetchTest(unittest.TestCase):
    def test_batches_ids_and_parses_media(self):
        calls = []

        def post(payload):
            ids = payload["variables"]["ids"]
            calls.append(ids)
            return {"data": {"Page": {"media": [{"id": i} for i in ids]}}}

        out = B.fetch_media([1, 2, 3], post_json=post, batch=2)
        self.assertEqual(calls, [[1, 2], [3]])
        self.assertEqual(sorted(out), [1, 2, 3])

    def test_graphql_errors_raise(self):
        def post(payload):
            return {"errors": [{"message": "boom"}]}
        with self.assertRaises(RuntimeError):
            B.fetch_media([1], post_json=post)

    def test_batch_failure_isolated_when_errors_passed(self):
        def post(payload):
            ids = payload["variables"]["ids"]
            if ids[0] == 1:
                raise RuntimeError("AniList request failed: RemoteDisconnected")
            return {"data": {"Page": {"media": [{"id": i} for i in ids]}}}

        errs = []
        out = B.fetch_media([1, 2, 3, 4], post_json=post, batch=2, errors=errs)
        self.assertEqual(sorted(out), [3, 4])
        self.assertEqual(len(errs), 1)
        self.assertEqual(errs[0]["ids"], [1, 2])
        self.assertIn("RemoteDisconnected", errs[0]["error"])

    def test_batch_failure_raises_without_errors_list(self):
        def post(payload):
            raise RuntimeError("AniList request failed: RemoteDisconnected")

        with self.assertRaises(RuntimeError):
            B.fetch_media([1, 2], post_json=post, batch=2)

    def test_post_json_delegates_to_anilist_http(self):
        seen = {}
        orig = B.anilist_http.post_graphql

        def fake(payload, **kwargs):
            seen.update(kwargs)
            seen["payload"] = payload
            return {"data": {"Page": {"media": []}}}

        B.anilist_http.post_graphql = fake
        try:
            out = B._post_json({"query": "q"}, timeout=9)
        finally:
            B.anilist_http.post_graphql = orig
        self.assertEqual(out, {"data": {"Page": {"media": []}}})
        self.assertEqual(seen["timeout"], 9)
        self.assertEqual(seen["ua"], B.UA)
        self.assertEqual(seen["endpoint"], B.ENDPOINT)
        self.assertEqual(seen["payload"], {"query": "q"})

    def test_plan_records_batch_error_and_keeps_other_items(self):
        # 30 部映射 → fetch_media 分两批（25 + 5）；第一批失败只记错误、第二批照常出结果
        def post(payload):
            ids = payload["variables"]["ids"]
            if 11 in ids:
                raise RuntimeError("AniList request failed: RemoteDisconnected")
            media = [{"id": i, "characters": {"edges": [_edge("角色", [
                {"id": i, "name": {"full": "Actor %d" % i},
                 "image": {"large": "https://x/a%d.jpg" % i}}])]}} for i in ids]
            return {"data": {"Page": {"media": media}}}

        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        root = Path(d) / "meta"
        (root / "automation").mkdir(parents=True)
        midx = Path(d) / "media-index"
        midx.mkdir()
        catalog = {"works": [
            {"id": "w%d" % i, "title": "作品%d" % i, "path": "动漫/作品%d" % i,
             "tmdb": str(100 + i), "library": "动漫"} for i in range(1, 31)
        ]}
        (root / "catalog.json.gz").write_bytes(gzip.compress(json.dumps(catalog, ensure_ascii=False).encode()))
        (midx / "id-map.json").write_text(json.dumps({
            str(10 + i): {"tmdb": 100 + i, "confidence": "MAPPED"} for i in range(1, 31)
        }), encoding="utf-8")
        res = B.plan(root, midx, post_json=post)
        self.assertEqual(len(res["items"]), 5)
        self.assertEqual(sorted(it["anilist"] for it in res["items"]), [36, 37, 38, 39, 40])
        self.assertTrue(any("RemoteDisconnected" in e.get("error", "") for e in res["errors"]))


class PlanApplyTest(unittest.TestCase):
    def _meta(self, d):
        root = Path(d) / "meta"
        (root / "automation").mkdir(parents=True)
        midx = Path(d) / "media-index"
        midx.mkdir()
        catalog = {"works": [
            {"id": "w1", "title": "甲", "path": "动漫/甲", "tmdb": "101", "library": "动漫"},
            {"id": "w2", "title": "乙", "path": "动漫/乙", "tmdb": "", "library": "动漫"},
            {"id": "w3", "title": "丙", "path": "动漫/丙", "tmdb": "103", "library": "动漫"},
            {"id": "w4", "title": "丁", "path": "动漫/丁", "tmdb": "101", "library": "动漫"},
            {"id": "w5", "title": "戊", "path": "电影/戊", "tmdb": "105", "library": "电影"},
        ]}
        (root / "catalog.json.gz").write_bytes(gzip.compress(json.dumps(catalog, ensure_ascii=False).encode()))
        idmap = {
            "11": {"tmdb": 101, "confidence": "MAPPED"},
            "22": {"bangumi": 777, "bangumi_confidence": "STRONG"},
            "33": {"tmdb": 103, "confidence": "LOW"},
            "55": {"tmdb": 105, "confidence": "MAPPED"},
        }
        (midx / "id-map.json").write_text(json.dumps(idmap), encoding="utf-8")
        (root / "automation" / "bangumi-state.json").write_text(json.dumps(
            {"subjects": {"777": {"work_id": "w2"}}}), encoding="utf-8")
        (root / "动漫/丙").mkdir(parents=True)
        (root / "动漫/丁").mkdir(parents=True)
        (root / "动漫/丁/cast.json").write_text("{}", encoding="utf-8")
        (root / "动漫/甲").mkdir(parents=True)
        (root / "动漫/乙").mkdir(parents=True)
        return root, midx

    def test_collect_maps_by_tmdb_and_bangumi_and_skips_others(self):
        with tempfile.TemporaryDirectory() as d:
            root, midx = self._meta(d)
            cands, _ = B.collect(root, midx)
            by_id = {c["work_id"]: c for c in cands}
            self.assertEqual(sorted(by_id), ["w1", "w2"])
            self.assertEqual(by_id["w1"]["anilist"], 11)
            self.assertEqual(by_id["w1"]["via"], "tmdb")
            self.assertEqual(by_id["w2"]["anilist"], 22)
            self.assertEqual(by_id["w2"]["via"], "bangumi")

    def test_plan_with_fake_media(self):
        with tempfile.TemporaryDirectory() as d:
            root, midx = self._meta(d)
            def post(payload):
                ids = payload["variables"]["ids"]
                media = []
                for i in ids:
                    if i == 11:
                        media.append(_media(11, [_edge("角色", [{"id": 5, "name": {"full": "A"}}])]))
                    else:
                        media.append(_media(i, []))
                return {"data": {"Page": {"media": media}}}
            res = B.plan(root, midx, post_json=post)
            self.assertEqual([it["work_id"] for it in res["items"]], ["w1"])
            self.assertEqual(res["items"][0]["actors"][0]["name"], "A")

    def test_apply_writes_cast_and_image_and_skips_existing(self):
        with tempfile.TemporaryDirectory() as d:
            root, _ = self._meta(d)
            item = {"work_id": "w1", "title": "甲", "path": "动漫/甲", "anilist": 11, "via": "tmdb",
                    "actors": [{"name": "A", "role": "R", "_url": "https://x/a.jpg",
                                "_path": "cast/5-anilist.webp",
                                "image": "/api/img?path=cast%2F5-anilist.webp"}]}
            converted = []
            def convert(raw, dest, **kw):
                converted.append(Path(dest).name)
                Path(dest).parent.mkdir(parents=True, exist_ok=True)
                Path(dest).write_bytes(b"RIFFWEBP")
            stats = B.apply_items(root, [item], get_bytes=lambda url: b"IMG", convert=convert)
            self.assertEqual((stats["cast_written"], stats["images_written"], stats["actors"]), (1, 1, 1))
            data = json.loads((root / "动漫/甲/cast.json").read_text(encoding="utf-8"))
            self.assertEqual(data["source"], "anilist")
            self.assertEqual(data["subject_id"], 11)
            self.assertEqual(data["actors"][0]["image"], "/api/img?path=cast%2F5-anilist.webp")
            self.assertNotIn("_path", data["actors"][0])
            self.assertEqual(converted, ["5-anilist.webp"])
            again = B.apply_items(root, [item], get_bytes=lambda url: b"IMG", convert=convert)
            self.assertEqual(again["skipped_existing"], 1)
            self.assertEqual(again["cast_written"], 0)

    def test_failed_image_clears_image(self):
        with tempfile.TemporaryDirectory() as d:
            root, _ = self._meta(d)
            item = {"work_id": "w1", "title": "甲", "path": "动漫/甲", "anilist": 11,
                    "actors": [{"name": "A", "role": "R", "_url": "https://x/a.jpg",
                                "_path": "cast/5-anilist.webp",
                                "image": "/api/img?path=cast%2F5-anilist.webp"}]}
            def boom(url):
                raise RuntimeError("image download failed")
            stats = B.apply_items(root, [item], get_bytes=boom, convert=lambda *a, **k: None)
            self.assertEqual(stats["images_failed"], 1)
            data = json.loads((root / "动漫/甲/cast.json").read_text(encoding="utf-8"))
            self.assertEqual(data["actors"][0]["image"], "")

    def test_write_provenance_merges_only_anilist_rows(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "meta"
            for rel in ("动漫/甲", "动漫/乙", "动漫/丙"):
                (root / rel).mkdir(parents=True)
            (root / "动漫/甲/cast.json").write_text(json.dumps({
                "source": "anilist", "subject_id": 11,
                "actors": [{"name": "A", "role": "r", "image": "/i/1"},
                           {"name": "B", "role": "r", "image": ""}]}), encoding="utf-8")
            (root / "动漫/乙/cast.json").write_text(json.dumps({
                "source": "bangumi", "subject_id": 7,
                "actors": [{"name": "C", "role": "r", "image": ""}]}), encoding="utf-8")
            prov = root / "provenance" / "anilist_cast.json"
            prov.parent.mkdir()
            prov.write_text(json.dumps([{"path": "动漫/旧", "anilist": 9, "actors": 1, "with_image": 1}]),
                            encoding="utf-8")
            items = [{"path": "动漫/甲", "anilist": 11}, {"path": "动漫/乙", "anilist": 12},
                     {"path": "动漫/丙", "anilist": 13}]
            n = B.write_provenance(root, items)
            rows = {r["path"]: r for r in json.loads(prov.read_text(encoding="utf-8"))}
            self.assertEqual(n, 2)
            self.assertEqual(rows["动漫/旧"]["anilist"], 9)
            self.assertEqual(rows["动漫/甲"], {"path": "动漫/甲", "anilist": 11, "actors": 2, "with_image": 1})
            self.assertNotIn("动漫/乙", rows)
            self.assertNotIn("动漫/丙", rows)
            self.assertEqual(B.write_provenance(root, items), 2)


if __name__ == "__main__":
    unittest.main()
