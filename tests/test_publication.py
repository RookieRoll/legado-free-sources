import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import discover
from legado_audit.publication import endpoints, excluded, flagged, select
from prepare_release import sites


def row(host, target="reader.example", name="Reader"):
    url = "https://" + target
    return ({"bookSourceUrl": "https://" + host, "bookSourceName": name},
            {"canonical_site_key": host, "stability_score": 1,
             "evidence": {"book_url": url, "toc_url": url, "samples": [{"final_url": url}]}})


class PublicationTests(unittest.TestCase):
    def test_timeout_is_not_an_age_rating(self):
        self.assertFalse(flagged("Error: Timed out waiting for 180000 ms"))
        self.assertTrue(flagged("R18"))
        self.assertTrue(flagged("r 18小说"))

    def test_genre_flags(self):
        for label in ("🔞", "🈲", "１８禁", "R-18", "BL小说", "耽 美", "高H", "男男", "成人"):
            with self.subTest(label=label):
                self.assertTrue(flagged(label))
        self.assertFalse(flagged("速读谷520"))

    def test_same_chapter_site_prefers_direct_entry(self):
        direct = row("reader.example")
        self.assertEqual(select([row("alias.example"), direct], []), ([direct], 2))

    def test_missing_historical_stability_score_still_selects_with_lowest_rank(self):
        direct = row("reader.example")
        missing = row("alias.example")
        missing[1].pop("stability_score")
        self.assertEqual(select([missing, direct], []), ([direct], 2))
        only = row("only.example")
        only[1].pop("stability_score")
        self.assertEqual(select([only], []), ([only], 1))

    def test_tagged_alias_blocks_site(self):
        rows = [row("alias.example", name="🔞"), row("reader.example")]
        self.assertEqual(select(rows, [])[0], [])
        self.assertEqual(select(rows[1:], [{"name": "BL小说", "site_key": "reader.example"}])[0], [])

    def test_discovery_menu_and_book(self):
        s, m = row("reader.example")
        self.assertTrue(excluded(dict(s, exploreUrl="耽美::/books/"), m))
        m["evidence"]["book_title"] = "R18"
        self.assertTrue(excluded(s, m))

    def test_seed_fetch_and_preservation(self):
        spec = {"url": "https://example.org", "repo": "r", "file": "a", "cache": "cache/a"}
        with tempfile.TemporaryDirectory() as tmp, patch.object(discover, "RAW_UPSTREAM_FILES", [spec]), \
                patch.object(discover, "http_request") as request:
            request.return_value = dict(ok=True, truncated=False, body=b"\xef\xbb\xbf[{}]")
            discover.fetch_seeds(Path(tmp), True)
            request.return_value = dict(ok=False)
            discover.fetch_seeds(Path(tmp), True)
            self.assertEqual((Path(tmp) / "cache/a").read_bytes(), b"[{}]")

    def test_published_snapshot(self):
        data = json.loads((ROOT / "dist/legado-free-text-sources.json").read_bytes())
        items = json.loads((ROOT / "dist/legado-free-text-sources.meta.json").read_bytes())["items"]
        self.assertTrue(data)
        hosts = set()
        for source, meta in zip(data, items, strict=True):
            self.assertFalse(excluded(source, meta))
            self.assertEqual(len(endpoints(meta)), 1)
            self.assertFalse(hosts & endpoints(meta))
            hosts.update(endpoints(meta))
        self.assertEqual((ROOT / "SITES.md").read_text("utf8"), sites(items))
