#!/usr/bin/env python3
"""Deterministic offline benchmark for weekly cold/serial/168h-warm comparisons.

Uses only synthetic fixtures and local fake transports; never sends network
requests.  The output compares stage elapsed time, request counts, ordering,
coverage and filter/verification outcomes.  Speedups are synthetic small-sample
measurements only and are not a claim about production GitHub Actions runtime.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
import sys

if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import discover as discover_mod  # noqa: E402
import web_sources  # noqa: E402
from legado_audit import pipeline  # noqa: E402
from legado_audit.verifier import VerifyConfig  # noqa: E402


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def _source(name: str, url: str) -> dict:
    return {
        "bookSourceName": name, "bookSourceUrl": url, "bookSourceGroup": "测试",
        "bookSourceType": 0, "enabled": True, "enabledExplore": True,
        "searchUrl": "/search?q={{key}}",
        "ruleSearch": {"bookList": "div.item", "name": "h1", "bookUrl": "a@href"},
        "ruleToc": {"chapterList": "li a"},
        "ruleContent": {"content": "article"},
    }


def _evidence() -> dict:
    return {
        "access_path": "search", "book_title": "测试小说", "author": "作者",
        "book_url": "https://newbook.org/book/1", "toc_url": "https://newbook.org/book/1/all",
        "chapter_count": 20, "toc_extra_pages": 0, "sampled_indices": [0, 19],
        "samples": [
            {"chapter_index": 0, "final_url": "https://newbook.org/c/1", "ok": True,
             "chars": 500, "cjk": 300, "sha256": "a" * 64},
            {"chapter_index": 19, "final_url": "https://newbook.org/c/2", "ok": True,
             "chars": 520, "cjk": 320, "sha256": "b" * 64},
        ],
    }


def _bench_discover(repo_count: int = 9, latency: float = 0.06) -> dict:
    items = [
        {"full_name": f"owner/bench-{index}", "html_url": f"https://github.com/owner/bench-{index}",
         "description": "legado 书源", "default_branch": "main", "size": 100 + index,
         "stargazers_count": 100 - index, "pushed_at": "2026-12-20T00:00:00Z",
         "updated_at": "2026-12-20T00:00:00Z", "topics": ["legado"]}
        for index in range(repo_count)
    ]

    def fake_search(path, queries, refresh=False, sleep_sec=7.0):
        return {"mode": "repositories", "queries": {
            q: {"q": q, "ok": True, "status": 200, "items": items if i == 0 else []}
            for i, q in enumerate(queries)
        }}

    def run(workers: int) -> dict:
        calls = []
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(discover_mod, "github_search", side_effect=fake_search):
            root = Path(td)

            def fake_scan(root_p, repo_meta, extracted_by_key=None, refresh=False, log=None):
                fn = repo_meta["full_name"]
                calls.append(fn)
                time.sleep(latency)
                fspec = {
                    "repo": fn, "file": "sources.json", "url": f"https://raw.example/{fn}",
                    "retrieved_at": "2026-12-25T00:00:00Z", "license": "MIT",
                    "sources": [_source(fn, f"https://{fn.split('/')[1]}.example")],
                    "dedup_new": True, "scan_method": "codeload_tarball",
                }
                if extracted_by_key is not None:
                    extracted_by_key[(fn, "sources.json")] = fspec
                return {
                    "repo": fn, "status": "sources_found", "method": "codeload_tarball",
                    "scanned_at": "2026-12-25T00:00:00Z", "retrieved_at": "2026-12-25T00:00:00Z",
                    "files_with_sources": [{"path": "sources.json", "count": 1,
                                            "url": fspec["url"],
                                            "retrieved_at": "2026-12-25T00:00:00Z"}],
                    "sources_total": 1, "files_ok": 1, "entries": [], "skipped": {},
                }

            started = time.perf_counter()
            with mock.patch.object(discover_mod, "scan_repo_tarball", side_effect=fake_scan), \
                 contextlib.redirect_stdout(io.StringIO()):
                manifest = discover_mod.discover(
                    str(root), refresh=False, incremental=False, scan_workers=workers,
                    limiter=discover_mod.HostRateLimiter(0.0), search_sleep=0.0,
                )
            elapsed = time.perf_counter() - started
            extracted = json.loads(
                (root / "cache/discovery/extracted_sources.json").read_text("utf-8")
            )["files"]
        summary = manifest["discovery_summary"]
        return {
            "elapsed_sec": round(elapsed, 3),
            "requests": len(calls),
            "repository_order": [r["repo"] for r in manifest["repositories"]],
            "dispositions": {r["repo"]: r["disposition"] for r in manifest["repositories"]},
            "coverage": {
                "selected": summary["new_repos_selected"],
                "sources_found": summary["new_repos_sources_found"],
                "new_book_source_entries": summary["new_book_source_entries"],
            },
            "extracted_order": [f["repo"] for f in extracted],
        }

    serial = run(1)
    parallel = run(3)
    identical = all(serial[key] == parallel[key] for key in (
        "requests", "repository_order", "dispositions", "coverage", "extracted_order",
    ))
    return {
        "serial": serial, "parallel": parallel, "same_input_outputs_identical": identical,
        "synthetic_speedup": round(serial["elapsed_sec"] / parallel["elapsed_sec"], 2)
        if parallel["elapsed_sec"] else None,
    }


class _FakeResponse:
    def __init__(self, ok=True, status=200, body=b"", error_type="", truncated=False):
        self.ok = ok
        self.status = status
        self.body = body
        self.error_type = error_type
        self.truncated = truncated


def _bench_collect(feeds_per_host: int = 3, host_count: int = 4,
                   latency: float = 0.05) -> dict:
    urls = [
        f"https://feed-{host}.example/list-{index}.json"
        for host in range(host_count) for index in range(feeds_per_host)
    ]

    def run(feed_workers: int) -> dict:
        limiter = web_sources.HostRateLimiter(0.01)
        lock = threading.Lock()

        class Client:
            def __init__(self):
                self.request_count = 0

            def fetch(self, url):
                hold = limiter.acquire(url)
                try:
                    with lock:
                        self.request_count += 1
                    time.sleep(latency)
                    slug = url.split("//", 1)[1].split(".", 1)[0]
                    return _FakeResponse(
                        body=json.dumps([_source("源-" + slug, f"https://{slug}.example")],
                                        ensure_ascii=False).encode("utf-8")
                    )
                finally:
                    hold.release()

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(web_sources, "FEEDS", urls), \
             contextlib.redirect_stdout(io.StringIO()):
            root = Path(td)
            started = time.perf_counter()
            result = web_sources.collect(
                "web", root, client=Client(), feed_workers=feed_workers,
            )
            elapsed = time.perf_counter() - started
            audit = json.loads((root / "cache/web/web-feeds.json").read_text("utf-8"))
            records = json.loads((root / "cache/web/web-records.json").read_text("utf-8"))
        return {
            "elapsed_sec": round(elapsed, 3),
            "requests": result["requests"],
            "audit_order": [row["url"] for row in audit],
            "outcomes": [row["outcome"] for row in audit],
            "record_order": [(r["candidate_id"], r["source_url"]) for r in records],
            "coverage": {"feeds": result["feeds"], "records": result["records"],
                         "ok_feeds": result["ok_feeds"]},
        }

    serial = run(1)
    parallel = run(4)
    identical = all(serial[key] == parallel[key] for key in (
        "requests", "audit_order", "outcomes", "record_order", "coverage",
    ))
    return {
        "serial": serial, "parallel": parallel, "same_input_outputs_identical": identical,
        "synthetic_speedup": round(serial["elapsed_sec"] / parallel["elapsed_sec"], 2)
        if parallel["elapsed_sec"] else None,
        "shared_host_rate_limit": "same-host requests serialized by shared HostRateLimiter",
    }


def _prescreen_root(root: Path) -> None:
    (root / "dist").mkdir(parents=True, exist_ok=True)
    (root / "tools").mkdir(parents=True, exist_ok=True)
    _write_json(root / "dist/legado-free-text-sources.meta.json", {"items": []})
    (root / "tools/excluded_sites.txt").write_text("", encoding="utf-8")
    cache = root / "cache/web"
    cache.mkdir(parents=True, exist_ok=True)
    records = [
        {"candidate_id": f"web_{index}", "source": _source(f"站{index}", f"https://web-{index}.org"),
         "repo": f"feed-{index}.example", "source_url": f"https://feed-{index}.example/list",
         "file": "/list", "raw_index": 0, "retrieved_at": "2026-12-25T00:00:00Z",
         "dedup_new": True}
        for index in range(6)
    ]
    _write_json(cache / "web-feeds.json", [])
    _write_json(cache / "miao-feeds.json", [])
    _write_json(cache / "web-records.json", records)
    _write_json(cache / "miao-records.json", [])


class _BenchWebVerifier:
    calls: list = []

    def __init__(self, config, http_client):
        self.http = http_client

    def verify(self, source, source_id="", source_meta=None):
        type(self).calls.append(source_id)
        time.sleep(0.02)
        self.http.request_count = getattr(self.http, "request_count", 0) + 1
        return {
            "status": "passed", "category": "ok", "reason_code": "passed", "reason": "ok",
            "access_path": "search", "evidence": _evidence(),
            "started_at": "2026-12-25T00:00:00Z", "elapsed_sec": 0.02,
            "http_stats": {"requests": 1, "errors": 0},
        }


class _BenchPipelineVerifier:
    calls: list = []

    def __init__(self, config, http_client):
        pass

    def verify(self, source, source_id="", source_meta=None):
        type(self).calls.append(source_id)
        time.sleep(0.02)
        return {
            "candidate_id": source_id, "name": source.get("bookSourceName"),
            "bookSourceUrl": source.get("bookSourceUrl"),
            "started_at": "2026-12-25T00:00:00Z", "elapsed_sec": 0.02,
            "status": "passed", "category": "ok", "reason_code": "passed", "reason": "ok",
            "access_path": "search", "steps": {"search": {"status": "ok"}},
            "evidence": _evidence(), "http_stats": {"requests": 1, "errors": 0},
        }


def _run_web_prescreen(root: Path, reuse: bool) -> dict:
    with mock.patch.object(web_sources, "Verifier", _BenchWebVerifier):
        result = web_sources.verify_new(
            reuse=reuse, base_dir=str(root), cache_max_age_hours=192.0, workers=1,
        )
    return {
        "requests": result["statistics"]["requests"],
        "verified_this_run": result["statistics"]["verified_this_run"],
        "cache_reused": result["statistics"]["cache_reused"],
        "retained": result["statistics"]["retained"],
        "candidate_order": [m["candidate_id"] for _, m in result["rows"]],
    }


def _run_pipeline_prescreen(root: Path, pending: list, refresh: bool) -> dict:
    sites = {}
    for rec in pending:
        sites.setdefault(rec["site_key"], {"pending": []})["pending"].append(rec)
    cfg = VerifyConfig(timeout=5, max_retries=0, host_min_interval=0.5)
    with mock.patch.object(pipeline, "Verifier", _BenchPipelineVerifier):
        result = pipeline.run_verification(
            sorted(sites), sites, pending, str(root), cfg, workers=1,
            refresh=refresh, cache_max_age_hours=192.0,
        )
    return {
        "requests": result["requests"],
        "cached_reused": result["cached_reused"],
        "candidate_order": list(result["results"].keys()),
        "statuses": {cid: res["status"] for cid, res in result["results"].items()},
    }


def _bench_prescreen() -> dict:
    with tempfile.TemporaryDirectory() as cold_td, tempfile.TemporaryDirectory() as warm_td:
        cold = Path(cold_td)
        warm = Path(warm_td)
        for root in (cold, warm):
            _prescreen_root(root)
        pending = [
            {
                "candidate_id": f"c_{index}", "site_key": f"site-{index}.org",
                "source": _source(f"候选{index}", f"https://site-{index}.org"),
                "repo": "bench/repo", "file": "candidates.json",
                "source_url": "https://raw.example/candidates.json", "license": "MIT",
            }
            for index in range(8)
        ]
        _BenchWebVerifier.calls = []
        _BenchPipelineVerifier.calls = []
        started = time.perf_counter()
        web_cold = _run_web_prescreen(cold, reuse=False)
        pipeline_cold = _run_pipeline_prescreen(cold, pending, refresh=False)
        cold_elapsed = time.perf_counter() - started
        web_cold_calls = len(_BenchWebVerifier.calls)
        pipeline_cold_calls = len(_BenchPipelineVerifier.calls)
        self_checks = {
            "cold_all_verified": (
                web_cold["verified_this_run"] == 6 and web_cold["cache_reused"] == 0
                and web_cold["requests"] == 6
                and pipeline_cold["cached_reused"] == 0
                and len(_BenchPipelineVerifier.calls) == 8
                and all(result == "passed" for result in pipeline_cold["statuses"].values())
            )
        }

        # Simulate a fresh checkout 168 hours later restoring ONLY the two
        # sanitized pre-screen files; no scan/tree/directory cache is copied.
        cold_stamp = time.time()
        restored_epoch = cold_stamp - 168 * 3600
        (warm / "cache/verification").mkdir(parents=True, exist_ok=True)
        verification = json.loads(
            (cold / "cache/verification/results.json").read_text("utf-8")
        )
        for entry in verification.values():
            entry["verified_at_epoch"] = restored_epoch
        _write_json(warm / "cache/verification/results.json", verification)
        attempts = []
        for line in (cold / "cache/web/attempts.jsonl").read_text("utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            for entry in row.values():
                entry["verified_at_epoch"] = restored_epoch
            attempts.append(json.dumps(row, ensure_ascii=False))
        (warm / "cache/web/attempts.jsonl").write_text(
            "\n".join(attempts) + "\n", encoding="utf-8"
        )
        def _verification_stamps(root: Path) -> dict:
            doc = json.loads((root / "cache/verification/results.json").read_text("utf-8"))
            return {cid: entry.get("verified_at_epoch") for cid, entry in doc.items()}

        def _attempt_stamps(root: Path) -> dict:
            stamps = {}
            for line in (root / "cache/web/attempts.jsonl").read_text("utf-8").splitlines():
                if not line.strip():
                    continue
                for cid, entry in json.loads(line).items():
                    stamps[cid] = entry.get("verified_at_epoch")
            return stamps

        verification_before = _verification_stamps(warm)
        attempts_before = _attempt_stamps(warm)

        started = time.perf_counter()
        web_warm = _run_web_prescreen(warm, reuse=True)
        pipeline_warm = _run_pipeline_prescreen(warm, pending, refresh=False)
        warm_elapsed = time.perf_counter() - started
        warm_new_calls = (len(_BenchWebVerifier.calls) - web_cold_calls
                          + len(_BenchPipelineVerifier.calls) - pipeline_cold_calls)
        ttl_extended = (
            _verification_stamps(warm) != verification_before
            or _attempt_stamps(warm) != attempts_before
        )
        same_web = (
            web_cold["candidate_order"] == web_warm["candidate_order"]
            and web_cold["retained"] == web_warm["retained"]
        )
        same_pipeline = (
            pipeline_cold["candidate_order"] == pipeline_warm["candidate_order"]
            and pipeline_cold["statuses"] == pipeline_warm["statuses"]
        )
        return {
            "cold": {
                "elapsed_sec": round(cold_elapsed, 3),
                "web": web_cold, "pipeline": pipeline_cold,
                "web_verifier_calls": web_cold_calls,
                "pipeline_verifier_calls": pipeline_cold_calls,
            },
            "warm_168h_restore_only_two_files": {
                "elapsed_sec": round(warm_elapsed, 3),
                "web": web_warm, "pipeline": pipeline_warm,
                "new_verifier_calls": warm_new_calls,
                "restored_cache_ttl_extended": ttl_extended,
            },
            "order_and_filter_results_identical": same_web and same_pipeline,
            "restored_files": ["cache/verification/results.json", "cache/web/attempts.jsonl"],
            "self_checks": self_checks,
        }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--pretty", action="store_true")
    args = parser.parse_args(argv)
    result = {
        "schema_version": 1,
        "kind": "legado-weekly-offline-benchmark",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "network_access": False,
        "note": "Synthetic fixtures/fake transports only; elapsed speedups are local small-sample simulations, not online GitHub Actions claims.",
        "discover": _bench_discover(),
        "web_collect": _bench_collect(),
        "prescreen_cold_vs_168h_warm": _bench_prescreen(),
    }
    result["ok"] = bool(
        result["discover"]["same_input_outputs_identical"]
        and result["web_collect"]["same_input_outputs_identical"]
        and result["prescreen_cold_vs_168h_warm"]["order_and_filter_results_identical"]
        and all(result["prescreen_cold_vs_168h_warm"]["self_checks"].values())
        and not result["prescreen_cold_vs_168h_warm"]["warm_168h_restore_only_two_files"]["restored_cache_ttl_extended"]
        and result["prescreen_cold_vs_168h_warm"]["warm_168h_restore_only_two_files"]["new_verifier_calls"] == 0
    )
    text = json.dumps(result, ensure_ascii=False, indent=2 if args.pretty else None)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8", newline="\n")
    print(text)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
