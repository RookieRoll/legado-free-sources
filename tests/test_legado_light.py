import copy
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import check_output  # noqa: E402
import legado_automation as auto  # noqa: E402
import legado_candidates as candidates  # noqa: E402
import legado_light as light  # noqa: E402
import legado_weekly as weekly_mod  # noqa: E402
from legado_audit.verifier import (  # noqa: E402
    FetchResult, HostCircuitBreaker, HttpClient, Verifier, VerifyConfig,
    select_random_chapter_index, source_identity_digest,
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


def fake_passed(index, seed="20261224", source=None):
    key = source_identity_digest(source) if source is not None else "b" * 64
    idx = select_random_chapter_index(30, seed, key)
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
                "source_key_sha256": key, "chapter_count": 30,
                "index": idx,
                "algorithm": "sha256(seed|source_key_sha256) mod chapter_count",
            },
            "checks": {"network": "ok", "search": "ok", "detail": "ok",
                       "toc": "ok", "content": "ok"},
            "samples": [{
                "chapter_index": idx, "ok": True, "chars": 500, "cjk": 320,
                "text_ratio": 0.8,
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


def build_211_documents(exception_index=7):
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
        if exception_index is not None and index == exception_index:
            raise RuntimeError("injected source exception")
        if index % 31 == 0:
            return fake_failed_network()
        if index % 17 == 0:
            return fake_unsupported()
        if index % 19 == 0:
            return fake_failed_parse()
        return fake_passed(index, source=source)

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


    def test_default_seed_is_plan_date_beijing_and_matches_plan_run_key(self):
        utc = datetime(2026, 12, 24, 19, 17, tzinfo=timezone.utc)
        self.assertEqual(light.default_light_seed(utc), "20261225")
        plan = auto.build_schedule_plan("2026-12-24T19:17:00Z")
        self.assertEqual(light.default_light_seed(utc), plan["run_key"])

    def test_real_verifier_positive_requires_search_and_records_recomputable_sample(self):
        from tests.test_verifier import build_pages, FakeHttp, make_source
        pages = build_pages(100)
        pages_a = {k.replace("https://example.test", "https://example.org"): v
                   for k, v in pages.items()}
        src = make_source(bookSourceUrl="https://example.org", enabled=True)
        http = FakeHttp(pages_a)
        v = Verifier(VerifyConfig(
            timeout=1, max_retries=0, keywords=("剑",), max_search_keywords=1,
            sampling_mode="random_one", sampling_seed="20261224",
        ), http)
        res = v.verify(src, "cid-real")
        self.assertEqual(res["status"], "passed", res)
        self.assertEqual(res["access_path"], "search")
        self.assertEqual(res["steps"]["search"]["status"], "ok")
        ev = res["evidence"]
        key = source_identity_digest(src)
        self.assertEqual(ev["sampling"]["source_key_sha256"], key)
        expected_idx = select_random_chapter_index(100, "20261224", key)
        self.assertEqual(ev["sampling"]["index"], expected_idx)
        self.assertEqual(len(ev["samples"]), 1)
        self.assertEqual(ev["samples"][0]["chapter_index"], expected_idx)
        self.assertGreaterEqual(ev["samples"][0]["text_ratio"], 0.35)
        # Search URL really called, not an explore/discovery page.
        self.assertTrue(any("/search?" in c[0] for c in http.calls))

    def test_real_verifier_lightweight_missing_search_capability_is_pending_not_explore_pass(self):
        from tests.test_verifier import build_pages, FakeHttp, make_source
        pages = build_pages(5)
        pages["https://example.org/list/1.html"] = (
            '<ul class="list"><li><a href="/book/1">Test Book</a>'
            '<span class="author">Author A</span></li></ul>')
        src = make_source(
            bookSourceUrl="https://example.org", enabled=True,
            searchUrl="",
            exploreUrl="分类::/list/{{page}}.html",
            ruleExplore={"bookList": "class.list@li", "name": "tag.a@text",
                         "author": "class.author@text", "bookUrl": "tag.a@href"},
        )
        http = FakeHttp(pages)
        v = Verifier(VerifyConfig(
            timeout=1, max_retries=0, keywords=("剑",), max_search_keywords=1,
            sampling_mode="random_one", sampling_seed="20261224",
        ), http)
        res = v.verify(src, "cid-explore-only")
        self.assertEqual(res["status"], "unsupported", res)
        self.assertEqual(res["reason_code"], "search_capability_missing")
        self.assertEqual(http.request_count, 0)
        # In a lightweight round it stays explicit pending_review, never pass,
        # with an independent network probe and the source retained.
        raw_sha = hashlib.sha256(light._json_bytes([src])).hexdigest()
        plan = light.build_light_plan(1, raw_sha, "20261224", 50)
        context = {
            "collection": "base", "git_commit": "a" * 40,
            "upstream_commit": light.LIGHT_DEFAULT_UPSTREAM,
            "snapshot_sha256": raw_sha, "plan_sha256": light.plan_sha256(plan),
            "run_id": "123", "run_attempt": "2",
            "frozen_at": "2026-12-25T00:00:00Z",
        }
        bundle = light.run_validation(
            [src], snapshot_sha256=raw_sha, context=context,
            generated_at="2026-12-25T00:00:00Z", workers=1,
            verify_fn=lambda source, sid: res,
            probe_fn=lambda url: {"status": light.NETWORK_REACHABLE,
                                  "reason_code": "http_200", "http_status": 200},
        )
        self.assertTrue(bundle["gate"]["ok"], bundle["gate"])
        entry = bundle["results"]["results"][0]
        self.assertEqual(entry["verification"]["status"], light.VERIFY_PENDING)
        self.assertEqual(entry["network"]["status"], light.NETWORK_REACHABLE)
        self.assertNotEqual(entry["verification"]["status"], light.VERIFY_PASSED)
        merged, report = light.merge_light_entries(
            [src], {0: entry}, snapshot_sha256=raw_sha,
            upstream_commit=light.LIGHT_DEFAULT_UPSTREAM)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["bookSourceUrl"], src["bookSourceUrl"])
        self.assertEqual(merged[0]["bookSourceName"], src["bookSourceName"])
        self.assertIn("网络可达", merged[0]["bookSourceGroup"])
        self.assertEqual(len(report["pending_review"]), 1)

    def test_real_verifier_search_failure_isolated_from_other_successful_source(self):
        from tests.test_verifier import build_pages, FakeHttp, make_source
        pages = build_pages(100)
        pages_a = {k.replace("https://example.test", "https://example.org"): v
                   for k, v in pages.items()}
        pages_a["https://example.org/search?q=%E5%89%91"] = '<ul class="results"></ul>'
        pages_b = {k.replace("https://example.test", "https://b.example.org"): v
                   for k, v in pages.items()}
        http = FakeHttp({**pages_a, **pages_b})
        src_a = make_source(bookSourceUrl="https://example.org", enabled=True,
                            bookSourceName="A Empty Search")
        src_b = make_source(bookSourceUrl="https://b.example.org", enabled=True,
                            bookSourceName="B Good Search")
        self.assertTrue(light.md3_pilot._eligible(src_a))
        self.assertTrue(light.md3_pilot._eligible(src_b))
        snapshot = [src_a, src_b]
        sha = hashlib.sha256(light._json_bytes(snapshot)).hexdigest()
        plan = light.build_light_plan(2, sha, "20261224", 50)
        context = {
            "collection": "base", "git_commit": "a" * 40,
            "upstream_commit": light.LIGHT_DEFAULT_UPSTREAM,
            "snapshot_sha256": sha, "plan_sha256": light.plan_sha256(plan),
            "run_id": "123", "run_attempt": "2",
            "frozen_at": "2026-12-25T00:00:00Z",
        }
        config = VerifyConfig(
            timeout=1, max_retries=0, keywords=("剑",), max_search_keywords=1,
            sampling_mode="random_one", sampling_seed="20261224",
        )

        def verify_fn(source, sid):
            return Verifier(config, http).verify(source, sid)

        bundle = light.run_validation(
            snapshot, snapshot_sha256=sha, context=context,
            generated_at="2026-12-25T00:00:00Z", workers=1,
            verify_fn=verify_fn,
        )
        self.assertTrue(bundle["gate"]["ok"], bundle["gate"])
        entries = bundle["results"]["results"]
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["verification"]["status"], light.VERIFY_FAILED)
        self.assertIsNone(entries[0].get("error_kind"))
        self.assertEqual(entries[1]["verification"]["status"], light.VERIFY_PASSED)
        self.assertEqual(entries[1]["verification"]["access_path"], "search")

    def test_real_verifier_internal_errors_mark_internal_even_when_search_is_masked(self):
        from tests.test_verifier import build_pages, FakeHttp, make_source
        config = VerifyConfig(
            timeout=1, max_retries=0, keywords=("剑", "我"), max_search_keywords=2,
            sampling_mode="random_one", sampling_seed="20261224",
        )

        def domain_pages(domain):
            pages = build_pages(100)
            return {k.replace("https://example.test", domain): v
                    for k, v in pages.items()}

        def boom(url):
            raise RuntimeError("injected verifier internal failure")

        src = make_source(bookSourceUrl="https://example.org", enabled=True)
        # Search-stage internal error is followed by a later keyword that
        # succeeds and full detail/toc/content evidence; it must still fail as
        # internal_exception, never be masked as a normal pass.
        pages = domain_pages("https://example.org")
        pages["https://example.org/search?q=%E5%89%91"] = boom
        pages["https://example.org/search?q=%E6%88%91"] = (
            '<ul class="results"><li><a href="/book/1">Test Book</a>'
            '<span class="author">Author A</span></li></ul>')
        res = Verifier(config, FakeHttp(pages)).verify(src, "masked-search")
        self.assertEqual(res["status"], "failed", res)
        self.assertEqual(res["reason_code"], "verifier_error", res)
        self.assertEqual(res["error_kind"], "internal_exception", res)
        self.assertEqual(res["steps"]["detail"]["status"], "ok")

        idx = select_random_chapter_index(100, "20261224", source_identity_digest(src))
        for stage, target in (
            ("detail", "https://example.org/book/1"),
            ("toc", "https://example.org/toc/1"),
            ("content", f"https://example.org/chapter/{idx + 1}"),
        ):
            with self.subTest(stage=stage):
                pages = domain_pages("https://example.org")
                pages[target] = boom
                result = Verifier(config, FakeHttp(pages)).verify(src, stage)
                self.assertEqual(result["status"], "failed", result)
                self.assertEqual(result["reason_code"], "verifier_error", result)
                self.assertEqual(result["error_kind"], "internal_exception", result)

    def test_real_verifier_internal_error_blocks_batch_and_preserves_other_results(self):
        from tests.test_verifier import build_pages, FakeHttp, make_source
        config = VerifyConfig(
            timeout=1, max_retries=0, keywords=("剑", "我"), max_search_keywords=2,
            sampling_mode="random_one", sampling_seed="20261224",
        )

        def domain_pages(domain):
            return {k.replace("https://example.test", domain): v
                    for k, v in build_pages(100).items()}

        def boom(url):
            raise RuntimeError("injected verifier internal failure")

        pages_a = domain_pages("https://example.org")
        pages_a["https://example.org/search?q=%E5%89%91"] = boom
        pages_a["https://example.org/search?q=%E6%88%91"] = (
            '<ul class="results"><li><a href="/book/1">Test Book</a>'
            '<span class="author">Author A</span></li></ul>')
        pages_b = domain_pages("https://b.example.org")
        http = FakeHttp({**pages_a, **pages_b})
        src_a = make_source(bookSourceUrl="https://example.org", enabled=True,
                            bookSourceName="A Masked Internal")
        src_b = make_source(bookSourceUrl="https://b.example.org", enabled=True,
                            bookSourceName="B Normal")
        snapshot = [src_a, src_b]
        sha = hashlib.sha256(light._json_bytes(snapshot)).hexdigest()
        plan = light.build_light_plan(2, sha, "20261224", 50)
        context = {
            "collection": "base", "git_commit": "a" * 40,
            "upstream_commit": light.LIGHT_DEFAULT_UPSTREAM,
            "snapshot_sha256": sha, "plan_sha256": light.plan_sha256(plan),
            "run_id": "123", "run_attempt": "2",
            "frozen_at": "2026-12-25T00:00:00Z",
        }
        bundle = light.run_validation(
            snapshot, snapshot_sha256=sha, context=context, seed="20261224",
            generated_at="2026-12-25T00:00:00Z", workers=1,
            verify_fn=lambda source, sid: Verifier(config, http).verify(source, sid),
        )
        self.assertFalse(bundle["gate"]["ok"])
        self.assertIn("LIGHT_INTERNAL_EXCEPTION: light_batch_001", bundle["gate"]["errors"])
        entries = bundle["results"]["results"]
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["error_kind"], "internal_exception")
        self.assertEqual(entries[0]["verification"]["status"], light.VERIFY_FAILED)
        self.assertEqual(entries[0]["verification"]["category"], "internal_exception")
        # The other source result is preserved and still passed normally.
        self.assertEqual(entries[1]["verification"]["status"], light.VERIFY_PASSED)
        self.assertEqual(entries[1]["verification"]["access_path"], "search")
        merged, _report = light.merge_light_entries(
            snapshot, {e["snapshot_index"]: e for e in entries},
            snapshot_sha256=sha, upstream_commit=light.LIGHT_DEFAULT_UPSTREAM,
            sampling_seed="20261224",
        )
        self.assertEqual(len(merged), 2)

    def test_breaker_deferred_without_request_not_inferred_as_network_failure(self):
        from tests.test_verifier import build_pages, make_source
        breaker = HostCircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)
        breaker.record_failure("https://example.org")
        client = HttpClient(timeout=1, max_retries=0, min_interval=0.0,
                            circuit_breaker=breaker)

        class FailOpener:
            def open(self, *args, **kwargs):
                raise AssertionError("deferred host must not send a request")

        client._opener = FailOpener()
        src = make_source(bookSourceUrl="https://example.org", enabled=True)
        res = Verifier(VerifyConfig(
            timeout=1, max_retries=0, keywords=("剑",), max_search_keywords=1,
            sampling_mode="random_one", sampling_seed="20261224",
        ), client).verify(src, "deferred")
        self.assertEqual(client.request_count, 0)
        self.assertEqual(client.error_count, 0)
        self.assertEqual(res["status"], "failed", res)
        self.assertEqual(res["reason_code"], "host_deferred", res)
        self.assertEqual(res["error_kind"] if "error_kind" in res else None, None)
        sha = hashlib.sha256(light._json_bytes([src])).hexdigest()
        plan = light.build_light_plan(1, sha, "20261224", 50)
        context = {
            "collection": "base", "git_commit": "a" * 40,
            "upstream_commit": light.LIGHT_DEFAULT_UPSTREAM,
            "snapshot_sha256": sha, "plan_sha256": light.plan_sha256(plan),
            "run_id": "123", "run_attempt": "2",
            "frozen_at": "2026-12-25T00:00:00Z",
        }
        bundle = light.run_validation(
            [src], snapshot_sha256=sha, context=context, seed="20261224",
            generated_at="2026-12-25T00:00:00Z", workers=1,
            verify_fn=lambda source, sid: res,
        )
        self.assertTrue(bundle["gate"]["ok"], bundle["gate"])
        entry = bundle["results"]["results"][0]
        self.assertEqual(entry["network"]["status"], light.NETWORK_UNKNOWN)
        self.assertEqual(entry["network"]["verdict"], "未判定")
        self.assertEqual(entry["network"]["reason_code"], "host_deferred")

    def test_candidate_queue_uses_unified_prefilter_for_legacy_and_current(self):
        with tempfile.TemporaryDirectory() as tmp:
            exp, meta_p, _source = make_candidate_source(tmp)
            meta = json.loads(meta_p.read_text("utf-8"))
            ev = meta["items"][0]["evidence"]
            ev.pop("sampling", None)
            ev["sampled_indices"] = [0, 19]
            ev["samples"] = [
                {"ok": True, "chapter_index": 0, "chars": 500, "cjk": 320,
                 "sha256": "1" * 64, "final_url": "https://lightcandidate.example.org/c/1"},
                {"ok": True, "chapter_index": 19, "chars": 500, "cjk": 320,
                 "sha256": "2" * 64, "final_url": "https://lightcandidate.example.org/c/20"},
            ]
            meta_p.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            snap, hist = candidates.prepare_candidate_extension(
                SNAPSHOT, exp, meta_p, "daily", candidates_only=True)
            self.assertEqual(hist["candidate_count"], 1)
            self.assertEqual(len(snap), 1)
            # Same unified prefilter is used by execution/publish rebuild; no
            # legacy or current-format candidate is rejected from the queue
            # before this round's fresh lightweight validation.
            snap_again, production = candidates.prepare_candidate_extension(
                SNAPSHOT, exp, meta_p, "daily", candidates_only=True)
            self.assertEqual(production["candidate_count"], 1)
            self.assertEqual(len(snap_again), 1)
            self.assertEqual(production, hist)


class LightValidationTests(unittest.TestCase):
    def test_211_snapshot_coverage_separates_network_and_retains_pending_and_errors(self):
        snapshot, sha, context, bundle = build_211_documents()
        results, gate = bundle["results"], bundle["gate"]
        # New rule: an internal exception marks the batch abnormal and blocks
        # publication, while preserving all other source results.
        self.assertFalse(gate["ok"], gate)
        self.assertIn("LIGHT_INTERNAL_EXCEPTION: light_batch_001", gate["errors"])
        self.assertIn("LIGHT_BATCH_ABNORMAL: light_batch_001", gate["errors"])
        self.assertEqual(results["batches"][0]["internal_exception_count"], 1)
        self.assertEqual(results["batches"][0]["status"], "error")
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
        self.assertEqual(exc["error_kind"], "internal_exception")
        self.assertEqual(exc["verification"]["category"], "internal_exception")
        self.assertIn("internal_exception", exc["verification"]["reason_code"])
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
        snapshot, sha, context, bundle = build_211_documents(exception_index=None)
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


    def test_unknown_network_verdict_does_not_clear_original_group(self):
        snapshot, sha, context, bundle = build_211_documents(exception_index=7)
        snap = copy.deepcopy(snapshot)
        snap[7]["bookSourceGroup"] = "网络可达,人工保留"
        merged, report = light.merge_light_entries(
            snap, {e["snapshot_index"]: e for e in bundle["results"]["results"]},
            snapshot_sha256=sha, upstream_commit=light.LIGHT_DEFAULT_UPSTREAM)
        self.assertEqual(bundle["results"]["results"][7]["network"]["verdict"], "未判定")
        self.assertEqual(merged[7]["bookSourceGroup"], "网络可达,人工保留")
        # Explicit reachable still updates as before; unknown entries are listed.
        self.assertEqual(report["network_groups"]["未判定"], 1)

    def test_default_overwrite_requires_original_stock_identities(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = fixture_workspace(tmp)
            src = Path(tmp) / "weekly"
            shutil.copytree(ws, src)
            original_meta = json.loads((src / "dist/legado-free-text-sources.meta.json").read_text("utf-8"))
            base_meta_items = original_meta["items"]

            def update_set(export, count):
                export_p = src / "dist/legado-free-text-sources.json"
                meta_p = src / "dist/legado-free-text-sources.meta.json"
                export_p.write_text(json.dumps(export, ensure_ascii=False), encoding="utf-8")
                meta = copy.deepcopy(original_meta)
                if count == len(base_meta_items):
                    items = copy.deepcopy(base_meta_items)
                elif count < len(base_meta_items):
                    items = copy.deepcopy(base_meta_items[:count])
                else:
                    extra = copy.deepcopy(base_meta_items[0])
                    extra["bookSourceName"] = export[-1]["bookSourceName"]
                    extra["bookSourceUrl"] = export[-1]["bookSourceUrl"]
                    extra["candidate_id"] = "web_fixtureappended1"
                    items = copy.deepcopy(base_meta_items) + [extra]
                meta["count"] = count
                meta["items"] = items
                meta_p.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
                digest = hashlib.sha256(export_p.read_bytes()).hexdigest()
                verified_p = src / "reports/verified_sources.json"
                verified = json.loads(verified_p.read_text("utf-8"))
                verified["sha256"] = digest
                if count > len(base_meta_items):
                    verified["results"] = [
                        r for r in verified["results"]
                        if r["candidate_id"] != "web_fixtureappended1"
                    ] + [{
                        "candidate_id": "web_fixtureappended1",
                        "access_path": "search",
                        "status": "passed",
                    }]
                verified_p.write_text(json.dumps(verified, ensure_ascii=False), encoding="utf-8")
                val_p = src / "reports/export_validation.json"
                val = json.loads(val_p.read_text("utf-8"))
                val["sha256"] = digest
                val["count"] = count
                val["errors"] = []
                val_p.write_text(json.dumps(val, ensure_ascii=False), encoding="utf-8")

            original = json.loads((ws / "dist/legado-free-text-sources.json").read_text("utf-8"))
            # Unchanged stock passes and reports preserved identities.
            ok = candidates.verify_default_artifacts(src, ws)
            self.assertTrue(ok["existing_stock_preserved"])
            self.assertEqual(ok["existing_stock_count"], len(original))
            self.assertEqual(ok["new_source_count"], 0)
            # Equal-count replacement rejected.
            replaced = copy.deepcopy(original)
            replaced[-1] = copy.deepcopy(original[0])
            replaced[-1]["bookSourceName"] = "换名替换"
            replaced[-1]["bookSourceUrl"] = "https://replacement.example.org"
            update_set(replaced, len(replaced))
            with self.assertRaisesRegex(ValueError, "WEEKLY_DEFAULT_IDENTITY_REPLACED"):
                candidates.verify_default_artifacts(src, ws)
            # Shrink rejected.
            shrunk = copy.deepcopy(original)[:-1]
            update_set(shrunk, len(shrunk))
            with self.assertRaisesRegex(ValueError, "WEEKLY_DEFAULT_SHRINK"):
                candidates.verify_default_artifacts(src, ws)
            # Keeping all original identities while appending one new source is
            # allowed (stock preserved, new item still passes original filters).
            appended = copy.deepcopy(original)
            extra = copy.deepcopy(original[0])
            extra["bookSourceName"] = "新增源"
            extra["bookSourceUrl"] = "https://newstock.example.org"
            appended.append(extra)
            update_set(appended, len(appended))
            res = candidates.verify_default_artifacts(src, ws)
            self.assertEqual(res["existing_stock_count"], len(original))
            self.assertEqual(res["new_source_count"], 1)
            self.assertTrue(res["existing_stock_preserved"])


def make_base_documents(tmp, ws, *, prefix="base", seed="20261224",
                        run_id="123", run_attempt="2", commit="a" * 40,
                        frozen_at="2026-12-25T00:00:00Z", verify_fn=None):
    snapshot_path = Path(ws) / light.FULL_SNAPSHOT
    raw = snapshot_path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    snapshot = json.loads(raw.decode("utf-8"))
    plan = light.build_light_plan(len(snapshot), sha, seed, 50)
    context = {
        "collection": "base", "git_commit": commit,
        "upstream_commit": light.LIGHT_DEFAULT_UPSTREAM,
        "snapshot_sha256": sha, "plan_sha256": light.plan_sha256(plan),
        "run_id": str(run_id), "run_attempt": str(run_attempt),
        "frozen_at": frozen_at,
    }
    if verify_fn is None:
        def verify_fn(source, source_id):
            multiple = int(source_id.split("_")[-1]) % 29 == 0
            if multiple:
                return fake_unsupported()
            return fake_passed(int(source_id.split("_")[-1]), seed=seed, source=source)
    bundle = light.run_validation(
        snapshot, snapshot_sha256=sha, context=context, seed=seed,
        generated_at=frozen_at, workers=4, verify_fn=verify_fn,
        probe_fn=lambda url: {"status": light.NETWORK_REACHABLE,
                              "reason_code": "http_200", "http_status": 200},
    )
    assert bundle["gate"]["ok"], bundle["gate"]
    results_p = Path(tmp) / f"{prefix}-results.json"
    gate_p = Path(tmp) / f"{prefix}-gate.json"
    write_json(results_p, bundle["results"])
    write_json(gate_p, bundle["gate"])
    return {
        "snapshot": snapshot, "sha": sha, "results": bundle["results"],
        "gate": bundle["gate"], "results_p": results_p, "gate_p": gate_p,
        "context": context,
    }


def make_candidate_pair(*, url="https://lightcandidate.example.org",
                        name="轻量候选源", candidate_id="light_candidate_1",
                        legacy=False, meta_seed="20261224"):
    export = json.loads(DEFAULT_EXPORT.read_text("utf-8"))
    meta = json.loads(DEFAULT_META.read_text("utf-8"))
    source = copy.deepcopy(export[0])
    item = copy.deepcopy(meta["items"][0])
    domain = url.split("://", 1)[1].split("/", 1)[0]
    source["bookSourceName"] = name
    source["bookSourceUrl"] = url
    item["bookSourceName"] = name
    item["bookSourceUrl"] = url
    item["candidate_id"] = candidate_id
    item["canonical_site_key"] = domain
    item["original_site_keys"] = [domain]
    item["stability_score"] = 100.0
    ev = item.get("evidence") or {}
    ev["book_title"] = name
    ev["book_url"] = f"{url}/book/1"
    ev["toc_url"] = f"{url}/book/1/all"
    ev["chapter_count"] = 20
    ev["access_path"] = "search"
    if legacy:
        # Historical two-sample queue evidence: legal for prefilter/enqueue,
        # never a substitute for this round's fresh lightweight validation.
        ev.pop("sampling", None)
        ev["sampled_indices"] = [0, 19]
        ev["samples"] = [
            {"ok": True, "chapter_index": 0, "chars": 500, "cjk": 320,
             "sha256": "1" * 64, "final_url": f"{url}/c/1"},
            {"ok": True, "chapter_index": 19, "chars": 500, "cjk": 320,
             "sha256": "2" * 64, "final_url": f"{url}/c/20"},
        ]
    else:
        idx = select_random_chapter_index(20, meta_seed, candidate_id)
        ev["sampled_indices"] = [idx]
        ev["sampling"] = {
            "mode": "random_one", "seed": meta_seed,
            "chapter_count": 20, "index": idx,
            "source_key_sha256": "d" * 64,
            "algorithm": "sha256(seed|source_key_sha256) mod chapter_count",
        }
        ev["samples"] = [{"chapter_index": idx, "final_url": f"{url}/c/1",
                          "ok": True, "chars": 500, "cjk": 320,
                          "sha256": "e" * 64}]
    item["evidence"] = ev
    return source, item


def write_candidate_sources(tmp, specs, *, prefix="candidate"):
    sources, items = [], []
    for spec in specs:
        source, item = make_candidate_pair(**spec)
        sources.append(source)
        items.append(item)
    exp = Path(tmp) / f"{prefix}-export.json"
    meta_p = Path(tmp) / f"{prefix}-meta.json"
    write_json(exp, sources)
    write_json(meta_p, {"count": len(items), "items": items})
    return exp, meta_p


def make_candidate_package(tmp, ws, specs, *, prefix="candidate", seed="20261224",
                           kind="daily", run_id="123", run_attempt="2",
                           commit="a" * 40, verify_map=None):
    exp, meta_p = write_candidate_sources(tmp, specs, prefix=prefix)
    snapshot_path = Path(ws) / light.FULL_SNAPSHOT
    snapshot, manifest = candidates.prepare_candidate_extension(
        snapshot_path, exp, meta_p, kind, candidates_only=True)
    manifest_p = Path(tmp) / f"{prefix}-manifest.json"
    write_json(manifest_p, manifest)
    sha = manifest["snapshot_sha256"]
    plan = light.build_light_plan(len(snapshot), sha, seed, 50)
    context = {
        "collection": "candidates", "git_commit": commit,
        "upstream_commit": light.LIGHT_DEFAULT_UPSTREAM,
        "snapshot_sha256": sha, "plan_sha256": light.plan_sha256(plan),
        "run_id": str(run_id), "run_attempt": str(run_attempt),
        "frozen_at": "2026-12-25T00:00:00Z",
    }
    calls = []

    def verify_fn(source, source_id):
        calls.append(source.get("bookSourceUrl"))
        if verify_map is not None:
            outcome = verify_map.get(source.get("bookSourceUrl"))
            if callable(outcome):
                return outcome(source)
            if outcome is not None:
                return copy.deepcopy(outcome)
        return fake_passed(int(source_id.split("_")[-1]), seed=seed, source=source)

    bundle = light.run_validation(
        snapshot, snapshot_sha256=sha, context=context, seed=seed,
        generated_at="2026-12-25T00:00:00Z", workers=2, verify_fn=verify_fn,
        probe_fn=lambda url: {"status": light.NETWORK_REACHABLE,
                              "reason_code": "http_200", "http_status": 200},
    )
    assert bundle["gate"]["ok"], bundle["gate"]
    results_p = Path(tmp) / f"{prefix}-results.json"
    gate_p = Path(tmp) / f"{prefix}-gate.json"
    write_json(results_p, bundle["results"])
    write_json(gate_p, bundle["gate"])
    return {
        "package": {
            "results": results_p, "gate": gate_p, "manifest": manifest_p,
            "source_export": exp, "source_meta": meta_p, "kind": kind,
        },
        "snapshot": snapshot, "manifest": manifest, "seed": seed,
        "results": bundle["results"], "gate": bundle["gate"],
        "calls": calls, "sha": sha,
    }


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
    def _prepare_case(self, tmp, candidate_verify, seed="20261224"):
        ws = fixture_workspace(tmp)
        exp, meta_p, candidate_source = make_candidate_source(tmp)
        base_snapshot_path = ws / light.FULL_SNAPSHOT
        base_raw = base_snapshot_path.read_bytes()
        base_sha = hashlib.sha256(base_raw).hexdigest()
        base_snapshot = json.loads(base_raw.decode("utf-8"))
        candidate_snapshot, manifest = candidates.prepare_candidate_extension(
            base_snapshot_path, exp, meta_p, "daily",
            candidates_only=True)
        self.assertEqual(len(candidate_snapshot), 1)
        manifest_p = Path(tmp) / "candidate-manifest.json"
        write_json(manifest_p, manifest)
        cand_sha = manifest["snapshot_sha256"]

        def make_docs(snapshot, sha, collection, verify_fn):
            plan_probe = light.build_light_plan(len(snapshot), sha, seed, 50)
            context = {
                "collection": collection, "git_commit": "a" * 40,
                "upstream_commit": light.LIGHT_DEFAULT_UPSTREAM,
                "snapshot_sha256": sha,
                "plan_sha256": light.plan_sha256(plan_probe),
                "run_id": "123", "run_attempt": "2",
                "frozen_at": "2026-12-25T00:00:00Z",
            }
            bundle = light.run_validation(
                snapshot, snapshot_sha256=sha, context=context, seed=seed,
                generated_at="2026-12-25T00:00:00Z", workers=4,
                verify_fn=verify_fn,
                probe_fn=lambda url: {"status": light.NETWORK_REACHABLE,
                                      "reason_code": "http_200", "http_status": 200},
            )
            self.assertTrue(bundle["gate"]["ok"], bundle["gate"])
            return bundle

        def verify_base(source, source_id):
            index = int(source_id.split("_")[-1])
            return fake_passed(index, seed=seed, source=source)

        def verify_cand(source, source_id):
            if callable(candidate_verify):
                return candidate_verify(source)
            return candidate_verify

        base_bundle = make_docs(base_snapshot, base_sha, "base", verify_base)
        cand_bundle = make_docs(candidate_snapshot, cand_sha, "candidates", verify_cand)
        results_p = Path(tmp) / "light-results.json"
        gate_p = Path(tmp) / "light-gate.json"
        cand_results_p = Path(tmp) / "light-candidate-results.json"
        cand_gate_p = Path(tmp) / "light-candidate-gate.json"
        write_json(results_p, base_bundle["results"])
        write_json(gate_p, base_bundle["gate"])
        write_json(cand_results_p, cand_bundle["results"])
        write_json(cand_gate_p, cand_bundle["gate"])
        return {
            "ws": ws, "base_sha": base_sha, "base_snapshot_path": base_snapshot_path,
            "exp": exp, "meta_p": meta_p, "manifest_p": manifest_p,
            "results_p": results_p, "gate_p": gate_p,
            "cand_results_p": cand_results_p, "cand_gate_p": cand_gate_p,
            "candidate_source": candidate_source, "manifest": manifest,
        }

    def _pkg(self, case):
        return [{
            "results": case["cand_results_p"], "gate": case["cand_gate_p"],
            "manifest": case["manifest_p"],
            "source_export": case["exp"], "source_meta": case["meta_p"],
            "kind": "daily",
        }]

    def _run_publish_cli(self, ws, base, out_dir, candidate_package=None):
        args = [
            sys.executable, "-B", "tools/legado_automation.py", "publish-prepare",
            "--base-dir", str(ws), "--out-dir", str(out_dir),
            "--expected-base-sha", base["sha"],
            "--expected-run-id", str(base["context"]["run_id"]),
            "--expected-run-attempt", str(base["context"]["run_attempt"]),
            "--expected-git-commit", base["context"]["git_commit"],
            "--expected-seed", str(base["context"].get("seed", "20261224")),
            "--require-lightweight",
            "--results", str(base["results_p"]), "--gate", str(base["gate_p"]),
        ]
        if candidate_package:
            pkg = candidate_package
            args += [
                "--candidate-results", str(pkg["results"]),
                "--candidate-gate", str(pkg["gate"]),
                "--candidate-manifest", str(pkg["manifest"]),
                "--candidate-source-export", str(pkg["source_export"]),
                "--candidate-source-meta", str(pkg["source_meta"]),
                "--candidate-kind", str(pkg["kind"]),
            ]
        proc = subprocess.run(args, cwd=ROOT, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        apply_args = [
            sys.executable, "-B", "tools/legado_automation.py", "publish-apply",
            "--prepared-dir", str(out_dir), "--base-dir", str(ws),
        ]
        proc2 = subprocess.run(apply_args, cwd=ROOT, capture_output=True, text=True,
                               encoding="utf-8", errors="replace")
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        manifest = json.loads((Path(out_dir) / "publish-manifest.json").read_text("utf-8"))
        raw = (Path(ws) / light.FULL_SNAPSHOT).read_bytes()
        values = json.loads(raw.decode("utf-8"))
        self.assertTrue(raw.endswith(b"\n"))
        self.assertEqual(raw, (json.dumps(values, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        file_sha = hashlib.sha256(raw).hexdigest()
        self.assertEqual(file_sha, manifest["snapshot_sha256_after"])
        checksum = (Path(ws) / light.FULL_CHECKSUM).read_text("utf-8").split()
        self.assertEqual(checksum[0], file_sha)
        sh = subprocess.run(
            [sys.executable, "-B", "tools/legado_automation.py", "snapshot-sha",
             "--base-dir", str(ws)],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(sh.returncode, 0, sh.stderr)
        self.assertEqual(sh.stdout.strip(), file_sha)
        return manifest, values

    def _base_for_round(self, tmp, ws, *, prefix, seed, run_id, commit):
        docs = make_base_documents(tmp, ws, prefix=prefix, seed=seed, run_id=run_id,
                                   run_attempt="1", commit=commit,
                                   frozen_at="2026-12-26T00:00:00Z")
        docs["context"]["seed"] = seed
        return docs

    def test_canonical_roundtrip_actual_first_output_next_day_zero_and_with_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            ws = fixture_workspace(tmp)
            # Round 1: actual CLI output + checksum + manifest as next-day input.
            base1 = make_base_documents(tmp, ws, prefix="r1", seed="20261224")
            base1["context"]["seed"] = "20261224"
            manifest1, values1 = self._run_publish_cli(ws, base1, tmp / "out1")
            self.assertEqual(manifest1["total_sources"], 211)
            raw1 = (ws / light.FULL_SNAPSHOT).read_bytes()
            # Round 2 (next day, zero new): directly validate/read actual round-1
            # snapshot and manifest; no manual newline or checksum repair.
            base2 = self._base_for_round(tmp, ws, prefix="r2", seed="20261225",
                                         run_id="124", commit="b" * 40)
            self.assertEqual(base2["sha"], hashlib.sha256(raw1).hexdigest())
            self.assertEqual(base2["sha"], manifest1["snapshot_sha256_after"])
            manifest2, _values2 = self._run_publish_cli(ws, base2, tmp / "out2")
            self.assertEqual(manifest2["total_sources"], 211)
            self.assertEqual(manifest2["snapshot_sha256_before"],
                             manifest1["snapshot_sha256_after"])
            self.assertEqual(manifest2["tested_candidate_count"], 0)
            report2 = json.loads((tmp / "out2" / light.FULL_REPORT_JSON).read_text("utf-8"))
            self.assertEqual(report2["lightweight_validation"]["sampling_seed"], "20261225")
            self.assertEqual(report2["lightweight_validation"]["prefilter_sampling_seed"],
                             "20261224")
            # Round 3 (next day, with new): actual round-2 output is the base;
            # only fresh candidate-only lightweight validation accepts the new source.
            spec = [dict(url="https://newstock.example.org", name="次日新增",
                         candidate_id="newday_1")]
            pkg = make_candidate_package(tmp, ws, spec, prefix="r3cand",
                                         seed="20261226", run_id="125",
                                         run_attempt="1", commit="c" * 40)
            self.assertEqual(pkg["manifest"]["candidate_count"], 1)
            base3 = self._base_for_round(tmp, ws, prefix="r3", seed="20261226",
                                         run_id="125", commit="c" * 40)
            self.assertEqual(base3["sha"], manifest2["snapshot_sha256_after"])
            manifest3, values3 = self._run_publish_cli(ws, base3, tmp / "out3",
                                                       candidate_package=pkg["package"])
            self.assertEqual(manifest3["total_sources"], 212)
            self.assertEqual(manifest3["candidate_accepted_total"], 1)
            self.assertEqual(values3[-1]["bookSourceUrl"], "https://newstock.example.org")

    def test_candidate_queue_historical_mixed_zero_new_no_skipped_and_missing_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            ws = fixture_workspace(tmp)
            base = make_base_documents(tmp, ws, prefix="base")

            # Historical-only legacy two-sample candidate enters unified queue
            # and is revalidated fresh this round (pass accepted, fail dropped).
            legacy_spec = [dict(url="https://legacyonly.example.org", name="历史独有",
                                candidate_id="legacy_only_1", legacy=True)]
            exp, meta_p = write_candidate_sources(tmp, legacy_spec, prefix="legacy")
            q_snap = tmp / "legacy-queue-snap.json"
            q_man = tmp / "legacy-queue-manifest.json"
            proc = subprocess.run([
                sys.executable, "-B", "tools/legado_candidates.py", "prepare-snapshot",
                "--base-dir", str(ws), "--base-snapshot", str(ws / light.FULL_SNAPSHOT),
                "--source-export", str(exp), "--source-meta", str(meta_p),
                "--kind", "daily", "--candidates-only",
                "--out-snapshot", str(q_snap), "--manifest", str(q_man),
            ], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            queue_manifest = json.loads(q_man.read_text("utf-8"))
            self.assertEqual(queue_manifest["candidate_count"], 1)
            snap, rebuilt, _collection = light.validate_snapshot_inputs(
                ws / light.FULL_SNAPSHOT, exp, meta_p, "daily", "candidates",
                candidates_only=True)
            self.assertEqual(len(snap), 1)
            self.assertEqual(rebuilt, queue_manifest)
            # Fresh fail cannot inherit the legacy passed evidence.
            pkg_fail = make_candidate_package(
                tmp, ws, legacy_spec, prefix="legacyfail", verify_map={
                    "https://legacyonly.example.org": fake_failed_parse()})
            self.assertEqual(pkg_fail["calls"], ["https://legacyonly.example.org"])
            prepared = tmp / "legacy-fail-out"
            mf_fail = auto.prepare_publish_candidate(
                ws, base["results_p"], base["gate_p"], prepared,
                expected_base_sha=base["sha"],
                candidate_packages=[pkg_fail["package"]],
                expected_run_id="123", expected_run_attempt="2",
                expected_git_commit="a" * 40, expected_seed="20261224",
                require_lightweight=True,
            )
            self.assertEqual(mf_fail["candidate_accepted_total"], 0)
            self.assertEqual(mf_fail["candidate_summary"]["dropped"][0]["reason"],
                             "READING_NOT_PASS")
            # Fresh pass is accepted only after current-round lightweight run.
            pkg_pass = make_candidate_package(tmp, ws, legacy_spec, prefix="legacypass")
            mf_pass = auto.prepare_publish_candidate(
                ws, base["results_p"], base["gate_p"], tmp / "legacy-pass-out",
                expected_base_sha=base["sha"],
                candidate_packages=[pkg_pass["package"]],
                expected_run_id="123", expected_run_attempt="2",
                expected_git_commit="a" * 40, expected_seed="20261224",
                require_lightweight=True,
            )
            self.assertEqual(mf_pass["candidate_accepted_total"], 1)

            # Mixed queue (legacy + current random_one): both enter, both must
            # be freshly validated and counted; dropping one result is rejected.
            mixed_specs = [
                dict(url="https://mixedlegacy.example.org", name="混合历史",
                     candidate_id="mix_legacy_1", legacy=True),
                dict(url="https://mixedcurrent.example.org", name="混合当前",
                     candidate_id="mix_current_1", legacy=False),
            ]
            mex, mmeta = write_candidate_sources(tmp, mixed_specs, prefix="mixed")
            msnap, mqueue = candidates.prepare_candidate_extension(
                ws / light.FULL_SNAPSHOT, mex, mmeta, "daily", candidates_only=True)
            self.assertEqual(mqueue["candidate_count"], 2)
            msnap2, mrebuilt, _collection = light.validate_snapshot_inputs(
                ws / light.FULL_SNAPSHOT, mex, mmeta, "daily", "candidates",
                candidates_only=True)
            self.assertEqual(len(msnap2), 2)
            self.assertEqual(mrebuilt, mqueue)
            mpkg = make_candidate_package(tmp, ws, mixed_specs, prefix="mixedrun")
            self.assertEqual(set(mpkg["calls"]), {
                "https://mixedlegacy.example.org", "https://mixedcurrent.example.org"})
            mf_mixed = auto.prepare_publish_candidate(
                ws, base["results_p"], base["gate_p"], tmp / "mixed-out",
                expected_base_sha=base["sha"],
                candidate_packages=[mpkg["package"]],
                expected_run_id="123", expected_run_attempt="2",
                expected_git_commit="a" * 40, expected_seed="20261224",
                require_lightweight=True,
            )
            self.assertEqual(mf_mixed["tested_candidate_count"], 2)
            self.assertEqual(mf_mixed["candidate_accepted_total"], 2)
            bad_results = copy.deepcopy(mpkg["results"])
            bad_results["results"] = bad_results["results"][:-1]
            # remove matching batch counts so only count/index mismatch rejects
            bad_results["total_sources"] = 1
            bad_results["eligible_sources"] = 1
            bad_p = tmp / "mixed-missing-results.json"
            write_json(bad_p, bad_results)
            bad_pkg = copy.deepcopy(mpkg["package"])
            bad_pkg["results"] = bad_p
            with self.assertRaisesRegex(ValueError, "LIGHT_RESULTS_INDEX_COUNT_MISMATCH"):
                auto.prepare_publish_candidate(
                    ws, base["results_p"], base["gate_p"], tmp / "mixed-missing-out",
                    expected_base_sha=base["sha"], candidate_packages=[bad_pkg],
                    expected_run_id="123", expected_run_attempt="2",
                    expected_git_commit="a" * 40, expected_seed="20261224",
                    require_lightweight=True,
                )

            # Zero new candidates: unified queue count 0, no candidate package,
            # publish remains base-only and succeeds.
            exp0, meta0 = write_candidate_sources(tmp, [], prefix="zero")
            zsnap, zmanifest = candidates.prepare_candidate_extension(
                ws / light.FULL_SNAPSHOT, exp0, meta0, "daily", candidates_only=True)
            self.assertEqual(zmanifest["candidate_count"], 0)
            self.assertEqual(zsnap, [])
            mf_zero = auto.prepare_publish_candidate(
                ws, base["results_p"], base["gate_p"], tmp / "zero-out",
                expected_base_sha=base["sha"],
                expected_run_id="123", expected_run_attempt="2",
                expected_git_commit="a" * 40, expected_seed="20261224",
                require_lightweight=True,
            )
            self.assertEqual(mf_zero["tested_candidate_count"], 0)
            self.assertEqual(mf_zero["candidate_accepted_total"], 0)
            self.assertEqual(mf_zero["total_sources"], 211)

    def test_report_seed_matches_actual_round_and_prefilter_is_distinct(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = self._prepare_case(
                tmp,
                lambda source: fake_passed(0, seed="20261225", source=source),
                seed="20261225")
            prepared = Path(tmp) / "prepared"
            auto.prepare_publish_candidate(
                case["ws"], case["results_p"], case["gate_p"], prepared,
                expected_base_sha=case["base_sha"],
                candidate_packages=self._pkg(case),
                expected_run_id="123", expected_run_attempt="2",
                expected_git_commit="a" * 40, expected_seed="20261225",
                require_lightweight=True,
            )
            report = json.loads((prepared / light.FULL_REPORT_JSON).read_text("utf-8"))
            meta = report["lightweight_validation"]
            self.assertEqual(meta["sampling_seed"], "20261225")
            self.assertEqual(meta["prefilter_sampling_seed"], "20261224")
            self.assertIn("pre-screen", meta["prefilter_note"].lower())
            self.assertIn("20261224", meta["prefilter_note"])
            self.assertIn("sampling_seed", meta["prefilter_note"])
            self.assertEqual(weekly_mod.WEEKLY_PREFILTER_SAMPLING_SEED, "20261224")
            self.assertEqual(weekly_mod.WEEKLY_PREFILTER_SAMPLING_SEED,
                             light.LIGHT_PREFILTER_SEED)
            entries = {
                e["snapshot_index"]: e
                for e in json.loads(case["results_p"].read_text("utf-8"))["results"]
            }
            with self.assertRaisesRegex(ValueError, "LIGHT_REPORT_SEED_MISMATCH"):
                light.merge_light_entries(
                    json.loads(case["base_snapshot_path"].read_text("utf-8")),
                    entries, snapshot_sha256=case["base_sha"],
                    upstream_commit=light.LIGHT_DEFAULT_UPSTREAM,
                    sampling_seed="20261224",
                )

    def test_publish_prepare_accepts_only_passed_reachable_candidate_and_preserves_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = self._prepare_case(tmp, lambda source: fake_passed(0, source=source))
            prepared = Path(tmp) / "prepared"
            manifest = auto.prepare_publish_candidate(
                case["ws"], case["results_p"], case["gate_p"], prepared,
                expected_base_sha=case["base_sha"],
                candidate_packages=self._pkg(case),
                expected_run_id="123", expected_run_attempt="2",
                expected_git_commit="a" * 40,
                expected_seed="20261224", require_lightweight=True,
            )
            self.assertEqual(manifest["validation_mode"], light.LIGHT_MODE)
            self.assertEqual(manifest["total_sources"], 212)
            self.assertEqual(manifest["candidate_accepted_total"], 1)
            self.assertEqual(manifest["tested_existing_count"], 211)
            self.assertEqual(manifest["tested_candidate_count"], 1)
            self.assertEqual(manifest["candidate_summary"]["mode"],
                             "split_base_plus_candidates_lightweight")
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
                candidate_packages=self._pkg(case),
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
            case = self._prepare_case(tmp, lambda source: fake_passed(0, source=source))
            prepared = Path(tmp) / "prepared"
            pkg = self._pkg(case)
            with self.assertRaisesRegex(ValueError, "LIGHT_CONTEXT_RUN_ID_MISMATCH"):
                auto.prepare_publish_candidate(
                    case["ws"], case["results_p"], case["gate_p"], prepared,
                    expected_base_sha=case["base_sha"], candidate_packages=pkg,
                    expected_run_id="999", expected_run_attempt="2",
                    expected_git_commit="a" * 40,
                )
            gate = json.loads(case["cand_gate_p"].read_text("utf-8"))
            gate["ok"] = False
            gate["errors"] = ["LIGHT_BATCH_ABNORMAL: light_batch_001"]
            bad_gate = Path(tmp) / "bad-gate.json"
            write_json(bad_gate, gate)
            bad_pkg = copy.deepcopy(pkg)
            bad_pkg[0]["gate"] = str(bad_gate)
            with self.assertRaisesRegex(ValueError, "LIGHT_GATE_FAILED"):
                auto.prepare_publish_candidate(
                    case["ws"], case["results_p"], case["gate_p"], prepared,
                    expected_base_sha=case["base_sha"], candidate_packages=bad_pkg,
                    expected_run_id="123", expected_run_attempt="2",
                    expected_git_commit="a" * 40,
                )
            bad_pkg = copy.deepcopy(pkg)
            bad_pkg[0]["gate"] = str(Path(tmp) / "missing-gate.json")
            with self.assertRaisesRegex(ValueError, "LIGHT_CANDIDATE_ARTIFACT_MISSING"):
                auto.prepare_publish_candidate(
                    case["ws"], case["results_p"], case["gate_p"], prepared,
                    expected_base_sha=case["base_sha"], candidate_packages=bad_pkg,
                    expected_run_id="123", expected_run_attempt="2",
                    expected_git_commit="a" * 40,
                )
            # Fake pass: tampered candidate result evidence is rejected.
            bad_results = json.loads(case["cand_results_p"].read_text("utf-8"))
            bad_results["results"][0]["verification"]["sampling"]["index"] = 0
            bad_results_p = Path(tmp) / "bad-cand-results.json"
            write_json(bad_results_p, bad_results)
            bad_pkg = copy.deepcopy(pkg)
            bad_pkg[0]["results"] = str(bad_results_p)
            with self.assertRaisesRegex(ValueError, "LIGHT_GATE_FAILED|LIGHT_SAMPLING_INDEX_MISMATCH"):
                auto.prepare_publish_candidate(
                    case["ws"], case["results_p"], case["gate_p"], prepared,
                    expected_base_sha=case["base_sha"], candidate_packages=bad_pkg,
                    expected_run_id="123", expected_run_attempt="2",
                    expected_git_commit="a" * 40,
                )

    def test_publish_prepare_cli_roundtrip_and_nonzero_on_bad_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = self._prepare_case(tmp, lambda source: fake_passed(0, source=source))
            prepared = Path(tmp) / "cli-prepared"
            args = [
                sys.executable, "-B", "tools/legado_automation.py", "publish-prepare",
                "--base-dir", str(case["ws"]),
                "--out-dir", str(prepared),
                "--expected-base-sha", case["base_sha"],
                "--expected-run-id", "123",
                "--expected-run-attempt", "2",
                "--expected-git-commit", "a" * 40,
                "--expected-seed", "20261224",
                "--require-lightweight",
                "--results", str(case["results_p"]),
                "--gate", str(case["gate_p"]),
                "--candidate-results", str(case["cand_results_p"]),
                "--candidate-gate", str(case["cand_gate_p"]),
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
            gate = json.loads(case["cand_gate_p"].read_text("utf-8"))
            gate["ok"] = False
            gate["errors"] = ["LIGHT_BATCH_ABNORMAL: light_batch_001"]
            bad_gate = Path(tmp) / "cli-bad-gate.json"
            write_json(bad_gate, gate)
            bad_args = list(args)
            bad_args[bad_args.index("--candidate-gate") + 1] = str(bad_gate)
            bad_args[bad_args.index("--out-dir") + 1] = str(Path(tmp) / "cli-bad-prepared")
            proc2 = subprocess.run(bad_args, cwd=ROOT, capture_output=True)
            stderr2 = proc2.stderr.decode("utf-8", "replace")
            self.assertNotEqual(proc2.returncode, 0)
            self.assertIn("LIGHT_GATE_FAILED", stderr2)
            self.assertFalse((Path(tmp) / "cli-bad-prepared" / "publish-manifest.json").exists())

    def test_publish_recomputes_sampling_rejects_index_swap_wrong_digest_quality_and_seed(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = self._prepare_case(tmp, lambda source: fake_passed(0, source=source))
            prepared = Path(tmp) / "prepared"
            base_results = json.loads(case["results_p"].read_text("utf-8"))
            base_gate = json.loads(case["gate_p"].read_text("utf-8"))
            # Choose a base passing entry whose source identity yields a
            # different random chapter index than its neighbour's index.
            passed = [e for e in base_results["results"]
                      if (e.get("verification") or {}).get("status") == "passed"]
            victim = passed[0]
            other = next(e for e in passed[1:]
                         if e["verification"]["sampling"]["index"] !=
                         victim["verification"]["sampling"]["index"])
            swapped = copy.deepcopy(base_results)
            target = swapped["results"][victim["snapshot_index"]]
            target["verification"]["sampling"] = copy.deepcopy(
                other["verification"]["sampling"])
            target["verification"]["samples"] = copy.deepcopy(
                other["verification"]["samples"])
            swapped_p = Path(tmp) / "swapped-index.json"
            write_json(swapped_p, swapped)
            # Self-check allows non-publishable results; production publish
            # recomputes from source identity + trusted seed and refuses swap.
            with self.assertRaisesRegex(ValueError,
                                        "LIGHT_SAMPLING_SOURCE_MISMATCH|LIGHT_SAMPLING_INDEX_MISMATCH"):
                light.prepare_light_publish(
                    case["ws"], swapped_p, case["gate_p"], prepared,
                    expected_run_id="123", expected_run_attempt="2",
                    expected_git_commit="a" * 40, expected_seed="20261224",
                )
            # Wrong source digest is rejected even with same index.
            wrong_key = copy.deepcopy(base_results)
            bad = wrong_key["results"][victim["snapshot_index"]]
            bad["verification"]["sampling"]["source_key_sha256"] = "f" * 64
            wrong_key_p = Path(tmp) / "wrong-key.json"
            write_json(wrong_key_p, wrong_key)
            with self.assertRaisesRegex(ValueError, "LIGHT_SAMPLING_SOURCE_MISMATCH"):
                light.prepare_light_publish(
                    case["ws"], wrong_key_p, case["gate_p"], prepared,
                    expected_run_id="123", expected_run_attempt="2",
                    expected_git_commit="a" * 40, expected_seed="20261224",
                )
            # Low quality / bad digest fake pass rejected.
            low_quality = copy.deepcopy(base_results)
            bad = low_quality["results"][victim["snapshot_index"]]
            bad["verification"]["samples"][0]["text_ratio"] = 0.01
            low_p = Path(tmp) / "low-quality.json"
            write_json(low_p, low_quality)
            with self.assertRaisesRegex(ValueError, "LIGHT_SAMPLE_QUALITY_INVALID"):
                light.prepare_light_publish(
                    case["ws"], low_p, case["gate_p"], prepared,
                    expected_run_id="123", expected_run_attempt="2",
                    expected_git_commit="a" * 40, expected_seed="20261224",
                )
            bad_digest = copy.deepcopy(base_results)
            bad = bad_digest["results"][victim["snapshot_index"]]
            bad["verification"]["samples"][0]["sha256"] = "not-a-digest"
            digest_p = Path(tmp) / "bad-digest.json"
            write_json(digest_p, bad_digest)
            with self.assertRaisesRegex(ValueError, "LIGHT_SAMPLE_DIGEST_INVALID"):
                light.prepare_light_publish(
                    case["ws"], digest_p, case["gate_p"], prepared,
                    expected_run_id="123", expected_run_attempt="2",
                    expected_git_commit="a" * 40, expected_seed="20261224",
                )
            # Trusted plan-date seed mismatch rejected; lightweight production
            # publish refuses legacy evidence kinds.
            with self.assertRaisesRegex(ValueError, "LIGHT_SEED_MISMATCH"):
                light.prepare_light_publish(
                    case["ws"], case["results_p"], case["gate_p"], prepared,
                    expected_run_id="123", expected_run_attempt="2",
                    expected_git_commit="a" * 40, expected_seed="20261225",
                )
            legacy = {
                "kind": "legado-full-results", "snapshot_sha256": case["base_sha"],
                "results": [], "gate": base_gate,
            }
            legacy_p = Path(tmp) / "legacy-results.json"
            write_json(legacy_p, legacy)
            legacy_gate_p = Path(tmp) / "legacy-gate.json"
            write_json(legacy_gate_p, {"kind": "legado-full-gate", "ok": True})
            with self.assertRaisesRegex(ValueError, "LIGHTWEIGHT_RESULTS_REQUIRED"):
                auto.prepare_publish_candidate(
                    case["ws"], legacy_p, legacy_gate_p, prepared,
                    expected_base_sha=case["base_sha"],
                    require_lightweight=True,
                )

    def test_publish_rejects_internal_exception_batch_even_with_other_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = fixture_workspace(tmp)
            base_path = ws / light.FULL_SNAPSHOT
            raw = base_path.read_bytes()
            sha = hashlib.sha256(raw).hexdigest()
            snapshot = json.loads(raw.decode("utf-8"))
            plan = light.build_light_plan(len(snapshot), sha, "20261224", 50)
            context = {
                "collection": "base", "git_commit": "a" * 40,
                "upstream_commit": light.LIGHT_DEFAULT_UPSTREAM,
                "snapshot_sha256": sha, "plan_sha256": light.plan_sha256(plan),
                "run_id": "123", "run_attempt": "2",
                "frozen_at": "2026-12-25T00:00:00Z",
            }
            bundle = light.run_validation(
                snapshot, snapshot_sha256=sha, context=context,
                generated_at="2026-12-25T00:00:00Z", workers=4,
                verify_fn=lambda source, sid: (
                    (_ for _ in ()).throw(RuntimeError("boom"))
                    if int(sid.split("_")[-1]) == 7
                    else fake_passed(int(sid.split("_")[-1]), source=source)),
                probe_fn=lambda url: {"status": light.NETWORK_REACHABLE,
                                      "reason_code": "http_200", "http_status": 200},
            )
            self.assertFalse(bundle["gate"]["ok"])
            results_p = Path(tmp) / "res.json"
            gate_p = Path(tmp) / "gate.json"
            write_json(results_p, bundle["results"])
            write_json(gate_p, bundle["gate"])
            # Results preserve all 211 entries; exception batch blocks publish.
            self.assertEqual(len(bundle["results"]["results"]), 211)
            with self.assertRaisesRegex(ValueError, "LIGHT_GATE_FAILED"):
                light.prepare_light_publish(
                    ws, results_p, gate_p, Path(tmp) / "prepared",
                    expected_run_id="123", expected_run_attempt="2",
                    expected_git_commit="a" * 40, expected_seed="20261224",
                )
            self.assertFalse((Path(tmp) / "prepared" / "publish-manifest.json").exists())


class LightWorkflowContractTests(unittest.TestCase):
    def test_production_automation_is_engine_less_and_official_flow_is_historical(self):
        automation = AUTOMATION.read_text("utf-8")
        self.assertIn("cron: '17 19 * * *'", automation)
        self.assertIn("tools/legado_automation.py plan", automation)
        self.assertNotIn("uses: ./.github/workflows/legado-full.yml", automation)
        self.assertNotIn("apk-prepare", automation)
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
        self.assertIn("daily-candidates-validation", automation)
        self.assertIn("--collection base", automation)
        self.assertIn("--collection candidates", automation)
        self.assertIn("--candidates-only", automation)
        self.assertIn("--require-lightweight", automation)
        self.assertIn("--expected-seed", automation)
        self.assertIn("legado-light-${{ github.run_id }}-${{ github.run_attempt }}-base", automation)
        self.assertIn("legado-light-${{ github.run_id }}-${{ github.run_attempt }}-candidates", automation)
        self.assertNotIn("light-${{ github.run_id }}-${{ github.run_attempt }}-daily", automation)
        self.assertIn("light-results.json", automation)
        self.assertIn("light-gate.json", automation)
        self.assertIn("candidate-manifest.json", automation)
        self.assertIn("PUBLISH_EXPECTED_ARTIFACT_MISSING", automation)
        self.assertIn("github.event_name == 'schedule'", automation)
        self.assertIn("needs.full-validation.result == 'success'", automation)
        self.assertIn("needs.daily-candidates-validation.result == 'success'", automation)
        # Production recovery for old official-engine artifacts is explicitly
        # disabled; only historical trial/full workflows retain it.
        for gone in ("resume_run_id", "resume_artifact", "resume-metadata",
                     "legado_resume.py", "resume-input-guard"):
            self.assertNotIn(gone, automation)
        # No full-suite discover and no slow historical shell/emulator tests.
        self.assertNotIn("unittest discover", automation)
        self.assertNotIn("tests.test_legado_full -v", automation)
        self.assertNotIn("tests.test_legado_weekly -v", automation)
        self.assertNotIn("tests.test_legado_candidates -v", automation)
        self.assertIn("FullWorkflowAndKotlinContractTests", automation)
        # Stock validation runs in parallel with weekly/monthly collection and
        # only after dedupe are new candidates validated (no double run).
        full_job = automation.split("  full-validation:\n", 1)[1].split("  daily-candidates-validation:\n", 1)[0]
        self.assertIn("needs:\n      - plan", full_job)
        self.assertNotIn("prepare-daily-candidates", full_job)
        self.assertNotIn("source-export", full_job)
        cand_job = automation.split("  daily-candidates-validation:\n", 1)[1].split("  publish:\n", 1)[0]
        self.assertIn("- prepare-daily-candidates", cand_job)
        self.assertIn("--candidates-only", cand_job)
        weekly = automation.split("  weekly-incremental:\n", 1)[1].split("  monthly-history:\n", 1)[0]
        self.assertIn("needs: plan", weekly)
        monthly = automation.split("  monthly-history:\n", 1)[1].split("  prepare-daily-candidates:\n", 1)[0]
        self.assertIn("needs: plan", monthly)
        prep = automation.split("  prepare-daily-candidates:\n", 1)[1].split("  full-validation:\n", 1)[0]
        self.assertIn("- weekly-incremental", prep)
        self.assertIn("- monthly-history", prep)
        self.assertIn("merge-sources", prep)
        self.assertIn("--candidates-only", prep)
        self.assertEqual(automation.count("contents: write"), 1)
        publish = automation.split("  publish:\n", 1)[1]
        self.assertIn("contents: write", publish)
        self.assertIn("publish-prepare", publish)
        self.assertIn('tools/legado_automation.py "${ARGS[@]}"', publish)
        self.assertIn("--require-lightweight", publish)
        self.assertIn("--expected-seed \"$PLAN_RUN_KEY\"", publish)
        self.assertIn("tools/legado_automation.py publish-guard", publish)
        self.assertIn("verify-full-artifacts", publish)
        self.assertIn("verify-default-artifacts", publish)
        self.assertIn("tests.test_legado_light tests.test_legado_automation.WorkflowContractTests",
                      publish)
        # Write stage never runs source collection/verification or external rules.
        for forbidden in ("discover.py", "build.py", "web_sources.py", "legado_light.py validate",
                          "retry_sources.py", "review_retry.py"):
            self.assertNotIn(forbidden, publish)
        full = FULL_WORKFLOW.read_text("utf-8")
        self.assertIn("历史对照", full)
        self.assertNotIn("\n  push:\n", full)
        self.assertIn("workflow_call:", full)
        # Historical official-engine flow keeps its old manual resume code.
        self.assertIn("resume_run_id", full)
        self.assertIn("resume_artifact", full)
        trial = TRIAL_WORKFLOW.read_text("utf-8")
        self.assertIn("历史对照", trial)
        self.assertIn("workflow_dispatch:", trial)
        self.assertNotIn("\n  push:\n", trial)
        self.assertIn("resume_run_id", trial)
        self.assertIn("resume_artifact", trial)
        self.assertIn("legado_resume.py", trial)

    def test_daily_weekly_monthly_combinations_and_plan_date_seed(self):
        cases = [
            ("2026-12-24T19:17:00Z", ["full"]),
            ("2026-12-25T19:17:00Z", ["full", "weekly_incremental"]),
            ("2026-12-31T19:17:00Z", ["full", "monthly_history"]),
            ("2026-01-02T19:17:00Z", ["full", "weekly_incremental"]),
            ("2026-12-25T19:17:00Z", None),
        ]
        for utc, expected in cases:
            plan = auto.build_schedule_plan(utc)
            if expected is not None:
                self.assertEqual(plan["task_ids"], expected)
            self.assertEqual(len(plan["task_ids"]), len(set(plan["task_ids"])))
            seed = light.default_light_seed(datetime.fromisoformat(utc.replace("Z", "+00:00")))
            self.assertEqual(seed, plan["run_key"])
            self.assertTrue(light.LIGHT_SEED_RE.fullmatch(seed))
        both = auto.build_schedule_plan("2027-12-31T19:17:00Z")
        self.assertEqual(both["task_ids"], ["full", "weekly_incremental", "monthly_history"])
        self.assertTrue(both["merged_same_day"])
        self.assertEqual(both["run_key"], light.default_light_seed(
            datetime.fromisoformat("2027-12-31T19:17:00+00:00")))

    def test_lightweight_docs_and_legacy_evidence_are_preserved(self):
        docs = (ROOT / "docs/legado-automation.md").read_text("utf-8")
        self.assertIn("无引擎轻量验证", docs)
        self.assertIn("随机一章", docs)
        self.assertIn("待复核", docs)
        self.assertIn("早期+晚期", docs)
        self.assertIn("真实搜索", docs)
        self.assertIn("internal_exception", docs)
        self.assertIn("按源身份核对原存量", docs)
        self.assertIn("停用", docs)
        self.assertIn("不兼容旧官方引擎人工恢复", docs)
        self.assertTrue((ROOT / "docs/legado-sharded-weekly.md").is_file())
        self.assertTrue((ROOT / ".github/workflows/legado-full.yml").is_file())
        self.assertTrue((ROOT / "tests/fixtures/legado-211-baseline.json").is_file())


if __name__ == "__main__":
    unittest.main()
