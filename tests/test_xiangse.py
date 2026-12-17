import hashlib
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from xiangse import SITES, template


class XiangseTests(unittest.TestCase):
    def test_file_matches_verified_package(self):
        report = json.loads((ROOT / "reports/xiangse.json").read_bytes())
        data = (ROOT / "dist/xiangse-text.xbs").read_bytes()
        self.assertEqual(hashlib.sha256(data).hexdigest(), report["sha256"])
        self.assertGreater(report["count"], 0)
        self.assertEqual(report["count"], len(report["sites"]))
        for name, details in report["sites"].items():
            self.assertIn(details["domain"], SITES)
            rule = template(details["domain"], "0")
            self.assertEqual(rule["sourceName"], name)
            self.assertEqual(rule["sourceType"], "text")
            if "searchBook" in rule:
                self.assertIn("%@keyWord", rule["searchBook"]["requestInfo"])
            else:
                self.assertTrue(rule["bookWorld"])
                for category, action in rule["bookWorld"].items():
                    self.assertTrue(category)
                    self.assertEqual(action["actionID"], "bookWorld")
                    self.assertTrue(action["requestInfo"].startswith(rule["sourceUrl"]+"/"))
                    self.assertNotIn("%@keyWord", action["requestInfo"])
                    self.assertNotIn("{{", action["requestInfo"])
                    if "%@pageIndex" in action["requestInfo"]:
                        self.assertNotIn("%@", action["requestInfo"].replace("%@pageIndex","1"))
            self.assertGreater(details["matches"], 0)
            samples = details["samples"]
            self.assertEqual(len(set(s["sha256"] for s in samples)), 2)
            self.assertGreater(samples[-1]["index"], samples[0]["index"])

    def test_next_page_never_asks_for_next_chapter(self):
        for domain in SITES:
            contents = template(domain, "0")["chapterContent"]
            self.assertIn("下一页", contents["nextPageUrl"])
            self.assertNotIn("下一章", contents["nextPageUrl"])

    def test_distinct_domains_and_routes(self):
        report = json.loads((ROOT / "reports/xiangse.json").read_bytes())
        hosts = set()
        for sample in report["sites"].values():
            host = sample["domain"]
            self.assertNotIn(host, hosts)
            hosts.add(host)
            rule = template(host, "0")
            self.assertEqual("search" if "searchBook" in rule else "discovery", sample["route"])
            self.assertTrue(all(v["characters"] >= 180 for v in sample["samples"]))
            self.assertGreaterEqual(sample["samples"][-1]["index"], sample["chapters"]//2)

    def test_directory_transforms_match_verified_pages(self):
        from urllib.parse import urlsplit
        from xiangse_extra import EXTRA, directory
        meta = json.loads((ROOT / "dist/legado-free-text-sources.meta.json").read_bytes())
        for item in meta["items"]:
            e = item["evidence"]
            host = urlsplit(e["book_url"]).hostname
            if host in EXTRA:
                with self.subTest(host=host):
                    self.assertEqual(directory(host,e["book_url"]), e["toc_url"])
