import gzip
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from web_sources import PayloadTooLarge, miao_links, unpack
from prepare_release import fix_sudugu


class PublicSourceTests(unittest.TestCase):
    def test_only_reading_imports(self):
        page = ('<h1>文库</h1><a href="yuedu://booksource/importonline?src=https://example.org/s">导入</a>'
                '<h1>其它</h1><a href="https://example.com/ad">广告</a>')
        client = Mock()
        client.fetch.return_value = SimpleNamespace(text=page)
        self.assertEqual(miao_links(client), {"https://example.org/s": "文库"})

    def test_plain_bom_and_gzip(self):
        data = [{"bookSourceName": "测试"}]
        raw = json.dumps(data).encode("utf-8-sig")
        for payload in (raw, gzip.compress(raw)):
            self.assertEqual(unpack(payload), data)
        self.assertEqual(unpack(b"[]"), [])
        self.assertEqual(unpack(gzip.compress(b"[]")), [])

    def test_over_limit_plain_or_gzip_payload_raises_instead_of_empty_array(self):
        over_limit = b" " * 25_000_001 + b"[]"
        with self.assertRaises(PayloadTooLarge):
            unpack(over_limit)
        compressed = gzip.compress(over_limit, compresslevel=1)
        self.assertLessEqual(len(compressed), 25_000_000)
        with self.assertRaises(PayloadTooLarge):
            unpack(compressed)

    def test_direct_search_and_pagination(self):
        rule = dict(bookSourceUrl="https://www.sudugu.org/", ruleContent={}, ruleSearch={}, ruleToc={})
        self.assertTrue(fix_sudugu(rule))
        self.assertEqual(rule["bookSourceUrl"], "https://www.sudugu520.com/")
        self.assertIn("下一页", rule["ruleContent"]["nextContentUrl"])
        self.assertNotIn("下一章", rule["ruleContent"]["nextContentUrl"])

    def test_excluded_domains_absent(self):
        from legado_audit.publication import endpoints
        from legado_audit.sites import site_key
        banned = set((ROOT / "tools/excluded_sites.txt").read_text("utf8").splitlines())
        for meta in json.loads((ROOT / "dist/legado-free-text-sources.meta.json").read_bytes())["items"]:
            self.assertFalse((endpoints(meta) | {site_key(meta["bookSourceUrl"])}) & banned)
        for sample in json.loads((ROOT / "reports/xiangse.json").read_bytes())["sites"].values():
            self.assertNotIn(site_key(sample["domain"]), banned)
