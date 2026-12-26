import contextlib
import copy
import gzip
import hashlib
import io
import json
import math
import os
import re
import shutil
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
    CACHE_SCHEMA_VERSION, cache_entry_fresh, is_transient_failure, rule_digest,
    sanitize_cached_result,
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

    def test_partial_or_failed_scan_is_never_reused_at_168h(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            items = [
                {"full_name": "owner/partial", "html_url": "https://github.com/owner/partial",
                 "description": "legado 书源", "default_branch": "main", "size": 100,
                 "stargazers_count": 10, "pushed_at": "2026-12-20T00:00:00Z",
                 "updated_at": "2026-12-20T00:00:00Z", "topics": ["legado"]},
                {"full_name": "owner/failed", "html_url": "https://github.com/owner/failed",
                 "description": "legado 书源", "default_branch": "main", "size": 100,
                 "stargazers_count": 5, "pushed_at": "2026-12-20T00:00:00Z",
                 "updated_at": "2026-12-20T00:00:00Z", "topics": ["legado"]},
            ]
            scan_calls = []
            clean = [False]

            def fake_scan(root_p, repo_meta, extracted_by_key=None, refresh=False, log=None):
                fn = repo_meta["full_name"]
                scan_calls.append(fn)
                fspec = {
                    "repo": fn, "file": "sources.json",
                    "url": f"https://raw.example/{fn}",
                    "retrieved_at": discover_mod.utc_now(), "license": "MIT",
                    "sources": [sample_source(name=fn, url=f"https://{fn.split('/')[1]}.example")],
                    "dedup_new": True, "scan_method": "codeload_tarball",
                }
                if extracted_by_key is not None:
                    extracted_by_key[(fn, "sources.json")] = fspec
                now = discover_mod.utc_now()
                result = {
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
                if not clean[0]:
                    if fn == "owner/partial":
                        result["partial_reasons"] = ["file_fetch_or_parse_errors"]
                    else:
                        result["failures"] = [{"path": "bad.json", "status": 500,
                                               "error": "fetch_failed"}]
                return result

            def age_scan_cache(hours=168):
                stamp = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )
                for fn in ("owner/partial", "owner/failed"):
                    path = discover_mod._scan_cache_path(root, fn)
                    data = json.loads(path.read_text("utf-8"))
                    data["scanned_at"] = stamp
                    data["retrieved_at"] = stamp
                    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

            cold = self._run_discover(root, items, fake_scan, incremental=True)
            self.assertEqual(cold["discovery_summary"]["new_repos_scanned_this_run"], 2)
            self.assertEqual(sorted(scan_calls), ["owner/failed", "owner/partial"])
            age_scan_cache()
            before = len(scan_calls)
            partial_retest = self._run_discover(root, items, fake_scan, incremental=True)
            # At 168h (<192h TTL) partial/failed scans must still be retried.
            self.assertEqual(partial_retest["discovery_summary"]["new_repos_scanned_this_run"], 2)
            self.assertEqual(partial_retest["discovery_summary"]["new_repos_reused_recent_cache"], 0)
            self.assertEqual(sorted(scan_calls[before:]),
                             ["owner/failed", "owner/partial"])

            clean[0] = True
            cleaned = self._run_discover(root, items, fake_scan, incremental=True)
            self.assertEqual(cleaned["discovery_summary"]["new_repos_scanned_this_run"], 2)
            age_scan_cache()
            before = len(scan_calls)
            reused = self._run_discover(root, items, fake_scan, incremental=True)
            # Clean scans at 168h remain reusable inside the 192h TTL.
            self.assertEqual(reused["discovery_summary"]["new_repos_scanned_this_run"], 0)
            self.assertEqual(reused["discovery_summary"]["new_repos_reused_recent_cache"], 2)
            self.assertEqual(len(scan_calls), before)

    def test_complete_rescan_with_zero_files_persists_removed_rules(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            item = {
                "full_name": "owner/one", "html_url": "https://github.com/owner/one",
                "description": "legado 书源", "default_branch": "main", "size": 100,
                "stargazers_count": 10, "pushed_at": "2026-12-20T00:00:00Z",
                "updated_at": "2026-12-20T00:00:00Z", "topics": ["legado"],
            }
            phase = [1]

            def fake_scan(root_p, repo_meta, extracted_by_key=None, refresh=False, log=None):
                fn = repo_meta["full_name"]
                now = discover_mod.utc_now()
                if phase[0] == 1:
                    fspec = {
                        "repo": fn, "file": "sources.json",
                        "url": f"https://raw.example/{fn}", "retrieved_at": now,
                        "license": "MIT",
                        "sources": [sample_source("旧规则", "https://old.example")],
                        "dedup_new": True, "scan_method": "codeload_tarball",
                    }
                    if extracted_by_key is not None:
                        extracted_by_key[(fn, "sources.json")] = fspec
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
                # Complete rescan now finds no sources and no files with sources.
                return {
                    "repo": fn, "status": "no_sources_found", "method": "codeload_tarball",
                    "scanned_at": now, "retrieved_at": now,
                    "files_with_sources": [], "sources_total": 0, "files_ok": 0,
                    "entries": [{"repo": fn, "file": "(tarball scan)", "url": None,
                                 "retrieved_at": now, "status": "success_no_sources",
                                 "kind": "book_sources", "candidate_count": 0}],
                    "skipped": {},
                    "disposition_reason": "tarball scan inspected all JSON; no bookSourceUrl found",
                }

            self._run_discover(root, [item], fake_scan, incremental=True)
            extracted_path = root / "cache/discovery/extracted_sources.json"
            before = json.loads(extracted_path.read_text("utf-8"))
            self.assertTrue(any(f.get("repo") == "owner/one" for f in before["files"]))
            self.assertTrue(any(r.get("repo") == "owner/one"
                                for r in pipeline.load_raw_candidates(str(root))["raw"]))

            # Upstream version changes -> complete rescan with files_ok=0.
            phase[0] = 2
            changed = [dict(item, pushed_at="2026-12-24T00:00:00Z")]
            result = self._run_discover(root, changed, fake_scan, incremental=True)
            self.assertEqual(result["discovery_summary"]["new_repos_scanned_this_run"], 1)
            after = json.loads(extracted_path.read_text("utf-8"))
            self.assertFalse(any(f.get("repo") == "owner/one" for f in after["files"]))
            # Downstream build reads the disk file and must see no stale rule.
            loaded = pipeline.load_raw_candidates(str(root))
            self.assertFalse(any(r.get("repo") == "owner/one" for r in loaded["raw"]))
            self.assertNotIn("old.example", json.dumps(loaded["raw"], ensure_ascii=False))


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
            cold = self.run_cache(root, pending, refresh=True)
            self.assertEqual(len(_FakePipelineVerifier.calls), 2)
            self.assertEqual(cold["cached_reused"], 0)
            cache_text = (root / "cache/verification/results.json").read_text("utf-8")
            self.assertNotIn("PRIVATE_BODY", cache_text)
            self.assertNotIn('"text"', cache_text)
            self.assertIn("rule_sha256", cache_text)

            warm = self.run_cache(root, pending, refresh=False, max_age=24.0)
            self.assertEqual(len(_FakePipelineVerifier.calls), 2)
            self.assertEqual(warm["cached_reused"], 2)
            self.assertTrue(all(r.get("cache_reused") for r in warm["results"].values()))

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

    def test_cache_hit_does_not_extend_ttl_and_expiry_still_reverifies(self):
        _FakePipelineVerifier.calls = []
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(pipeline, "Verifier", _FakePipelineVerifier):
            root = Path(td)
            pending = [
                sample_pending("c1", sample_source("One", "https://one.example"), "one.example"),
            ]
            self.run_cache(root, pending, refresh=True, max_age=24.0)
            self.assertEqual(len(_FakePipelineVerifier.calls), 1)
            cache_path = root / "cache/verification/results.json"
            cache = json.loads(cache_path.read_text("utf-8"))
            original_stamp = time.time() - 23 * 3600
            cache["c1"]["verified_at_epoch"] = original_stamp
            cache_path.write_text(json.dumps(cache), encoding="utf-8")

            hit = self.run_cache(root, pending, refresh=False, max_age=24.0)
            self.assertEqual(hit["cached_reused"], 1)
            self.assertEqual(len(_FakePipelineVerifier.calls), 1)
            after_hit = json.loads(cache_path.read_text("utf-8"))
            self.assertEqual(after_hit["c1"]["verified_at_epoch"], original_stamp)

            cache = json.loads(cache_path.read_text("utf-8"))
            cache["c1"]["verified_at_epoch"] = time.time() - 25 * 3600
            cache_path.write_text(json.dumps(cache), encoding="utf-8")
            expired = self.run_cache(root, pending, refresh=False, max_age=24.0)
            self.assertEqual(expired["cached_reused"], 0)
            self.assertEqual(len(_FakePipelineVerifier.calls), 2)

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

    def test_sanitize_cached_result_strips_credentials_queries_and_raw_rule_payload(self):
        raw_result = {
            "status": "passed", "category": "ok", "reason_code": "passed",
            "name": "敏感源",
            "bookSourceUrl": "https://user:pass@book.example/path?token=BOOK_SECRET#frag",
            "source_url": "https://feed.example/list.json?access_token=FEED_SECRET&user=abc",
            "reason": "redirect https://book.example/r?session=SESSION_SECRET",
            "evidence": {
                "access_path": "search", "book_title": "T", "author": "作者",
                "book_url": "https://user:pass@book.example/book/1?token=BOOK_SECRET",
                "toc_url": "https://book.example/book/1/all?token=TOC_SECRET",
                "samples": [
                    {"final_url": "https://book.example/c/1?token=CH1_SECRET",
                     "chapter_url": "https://book.example/c/1?token=CH1_SECRET",
                     "chapter_name": "第一章", "ok": True, "chars": 100},
                    {"final_url": "https://book.example/c/1?token=CH2_SECRET",
                     "chapter_url": "https://book.example/c/1?token=CH2_SECRET",
                     "chapter_name": "第二章", "ok": True, "chars": 100},
                ],
                "raw_body": "PRIVATE_BODY", "text": "PRIVATE_BODY",
                "headers": {"Authorization": "Bearer SECRET"},
                "Set-Cookie": "session=COOKIE_SECRET",
                "nested": {"access_token": "NESTED_SECRET", "safe": "keep"},
            },
            "steps": {"search": {
                "url": "https://user:pass@book.example/s?q=x&token=STEP_SECRET",
                "error": "failed at https://book.example/e?token=ERR_SECRET",
            }},
            "loginUrl": "https://book.example/login?token=LOGIN_SECRET",
            "header": {"Cookie": "session=COOKIE_SECRET"},
            "private": "drop",
        }
        clean = sanitize_cached_result(raw_result)
        blob = json.dumps(clean, ensure_ascii=False)
        for secret in ("BOOK_SECRET", "FEED_SECRET", "SESSION_SECRET", "TOC_SECRET",
                       "CH1_SECRET", "CH2_SECRET", "STEP_SECRET", "ERR_SECRET",
                       "COOKIE_SECRET", "NESTED_SECRET", "LOGIN_SECRET", "PRIVATE_BODY",
                       "user:pass", "Bearer SECRET"):
            self.assertNotIn(secret, blob)
        self.assertNotIn("bookSourceUrl", clean)
        self.assertNotIn("source_url", clean)
        self.assertNotIn("loginUrl", clean)
        self.assertNotIn("private", clean)
        self.assertNotIn("raw_body", clean["evidence"])
        self.assertNotIn("headers", clean["evidence"])
        self.assertNotIn("Set-Cookie", clean["evidence"])
        self.assertEqual(clean["evidence"]["nested"], {"safe": "keep"})
        self.assertEqual(clean["evidence"]["author"], "作者")
        self.assertEqual(clean["evidence"]["book_url"], "https://book.example/book/1")
        self.assertEqual(clean["evidence"]["samples"][0]["final_url"],
                         "https://book.example/c/1")
        self.assertIn("https://book.example/e", clean["steps"]["search"]["error"])
        self.assertNotEqual(clean["evidence"]["samples"][0]["final_url_sha256"],
                            clean["evidence"]["samples"][1]["final_url_sha256"])
        clean2 = sanitize_cached_result(clean)
        self.assertEqual(clean2["evidence"]["samples"][0]["final_url_sha256"],
                         clean["evidence"]["samples"][0]["final_url_sha256"])

    def test_cached_exclusion_verdict_and_dual_sample_distinction_match_cold_and_hot(self):
        class ExclusionPipelineVerifier:
            calls = []

            def __init__(self, config, http_client):
                self.config = config
                self.http = http_client

            def verify(self, source, source_id="", source_meta=None):
                type(self).calls.append(source_id)
                base = source["bookSourceUrl"]
                marker = "?tag=po18" if source_id == "c_excluded" else ""
                return {
                    "candidate_id": source_id,
                    "name": source.get("bookSourceName"),
                    "bookSourceUrl": base,
                    "started_at": "2026-12-25T00:00:00Z", "elapsed_sec": 0.01,
                    "status": "passed", "category": "ok", "reason_code": "passed",
                    "reason": "ok", "access_path": "search",
                    "steps": {"search": {"status": "ok"}},
                    "evidence": {
                        "access_path": "search", "book_title": "测试",
                        "author": "作者", "book_url": f"{base}/book/1{marker}",
                        "toc_url": f"{base}/book/1/all{marker}",
                        "sampled_indices": [0, 5],
                        "samples": [
                            {"chapter_index": 0, "final_url": f"{base}/c/1{marker}",
                             "ok": True, "chars": 500, "cjk": 300,
                             "sha256": "a" * 64},
                            {"chapter_index": 5, "final_url": f"{base}/c/2{marker}",
                             "ok": True, "chars": 520, "cjk": 320,
                             "sha256": "b" * 64},
                        ],
                        "redirects": [], "text": "PRIVATE_BODY",
                    },
                    "http_stats": {"requests": 1, "errors": 0},
                }

        def audit_from(results, sources):
            audit = {}
            for cid, res in results.items():
                src = sources[cid]
                audit[cid] = {
                    "candidate_id": cid, "name": src["bookSourceName"],
                    "bookSourceUrl": src["bookSourceUrl"], "site_key": "x",
                    "eligible": True, "status": res["status"],
                    "category": res["category"], "reason_code": res["reason_code"],
                    "reason": res["reason"], "repo": "owner/repo",
                    "file": "sources.json", "source_url": "https://raw.example/sources.json",
                    "license": "MIT", "retrieved_at": "2026-12-25T00:00:00Z",
                    "access_path": res["access_path"], "started_at": res["started_at"],
                    "http_stats": res["http_stats"], "evidence": res["evidence"],
                }
            return audit

        from legado_audit import publication
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(pipeline, "Verifier", ExclusionPipelineVerifier):
            root = Path(td)
            sources = {
                "c_excluded": sample_source("敏感", "https://excluded.example"),
                "c_clean": sample_source("正常", "https://clean.example"),
            }
            pending = [
                sample_pending("c_excluded", sources["c_excluded"], "excluded.example"),
                sample_pending("c_clean", sources["c_clean"], "clean.example"),
            ]
            ExclusionPipelineVerifier.calls = []
            cold = self.run_cache(root, pending, refresh=True, max_age=192.0)
            self.assertEqual(sorted(ExclusionPipelineVerifier.calls),
                             ["c_clean", "c_excluded"])
            self.assertEqual(cold["cached_reused"], 0)
            cold_audit = audit_from(cold["results"], sources)
            cold_sel = pipeline.select_best_per_site(cold_audit, sources, {}, {})
            cold_rows = list(zip(cold_sel["export"], cold_sel["export_meta"]))
            cold_kept, _ = publication.select(cold_rows, cold_audit.values())
            self.assertEqual([m["candidate_id"] for _, m in cold_kept], ["c_clean"])

            warm = self.run_cache(root, pending, refresh=False, max_age=192.0)
            self.assertEqual(len(ExclusionPipelineVerifier.calls), 2)
            self.assertEqual(warm["cached_reused"], 2)
            cache_text = (root / "cache/verification/results.json").read_text("utf-8")
            self.assertNotIn("po18", cache_text)
            self.assertIn("legacy_exclusion_flagged", cache_text)
            warm_audit = audit_from(warm["results"], sources)
            warm_sel = pipeline.select_best_per_site(warm_audit, sources, {}, {})
            warm_rows = list(zip(warm_sel["export"], warm_sel["export_meta"]))
            warm_kept, _ = publication.select(warm_rows, warm_audit.values())
            self.assertEqual([m["candidate_id"] for _, m in warm_kept], ["c_clean"])
            self.assertEqual([m["candidate_id"] for _, m in warm_kept],
                             [m["candidate_id"] for _, m in cold_kept])
            clean_meta = next(m for _, m in warm_kept if m["candidate_id"] == "c_clean")
            hashes = {s["final_url_sha256"] for s in clean_meta["evidence"]["samples"]}
            self.assertEqual(len(hashes), 2)
            self.assertEqual(CACHE_SCHEMA_VERSION, 3)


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

    def test_collect_distinguishes_valid_empty_array_and_feed_failure_types(self):
        urls = [f"https://feed{i}.example/list.json" for i in range(1, 8)]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = sample_source("正常源", "https://good.example")
            outcomes = {
                urls[0]: feed_response([]),
                urls[1]: feed_response([source]),
                urls[2]: feed_response(ok=False, status=503, error_type="http_error"),
                urls[3]: SimpleNamespace(ok=True, status=200, truncated=True,
                                         body=b'[{"bookSourceName":"trunc', text="", error_type=""),
                urls[4]: SimpleNamespace(ok=True, status=200, truncated=False,
                                         body=b"\xff\xfe\x00bad", text="", error_type=""),
                urls[5]: SimpleNamespace(ok=True, status=200, truncated=False,
                                         body=b"not-json", text="", error_type=""),
                urls[6]: SimpleNamespace(ok=True, status=200, truncated=False,
                                         body=b'{"not":"array"}', text="", error_type=""),
            }
            with mock.patch.object(web_sources, "FEEDS", urls):
                result = web_sources.collect(
                    "web", root, client=FeedFakeClient(lambda url, _n: outcomes[url])
                )
                self.assertTrue(result["ok"])
                self.assertEqual(result["records"], 1)
                self.assertEqual(result["ok_feeds"], 2)
                self.assertEqual(result["empty_feeds"], 1)
                self.assertEqual(result["failed_feeds"], 5)
                self.assertEqual(result["failed_feeds_request"], 1)
                self.assertEqual(result["failed_feeds_truncated"], 1)
                self.assertEqual(result["failed_feeds_decode"], 1)
                self.assertEqual(result["failed_feeds_parse"], 2)
                audit = json.loads(
                    (root / "cache/web/web-feeds.json").read_text("utf-8")
                )
                by_url = {item["url"]: item for item in audit}
                self.assertEqual(by_url[urls[0]]["outcome"], "empty")
                self.assertEqual(by_url[urls[0]]["status"], 200)
                self.assertEqual(by_url[urls[1]]["outcome"], "ok")
                self.assertEqual(by_url[urls[2]]["outcome"], "request_failed")
                self.assertEqual(by_url[urls[3]]["outcome"], "truncated")
                self.assertEqual(by_url[urls[4]]["outcome"], "decode_error")
                self.assertEqual(by_url[urls[5]]["outcome"], "parse_error")
                self.assertEqual(by_url[urls[6]]["outcome"], "invalid_shape")
                # Each failed URL is retried on the next run and recovered
                # records join the good/empty feeds without stale leftovers.
                outcomes[urls[2]] = feed_response(
                    [sample_source("恢复源", "https://recover.example")]
                )
                retry = web_sources.collect(
                    "web", root, client=FeedFakeClient(lambda url, _n: outcomes[url])
                )
                self.assertTrue(retry["ok"])
                self.assertEqual(retry["records"], 2)
                self.assertEqual(retry["failed_feeds"], 4)

    def test_collect_never_prints_dynamic_feed_urls(self):
        secret_url = "https://feed.example/list.json?token=LOG_PRINT_SECRET"
        miao_url = "https://miao.example/a.json?token=MIAO_LOG_SECRET"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = io.StringIO()
            with mock.patch.object(web_sources, "FEEDS", [secret_url]):
                with contextlib.redirect_stdout(out):
                    result = web_sources.collect(
                        "web", root,
                        client=FeedFakeClient(lambda url, _n: feed_response([])),
                    )
            self.assertTrue(result["ok"])
            self.assertNotIn("LOG_PRINT_SECRET", out.getvalue())
            self.assertNotIn(secret_url, out.getvalue())

            def miao_handler(url, _n):
                if url == web_sources.MIAO_INDEX_URL:
                    return feed_response(html=miao_index_html([miao_url]))
                return feed_response([])

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result = web_sources.collect(
                    "miao", root, client=FeedFakeClient(miao_handler)
                )
            self.assertTrue(result["ok"])
            self.assertNotIn("MIAO_LOG_SECRET", out.getvalue())
            self.assertNotIn(miao_url, out.getvalue())

    def test_dynamic_miao_feed_credentials_are_redacted_from_cache_and_publish_artifacts(self):
        raw_url = (
            "https://feed-user:feed-pass@feed.example/list.json"
            "?token=FEED_QUERY_SECRET&x=1#FEED_FRAG_SECRET"
        )
        secrets = ("feed-user", "feed-pass", "FEED_QUERY_SECRET", "FEED_FRAG_SECRET")
        source = sample_source(
            "动态新源", "https://dynamic.example#source-fragment",
            searchUrl="/s?q={{key}}&filter=1",
        )

        class DynamicVerifier:
            calls = []

            def __init__(self, config, http_client):
                self.config = config
                self.http = http_client

            def verify(self, source, source_id="", source_meta=None):
                type(self).calls.append(source_id)
                self.http.request_count = getattr(self.http, "request_count", 0) + 1
                return {
                    "status": "passed", "category": "ok", "reason_code": "passed",
                    "reason": "ok", "access_path": "search",
                    "started_at": "2026-12-25T00:00:00Z", "elapsed_sec": 0.01,
                    "http_stats": {"requests": 1, "errors": 0},
                    "evidence": {
                        "access_path": "search", "book_title": "动态测试",
                        "author": "作者",
                        "book_url": "https://dynamic.example/book/1",
                        "toc_url": "https://dynamic.example/book/1/all",
                        "sampled_indices": [0, 5],
                        "samples": [
                            {"chapter_index": 0, "final_url": "https://dynamic.example/c/1",
                             "ok": True, "chars": 500, "cjk": 300, "sha256": "a" * 64},
                            {"chapter_index": 5, "final_url": "https://dynamic.example/c/2",
                             "ok": True, "chars": 520, "cjk": 320, "sha256": "b" * 64},
                        ],
                    },
                }

        fixtures = {
            "dist/legado-free-text-sources.json": "legado-86-export.json",
            "dist/legado-free-text-sources.meta.json": "legado-86-meta.json",
            "reports/verified_sources.json": "legado-86-verified_sources.json",
            "reports/verification_report.md": "legado-86-verification_report.md",
            "SITES.md": "legado-86-SITES.md",
            "reports/public_feeds.json": "legado-86-public_feeds.json",
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for rel, fixture in fixtures.items():
                target = root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / "tests/fixtures" / fixture, target)
            (root / "tools").mkdir(parents=True, exist_ok=True)
            (root / "tools/excluded_sites.txt").write_text("", encoding="utf-8")
            cache_dir = root / "cache/web"
            cache_dir.mkdir(parents=True, exist_ok=True)
            write_json(cache_dir / "web-feeds.json", [])
            write_json(cache_dir / "web-records.json", [])

            def handler(url, _call):
                if url == web_sources.MIAO_INDEX_URL:
                    return feed_response(html=miao_index_html([raw_url]))
                if url == raw_url:
                    return feed_response([source])
                return feed_response([])

            collected = web_sources.collect(
                "miao", root, client=FeedFakeClient(handler)
            )
            self.assertTrue(collected["ok"])
            self.assertEqual(collected["records"], 1)
            for rel in ("cache/web/miao-feeds.json", "cache/web/miao-records.json"):
                blob = (root / rel).read_text("utf-8")
                for secret in secrets:
                    self.assertNotIn(secret, blob)
                self.assertIn("https://feed.example/list.json", blob)

            DynamicVerifier.calls = []
            with mock.patch.object(web_sources, "Verifier", DynamicVerifier):
                cold = web_sources.verify_new(
                    reuse=False, base_dir=str(root),
                    cache_max_age_hours=192.0, workers=1,
                )
            self.assertEqual(cold["statistics"]["retained"], 1)
            self.assertEqual(len(DynamicVerifier.calls), 1)
            review_text = (cache_dir / "review.json").read_text("utf-8")
            for secret in secrets:
                self.assertNotIn(secret, review_text)
            review = json.loads(review_text)
            review_source, review_meta = review["rows"][0]
            self.assertEqual(review_source["bookSourceUrl"],
                             "https://dynamic.example#source-fragment")
            self.assertEqual(review_source["searchUrl"], "/s?q={{key}}&filter=1")
            self.assertEqual(review_meta["source_url"], "https://feed.example/list.json")
            self.assertEqual(review["feeds"][0]["url"], "https://feed.example/list.json")
            cid = review_meta["candidate_id"]

            # Legacy/unsanitized review and manifest metadata must also be
            # redacted by merge before artifacts are written.
            review["feeds"] = [{"url": raw_url, "title": "旧版动态地址"}]
            review["rows"][0][1]["source_url"] = raw_url
            write_json(cache_dir / "review.json", review)
            meta_path = root / "dist/legado-free-text-sources.meta.json"
            meta = json.loads(meta_path.read_text("utf-8"))
            meta["items"][0]["source_url"] = raw_url
            write_json(meta_path, meta)

            old_cwd = os.getcwd()
            try:
                os.chdir(root)
                web_sources.merge([cid])
            finally:
                os.chdir(old_cwd)
            exported = json.loads(
                (root / "dist/legado-free-text-sources.json").read_text("utf-8")
            )
            published = next(s for s in exported if s["bookSourceName"] == "动态新源")
            self.assertEqual(published["bookSourceUrl"],
                             "https://dynamic.example#source-fragment")
            self.assertEqual(published["searchUrl"], "/s?q={{key}}&filter=1")
            for rel in (
                "dist/legado-free-text-sources.json",
                "dist/legado-free-text-sources.meta.json",
                "reports/public_feeds.json",
                "reports/verified_sources.json",
                "reports/verification_report.md",
                "SITES.md",
            ):
                blob = (root / rel).read_text("utf-8")
                for secret in secrets:
                    self.assertNotIn(secret, blob, rel)
                self.assertNotIn(raw_url, blob, rel)
            from check_output import check
            checked = check(root)
            self.assertTrue(checked["ok"], checked)
            self.assertIn("https://feed.example/list.json",
                          (root / "reports/public_feeds.json").read_text("utf-8"))

    def test_unpack_over_limit_gzip_and_empty_array_channel_semantics(self):
        over_limit = b" " * 25_000_001 + b"[]"
        with self.assertRaises(web_sources.PayloadTooLarge):
            web_sources.unpack(over_limit)
        compressed_over = gzip.compress(over_limit, compresslevel=1)
        self.assertLessEqual(len(compressed_over), 25_000_000)
        with self.assertRaises(web_sources.PayloadTooLarge):
            web_sources.unpack(compressed_over)
        self.assertEqual(web_sources.unpack(b"[]"), [])
        self.assertEqual(web_sources.unpack(gzip.compress(b"[]")), [])

        url = "https://big.example/list.json"
        big_response = SimpleNamespace(
            ok=True, status=200, truncated=False, body=compressed_over,
            text="", error_type="",
        )
        empty_response = SimpleNamespace(
            ok=True, status=200, truncated=False, body=gzip.compress(b"[]"),
            text="", error_type="",
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with mock.patch.object(web_sources, "FEEDS", [url]):
                collected = web_sources.collect(
                    "web", root,
                    client=FeedFakeClient(lambda _u, _n: big_response),
                )
            self.assertFalse(collected["ok"])
            self.assertEqual(collected["failed_feeds_truncated"], 1)
            self.assertEqual(collected["failed_feeds_parse"], 0)
            self.assertEqual(collected["ok_feeds"], 0)
            self.assertEqual(collected["records"], 0)
            audit = json.loads(
                (root / "cache/web/web-feeds.json").read_text("utf-8")
            )
            self.assertEqual(audit[0]["outcome"], "truncated")
            self.assertEqual(audit[0]["error_type"], "PayloadTooLarge")
            self.assertEqual(
                json.loads((root / "cache/web/web-records.json").read_text("utf-8")),
                [],
            )

            plain_root = Path(td) / "plain"
            plain_response = SimpleNamespace(
                ok=True, status=200, truncated=False, body=over_limit,
                text="", error_type="",
            )
            with mock.patch.object(web_sources, "FEEDS", [url]):
                plain = web_sources.collect(
                    "web", plain_root,
                    client=FeedFakeClient(lambda _u, _n: plain_response),
                )
            self.assertFalse(plain["ok"])
            self.assertEqual(plain["failed_feeds_truncated"], 1)
            plain_audit = json.loads(
                (plain_root / "cache/web/web-feeds.json").read_text("utf-8")
            )
            self.assertEqual(plain_audit[0]["outcome"], "truncated")
            self.assertEqual(plain_audit[0]["error_type"], "PayloadTooLarge")

            empty_root = Path(td) / "empty"
            with mock.patch.object(web_sources, "FEEDS", [url]):
                empty = web_sources.collect(
                    "web", empty_root,
                    client=FeedFakeClient(lambda _u, _n: empty_response),
                )
            self.assertTrue(empty["ok"])
            self.assertEqual(empty["empty_feeds"], 1)
            self.assertEqual(empty["failed_feeds_truncated"], 0)
            self.assertEqual(empty["records"], 0)

            combined = {
                "ok": False, "failed_groups": ["web"],
                "groups": {"web": {"ok": False}},
                "requests": collected["requests"], "records": 0,
                "cached_groups": 0, "refreshed_groups": 1,
                "failed_feeds": 1, "empty_feeds": 0, "failed_directories": 0,
                "failed_feeds_request": 0, "failed_feeds_truncated": 1,
                "failed_feeds_decode": 0, "failed_feeds_parse": 0,
                "elapsed_sec": 0.1,
            }
            with mock.patch.object(web_sources, "collect_all", return_value=combined):
                with self.assertRaises(weekly.WeeklyStageError) as ctx:
                    weekly.stage_web_collect(
                        root, channel_workers=1, failure_threshold=3,
                        failure_cooldown=60.0,
                    )
            self.assertEqual(str(ctx.exception), "WEB_CHANNEL_FAILED")
            self.assertEqual(ctx.exception.counts["failed_feeds_truncated"], 1)
            self.assertEqual(ctx.exception.counts["failed_groups"], 1)

            called = []

            def discover_stub(*args, **kwargs):
                called.append("discover")
                return {"search_queries_ok": 1}

            def build_stub(*args, **kwargs):
                called.append("build")
                return {}

            def release_stub(*args, **kwargs):
                called.append("release")
                return {}

            def forbidden(name):
                def stub(*args, **kwargs):
                    called.append(name)
                    return {}
                return stub

            stubs = {
                "stage_discover": discover_stub, "stage_build": build_stub,
                "stage_release": release_stub,
                "stage_web_verify": forbidden("web_verify"),
                "stage_web_gate_merge": forbidden("web_gate_merge"),
            }
            with tempfile.TemporaryDirectory() as td2, \
                 mock.patch.multiple(weekly, **stubs), \
                 mock.patch.object(web_sources, "collect_all", return_value=combined):
                run_root = Path(td2)
                (run_root / "dist").mkdir()
                write_json(run_root / "dist/legado-free-text-sources.json", [])
                progress = run_root / "automation-output/weekly-progress.json"
                result = weekly.run_weekly(
                    run_root, progress, incremental=True, channel_workers=2
                )
                self.assertFalse(result["ok"])
                self.assertEqual(result["failed_stage"], "web_collect")
                self.assertEqual(result["error_code"], "WEB_CHANNEL_FAILED")
                self.assertNotIn("web_verify", called)
                self.assertNotIn("web_gate_merge", called)
                doc = json.loads(progress.read_text("utf-8"))
                failed_stage = next(
                    s for s in doc["stages"] if s["name"] == "web_collect"
                )
                self.assertEqual(failed_stage["counts"]["failed_feeds_truncated"], 1)

    def test_web_cache_exclusion_and_legacy_schema_invalidated_on_reuse(self):
        class ExclusionWebVerifier:
            calls = []

            def __init__(self, config, http_client):
                self.config = config
                self.http = http_client

            def verify(self, source, source_id="", source_meta=None):
                type(self).calls.append(source_id)
                self.http.request_count = getattr(self.http, "request_count", 0) + 1
                base = source["bookSourceUrl"]
                marker = "?tag=po18" if source_id == "web_excluded" else ""
                return {
                    "status": "passed", "category": "ok", "reason_code": "passed",
                    "reason": "ok", "access_path": "search",
                    "started_at": "2026-12-25T00:00:00Z", "elapsed_sec": 0.01,
                    "http_stats": {"requests": 1, "errors": 0},
                    "evidence": {
                        "access_path": "search", "book_title": "测试",
                        "author": "作者", "book_url": f"{base}/book/1{marker}",
                        "toc_url": f"{base}/book/1/all{marker}",
                        "sampled_indices": [0, 5],
                        "samples": [
                            {"chapter_index": 0, "final_url": f"{base}/c/1{marker}",
                             "ok": True, "chars": 500, "cjk": 300, "sha256": "a" * 64},
                            {"chapter_index": 5, "final_url": f"{base}/c/2{marker}",
                             "ok": True, "chars": 520, "cjk": 320, "sha256": "b" * 64},
                        ],
                    },
                }

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(web_sources, "Verifier", ExclusionWebVerifier):
            root = Path(td)
            prepare_web_verify_root(root)
            cache_dir = root / "cache/web"
            records = [
                {"candidate_id": "web_excluded",
                 "source": sample_source("敏感网页", "https://excluded-web.example"),
                 "repo": "feed.example", "source_url": "https://feed.example/a",
                 "file": "a", "raw_index": 0, "retrieved_at": "2026-12-25T00:00:00Z",
                 "dedup_new": True},
                {"candidate_id": "web_clean",
                 "source": sample_source("正常网页", "https://clean-web.example"),
                 "repo": "feed.example", "source_url": "https://feed.example/b",
                 "file": "b", "raw_index": 1, "retrieved_at": "2026-12-25T00:00:00Z",
                 "dedup_new": True},
            ]
            write_json(cache_dir / "web-records.json", records)
            write_json(cache_dir / "miao-records.json", [])
            ExclusionWebVerifier.calls = []
            cold = web_sources.verify_new(
                reuse=False, base_dir=str(root), cache_max_age_hours=192.0, workers=1
            )
            self.assertEqual(sorted(ExclusionWebVerifier.calls),
                             ["web_clean", "web_excluded"])
            self.assertEqual([m["candidate_id"] for _, m in cold["rows"]],
                             ["web_clean"])
            attempts_text = (cache_dir / "attempts.jsonl").read_text("utf-8")
            self.assertNotIn("po18", attempts_text)
            self.assertIn("legacy_exclusion_flagged", attempts_text)

            warm = web_sources.verify_new(
                reuse=True, base_dir=str(root), cache_max_age_hours=192.0, workers=1
            )
            self.assertEqual(len(ExclusionWebVerifier.calls), 2)
            self.assertEqual(warm["statistics"]["cache_reused"], 2)
            self.assertEqual([m["candidate_id"] for _, m in warm["rows"]],
                             ["web_clean"])
            clean_meta = next(m for _, m in warm["rows"]
                              if m["candidate_id"] == "web_clean")
            self.assertEqual(
                len({s["final_url_sha256"]
                     for s in clean_meta["evidence"]["samples"]}), 2
            )

            # Simulate a pre-v3 cache entry (old config digest/schema).
            rows = [json.loads(line) for line in attempts_text.splitlines()
                    if line.strip()]
            for row in rows:
                for entry in row.values():
                    entry["_verify_config_sha256"] = "legacy-cache-schema"
            (cache_dir / "attempts.jsonl").write_text(
                "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
                encoding="utf-8",
            )
            invalidated = web_sources.verify_new(
                reuse=True, base_dir=str(root), cache_max_age_hours=192.0, workers=1
            )
            self.assertEqual(len(ExclusionWebVerifier.calls), 4)
            self.assertEqual(invalidated["statistics"]["cache_reused"], 0)
            self.assertEqual([m["candidate_id"] for _, m in invalidated["rows"]],
                             ["web_clean"])

    def test_collect_channel_fails_when_all_feeds_fail_or_directory_fails(self):
        urls = ["https://a.example/1.json", "https://b.example/2.json"]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            client = FeedFakeClient(
                lambda url, _n: feed_response(ok=False, status=503, error_type="http_error")
            )
            with mock.patch.object(web_sources, "FEEDS", urls):
                failed = web_sources.collect("web", root, client=client)
            self.assertFalse(failed["ok"])
            self.assertEqual(failed["failed_feeds"], 2)
            self.assertEqual(failed["ok_feeds"], 0)
            self.assertEqual(failed["records"], 0)
            self.assertEqual(
                json.loads((root / "cache/web/web-records.json").read_text("utf-8")), []
            )

            cache_dir = root / "cache/web"
            write_json(cache_dir / "miao-records.json", [{"candidate_id": "stale"}])
            bad_directory_responses = [
                feed_response(ok=False, status=503, error_type="http_error"),
                SimpleNamespace(ok=True, status=200, truncated=True,
                                body=b"<h1>x</h1>", text="<h1>x</h1>", error_type=""),
                feed_response(html="<html>no links</html>"),
            ]
            for response in bad_directory_responses:
                result = web_sources.collect(
                    "miao", root,
                    client=FeedFakeClient(lambda url, _n, response=response: response),
                )
                self.assertFalse(result["ok"])
                self.assertFalse(result["directory_ok"])
                self.assertEqual(result["failed_directories"], 1)
                self.assertEqual(result["records"], 0)
                self.assertEqual(
                    json.loads((cache_dir / "miao-records.json").read_text("utf-8")), []
                )
                self.assertIn(result["directory_outcome"],
                              {"request_failed", "truncated", "no_links"})

            miao_url = "https://miao1.example/a.json"

            def good_handler(url, _n):
                if url == web_sources.MIAO_INDEX_URL:
                    return feed_response(html=miao_index_html([miao_url]))
                return feed_response(
                    [sample_source("妙恢复", "https://miao-good.example")]
                )

            recovered = web_sources.collect(
                "miao", root, client=FeedFakeClient(good_handler)
            )
            self.assertTrue(recovered["ok"])
            self.assertTrue(recovered["directory_ok"])
            self.assertEqual(recovered["records"], 1)

    def test_collect_all_reports_failed_channel_and_preserves_other_results(self):
        def fake_collect(group, base_dir=".", **kwargs):
            if group == "miao":
                return {"group": "miao", "ok": False, "list_refreshed": False,
                        "directory_ok": False, "directory_outcome": "request_failed",
                        "requests": 1, "records": 0, "failed_feeds": 0,
                        "failed_directories": 1, "failed_feeds_request": 0,
                        "failed_feeds_truncated": 0, "failed_feeds_decode": 0,
                        "failed_feeds_parse": 0, "ok_feeds": 0, "empty_feeds": 0}
            return {"group": "web", "ok": True, "list_refreshed": True,
                    "requests": 2, "records": 1, "failed_feeds": 1,
                    "failed_directories": 0, "failed_feeds_request": 1,
                    "failed_feeds_truncated": 0, "failed_feeds_decode": 0,
                    "failed_feeds_parse": 0, "ok_feeds": 2, "empty_feeds": 1}

        with mock.patch.object(web_sources, "collect", side_effect=fake_collect):
            combined = web_sources.collect_all(
                "/tmp/unused", groups=("web", "miao"), workers=2
            )
        self.assertFalse(combined["ok"])
        self.assertEqual(combined["failed_groups"], ["miao"])
        self.assertEqual(combined["failed_directories"], 1)
        self.assertEqual(combined["failed_feeds"], 1)
        self.assertEqual(combined["failed_feeds_request"], 1)
        self.assertEqual(combined["empty_feeds"], 1)
        self.assertEqual(combined["records"], 1)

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


class CrossRoundCacheSafetyTests(unittest.TestCase):
    def _workflow_whitelist(self):
        workflow = (ROOT / ".github/workflows/legado-automation.yml").read_text("utf-8")
        weekly = workflow.split("  weekly-incremental:\n", 1)[1].split(
            "  monthly-history:\n", 1
        )[0]
        restore = weekly.split("Restore sanitized weekly cache", 1)[1].split(
            "Offline tests before incremental channels", 1
        )[0]
        restore_paths = tuple(re.findall(
            r"(?m)^            (cache/[^\n]+)$", restore.split("          key:", 1)[0]
        ))
        save = weekly.split("Save sanitized weekly cache", 1)[1]
        save_paths = tuple(re.findall(
            r"(?m)^            (cache/[^\n]+)$", save.split("          key:", 1)[0]
        ))
        return restore_paths, save_paths

    def test_cross_round_whitelist_restore_keeps_safe_prescreen_and_rescans_discovery(self):
        restore_paths, save_paths = self._workflow_whitelist()
        self.assertEqual(
            restore_paths,
            ("cache/verification/results.json", "cache/web/attempts.jsonl"),
        )
        self.assertEqual(save_paths, restore_paths)
        self.assertEqual(restore_paths, tuple(weekly.SAFE_CACHE_PATHS))

        class SensitivePipelineVerifier:
            calls = 0

            def __init__(self, config, http_client):
                self.config = config
                self.http = http_client

            def verify(self, source, source_id="", source_meta=None):
                type(self).calls += 1
                return {
                    "candidate_id": source_id,
                    "name": source.get("bookSourceName"),
                    "bookSourceUrl": source.get("bookSourceUrl"),
                    "started_at": "2026-12-25T00:00:00Z", "elapsed_sec": 0.01,
                    "status": "passed", "category": "ok", "reason_code": "passed",
                    "reason": "ok", "access_path": "search",
                    "steps": {"search": {
                        "status": "ok",
                        "url": "https://user:pass@book.example/s?token=STEP_SECRET",
                    }},
                    "evidence": {
                        "access_path": "search", "book_title": "敏感测试", "author": "作者",
                        "book_url": "https://user:pass@book.example/book/1?token=BOOK_SECRET",
                        "toc_url": "https://book.example/book/1/all?token=TOC_SECRET",
                        "sampled_indices": [0, 1],
                        "samples": [
                            {"chapter_index": 0,
                             "final_url": "https://book.example/c/1?token=CH1_SECRET",
                             "ok": True, "chars": 500, "cjk": 300,
                             "sha256": "a" * 64},
                            {"chapter_index": 1,
                             "final_url": "https://book.example/c/2?token=CH2_SECRET",
                             "ok": True, "chars": 520, "cjk": 320,
                             "sha256": "b" * 64},
                        ],
                        "text": "PRIVATE_BODY",
                        "headers": {"Cookie": "session=COOKIE_SECRET"},
                    },
                    "http_stats": {"requests": 1, "errors": 0},
                }

        class SensitiveWebVerifier:
            calls = 0

            def __init__(self, config, http_client):
                self.config = config
                self.http = http_client

            def verify(self, source, source_id="", source_meta=None):
                type(self).calls += 1
                self.http.request_count = getattr(self.http, "request_count", 0) + 1
                return {
                    "status": "passed", "category": "ok", "reason_code": "passed",
                    "reason": "ok", "access_path": "search",
                    "evidence": {
                        "access_path": "search", "book_title": "敏感网文", "author": "作者",
                        "book_url": "https://user:pass@book.example/book/1?token=BOOK_SECRET",
                        "toc_url": "https://book.example/book/1/all?token=TOC_SECRET",
                        "sampled_indices": [0, 19],
                        "samples": [
                            {"chapter_index": 0,
                             "final_url": "https://book.example/c/1?token=CH1_SECRET",
                             "ok": True, "chars": 500, "cjk": 300,
                             "sha256": "a" * 64},
                            {"chapter_index": 19,
                             "final_url": "https://book.example/c/2?token=CH2_SECRET",
                             "ok": True, "chars": 520, "cjk": 320,
                             "sha256": "b" * 64},
                        ],
                        "text": "PRIVATE_BODY",
                    },
                    "started_at": "2026-12-25T00:00:00Z", "elapsed_sec": 0.01,
                    "http_stats": {"requests": 1, "errors": 0},
                }

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            run1 = base / "run1"
            run1.mkdir()
            prepare_web_verify_root(run1)
            source_pipeline = sample_source(
                "敏感测试", "https://book.example/?token=SOURCE_SECRET",
                loginUrl="https://book.example/login?token=LOGIN_SECRET",
                header={"Cookie": "session=COOKIE_SECRET"},
                searchUrl="/s?q={{key}}&token=RULE_SECRET",
            )
            pending = [sample_pending("c_sensitive", source_pipeline, "book.example")]
            sites = {"book.example": {"pending": pending}}
            cfg = VerifyConfig(timeout=6, max_retries=1, host_min_interval=0.5)
            SensitivePipelineVerifier.calls = 0
            with mock.patch.object(pipeline, "Verifier", SensitivePipelineVerifier):
                ver = pipeline.run_verification(
                    ["book.example"], sites, pending, str(run1), cfg,
                    workers=1, refresh=True, cache_max_age_hours=192.0,
                )
            self.assertEqual(ver["cached_reused"], 0)
            self.assertEqual(SensitivePipelineVerifier.calls, 1)

            web_source = sample_source(
                "敏感网页", "https://book.example/?token=SOURCE_SECRET",
                searchUrl="/s?q={{key}}&token=RULE_SECRET",
            )
            record = {
                "candidate_id": "web_sensitive", "source": web_source,
                "repo": "feed.example",
                "source_url": "https://feed.example/list.json?access_token=FEED_SECRET",
                "file": "list.json", "raw_index": 0,
                "retrieved_at": "2026-12-25T00:00:00Z", "dedup_new": True,
            }
            cache_dir = run1 / "cache/web"
            write_json(cache_dir / "web-records.json", [record])
            write_json(cache_dir / "miao-records.json", [])
            SensitiveWebVerifier.calls = 0
            with mock.patch.object(web_sources, "Verifier", SensitiveWebVerifier):
                web_cold = web_sources.verify_new(
                    reuse=False, base_dir=str(run1), cache_max_age_hours=192.0, workers=1
                )
            self.assertEqual(web_cold["statistics"]["cache_reused"], 0)
            self.assertEqual(web_cold["statistics"]["retained"], 1)
            self.assertEqual(SensitiveWebVerifier.calls, 1)

            raw_rule = sample_source(
                "原始规则", "https://user:pass@raw.example/path?token=RAW_SECRET",
                loginUrl="https://raw.example/login?token=LOGIN_SECRET",
                header={"Cookie": "session=COOKIE_SECRET",
                        "Authorization": "Bearer AUTH_SECRET"},
                searchUrl="/s?token=RULE_SECRET",
            )
            write_json(run1 / "cache/discovery/extracted_sources.json", {
                "generated_at": "2026-12-25T00:00:00Z",
                "files": [{
                    "repo": "owner/raw", "file": "sources.json",
                    "url": "https://raw.example/sources.json?token=RAW_FEED_SECRET",
                    "license": "MIT", "retrieved_at": "2026-12-25T00:00:00Z",
                    "dedup_new": True, "sources": [raw_rule],
                }],
            })
            write_json(run1 / "cache/discovery/repo_scans/owner__raw.json", {
                "repo": "owner/raw", "status": "sources_found",
                "scanned_at": "2026-12-25T00:00:00Z",
                "files_with_sources": [{
                    "path": "sources.json",
                    "url": "https://raw.example/sources.json?token=RAW_FEED_SECRET",
                }],
            })
            write_json(run1 / "cache/discovery/tree_cache.json", {
                "owner/raw": {"url": "https://api.github.com/trees?token=TREE_SECRET"}
            })
            write_json(run1 / "cache/discovery/github_search.json", {
                "queries": {"legado": {"url": "https://api.github.com/search?token=SEARCH_SECRET"}}
            })

            snapshot = base / "cache-snapshot"
            snapshot.mkdir()
            for rel in restore_paths:
                src = run1 / rel
                self.assertTrue(src.is_file(), rel)
                dst = snapshot / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            snapshot_files = sorted(
                str(path.relative_to(snapshot)).replace("\\", "/")
                for path in snapshot.rglob("*") if path.is_file()
            )
            self.assertEqual(tuple(snapshot_files), restore_paths)
            blob = "\n".join(
                path.read_text("utf-8") for path in snapshot.rglob("*") if path.is_file()
            )
            for secret in (
                "SOURCE_SECRET", "FEED_SECRET", "LOGIN_SECRET", "COOKIE_SECRET",
                "AUTH_SECRET", "RULE_SECRET", "RAW_SECRET", "RAW_FEED_SECRET",
                "TREE_SECRET", "SEARCH_SECRET", "BOOK_SECRET", "TOC_SECRET",
                "STEP_SECRET", "CH1_SECRET", "CH2_SECRET", "PRIVATE_BODY", "user:pass",
            ):
                self.assertNotIn(secret, blob)
            for forbidden_key in ("bookSourceUrl", "source_url", "loginUrl",
                                  "searchUrl", "header"):
                self.assertNotIn(f'"{forbidden_key}"', blob)
            self.assertIn("rule_sha256", blob)
            self.assertIn("verified_at_epoch", blob)

            run2 = base / "run2"
            run2.mkdir()
            (run2 / "dist").mkdir()
            (run2 / "tools").mkdir()
            write_json(run2 / "dist/legado-free-text-sources.meta.json", {"items": []})
            (run2 / "tools/excluded_sites.txt").write_text("", encoding="utf-8")
            for rel in restore_paths:
                src = snapshot / rel
                dst = run2 / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            self.assertFalse((run2 / "cache/discovery/extracted_sources.json").exists())
            self.assertFalse((run2 / "cache/discovery/repo_scans").exists())
            self.assertFalse((run2 / "cache/discovery/tree_cache.json").exists())
            self.assertFalse((run2 / "cache/discovery/github_search.json").exists())

            SensitivePipelineVerifier.calls = 0
            with mock.patch.object(pipeline, "Verifier", SensitivePipelineVerifier):
                warm = pipeline.run_verification(
                    ["book.example"], sites, pending, str(run2), cfg,
                    workers=1, refresh=False, cache_max_age_hours=192.0,
                )
            self.assertEqual(warm["cached_reused"], 1)
            self.assertEqual(SensitivePipelineVerifier.calls, 0)
            self.assertEqual(warm["results"]["c_sensitive"]["status"], "passed")

            cache_dir2 = run2 / "cache/web"
            cache_dir2.mkdir(parents=True, exist_ok=True)
            write_json(cache_dir2 / "web-feeds.json", [])
            write_json(cache_dir2 / "miao-feeds.json", [])
            write_json(cache_dir2 / "web-records.json", [record])
            write_json(cache_dir2 / "miao-records.json", [])
            SensitiveWebVerifier.calls = 0
            with mock.patch.object(web_sources, "Verifier", SensitiveWebVerifier):
                web_warm = web_sources.verify_new(
                    reuse=True, base_dir=str(run2), cache_max_age_hours=192.0, workers=1
                )
            self.assertEqual(web_warm["statistics"]["cache_reused"], 1)
            self.assertEqual(web_warm["statistics"]["verified_this_run"], 0)
            self.assertEqual(web_warm["statistics"]["requests"], 0)
            self.assertEqual(web_warm["statistics"]["retained"], 1)
            self.assertEqual(SensitiveWebVerifier.calls, 0)

            scan_calls = []
            repo_item = {
                "full_name": "owner/raw", "html_url": "https://github.com/owner/raw",
                "description": "legado 书源", "default_branch": "main", "size": 100,
                "stargazers_count": 10, "pushed_at": "2026-12-25T00:00:00Z",
                "updated_at": "2026-12-25T00:00:00Z", "topics": ["legado"],
            }

            def fake_search(path, queries, refresh=False, sleep_sec=7.0):
                return {"mode": "repositories", "queries": {
                    q: {"q": q, "ok": True, "status": 200,
                        "items": [repo_item] if index == 0 else []}
                    for index, q in enumerate(queries)
                }}

            def fake_scan(root_p, repo_meta, extracted_by_key=None, refresh=False, log=None):
                scan_calls.append(repo_meta["full_name"])
                fn = repo_meta["full_name"]
                fspec = {
                    "repo": fn, "file": "sources.json",
                    "url": "https://raw.example/new",
                    "retrieved_at": discover_mod.utc_now(), "license": "MIT",
                    "sources": [sample_source("重扫规则", "https://rescan.example")],
                    "dedup_new": True, "scan_method": "codeload_tarball",
                }
                if extracted_by_key is not None:
                    extracted_by_key[(fn, "sources.json")] = fspec
                now = discover_mod.utc_now()
                return {
                    "repo": fn, "status": "sources_found", "method": "codeload_tarball",
                    "scanned_at": now, "retrieved_at": now,
                    "files_with_sources": [{"path": "sources.json", "count": 1,
                                            "url": fspec["url"], "retrieved_at": now}],
                    "sources_total": 1, "files_ok": 1, "entries": [], "skipped": {},
                }

            with mock.patch.object(discover_mod, "github_search", side_effect=fake_search), \
                 mock.patch.object(discover_mod, "scan_repo_tarball", side_effect=fake_scan), \
                 contextlib.redirect_stdout(io.StringIO()):
                manifest = discover_mod.discover(
                    str(run2), refresh=False, incremental=True,
                    scan_max_age_hours=192.0, search_sleep=0.0,
                )
            self.assertEqual(scan_calls, ["owner/raw"])
            self.assertEqual(manifest["discovery_summary"]["new_repos_scanned_this_run"], 1)
            self.assertEqual(manifest["discovery_summary"]["new_repos_reused_recent_cache"], 0)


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

    def test_stage_web_collect_counts_single_feed_failures_but_fails_on_channel_failure(self):
        partial = {
            "ok": True, "failed_groups": [],
            "groups": {"web": {"ok": True}, "miao": {"ok": True}},
            "requests": 19, "records": 5, "cached_groups": 0, "refreshed_groups": 2,
            "failed_feeds": 1, "empty_feeds": 2, "failed_directories": 0,
            "failed_feeds_request": 1, "failed_feeds_truncated": 0,
            "failed_feeds_decode": 0, "failed_feeds_parse": 0, "elapsed_sec": 0.2,
        }
        with mock.patch.object(web_sources, "collect_all", return_value=partial):
            counts = weekly.stage_web_collect(
                Path("."), channel_workers=2, failure_threshold=3, failure_cooldown=60.0
            )
        self.assertEqual(counts["failed_feeds"], 1)
        self.assertEqual(counts["failed_feeds_request"], 1)
        self.assertEqual(counts["empty_feeds"], 2)
        self.assertEqual(counts["failed_groups"], 0)
        self.assertEqual(counts["failed_directories"], 0)

        failed = dict(
            partial, ok=False, failed_groups=["miao"],
            groups={"web": {"ok": True}, "miao": {"ok": False}},
            failed_feeds=0, failed_directories=1, failed_feeds_request=0,
            refreshed_groups=1,
        )
        with mock.patch.object(web_sources, "collect_all", return_value=failed):
            with self.assertRaises(weekly.WeeklyStageError) as ctx:
                weekly.stage_web_collect(
                    Path("."), channel_workers=2, failure_threshold=3, failure_cooldown=60.0
                )
        self.assertEqual(str(ctx.exception), "WEB_CHANNEL_FAILED")
        self.assertEqual(ctx.exception.counts["failed_directories"], 1)
        self.assertEqual(ctx.exception.counts["failed_groups"], 1)

    def test_required_channel_failure_fails_weekly_without_verify_or_merge(self):
        called = []

        def discover_stub(root, **kwargs):
            called.append("discover")
            return {"search_queries_ok": 1}

        def build_stub(root, **kwargs):
            called.append("build")
            return {}

        def release_stub(root, previous):
            called.append("release")
            return {}

        def forbidden(name):
            def stub(*args, **kwargs):
                called.append(name)
                return {}
            return stub

        failed = {
            "ok": False, "failed_groups": ["miao"],
            "groups": {"web": {"ok": True}, "miao": {"ok": False}},
            "requests": 3, "records": 1, "cached_groups": 0, "refreshed_groups": 1,
            "failed_feeds": 1, "empty_feeds": 0, "failed_directories": 1,
            "failed_feeds_request": 1, "failed_feeds_truncated": 0,
            "failed_feeds_decode": 0, "failed_feeds_parse": 0, "elapsed_sec": 0.1,
        }
        stubs = {
            "stage_discover": discover_stub, "stage_build": build_stub,
            "stage_release": release_stub,
            "stage_web_verify": forbidden("web_verify"),
            "stage_web_gate_merge": forbidden("web_gate_merge"),
        }
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.multiple(weekly, **stubs), \
             mock.patch.object(weekly.web_sources, "collect_all", return_value=failed):
            root = Path(td)
            (root / "dist").mkdir()
            write_json(root / "dist/legado-free-text-sources.json", [])
            progress = root / "automation-output/weekly-progress.json"
            result = weekly.run_weekly(root, progress, incremental=True, channel_workers=2)
            self.assertFalse(result["ok"])
            self.assertEqual(result["failed_stage"], "web_collect")
            self.assertEqual(result["error_code"], "WEB_CHANNEL_FAILED")
            self.assertNotIn("web_verify", called)
            self.assertNotIn("web_gate_merge", called)
            doc = json.loads(progress.read_text("utf-8"))
            self.assertEqual(doc["status"], "failed")
            self.assertEqual(doc["failed_stage"], "web_collect")
            self.assertEqual(doc["error_code"], "WEB_CHANNEL_FAILED")
            failed_stage = next(s for s in doc["stages"] if s["name"] == "web_collect")
            self.assertEqual(failed_stage["status"], "failed")
            self.assertEqual(failed_stage["error_code"], "WEB_CHANNEL_FAILED")
            self.assertEqual(failed_stage["counts"]["failed_directories"], 1)
            self.assertEqual(failed_stage["counts"]["failed_groups"], 1)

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


class _DynamicWebVerifier:
    calls = []

    def __init__(self, config, http_client):
        self.config = config
        self.http = http_client

    def verify(self, source, source_id="", source_meta=None):
        type(self).calls.append({
            "candidate_id": source_id, "url": source["bookSourceUrl"],
        })
        self.http.request_count = getattr(self.http, "request_count", 0) + 1
        host = urlsplit(source["bookSourceUrl"]).hostname
        return {
            "status": "passed", "category": "ok", "reason_code": "passed",
            "reason": "ok", "access_path": "search",
            "evidence": {
                "access_path": "search", "book_title": "离线测试小说",
                "author": "测试作者", "book_url": f"https://{host}/book/1",
                "toc_url": f"https://{host}/book/1/all", "chapter_count": 2,
                "toc_extra_pages": 0, "sampled_indices": [0],
                "samples": [{
                    "chapter_index": 0, "final_url": f"https://{host}/c/1",
                    "ok": True, "chars": 500, "cjk": 300, "sha256": "a" * 64,
                }],
                "sampling": {
                    "mode": "random_one", "index": 0, "chapter_count": 2,
                    "seed": "20261224",
                },
                "redirects": [],
            },
            "started_at": "2026-12-26T00:00:00Z", "elapsed_sec": 0.01,
            "http_stats": {"requests": 1, "errors": 0},
        }


class WeeklyDefaultRetentionTests(unittest.TestCase):
    FIXTURE_FILES = {
        "dist/legado-free-text-sources.json": "legado-86-export.json",
        "dist/legado-free-text-sources.meta.json": "legado-86-meta.json",
        "SITES.md": "legado-86-SITES.md",
        "reports/verified_sources.json": "legado-86-verified_sources.json",
        "reports/verification_report.md": "legado-86-verification_report.md",
        "reports/export_validation.json": "legado-86-export_validation.json",
        "reports/public_feeds.json": "legado-86-public_feeds.json",
        "dist/refresh-20261220/legado-free-text-sources.json": "legado-211-baseline.json",
    }

    def _workspace(self, root: Path) -> Path:
        ws = Path(root) / "ws"
        for rel, fixture in self.FIXTURE_FILES.items():
            target = ws / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / "tests/fixtures" / fixture, target)
        tools_dir = ws / "tools"
        tools_dir.mkdir(parents=True, exist_ok=True)
        (tools_dir / "excluded_sites.txt").write_text("", encoding="utf-8")
        return ws

    def _web_fixture(self, root: Path) -> tuple[Path, Path]:
        ws = self._workspace(root / "weekly")
        base = self._workspace(root / "base")
        for target in (base, ws):
            cache = target / "cache/web"
            cache.mkdir(parents=True, exist_ok=True)
            write_json(cache / "web-feeds.json", [])
            write_json(cache / "web-records.json", [])
            write_json(cache / "miao-feeds.json", [])
            write_json(cache / "miao-records.json", [])
        return ws, base

    def _run_web_week(self, ws: Path, source: dict, *, incremental: bool) -> tuple[dict, dict]:
        web_url = web_sources.FEEDS[0]

        def handler(url, _call):
            if url != web_url:
                return feed_response([])
            return feed_response([source])

        collected = web_sources.collect("web", ws, client=FeedFakeClient(handler))
        _DynamicWebVerifier.calls = []
        with mock.patch.object(web_sources, "Verifier", _DynamicWebVerifier):
            verified = weekly.stage_web_verify(
                ws, incremental=incremental, cache_max_age_hours=168.0,
                web_workers=1, failure_threshold=3, failure_cooldown=60.0,
            )
        return collected, verified

    def _write_build_output(self, ws: Path, dropped: dict[int, str]) -> None:
        export = json.loads((ws / "dist/legado-free-text-sources.json").read_text("utf-8"))
        meta = json.loads((ws / "dist/legado-free-text-sources.meta.json").read_text("utf-8"))
        items = meta["items"]
        kept_sources, kept_items = [], []
        records = []
        for index, (source, item) in enumerate(zip(export, items, strict=True)):
            status = dropped.get(index, "passed")
            records.append({
                "candidate_id": item["candidate_id"],
                "status": status,
                "access_path": item["evidence"]["access_path"],
            })
            if status == "passed":
                kept_sources.append(source)
                kept_items.append(item)
        (ws / "dist/legado-free-text-sources.json").write_text(
            json.dumps(kept_sources, ensure_ascii=False), encoding="utf-8")
        meta["count"] = len(kept_items)
        meta["items"] = kept_items
        (ws / "dist/legado-free-text-sources.meta.json").write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        write_json(ws / "reports/verification_results.json", {"results": records})

    def _run_weekly_release(self, ws: Path, dropped: dict[int, str]) -> dict:
        def fake_build(root, **kwargs):
            self._write_build_output(Path(root), dropped)
            return {"raw_candidates_total": 86}

        stubs = {
            "stage_discover": lambda root, **kw: {"search_queries_ok": 1},
            "stage_build": fake_build,
            "stage_web_collect": lambda root, **kw: {"requests": 1, "records": 0},
            "stage_web_verify": lambda root, **kw: {"raw": 0, "retained": 0},
            "stage_web_gate_merge": lambda root: {"reviewed": 0, "approved": 0, "merged": 0},
        }
        with mock.patch.multiple(weekly, **stubs):
            return weekly.run_weekly(
                ws, ws / "automation-output/weekly-progress.json",
                incremental=True, channel_workers=2,
            )

    def test_weekly_release_retains_existing_stock_and_merges_passed_new_source(self):
        import check_output
        import legado_candidates as candidates
        from legado_audit.sites import site_key

        with tempfile.TemporaryDirectory() as td:
            base_ws = self._workspace(Path(td) / "base")
            ws = self._workspace(Path(td) / "run")
            full = json.loads((ws / "dist/refresh-20261220/legado-free-text-sources.json").read_text("utf-8"))
            full_keys = {site_key(s["bookSourceUrl"]) for s in full}
            export0 = json.loads((ws / "dist/legado-free-text-sources.json").read_text("utf-8"))
            default_only = [i for i, s in enumerate(export0) if site_key(s["bookSourceUrl"]) not in full_keys]
            self.assertGreaterEqual(len(default_only), 5)
            statuses = ("failed", "unsupported", "pending_review", "duplicate", "unverified")
            dropped = {idx: status for idx, status in zip(default_only[:5], statuses)}
            baseline = json.loads((ws / "dist/legado-free-text-sources.meta.json").read_text("utf-8"))
            baseline_export = json.loads((ws / "dist/legado-free-text-sources.json").read_text("utf-8"))

            result = self._run_weekly_release(ws, dropped)
            self.assertTrue(result["ok"], result)
            exported = json.loads((ws / "dist/legado-free-text-sources.json").read_text("utf-8"))
            meta = json.loads((ws / "dist/legado-free-text-sources.meta.json").read_text("utf-8"))
            verified = json.loads((ws / "reports/verified_sources.json").read_text("utf-8"))
            by_id = {r["candidate_id"]: r for r in verified["results"]}
            meta_by_id = {item["candidate_id"]: item for item in meta["items"]}
            self.assertEqual(len(exported), 86)
            self.assertEqual(meta["count"], 86)
            self.assertEqual(sorted((s["bookSourceUrl"], s["bookSourceName"]) for s in exported),
                             sorted((s["bookSourceUrl"], s["bookSourceName"]) for s in baseline_export))
            for index, status in dropped.items():
                item = baseline["items"][index]
                rec = by_id[item["candidate_id"]]
                self.assertEqual(rec["status"], status)
                self.assertTrue(rec["retained_existing"])
                self.assertNotEqual(rec["status"], "passed")
                self.assertTrue(meta_by_id[item["candidate_id"]].get("retained_existing"))
                self.assertEqual(meta_by_id[item["candidate_id"]].get("current_status"), status)
            checked = check_output.check(ws)
            self.assertTrue(checked["ok"], checked)
            stock = candidates.verify_default_artifacts(ws, base_ws)
            self.assertTrue(stock["existing_stock_preserved"])
            self.assertEqual(stock["existing_stock_count"], 86)

            # Production web merge appends only the newly passed source.
            new_source = copy.deepcopy(export0[0])
            new_source["bookSourceName"] = "周新增测试源"
            new_source["bookSourceUrl"] = "https://weeklynew.example.org"
            new_meta = copy.deepcopy(baseline["items"][0])
            new_meta.pop("retained_existing", None)
            new_meta.pop("current_status", None)
            new_meta.update({
                "candidate_id": "web_weeklynew0001",
                "bookSourceName": new_source["bookSourceName"],
                "bookSourceUrl": new_source["bookSourceUrl"],
                "canonical_site_key": "weeklynew.example.org",
                "original_site_keys": ["weeklynew.example.org"],
                "site_aliased": False,
                "repo": "feed.example",
                "file": "list.json",
                "source_url": "https://feed.example/list.json",
                "stability_score": 99.5,
            })
            new_meta["evidence"] = {
                "access_path": "search", "book_title": "周新增", "author": "作者",
                "book_url": "https://weeklynew.example.org/book/1",
                "toc_url": "https://weeklynew.example.org/book/1/all",
                "chapter_count": 20, "toc_extra_pages": 0,
                "sampled_indices": [0],
                "sampling": {
                    "mode": "random_one", "seed": "20261224",
                    "chapter_count": 20, "index": 0,
                    "source_key_sha256": "d" * 64,
                    "algorithm": "sha256(seed|source_key_sha256) mod chapter_count",
                },
                "samples": [{
                    "chapter_index": 0, "final_url": "https://weeklynew.example.org/c/1",
                    "ok": True, "chars": 500, "cjk": 320, "sha256": "e" * 64,
                }],
                "redirects": [],
            }
            write_json(ws / "cache/web/review.json", {
                "rows": [[new_source, new_meta]], "feeds": [], "statistics": {},
            })
            old_cwd = os.getcwd()
            try:
                os.chdir(ws)
                web_sources.merge(["web_weeklynew0001"])
            finally:
                os.chdir(old_cwd)
            exported2 = json.loads((ws / "dist/legado-free-text-sources.json").read_text("utf-8"))
            verified2 = json.loads((ws / "reports/verified_sources.json").read_text("utf-8"))
            by_id2 = {r["candidate_id"]: r for r in verified2["results"]}
            self.assertEqual(len(exported2), 87)
            self.assertEqual(by_id2["web_weeklynew0001"]["status"], "passed")
            for index, status in dropped.items():
                self.assertEqual(by_id2[baseline["items"][index]["candidate_id"]]["status"], status)
            checked2 = check_output.check(ws)
            self.assertTrue(checked2["ok"], checked2)
            with contextlib.redirect_stdout(io.StringIO()):
                rc = check_output.main(["--base-dir", str(ws), "--write"])
            self.assertEqual(rc, 0)
            stock2 = candidates.verify_default_artifacts(ws, base_ws)
            self.assertEqual(stock2["existing_stock_count"], 86)
            self.assertEqual(stock2["new_source_count"], 1)

            saved_publish = {
                rel: (ws / rel).read_bytes()
                for rel in (
                    "dist/legado-free-text-sources.json",
                    "dist/legado-free-text-sources.meta.json",
                    "reports/verified_sources.json",
                    "reports/export_validation.json",
                )
            }
            # A newly added non-passed item falsely marked retained_existing must not
            # bypass check_output or the real publish entry, even with consistent digests.
            false_source = copy.deepcopy(new_source)
            false_source["bookSourceName"] = "误标保留新增"
            false_source["bookSourceUrl"] = "https://fakeretained.example.org"
            false_meta = copy.deepcopy(new_meta)
            false_meta["bookSourceName"] = "误标保留新增"
            false_meta["bookSourceUrl"] = "https://fakeretained.example.org"
            false_meta["candidate_id"] = "web_fakeretained01"
            false_meta["retained_existing"] = True
            false_meta["current_status"] = "failed"
            false_meta = json.loads(json.dumps(false_meta, ensure_ascii=False).replace(
                "weeklynew.example.org", "fakeretained.example.org"))
            false_export = copy.deepcopy(exported2) + [false_source]
            false_meta_doc = json.loads((ws / "dist/legado-free-text-sources.meta.json").read_text("utf-8"))
            false_meta_doc["items"].append(false_meta)
            false_meta_doc["count"] = len(false_export)
            false_verified = copy.deepcopy(verified2)
            false_verified["results"].append({
                "candidate_id": "web_fakeretained01",
                "access_path": "search",
                "status": "failed",
                "retained_existing": True,
            })
            write_json(ws / "dist/legado-free-text-sources.json", false_export)
            write_json(ws / "dist/legado-free-text-sources.meta.json", false_meta_doc)
            false_digest = hashlib.sha256((ws / "dist/legado-free-text-sources.json").read_bytes()).hexdigest()
            false_verified["sha256"] = false_digest
            write_json(ws / "reports/verified_sources.json", false_verified)
            write_json(ws / "reports/export_validation.json", {
                "sha256": false_digest, "count": len(false_export), "errors": [],
            })
            bad_retained = check_output.check(ws)
            self.assertFalse(bad_retained["ok"])
            self.assertTrue(any(
                "web_fakeretained01" in e and "not in original baseline" in e
                for e in bad_retained["errors"]
            ), bad_retained)
            with self.assertRaisesRegex(ValueError, "DEFAULT_RETAINED_NOT_BASELINE"):
                candidates.verify_default_artifacts(ws, base_ws)
            import subprocess
            proc = subprocess.run(
                [sys.executable, "-B", "tools/legado_candidates.py", "verify-default-artifacts",
                 "--source-dir", str(ws), "--base-dir", str(base_ws)],
                cwd=ROOT, text=True, encoding="utf-8", capture_output=True,
            )
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            self.assertIn("DEFAULT_RETAINED_NOT_BASELINE", proc.stderr)
            for rel, data in saved_publish.items():
                (ws / rel).write_bytes(data)

            # An old retained mark must not let a recovered passed result skip checks.
            victim_cid = baseline["items"][0]["candidate_id"]
            stale = copy.deepcopy(verified2)
            for rec in stale["results"]:
                if rec["candidate_id"] == victim_cid:
                    rec["status"] = "passed"
            write_json(ws / "reports/verified_sources.json", stale)
            stale_check = check_output.check(ws)
            self.assertFalse(stale_check["ok"])
            self.assertTrue(any(
                victim_cid in e and ("status mismatch" in e or "retained_existing" in e)
                for e in stale_check["errors"]
            ), stale_check)
            with self.assertRaisesRegex(ValueError, "DEFAULT_RETAINED_STATUS_INCONSISTENT"):
                candidates.verify_default_artifacts(ws, base_ws)
            for rel, data in saved_publish.items():
                (ws / rel).write_bytes(data)

            # Meta and record status/id inconsistencies are rejected, including
            # statuses outside the retained allowlist.
            mismatch_meta = json.loads((ws / "dist/legado-free-text-sources.meta.json").read_text("utf-8"))
            for item in mismatch_meta["items"]:
                if item["candidate_id"] == victim_cid:
                    item["current_status"] = "unverified"
            write_json(ws / "dist/legado-free-text-sources.meta.json", mismatch_meta)
            mismatch_check = check_output.check(ws)
            self.assertFalse(mismatch_check["ok"])
            self.assertTrue(any(victim_cid in e and "status mismatch" in e for e in mismatch_check["errors"]), mismatch_check)
            with self.assertRaisesRegex(ValueError, "DEFAULT_RETAINED_STATUS_INCONSISTENT"):
                candidates.verify_default_artifacts(ws, base_ws)
            for rel, data in saved_publish.items():
                (ws / rel).write_bytes(data)

            invalid = copy.deepcopy(verified2)
            invalid_meta = json.loads((ws / "dist/legado-free-text-sources.meta.json").read_text("utf-8"))
            for item in invalid_meta["items"]:
                if item["candidate_id"] == victim_cid:
                    item["current_status"] = "exception"
            for rec in invalid["results"]:
                if rec["candidate_id"] == victim_cid:
                    rec["status"] = "exception"
            write_json(ws / "reports/verified_sources.json", invalid)
            write_json(ws / "dist/legado-free-text-sources.meta.json", invalid_meta)
            invalid_check = check_output.check(ws)
            self.assertFalse(invalid_check["ok"])
            self.assertTrue(any(victim_cid in e and "invalid status" in e for e in invalid_check["errors"]), invalid_check)
            with self.assertRaisesRegex(ValueError, "DEFAULT_RETAINED_STATUS_INCONSISTENT"):
                candidates.verify_default_artifacts(ws, base_ws)
            for rel, data in saved_publish.items():
                (ws / rel).write_bytes(data)

            # New additions without current-round pass evidence still fail.
            bad_new = copy.deepcopy(verified2)
            for rec in bad_new["results"]:
                if rec["candidate_id"] == "web_weeklynew0001":
                    rec["status"] = "failed"
                    rec.pop("retained_existing", None)
            write_json(ws / "reports/verified_sources.json", bad_new)
            bad_check = check_output.check(ws)
            self.assertFalse(bad_check["ok"])
            self.assertTrue(any("web_weeklynew0001" in e for e in bad_check["errors"]), bad_check)

            # Missing result for any export/meta entry still blocks.
            missing_new = copy.deepcopy(verified2)
            missing_new["results"] = [r for r in missing_new["results"]
                                      if r["candidate_id"] != "web_weeklynew0001"]
            write_json(ws / "reports/verified_sources.json", missing_new)
            missing_check = check_output.check(ws)
            self.assertFalse(missing_check["ok"])
            self.assertTrue(any("missing verification result" in e for e in missing_check["errors"]), missing_check)
            write_json(ws / "reports/verified_sources.json", verified2)

            # Existing retained non-passed stock must not enter candidate queue as passed.
            snap, manifest = candidates.prepare_candidate_extension(
                ws / "dist/refresh-20261220/legado-free-text-sources.json",
                ws / "dist/legado-free-text-sources.json",
                ws / "dist/legado-free-text-sources.meta.json",
                "weekly", candidates_only=True,
            )
            self.assertTrue(any(s["bookSourceName"] == "周新增测试源" for s in snap))
            self.assertGreaterEqual(manifest["rejected_reasons"].get("RETAINED_EXISTING_NOT_PASSED", 0), 1)

    def test_two_week_same_feed_row_site_change_gets_unique_stable_ids(self):
        import check_output
        import legado_candidates as candidates

        with tempfile.TemporaryDirectory() as td:
            ws, base = self._web_fixture(Path(td))
            web_url = web_sources.FEEDS[0]
            source_a = sample_source("第一周站", "https://weekone.example.org")
            source_b = sample_source("第二周站", "https://weektwo.example.org")
            old_formula = "web_" + hashlib.sha256(f"{web_url}:0".encode()).hexdigest()[:16]
            old_cwd = os.getcwd()
            os.chdir(ws)
            try:
                collected1, verified1 = self._run_web_week(ws, source_a, incremental=False)
                self.assertEqual(collected1["records"], 1)
                cid_a = json.loads((ws / "cache/web/web-records.json").read_text("utf-8"))[0]["candidate_id"]
                self.assertTrue(cid_a.startswith("web_"))
                self.assertNotEqual(cid_a, old_formula)
                self.assertEqual(verified1["cache_reused"], 0)
                self.assertEqual(_DynamicWebVerifier.calls, [
                    {"candidate_id": cid_a, "url": "https://weekone.example.org"},
                ])
                gate1 = weekly.stage_web_gate_merge(ws)
                self.assertEqual(gate1["approved"], 1)
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(check_output.main(["--base-dir", str(ws), "--write"]), 0)
                self.assertTrue(check_output.check(ws)["ok"])
                pub1 = candidates.verify_default_artifacts(ws, base)
                self.assertEqual(pub1["existing_stock_count"], 86)
                self.assertEqual(pub1["new_source_count"], 1)

                # Same feed URL and row 0, but now a different eligible site.
                collected2, verified2 = self._run_web_week(ws, source_b, incremental=True)
                self.assertEqual(collected2["records"], 1)
                records2 = json.loads((ws / "cache/web/web-records.json").read_text("utf-8"))
                cid_b = records2[0]["candidate_id"]
                self.assertNotEqual(cid_a, cid_b)
                # Recollecting the same source at the same row yields the same ID.
                web_url_handler = lambda url, _call: feed_response(
                    [source_b] if url == web_url else []
                )
                web_sources.collect("web", ws, client=FeedFakeClient(web_url_handler))
                self.assertEqual(
                    json.loads((ws / "cache/web/web-records.json").read_text("utf-8"))[0]["candidate_id"],
                    cid_b,
                )
                self.assertEqual(verified2["cache_reused"], 0)
                self.assertEqual(_DynamicWebVerifier.calls, [
                    {"candidate_id": cid_b, "url": "https://weektwo.example.org"},
                ])
                gate2 = weekly.stage_web_gate_merge(ws)
                self.assertEqual(gate2["approved"], 1)
                exported = json.loads((ws / "dist/legado-free-text-sources.json").read_text("utf-8"))
                meta = json.loads((ws / "dist/legado-free-text-sources.meta.json").read_text("utf-8"))
                verified = json.loads((ws / "reports/verified_sources.json").read_text("utf-8"))
                meta_ids = [item["candidate_id"] for item in meta["items"]]
                result_ids = [row["candidate_id"] for row in verified["results"]]
                self.assertEqual(len(exported), 88)
                self.assertEqual(len(meta_ids), len(set(meta_ids)))
                self.assertEqual(len(result_ids), len(set(result_ids)))
                self.assertEqual(meta_ids.count(cid_a), 1)
                self.assertEqual(meta_ids.count(cid_b), 1)
                self.assertEqual(result_ids.count(cid_a), 1)
                self.assertEqual(result_ids.count(cid_b), 1)
                by_id = {item["candidate_id"]: item for item in meta["items"]}
                self.assertEqual(by_id[cid_a]["bookSourceUrl"], "https://weekone.example.org")
                self.assertEqual(by_id[cid_b]["bookSourceUrl"], "https://weektwo.example.org")
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(check_output.main(["--base-dir", str(ws), "--write"]), 0)
                self.assertTrue(check_output.check(ws)["ok"])
                pub2 = candidates.verify_default_artifacts(ws, base)
                self.assertEqual(pub2["existing_stock_count"], 86)
                self.assertEqual(pub2["new_source_count"], 2)

                # Same-site alias at the changed row is still deduplicated.
                alias = sample_source("同站别名", "https://weektwo.example.org/mirror")
                collected3, verified3 = self._run_web_week(ws, alias, incremental=True)
                self.assertEqual(collected3["records"], 1)
                self.assertEqual(verified3["filtered"], 0)
                self.assertEqual(verified3["retained"], 0)
                self.assertEqual(_DynamicWebVerifier.calls, [])
                gate3 = weekly.stage_web_gate_merge(ws)
                self.assertEqual(gate3["approved"], 0)
                self.assertEqual(len(json.loads(
                    (ws / "dist/legado-free-text-sources.json").read_text("utf-8")
                )), 88)
                self.assertTrue(candidates.verify_default_artifacts(ws, base)["existing_stock_preserved"])
            finally:
                os.chdir(old_cwd)

    def test_legacy_web_id_preserved_and_duplicate_ids_still_rejected(self):
        import check_output
        import legado_candidates as candidates

        with tempfile.TemporaryDirectory() as td:
            ws, base = self._web_fixture(Path(td))
            web_url = web_sources.FEEDS[0]
            source_a = sample_source("旧格式站点", "https://oldformat.example.org")
            source_b = sample_source("新站", "https://newformat.example.org")
            old_id = "web_" + hashlib.sha256(f"{web_url}:0".encode()).hexdigest()[:16]
            old_cwd = os.getcwd()
            os.chdir(ws)
            try:
                self._run_web_week(ws, source_a, incremental=False)
                self.assertEqual(weekly.stage_web_gate_merge(ws)["approved"], 1)
                # Convert the first-week stock to the legacy ID format produced
                # before this fix, including its attempt-cache keys.
                meta_path = ws / "dist/legado-free-text-sources.meta.json"
                verified_path = ws / "reports/verified_sources.json"
                generated_id = json.loads(meta_path.read_text("utf-8"))["items"][-1]["candidate_id"]
                meta = json.loads(meta_path.read_text("utf-8"))
                for item in meta["items"]:
                    if item["candidate_id"] == generated_id:
                        item["candidate_id"] = old_id
                write_json(meta_path, meta)
                verified = json.loads(verified_path.read_text("utf-8"))
                for rec in verified["results"]:
                    if rec["candidate_id"] == generated_id:
                        rec["candidate_id"] = old_id
                write_json(verified_path, verified)
                attempts_path = ws / "cache/web/attempts.jsonl"
                rows = []
                for line in attempts_path.read_text("utf-8").splitlines():
                    row = json.loads(line)
                    rows.append({old_id if key == generated_id else key: value
                                 for key, value in row.items()})
                attempts_path.write_text(
                    "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
                    encoding="utf-8",
                )
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(check_output.main(["--base-dir", str(ws), "--write"]), 0)
                self.assertTrue(check_output.check(ws)["ok"])
                self.assertEqual(
                    candidates.verify_default_artifacts(ws, base)["new_source_count"], 1
                )

                # The same feed row now changes to a new eligible site.
                collected, verified_week2 = self._run_web_week(ws, source_b, incremental=True)
                self.assertEqual(collected["records"], 1)
                cid_b = json.loads(
                    (ws / "cache/web/web-records.json").read_text("utf-8")
                )[0]["candidate_id"]
                self.assertNotEqual(cid_b, old_id)
                self.assertEqual(verified_week2["cache_reused"], 0)
                self.assertEqual(_DynamicWebVerifier.calls, [
                    {"candidate_id": cid_b, "url": "https://newformat.example.org"},
                ])
                self.assertEqual(weekly.stage_web_gate_merge(ws)["approved"], 1)
                meta = json.loads(meta_path.read_text("utf-8"))
                verified = json.loads(verified_path.read_text("utf-8"))
                meta_ids = [item["candidate_id"] for item in meta["items"]]
                result_ids = [row["candidate_id"] for row in verified["results"]]
                self.assertEqual(meta_ids.count(old_id), 1)
                self.assertEqual(meta_ids.count(cid_b), 1)
                self.assertEqual(result_ids.count(old_id), 1)
                self.assertEqual(result_ids.count(cid_b), 1)
                by_id = {item["candidate_id"]: item for item in meta["items"]}
                self.assertEqual(by_id[old_id]["bookSourceUrl"], "https://oldformat.example.org")
                self.assertEqual(by_id[cid_b]["bookSourceUrl"], "https://newformat.example.org")
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(check_output.main(["--base-dir", str(ws), "--write"]), 0)
                self.assertTrue(check_output.check(ws)["ok"])
                pub = candidates.verify_default_artifacts(ws, base)
                self.assertEqual(pub["existing_stock_count"], 86)
                self.assertEqual(pub["new_source_count"], 2)

                # Duplicate result IDs remain rejected by both gates.
                duplicate_results = copy.deepcopy(verified)
                duplicate_results["results"].append(copy.deepcopy(
                    next(row for row in duplicate_results["results"]
                         if row["candidate_id"] == cid_b)
                ))
                write_json(verified_path, duplicate_results)
                dup_check = check_output.check(ws)
                self.assertFalse(dup_check["ok"])
                self.assertTrue(any("duplicate verification result candidate_id" in e
                                    for e in dup_check["errors"]), dup_check)
                with self.assertRaisesRegex(ValueError, "DEFAULT_RESULT_DUPLICATE"):
                    candidates.verify_default_artifacts(ws, base)
                write_json(verified_path, verified)

                # Duplicate meta candidate IDs also remain rejected.
                duplicate_meta = copy.deepcopy(meta)
                duplicate_meta["items"][-1]["candidate_id"] = old_id
                write_json(meta_path, duplicate_meta)
                dup_meta_check = check_output.check(ws)
                self.assertFalse(dup_meta_check["ok"])
                self.assertTrue(any("duplicate meta candidate_id" in e
                                    for e in dup_meta_check["errors"]), dup_meta_check)
                with self.assertRaisesRegex(ValueError, "DEFAULT_META_ID_DUPLICATE"):
                    candidates.verify_default_artifacts(ws, base)
                write_json(meta_path, meta)
                self.assertTrue(check_output.check(ws)["ok"])
                self.assertTrue(candidates.verify_default_artifacts(ws, base)["existing_stock_preserved"])
            finally:
                os.chdir(old_cwd)

    def test_weekly_release_blocks_missing_result_for_retained_existing(self):
        import prepare_release

        with tempfile.TemporaryDirectory() as td:
            ws = self._workspace(Path(td))
            baseline = {
                "export": json.loads((ws / "dist/legado-free-text-sources.json").read_text("utf-8")),
                "meta": json.loads((ws / "dist/legado-free-text-sources.meta.json").read_text("utf-8")),
            }
            self._write_build_output(ws, {0: "failed"})
            results_path = ws / "reports/verification_results.json"
            doc = json.loads(results_path.read_text("utf-8"))
            victim = baseline["meta"]["items"][0]["candidate_id"]
            doc["results"] = [r for r in doc["results"] if r["candidate_id"] != victim]
            write_json(results_path, doc)
            old_cwd = os.getcwd()
            try:
                os.chdir(ws)
                with self.assertRaisesRegex(ValueError, "missing verification result for retained existing"):
                    prepare_release.prepare(
                        Path("reports/verification_results.json"), 86, baseline=baseline
                    )
            finally:
                os.chdir(old_cwd)


    def _offline_weekly_entry(self, ws: Path, root: Path, *, build, collect) -> int:
        import socket

        def direct_fixture(_self, source, *args, **kwargs):
            meta_doc = json.loads((ws / "dist/legado-free-text-sources.meta.json").read_bytes())
            row = next(x for x in meta_doc["items"]
                       if x["bookSourceUrl"] == source["bookSourceUrl"])
            return {
                "status": "passed", "access_path": "search",
                "started_at": "2026-12-26T00:00:00Z", "evidence": row["evidence"],
            }

        args = [
            "run", "--base-dir", str(ws), "--progress", str(root / "progress.json"),
            "--incremental", "--cache-max-age-hours", "192", "--scan-max-age-hours", "192",
            "--workers", "32", "--web-workers", "16", "--channel-workers", "2",
            "--failure-threshold", "3", "--failure-cooldown", "60",
            "--web-shards", "6", "--verify-shards", "6", "--max-total-concurrency", "12",
        ]
        with mock.patch("legado_audit.verifier.Verifier.verify", direct_fixture), \
             mock.patch.object(socket, "getaddrinfo", side_effect=AssertionError("offline")), \
             mock.patch.object(socket.socket, "connect", side_effect=AssertionError("offline")), \
             mock.patch.object(weekly, "stage_discover", return_value={"search_queries_ok": 1}), \
             mock.patch.object(weekly.audit_pipeline, "build_outputs", build), \
             mock.patch.object(weekly, "stage_web_collect", collect), \
             mock.patch.object(web_sources, "Verifier", _DynamicWebVerifier):
            with contextlib.redirect_stdout(io.StringIO()):
                return weekly.main(args)

    def _qa_dropped(self, ws: Path) -> dict[int, str]:
        from legado_audit.sites import site_key

        full = json.loads((ws / "dist/refresh-20261220/legado-free-text-sources.json").read_text("utf-8"))
        full_keys = {site_key(s["bookSourceUrl"]) for s in full}
        export0 = json.loads((ws / "dist/legado-free-text-sources.json").read_text("utf-8"))
        default_only = [i for i, s in enumerate(export0) if site_key(s["bookSourceUrl"]) not in full_keys]
        statuses = ("unsupported", "failed", "pending_review", "duplicate", "unverified")
        return dict(zip(default_only[:5], statuses))

    def test_prepare_release_rejects_duplicate_result_ids_any_order_or_status(self):
        import prepare_release

        watched = (
            "dist/legado-free-text-sources.json",
            "dist/legado-free-text-sources.meta.json",
            "SITES.md",
            "reports/verified_sources.json",
            "reports/verification_report.md",
            "reports/export_validation.json",
            "reports/public_feeds.json",
        )
        for mode in ("failed_then_passed", "passed_then_failed", "passed_then_passed", "failed_then_failed"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                ws = self._workspace(Path(td))
                baseline = {
                    "export": json.loads((ws / "dist/legado-free-text-sources.json").read_text("utf-8")),
                    "meta": json.loads((ws / "dist/legado-free-text-sources.meta.json").read_text("utf-8")),
                }
                dropped = self._qa_dropped(ws)
                self._write_build_output(ws, dropped)
                results_path = ws / "reports/verification_results.json"
                doc = json.loads(results_path.read_text("utf-8"))
                target_idx = next(i for i, row in enumerate(doc["results"]) if row["status"] == "passed")
                target = doc["results"][target_idx]["candidate_id"]
                self.assertEqual(target, "c_09db126ca67dc6a1")
                original = copy.deepcopy(doc["results"][target_idx])
                if mode == "failed_then_passed":
                    duplicate = copy.deepcopy(original)
                    duplicate["status"] = "failed"
                    doc["results"].insert(0, duplicate)
                elif mode == "passed_then_failed":
                    duplicate = copy.deepcopy(original)
                    duplicate["status"] = "failed"
                    doc["results"].append(duplicate)
                elif mode == "passed_then_passed":
                    doc["results"].append(copy.deepcopy(original))
                else:
                    doc["results"][target_idx]["status"] = "failed"
                    duplicate = copy.deepcopy(original)
                    duplicate["status"] = "failed"
                    doc["results"].append(duplicate)
                write_json(results_path, doc)
                before = {rel: (ws / rel).read_bytes() for rel in watched}
                old_cwd = os.getcwd()
                os.chdir(ws)
                try:
                    with self.assertRaisesRegex(
                        ValueError, f"DUPLICATE_VERIFICATION_RESULT_ID: {target}"
                    ):
                        prepare_release.prepare(
                            Path("reports/verification_results.json"), 86, baseline=baseline
                        )
                finally:
                    os.chdir(old_cwd)
                for rel, data in before.items():
                    self.assertEqual((ws / rel).read_bytes(), data, rel)

    def test_offline_weekly_entry_fails_closed_on_duplicates_and_normal_week_passes(self):
        import socket
        import subprocess

        watched = (
            "dist/legado-free-text-sources.json",
            "dist/legado-free-text-sources.meta.json",
            "SITES.md",
            "reports/verified_sources.json",
            "reports/verification_report.md",
            "reports/export_validation.json",
            "reports/public_feeds.json",
        )
        for mode in ("failed_then_passed", "passed_then_failed", "passed_then_passed", "failed_then_failed"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                ws, base = self._web_fixture(root)
                dropped = self._qa_dropped(ws)
                captured = {}

                def build(**kwargs):
                    self._write_build_output(ws, dropped)
                    results_path = ws / "reports/verification_results.json"
                    doc = json.loads(results_path.read_text("utf-8"))
                    target_idx = next(i for i, row in enumerate(doc["results"]) if row["status"] == "passed")
                    target = doc["results"][target_idx]["candidate_id"]
                    self.assertEqual(target, "c_09db126ca67dc6a1")
                    original = copy.deepcopy(doc["results"][target_idx])
                    if mode == "failed_then_passed":
                        duplicate = copy.deepcopy(original)
                        duplicate["status"] = "failed"
                        doc["results"].insert(0, duplicate)
                    elif mode == "passed_then_failed":
                        duplicate = copy.deepcopy(original)
                        duplicate["status"] = "failed"
                        doc["results"].append(duplicate)
                    elif mode == "passed_then_passed":
                        doc["results"].append(copy.deepcopy(original))
                    else:
                        doc["results"][target_idx]["status"] = "failed"
                        duplicate = copy.deepcopy(original)
                        duplicate["status"] = "failed"
                        doc["results"].append(duplicate)
                    write_json(results_path, doc)
                    captured["before_release"] = {rel: (ws / rel).read_bytes() for rel in watched}
                    return {"report": {"summary": {}}}

                web_source = sample_source("周入口新站", f"https://{mode.replace('_', '-')}.example.org")

                def collect(_root, **kwargs):
                    return web_sources.collect(
                        "web", ws,
                        client=FeedFakeClient(lambda url, _n: feed_response(
                            [web_source] if url == web_sources.FEEDS[0] else []
                        )),
                    )

                rc = self._offline_weekly_entry(ws, root, build=build, collect=collect)
                self.assertNotEqual(rc, 0, mode)
                progress = json.loads((root / "progress.json").read_text("utf-8"))
                self.assertEqual(progress["status"], "failed")
                self.assertEqual(progress["failed_stage"], "release")
                for rel, data in captured["before_release"].items():
                    self.assertEqual((ws / rel).read_bytes(), data, f"{mode}:{rel}")

        # Normal weekly entry: one retained existing non-passed stock + one web addition.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws, base = self._web_fixture(root)
            dropped = self._qa_dropped(ws)
            one_dropped = {next(iter(dropped)): "failed"}
            web_source = sample_source("正常周新增", "https://normal-week.example.org")

            def build_normal(**kwargs):
                self._write_build_output(ws, one_dropped)
                return {"report": {"summary": {}}}

            def collect_normal(_root, **kwargs):
                return web_sources.collect(
                    "web", ws,
                    client=FeedFakeClient(lambda url, _n: feed_response(
                        [web_source] if url == web_sources.FEEDS[0] else []
                    )),
                )

            rc = self._offline_weekly_entry(ws, root, build=build_normal, collect=collect_normal)
            self.assertEqual(rc, 0)
            progress = json.loads((root / "progress.json").read_text("utf-8"))
            self.assertEqual(progress["status"], "ok")
            raw_results = json.loads(
                (ws / "reports/verification_results.json").read_text("utf-8")
            )["results"]
            raw_ids = [row["candidate_id"] for row in raw_results]
            self.assertEqual(len(raw_ids), len(set(raw_ids)))
            self.assertEqual(len(raw_ids), 86)
            export = json.loads((ws / "dist/legado-free-text-sources.json").read_text("utf-8"))
            meta = json.loads((ws / "dist/legado-free-text-sources.meta.json").read_text("utf-8"))
            verified = json.loads((ws / "reports/verified_sources.json").read_text("utf-8"))
            self.assertEqual(len(export), 87)
            meta_ids = [item["candidate_id"] for item in meta["items"]]
            result_ids = [row["candidate_id"] for row in verified["results"]]
            self.assertEqual(len(meta_ids), len(set(meta_ids)))
            self.assertEqual(len(result_ids), len(set(result_ids)))
            # Find retained stock via verified result marker and meta marker.
            retained = [row for row in verified["results"] if row.get("retained_existing") is True]
            self.assertEqual(len(retained), 1)
            self.assertEqual(retained[0]["status"], "failed")
            retained_id = retained[0]["candidate_id"]
            retained_meta = next(item for item in meta["items"] if item["candidate_id"] == retained_id)
            self.assertIs(retained_meta.get("retained_existing"), True)
            self.assertEqual(retained_meta.get("current_status"), "failed")
            added = next(row for row in verified["results"]
                         if row["candidate_id"] not in raw_ids)
            self.assertEqual(added["status"], "passed")
            added_meta = next(item for item in meta["items"] if item["candidate_id"] == added["candidate_id"])
            self.assertEqual(added_meta["bookSourceUrl"], "https://normal-week.example.org")
            with mock.patch.object(socket, "getaddrinfo", side_effect=AssertionError("offline")), \
                 mock.patch.object(socket.socket, "connect", side_effect=AssertionError("offline")):
                check = subprocess.run(
                    [sys.executable, "-B", "tools/check_output.py", "--base-dir", str(ws), "--write"],
                    cwd=ROOT, text=True, encoding="utf-8", capture_output=True,
                )
                verify_out = root / "verify.json"
                verify = subprocess.run(
                    [sys.executable, "-B", "tools/legado_candidates.py", "verify-default-artifacts",
                     "--source-dir", str(ws), "--base-dir", str(base), "--output", str(verify_out)],
                    cwd=ROOT, text=True, encoding="utf-8", capture_output=True,
                )
            self.assertEqual(check.returncode, 0, check.stderr)
            self.assertEqual(verify.returncode, 0, verify.stderr)
            pub = json.loads(verify_out.read_text("utf-8"))
            self.assertTrue(pub["existing_stock_preserved"])
            self.assertEqual(pub["existing_stock_count"], 86)
            self.assertEqual(pub["new_source_count"], 1)


class BoundedPerformanceTests(unittest.TestCase):
    def test_discover_bounded_concurrency_preserves_order_coverage_and_isolates_failures(self):
        items = [
            {"full_name": f"owner/repo-{index}", "html_url": f"https://github.com/owner/repo-{index}",
             "description": "legado 书源", "default_branch": "main", "size": 100 + index,
             "stargazers_count": 100 - index, "pushed_at": "2026-12-20T00:00:00Z",
             "updated_at": "2026-12-20T00:00:00Z", "topics": ["legado"]}
            for index in range(6)
        ]
        lock = threading.Lock()
        active = [0]
        peak = [0]
        seen_limiters = []
        seen_breakers = []
        seen_nested = []
        calls = []

        def fake_search(path, queries, refresh=False, sleep_sec=7.0):
            return {"mode": "repositories", "queries": {
                q: {"q": q, "ok": True, "status": 200, "items": items if i == 0 else []}
                for i, q in enumerate(queries)
            }}

        def fake_scan(root_p, repo_meta, extracted_by_key=None, refresh=False, log=None):
            fn = repo_meta["full_name"]
            runtime = discover_mod._current_runtime()
            with lock:
                calls.append(fn)
                active[0] += 1
                peak[0] = max(peak[0], active[0])
                seen_limiters.append(runtime.get("limiter"))
                seen_breakers.append(runtime.get("breaker"))
                seen_nested.append(runtime.get("nested_workers"))
            time.sleep(0.03)
            with lock:
                active[0] -= 1
            if fn.endswith("repo-2"):
                raise RuntimeError("SIMULATED_SENSITIVE_EXCEPTION_TEXT")
            fspec = {
                "repo": fn, "file": "sources.json", "url": f"https://raw.example/{fn}",
                "retrieved_at": discover_mod.utc_now(), "license": "MIT",
                "sources": [sample_source(name=fn, url=f"https://{fn.split('/')[1]}.example")],
                "dedup_new": True, "scan_method": "codeload_tarball",
            }
            if extracted_by_key is not None:
                extracted_by_key[(fn, "sources.json")] = fspec
            now = discover_mod.utc_now()
            return {
                "repo": fn, "status": "sources_found", "method": "codeload_tarball",
                "scanned_at": now, "retrieved_at": now,
                "files_with_sources": [{"path": "sources.json", "count": 1,
                                        "url": fspec["url"], "retrieved_at": now}],
                "sources_total": 1, "files_ok": 1, "entries": [], "skipped": {},
            }

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(discover_mod, "github_search", side_effect=fake_search), \
             mock.patch.object(discover_mod, "scan_repo_tarball", side_effect=fake_scan), \
             contextlib.redirect_stdout(io.StringIO()):
            root = Path(td)
            limiter = discover_mod.HostRateLimiter(0.0)
            breaker = discover_mod.HostCircuitBreaker(2, 60.0)
            manifest = discover_mod.discover(
                str(root), refresh=False, incremental=False, scan_workers=3,
                limiter=limiter, breaker=breaker, search_sleep=0.0,
            )
            extracted = json.loads(
                (root / "cache/discovery/extracted_sources.json").read_text("utf-8")
            )
            scan_cache_exists = [
                discover_mod._scan_cache_path(root, f"owner/repo-{index}").is_file()
                for index in range(6)
            ]
        self.assertGreater(peak[0], 1)
        self.assertLessEqual(peak[0], 3)
        self.assertEqual(len(set(id(x) for x in seen_limiters)), 1)
        self.assertEqual(len(set(id(x) for x in seen_breakers)), 1)
        self.assertIs(seen_limiters[0], limiter)
        self.assertIs(seen_breakers[0], breaker)
        self.assertEqual(seen_nested, [1] * 6)
        self.assertEqual(len(calls), 6)
        expected_order = [item["full_name"] for item in items]
        self.assertEqual([r["repo"] for r in manifest["repositories"]], expected_order)
        by_repo = {r["repo"]: r for r in manifest["repositories"]}
        self.assertEqual(by_repo["owner/repo-2"]["disposition"], "failed")
        self.assertEqual(by_repo["owner/repo-2"]["disposition_reason"], "scan_worker_exception")
        self.assertNotIn("SIMULATED_SENSITIVE_EXCEPTION_TEXT", json.dumps(manifest))
        for index in (0, 1, 3, 4, 5):
            self.assertEqual(by_repo[f"owner/repo-{index}"]["disposition"], "sources_found")
        self.assertEqual(
            [f["repo"] for f in extracted["files"]],
            [f"owner/repo-{index}" for index in (0, 1, 3, 4, 5)],
        )
        self.assertEqual(scan_cache_exists, [True] * 6)

    def test_open_circuit_breaker_defers_without_network_and_collect_bounds_orders_feeds(self):
        breaker = discover_mod.HostCircuitBreaker(1, 60.0)
        breaker.record_failure("https://api.github.com/repos/blocked/example")
        deferred = discover_mod.http_request(
            "https://api.github.com/repos/blocked/example", breaker=breaker,
        )
        self.assertFalse(deferred["ok"])
        self.assertEqual(deferred["error_type"], "host_deferred")
        self.assertEqual(deferred["attempts"], 0)

        urls = [f"https://feed{i}.example/list.json" for i in range(1, 9)]
        lock = threading.Lock()
        active = [0]
        peak = [0]

        class BoundedClient:
            def __init__(self):
                self.request_count = 0

            def fetch(self, url):
                with lock:
                    self.request_count += 1
                    active[0] += 1
                    peak[0] = max(peak[0], active[0])
                time.sleep(0.03)
                with lock:
                    active[0] -= 1
                if url == urls[1]:
                    raise RuntimeError("secret-feed-url-token")
                if url == urls[2]:
                    return _FakeResponse(ok=False, status=500, error_type="http_error")
                return _FakeResponse(
                    ok=True, status=200,
                    body=json.dumps([sample_source(
                        "源" + url.rsplit("/", 2)[1], "https://" + url.split("//", 1)[1].split(".")[0] + ".example"
                    )], ensure_ascii=False).encode("utf-8"),
                )

        class _FakeResponse:
            def __init__(self, ok=True, status=200, body=b"", error_type="", truncated=False):
                self.ok = ok
                self.status = status
                self.body = body
                self.error_type = error_type
                self.truncated = truncated

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(web_sources, "FEEDS", urls), \
             contextlib.redirect_stdout(io.StringIO()):
            root = Path(td)
            client = BoundedClient()
            result = web_sources.collect(
                "web", root, client=client, feed_workers=4,
                slots=threading.BoundedSemaphore(2),
            )
            audit = json.loads((root / "cache/web/web-feeds.json").read_text("utf-8"))
            records = json.loads((root / "cache/web/web-records.json").read_text("utf-8"))
        self.assertGreater(peak[0], 1)
        self.assertLessEqual(peak[0], 2)
        self.assertEqual([row["url"] for row in audit], urls)
        # A raised exception and an ok=False response are isolated per feed as
        # request_failed without stopping or reordering other feeds.
        self.assertEqual(audit[1]["outcome"], "request_failed")
        self.assertEqual(audit[2]["outcome"], "request_failed")
        self.assertEqual(audit[1]["error_type"], "RuntimeError")
        self.assertEqual([r["source_url"] for r in records],
                         [urls[i] for i in (0, 3, 4, 5, 6, 7)])
        self.assertEqual(result["requests"], 8)
        self.assertEqual(result["failed_feeds"], 2)
        self.assertEqual(result["records"], 6)
        self.assertNotIn("secret-feed-url-token", json.dumps(result))
        self.assertNotIn("secret-feed-url-token", json.dumps(audit))


if __name__ == "__main__":
    unittest.main()
