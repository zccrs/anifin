import base64
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import community as G


class ReportTests(unittest.TestCase):
    def report(self):
        return {"category": "poster", "target": "作品海报", "actual": "海报错误",
                "expected": "使用官方海报", "sources": ["https://example.org/source"],
                "evidence": [{"name": "proof.png", "content": base64.b64encode(b"\x89PNG\r\n\x1a\nexample").decode()}]}

    def test_report_validation_and_machine_record(self):
        report = G._report(self.report())
        digest = report["evidence"][0]["sha256"]
        body = G._report_body("原因", report, links={digest: "https://example.org/proof.png"})
        record = json.loads(body.split("```json\n")[1].split("\n```")[0])
        self.assertEqual(record["schema"], "anifin.correction.v1")
        self.assertEqual(record["evidence"][0]["sha256"], digest)
        self.assertIn("![证据图片 1]", body)
        for changes in ({"actual": ""}, {"target": ""}, {"sources": ["http://example.org"]},
                        {"sources": [], "evidence": []}, {"evidence": [{"name": "bad.png", "content": "bad"}]}):
            with self.assertRaises(ValueError):
                G._report(dict(self.report(), **changes))

    def test_work_listing_restricts_paths(self):
        work = "动漫/2022年-冬季番/作品 (2022)"
        def api(path, token):
            if "/Season%2001?" in path:
                return [{"name": "Test - S01E01.nfo", "type": "file"},
                        {"name": "secret.strm", "type": "file"}]
            return [{"name": "poster.webp", "type": "file"},
                    {"name": "Season 01", "type": "dir"}, {"name": "../escape", "type": "file"}]
        with patch.object(G, "_account", return_value={"token": "t"}), \
             patch.object(G, "_head", return_value=("master", "head")), patch.object(G, "api", side_effect=api):
            files = G.list_work_files("u", work)["files"]
            self.assertEqual(len(files), 2)
            self.assertTrue(any(p.endswith("S01E01.nfo") for p in files))
            with self.assertRaises(ValueError):
                G.list_work_files("u", "../bad/path")
