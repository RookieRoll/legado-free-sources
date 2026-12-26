#!/usr/bin/env python3
"""Staged weekly collection with safe incremental caches and progress telemetry.

This orchestrator runs the existing discovery, verification and public-feed
tools as bounded independent channels.  Every stage records only sanitized
timing/counts so a long weekly run can be diagnosed without uploading raw
rules, page bodies or private data.  Production validation is engine-less
(Python HTTP + declarative rules, one reproducible random chapter standard) and
never depends on the Android engine/APK/emulator/JS runtime/LegadoParser; the
historical official-engine workflow remains reference-only.  It never publishes
subscriptions; publication stays in the separate schedule-only publish job.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import discover  # noqa: E402
import legado_automation as automation  # noqa: E402
import prepare_release  # noqa: E402
import web_sources  # noqa: E402
from legado_audit import pipeline as audit_pipeline  # noqa: E402
from legado_audit.cache import DEFAULT_CACHE_MAX_AGE_HOURS  # noqa: E402

DEFAULT_SCAN_MAX_AGE_HOURS = 192.0
WEEKLY_BASELINE_PATH = "cache/weekly-default-baseline.json"
# Fixed prefilter seed for candidate queue metadata only; current-round
# lightweight execution uses the plan-date seed and revalidates every candidate.
WEEKLY_PREFILTER_SAMPLING_SEED = "20261224"
PROGRESS_KIND = "legado-weekly-progress"
STAGE_ORDER = (
    "discover", "build", "release", "web_collect", "web_verify", "web_gate_merge",
)
# Cross-run cache allowlist: sanitized rule-level pre-screen results only.
# Feed lists/records, raw discovery rules/extracted payloads, scan trees and
# search metadata are never restored from a prior week; when safe reuse data is
# absent discovery falls back to a full rescan. Raw probe binaries, reports,
# review rows, request logs and page bodies are also never persisted.
SAFE_CACHE_PATHS = (
    "cache/verification/results.json",
    "cache/web/attempts.jsonl",
)
_COUNT_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,80}$")


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _error_code(exc: BaseException) -> str:
    text = str(exc).strip()
    if _CODE_RE.fullmatch(text):
        return text
    name = type(exc).__name__.upper()
    name = re.sub(r"[^A-Z0-9_]", "_", name)[:60]
    return name or "STAGE_FAILED"


class WeeklyStageError(RuntimeError):
    """Explicit stage failure carrying sanitized numeric counts."""

    def __init__(self, code: str, counts: dict[str, Any] | None = None):
        super().__init__(code)
        self.counts = counts or {}


def _clean_counts(counts: Any) -> dict[str, int | float]:
    out: dict[str, int | float] = {}
    if not isinstance(counts, dict):
        return out
    for key, value in counts.items():
        if not isinstance(key, str) or not _COUNT_KEY_RE.fullmatch(key):
            continue
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            out[key] = value
        elif isinstance(value, float):
            out[key] = round(value, 3)
    return out


class ProgressTracker:
    """Thread-safe atomic writer for the sanitized weekly progress document."""

    def __init__(self, path: Path, *, base_dir: Path, incremental: bool,
                 cache_max_age_hours: float, scan_max_age_hours: float):
        self.path = Path(path)
        self.started_monotonic = time.monotonic()
        self.started_at = utc_now()
        self.lock = threading.Lock()
        self.stages: list[dict[str, Any]] = []
        self.active_stages: list[str] = []
        self.current_stage: str | None = None
        self.failed_stage: str | None = None
        self.failed_code: str | None = None
        self.status = "running"
        self.finished_at: str | None = None
        self.mode = {
            "incremental": bool(incremental),
            "cache_max_age_hours": float(cache_max_age_hours),
            "scan_max_age_hours": float(scan_max_age_hours),
        }
        self._document = {
            "schema_version": 1,
            "kind": PROGRESS_KIND,
            "status": self.status,
            "started_at": self.started_at,
            "updated_at": self.started_at,
            "finished_at": None,
            "elapsed_sec": 0.0,
            "current_stage": None,
            "active_stages": [],
            "failed_stage": None,
            "error_code": None,
            "mode": self.mode,
            "stages": [],
            "summary": {"stages_total": 0, "stages_ok": 0, "stages_failed": 0},
        }
        self._write_locked()

    @staticmethod
    def _stage_sort_key(stage: dict[str, Any]) -> tuple[int, str]:
        name = str(stage.get("name") or "")
        if name in STAGE_ORDER:
            return (STAGE_ORDER.index(name), name)
        return (len(STAGE_ORDER), name)

    def _snapshot_locked(self) -> dict[str, Any]:
        updated = utc_now()
        elapsed = round(time.monotonic() - self.started_monotonic, 3)
        ok_count = sum(1 for stage in self.stages if stage.get("status") == "ok")
        failed_count = sum(1 for stage in self.stages if stage.get("status") == "failed")
        ordered_stages = sorted(
            (dict(stage) for stage in self.stages), key=self._stage_sort_key
        )
        self._document.update({
            "status": self.status,
            "updated_at": updated,
            "finished_at": self.finished_at,
            "elapsed_sec": elapsed,
            "current_stage": self.current_stage,
            "active_stages": list(self.active_stages),
            "failed_stage": self.failed_stage,
            "error_code": self.failed_code,
            "stages": ordered_stages,
            "summary": {
                "stages_total": len(self.stages),
                "stages_ok": ok_count,
                "stages_failed": failed_count,
                "elapsed_sec": elapsed,
            },
        })
        return self._document

    def _write_locked(self) -> None:
        document = self._snapshot_locked()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8", newline="\n")
        os.replace(tmp, self.path)

    def run_stage(self, name: str, func: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        started = utc_now()
        t0 = time.monotonic()
        with self.lock:
            if name not in self.active_stages:
                self.active_stages.append(name)
            self.current_stage = "+".join(self.active_stages)
            stage_ref = {
                "name": name, "status": "running", "started_at": started,
                "elapsed_sec": 0.0, "counts": {},
            }
            self.stages.append(stage_ref)
            self._write_locked()
        try:
            counts = _clean_counts(func())
        except Exception as exc:
            code = _error_code(exc)
            elapsed = round(time.monotonic() - t0, 3)
            failed_counts = _clean_counts(getattr(exc, "counts", {}))
            with self.lock:
                stage_ref.update({
                    "status": "failed", "elapsed_sec": elapsed,
                    "error_code": code, "counts": failed_counts,
                })
                self.active_stages = [s for s in self.active_stages if s != name]
                self.current_stage = "+".join(self.active_stages) or None
                if self.failed_stage is None:
                    self.failed_stage = name
                    self.failed_code = code
                self.status = "failed"
                self._write_locked()
            raise
        elapsed = round(time.monotonic() - t0, 3)
        with self.lock:
            stage_ref.update({
                "status": "ok", "elapsed_sec": elapsed,
                "counts": counts, "error_code": None,
            })
            self.active_stages = [s for s in self.active_stages if s != name]
            self.current_stage = "+".join(self.active_stages) or None
            self._write_locked()
        return counts

    def finish(self, ok: bool, error_code: str | None = None) -> dict[str, Any]:
        with self.lock:
            self.status = "ok" if ok else "failed"
            if not ok and self.failed_code is None:
                self.failed_code = error_code or "WEEKLY_FAILED"
            self.active_stages = []
            self.current_stage = None
            self.finished_at = utc_now()
            self._write_locked()
            return dict(self._document)

    def document(self) -> dict[str, Any]:
        with self.lock:
            return dict(self._document)


@contextlib.contextmanager
def _working_directory(path: Path):
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


def _previous_count(root: Path) -> int:
    path = root / "dist/legado-free-text-sources.json"
    try:
        data = json.loads(path.read_text("utf-8"))
        return len(data) if isinstance(data, list) else 0
    except Exception:
        return 0


def stage_discover(root: Path, *, incremental: bool, scan_max_age_hours: float,
                   search_sleep: float) -> dict[str, Any]:
    discover.fetch_seeds(root, refresh=not incremental)
    manifest = discover.discover(
        str(root), refresh=not incremental, incremental=incremental,
        scan_max_age_hours=scan_max_age_hours, search_sleep=search_sleep,
    )
    summary = manifest.get("discovery_summary") or {}
    if int(summary.get("search_queries_ok") or 0) <= 0:
        raise RuntimeError("SEARCH_QUERIES_FAILED")
    keys = (
        "search_queries_ok", "search_queries_failed", "search_unique_repos",
        "search_relevant_repos", "new_repos_selected", "new_repos_scanned_this_run",
        "new_repos_reused_recent_cache", "new_repos_sources_found",
        "new_repos_no_sources", "new_repos_failed", "new_repos_partial_limited",
        "new_repos_not_processed_limit", "new_files_with_sources",
        "new_book_source_entries",
    )
    return {key: int(summary.get(key) or 0) for key in keys}


def stage_build(root: Path, *, incremental: bool, cache_max_age_hours: float,
                workers: int, verify_shards: int | None = None) -> dict[str, Any]:
    _save_default_baseline(root)
    build_kwargs = dict(
        base_dir=str(root), max_sites=0, max_candidates=0,
        workers=workers, refresh=not incremental, timeout=6,
        max_retries=1, host_min_interval=0.5,
        cache_max_age_hours=cache_max_age_hours, write_outputs=True,
        sampling_mode="random_one", sampling_seed=WEEKLY_PREFILTER_SAMPLING_SEED,
    )
    if verify_shards is not None and int(verify_shards) > 1:
        build_kwargs["verify_shards"] = int(verify_shards)
    result = audit_pipeline.build_outputs(**build_kwargs)
    summary = (result.get("report") or {}).get("summary") or {}
    keys = (
        "raw_candidates_total", "eligible_text_candidates", "pending_candidates",
        "deduplicated_candidates", "selected_sites", "skipped_sites_budget",
        "attempted_candidates", "cached_results_reused",
        "verification_requests", "verification_errors",
        "cached_extra_sites_recovered", "cached_extra_candidates_recovered",
        "passed_candidates", "failed_candidates", "unsupported_candidates",
        "unverified_candidates", "usable_sites",
    )
    return {key: int(summary.get(key) or 0) for key in keys}


def _save_default_baseline(root: Path) -> None:
    root = Path(root)
    export_p = root / "dist/legado-free-text-sources.json"
    meta_p = root / "dist/legado-free-text-sources.meta.json"
    if not (export_p.is_file() and meta_p.is_file()):
        return
    baseline = {
        "export": json.loads(export_p.read_text("utf-8")),
        "meta": json.loads(meta_p.read_text("utf-8")),
    }
    path = root / WEEKLY_BASELINE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(baseline, ensure_ascii=False), encoding="utf-8")


def _load_default_baseline(root: Path) -> dict[str, Any] | None:
    path = Path(root) / WEEKLY_BASELINE_PATH
    if not path.is_file():
        return None
    baseline = json.loads(path.read_text("utf-8"))
    path.unlink(missing_ok=True)
    return baseline


def stage_release(root: Path, previous_count: int) -> dict[str, Any]:
    baseline = _load_default_baseline(root)
    prepare_release.prepare(
        Path("reports/verification_results.json"), previous_count, baseline=baseline
    )
    meta = json.loads((root / "dist/legado-free-text-sources.meta.json").read_text("utf-8"))
    data = json.loads((root / "dist/legado-free-text-sources.json").read_text("utf-8"))
    items = meta.get("items") or []
    counts = {"published_default_sources": len(data), "published_meta_items": len(items)}
    breakdown: dict[str, int] = {}
    for item in items:
        path = ((item.get("evidence") or {}).get("access_path") if isinstance(item, dict) else None)
        if path in ("search", "explore"):
            breakdown[path] = breakdown.get(path, 0) + 1
    counts.update({f"access_{key}": value for key, value in breakdown.items()})
    return counts


def stage_web_collect(root: Path, *, channel_workers: int, failure_threshold: int,
                      failure_cooldown: float, web_shards: int = 1,
                      max_total_concurrency: int = 12,
                      feed_workers: int | None = None) -> dict[str, Any]:
    # Lists (including the dynamic miao directory) are always fetched fresh;
    # incremental/cache_max_age only applies to rule-level verification below.
    if int(web_shards) > 1:
        result = web_sources.collect_all_sharded(
            str(root), workers=channel_workers,
            failure_threshold=failure_threshold, failure_cooldown=failure_cooldown,
            shard_count=int(web_shards),
            max_total_concurrency=max_total_concurrency,
            feed_workers=feed_workers,
        )
    else:
        result = web_sources.collect_all(
            str(root), workers=channel_workers,
            failure_threshold=failure_threshold, failure_cooldown=failure_cooldown,
        )
    groups = result.get("groups") or {}
    failed_groups = sorted(
        str(group) for group, item in groups.items()
        if not isinstance(item, dict) or not item.get("ok", True)
    )
    if result.get("ok") is False and not failed_groups:
        failed_groups = ["unknown"]
    counts = {
        "requests": int(result.get("requests") or 0),
        "records": int(result.get("records") or 0),
        "cached_groups": int(result.get("cached_groups") or 0),
        "refreshed_groups": int(result.get("refreshed_groups") or 0),
        "failed_feeds": int(result.get("failed_feeds") or 0),
        "empty_feeds": int(result.get("empty_feeds") or 0),
        "failed_directories": int(result.get("failed_directories") or 0),
        "failed_feeds_request": int(result.get("failed_feeds_request") or 0),
        "failed_feeds_truncated": int(result.get("failed_feeds_truncated") or 0),
        "failed_feeds_decode": int(result.get("failed_feeds_decode") or 0),
        "failed_feeds_parse": int(result.get("failed_feeds_parse") or 0),
        "failed_groups": len(failed_groups),
        "groups": len(groups),
        "elapsed_sec": float(result.get("elapsed_sec") or 0.0),
    }
    if failed_groups or result.get("ok") is False:
        # Any required channel with a failed dynamic directory or no successful
        # feed response fails the weekly task explicitly; no merge/publish runs.
        raise WeeklyStageError("WEB_CHANNEL_FAILED", counts)
    return counts


def stage_web_verify(root: Path, *, incremental: bool, cache_max_age_hours: float,
                     web_workers: int, failure_threshold: int,
                     failure_cooldown: float, verify_shards: int = 1) -> dict[str, Any]:
    verify_kwargs = dict(
        reuse=incremental, base_dir=str(root),
        cache_max_age_hours=cache_max_age_hours if incremental else 0.0,
        workers=web_workers, failure_threshold=failure_threshold,
        failure_cooldown=failure_cooldown,
        sampling_mode="random_one", sampling_seed=WEEKLY_PREFILTER_SAMPLING_SEED,
    )
    if int(verify_shards) > 1:
        verify_kwargs["shard_count"] = int(verify_shards)
    result = web_sources.verify_new(**verify_kwargs)
    stats = result.get("statistics") or {}
    counts: dict[str, int] = {
        "raw": int(stats.get("raw") or 0),
        "filtered": int(stats.get("filtered") or 0),
        "sites": int(stats.get("sites") or 0),
        "retained": int(stats.get("retained") or 0),
        "cache_reused": int(stats.get("cache_reused") or 0),
        "verified_this_run": int(stats.get("verified_this_run") or 0),
        "requests": int(stats.get("requests") or 0),
    }
    for status, value in (stats.get("status") or {}).items():
        key = re.sub(r"[^a-z0-9_]", "_", str(status).lower())
        if key and isinstance(value, int) and not isinstance(value, bool):
            counts[f"status_{key}"] = value
    return counts


def stage_web_gate_merge(root: Path) -> dict[str, Any]:
    gate = automation.strict_web_candidates(root)
    out = root / "automation-output/web-candidates.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(gate, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8", newline="\n")
    approved = [str(cid) for cid in (gate.get("approved") or [])]
    if approved:
        web_sources.merge(approved)
    return {
        "reviewed": int(gate.get("reviewed") or 0),
        "approved": len(approved),
        "rejected": len(gate.get("rejected") or []),
        "merged": len(approved),
        "available": 1 if gate.get("available") else 0,
    }


def run_weekly(base_dir: str | Path = ".", progress_path: str | Path | None = None, *,
               incremental: bool = True,
               cache_max_age_hours: float = DEFAULT_CACHE_MAX_AGE_HOURS,
               scan_max_age_hours: float = DEFAULT_SCAN_MAX_AGE_HOURS,
               workers: int = 32, web_workers: int = 16, channel_workers: int = 2,
               failure_threshold: int = 3, failure_cooldown: float = 60.0,
               search_sleep: float = 7.0, web_shards: int = 1,
               verify_shards: int = 1, max_total_concurrency: int = 12) -> dict[str, Any]:
    root = Path(base_dir).resolve()
    progress = (Path(progress_path).resolve() if progress_path is not None else (
        root / "automation-output/weekly-progress.json"
    ))
    tracker = ProgressTracker(
        progress, base_dir=root, incremental=incremental,
        cache_max_age_hours=cache_max_age_hours,
        scan_max_age_hours=scan_max_age_hours,
    )
    previous_count = _previous_count(root)
    errors: list[BaseException] = []

    def github_channel() -> None:
        tracker.run_stage("discover", lambda: stage_discover(
            root, incremental=incremental, scan_max_age_hours=scan_max_age_hours,
            search_sleep=search_sleep,
        ))
        build_kwargs = dict(
            root=root, incremental=incremental, cache_max_age_hours=cache_max_age_hours,
            workers=workers,
        )
        if int(verify_shards) > 1:
            build_kwargs["verify_shards"] = int(verify_shards)
        tracker.run_stage("build", lambda: stage_build(**build_kwargs))
        tracker.run_stage("release", lambda: stage_release(root, previous_count))

    def web_channel() -> None:
        tracker.run_stage("web_collect", lambda: stage_web_collect(
            root, channel_workers=channel_workers,
            failure_threshold=failure_threshold, failure_cooldown=failure_cooldown,
            web_shards=web_shards, max_total_concurrency=max_total_concurrency,
        ))

    def collect_future_error(future) -> None:
        try:
            future.result()
        except Exception as exc:  # keep the sanitized stage/code already recorded
            errors.append(exc)

    with _working_directory(root):
        _save_default_baseline(root)
        with ThreadPoolExecutor(max_workers=max(1, min(int(channel_workers), 2))) as pool:
            futures = [pool.submit(github_channel), pool.submit(web_channel)]
            for future in as_completed(futures):
                collect_future_error(future)
        if not errors:
            try:
                tracker.run_stage("web_verify", lambda: stage_web_verify(
                    root, incremental=incremental,
                    cache_max_age_hours=cache_max_age_hours,
                    web_workers=web_workers, failure_threshold=failure_threshold,
                    failure_cooldown=failure_cooldown, verify_shards=verify_shards,
                ))
                tracker.run_stage("web_gate_merge", lambda: stage_web_gate_merge(root))
            except Exception as exc:
                errors.append(exc)
    if errors:
        document = tracker.finish(False, tracker.failed_code or _error_code(errors[0]))
        return {"ok": False, "progress": str(progress), "failed_stage": document.get("failed_stage"),
                "error_code": document.get("error_code"), "document": document}
    document = tracker.finish(True)
    return {"ok": True, "progress": str(progress), "failed_stage": None,
            "error_code": None, "document": document}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run_parser = sub.add_parser("run", help="run staged weekly collection")
    run_parser.add_argument("--base-dir", type=Path, default=Path("."))
    run_parser.add_argument("--progress", type=Path, required=True)
    run_parser.add_argument("--incremental", action=argparse.BooleanOptionalAction,
                            default=True)
    run_parser.add_argument("--cache-max-age-hours", type=float,
                            default=DEFAULT_CACHE_MAX_AGE_HOURS)
    run_parser.add_argument("--scan-max-age-hours", type=float,
                            default=DEFAULT_SCAN_MAX_AGE_HOURS)
    run_parser.add_argument("--workers", type=int, default=32)
    run_parser.add_argument("--web-workers", type=int, default=16)
    run_parser.add_argument("--channel-workers", type=int, default=2)
    run_parser.add_argument("--failure-threshold", type=int, default=3)
    run_parser.add_argument("--failure-cooldown", type=float, default=60.0)
    run_parser.add_argument("--search-sleep", type=float, default=7.0)
    run_parser.add_argument("--web-shards", type=int, default=1,
                            help="feed collection shards (weekly production uses 6)")
    run_parser.add_argument("--verify-shards", type=int, default=1,
                            help="site-group prescreen shards (weekly production uses 6)")
    run_parser.add_argument("--max-total-concurrency", type=int, default=12,
                            help="hard cap for sharded feed fetch concurrency incl. coordination")
    args = parser.parse_args(argv)
    if args.command == "run":
        result = run_weekly(
            args.base_dir, args.progress,
            incremental=args.incremental,
            cache_max_age_hours=args.cache_max_age_hours,
            scan_max_age_hours=args.scan_max_age_hours,
            workers=args.workers, web_workers=args.web_workers,
            channel_workers=args.channel_workers,
            failure_threshold=args.failure_threshold,
            failure_cooldown=args.failure_cooldown,
            search_sleep=args.search_sleep,
            web_shards=args.web_shards,
            verify_shards=args.verify_shards,
            max_total_concurrency=args.max_total_concurrency,
        )
        print(json.dumps({key: value for key, value in result.items() if key != "document"},
                         ensure_ascii=False, indent=2))
        if not result["ok"]:
            print(f"WEEKLY_STAGE_FAILED: {result['failed_stage']}: {result['error_code']}",
                  file=sys.stderr)
            return 1
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
