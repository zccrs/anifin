import gzip
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path as _P

sys.path.insert(0, str(_P(__file__).resolve().parents[1] / "tools"))
import audit_meta_gaps as gaps  # noqa: E402


def make_work(root, rel, **extra):
    d = root / rel
    d.mkdir(parents=True, exist_ok=True)
    work = {"id": extra.pop("id", rel), "title": extra.pop("title", rel),
            "path": rel, "seasons": extra.pop("seasons", [])}
    work.update(extra)
    return work


def write_catalog(root, works):
    raw = json.dumps({"count": len(works), "works": works}, ensure_ascii=False,
                     separators=(",", ":")).encode("utf-8")
    (root / "catalog.json.gz").write_bytes(gzip.compress(raw, mtime=0))


class EpisodeGapTests(unittest.TestCase):
    def test_counts_missing_fields_and_placeholder_names(self):
        works = [
            {"id": "a", "title": "A", "path": "a", "seasons": [{"season": 1, "episodes": [
                {"ep": 1, "name": "第1集", "rating": "8.1", "plot": "x", "thumb": "t.jpg", "aired": "2024-01-01"},
                {"ep": 2, "name": "真实标题", "rating": "", "plot": "", "thumb": "", "aired": ""},
                {"ep": 3, "name": "Episode 5", "rating": "7", "plot": "p", "thumb": "t", "aired": "2024-01-08"},
            ]}]},
            {"id": "b", "title": "B", "path": "b", "seasons": [{"season": 1, "episodes": [
                {"ep": 1, "name": "第一集", "rating": "", "plot": "", "thumb": "", "aired": ""},
            ]}]},
        ]
        total, missing, hit = gaps.episode_gaps(works)
        self.assertEqual(total, 4)
        self.assertEqual(missing["rating"], 2)
        self.assertEqual(missing["plot"], 2)
        self.assertEqual(missing["thumb"], 2)
        self.assertEqual(missing["aired"], 2)
        # 第1集 / Episode 5 / 第一集 是占位；真实标题不是
        self.assertEqual(missing["name_placeholder"], 3)
        self.assertEqual(hit["name_placeholder"], 2)

    def test_empty_catalog_is_zero(self):
        total, missing, hit = gaps.episode_gaps([])
        self.assertEqual(total, 0)
        self.assertEqual(set(missing.values()), {0})
        self.assertEqual(set(hit.values()), {0})


class WorkGapTests(unittest.TestCase):
    def test_catalog_fields_and_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _P(tmp)
            full = make_work(root, "动漫/full", title="Full", rating="8", plot="p",
                             tmdb="1", imdb="tt1234567")
            (full["path"] and root / "动漫/full" / "cast.json").write_text(
                json.dumps({"actors": [{"name": "甲"}]}, ensure_ascii=False), encoding="utf-8")
            (root / "动漫/full" / "fanart.jpg").write_bytes(b"x")
            (root / "动漫/full" / "poster.webp").write_bytes(b"x")

            empty_cast = make_work(root, "动漫/empty-cast", title="Empty")
            (root / "动漫/empty-cast" / "cast.json").write_text(
                json.dumps({"actors": []}), encoding="utf-8")
            (root / "动漫/empty-cast" / "backdrop.webp").write_bytes(b"x")
            (root / "动漫/empty-cast" / "poster.jpg").write_bytes(b"x")

            list_cast = make_work(root, "动漫/list-cast", title="List", tmdb="2")
            (root / "动漫/list-cast" / "cast.json").write_text(
                json.dumps([{"name": "乙"}], ensure_ascii=False), encoding="utf-8")

            works = [full, empty_cast, list_cast]
            missing = gaps.work_gaps(root, works)
            self.assertEqual(missing["rating"], 2)
            self.assertEqual(missing["plot"], 2)
            self.assertEqual(missing["tmdb"], 1)
            self.assertEqual(missing["imdb"], 2)
            self.assertEqual(missing["cast"], 1)       # empty-cast 的 actors 为空
            self.assertEqual(missing["fanart"], 1)     # list-cast 无 fanart/backdrop
            self.assertEqual(missing["poster"], 1)     # list-cast 无 poster

    def test_audit_catalog_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _P(tmp)
            w = make_work(root, "动漫/x", title="X", seasons=[
                {"season": 1, "episodes": [{"ep": 1, "name": "第1集"}]}])
            stats = gaps.audit_catalog({"works": [w]}, root)
            self.assertEqual(stats["works"], 1)
            self.assertEqual(stats["episodes"], 1)
            self.assertEqual(stats["episodes_missing"]["name_placeholder"], 1)
            self.assertEqual(stats["episodes_missing_works"]["name_placeholder"], 1)
            self.assertEqual(stats["works_missing"]["imdb"], 1)


class CompareAndCliTests(unittest.TestCase):
    def test_compare_only_reports_changes(self):
        old = {"works": 2, "episodes": 10,
               "episodes_missing": {"rating": 5, "plot": 3},
               "episodes_missing_works": {"rating": 2},
               "works_missing": {"imdb": 4}}
        new = {"works": 2, "episodes": 10,
               "episodes_missing": {"rating": 4, "plot": 3},
               "episodes_missing_works": {"rating": 2},
               "works_missing": {"imdb": 5}}
        rows = gaps.compare(old, new)
        self.assertEqual(rows, [
            ("episodes_missing.rating", 5, 4, -1),
            ("works_missing.imdb", 4, 5, 1),
        ])

    def test_format_report_contains_every_metric(self):
        stats = gaps.audit_catalog({"works": []}, _P("."))
        text = gaps.format_report(stats)
        for key in ("rating", "plot", "thumb", "aired", "name_placeholder",
                    "tmdb", "imdb", "cast", "fanart", "poster"):
            self.assertIn(key, text)

    def test_main_json_and_compare(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _P(tmp)
            write_catalog(root, [make_work(root, "动漫/x", title="X", seasons=[
                {"season": 1, "episodes": [{"ep": 1, "name": "第1集"}]}])])
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = gaps.main(["--root", str(root), "--json"])
            self.assertEqual(rc, 0)
            snapshot = json.loads(buf.getvalue())
            self.assertEqual(snapshot["works"], 1)

            old_path = root / "old.json"
            old_path.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
            # 补一个 imdb，期望 compare 报出 -1
            snapshot["works_missing"]["imdb"] = 0
            write_catalog(root, [make_work(root, "动漫/x", title="X", imdb="tt" "7654321",
                                          seasons=[{"season": 1, "episodes": [
                                              {"ep": 1, "name": "第1集"}]}])])
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = gaps.main(["--root", str(root), "--compare", str(old_path)])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("works_missing.imdb", out)
            self.assertIn("(-1)", out)


if __name__ == "__main__":
    unittest.main()
