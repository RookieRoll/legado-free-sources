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
from unittest import mock
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import discover as discover_mod  # noqa: E402
import legado_weekly as weekly  # noqa: E402
import web_sources  # noqa: E402
from legado_audit import pipeline  # noqa: E402
from legado_audit.cache import (  # noqa: E402
    cache_entry_fresh, rule_digest, sanitize_cached_result,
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
    def test_feed_cache_ttl_config_tamper_missing_integrity_zero_request_warm(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache_dir = root / "cache/web"
            cache_dir.mkdir(parents=True)
            url = web_sources.FEEDS[0]
            now_dt = datetime.now(timezone.utc)
            ts = now_dt.isoformat()
            feeds = [{"url": item, "title": "", "status": 200,
                      "count": 1 if item == url else 0,
                      "retrieved_at": ts, "truncated": False,
                      "size": 10 if item == url else 0}
                     for item in web_sources.FEEDS]
            cid = "web_" + hashlib.sha256(f"{url}:0".encode()).hexdigest()[:16]
            parsed = urlsplit(url)
            records = [{"candidate_id": cid, "source": sample_source(),
                        "repo": parsed.hostname, "source_url": url, "file": parsed.path,
                        "raw_index": 0, "retrieved_at": ts, "dedup_new": True}]
            web_sources.write_feed_cache(cache_dir, "web", feeds, records,
                                         written_at_epoch=now_dt.timestamp())
            feeds_path = cache_dir / "web-feeds.json"
            records_path = cache_dir / "web-records.json"
            self.assertTrue(web_sources._feed_cache_fresh(
                feeds_path, records_path, 24.0, now_epoch=now_dt.timestamp()))
            self.assertFalse(web_sources._feed_cache_fresh(
                feeds_path, records_path, 0.0, now_epoch=now_dt.timestamp()))

            # TTL expiry is anchored by the cache metadata write time.
            old_epoch = now_dt.timestamp() - 30 * 3600
            web_sources.write_feed_cache(cache_dir, "web", feeds, records,
                                         written_at_epoch=old_epoch)
            self.assertFalse(web_sources._feed_cache_fresh(
                feeds_path, records_path, 24.0, now_epoch=now_dt.timestamp()))

            web_sources.write_feed_cache(cache_dir, "web", feeds, records,
                                         written_at_epoch=now_dt.timestamp())
            # Missing cache file invalidates.
            original_records = records_path.read_text("utf-8")
            records_path.unlink()
            self.assertFalse(web_sources._feed_cache_fresh(
                feeds_path, records_path, 24.0, now_epoch=now_dt.timestamp()))
            records_path.write_text(original_records, encoding="utf-8")
            # Config/rule list change invalidates via digest.
            with mock.patch.object(web_sources, "FEEDS",
                                   web_sources.FEEDS + ["https://new.example/feed"]):
                self.assertFalse(web_sources._feed_cache_fresh(
                    feeds_path, records_path, 24.0, now_epoch=now_dt.timestamp()))
            # Tampered records/count/provenance invalidates.
            tampered = json.loads(original_records)
            tampered[0]["candidate_id"] = "web_" + "0" * 16
            records_path.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
            self.assertFalse(web_sources._feed_cache_fresh(
                feeds_path, records_path, 24.0, now_epoch=now_dt.timestamp()))
            records_path.write_text(original_records, encoding="utf-8")
            meta_path = cache_dir / "web-cache-meta.json"
            meta = json.loads(meta_path.read_text("utf-8"))
            meta_path.unlink()
            self.assertFalse(web_sources._feed_cache_fresh(
                feeds_path, records_path, 24.0, now_epoch=now_dt.timestamp()))
            meta_path.write_text(json.dumps(meta), encoding="utf-8")
            self.assertTrue(web_sources._feed_cache_fresh(
                feeds_path, records_path, 24.0, now_epoch=now_dt.timestamp()))
            # A non-200 feed entry is not reusable across runs: the next run retries.
            failed_feeds = [dict(item) for item in feeds]
            failed_feeds[0].update(status=503, count=0)
            meta_path.write_text(json.dumps(meta), encoding="utf-8")
            write_json(feeds_path, failed_feeds)
            write_json(records_path, [])
            self.assertFalse(web_sources._feed_cache_fresh(
                feeds_path, records_path, 24.0, now_epoch=now_dt.timestamp()))

    def test_collect_all_runs_channels_in_bounded_parallel_with_shared_limiter(self):
        active = []
        peak = [0]
        lock = threading.Lock()
        seen_limiters = []

        def fake_collect(group, base_dir=".", *, max_age_hours=0.0, client=None,
                         limiter=None, breaker=None, failure_threshold=3,
                         failure_cooldown=60.0):
            with lock:
                active.append(group)
                peak[0] = max(peak[0], len(active))
                seen_limiters.append(limiter)
            time.sleep(0.05)
            with lock:
                active.remove(group)
            return {"group": group, "cached": False, "requests": 2, "records": 3,
                    "elapsed_sec": 0.05}

        with mock.patch.object(web_sources, "collect", side_effect=fake_collect):
            result = web_sources.collect_all("/tmp/unused", groups=("web", "miao"),
                                             workers=2, max_age_hours=24)
        self.assertEqual(result["requests"], 4)
        self.assertEqual(result["records"], 6)
        self.assertEqual(result["cached_groups"], 0)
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
