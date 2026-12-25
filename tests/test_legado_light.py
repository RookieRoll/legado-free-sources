import copy
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import check_output  # noqa: E402
import legado_automation as auto  # noqa: E402
import legado_candidates as candidates  # noqa: E402
import legado_light as light  # noqa: E402
from legado_audit.verifier import (  # noqa: E402
    Verifier, VerifyConfig, select_random_chapter_index,
)

FIX = ROOT / "tests/fixtures"
SNAPSHOT = FIX / "legado-211-baseline.json"
DEFAULT_EXPORT = FIX / "legado-86-export.json"
DEFAULT_META = FIX / "legado-86-meta.json"
AUTOMATION = ROOT / ".github/workflows/legado-automation.yml"
FULL_WORKFLOW = ROOT / ".github/workflows/legado-full.yml"
TRIAL_WORKFLOW = ROOT / ".github/workflows/legado-automation-trial.yml"


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8", newline="\n")


def fake_passed(index, seed="20261224"):
    idx = select_random_chapter_index(30, seed, f"source-{index}")
    return {
        "status": "passed", "category": "ok", "reason_code": "passed",
        "access_path": "search",
        "steps": {
            "search": {"status": "ok", "http_status": 200},
            "detail": {"status": "ok", "http_status": 200},
            "toc": {"status": "ok", "http_status": 200},
            "content": {"status": "ok", "http_status": 200},
        },
        "evidence": {
            "sampling": {
                "mode": "random_one", "seed": seed,
                "source_key_sha256": "b" * 64, "chapter_count": 30,
                "index": idx,
                "algorithm": "sha256(seed|source_key_sha256) mod chapter_count",
            },
            "checks": {"network": "ok", "search": "ok", "detail": "ok",
                       "toc": "ok", "content": "ok"},
            "samples": [{
                "chapter_index": idx, "ok": True, "chars": 500, "cjk": 320,
                "sha256": "a" * 64,
                "final_url": f"https://s{index}.example/chapter/{idx}.html",
            }],
        },
    }


def fake_failed_network():
    return {
        "status": "failed", "category": "network", "reason_code": "timeout",
        "error_type": "timeout", "access_path": None, "steps": {},
        "evidence": {},
    }


def fake_unsupported():
    return {"status": "unsupported", "category": "js_unsupported",
            "reason_code": "js_unsupported", "access_path": None,
            "steps": {}, "evidence": {}}


def fake_failed_parse():
    return {
        "status": "failed", "category": "empty_shell",
        "reason_code": "content_too_short", "access_path": "search",
        "steps": {
            "search": {"status": "ok", "http_status": 200},
            "detail": {"status": "ok", "http_status": 200},
            "toc": {"status": "ok", "http_status": 200},
            "content": {"status": "failed", "http_status": 200},
        },
        "evidence": {"samples": [{"chapter_index": 0, "ok": False,
                                   "chars": 10, "cjk": 2,
                                   "reason": "content_too_short",
                                   "category": "empty_shell"}]},
    }


def build_211_documents():
    raw = SNAPSHOT.read_bytes()
    snapshot = json.loads(raw.decode("utf-8"))
    sha = hashlib.sha256(raw).hexdigest()
    context = {
        "collection": "daily_extended", "git_commit": "a" * 40,
        "upstream_commit": light.LIGHT_DEFAULT_UPSTREAM,
        "snapshot_sha256": sha, "plan_sha256": "",
        "run_id": "123", "run_attempt": "2",
        "frozen_at": "2026-12-25T00:00:00Z",
    }
    plan_probe = light.build_light_plan(len(snapshot), sha, "20261224", 50)
    context["plan_sha256"] = light.plan_sha256(plan_probe)

    def verify(source, source_id):
        index = int(source_id.split("_")[-1])
        if index == 7:
            raise RuntimeError("injected source exception")
        if index % 31 == 0:
            return fake_failed_network()
        if index % 17 == 0:
            return fake_unsupported()
        if index % 19 == 0:
            return fake_failed_parse()
        return fake_passed(index)

    bundle = light.run_validation(
        snapshot, snapshot_sha256=sha,
        context=context, generated_at="2026-12-25T00:00:00Z",
        workers=8, verify_fn=verify,
        probe_fn=lambda url: {"status": light.NETWORK_REACHABLE,
                              "reason_code": "http_200", "http_status": 200},
    )
    return snapshot, sha, context, bundle


class LightSamplingTests(unittest.TestCase):
    def test_random_chapter_index_is_reproducible_and_deterministic(self):
        a = select_random_chapter_index(100, "20261224", "src-key")
        b = select_random_chapter_index(100, "20261224", "src-key")
        self.assertEqual(a, b)
        self.assertTrue(0 <= a < 100)
        self.assertEqual(select_random_chapter_index(1, "x", "y"), 0)
        self.assertEqual(select_random_chapter_index(0, "x", "y"), -1)
        values = {select_random_chapter_index(100, "20261224", f"src-{i}") for i in range(20)}
        self.assertGreater(len(values), 1)

    def test_verifier_random_one_standard_records_seed_and_single_chapter(self):
        from tests.test_verifier import build_pages, FakeHttp, make_source
        pages = build_pages(100)
        http = FakeHttp(pages)
        v = Verifier(VerifyConfig(
            timeout=1, max_retries=0, keywords=("剑",), max_search_keywords=1,
            sampling_mode="random_one", sampling_seed="20261224",
        ), http)
        res = v.verify(make_source(), "cid")
        self.assertEqual(res["status"], "passed", res)
        ev = res["evidence"]
        self.assertEqual(len(ev["sampled_indices"]), 1)
        self.assertEqual(len(ev["samples"]), 1)
        self.assertEqual(ev["sampling"]["mode"], "random_one")
        self.assertEqual(ev["sampling"]["seed"], "20261224")
        self.assertEqual(ev["sampling"]["index"], ev["sampled_indices"][0])
        self.assertEqual(ev["sampling"]["chapter_count"], 100)
        # Same frozen input/seed selects the same chapter, and no body leaks.
        res2 = Verifier(VerifyConfig(
            timeout=1, max_retries=0, keywords=("剑",), max_search_keywords=1,
            sampling_mode="random_one", sampling_seed="20261224",
        ), FakeHttp(build_pages(100))).verify(make_source(), "cid")
        self.assertEqual(res2["evidence"]["sampled_indices"], ev["sampled_indices"])
        self.assertNotIn("秘密正文不应落盘", json.dumps(res, ensure_ascii=False))

    def test_new_random_one_evidence_passes_check_output_and_candidate_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "dist").mkdir()
            (root / "reports").mkdir()
            source = {
                "bookSourceName": "Light A", "bookSourceUrl": "https://a.example.org",
                "bookSourceType": 0, "enabled": True, "enabledExplore": True,
                "searchUrl": "/s?q={{key}}",
                "ruleSearch": {"bookList": "li", "name": "a@text", "bookUrl": "a@href"},
                "ruleToc": {"chapterList": "li", "chapterName": "a@text", "chapterUrl": "a@href"},
                "ruleContent": {"content": ".content@text"},
            }
            idx = select_random_chapter_index(20, "20261224", "a")
            items = [{
                "candidate_id": "c0", "bookSourceUrl": source["bookSourceUrl"],
                "bookSourceName": source["bookSourceName"], "canonical_site_key": "a.example.org",
                "evidence": {
                    "access_path": "search", "sampled_indices": [idx],
                    "sampling": {"mode": "random_one", "seed": "20261224",
                                 "chapter_count": 20, "index": idx,
                                 "source_key_sha256": "b" * 64,
                                 "algorithm": "sha256(seed|source_key_sha256) mod chapter_count"},
                    "samples": [{"ok": True, "chapter_index": idx, "chars": 500,
                                 "sha256": "a" * 64,
                                 "final_url": "https://a.example.org/c/1"}],
                },
            }]
            (root / "dist" / "legado-free-text-sources.json").write_text(
                json.dumps([source], ensure_ascii=False), encoding="utf-8")
            (root / "dist" / "legado-free-text-sources.meta.json").write_text(
                json.dumps({"count": 1, "items": items}, ensure_ascii=False), encoding="utf-8")
            (root / "reports" / "verification_results.json").write_text(
                json.dumps({"results": [{"candidate_id": "c0", "status": "passed",
                                         "access_path": "search"}]}), encoding="utf-8")
            res = check_output.check(root)
            self.assertTrue(res["ok"], res)
            # Evidence gate accepts the same one-sample reproducible standard.
            export_src = copy.deepcopy(source)
            export_src["bookSourceUrl"] = "https://b.example.org"
            export_src["bookSourceName"] = "Light B"
            meta_src = copy.deepcopy(items[0])
            meta_src.update({"candidate_id": "cand_b", "bookSourceUrl": export_src["bookSourceUrl"],
                             "bookSourceName": export_src["bookSourceName"],
                             "canonical_site_key": "b.example.org", "original_site_keys": ["b.example.org"]})
            ev = meta_src["evidence"]
            idx2 = select_random_chapter_index(20, "20261224", "b")
            ev["sampled_indices"] = [idx2]
            ev["sampling"] = {"mode": "random_one", "seed": "20261224",
                              "chapter_count": 20, "index": idx2,
                              "source_key_sha256": "c" * 64,
                              "algorithm": "sha256(seed|source_key_sha256) mod chapter_count"}
            ev["samples"] = [{"ok": True, "chapter_index": idx2, "chars": 500,
                              "sha256": "b" * 64,
                              "final_url": "https://b.example.org/c/1"}]
            ev["book_url"] = "https://b.example.org/book/1"
            ev["toc_url"] = "https://b.example.org/toc/1"
            exp = root / "cand-export.json"
            meta_p = root / "cand-meta.json"
            exp.write_text(json.dumps([export_src], ensure_ascii=False), encoding="utf-8")
            meta_p.write_text(json.dumps({"count": 1, "items": [meta_src]}, ensure_ascii=False),
                              encoding="utf-8")
            _snapshot, manifest = candidates.prepare_candidate_extension(
                SNAPSHOT, exp, meta_p, "daily", candidates_only=False)
            self.assertEqual(manifest["candidate_count"], 1)


class LightValidationTests(unittest.TestCase):
    def test_211_snapshot_coverage_separates_network_and_retains_pending_and_errors(self):
        snapshot, sha, context, bundle = build_211_documents()
        results, gate = bundle["results"], bundle["gate"]
        self.assertTrue(gate["ok"], gate)
        self.assertEqual(results["total_sources"], 211)
        self.assertEqual(results["eligible_sources"] + results["rejected_sources"], 211)
        self.assertEqual(results["rejected_sources"], 16)
        self.assertEqual(results["eligible_sources"], 195)
        self.assertEqual(results["batch_count"], 5)
        entries = results["results"]
        self.assertEqual(len(entries), 211)
        self.assertEqual({e["snapshot_index"] for e in entries}, set(range(211)))
        self.assertEqual(len({e["snapshot_index"] for e in entries}), 211)
        # Network problems are a separate field and retained; pending review is
        # explicit and never counted as passed.
        counts = results["verification_counts"]
        self.assertGreater(counts[light.VERIFY_PASSED], 150)
        self.assertGreater(counts[light.VERIFY_PENDING], 0)
        self.assertGreater(counts[light.VERIFY_NOT_RUN], 0)
        self.assertGreater(counts[light.VERIFY_FAILED], 0)
        self.assertEqual(sum(counts.values()) + results["rejected_sources"], 211)
        self.assertGreater(results["network_groups"]["网络异常"], 0)
        self.assertGreater(results["network_groups"]["未判定"], 0)
        # Single source exception did not lose the batch.
        exc = entries[7]
        self.assertEqual(exc["network"]["status"], light.NETWORK_UNKNOWN)
        self.assertEqual(exc["network"]["verdict"], "未判定")
        self.assertIn("verifier_exception", exc["verification"]["reason_code"])
        pending = entries[[i for i, e in enumerate(entries)
                           if e.get("verification") and e["verification"].get("status") == light.VERIFY_PENDING][0]]
        self.assertEqual(pending["network"]["verdict"], "网络可达")
        self.assertEqual(pending["verification"]["status"], "pending_review")
        merged, report = light.merge_light_entries(
            snapshot, {e["snapshot_index"]: e for e in entries},
            snapshot_sha256=sha, upstream_commit=light.LIGHT_DEFAULT_UPSTREAM)
        self.assertEqual(len(merged), 211)
        self.assertEqual(len(report["pending_review"]), counts[light.VERIFY_PENDING])
        self.assertTrue(report["lightweight_validation"]["no_engine_or_apk_dependency"])
        self.assertEqual(len(report["rejected"]), 16)
        # Every original non-group field is preserved; only network tags update.
        for original, published in zip(snapshot, merged):
            a = {k: v for k, v in original.items() if k != "bookSourceGroup"}
            b = {k: v for k, v in published.items() if k != "bookSourceGroup"}
            self.assertEqual(a, b)
        # Sanitized report has no URLs/raw content keys.
        self.assertEqual(light.md3_pilot._scan_summary(report), [])
        self.assertEqual(light.md3_pilot._scan_summary(results), [])

    def test_fault_injection_missing_duplicate_misattributed_empty_and_false_pass_rejected(self):
        snapshot, sha, context, bundle = build_211_documents()
        base_results, base_gate, plan = bundle["results"], bundle["gate"], bundle["plan"]
        args = (snapshot, sha, plan)
        with self.assertRaisesRegex(ValueError, "LIGHT_RESULTS_INDEX_COUNT_MISMATCH"):
            bad = copy.deepcopy(base_results)
            bad["results"].pop()
            light.validate_documents(*args, bad, base_gate,
                                     expected_context=context, expected_collection="daily_extended")
        with self.assertRaisesRegex(ValueError, "LIGHT_RESULTS_DUPLICATE_INDEX"):
            bad = copy.deepcopy(base_results)
            bad["results"][1]["snapshot_index"] = bad["results"][0]["snapshot_index"]
            light.validate_documents(*args, bad, base_gate,
                                     expected_context=context, expected_collection="daily_extended")
        with self.assertRaisesRegex(ValueError, "LIGHT_ENTRY_ATTRIBUTION_MISMATCH"):
            bad = copy.deepcopy(base_results)
            bad["results"][0]["batch_id"] = "light_batch_002"
            light.validate_documents(*args, bad, base_gate,
                                     expected_context=context, expected_collection="daily_extended")
        with self.assertRaisesRegex(ValueError, "LIGHT_BATCH_ABNORMAL"):
            bad = copy.deepcopy(base_results)
            bad["batches"][0]["status"] = "error"
            light.validate_documents(*args, bad, base_gate,
                                     expected_context=context, expected_collection="daily_extended")
        with self.assertRaisesRegex(ValueError, "LIGHT_BATCH_EMPTY"):
            bad = copy.deepcopy(base_results)
            bad["batches"][0]["count"] = 0
            light.validate_documents(*args, bad, base_gate,
                                     expected_context=context, expected_collection="daily_extended")
        with self.assertRaisesRegex(ValueError, "LIGHT_GATE_FAILED"):
            bad_gate = copy.deepcopy(base_gate)
            bad_gate["ok"] = False
            bad_gate["errors"] = ["LIGHT_BATCH_ABNORMAL: light_batch_001"]
            light.validate_documents(*args, base_results, bad_gate,
                                     expected_context=context, expected_collection="daily_extended")
        with self.assertRaisesRegex(ValueError, "LIGHT_PASS_WITHOUT_NETWORK"):
            bad = copy.deepcopy(base_results)
            passed = next(e for e in bad["results"] if e["state"] == "RAN"
                          and e["verification"]["status"] == "passed")
            passed["network"].update({"status": "unreachable", "verdict": "网络异常",
                                      "reason_code": "timeout"})
            light.validate_documents(*args, bad, base_gate,
                                     expected_context=context, expected_collection="daily_extended")
        with self.assertRaisesRegex(ValueError, "LIGHT_SAMPLING_STANDARD_MISSING"):
            bad = copy.deepcopy(base_results)
            passed = next(e for e in bad["results"] if e["state"] == "RAN"
                          and e["verification"]["status"] == "passed")
            passed["verification"].pop("sampling", None)
            light.validate_documents(*args, bad, base_gate,
                                     expected_context=context, expected_collection="daily_extended")
        with self.assertRaisesRegex(ValueError, "LIGHT_GATE_COUNT_MISMATCH"):
            bad_gate = copy.deepcopy(base_gate)
            bad_gate["total_sources"] = 210
            light.validate_documents(*args, base_results, bad_gate,
                                     expected_context=context, expected_collection="daily_extended")
        with self.assertRaisesRegex(ValueError, "LIGHT_CONTEXT_RUN_ID_MISMATCH"):
            light.validate_documents(*args, base_results, base_gate,
                                     expected_context=context,
                                     expected_collection="daily_extended",
                                     expected_run_id="999")
        with self.assertRaisesRegex(ValueError, "LIGHT_CONTEXT_GIT_COMMIT_MISMATCH"):
            light.validate_documents(*args, base_results, base_gate,
                                     expected_context=context,
                                     expected_collection="daily_extended",
                                     expected_git_commit="b" * 40)


def fixture_workspace(tmp):
    ws = Path(tmp) / "workspace"
    files = {
        "dist/refresh-20261220/legado-free-text-sources.json": SNAPSHOT,
        "dist/refresh-20261220/SHA256SUMS.txt": FIX / "legado-211-baseline.SHA256SUMS.txt",
        "dist/refresh-20261220/README.md": ROOT / "dist/refresh-20261220/README.md",
        "dist/legado-free-text-sources.json": DEFAULT_EXPORT,
        "dist/legado-free-text-sources.meta.json": DEFAULT_META,
        "SITES.md": FIX / "legado-86-SITES.md",
        "reports/verified_sources.json": FIX / "legado-86-verified_sources.json",
        "reports/verification_report.md": FIX / "legado-86-verification_report.md",
        "reports/export_validation.json": FIX / "legado-86-export_validation.json",
        "reports/public_feeds.json": FIX / "legado-86-public_feeds.json",
    }
    for rel, src in files.items():
        target = ws / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)
    return ws


def make_candidate_source(tmp):
    export = json.loads(DEFAULT_EXPORT.read_text("utf-8"))
    meta = json.loads(DEFAULT_META.read_text("utf-8"))
    source = copy.deepcopy(export[0])
    item = copy.deepcopy(meta["items"][0])
    source["bookSourceName"] = "轻量候选源"
    source["bookSourceUrl"] = "https://lightcandidate.example.org"
    item["bookSourceName"] = source["bookSourceName"]
    item["bookSourceUrl"] = source["bookSourceUrl"]
    item["candidate_id"] = "light_candidate_1"
    item["canonical_site_key"] = "lightcandidate.example.org"
    item["original_site_keys"] = ["lightcandidate.example.org"]
    item["stability_score"] = 100.0
    ev = item["evidence"]
    ev["book_title"] = "轻量候选"
    ev["book_url"] = "https://lightcandidate.example.org/book/1"
    ev["toc_url"] = "https://lightcandidate.example.org/book/1/all"
    ev["chapter_count"] = 20
    idx = select_random_chapter_index(20, "20261224", "light_candidate_1")
    ev["sampled_indices"] = [idx]
    ev["sampling"] = {"mode": "random_one", "seed": "20261224",
                      "chapter_count": 20, "index": idx,
                      "source_key_sha256": "d" * 64,
                      "algorithm": "sha256(seed|source_key_sha256) mod chapter_count"}
    ev["samples"] = [{"chapter_index": idx, "final_url": "https://lightcandidate.example.org/c/1",
                      "ok": True, "chars": 500, "cjk": 320, "sha256": "e" * 64}]
    exp = Path(tmp) / "candidate-export.json"
    meta_p = Path(tmp) / "candidate-meta.json"
    exp.write_text(json.dumps([source], ensure_ascii=False), encoding="utf-8")
    meta_p.write_text(json.dumps({"count": 1, "items": [item]}, ensure_ascii=False),
                      encoding="utf-8")
    return exp, meta_p, source


class LightPublishContractTests(unittest.TestCase):
    def _prepare_case(self, tmp, candidate_verify):
        ws = fixture_workspace(tmp)
        exp, meta_p, candidate_source = make_candidate_source(tmp)
        base_snapshot_path = ws / light.FULL_SNAPSHOT
        base_sha = hashlib.sha256(base_snapshot_path.read_bytes()).hexdigest()
        extended, manifest = candidates.prepare_candidate_extension(
            base_snapshot_path, exp, meta_p, "daily", candidates_only=False)
        self.assertEqual(len(extended), 212)
        manifest_p = Path(tmp) / "candidate-manifest.json"
        write_json(manifest_p, manifest)
        ext_sha = manifest["snapshot_sha256"]
        plan_probe = light.build_light_plan(len(extended), ext_sha, "20261224", 50)
        context = {
            "collection": "daily_extended", "git_commit": "a" * 40,
            "upstream_commit": light.LIGHT_DEFAULT_UPSTREAM,
            "snapshot_sha256": ext_sha,
            "plan_sha256": light.plan_sha256(plan_probe),
            "run_id": "123", "run_attempt": "2",
            "frozen_at": "2026-12-25T00:00:00Z",
        }

        def verify(source, source_id):
            index = int(source_id.split("_")[-1])
            if index == 211:
                return candidate_verify
            return fake_passed(index)

        bundle = light.run_validation(
            extended, snapshot_sha256=ext_sha, context=context,
            generated_at="2026-12-25T00:00:00Z", workers=4,
            verify_fn=verify,
            probe_fn=lambda url: {"status": light.NETWORK_REACHABLE,
                                  "reason_code": "http_200", "http_status": 200},
        )
        results_p = Path(tmp) / "light-results.json"
        gate_p = Path(tmp) / "light-gate.json"
        write_json(results_p, bundle["results"])
        write_json(gate_p, bundle["gate"])
        return {
            "ws": ws, "base_sha": base_sha, "base_snapshot_path": base_snapshot_path,
            "exp": exp, "meta_p": meta_p, "manifest_p": manifest_p,
            "results_p": results_p, "gate_p": gate_p, "candidate_source": candidate_source,
            "manifest": manifest,
        }

    def test_publish_prepare_accepts_only_passed_reachable_candidate_and_preserves_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = self._prepare_case(tmp, fake_passed(211))
            prepared = Path(tmp) / "prepared"
            manifest = auto.prepare_publish_candidate(
                case["ws"], case["results_p"], case["gate_p"], prepared,
                expected_base_sha=case["base_sha"],
                candidate_packages=[{
                    "results": case["results_p"], "gate": case["gate_p"],
                    "manifest": case["manifest_p"],
                    "source_export": case["exp"], "source_meta": case["meta_p"],
                    "kind": "daily",
                }],
                expected_run_id="123", expected_run_attempt="2",
                expected_git_commit="a" * 40,
            )
            self.assertEqual(manifest["validation_mode"], light.LIGHT_MODE)
            self.assertEqual(manifest["total_sources"], 212)
            self.assertEqual(manifest["candidate_accepted_total"], 1)
            self.assertEqual(manifest["tested_existing_count"], 211)
            self.assertEqual(manifest["tested_candidate_count"], 1)
            published = json.loads((prepared / light.FULL_SNAPSHOT).read_text("utf-8"))
            self.assertEqual(len(published), 212)
            self.assertEqual(published[-1]["bookSourceUrl"],
                             "https://lightcandidate.example.org")
            self.assertEqual(published[-1].get("bookSourceGroup", "").find("网络可达") >= 0, True)
            base = json.loads(case["base_snapshot_path"].read_text("utf-8"))
            for original, item in zip(base, published[:211]):
                a = {k: v for k, v in original.items() if k != "bookSourceGroup"}
                b = {k: v for k, v in item.items() if k != "bookSourceGroup"}
                self.assertEqual(a, b)
            # Prepared artifacts are complete and sanitized.
            auto.apply_prepared_candidate(prepared, case["ws"])
            checked = auto.verify_full_artifacts(case["ws"])
            self.assertTrue(checked["complete"])
            report = json.loads((case["ws"] / light.FULL_REPORT_JSON).read_text("utf-8"))
            self.assertEqual(report["kind"], light.LIGHT_REPORT_KIND)
            self.assertEqual(report["verification_counts"]["passed"], 196)
            self.assertNotIn("http://", json.dumps(report, ensure_ascii=False))
            self.assertEqual(light.md3_pilot._scan_summary(report), [])
            readme = (case["ws"] / light.FULL_README).read_text("utf-8")
            self.assertIn("无引擎轻量验证", readme)
            self.assertIn("待复核", readme)

    def test_publish_prepare_drops_pending_review_without_false_pass_or_deleting_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = self._prepare_case(tmp, fake_unsupported())
            prepared = Path(tmp) / "prepared"
            manifest = auto.prepare_publish_candidate(
                case["ws"], case["results_p"], case["gate_p"], prepared,
                expected_base_sha=case["base_sha"],
                candidate_packages=[{
                    "results": case["results_p"], "gate": case["gate_p"],
                    "manifest": case["manifest_p"],
                    "source_export": case["exp"], "source_meta": case["meta_p"],
                    "kind": "daily",
                }],
                expected_run_id="123", expected_run_attempt="2",
                expected_git_commit="a" * 40,
            )
            self.assertEqual(manifest["candidate_accepted_total"], 0)
            self.assertEqual(manifest["total_sources"], 211)
            dropped = manifest["candidate_summary"]["dropped"]
            self.assertEqual(dropped[0]["reason"], "PENDING_REVIEW")
            # Candidate source remains in the candidate source artifact; it was
            # not deleted, just not appended without verification.
            self.assertEqual(len(json.loads(case["exp"].read_text("utf-8"))), 1)
            published = json.loads((prepared / light.FULL_SNAPSHOT).read_text("utf-8"))
            self.assertEqual(len(published), 211)
            report = json.loads((prepared / light.FULL_REPORT_JSON).read_text("utf-8"))
            self.assertEqual(report["candidate_summary"]["dropped"][0]["reason"], "PENDING_REVIEW")
            self.assertEqual(light.md3_pilot._scan_summary(report), [])

    def test_publish_prepare_fails_closed_on_missing_or_bad_gate_and_wrong_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = self._prepare_case(tmp, fake_passed(211))
            prepared = Path(tmp) / "prepared"
            pkg = [{
                "results": case["results_p"], "gate": case["gate_p"],
                "manifest": case["manifest_p"],
                "source_export": case["exp"], "source_meta": case["meta_p"],
                "kind": "daily",
            }]
            with self.assertRaisesRegex(ValueError, "LIGHT_CONTEXT_RUN_ID_MISMATCH"):
                auto.prepare_publish_candidate(
                    case["ws"], case["results_p"], case["gate_p"], prepared,
                    expected_base_sha=case["base_sha"], candidate_packages=pkg,
                    expected_run_id="999", expected_run_attempt="2",
                    expected_git_commit="a" * 40,
                )
            gate = json.loads(case["gate_p"].read_text("utf-8"))
            gate["ok"] = False
            gate["errors"] = ["LIGHT_BATCH_ABNORMAL: light_batch_001"]
            bad_gate = Path(tmp) / "bad-gate.json"
            write_json(bad_gate, gate)
            bad_pkg = copy.deepcopy(pkg)
            bad_pkg[0]["gate"] = str(bad_gate)
            with self.assertRaisesRegex(ValueError, "LIGHT_GATE_FAILED"):
                auto.prepare_publish_candidate(
                    case["ws"], case["results_p"], bad_gate, prepared,
                    expected_base_sha=case["base_sha"], candidate_packages=bad_pkg,
                    expected_run_id="123", expected_run_attempt="2",
                    expected_git_commit="a" * 40,
                )
            with self.assertRaisesRegex(ValueError, "LIGHT_CANDIDATE_RESULTS_OR_GATE_MISMATCH"):
                bad_pkg = copy.deepcopy(pkg)
                bad_pkg[0]["gate"] = str(Path(tmp) / "other-gate.json")
                auto.prepare_publish_candidate(
                    case["ws"], case["results_p"], case["gate_p"], prepared,
                    expected_base_sha=case["base_sha"], candidate_packages=bad_pkg,
                    expected_run_id="123", expected_run_attempt="2",
                    expected_git_commit="a" * 40,
                )


    def test_publish_prepare_cli_roundtrip_and_nonzero_on_bad_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = self._prepare_case(tmp, fake_passed(211))
            prepared = Path(tmp) / "cli-prepared"
            args = [
                sys.executable, "-B", "tools/legado_automation.py", "publish-prepare",
                "--base-dir", str(case["ws"]),
                "--out-dir", str(prepared),
                "--expected-base-sha", case["base_sha"],
                "--expected-run-id", "123",
                "--expected-run-attempt", "2",
                "--expected-git-commit", "a" * 40,
                "--results", str(case["results_p"]),
                "--gate", str(case["gate_p"]),
                "--candidate-results", str(case["results_p"]),
                "--candidate-gate", str(case["gate_p"]),
                "--candidate-manifest", str(case["manifest_p"]),
                "--candidate-source-export", str(case["exp"]),
                "--candidate-source-meta", str(case["meta_p"]),
                "--candidate-kind", "daily",
            ]
            proc = subprocess.run(args, cwd=ROOT, capture_output=True)
            stderr_text = proc.stderr.decode("utf-8", "replace")
            self.assertEqual(proc.returncode, 0, stderr_text)
            out_manifest = json.loads((prepared / "publish-manifest.json").read_text("utf-8"))
            self.assertEqual(out_manifest["candidate_accepted_total"], 1)
            self.assertEqual(out_manifest["validation_mode"], light.LIGHT_MODE)
            self.assertTrue((prepared / light.FULL_SNAPSHOT).is_file())
            gate = json.loads(case["gate_p"].read_text("utf-8"))
            gate["ok"] = False
            gate["errors"] = ["LIGHT_BATCH_ABNORMAL: light_batch_001"]
            bad_gate = Path(tmp) / "cli-bad-gate.json"
            write_json(bad_gate, gate)
            bad_args = list(args)
            bad_args[bad_args.index("--gate") + 1] = str(bad_gate)
            bad_args[bad_args.index("--candidate-gate") + 1] = str(bad_gate)
            bad_args[bad_args.index("--out-dir") + 1] = str(Path(tmp) / "cli-bad-prepared")
            proc2 = subprocess.run(bad_args, cwd=ROOT, capture_output=True)
            stderr2 = proc2.stderr.decode("utf-8", "replace")
            self.assertNotEqual(proc2.returncode, 0)
            self.assertIn("LIGHT_GATE_FAILED", stderr2)
            self.assertFalse((Path(tmp) / "cli-bad-prepared" / "publish-manifest.json").exists())


class LightWorkflowContractTests(unittest.TestCase):
    def test_production_automation_is_engine_less_and_official_flow_is_historical(self):
        automation = AUTOMATION.read_text("utf-8")
        self.assertIn("cron: '17 19 * * *'", automation)
        self.assertIn("tools/legado_automation.py plan", automation)
        self.assertNotIn("uses: ./.github/workflows/legado-full.yml", automation)
        self.assertNotIn("apk-prepare", automation)
        self.assertNotIn("daily-candidates-validation", automation)
        self.assertNotIn("legacy-full-validation", automation)
        self.assertNotIn("run-emulator-pilot.sh", automation)
        self.assertNotIn("source-browser-test", automation)
        self.assertNotIn("LegadoParser", automation)
        self.assertNotIn("rhino", automation.lower())
        self.assertNotIn("setup-java", automation)
        self.assertNotIn("android", automation.lower())
        self.assertIn("tools/legado_weekly.py run", automation)
        self.assertIn("tools/legado_candidates.py recover-history", automation)
        self.assertIn("tools/legado_light.py validate", automation)
        self.assertIn("--collection daily_extended", automation)
        self.assertIn("legado-light-${{ github.run_id }}-${{ github.run_attempt }}-daily", automation)
        self.assertIn("light-results.json", automation)
        self.assertIn("light-gate.json", automation)
        self.assertIn("candidate-manifest.json", automation)
        self.assertIn("PUBLISH_EXPECTED_ARTIFACT_MISSING", automation)
        self.assertIn("github.event_name == 'schedule'", automation)
        self.assertIn("needs.full-validation.result == 'success'", automation)
        self.assertEqual(automation.count("contents: write"), 1)
        publish = automation.split("  publish:\n", 1)[1]
        self.assertIn("contents: write", publish)
        self.assertIn("tools/legado_automation.py publish-prepare", publish)
        self.assertIn("tools/legado_automation.py publish-guard", publish)
        self.assertIn("verify-full-artifacts", publish)
        # Write stage never runs source collection/verification or external rules.
        for forbidden in ("discover.py", "build.py", "web_sources.py", "legado_light.py validate",
                          "retry_sources.py", "review_retry.py"):
            self.assertNotIn(forbidden, publish)
        full = FULL_WORKFLOW.read_text("utf-8")
        self.assertIn("历史对照", full)
        self.assertNotIn("\n  push:\n", full)
        self.assertIn("workflow_call:", full)
        trial = TRIAL_WORKFLOW.read_text("utf-8")
        self.assertIn("历史对照", trial)
        self.assertIn("workflow_dispatch:", trial)
        self.assertNotIn("\n  push:\n", trial)

    def test_lightweight_docs_and_legacy_evidence_are_preserved(self):
        docs = (ROOT / "docs/legado-automation.md").read_text("utf-8")
        self.assertIn("无引擎轻量验证", docs)
        self.assertIn("随机一章", docs)
        self.assertIn("待复核", docs)
        self.assertIn("早期+晚期", docs)
        self.assertTrue((ROOT / "docs/legado-sharded-weekly.md").is_file())
        self.assertTrue((ROOT / ".github/workflows/legado-full.yml").is_file())
        self.assertTrue((ROOT / "tests/fixtures/legado-211-baseline.json").is_file())


if __name__ == "__main__":
    unittest.main()
