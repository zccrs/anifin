import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import engine

RSS = b"""<?xml version="1.0"?><rss><channel><item>
<title>[Test] Demo - 01 [1080p]</title><link>https://example.test/a.torrent</link>
<enclosure url="https://example.test/a.torrent" /></item></channel></rss>"""


class SourceTest(unittest.TestCase):
    def test_mikan_base_url(self):
        seen = {}
        def fake_get(url, **kw):
            seen["url"] = url
            return RSS
        with patch.object(engine, "_get", fake_get):
            items = engine.mikan_search("测试番", base_url="https://mikanime.tv")
        self.assertEqual(len(items), 1)
        self.assertTrue(seen["url"].startswith("https://mikanime.tv/RSS/Search?searchstr="))

    def test_nyaa_base_url(self):
        seen = {}
        def fake_get(url, **kw):
            seen["url"] = url
            return RSS
        with patch.object(engine, "_get", fake_get):
            items = engine.nyaa_search("demo", base_url="https://nyaa.land")
        self.assertEqual(len(items), 1)
        self.assertTrue(seen["url"].startswith("https://nyaa.land/?page=rss&q="))

    def test_custom_rss_query_template(self):
        seen = []
        def fake_get(url, **kw):
            seen.append(url)
            return RSS
        with patch.object(engine, "_get", fake_get):
            items = engine.rss_search("测试 番", "https://mirror.test/rss?q={query}", label="镜像")
            items2 = engine.rss_search("abc", "https://mirror.test/rss", label="镜像")
        self.assertEqual(len(items), 1)
        self.assertEqual(len(items2), 1)
        self.assertIn("q=%E6%B5%8B%E8%AF%95%20%E7%95%AA", seen[0])
        self.assertTrue(seen[1].startswith("https://mirror.test/rss?q=abc"))

    def test_dmhy_and_acg_rip_urls(self):
        urls = []
        def fake_get(url, **kw):
            urls.append(url)
            return RSS
        with patch.object(engine, "_get", fake_get):
            self.assertEqual(len(engine.dmhy_search("测试", base_url="https://www.dmhy.org")), 1)
            self.assertEqual(len(engine.acg_rip_search("测试", base_url="https://acg.rip")), 1)
        self.assertTrue(urls[0].startswith("https://www.dmhy.org/topics/rss/rss.xml?keyword="))
        self.assertTrue(urls[1].startswith("https://acg.rip/.xml?term="))

    def test_magnet_enclosure_infohash(self):
        rss = b"""<rss><channel><item><title>[Group] Demo - 01</title>
        <enclosure url="magnet:?xt=urn:btih:RZHII4NSE3RRD233HN3UO3XMPA2AKLN5&amp;dn=x" type="application/x-bittorrent" />
        </item></channel></rss>"""
        items = engine._rss_items(rss)
        self.assertEqual(len(items), 1)
        self.assertEqual(len(items[0]["infohash"]), 40)

    def test_atom_enclosure(self):
        atom = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
        <title>Demo - 01</title><link rel="alternate" href="https://example.test/view"/>
        <link rel="enclosure" href="magnet:?xt=urn:btih:0123456789012345678901234567890123456789"/>
        <updated>2026-01-01T00:00:00Z</updated></entry></feed>"""
        item = engine._rss_items(atom)[0]
        self.assertEqual(item["title"], "Demo - 01")
        self.assertEqual(item["infohash"], "0123456789012345678901234567890123456789")
        self.assertTrue(item["torrent"].startswith("magnet:"))

    def test_collect_sources_queries_all_enabled_with_urls(self):
        urls = []
        def fake_get(url, **kw):
            urls.append(url)
            return RSS
        with patch.object(engine, "_get", fake_get):
            items = engine.collect_sources({}, "demo", [], log=lambda m: None)
        self.assertEqual(len(items), 6)
        joined = " ".join(urls)
        self.assertIn("mikanime.tv/RSS/Search", joined)
        self.assertIn("dmhy.org/topics/rss", joined)
        self.assertIn("acg.rip/.xml?term", joined)
        self.assertIn("nyaa.si/?page=rss", joined)

    def test_source_helpers(self):
        cfg = {"sources": {"mikan": {"enabled": False, "base_url": "https://m.example/"},
                           "nyaa": {"base_url": "https://n.example"}}}
        self.assertFalse(engine.source_enabled(cfg, "mikan"))
        self.assertTrue(engine.source_enabled(cfg, "nyaa"))
        self.assertEqual(engine.source_base(cfg, "mikan", "x"), "https://m.example")
        self.assertEqual(engine.source_base(cfg, "nyaa", "x"), "https://n.example")
        self.assertEqual(engine.source_base(cfg, "missing", "https://d.example"), "https://d.example")


if __name__ == "__main__":
    unittest.main()
