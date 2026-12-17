import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from legado_audit.pipeline import (
    analyze_candidates, derive_alias_map, sanitize_source,
    select_best_per_site, select_sites_for_verification, site_priority,
    stability_score,
)


def raw_rec(name, url, extra=None, repo="speauty/legado.sources", i=0):
    src = {
        "bookSourceName": name, "bookSourceUrl": url, "bookSourceType": 0,
        "searchUrl": "/s?q={{key}}",
        "ruleSearch": {"bookList": "li", "name": "a@text", "bookUrl": "a@href"},
        "ruleToc": {"chapterList": "li", "chapterName": "a@text", "chapterUrl": "a@href"},
        "ruleContent": {"content": ".content@text"},
    }
    if extra:
        src.update(extra)
    return {
        "candidate_id": f"c_{repo.split('/')[0]}_{i}_{name}", "source": src,
        "repo": repo, "file": "test.json", "source_url": "https://example.test/test.json",
        "license": "test", "retrieved_at": "2026-01-01T00:00:00Z", "raw_index": i,
    }


def passed_entry(cid, site="example.com", repo="speauty/legado.sources", chars=500,
                 chapters=50, late_ok=True, path="search"):
    return {
        "candidate_id": cid, "name": cid, "bookSourceUrl": f"https://{site}",
        "site_key": site, "eligible": True, "status": "passed", "category": "ok",
        "reason_code": "passed", "reason": "ok", "repo": repo, "file": "test.json",
        "source_url": "https://example.test", "license": "test",
        "retrieved_at": "2026-01-01T00:00:00Z", "access_path": path,
        "started_at": "2026-01-01T00:00:00Z",
        "http_stats": {"requests": 5, "errors": 0},
        "evidence": {
            "access_path": path, "book_title": "Book", "author": "Author",
            "book_url": f"https://{site}/book", "toc_url": f"https://{site}/toc",
            "chapter_count": chapters, "sampled_indices": [0, max(1, chapters - 1)],
            "samples": [
                {"chapter_index": 0, "chars": chars, "cjk": 300, "ok": True, "sha256": "a" * 64},
                {"chapter_index": max(1, chapters - 1), "chars": chars if late_ok else 50,
                 "cjk": 300, "ok": late_ok, "sha256": "b" * 64},
            ],
            "redirects": [],
        },
    }


class PipelineTests(unittest.TestCase):
    def test_prefilter_non_text_and_invalid(self):
        recs = [
            raw_rec("Good", "https://good.example", i=0),
            raw_rec("Audio", "https://audio.example", {"bookSourceType": 1}, i=1),
            raw_rec("Comic", "https://comic.example", {"bookSourceType": 2}, i=2),
            raw_rec("漫画站点", "https://manga.example", i=3),
            raw_rec("Local", "http://127.0.0.1:18921", i=4),
            raw_rec("Missing", "", i=5),
            raw_rec("JS Source", "https://js.example",
                    {"ruleContent": {"content": "@js:1"}}, i=6),
            raw_rec("No Rule", "https://norule.example",
                    {"ruleToc": {}}, i=7),
        ]
        out = analyze_candidates(recs, {})
        self.assertEqual(out["stats"]["raw_candidates_total"], 8)
        self.assertEqual(out["stats"]["prefilter_rejected_total"], 5)
        reasons = out["stats"]["prefilter_reasons"]
        self.assertEqual(reasons.get("non_text_type"), 2)
        self.assertEqual(reasons.get("non_text_keyword"), 1)
        self.assertEqual(reasons.get("invalid_url"), 1)
        self.assertEqual(reasons.get("missing_fields"), 1)
        statuses = {e["name"]: e["status"] for e in out["audit"].values()}
        self.assertEqual(statuses["Good"], "unverified")
        self.assertEqual(statuses["JS Source"], "unsupported")
        self.assertEqual(statuses["No Rule"], "failed")
        self.assertEqual(out["stats"]["pending_candidates"], 1)

    def test_all_candidates_for_site_selected_or_skipped_together(self):
        sites = {
            "a.example": {"pending": [{"repo": "luanmuc/legado-book-sources"}]},
            "b.example": {"pending": [{"repo": "speauty/legado.sources"}]},
            "c.example": {"pending": [{"repo": "speauty/legado.sources"},
                                      {"repo": "luanmuc/legado-book-sources"}]},
        }
        self.assertEqual(site_priority("b.example", sites["b.example"]) <
                         site_priority("a.example", sites["a.example"]), True)
        selected, skipped = select_sites_for_verification(sites, max_sites=2, max_candidates=5)
        self.assertEqual(selected, ["b.example", "c.example"])
        self.assertEqual(skipped, ["a.example"])
        selected2, skipped2 = select_sites_for_verification(sites, max_sites=2, max_candidates=2)
        # c.example needs 2 slots and cannot be partially tested; a.example fits after it is skipped.
        self.assertEqual(selected2, ["b.example", "a.example"])
        self.assertIn("c.example", skipped2)

    def test_fallback_when_first_candidate_fails_and_unique_export(self):
        audit = {
            "c1": {**passed_entry("c1"), "status": "failed", "category": "parse",
                   "reason_code": "search_empty", "reason": "no result"},
            "c2": passed_entry("c2"),
            "c3": passed_entry("c3", site="other.example"),
        }
        sources = {
            "c1": raw_rec("Fail", "https://example.com", i=1)["source"],
            "c2": raw_rec("Pass", "https://example.com", i=2)["source"],
            "c3": raw_rec("Other", "https://other.example", i=3)["source"],
        }
        sel = select_best_per_site(audit, sources, {}, {})
        self.assertEqual(len(sel["export"]), 2)
        self.assertEqual({m["candidate_id"] for m in sel["export_meta"]}, {"c2", "c3"})
        ex = next(m for m in sel["export_meta"] if m["canonical_site_key"] == "example.com")
        self.assertEqual(ex["candidate_id"], "c2")
        alts = {a["candidate_id"]: a for a in ex["alternatives"]}
        self.assertEqual(alts["c1"]["status"], "failed")
        self.assertEqual(alts["c1"]["reason_code"], "search_empty")
        self.assertEqual(len(sel["export"]), len({x["bookSourceUrl"] for x in sel["export"]}))
        # stability score prefers more chapters/longer content
        a = passed_entry("a", chars=1000, chapters=100)
        b = passed_entry("b", chars=300, chapters=5)
        self.assertGreater(stability_score(a, 1), stability_score(b, 7))

    def test_best_candidate_chosen_among_multiple_passing(self):
        audit = {
            "c1": passed_entry("c1", chars=350, chapters=5, repo="luanmuc/legado-book-sources"),
            "c2": passed_entry("c2", chars=1000, chapters=100),
        }
        sources = {"c1": raw_rec("Low", "https://example.com", i=1)["source"],
                   "c2": raw_rec("High", "https://example.com", i=2)["source"]}
        sel = select_best_per_site(audit, sources, {}, {})
        self.assertEqual(len(sel["export"]), 1)
        self.assertEqual(sel["export_meta"][0]["candidate_id"], "c2")
        self.assertEqual(sel["export"][0]["bookSourceName"], "High")

    def test_prefix_variants_merge_without_alias_evidence(self):
        audit = {
            "c1": passed_entry("c1", site="www.example.com"),
            "c2": passed_entry("c2", site="example.com"),
            "c3": passed_entry("c3", site="m.example.com"),
        }
        audit["c1"]["evidence"]["redirects"] = [
            {"from_host": "www.example.com", "to_host": "example.com", "status": 301},
        ]
        aliases = derive_alias_map(audit)
        self.assertEqual(aliases, {})
        sources = {
            "c1": raw_rec("W", "https://www.example.com", i=1)["source"],
            "c2": raw_rec("A", "https://example.com", i=2)["source"],
            "c3": raw_rec("M", "https://m.example.com", i=3)["source"],
        }
        sel = select_best_per_site(audit, sources, aliases, {})
        self.assertEqual(len(sel["export"]), 1)
        self.assertEqual(sel["unique_sites_after_alias"], 1)
        merged = sel["export_meta"][0]
        self.assertEqual(merged["canonical_site_key"], "example.com")
        self.assertEqual(merged["original_site_keys"],
                         ["example.com", "m.example.com", "www.example.com"])
        self.assertTrue(merged["site_aliased"])
        self.assertEqual(len(sel["export"]), len({x["bookSourceUrl"] for x in sel["export"]}))

    def test_redirect_evidence_merges_different_hosts_and_normalizes_target(self):
        audit = {
            "c1": passed_entry("c1", site="old-site.com"),
            "c2": passed_entry("c2", site="new-site.com"),
        }
        audit["c1"]["evidence"]["redirects"] = [
            {"from_host": "old-site.com", "to_host": "www.new-site.com", "status": 301},
        ]
        aliases = derive_alias_map(audit)
        self.assertEqual(aliases, {"old-site.com": "new-site.com"})
        sources = {
            "c1": raw_rec("Old", "https://old-site.com", i=1)["source"],
            "c2": raw_rec("New", "https://www.new-site.com", i=2)["source"],
        }
        sel = select_best_per_site(audit, sources, aliases, {})
        self.assertEqual(len(sel["export"]), 1)
        self.assertEqual(sel["unique_sites_after_alias"], 1)
        meta = sel["export_meta"][0]
        self.assertEqual(meta["canonical_site_key"], "new-site.com")
        self.assertEqual(meta["original_site_keys"], ["new-site.com", "old-site.com"])
        self.assertEqual(meta["candidate_id"], "c1")

    def test_dedup_new_duplicate_rules_preserves_sources(self):
        r1 = raw_rec("Orig", "https://dup.example", i=0)
        r2 = raw_rec("Copy", "https://dup.example", i=1, repo="new/repo")
        r2["dedup_new"] = True
        # cosmetic metadata difference must still dedup
        r2["source"]["bookSourceName"] = "Copy renamed"
        r2["source"]["enabled"] = False
        r3 = raw_rec("Unique", "https://unique.example", i=2, repo="new/repo")
        r3["dedup_new"] = True
        out = analyze_candidates([r1, r2, r3], {})
        self.assertEqual(out["stats"]["deduplicated_candidates"], 1)
        self.assertEqual(out["stats"]["duplicate_rule_groups"], 1)
        self.assertEqual(out["stats"]["pending_candidates"], 2)
        dup = out["audit"][r2["candidate_id"]]
        self.assertEqual(dup["status"], "duplicate")
        self.assertEqual(dup["duplicate_of"], r1["candidate_id"])
        canon = out["audit"][r1["candidate_id"]]
        self.assertEqual(len(canon["duplicate_sources"]), 1)
        self.assertEqual(canon["duplicate_sources"][0]["repo"], "new/repo")
        self.assertEqual(canon["duplicate_sources"][0]["file"], "test.json")

    def test_unlimited_verification_budget_zero_means_all(self):
        sites = {
            "a.example": {"pending": [{"repo": "luanmuc/legado-book-sources"}]},
            "b.example": {"pending": [{"repo": "speauty/legado.sources"}]},
        }
        selected, skipped = select_sites_for_verification(sites, max_sites=0, max_candidates=0)
        self.assertEqual(set(selected), {"a.example", "b.example"})
        self.assertEqual(skipped, [])

    def test_sanitize_source_removes_credentials(self):
        src = {
            "bookSourceName": "X", "bookSourceUrl": "https://x.test",
            "bookSourceType": "0", "loginUrl": "https://x.test/login",
            "enabledCookieJar": True,
            "header": json.dumps({"User-Agent": "UA", "Cookie": "a=b", "Authorization": "Bearer z"}),
            "ruleToc": {"chapterList": "li"},
        }
        clean, changes = sanitize_source(src)
        self.assertNotIn("loginUrl", clean)
        self.assertFalse(clean["enabledCookieJar"])
        self.assertEqual(clean["bookSourceType"], 0)
        hd = json.loads(clean["header"])
        self.assertEqual(hd, {"User-Agent": "UA"})
        self.assertTrue(any("sensitive headers" in c for c in changes))
        self.assertIn("loginUrl", src)  # original not mutated

    def test_export_enables_sources_and_explore_path(self):
        src = {
            "bookSourceName": "Disabled", "bookSourceUrl": "https://disabled.example",
            "bookSourceType": 0, "enabled": False,
            "searchUrl": "/s?q={{key}}",
            "ruleExplore": {"bookList": "li", "name": "a@text", "bookUrl": "a@href"},
            "exploreUrl": "分类::/list/{{page}}",
            "ruleToc": {"chapterList": "li"}, "ruleContent": {"content": ".c@text"},
        }
        clean, changes = sanitize_source(src)
        self.assertTrue(clean["enabled"])
        self.assertIn("enabled=true", changes)
        src2 = dict(src, enabled=False, enabledExplore=False)
        src2.pop("searchUrl")
        clean2, changes2 = sanitize_source(src2, "explore")
        self.assertTrue(clean2["enabled"])
        self.assertTrue(clean2["enabledExplore"])
        clean3, changes3 = sanitize_source(src2)
        self.assertTrue(clean3["enabledExplore"])
        self.assertIn("enabledExplore=true", changes3)
        self.assertIn("enabledExplore=true", changes2)
        self.assertEqual(clean2["exploreUrl"], src2["exploreUrl"])
        self.assertEqual(clean2["ruleExplore"], src2["ruleExplore"])
        audit = {"c1": passed_entry("c1", path="explore")}
        audit["c1"]["bookSourceUrl"] = "https://explore.example"
        src3 = dict(src2, bookSourceName="Explore", bookSourceUrl="https://explore.example")
        sel = select_best_per_site(audit, {"c1": src3}, {}, {})
        self.assertEqual(len(sel["export"]), 1)
        self.assertIs(sel["export"][0]["enabled"], True)
        self.assertIs(sel["export"][0]["enabledExplore"], True)
        self.assertIn("enabledExplore=true", sel["export_meta"][0]["sanitization"])

    def test_passed_but_unusable_access_path_blocks_export_and_falls_back(self):
        audit = {"c1": passed_entry("c1", path="search"),
                 "c2": passed_entry("c2", path="explore")}
        audit["c1"]["bookSourceUrl"] = "https://example.com"
        audit["c2"]["bookSourceUrl"] = "https://example.com"
        bad = raw_rec("NoSearch", "https://example.com", i=1)["source"]
        bad.pop("searchUrl")
        good = raw_rec("Explore", "https://example.com", i=2)["source"]
        good.pop("searchUrl")
        good["exploreUrl"] = "分类::/list/{{page}}"
        good["ruleExplore"] = {"bookList": "li", "name": "a@text", "bookUrl": "a@href"}
        sel = select_best_per_site(audit, {"c1": bad, "c2": good}, {}, {})
        self.assertEqual([m["candidate_id"] for m in sel["export_meta"]], ["c2"])
        self.assertIs(sel["export"][0]["enabled"], True)
        self.assertIs(sel["export"][0]["enabledExplore"], True)
        blocked = select_best_per_site({"c1": audit["c1"]}, {"c1": bad}, {}, {})
        self.assertEqual(blocked["export"], [])
        self.assertEqual(blocked["site_summaries"][0]["export_blocked_reason"],
                         "access_path_not_usable")


if __name__ == "__main__":
    unittest.main()
