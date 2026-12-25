import contextlib
import hashlib
import io
import json
import math
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import discover as discover_mod  # noqa: E402
import legado_weekly as weekly  # noqa: E402
import web_sources  # noqa: E402
from legado_audit import pipeline  # noqa: E402
from legado_audit.cache import (  # noqa: E402
    cache_entry_fresh, is_transient_failure, rule_digest, sanitize_cached_result,
)
from legado_audit.verifier import (  # noqa: E402
    HostCircuitBreaker, HostRateLimiter, HttpClient, VerifyConfig,
)


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sample_source(name="测试书源", url="https://newbook.org", **extra):
    src = {
        "bookSourceName": name,
        "bookSourceUrl": url,
        "bookSourceType": 0,
        "searchUrl": "/s?q={{key}}",
        "ruleSearch": {"bookList": "li", "name": "a@text", "bookUrl": "a@href"},
        "ruleToc": {"chapterList": "li", "chapterName": "a@text", "chapterUrl": "a@href"},
        "ruleContent": {"content": "div@text"},
    }
    src.update(extra)
    return src


def sample_pending(cid="c1", source=None, site="newbook.org"):
    rec = {
        "candidate_id": cid,
        "source": source or sample_source(),
        "site_key": site,
        "repo": "owner/repo",
        "file": "sources.json",
        "source_url": "https://raw.example/sources.json",
        "license": "MIT",
        "retrieved_at": "2026-12-25T00:00:00Z",
    }
    return rec


def feed_response(rows=None, *, html=None, status=200, ok=True, error_type=""):
    if html is not None:
        text = html
        body = html.encode("utf-8")
    else:
        body = json.dumps(rows if rows is not None else [], ensure_ascii=False).encode("utf-8")
        text = body.decode("utf-8")
    return SimpleNamespace(ok=ok, status=status, truncated=False, body=body,
                           text=text, error_type=error_type)


def miao_index_html(links):
    parts = []
    for idx, url in enumerate(links, 1):
        parts.append(f'<h1>基准文库{idx}</h1>'
                     f'<a href="yuedu://booksource/importonline?src={url}">导入</a>')
    return "".join(parts)


class FeedFakeClient:
    def __init__(self, handler):
        self.handler = handler
        self.request_count = 0
        self.calls = []

    def fetch(self, url, *args, **kwargs):
        self.request_count += 1
        self.calls.append(url)
        return self.handler(url, self.request_count)


def prepare_web_verify_root(root: Path) -> None:
    (root / "dist").mkdir(parents=True, exist_ok=True)
    (root / "tools").mkdir(parents=True, exist_ok=True)
    (root / "tools/excluded_sites.txt").write_text("", encoding="utf-8")
    write_json(root / "dist/legado-free-text-sources.meta.json", {"items": []})
    cache_dir = root / "cache/web"
    cache_dir.mkdir(parents=True, exist_ok=True)
    write_json(cache_dir / "web-feeds.json", [])
    write_json(cache_dir / "miao-feeds.json", [])


def sample_evidence():
    return {
        "access_path": "search",
        "book_title": "测试小说",
        "author": "作者",
        "book_url": "https://newbook.org/book/1",
        "toc_url": "https://newbook.org/book/1/all",
        "chapter_count": 20,
        "toc_extra_pages": 0,
        "sampled_indices": [0, 19],
        "samples": [
            {"chapter_index": 0, "final_url": "https://newbook.org/c/1", "ok": True,
             "chars": 500, "cjk": 300, "sha256": "a" * 64},
            {"chapter_index": 19, "final_url": "https://newbook.org/c/2", "ok": True,
             "chars": 520, "cjk": 320, "sha256": "b" * 64},
        ],
        "redirects": [],
    }


class _FakeResponse:
    def __init__(self, url, body=b"ok", status=200, headers=None):
        self.url = url
        self._body = body
        self.status = status
        self.headers = headers or {"Content-Type": "text/html; charset=utf-8"}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def geturl(self):
        return self.url

    def read(self, _n=-1):
        return self._body


class _FakeOpener:
    def __init__(self, outcomes=None, body=b"ok", on_open=None):
        self.outcomes = list(outcomes or [])
        self.calls = 0
        self.urls = []
        self.body = body
        self.on_open = on_open

    def open(self, req, timeout=None):
        self.calls += 1
        self.urls.append(req.full_url)
        if self.on_open:
            self.on_open(self.calls, req.full_url)
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        if outcome == "fail":
            raise urllib.error.URLError("network down")
        return _FakeResponse(req.full_url, body=self.body)


class CircuitAndLimiterTests(unittest.TestCase):
    def make_client(self, breaker, limiter=None):
        client = HttpClient(
            timeout=0.1, max_retries=0, min_interval=0, max_bytes=100,
            limiter=limiter or HostRateLimiter(0), circuit_breaker=breaker,
        )
        return client

    def test_consecutive_network_failures_defer_host_then_probe_after_cooldown(self):
        clock = [1000.0]
        breaker = HostCircuitBreaker(2, 60.0, clock=lambda: clock[0])
        client = self.make_client(breaker)
        opener = _FakeOpener(["fail", "fail", "ok", "ok"])
        client._opener = opener

        first = client.fetch("https://a.example/one")
        second = client.fetch("https://a.example/two")
        self.assertFalse(first.ok)
        self.assertFalse(second.ok)
        self.assertEqual((first.error_type, second.error_type), ("network", "network"))
        self.assertEqual(opener.calls, 2)
        self.assertEqual(breaker.failure_count("https://a.example/x"), 2)

        deferred = client.fetch("https://a.example/three")
        self.assertFalse(deferred.ok)
        self.assertEqual(deferred.error_type, "host_deferred")
        self.assertEqual(opener.calls, 2)
        self.assertEqual(client.request_count, 2)
        self.assertGreater(breaker.deferred_remaining("https://a.example/x"), 0)

        # A different host is independent from the deferred host.
        other = client.fetch("https://b.example/one")
        self.assertTrue(other.ok)
        self.assertEqual(opener.calls, 3)

        # After cooldown the half-open probe is allowed and success resets state.
        clock[0] += 61.0
        self.assertTrue(breaker.allow("https://a.example/x"))
        probe = client.fetch("https://a.example/four")
        self.assertTrue(probe.ok)
        self.assertEqual(opener.calls, 4)
        self.assertEqual(breaker.failure_count("https://a.example/x"), 0)
        self.assertEqual(breaker.deferred_remaining("https://a.example/x"), 0.0)

    def test_failed_half_open_probe_reopens_cooldown_and_same_host_is_serialized(self):
        clock = [2000.0]
        breaker = HostCircuitBreaker(1, 30.0, clock=lambda: clock[0])
        client = self.make_client(breaker)
        opener = _FakeOpener(["fail", "fail", "ok"])
        client._opener = opener
        self.assertFalse(client.fetch("https://dead.example/a").ok)
        self.assertEqual(client.fetch("https://dead.example/b").error_type, "host_deferred")
        self.assertEqual(opener.calls, 1)
        clock[0] += 31.0
        self.assertFalse(client.fetch("https://dead.example/c").ok)
        self.assertEqual(opener.calls, 2)
        self.assertGreater(breaker.deferred_remaining("https://dead.example/x"), 0)
        self.assertFalse(client.fetch("https://dead.example/d").ok)
        self.assertEqual(opener.calls, 2)
        clock[0] += 31.0
        self.assertTrue(client.fetch("https://dead.example/e").ok)
        self.assertEqual(opener.calls, 3)

        shared = HostRateLimiter(0.05)
        starts = []
        lock = threading.Lock()

        def opened(_n, _url):
            with lock:
                starts.append(time.monotonic())

        first = self.make_client(HostCircuitBreaker(3, 60), limiter=shared)
        second = self.make_client(HostCircuitBreaker(3, 60), limiter=shared)
        self.assertIs(first.limiter, shared)
        self.assertIs(second.limiter, shared)
        first._opener = _FakeOpener(on_open=opened)
        second._opener = _FakeOpener(on_open=opened)

        def call(client):
            with contextlib.redirect_stdout(io.StringIO()):
                client.fetch("https://same.example/x")

        threads = [threading.Thread(target=call, args=(first,)),
                   threading.Thread(target=call, args=(second,))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=3)
        self.assertEqual(len(starts), 2)
        self.assertGreaterEqual(max(starts) - min(starts), 0.04)


class IncrementalDiscoveryTests(unittest.TestCase):
    def _run_discover(self, root, items, fake_scan, *, incremental=True,
                      max_age=192.0):
        def fake_search(path, queries, refresh=False, sleep_sec=7.0):
            return {"mode": "repositories", "queries": {
                q: {"q": q, "ok": True, "status": 200, "items": items if i == 0 else []}
                for i, q in enumerate(queries)
            }}

        with mock.patch.object(discover_mod, "github_search", side_effect=fake_search), \
             mock.patch.object(discover_mod, "scan_repo_tarball", side_effect=fake_scan), \
             contextlib.redirect_stdout(io.StringIO()):
            return discover_mod.discover(
                str(root), refresh=False, incremental=incremental,
                scan_max_age_hours=max_age, search_sleep=0.0,
            )

    def test_incremental_reuses_same_upstream_version_and_rechecks_changed_expired_or_missing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo_items = [
                {"full_name": "owner/one", "html_url": "https://github.com/owner/one",
                 "description": "legado 书源", "default_branch": "main", "size": 100,
                 "stargazers_count": 10, "pushed_at": "2026-12-20T00:00:00Z",
                 "updated_at": "2026-12-20T00:00:00Z", "topics": ["legado"]},
                {"full_name": "owner/two", "html_url": "https://github.com/owner/two",
                 "description": "legado 书源", "default_branch": "main", "size": 100,
                 "stargazers_count": 5, "pushed_at": "2026-12-20T00:00:00Z",
                 "updated_at": "2026-12-20T00:00:00Z", "topics": ["legado"]},
            ]
            scan_calls = []
            metrics = {"cold_sec": 0.0, "warm_sec": 0.0}

            def fake_scan(root_p, repo_meta, extracted_by_key=None, refresh=False, log=None):
                scan_calls.append(repo_meta["full_name"])
                time.sleep(0.02)
                fn = repo_meta["full_name"]
                fspec = {
                    "repo": fn, "file": "sources.json",
                    "url": f"https://raw.example/{fn}", "retrieved_at": discover_mod.utc_now(),
                    "license": "MIT", "sources": [sample_source(name=fn, url=f"https://{fn.split('/')[1]}.example")],
                    "dedup_new": True, "scan_method": "codeload_tarball",
                }
                if extracted_by_key is not None:
                    extracted_by_key[(fn, "sources.json")] = fspec
                now = discover_mod.utc_now()
                return {
                    "repo": fn, "status": "sources_found", "method": "codeload_tarball",
                    "scanned_at": now, "retrieved_at": now, "files_with_sources": [
                        {"path": "sources.json", "count": 1, "url": fspec["url"],
                         "retrieved_at": now}],
                    "sources_total": 1, "files_ok": 1,
                    "entries": [{"repo": fn, "file": "sources.json", "url": fspec["url"],
                                 "retrieved_at": now, "status": "success",
                                 "kind": "book_sources", "candidate_count": 1}],
                    "skipped": {},
                }

            started = time.perf_counter()
            cold = self._run_discover(root, repo_items, fake_scan, incremental=True)
            metrics["cold_sec"] = time.perf_counter() - started
            self.assertEqual(cold["discovery_summary"]["new_repos_scanned_this_run"], 2)
            self.assertEqual(len(scan_calls), 2)

            started = time.perf_counter()
            warm = self._run_discover(root, repo_items, fake_scan, incremental=True)
            metrics["warm_sec"] = time.perf_counter() - started
            self.assertEqual(warm["discovery_summary"]["new_repos_scanned_this_run"], 0)
            self.assertEqual(warm["discovery_summary"]["new_repos_reused_recent_cache"], 2)
            self.assertEqual(len(scan_calls), 2)
            self.assertLess(metrics["warm_sec"], metrics["cold_sec"])

            # Upstream version change invalidates only the changed repo.
            changed_items = [dict(repo_items[0], pushed_at="2026-12-24T00:00:00Z"),
                             repo_items[1]]
            changed = self._run_discover(root, changed_items, fake_scan, incremental=True)
            self.assertEqual(changed["discovery_summary"]["new_repos_scanned_this_run"], 1)
            self.assertEqual(scan_calls, ["owner/one", "owner/two", "owner/one"])

            # Expired cache re-verifies.
            self._run_discover(root, changed_items, fake_scan, incremental=True, max_age=0.0)
            self.assertEqual(len(scan_calls), 5)

            # Missing extracted source payload re-verifies even with a fresh scan cache.
            extracted_path = root / "cache/discovery/extracted_sources.json"
            extracted = json.loads(extracted_path.read_text("utf-8"))
            extracted["files"] = [f for f in extracted["files"] if f.get("repo") != "owner/two"]
            extracted_path.write_text(json.dumps(extracted, ensure_ascii=False), encoding="utf-8")
            missing = self._run_discover(root, changed_items, fake_scan, incremental=True)
            self.assertEqual(missing["discovery_summary"]["new_repos_scanned_this_run"], 1)
            self.assertEqual(scan_calls[-1], "owner/two")

            # Same count but changed rule content invalidates the scan cache too.
            extracted = json.loads(extracted_path.read_text("utf-8"))
            target = next(f for f in extracted["files"] if f.get("repo") == "owner/one")
            target["sources"][0]["searchUrl"] = "/tampered?q={{key}}"
            extracted_path.write_text(json.dumps(extracted, ensure_ascii=False), encoding="utf-8")
            tampered = self._run_discover(root, changed_items, fake_scan, incremental=True)
            self.assertEqual(tampered["discovery_summary"]["new_repos_scanned_this_run"], 1)
            self.assertEqual(scan_calls[-1], "owner/one")


class _FakePipelineVerifier:
    calls = []

    def __init__(self, config, http_client):
        self.config = config
        self.http = http_client

    def verify(self, source, source_id="", source_meta=None):
        type(self).calls.append(source_id)
        time.sleep(0.02)
        return {
            "candidate_id": source_id,
            "name": source.get("bookSourceName"),
            "bookSourceUrl": source.get("bookSourceUrl"),
            "started_at": "2026-12-25T00:00:00Z",
            "elapsed_sec": 0.02,
            "status": "passed",
            "category": "ok",
            "reason_code": "passed",
            "reason": "ok",
            "access_path": "search",
            "steps": {"search": {"status": "ok"}},
            "evidence": {"access_path": "search", "samples": [], "text": "PRIVATE_BODY"},
            "http_stats": {"requests": 1, "errors": 0},
        }


class IncrementalVerificationCacheTests(unittest.TestCase):
    def run_cache(self, root, pending, *, refresh=False, max_age=24.0, config=None):
        sites = {}
        for rec in pending:
            sites.setdefault(rec["site_key"], {"pending": []})["pending"].append(rec)
        cfg = config or VerifyConfig(timeout=6, max_retries=1, host_min_interval=0.5)
        return pipeline.run_verification(
            sorted(sites), sites, pending, str(root), cfg, workers=1,
            refresh=refresh, cache_max_age_hours=max_age,
        )

    def test_rule_and_config_digest_expiry_and_cache_missing_control_reuse(self):
        _FakePipelineVerifier.calls = []
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(pipeline, "Verifier", _FakePipelineVerifier):
            root = Path(td)
            pending = [
                sample_pending("c1", sample_source("One", "https://one.example"), "one.example"),
                sample_pending("c2", sample_source("Two", "https://two.example"), "two.example"),
            ]
            cold_start = time.perf_counter()
            cold = self.run_cache(root, pending, refresh=True)
            cold_elapsed = time.perf_counter() - cold_start
            self.assertEqual(len(_FakePipelineVerifier.calls), 2)
            self.assertEqual(cold["cached_reused"], 0)
            cache_text = (root / "cache/verification/results.json").read_text("utf-8")
            self.assertNotIn("PRIVATE_BODY", cache_text)
            self.assertNotIn('"text"', cache_text)
            self.assertIn("rule_sha256", cache_text)

            warm_start = time.perf_counter()
            warm = self.run_cache(root, pending, refresh=False, max_age=24.0)
            warm_elapsed = time.perf_counter() - warm_start
            self.assertEqual(len(_FakePipelineVerifier.calls), 2)
            self.assertEqual(warm["cached_reused"], 2)
            self.assertTrue(all(r.get("cache_reused") for r in warm["results"].values()))
            self.assertLess(warm_elapsed, cold_elapsed)

            # Cosmetic-only metadata change keeps the same rule digest and reuses.
            cosmetic = [sample_pending(
                "c1", sample_source("Renamed", "https://one.example"), "one.example"),
                pending[1]]
            self.run_cache(root, cosmetic, refresh=False, max_age=24.0)
            self.assertEqual(len(_FakePipelineVerifier.calls), 2)

            # Rule change invalidates only that candidate.
            changed = [sample_pending(
                "c1", sample_source("One", "https://one.example", searchUrl="/s2?q={{key}}"),
                "one.example"), pending[1]]
            self.run_cache(root, changed, refresh=False, max_age=24.0)
            self.assertEqual(_FakePipelineVerifier.calls, ["c1", "c2", "c1"])

            # Verifier config change invalidates all entries.
            config = VerifyConfig(timeout=7, max_retries=1, host_min_interval=0.5)
            self.run_cache(root, changed, refresh=False, max_age=24.0, config=config)
            self.assertEqual(len(_FakePipelineVerifier.calls), 5)

            # Expired entries are re-verified.
            cache_path = root / "cache/verification/results.json"
            cache = json.loads(cache_path.read_text("utf-8"))
            for entry in cache.values():
                entry["verified_at_epoch"] = time.time() - 25 * 3600
            cache_path.write_text(json.dumps(cache), encoding="utf-8")
            self.run_cache(root, changed, refresh=False, max_age=24.0, config=config)
            self.assertEqual(len(_FakePipelineVerifier.calls), 7)

            # Missing cache is a cold re-verify, never a pass-through.
            cache_path.unlink()
            self.run_cache(root, changed, refresh=False, max_age=24.0, config=config)
            self.assertEqual(len(_FakePipelineVerifier.calls), 9)

    def test_transient_network_and_host_deferred_results_are_not_cached(self):
        class SequencedPipelineVerifier:
            calls = []
            outcomes = ["host_deferred", "network", "passed"]

            def __init__(self, config, http_client):
                self.config = config
                self.http = http_client

            def verify(self, source, source_id="", source_meta=None):
                type(self).calls.append(source_id)
                mode = type(self).outcomes.pop(0) if type(self).outcomes else "passed"
                base = {
                    "candidate_id": source_id, "name": source.get("bookSourceName"),
                    "bookSourceUrl": source.get("bookSourceUrl"),
                    "started_at": "2026-12-25T00:00:00Z", "elapsed_sec": 0.01,
                    "access_path": None, "steps": {}, "evidence": {},
                    "http_stats": {"requests": 0, "errors": 1},
                }
                if mode == "host_deferred":
                    return dict(base, status="failed", category="network",
                                reason_code="host_deferred",
                                reason="host temporarily deferred after consecutive network failures")
                if mode == "network":
                    return dict(base, status="failed", category="network",
                                reason_code="timeout", reason="timed out")
                return dict(base, status="passed", category="ok", reason_code="passed",
                            reason="ok", access_path="search",
                            evidence={"access_path": "search", "samples": []},
                            http_stats={"requests": 1, "errors": 0})

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(pipeline, "Verifier", SequencedPipelineVerifier):
            root = Path(td)
            pending = [
                sample_pending("c1", sample_source("One", "https://one.org"), "one.org"),
            ]
            SequencedPipelineVerifier.calls = []
            SequencedPipelineVerifier.outcomes = ["host_deferred", "network", "passed"]
            first = self.run_cache(root, pending, refresh=False, max_age=192.0)
            self.assertEqual(SequencedPipelineVerifier.calls, ["c1"])
            self.assertEqual(first["cached_reused"], 0)
            cache_path = root / "cache/verification/results.json"
            self.assertFalse(cache_path.exists() and "c1" in json.loads(
                cache_path.read_text("utf-8")
            ))

            # Next run must retry (no cached transient failure), then again.
            second = self.run_cache(root, pending, refresh=False, max_age=192.0)
            self.assertEqual(SequencedPipelineVerifier.calls, ["c1", "c1"])
            self.assertEqual(second["cached_reused"], 0)
            third = self.run_cache(root, pending, refresh=False, max_age=192.0)
            self.assertEqual(SequencedPipelineVerifier.calls, ["c1", "c1", "c1"])
            self.assertEqual(third["results"]["c1"]["status"], "passed")
            fourth = self.run_cache(root, pending, refresh=False, max_age=192.0)
            self.assertEqual(SequencedPipelineVerifier.calls, ["c1", "c1", "c1"])
            self.assertEqual(fourth["cached_reused"], 1)

    def test_sanitize_cached_result_strips_raw_payload_and_digest_ignores_cosmetics(self):
        clean = sanitize_cached_result({
            "status": "passed", "evidence": {"book_title": "T", "text": "X", "body": "Y",
                                             "samples": [{"chars": 1, "content": "Z"}]},
            "steps": {"search": {"error": "e", "html": "bad"}}, "private": "drop",
        })
        self.assertEqual(clean["status"], "passed")
        self.assertNotIn("private", clean)
        self.assertNotIn("text", clean["evidence"])
        self.assertNotIn("body", clean["evidence"])
        self.assertNotIn("content", clean["evidence"]["samples"][0])
        self.assertNotIn("html", clean["steps"]["search"])
        self.assertEqual(
            rule_digest(sample_source("A")),
            rule_digest(sample_source("B")),
        )
        self.assertNotEqual(
            rule_digest(sample_source("A")),
            rule_digest(sample_source("A", searchUrl="/other")),
        )
        entry = {"status": "passed", "rule_sha256": rule_digest(sample_source()),
                 "_verify_config_sha256": "cfg", "verified_at_epoch": 100.0}
        self.assertTrue(cache_entry_fresh(
            entry, rule_sha256=rule_digest(sample_source()), config_sha256="cfg",
            max_age_seconds=60, now_epoch=130.0))
        self.assertFalse(cache_entry_fresh(
            entry, rule_sha256=rule_digest(sample_source()), config_sha256="cfg",
            max_age_seconds=10, now_epoch=130.0))
        # Reject malformed/unsafe timestamps and mismatched rule/config digests.
        for bad in (True, float("nan"), float("inf"), "100", None):
            broken = dict(entry, verified_at_epoch=bad)
            self.assertFalse(cache_entry_fresh(
                broken, rule_sha256=rule_digest(sample_source()), config_sha256="cfg",
                max_age_seconds=60, now_epoch=130.0))
        future = dict(entry, verified_at_epoch=431.0)
        self.assertFalse(cache_entry_fresh(
            future, rule_sha256=rule_digest(sample_source()), config_sha256="cfg",
            max_age_seconds=60, now_epoch=130.0))
        self.assertFalse(cache_entry_fresh(
            dict(entry, status="partial"), rule_sha256=rule_digest(sample_source()),
            config_sha256="cfg", max_age_seconds=60, now_epoch=130.0))
        self.assertFalse(cache_entry_fresh(
            dict(entry, _verify_config_sha256="other"),
            rule_sha256=rule_digest(sample_source()), config_sha256="cfg",
            max_age_seconds=60, now_epoch=130.0))
        self.assertFalse(cache_entry_fresh(
            entry, rule_sha256=rule_digest(sample_source("Changed", searchUrl="/x")),
            config_sha256="cfg", max_age_seconds=60, now_epoch=130.0))
        sensitive = sanitize_cached_result({
            "status": "failed", "evidence": {"book_title": "T", "headers": {"Set-Cookie": "x"},
                                             "cookies": ["x"], "loginUrl": "https://x"},
        })
        self.assertEqual(sensitive["evidence"], {"book_title": "T"})
        # At 168h (<192h TTL), rule-level pass/parse failures can be reused, but
        # transient network/host_deferred failures must always be rejected.
        transient = dict(entry, status="failed", category="network",
                         reason_code="host_deferred",
                         verified_at_epoch=100.0)
        self.assertTrue(is_transient_failure(transient))
        self.assertFalse(cache_entry_fresh(
            transient, rule_sha256=rule_digest(sample_source()), config_sha256="cfg",
            max_age_seconds=192 * 3600, now_epoch=100.0 + 168 * 3600))
        network_only = dict(transient, reason_code="timeout")
        self.assertFalse(cache_entry_fresh(
            network_only, rule_sha256=rule_digest(sample_source()), config_sha256="cfg",
            max_age_seconds=192 * 3600, now_epoch=100.0 + 168 * 3600))
        permanent = dict(entry, status="failed", category="parse",
                         reason_code="content_too_short",
                         verified_at_epoch=100.0)
        self.assertFalse(is_transient_failure(permanent))
        self.assertTrue(cache_entry_fresh(
            permanent, rule_sha256=rule_digest(sample_source()), config_sha256="cfg",
            max_age_seconds=192 * 3600, now_epoch=100.0 + 168 * 3600))


class _FakeWebVerifier:
    calls = []

    def __init__(self, config, http_client):
        self.config = config
        self.http = http_client

    def verify(self, source, source_id="", source_meta=None):
        type(self).calls.append(source_id)
        time.sleep(0.2)
        self.http.request_count = getattr(self.http, "request_count", 0) + 1
        return {
            "status": "passed", "category": "ok", "reason_code": "passed", "reason": "ok",
            "access_path": "search", "evidence": sample_evidence() | {"text": "PRIVATE_BODY"},
            "started_at": "2026-12-25T00:00:00Z", "elapsed_sec": 0.01,
            "http_stats": {"requests": 1, "errors": 0},
        }


class WebChannelTests(unittest.TestCase):
    def test_collect_always_refreshes_lists_and_168h_changes_reuse_only_unchanged_rules(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prepare_web_verify_root(root)
            source_a = sample_source("源A", "https://web-a.org")
            source_b = sample_source("源B", "https://web-b.org")
            source_b_changed = sample_source(
                "源B", "https://web-b.org", searchUrl="/changed?q={{key}}"
            )
            source_c = sample_source("源C", "https://web-c.org")
            miao_a = sample_source("妙A", "https://miao-a.org")
            miao_b = sample_source("妙B", "https://miao-b.org")
            web_url = web_sources.FEEDS[0]
            miao_a_url = "https://miao1.org/a.json"
            miao_b_url = "https://miao2.org/b.json"
            phase = [1]

            def web_handler(url, _call):
                if url != web_url:
                    return feed_response([])
                rows = ([source_a, source_b] if phase[0] == 1
                        else [source_a, source_b_changed, source_c])
                return feed_response(rows)

            def miao_handler(url, _call):
                if url == web_sources.MIAO_INDEX_URL:
                    links = [miao_a_url] if phase[0] == 1 else [miao_a_url, miao_b_url]
                    return feed_response(html=miao_index_html(links))
                if url == miao_a_url:
                    return feed_response([miao_a])
                if url == miao_b_url:
                    return feed_response([miao_b])
                return feed_response([])

            web_client = FeedFakeClient(web_handler)
            miao_client = FeedFakeClient(miao_handler)
            web_first = web_sources.collect("web", root, client=web_client)
            miao_first = web_sources.collect("miao", root, client=miao_client)
            self.assertFalse(web_first["cached"])
            self.assertTrue(web_first["list_refreshed"])
            self.assertEqual(web_first["requests"], len(web_sources.FEEDS))
            self.assertEqual(miao_first["requests"], 2)  # directory + one feed
            self.assertEqual(web_first["records"], 2)
            self.assertEqual(miao_first["records"], 1)

            _FakeWebVerifier.calls = []
            with mock.patch.object(web_sources, "Verifier", _FakeWebVerifier):
                cold = web_sources.verify_new(
                    reuse=False, base_dir=str(root), cache_max_age_hours=192.0, workers=4
                )
                self.assertEqual(len(_FakeWebVerifier.calls), 3)
                self.assertEqual(cold["statistics"]["cache_reused"], 0)
                self.assertEqual(cold["statistics"]["verified_this_run"], 3)
                self.assertEqual(cold["statistics"]["requests"], 3)

                # Age every cached rule result to exactly 168h; 192h TTL still
                # permits unchanged rules to be reused.
                saved = root / "cache/web/attempts.jsonl"
                rows = [json.loads(line) for line in saved.read_text("utf-8").splitlines()]
                for row in rows:
                    for entry in row.values():
                        entry["verified_at_epoch"] = time.time() - 168 * 3600
                saved.write_text(
                    "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
                    encoding="utf-8",
                )

                # 168h later: both lists/directory are requested again; the same
                # feed URL has added+changed rules and miao added a new link.
                phase[0] = 2
                web_second = web_sources.collect(
                    "web", root, client=FeedFakeClient(web_handler)
                )
                miao_second = web_sources.collect(
                    "miao", root, client=FeedFakeClient(miao_handler)
                )
                self.assertFalse(web_second["cached"])
                self.assertFalse(miao_second["cached"])
                self.assertEqual(web_second["requests"], len(web_sources.FEEDS))
                self.assertEqual(miao_second["requests"], 3)  # directory + two feeds
                self.assertEqual(web_second["records"], 3)
                self.assertEqual(miao_second["records"], 2)
                web_records = json.loads(
                    (root / "cache/web/web-records.json").read_text("utf-8")
                )
                self.assertEqual(len(web_records), 3)
                self.assertEqual(web_records[1]["source"]["searchUrl"], "/changed?q={{key}}")
                self.assertEqual(web_records[2]["source"]["bookSourceUrl"], "https://web-c.org")
                miao_records = json.loads(
                    (root / "cache/web/miao-records.json").read_text("utf-8")
                )
                self.assertEqual([r["source"]["bookSourceUrl"] for r in miao_records],
                                 ["https://miao-a.org", "https://miao-b.org"])

                warm = web_sources.verify_new(
                    reuse=True, base_dir=str(root), cache_max_age_hours=192.0, workers=4
                )
                # A and miao-A unchanged -> reused; B changed, C added, miao-B
                # added by directory change -> 3 real verifications.
                self.assertEqual(len(_FakeWebVerifier.calls), 6)
                self.assertEqual(warm["statistics"]["cache_reused"], 2)
                self.assertEqual(warm["statistics"]["verified_this_run"], 3)
                self.assertEqual(warm["statistics"]["requests"], 3)
                self.assertEqual(warm["statistics"]["raw"], 5)

    def test_collect_retries_failed_or_deferred_feed_next_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            url = web_sources.FEEDS[0]
            source = sample_source("恢复源", "https://recover.org")
            outcomes = [
                feed_response(ok=False, status=503, error_type="http_error"),
                feed_response(ok=False, status=None, error_type="host_deferred"),
                feed_response([source]),
            ]

            def handler(call_url, _call):
                if call_url == url:
                    return outcomes.pop(0)
                return feed_response([])

            client = FeedFakeClient(handler)
            audits = []
            for _ in range(3):
                before = len(client.calls)
                result = web_sources.collect("web", root, client=client)
                self.assertFalse(result["cached"])
                self.assertTrue(result["list_refreshed"])
                self.assertEqual(result["requests"], len(web_sources.FEEDS))
                self.assertEqual(client.calls[before], url)
                audits.append(json.loads(
                    (root / "cache/web/web-feeds.json").read_text("utf-8")
                ))
            first = next(item for item in audits[0] if item["url"] == url)
            second = next(item for item in audits[1] if item["url"] == url)
            third = next(item for item in audits[2] if item["url"] == url)
            self.assertEqual((first["status"], first["count"]), (503, 0))
            self.assertEqual((second["status"], second["error_type"], second["count"]),
                             (None, "host_deferred", 0))
            self.assertEqual((third["status"], third["count"]), (200, 1))
            records = json.loads(
                (root / "cache/web/web-records.json").read_text("utf-8")
            )
            self.assertEqual([r["source"]["bookSourceUrl"] for r in records],
                             ["https://recover.org"])
            self.assertEqual(client.request_count, 3 * len(web_sources.FEEDS))

    def test_transient_verification_failure_not_cached_and_retried_to_pass(self):
        class SequencedWebVerifier:
            calls = []
            outcomes = ["host_deferred", "passed"]

            def __init__(self, config, http_client):
                self.config = config
                self.http = http_client

            def verify(self, source, source_id="", source_meta=None):
                type(self).calls.append(source_id)
                self.http.request_count = getattr(self.http, "request_count", 0) + 1
                mode = type(self).outcomes.pop(0) if type(self).outcomes else "passed"
                if mode == "host_deferred":
                    return {
                        "status": "failed", "category": "network",
                        "reason_code": "host_deferred",
                        "reason": "host temporarily deferred after consecutive network failures",
                        "access_path": None, "steps": {}, "evidence": {},
                        "started_at": "2026-12-25T00:00:00Z", "elapsed_sec": 0.01,
                        "http_stats": {"requests": 0, "errors": 1},
                    }
                return {
                    "status": "passed", "category": "ok", "reason_code": "passed",
                    "reason": "ok", "access_path": "search",
                    "evidence": sample_evidence() | {"text": "PRIVATE_BODY"},
                    "started_at": "2026-12-25T00:00:00Z", "elapsed_sec": 0.01,
                    "http_stats": {"requests": 1, "errors": 0},
                }

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prepare_web_verify_root(root)
            cache_dir = root / "cache/web"
            record = {"candidate_id": "web_1",
                      "source": sample_source("新站", "https://newbook.org"),
                      "repo": "public.example", "source_url": "https://public.example/feed",
                      "file": "feed", "raw_index": 0,
                      "retrieved_at": "2026-12-25T00:00:00Z", "dedup_new": True}
            write_json(cache_dir / "web-records.json", [record])
            write_json(cache_dir / "miao-records.json", [])
            SequencedWebVerifier.calls = []
            SequencedWebVerifier.outcomes = ["host_deferred", "passed"]
            with mock.patch.object(web_sources, "Verifier", SequencedWebVerifier):
                cold = web_sources.verify_new(
                    reuse=False, base_dir=str(root), cache_max_age_hours=192.0, workers=1
                )
                self.assertEqual(SequencedWebVerifier.calls, ["web_1"])
                self.assertEqual(cold["statistics"]["cache_reused"], 0)
                self.assertEqual(cold["statistics"]["requests"], 1)
                self.assertEqual((cache_dir / "attempts.jsonl").read_text("utf-8").strip(), "")

                retry = web_sources.verify_new(
                    reuse=True, base_dir=str(root), cache_max_age_hours=192.0, workers=1
                )
                self.assertEqual(SequencedWebVerifier.calls, ["web_1", "web_1"])
                self.assertEqual(retry["statistics"]["cache_reused"], 0)
                self.assertEqual(retry["statistics"]["verified_this_run"], 1)
                self.assertEqual(retry["statistics"]["requests"], 1)
                self.assertEqual(retry["statistics"]["retained"], 1)

                warm = web_sources.verify_new(
                    reuse=True, base_dir=str(root), cache_max_age_hours=192.0, workers=1
                )
                self.assertEqual(SequencedWebVerifier.calls, ["web_1", "web_1"])
                self.assertEqual(warm["statistics"]["cache_reused"], 1)
                self.assertEqual(warm["statistics"]["requests"], 0)

    def test_collect_all_runs_channels_in_bounded_parallel_with_shared_limiter(self):
        active = []
        peak = [0]
        lock = threading.Lock()
        seen_limiters = []

        def fake_collect(group, base_dir=".", *, client=None, limiter=None,
                         breaker=None, failure_threshold=3, failure_cooldown=60.0):
            with lock:
                active.append(group)
                peak[0] = max(peak[0], len(active))
                seen_limiters.append(limiter)
            time.sleep(0.05)
            with lock:
                active.remove(group)
            return {"group": group, "cached": False, "list_refreshed": True,
                    "requests": 2, "records": 3, "elapsed_sec": 0.05}

        with mock.patch.object(web_sources, "collect", side_effect=fake_collect):
            result = web_sources.collect_all("/tmp/unused", groups=("web", "miao"),
                                             workers=2)
        self.assertEqual(result["requests"], 4)
        self.assertEqual(result["records"], 6)
        self.assertEqual(result["cached_groups"], 0)
        self.assertEqual(result["refreshed_groups"], 2)
        self.assertEqual(peak[0], 2)
        self.assertIs(seen_limiters[0], seen_limiters[1])
        self.assertIsInstance(seen_limiters[0], HostRateLimiter)

        peak[0] = 0
        seen_limiters.clear()
        with mock.patch.object(web_sources, "collect", side_effect=fake_collect):
            web_sources.collect_all("/tmp/unused", groups=("web", "miao"), workers=1)
        self.assertEqual(peak[0], 1)

    def test_web_verify_cache_reuse_and_rule_expiry_invalidation(self):
        _FakeWebVerifier.calls = []
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(web_sources, "Verifier", _FakeWebVerifier):
            root = Path(td)
            (root / "dist").mkdir()
            (root / "tools").mkdir()
            (root / "tools/excluded_sites.txt").write_text("", encoding="utf-8")
            write_json(root / "dist/legado-free-text-sources.meta.json", {"items": []})
            cache_dir = root / "cache/web"
            cache_dir.mkdir(parents=True)
            write_json(cache_dir / "web-feeds.json", [])
            write_json(cache_dir / "miao-feeds.json", [])
            source = sample_source("新站", "https://newbook.org")
            record = {"candidate_id": "web_1", "source": source, "repo": "public.example",
                      "source_url": "https://public.example/feed", "file": "feed",
                      "raw_index": 0, "retrieved_at": "2026-12-25T00:00:00Z", "dedup_new": True}
            write_json(cache_dir / "web-records.json", [record])
            write_json(cache_dir / "miao-records.json", [])

            cold_start = time.perf_counter()
            cold = web_sources.verify_new(reuse=False, base_dir=str(root),
                                          cache_max_age_hours=24.0, workers=1)
            cold_elapsed = time.perf_counter() - cold_start
            self.assertEqual(_FakeWebVerifier.calls, ["web_1"])
            self.assertEqual(cold["statistics"]["requests"], 1)
            attempts = (cache_dir / "attempts.jsonl").read_text("utf-8")
            self.assertNotIn("PRIVATE_BODY", attempts)
            self.assertIn("rule_sha256", attempts)
            self.assertIn("_verify_config_sha256", attempts)

            warm_start = time.perf_counter()
            warm = web_sources.verify_new(reuse=True, base_dir=str(root),
                                          cache_max_age_hours=24.0, workers=1)
            warm_elapsed = time.perf_counter() - warm_start
            self.assertEqual(_FakeWebVerifier.calls, ["web_1"])
            self.assertEqual(warm["statistics"]["cache_reused"], 1)
            self.assertEqual(warm["statistics"]["verified_this_run"], 0)
            self.assertEqual(warm["statistics"]["requests"], 0)
            self.assertLess(warm_elapsed, cold_elapsed)

            # Rule change invalidates cached attempt.
            record["source"] = sample_source("新站", "https://newbook.org",
                                             searchUrl="/changed?q={{key}}")
            write_json(cache_dir / "web-records.json", [record])
            web_sources.verify_new(reuse=True, base_dir=str(root),
                                   cache_max_age_hours=24.0, workers=1)
            self.assertEqual(_FakeWebVerifier.calls, ["web_1", "web_1"])

            # Changing the verifier cooldown config invalidates too.
            web_sources.verify_new(reuse=True, base_dir=str(root),
                                   cache_max_age_hours=24.0, workers=1,
                                   failure_cooldown=30.0)
            self.assertEqual(len(_FakeWebVerifier.calls), 3)

            # Expired attempt is re-verified.
            rows = [json.loads(line) for line in (cache_dir / "attempts.jsonl").read_text("utf-8").splitlines()]
            for row in rows:
                for entry in row.values():
                    entry["verified_at_epoch"] = time.time() - 30 * 3600
            (cache_dir / "attempts.jsonl").write_text(
                "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
                encoding="utf-8",
            )
            web_sources.verify_new(reuse=True, base_dir=str(root),
                                   cache_max_age_hours=24.0, workers=1,
                                   failure_cooldown=30.0)
            self.assertEqual(len(_FakeWebVerifier.calls), 4)

            # Missing cache file is cold re-verification, never a pass-through.
            (cache_dir / "attempts.jsonl").unlink()
            missing = web_sources.verify_new(reuse=True, base_dir=str(root),
                                             cache_max_age_hours=24.0, workers=1,
                                             failure_cooldown=30.0)
            self.assertEqual(len(_FakeWebVerifier.calls), 5)
            self.assertEqual(missing["statistics"]["cache_reused"], 0)
            self.assertEqual(missing["statistics"]["requests"], 1)


class WeeklyOrchestratorTests(unittest.TestCase):
    def test_channels_run_in_parallel_progress_is_sanitized_and_ordered(self):
        events = {}
        lock = threading.Lock()
        active = [0]
        peak = [0]

        def stage_discover(root, **kwargs):
            events["discover"] = "started"
            time.sleep(0.05)
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.05)
            with lock:
                active[0] -= 1
            return {"search_queries_ok": 15, "new_repos_scanned_this_run": 3, "raw_url": "https://secret"}

        def stage_build(root, **kwargs):
            return {"raw_candidates_total": 10, "cached_results_reused": 7, "bad": "x"}

        def stage_release(root, previous):
            return {"published_default_sources": 86}

        def stage_web_collect(root, **kwargs):
            events["web"] = "started"
            time.sleep(0.05)
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.05)
            with lock:
                active[0] -= 1
            return {"requests": 4, "records": 2, "cached_groups": 0}

        def stage_web_verify(root, **kwargs):
            return {"raw": 2, "retained": 1, "requests": 1}

        def stage_web_gate_merge(root):
            return {"reviewed": 1, "approved": 1, "merged": 1}

        stubs = {
            "stage_discover": stage_discover, "stage_build": stage_build,
            "stage_release": stage_release, "stage_web_collect": stage_web_collect,
            "stage_web_verify": stage_web_verify, "stage_web_gate_merge": stage_web_gate_merge,
        }
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.multiple(weekly, **stubs):
            root = Path(td)
            (root / "dist").mkdir()
            write_json(root / "dist/legado-free-text-sources.json", [])
            progress = root / "automation-output/weekly-progress.json"
            result = weekly.run_weekly(root, progress, incremental=True, channel_workers=2)
            self.assertTrue(result["ok"], result)
            self.assertEqual(peak[0], 2)
            self.assertEqual(set(events), {"discover", "web"})
            doc = json.loads(progress.read_text("utf-8"))
            self.assertEqual(doc["status"], "ok")
            self.assertEqual(doc["kind"], "legado-weekly-progress")
            names = [stage["name"] for stage in doc["stages"]]
            self.assertEqual(names, list(weekly.STAGE_ORDER))
            self.assertIsNone(doc["current_stage"])
            self.assertEqual(doc["active_stages"], [])
            self.assertTrue(doc["finished_at"])
            for stage in doc["stages"]:
                self.assertEqual(stage["status"], "ok")
                self.assertGreaterEqual(stage["elapsed_sec"], 0)
                self.assertTrue(all(isinstance(v, (int, float)) for v in stage["counts"].values()))
            text = progress.read_text("utf-8")
            self.assertNotIn("secret", text)
            self.assertNotIn("raw_url", text)
            self.assertNotIn("bad", text)

    def test_stage_failure_records_sanitized_progress_and_skips_partial_verification(self):
        called = []

        def discover_stub(root, **kwargs):
            called.append("discover")
            return {"new_repos_scanned_this_run": 1}

        def build_stub(root, **kwargs):
            called.append("build")
            raise ValueError("PRIVATE_URL https://leak.example/secret-token")

        def release_stub(root, previous):
            called.append("release")
            return {}

        def web_collect_stub(root, **kwargs):
            called.append("web_collect")
            time.sleep(0.03)
            return {"requests": 1}

        def verify_stub(root, **kwargs):
            called.append("web_verify")
            return {}

        def merge_stub(root):
            called.append("web_gate_merge")
            return {}

        stubs = {
            "stage_discover": discover_stub, "stage_build": build_stub,
            "stage_release": release_stub, "stage_web_collect": web_collect_stub,
            "stage_web_verify": verify_stub, "stage_web_gate_merge": merge_stub,
        }
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.multiple(weekly, **stubs):
            root = Path(td)
            (root / "dist").mkdir()
            write_json(root / "dist/legado-free-text-sources.json", [])
            progress = root / "automation-output/weekly-progress.json"
            result = weekly.run_weekly(root, progress, incremental=True, channel_workers=2)
            self.assertFalse(result["ok"])
            self.assertEqual(result["failed_stage"], "build")
            self.assertEqual(result["error_code"], "VALUEERROR")
            self.assertIn("discover", called)
            self.assertIn("web_collect", called)
            self.assertNotIn("release", called)
            self.assertNotIn("web_verify", called)
            self.assertNotIn("web_gate_merge", called)
            doc = json.loads(progress.read_text("utf-8"))
            self.assertEqual(doc["status"], "failed")
            self.assertEqual(doc["failed_stage"], "build")
            failed = next(s for s in doc["stages"] if s["name"] == "build")
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["error_code"], "VALUEERROR")
            text = progress.read_text("utf-8")
            self.assertNotIn("leak.example", text)
            self.assertNotIn("secret-token", text)
            self.assertNotIn("PRIVATE_URL", text)

    def test_all_search_queries_failed_marks_discover_failure_without_build_or_partial_merge(self):
        called = []

        def fake_discover(*args, **kwargs):
            return {"discovery_summary": {
                "search_queries_ok": 0, "search_queries_failed": 16,
                "failed_search_queries": [{"q": "legado", "error": "https://secret.example/leak"}],
            }}

        def web_collect_stub(root, **kwargs):
            called.append("web_collect")
            return {"requests": 1, "records": 0}

        def forbidden(name):
            def stub(*args, **kwargs):
                called.append(name)
                return {}
            return stub

        stubs = {
            "stage_discover": weekly.stage_discover,
            "stage_build": forbidden("build"),
            "stage_release": forbidden("release"),
            "stage_web_collect": web_collect_stub,
            "stage_web_verify": forbidden("web_verify"),
            "stage_web_gate_merge": forbidden("web_gate_merge"),
        }
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(weekly.discover, "fetch_seeds", lambda *a, **k: None), \
             mock.patch.object(weekly.discover, "discover", side_effect=fake_discover), \
             mock.patch.multiple(weekly, **stubs):
            root = Path(td)
            (root / "dist").mkdir()
            write_json(root / "dist/legado-free-text-sources.json", [])
            progress = root / "automation-output/weekly-progress.json"
            result = weekly.run_weekly(root, progress, incremental=True, channel_workers=2)
            self.assertFalse(result["ok"])
            self.assertEqual(result["failed_stage"], "discover")
            self.assertEqual(result["error_code"], "SEARCH_QUERIES_FAILED")
            self.assertNotIn("build", called)
            self.assertNotIn("release", called)
            self.assertNotIn("web_verify", called)
            self.assertNotIn("web_gate_merge", called)
            text = progress.read_text("utf-8")
            self.assertIn("SEARCH_QUERIES_FAILED", text)
            self.assertNotIn("secret.example", text)
            self.assertNotIn("leak", text)


if __name__ == "__main__":
    unittest.main()
