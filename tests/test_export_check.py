import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from check_output import check, main


def source(name, url):
    return {
        "bookSourceName": name, "bookSourceUrl": url, "bookSourceType": 0,
        "enabled": True, "enabledExplore": True,
        "searchUrl": "/s?q={{key}}",
        "ruleSearch": {"bookList": "li", "name": "a@text", "bookUrl": "a@href"},
        "ruleToc": {"chapterList": "li", "chapterName": "a@text", "chapterUrl": "a@href"},
        "ruleContent": {"content": ".content@text"},
    }


class ExportCheckTests(unittest.TestCase):
    def write_fixture(self, tmp, sources, passed_ids=None):
        root = Path(tmp)
        (root / "dist").mkdir()
        (root / "reports").mkdir()
        (root / "dist" / "legado-free-text-sources.json").write_text(
            json.dumps(sources, ensure_ascii=False), encoding="utf-8")
        items = []
        for i, s in enumerate(sources):
            items.append({
                "candidate_id": f"c{i}", "bookSourceUrl": s["bookSourceUrl"],
                "bookSourceName": s["bookSourceName"], "canonical_site_key": "x",
                "evidence": {
                    "access_path": "search",
                    "sampled_indices": [0, 10],
                    "samples": [
                        {"ok": True, "chapter_index": 0, "chars": 500},
                        {"ok": True, "chapter_index": 10, "chars": 600},
                    ],
                },
            })
        (root / "dist" / "legado-free-text-sources.meta.json").write_text(
            json.dumps({"count": len(sources), "items": items}, ensure_ascii=False), encoding="utf-8")
        results = {"results": [
            {"candidate_id": f"c{i}", "status": "passed", "access_path": "search"}
            for i in range(len(sources))
        ]}
        (root / "reports" / "verification_results.json").write_text(
            json.dumps(results), encoding="utf-8")
        return root

    def test_valid_export_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.write_fixture(tmp, [source("A", "https://a.example"), source("B", "https://b.example")])
            res = check(root)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["count"], 2)
            self.assertEqual(res["unique_normalized_sites"], 2)

    def test_artifact_safety_rejects_dynamic_url_leaks_but_preserves_subscription_rules(self):
        # Legitimate subscription rules may contain query templates/fragments.
        legitimate = source("A", "https://a.example#legit-fragment")
        with tempfile.TemporaryDirectory() as tmp:
            root = self.write_fixture(tmp, [legitimate])
            res = check(root)
            self.assertTrue(res["ok"], res)
            self.assertIn("legit-fragment", (root / "dist/legado-free-text-sources.json").read_text("utf-8"))
            meta_path = root / "dist/legado-free-text-sources.meta.json"
            meta = json.loads(meta_path.read_text("utf-8"))
            meta["items"][0]["source_url"] = (
                "https://feed-user:feed-pass@feed.example/list.json"
                "?token=ARTIFACT_QUERY_SENTINEL#ARTIFACT_FRAG_SENTINEL"
            )
            meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            (root / "reports/public_feeds.json").write_text(json.dumps({
                "feeds": [{"url": "https://feed.example/list.json?token=FEED_SECRET#FEED_FRAG"}]
            }), encoding="utf-8")
            (root / "reports/verification_report.md").write_text(
                "report https://feed.example/r?token=REPORT_SECRET#REPORT_FRAG\n",
                encoding="utf-8",
            )
            res = check(root)
            self.assertFalse(res["ok"])
            joined = " ".join(res["errors"])
            self.assertIn("source_url contains URL credentials", joined)
            self.assertIn("reports/public_feeds.json: contains URL query", joined)
            self.assertIn("reports/verification_report.md: contains URL query", joined)
            for secret in (
                "feed-user", "feed-pass", "ARTIFACT_QUERY_SENTINEL",
                "ARTIFACT_FRAG_SENTINEL", "FEED_SECRET", "REPORT_SECRET",
            ):
                self.assertNotIn(secret, joined)

            # Credentials embedded in an actual exported rule URL are rejected,
            # while ordinary query/fragment rules remain allowed.
            bad_export = source("B", "https://user:pass@b.example/path?token=EXPORT_SECRET#frag")
            with tempfile.TemporaryDirectory() as tmp2:
                root2 = self.write_fixture(tmp2, [bad_export])
                res2 = check(root2)
                self.assertFalse(res2["ok"])
                joined2 = " ".join(res2["errors"])
                self.assertIn("contains URL credentials", joined2)
                self.assertNotIn("user:pass", joined2)
                self.assertNotIn("EXPORT_SECRET", joined2)

    def test_www_m_wap_prefix_duplicates_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            dup = [source("W", "https://www.example.com/a"),
                   source("M", "https://m.example.com/b")]
            res = check(self.write_fixture(tmp, dup))
            self.assertFalse(res["ok"])
            self.assertTrue(any("duplicate" in e for e in res["errors"]))

    def test_disabled_or_bad_explore_flags_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            disabled = source("A", "https://a.example")
            disabled["enabled"] = False
            res = check(self.write_fixture(tmp, [disabled]))
            self.assertFalse(res["ok"])
            self.assertTrue(any("enabled must be true" in e for e in res["errors"]), res)
        with tempfile.TemporaryDirectory() as tmp:
            explore = {
                "bookSourceName": "E", "bookSourceUrl": "https://e.example",
                "bookSourceType": 0, "enabled": True, "enabledExplore": False,
                "exploreUrl": "分类::/list/{{page}}",
                "ruleExplore": {"bookList": "li", "name": "a@text", "bookUrl": "a@href"},
                "ruleToc": {"chapterList": "li", "chapterName": "a@text", "chapterUrl": "a@href"},
                "ruleContent": {"content": ".content@text"},
            }
            root = self.write_fixture(tmp, [explore])
            meta = json.loads((root / "dist" / "legado-free-text-sources.meta.json").read_text(encoding="utf-8"))
            meta["items"][0]["evidence"]["access_path"] = "explore"
            (root / "dist" / "legado-free-text-sources.meta.json").write_text(
                json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            rr = json.loads((root / "reports" / "verification_results.json").read_text(encoding="utf-8"))
            rr["results"][0]["access_path"] = "explore"
            (root / "reports" / "verification_results.json").write_text(
                json.dumps(rr), encoding="utf-8")
            res = check(root)
            self.assertFalse(res["ok"])
            self.assertTrue(any("enabledExplore=true" in e for e in res["errors"]), res)
            explore["enabledExplore"] = True
            with tempfile.TemporaryDirectory() as tmp2:
                root2 = self.write_fixture(tmp2, [explore])
                meta2 = json.loads((root2 / "dist" / "legado-free-text-sources.meta.json").read_text(encoding="utf-8"))
                meta2["items"][0]["evidence"]["access_path"] = "explore"
                (root2 / "dist" / "legado-free-text-sources.meta.json").write_text(
                    json.dumps(meta2, ensure_ascii=False), encoding="utf-8")
                rr2 = json.loads((root2 / "reports" / "verification_results.json").read_text(encoding="utf-8"))
                rr2["results"][0]["access_path"] = "explore"
                (root2 / "reports" / "verification_results.json").write_text(
                    json.dumps(rr2), encoding="utf-8")
                res2 = check(root2)
                self.assertTrue(res2["ok"], res2)

    def test_explore_access_path_missing_url_or_wrong_result_path_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            explore = {
                "bookSourceName": "E", "bookSourceUrl": "https://e.example",
                "bookSourceType": 0, "enabled": True, "enabledExplore": True,
                "ruleExplore": {"bookList": "li", "name": "a@text", "bookUrl": "a@href"},
                "ruleToc": {"chapterList": "li", "chapterName": "a@text", "chapterUrl": "a@href"},
                "ruleContent": {"content": ".content@text"},
            }
            root = self.write_fixture(tmp, [explore])
            meta = json.loads((root / "dist" / "legado-free-text-sources.meta.json").read_text(encoding="utf-8"))
            meta["items"][0]["evidence"]["access_path"] = "explore"
            (root / "dist" / "legado-free-text-sources.meta.json").write_text(
                json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            rr = json.loads((root / "reports" / "verification_results.json").read_text(encoding="utf-8"))
            rr["results"][0]["access_path"] = "explore"
            (root / "reports" / "verification_results.json").write_text(
                json.dumps(rr), encoding="utf-8")
            res = check(root)
            self.assertFalse(res["ok"])
            self.assertTrue(any("missing exploreUrl" in e for e in res["errors"]), res)
        with tempfile.TemporaryDirectory() as tmp:
            # enabledExplore=true cannot bypass a verification result for a different path.
            explore = {
                "bookSourceName": "E", "bookSourceUrl": "https://e.example",
                "bookSourceType": 0, "enabled": True, "enabledExplore": True,
                "exploreUrl": "分类::/list/{{page}}",
                "ruleExplore": {"bookList": "li", "name": "a@text", "bookUrl": "a@href"},
                "ruleToc": {"chapterList": "li", "chapterName": "a@text", "chapterUrl": "a@href"},
                "ruleContent": {"content": ".content@text"},
            }
            root = self.write_fixture(tmp, [explore])
            meta = json.loads((root / "dist" / "legado-free-text-sources.meta.json").read_text(encoding="utf-8"))
            meta["items"][0]["evidence"]["access_path"] = "explore"
            (root / "dist" / "legado-free-text-sources.meta.json").write_text(
                json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            res = check(root)
            self.assertFalse(res["ok"])
            self.assertTrue(any("access_path differs from verification result" in e for e in res["errors"]), res)

    def test_main_read_only_and_explicit_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.write_fixture(tmp, [source("A", "https://a.example")])
            report = root / "reports" / "export_validation.json"
            report.write_text("{\"sentinel\": true}\n", encoding="utf-8")
            before = report.read_bytes()
            with contextlib.redirect_stdout(io.StringIO()):
                rc = main(["--base-dir", tmp])
            self.assertEqual(rc, 0)
            self.assertEqual(report.read_bytes(), before)
            with contextlib.redirect_stdout(io.StringIO()):
                rc = main(["--base-dir", tmp, "--write"])
            self.assertEqual(rc, 0)
            written = json.loads(report.read_text(encoding="utf-8"))
            self.assertTrue(written["ok"])
            self.assertEqual(written["count"], 1)

    def test_missing_verification_results_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.write_fixture(tmp, [source("A", "https://a.example")])
            (root / "reports" / "verification_results.json").unlink()
            res = check(root)
            self.assertFalse(res["ok"])
            self.assertTrue(any("missing verification results" in e for e in res["errors"]), res)
        with tempfile.TemporaryDirectory() as tmp:
            root = self.write_fixture(tmp, [source("A", "https://a.example")])
            rr = json.loads((root / "reports" / "verification_results.json").read_text(encoding="utf-8"))
            rr["results"][0]["status"] = "failed"
            (root / "reports" / "verification_results.json").write_text(
                json.dumps(rr), encoding="utf-8")
            res = check(root)
            self.assertFalse(res["ok"])
            self.assertTrue(any("not a passed verification result" in e for e in res["errors"]), res)

    def test_duplicate_site_and_js_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            dup = [source("A", "https://a.example/x"), source("B", "http://A.EXAMPLE:80/y")]
            root = self.write_fixture(tmp, dup)
            res = check(root)
            self.assertFalse(res["ok"])
            self.assertTrue(any("duplicate" in e for e in res["errors"]))
        with tempfile.TemporaryDirectory() as tmp:
            bad = source("A", "https://a.example")
            bad["ruleContent"] = {"content": "@js:1"}
            root = self.write_fixture(tmp, [bad])
            res = check(root)
            self.assertFalse(res["ok"])
            self.assertTrue(any("JS" in e for e in res["errors"]))


if __name__ == "__main__":
    unittest.main()
