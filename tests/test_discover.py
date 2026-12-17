import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import discover as discover_mod
from discover import SEARCH_QUERIES, _select_tree_candidates, discover


class DiscoverTests(unittest.TestCase):
    def write_search_fixture(self, root: Path, n_repos: int = 15):
        disc = root / "cache" / "discovery"
        disc.mkdir(parents=True, exist_ok=True)
        items = []
        for i in range(n_repos):
            items.append({
                "full_name": f"owner{i}/legado-book-sources-{i}",
                "html_url": f"https://github.com/owner{i}/legado-book-sources-{i}",
                "description": "legado 书源合集",
                "default_branch": "main",
                "size": 100 + i,
                "stargazers_count": 1000 - i,
                "license": "MIT",
                "topics": ["legado"],
            })
        queries = {}
        for idx, q in enumerate(SEARCH_QUERIES):
            queries[q] = {"q": q, "ok": True, "status": 200,
                          "items": items if idx == 0 else []}
        (disc / "github_search.json").write_text(
            json.dumps({"mode": "repositories", "queries": queries}, ensure_ascii=False),
            encoding="utf-8")

    def test_no_default_12_or_200_limit_every_relevant_repo_has_disposition(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_search_fixture(root, 15)
            with contextlib.redirect_stdout(io.StringIO()):
                m = discover(str(root), skip_live=True)
            s = m["discovery_summary"]
            self.assertEqual(s["max_new_repos"], 0)
            self.assertEqual(s["max_relevant"], 0)
            self.assertEqual(s["search_relevant_repos"], 15)
            self.assertEqual(s["new_repos_selected"], 15)
            self.assertEqual(s["new_repos_no_sources"], 0)
            self.assertTrue(s["all_relevant_repos_have_disposition"])
            self.assertEqual(s["relevant_repo_disposition_total"], 15)
            non_starting = [r for r in m["repositories"] if r.get("role") == "discovered"]
            self.assertEqual(len(non_starting), 15)
            self.assertTrue(all(r.get("disposition") in ("not_processed", "not_processed_limit") for r in non_starting))
            # not checked must never be classified as no_sources
            self.assertEqual(s["new_repos_not_processed_limit"], 15)

    def test_explicit_cap_records_remaining_reason_not_no_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_search_fixture(root, 15)
            with contextlib.redirect_stdout(io.StringIO()):
                m = discover(str(root), skip_live=True, max_new_repos=2)
            s = m["discovery_summary"]
            self.assertEqual(s["new_repos_selected"], 2)
            self.assertEqual(s["new_repos_skipped_relevant"], 13)
            self.assertEqual(s["new_repos_no_sources"], 0)
            rem = s["remaining_not_processed_reason_counts"]
            self.assertEqual(rem.get("explicit_max_new_repos_limit"), 13)
            self.assertTrue(any(x["reason"] == "explicit_max_new_repos_limit"
                                for x in s["not_selected_relevant_repos_sample"]))

    def test_tree_candidates_skip_noise_and_record_limits(self):
        files = [
            {"path": "package.json", "size": 100, "sha": "a"},
            {"path": "sources/legado.json", "size": 200, "sha": "b"},
            {"path": "sources/copy.json", "size": 200, "sha": "b"},
            {"path": "sources/huge.json", "size": 70_000_000, "sha": "c"},
            {"path": "app/src/main/assets/defaultData/bookSources.json", "size": 300, "sha": "d"},
        ]
        selected, skipped = _select_tree_candidates(files)
        paths = [f["path"] for f in selected]
        self.assertIn("app/src/main/assets/defaultData/bookSources.json", paths)
        self.assertIn("sources/legado.json", paths)
        self.assertNotIn("package.json", paths)
        self.assertEqual(len(skipped["duplicate_content"]), 1)
        self.assertEqual(len(skipped["json_too_large"]), 1)
        self.assertEqual(skipped["non_source_filename_count"], 1)

    def test_json_variants_parsed_and_limits_raised(self):
        raw_utf16 = '[{"bookSourceUrl":"https://u.test"}]'.encode("utf-16")
        self.assertEqual(discover_mod._parse_json_bytes(raw_utf16, "charset.json")[0]["bookSourceUrl"], "https://u.test")
        hexed = '[{"bookSourceUrl":"https://b.test"}]'.encode().hex().encode()
        self.assertEqual(discover_mod._parse_json_bytes(hexed, "x.base16.json")[0]["bookSourceUrl"], "https://b.test")
        json5 = b'{\n // comment\n "compilerOptions": {"target": "es2023",},\n}'
        self.assertEqual(discover_mod._parse_json_bytes(json5, "tsconfig.json")["compilerOptions"]["target"], "es2023")
        json5_sq = b"{ 'a': 'b', // c\n 'x': [1,2,], }"
        self.assertEqual(discover_mod._parse_json_bytes(json5_sq, "oh-package.json5"), {"a": "b", "x": [1, 2]})
        self.assertGreater(discover_mod.TREE_MAX_JSON_BYTES, 9_000_000)
        self.assertGreater(discover_mod.TARBALL_MAX_JSON_BYTES, 9_000_000)
        self.assertGreater(discover_mod.MAX_SOURCES_PER_REPO, 6000)

    def test_tree_noise_only_skips_not_marked_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = [
                {"path": "package.json", "size": 100, "sha": "a"},
                {"path": "tsconfig.json", "size": 100, "sha": "b"},
                {"path": "src/app.json", "size": 100, "sha": "c"},
            ]
            orig_tree = discover_mod.fetch_tree_cache
            orig_req = discover_mod.http_request
            discover_mod.fetch_tree_cache = lambda root_p, meta, refresh=False: {
                "ok": True, "url": "https://api.example/tree", "time": "t", "branch": "main",
                "truncated": False, "files": files}
            discover_mod.http_request = lambda url, **kw: {
                "ok": True, "status": 200, "truncated": False,
                "body": b'{"compilerOptions": {"target": "es2023",},}'}
            try:
                res = discover_mod.scan_repo_tree(root, {"full_name": "a/b", "default_branch": "main"})
            finally:
                discover_mod.fetch_tree_cache = orig_tree
                discover_mod.http_request = orig_req
            self.assertEqual(res["status"], "no_sources_found")
            self.assertEqual(res["files_ok"], 0)
            self.assertEqual(res["skipped"].get("non_source_filename_count"), 2)

    def test_incomplete_scan_cache_is_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_search_fixture(root, 1)
            fn = "owner0/legado-book-sources-0"
            sp = discover_mod._scan_cache_path(root, fn)
            sp.parent.mkdir(parents=True, exist_ok=True)
            sp.write_text(json.dumps({"repo": fn, "status": "partial_limited"}), encoding="utf-8")
            called = []
            def fake_scan(root_p, repo_meta, extracted_by_key=None, refresh=False):
                called.append(repo_meta.get("full_name"))
                return {"repo": fn, "status": "no_sources_found", "method": "test",
                        "scanned_at": "t", "retrieved_at": "t", "files_with_sources": [],
                        "sources_total": 0, "files_ok": 0, "skipped": {},
                        "entries": [{"repo": fn, "file": "x", "status": "success_no_sources",
                                     "kind": "book_sources", "candidate_count": 0}]}
            orig = discover_mod.scan_repo_tarball
            discover_mod.scan_repo_tarball = fake_scan
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    m = discover(str(root))
            finally:
                discover_mod.scan_repo_tarball = orig
            self.assertEqual(called, [fn])
            r = next(x for x in m["repositories"] if x.get("repo") == fn)
            self.assertEqual(r["disposition"], "no_sources_found")


if __name__ == "__main__":
    unittest.main()
