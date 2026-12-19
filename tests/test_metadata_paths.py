import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import seasons
import meta_refresh as M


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


if __name__ == "__main__":
    unittest.main()
