import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import seasons
import meta_refresh as M
import meta_resolver as MR


class MetadataPathsTest(unittest.TestCase):
    def test_quarter_nfo_escapes_titles_and_genres(self):
        xml = seasons._nfo("A & B", 2024, {"id": 1, "name": "X < Y", "summary": "a ]]> b",
                          "tags": [{"name": "Science & Fiction"}]})
        root = ET.fromstring(xml)
        self.assertEqual(root.findtext("title"), "A & B")
        self.assertEqual(root.findtext("originaltitle"), "X < Y")
        self.assertEqual(root.findtext("genre"), "Science & Fiction")

    def test_refresh_retries_and_writes_valid_nfo(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "动漫/季度/A & B (2024)"
            folder.mkdir(parents=True)
            with patch.object(M.bgm, "search", side_effect=[OSError("temporary"), [
                {"id": 1, "name": "A & B", "name_origin": "X < Y"}]]), \
                 patch.object(M.bgm, "subject", return_value={"name_origin": "X < Y"}), \
                 patch.object(M.time, "sleep"):
                status, _ = M.refresh_work(tmp, "动漫/季度/A & B (2024)", log=lambda _: None)
            self.assertEqual(status, "ok")
            root = ET.parse(folder / "tvshow.nfo").getroot()
            self.assertEqual(root.findtext("title"), "A & B")
            self.assertEqual(root.findtext("originaltitle"), "X < Y")

    def test_resolver_mapping_wins_over_title_search(self):
        with tempfile.TemporaryDirectory() as tmp:
            rel = "动漫/2026年-春季番/冰之城墙 (2026) {tmdb-283428}"
            folder = Path(tmp) / rel
            folder.mkdir(parents=True)
            with patch.object(MR, "resolve", return_value={
                    "status": "ok", "reason": "unique_match", "bangumi_subject": 480368}), \
                 patch.object(M.bgm, "search") as search, \
                 patch.object(M.bgm, "subject",
                              return_value={"name_origin": "氷の城壁", "summary": "x"}) as subject:
                status, _ = M.refresh_work(tmp, rel, log=lambda _: None)
            self.assertEqual(status, "ok")
            search.assert_not_called()
            subject.assert_called_once_with(480368)
            root = ET.parse(folder / "tvshow.nfo").getroot()
            self.assertEqual(root.findtext("bangumiid"), "480368")
            self.assertEqual(root.findtext("tmdbid"), "283428")

    def test_nfo_tmdb_id_used_when_dir_has_no_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            rel = "动漫/季度/A & B (2024)"
            folder = Path(tmp) / rel
            folder.mkdir(parents=True)
            (folder / "tvshow.nfo").write_text(
                "<tvshow><tmdbid>900001</tmdbid><bangumiid></bangumiid></tvshow>", encoding="utf-8")
            with patch.object(MR, "resolve", return_value={
                    "status": "ok", "reason": "unique_match", "bangumi_subject": 500001}) as res, \
                 patch.object(M.bgm, "search") as search, \
                 patch.object(M.bgm, "subject", return_value={"name_origin": "X < Y"}):
                status, _ = M.refresh_work(tmp, rel, log=lambda _: None)
            self.assertEqual(status, "ok")
            res.assert_called_once()
            self.assertEqual(res.call_args[0][0], "900001")
            search.assert_not_called()
            self.assertEqual(ET.parse(folder / "tvshow.nfo").getroot().findtext("bangumiid"), "500001")

    def test_resolver_ambiguous_or_low_falls_back_to_title_search(self):
        for status in ("ambiguous", "low_confidence"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                rel = "动漫/季度/A & B (2024)"
                folder = Path(tmp) / rel
                folder.mkdir(parents=True)
                (folder / "tvshow.nfo").write_text(
                    "<tvshow><tmdbid>900002</tmdbid></tvshow>", encoding="utf-8")
                with patch.object(MR, "resolve", return_value={
                        "status": status, "reason": "multiple_bangumi_candidates",
                        "bangumi_subject": None}), \
                     patch.object(M.bgm, "search", return_value=[
                         {"id": 7, "name": "A & B", "name_origin": "X < Y"}]) as search, \
                     patch.object(M.bgm, "subject", return_value={"name_origin": "X < Y"}) as subject:
                    got, _ = M.refresh_work(tmp, rel, log=lambda _: None)
                self.assertEqual(got, "ok")
                search.assert_called_once()
                subject.assert_called_once_with(7)
                self.assertEqual(
                    ET.parse(folder / "tvshow.nfo").getroot().findtext("bangumiid"), "7")

    def test_resolver_error_falls_back_to_title_search(self):
        with tempfile.TemporaryDirectory() as tmp:
            rel = "动漫/季度/A & B (2024) {tmdb-900003}"
            folder = Path(tmp) / rel
            folder.mkdir(parents=True)
            with patch.object(MR, "resolve", side_effect=RuntimeError("broken")), \
                 patch.object(M.bgm, "search", return_value=[
                     {"id": 8, "name": "A & B", "name_origin": "X < Y"}]), \
                 patch.object(M.bgm, "subject", return_value={"name_origin": "X < Y"}):
                status, _ = M.refresh_work(tmp, rel, log=lambda _: None)
            self.assertEqual(status, "ok")
            self.assertEqual(ET.parse(folder / "tvshow.nfo").getroot().findtext("bangumiid"), "8")

    def test_resolve_bangumi_id_only_accepts_high_confidence(self):
        self.assertEqual(M.resolve_bangumi_id(""), ("", "no_tmdb"))
        self.assertEqual(M.resolve_bangumi_id("abc"), ("", "no_tmdb"))
        with patch.object(MR, "resolve", return_value={
                "status": "ok", "reason": "sources_agree", "bangumi_subject": "123"}):
            self.assertEqual(M.resolve_bangumi_id("123"), ("123", "resolver_ok:sources_agree"))
        for status in ("ambiguous", "low_confidence", "unmapped"):
            with self.subTest(status=status), patch.object(MR, "resolve", return_value={
                    "status": status, "reason": "r", "bangumi_subject": "123"}):
                sid, why = M.resolve_bangumi_id("123")
                self.assertEqual(sid, "")
                self.assertTrue(why.startswith("resolver_" + status))
        with patch.object(MR, "resolve", return_value={
                "status": "ok", "reason": "unique_match", "bangumi_subject": None}):
            self.assertEqual(M.resolve_bangumi_id("123"), ("", "resolver_no_bangumi"))
        with patch.object(MR, "resolve", side_effect=RuntimeError("boom")):
            sid, why = M.resolve_bangumi_id("123")
            self.assertEqual(sid, "")
            self.assertTrue(why.startswith("resolver_error:"))


if __name__ == "__main__":
    unittest.main()
