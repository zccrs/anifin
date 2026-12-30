import hashlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import danmu_plugin


class _Response:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit=-1):
        return self.body


class DanmuPluginTest(unittest.TestCase):
    def test_default_server_url_uses_reachable_https_endpoint(self):
        self.assertEqual(danmu_plugin.DEFAULT_SERVER_URL, "https://danmu-api.zccrs.heiyu.space")
        self.assertEqual(
            danmu_plugin.validate_settings({"enabled": True})["server_url"],
            "https://danmu-api.zccrs.heiyu.space",
        )

    def test_validate_settings_normalizes_platforms_and_rejects_bad_url(self):
        got = danmu_plugin.validate_settings({
            "enabled": True,
            "server_url": "http://danmu.example:9321/token/",
            "allowed_platforms": " BILIBILI1, qq ",
        })
        self.assertEqual(got, {"enabled": True, "server_url": "http://danmu.example:9321/token",
                               "allowed_platforms": "bilibili1,qq"})
        for url in ("ftp://danmu.example", "http://danmu.example?q=x", "http://bad host"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                danmu_plugin.validate_settings({"server_url": url})

    def test_install_and_write_plugin_xml(self):
        dll = b"fake danmu plugin assembly"
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as bundle:
            bundle.writestr(danmu_plugin.PLUGIN_DLL, dll)
        archive = out.getvalue()
        with tempfile.TemporaryDirectory() as td:
            plugins = Path(td) / "plugins"
            config = plugins / "configurations" / danmu_plugin.CONFIG_NAME
            with patch.object(danmu_plugin, "PLUGIN_MD5", hashlib.md5(archive).hexdigest()), \
                    patch.object(danmu_plugin.urllib.request, "urlopen", return_value=_Response(archive)):
                first = danmu_plugin.sync({"enabled": True, "server_url": "http://danmu:9321",
                                           "allowed_platforms": "bilibili1,qq"}, plugins, config)
                second = danmu_plugin.sync({"enabled": True, "server_url": "http://danmu:9321",
                                            "allowed_platforms": "bilibili1,qq"}, plugins, config)
            plugin_dir = plugins / danmu_plugin.PLUGIN_DIR_NAME
            self.assertTrue(first["installed"])
            self.assertTrue(first["changed"])
            self.assertFalse(second["changed"])
            self.assertEqual((plugin_dir / danmu_plugin.PLUGIN_DLL).read_bytes(), dll)
            self.assertEqual(json.loads((plugin_dir / "meta.json").read_text())["guid"],
                             danmu_plugin.PLUGIN_GUID)
            root = danmu_plugin.ET.parse(config).getroot()
            tags = [x.tag for x in root]
            self.assertLess(tags.index("DownloadOption"), tags.index("DanmuApi"))
            self.assertLess(tags.index("DanmuApi"), tags.index("Scrapers"))
            api = root.find("DanmuApi")
            self.assertEqual(api.findtext("ServerUrl"), "http://danmu:9321")
            self.assertEqual(api.findtext("AllowedPlatforms"), "bilibili1,qq")
            scraper = next(x for x in root.findall("./Scrapers/Scraper") if x.findtext("Name") == "弹幕API")
            self.assertEqual(scraper.findtext("Enable"), "true")
            self.assertEqual(root.findtext("./DownloadOption/EnableAutoDownload"), "false")

    def test_disabled_setting_disables_existing_scraper_without_download(self):
        with tempfile.TemporaryDirectory() as td:
            plugins = Path(td) / "plugins"
            plugin_dir = plugins / danmu_plugin.PLUGIN_DIR_NAME
            plugin_dir.mkdir(parents=True)
            (plugin_dir / danmu_plugin.PLUGIN_DLL).write_bytes(b"already installed")
            config = plugins / "configurations" / danmu_plugin.CONFIG_NAME
            with patch.object(danmu_plugin.urllib.request, "urlopen", side_effect=AssertionError("download")):
                result = danmu_plugin.sync({"enabled": False, "server_url": "http://danmu:9321"},
                                           plugins, config)
            self.assertTrue(result["changed"])
            root = danmu_plugin.ET.parse(config).getroot()
            scraper = next(x for x in root.findall("./Scrapers/Scraper") if x.findtext("Name") == "弹幕API")
            self.assertEqual(scraper.findtext("Enable"), "false")
            self.assertEqual(root.findtext("./DownloadOption/EnableAutoDownload"), "false")


if __name__ == "__main__":
    unittest.main()
