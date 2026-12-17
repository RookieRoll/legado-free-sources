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
                self.assertIn("%@pageIndex", rule["bookWorld"]["玄幻"]["requestInfo"])
            self.assertGreater(details["matches"], 0)
            samples = details["samples"]
            self.assertEqual(len(set(s["sha256"] for s in samples)), 2)
            self.assertGreater(samples[-1]["index"], samples[0]["index"])

    def test_next_page_never_asks_for_next_chapter(self):
        for domain in SITES:
            contents = template(domain, "0")["chapterContent"]
            self.assertIn("下一页", contents["nextPageUrl"])
            self.assertNotIn("下一章", contents["nextPageUrl"])
