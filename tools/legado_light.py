#!/usr/bin/env python3
"""Engine-less lightweight validation for Legado #303.

This production validator uses only Python standard-library HTTP requests and
the existing declarative rule evaluator.  It never downloads or runs the
Android reading engine, APK, emulator, JavaScript runtime, LegadoParser or
untrusted source code.

Per eligible source it records separately:
  * network connectivity (transport reachability, kept apart from spot checks);
  * verification result for search/explore, detail, TOC and one reproducible
    random chapter body.

Dynamic/unsupported sources are never executed; they are reported explicitly
as pending_review and retained in the snapshot/results instead of being marked
passed or deleted.  Missing results, wrong attribution, empty or abnormal
batches fail the gate shut and block publication.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import legado_candidates  # noqa: E402
import legado_full  # noqa: E402
import md3_pilot  # noqa: E402
from legado_audit.cache import sanitize_cached_result  # noqa: E402
from legado_audit.verifier import (  # noqa: E402
    HostCircuitBreaker, HostRateLimiter, HttpClient, Verifier, VerifyConfig,
    select_random_chapter_index, source_identity_digest,
)

LIGHT_RESULTS_KIND = "legado-light-results"
LIGHT_GATE_KIND = "legado-light-gate"
LIGHT_PLAN_KIND = "legado-light-plan"
LIGHT_REPORT_KIND = "legado-light-report"
LIGHT_MODE = "network_search_detail_toc_random_chapter"
LIGHT_PREFILTER_SEED = "20261224"
LIGHT_DEFAULT_SEED = LIGHT_PREFILTER_SEED
LIGHT_DEFAULT_BATCH_SIZE = 50
LIGHT_DEFAULT_UPSTREAM = "8cd66ced42bb8452ae811859b49bcd8c62be4049"
LIGHT_MAX_SHARDS = 5  # legacy constant name only; never used to run shards
LIGHT_MIN_CONTENT_CHARS = 300
LIGHT_MIN_CONTENT_CJK = 80
LIGHT_SEED_RE = re.compile(r"^\d{8}$")
LIGHT_ALGORITHM = "sha256(seed|source_key_sha256) mod chapter_count"

NETWORK_REACHABLE = "reachable"
NETWORK_UNREACHABLE = "unreachable"
NETWORK_UNKNOWN = "unknown"
VERIFY_PASSED = "passed"
VERIFY_FAILED = "failed"
VERIFY_PENDING = "pending_review"
VERIFY_NOT_RUN = "not_run"
VERIFY_STATUSES = (VERIFY_PASSED, VERIFY_FAILED, VERIFY_PENDING, VERIFY_NOT_RUN)
NETWORK_STATUSES = (NETWORK_REACHABLE, NETWORK_UNREACHABLE, NETWORK_UNKNOWN)
NETWORK_VERDICT = {
    NETWORK_REACHABLE: legado_full.GROUP_REACHABLE,
    NETWORK_UNREACHABLE: legado_full.GROUP_ABNORMAL,
    NETWORK_UNKNOWN: legado_full.UNJUDGED,
}
LIGHT_CONTEXT_KEYS = {
    "collection", "git_commit", "upstream_commit", "snapshot_sha256",
    "plan_sha256", "run_id", "run_attempt", "frozen_at",
}
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_TRANSPORT_ERROR_TYPES = {"timeout", "network"}
_STEP_KEYS = ("status", "http_status")
_CHECK_KEYS = ("network", "search", "detail", "toc", "chapter")
_SAMPLE_SUMMARY_KEYS = (
    "chapter_index", "ok", "chars", "cjk", "text_ratio", "reason", "category",
    "sha256", "final_url_sha256", "pages",
)

FULL_SNAPSHOT = "dist/refresh-20261220/legado-free-text-sources.json"
FULL_CHECKSUM = "dist/refresh-20261220/SHA256SUMS.txt"
FULL_README = "dist/refresh-20261220/README.md"
FULL_REPORT_JSON = "reports/legado-full-report.json"
FULL_REPORT_MD = "reports/legado-full-report.md"
FULL_PUBLISH_FILES = (
    FULL_SNAPSHOT, FULL_CHECKSUM, FULL_README, FULL_REPORT_JSON, FULL_REPORT_MD,
)
README_BEGIN = "<!-- LEGADO-AUTO-BEGIN -->"
README_END = "<!-- LEGADO-AUTO-END -->"


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_json_bytes(value))


def default_light_seed(now_utc: datetime | None = None) -> str:
    """Reproducible plan-date seed (Asia/Shanghai YYYYMMDD, same as plan run_key)."""
    moment = now_utc or datetime.now(timezone.utc)
    return moment.astimezone(timezone(timedelta(hours=8))).strftime("%Y%m%d")


def build_light_plan(snapshot_count: int, snapshot_sha256: str, seed: str,
                     batch_size: int = LIGHT_DEFAULT_BATCH_SIZE) -> dict[str, Any]:
    if not isinstance(snapshot_count, int) or isinstance(snapshot_count, bool) or snapshot_count < 0:
        raise ValueError("LIGHT_PLAN_SOURCE_COUNT_INVALID")
    if not isinstance(seed, str) or not LIGHT_SEED_RE.fullmatch(seed):
        raise ValueError("LIGHT_PLAN_SEED_INVALID")
    if not isinstance(batch_size, int) or isinstance(batch_size, bool) or batch_size < 1:
        raise ValueError("LIGHT_PLAN_BATCH_SIZE_INVALID")
    batches = []
    number = 1
    for start in range(0, snapshot_count, batch_size):
        indices = list(range(start, min(start + batch_size, snapshot_count)))
        batches.append({
            "batch_id": f"light_batch_{number:03d}",
            "snapshot_indices": indices,
            "count": len(indices),
        })
        number += 1
    return {
        "schema_version": 1,
        "kind": LIGHT_PLAN_KIND,
        "mode": LIGHT_MODE,
        "snapshot_sha256": snapshot_sha256,
        "seed": seed,
        "batch_size": batch_size,
        "total_sources": snapshot_count,
        "batch_count": len(batches),
        "batches": batches,
    }


def plan_sha256(plan: dict[str, Any]) -> str:
    return _sha256_bytes(_json_bytes(plan))


def _step_summary(steps: Any) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(steps, dict):
        return out
    for name, data in steps.items():
        if not isinstance(data, dict):
            continue
        item: dict[str, Any] = {}
        for key in _STEP_KEYS:
            value = data.get(key)
            if key == "http_status":
                if isinstance(value, int) and not isinstance(value, bool):
                    item[key] = value
            elif isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_\-]{1,40}", value):
                item[key] = value
        out[str(name)[:40]] = item
    return out


def _sample_summaries(samples: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(samples, list):
        return out
    for sample in samples:
        if not isinstance(sample, dict):
            continue
        item: dict[str, Any] = {}
        for key in _SAMPLE_SUMMARY_KEYS:
            value = sample.get(key)
            if key in ("reason", "category", "sha256", "final_url_sha256"):
                if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_\-]{1,80}", value):
                    item[key] = value
            elif key == "ok":
                if isinstance(value, bool):
                    item[key] = value
            elif key == "text_ratio":
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    item[key] = round(float(value), 3)
            elif isinstance(value, int) and not isinstance(value, bool):
                item[key] = value
        out.append(item)
    return out


def _sampling_summary(evidence: Any) -> dict[str, Any] | None:
    if not isinstance(evidence, dict):
        return None
    sampling = evidence.get("sampling")
    if not isinstance(sampling, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("mode", "seed", "source_key_sha256", "algorithm"):
        value = sampling.get(key)
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_|()\- ]{1,160}", value):
            out[key] = value
    for key in ("chapter_count", "index"):
        value = sampling.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            out[key] = value
    return out


def _probe_base(http_client: Any, base_url: str, timeout: float, max_retries: int) -> dict[str, Any]:
    try:
        fr = http_client.fetch(base_url, timeout=timeout, max_retries=max_retries)
    except Exception:
        return {"status": NETWORK_UNKNOWN, "reason_code": "network_probe_exception",
                "http_status": None}
    if fr.ok or fr.status is not None:
        return {"status": NETWORK_REACHABLE,
                "reason_code": f"http_{fr.status}" if fr.status else "http_ok",
                "http_status": fr.status if isinstance(fr.status, int) else None}
    if fr.error_type in _TRANSPORT_ERROR_TYPES:
        return {"status": NETWORK_UNREACHABLE,
                "reason_code": fr.error_type or "network",
                "http_status": None}
    return {"status": NETWORK_UNKNOWN,
            "reason_code": fr.error_type or "network_probe_unknown",
            "http_status": None}


def _classify_network(result: dict[str, Any], probe: dict[str, Any] | None) -> dict[str, Any]:
    if probe is not None:
        return probe
    steps = result.get("steps") if isinstance(result.get("steps"), dict) else {}
    http_statuses = []
    any_ok = False
    deferred = False
    for data in steps.values():
        if not isinstance(data, dict):
            continue
        status = data.get("http_status")
        if isinstance(status, int) and not isinstance(status, bool):
            http_statuses.append(status)
        if data.get("status") == "ok":
            any_ok = True
        if str(data.get("error_type") or "") == "host_deferred":
            deferred = True
    if result.get("status") == "passed" or any_ok:
        last = http_statuses[-1] if http_statuses else None
        return {"status": NETWORK_REACHABLE,
                "reason_code": f"http_{last}" if last else "http_ok",
                "http_status": last}
    error_type = str(result.get("error_type") or "")
    reason = str(result.get("reason_code") or "")
    # A breaker deferral happens before sending any request. It must not be
    # inferred as a transport failure; keep it explicitly unknown/unjudged.
    if deferred or error_type == "host_deferred" or reason == "host_deferred":
        return {"status": NETWORK_UNKNOWN,
                "reason_code": "host_deferred",
                "http_status": None}
    if error_type in _TRANSPORT_ERROR_TYPES:
        return {"status": NETWORK_UNREACHABLE,
                "reason_code": error_type,
                "http_status": None}
    if http_statuses:
        last = http_statuses[-1]
        # An HTTP response proves transport connectivity; a bad status is a
        # spot-check failure, not a transport/network failure.
        return {"status": NETWORK_REACHABLE,
                "reason_code": f"http_{last}",
                "http_status": last}
    category = str(result.get("category") or "")
    if category == "network" or reason in ("network", "timeout") or reason.startswith("http_"):
        if reason.startswith("http_"):
            code = reason.removeprefix("http_")
            status_int = int(code) if code.isdigit() else None
            return {"status": NETWORK_REACHABLE, "reason_code": reason, "http_status": status_int}
        return {"status": NETWORK_UNREACHABLE,
                "reason_code": reason or "network", "http_status": None}
    return {"status": NETWORK_UNKNOWN,
            "reason_code": "network_status_unknown",
            "http_status": http_statuses[-1] if http_statuses else None}


def _map_checks(result: dict[str, Any], network: dict[str, Any], probe_used: bool) -> dict[str, str]:
    steps = result.get("steps") if isinstance(result.get("steps"), dict) else {}
    def step_status(name: str, alt: str | None = None) -> str:
        data = steps.get(name)
        if not isinstance(data, dict) and alt:
            data = steps.get(alt)
        if not isinstance(data, dict):
            return "not_run"
        status = str(data.get("status") or "unknown")
        if status == "ok":
            return "ok"
        if status == "invalid":
            return "failed"
        if status == "failed":
            return "failed"
        return "failed"

    checks = {
        "network": ("ok" if network["status"] == NETWORK_REACHABLE
                    else ("failed" if network["status"] == NETWORK_UNREACHABLE else "unknown")),
        "search": step_status("search") if not probe_used else "not_run",
        "detail": step_status("detail") if not probe_used else "not_run",
        "toc": step_status("toc") if not probe_used else "not_run",
        "chapter": step_status("content") if not probe_used else "not_run",
    }
    return checks


def _verification_status(result: dict[str, Any], network: dict[str, Any]) -> tuple[str, str, str]:
    status = result.get("status")
    reason = str(result.get("reason_code") or result.get("category") or "unknown")
    category = str(result.get("category") or "unknown")
    if status == "passed":
        return VERIFY_PASSED, "ok", category
    if status == "unsupported" or category in ("unsupported", "js_unsupported", "unsupported_rule"):
        return VERIFY_PENDING, reason, category
    if network["status"] == NETWORK_UNREACHABLE:
        return VERIFY_NOT_RUN, reason, category
    return VERIFY_FAILED, reason, category


def _build_ran_entry(index: int, batch_id: str, source: dict[str, Any], result: dict[str, Any],
                    probe: dict[str, Any] | None) -> dict[str, Any]:
    clean = sanitize_cached_result(result) if isinstance(result, dict) else {}
    probe_used = probe is not None
    network = _classify_network(result, probe)
    vstatus, reason, category = _verification_status(result, network)
    internal = (
        result.get("error_kind") == "internal_exception"
        or result.get("reason_code") == "verifier_error"
    )
    if internal:
        # Broad verifier catches (including a masked search-stage error) are
        # internal exceptions: never pass/pending, and the batch must block.
        vstatus = VERIFY_FAILED
        reason = "internal_exception_verifier_error"
        category = "internal_exception"
    checks = _map_checks(result, network, probe_used)
    evidence = result.get("evidence") if isinstance(result.get("evidence"), dict) else {}
    verification: dict[str, Any] = {
        "status": vstatus,
        "reason_code": reason[:80],
        "category": category[:60],
        "checks": checks,
        "samples": _sample_summaries(evidence.get("samples")),
    }
    sampling = _sampling_summary(evidence)
    if sampling:
        verification["sampling"] = sampling
    if result.get("access_path") == "search":
        verification["access_path"] = "search"
    if isinstance(clean.get("steps"), dict):
        verification["steps"] = _step_summary(clean["steps"])
    entry = {
        "snapshot_index": index,
        "state": "RAN",
        "batch_id": batch_id,
        "network": {
            "status": network["status"],
            "verdict": NETWORK_VERDICT[network["status"]],
            "reason_code": str(network.get("reason_code") or "unknown")[:80],
            "http_status": network.get("http_status"),
        },
        "verification": verification,
    }
    if internal:
        entry["error_kind"] = "internal_exception"
    return entry


def _rejected_entry(index: int, batch_id: str, source: dict[str, Any]) -> dict[str, Any]:
    return {
        "snapshot_index": index,
        "state": "REJECTED",
        "batch_id": batch_id,
        "network": None,
        "verification": None,
        "rejection_reason_codes": legado_full.rejection_reasons(source),
    }


def _exception_entry(index: int, batch_id: str, exc: BaseException) -> dict[str, Any]:
    code = type(exc).__name__.upper()
    code = re.sub(r"[^A-Z0-9_]", "_", code)[:50] or "VERIFIER_EXCEPTION"
    return {
        "snapshot_index": index,
        "state": "RAN",
        "batch_id": batch_id,
        "error_kind": "internal_exception",
        "network": {
            "status": NETWORK_UNKNOWN,
            "verdict": legado_full.UNJUDGED,
            "reason_code": "internal_exception",
            "http_status": None,
        },
        "verification": {
            "status": VERIFY_FAILED,
            "reason_code": f"internal_exception_{code}",
            "category": "internal_exception",
            "checks": {key: ("unknown" if key == "network" else "not_run") for key in _CHECK_KEYS},
            "samples": [],
        },
    }


def _batch_summaries(plan: dict[str, Any], entries_by_index: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    summaries = []
    for batch in plan["batches"]:
        batch_id = batch["batch_id"]
        entries = [entries_by_index[i] for i in batch["snapshot_indices"] if i in entries_by_index]
        network_groups = {legado_full.GROUP_REACHABLE: 0, legado_full.GROUP_ABNORMAL: 0, legado_full.UNJUDGED: 0}
        vcounts = {status: 0 for status in VERIFY_STATUSES}
        ran = rejected = 0
        for entry in entries:
            if entry.get("state") == "RAN":
                ran += 1
                verdict = (entry.get("network") or {}).get("verdict") or legado_full.UNJUDGED
                network_groups[verdict] = network_groups.get(verdict, 0) + 1
                vstatus = (entry.get("verification") or {}).get("status")
                if vstatus in vcounts:
                    vcounts[vstatus] += 1
            elif entry.get("state") == "REJECTED":
                rejected += 1
        internal = sum(1 for entry in entries if entry.get("error_kind") == "internal_exception")
        ok = (len(entries) == len(batch["snapshot_indices"]) == int(batch["count"]) > 0 and
              all(isinstance(entry.get("snapshot_index"), int) and
                  entry.get("snapshot_index") in batch["snapshot_indices"] and
                  entry.get("batch_id") == batch_id for entry in entries) and
              internal == 0)
        summaries.append({
            "batch_id": batch_id,
            "count": len(entries),
            "ran_count": ran,
            "rejected_count": rejected,
            "internal_exception_count": internal,
            "network_groups": network_groups,
            "verification_counts": vcounts,
            "status": "ok" if ok else "error",
        })
    return summaries


def _totals(entries: list[dict[str, Any]]) -> dict[str, Any]:
    network_groups = {legado_full.GROUP_REACHABLE: 0, legado_full.GROUP_ABNORMAL: 0, legado_full.UNJUDGED: 0}
    verification_counts = {status: 0 for status in VERIFY_STATUSES}
    ran = rejected = 0
    for entry in entries:
        if entry.get("state") == "RAN":
            ran += 1
            verdict = (entry.get("network") or {}).get("verdict") or legado_full.UNJUDGED
            network_groups[verdict] = network_groups.get(verdict, 0) + 1
            vstatus = (entry.get("verification") or {}).get("status")
            if vstatus in verification_counts:
                verification_counts[vstatus] += 1
        elif entry.get("state") == "REJECTED":
            rejected += 1
    return {
        "total_sources": len(entries),
        "eligible_sources": ran,
        "rejected_sources": rejected,
        "batch_count": 0,
        "network_groups": network_groups,
        "verification_counts": verification_counts,
    }


def run_validation(
    snapshot: list[Any],
    *,
    snapshot_sha256: str,
    upstream_commit: str = LIGHT_DEFAULT_UPSTREAM,
    seed: str = LIGHT_DEFAULT_SEED,
    batch_size: int = LIGHT_DEFAULT_BATCH_SIZE,
    context: dict[str, Any],
    generated_at: str | None = None,
    workers: int = 8,
    timeout: float = 4.0,
    max_retries: int = 1,
    host_min_interval: float = 0.5,
    keywords: tuple[str, ...] = ("剑", "我"),
    max_search_keywords: int = 2,
    verify_fn=None,
    probe_fn=None,
) -> dict[str, Any]:
    """Validate a snapshot with bounded concurrency and return light documents.

    ``verify_fn(source, source_id)`` and ``probe_fn(base_url)`` are injectable
    for offline fault-injection tests; the CLI uses the real HTTP verifier.
    Every per-source exception is isolated to that source's result entry.
    """
    if not isinstance(snapshot, list) or not snapshot:
        raise ValueError("LIGHT_SNAPSHOT_EMPTY_OR_INVALID")
    plan = build_light_plan(len(snapshot), snapshot_sha256, seed, batch_size)
    psha = plan_sha256(plan)
    ctx = dict(context or {})
    ctx["snapshot_sha256"] = snapshot_sha256
    ctx["plan_sha256"] = psha
    ctx.setdefault("upstream_commit", upstream_commit)
    ctx.setdefault("frozen_at", generated_at or utc_now())
    ctx.setdefault("git_commit", "0" * 40)
    ctx.setdefault("run_id", "0")
    ctx.setdefault("run_attempt", "1")
    ctx.setdefault("collection", "base")
    batch_by_index = {
        index: batch["batch_id"] for batch in plan["batches"]
        for index in batch["snapshot_indices"]
    }
    shared_http = None
    verifier = None
    if verify_fn is None:
        shared_http = HttpClient(
            timeout=timeout, max_retries=max_retries, min_interval=host_min_interval,
            failure_threshold=3, failure_cooldown=60.0,
        )
        config = VerifyConfig(
            timeout=timeout, max_retries=max_retries,
            host_min_interval=host_min_interval,
            keywords=tuple(keywords), max_search_keywords=max_search_keywords,
            failure_threshold=3, failure_cooldown=60.0,
            sampling_mode="random_one", sampling_seed=seed,
        )
        verifier = Verifier(config, shared_http)
        if probe_fn is None:
            probe_fn = lambda url: _probe_base(shared_http, url, timeout, max_retries)

    def process(index: int) -> dict[str, Any]:
        source = snapshot[index]
        batch_id = batch_by_index[index]
        if md3_pilot._eligible(source) is not True:
            return _rejected_entry(index, batch_id, source)
        source_id = f"light_{index:03d}"
        try:
            if verify_fn is not None:
                result = verify_fn(source, source_id)
            else:
                result = verifier.verify(source, source_id)
            if not isinstance(result, dict):
                raise ValueError("LIGHT_VERIFIER_RESULT_INVALID")
            probe = None
            if (result.get("status") == "unsupported" or
                    result.get("category") in ("unsupported", "js_unsupported", "unsupported_rule") or
                    str(result.get("reason_code") or "") in ("js_unsupported", "unsupported_rule")):
                if probe_fn is not None:
                    probe = probe_fn(str(source.get("bookSourceUrl") or "").strip())
            return _build_ran_entry(index, batch_id, source, result, probe)
        except Exception as exc:  # isolate one source; never lose the batch
            return _exception_entry(index, batch_id, exc)

    entries_by_index: dict[int, dict[str, Any]] = {}
    if workers <= 1:
        for index in range(len(snapshot)):
            entries_by_index[index] = process(index)
    else:
        with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
            futures = {pool.submit(process, index): index for index in range(len(snapshot))}
            for future in as_completed(futures):
                index = futures[future]
                try:
                    entries_by_index[index] = future.result()
                except Exception as exc:
                    entries_by_index[index] = _exception_entry(index, batch_by_index[index], exc)
    entries = [entries_by_index[index] for index in range(len(snapshot))]
    summaries = _batch_summaries(plan, entries_by_index)
    totals = _totals(entries)
    totals["batch_count"] = len(plan["batches"])
    stamp = generated_at or utc_now()
    errors: list[str] = []
    for summary in summaries:
        if summary.get("internal_exception_count", 0):
            errors.append(f"LIGHT_INTERNAL_EXCEPTION: {summary['batch_id']}")
        if summary["status"] != "ok":
            errors.append(f"LIGHT_BATCH_ABNORMAL: {summary['batch_id']}")
        if sum(summary["verification_counts"].values()) + summary["rejected_count"] != summary["count"]:
            errors.append(f"LIGHT_BATCH_INCOMPLETE: {summary['batch_id']}")
    results = {
        "schema_version": 1,
        "kind": LIGHT_RESULTS_KIND,
        "mode": LIGHT_MODE,
        "generated_at": stamp,
        "snapshot_sha256": snapshot_sha256,
        "upstream_commit": upstream_commit,
        "seed": seed,
        "batch_size": batch_size,
        "plan_sha256": psha,
        "total_sources": totals["total_sources"],
        "eligible_sources": totals["eligible_sources"],
        "rejected_sources": totals["rejected_sources"],
        "batch_count": totals["batch_count"],
        "network_groups": totals["network_groups"],
        "verification_counts": totals["verification_counts"],
        "batches": summaries,
        "results": entries,
        "lightweight_validation": {
            "engine": "python-http-declarative",
            "no_js_execution": True,
            "no_engine_or_apk_dependency": True,
            "sampling": "one reproducible random chapter",
            "network_and_spotcheck_separated": True,
            "pending_review_retained": True,
        },
    }
    gate = {
        "schema_version": 1,
        "kind": LIGHT_GATE_KIND,
        "ok": not errors,
        "errors": errors[:40],
        "generated_at": stamp,
        "snapshot_sha256": snapshot_sha256,
        "upstream_commit": upstream_commit,
        "plan_sha256": psha,
        "total_sources": totals["total_sources"],
        "eligible_sources": totals["eligible_sources"],
        "rejected_sources": totals["rejected_sources"],
        "batch_count": totals["batch_count"],
        "batch_ids": [batch["batch_id"] for batch in plan["batches"]],
        "network_groups": totals["network_groups"],
        "verification_counts": totals["verification_counts"],
        "context": ctx,
    }
    # Self-check the generated documents before returning; a generated empty
    # or misattributed batch must not be considered publishable.
    validate_documents(snapshot, snapshot_sha256, plan, results, gate,
                       expected_context=ctx, require_ok=False)
    return {"plan": plan, "results": results, "gate": gate}


def _context_errors(context: Any, *, expected_collection: str,
                    expected_git_commit: str = "", expected_run_id: str = "",
                    expected_run_attempt: str = "", snapshot_sha256: str,
                    upstream_commit: str, plan_sha256: str) -> list[str]:
    errors: list[str] = []
    if not isinstance(context, dict) or set(context) != LIGHT_CONTEXT_KEYS:
        return ["LIGHT_CONTEXT_INVALID"]
    if expected_collection and context.get("collection") != expected_collection:
        errors.append("LIGHT_CONTEXT_COLLECTION_MISMATCH")
    if context.get("snapshot_sha256") != snapshot_sha256:
        errors.append("LIGHT_CONTEXT_SNAPSHOT_MISMATCH")
    if context.get("upstream_commit") != upstream_commit:
        errors.append("LIGHT_CONTEXT_UPSTREAM_MISMATCH")
    if not isinstance(context.get("git_commit"), str) or not _SHA40_RE.fullmatch(context["git_commit"]):
        errors.append("LIGHT_CONTEXT_GIT_COMMIT_INVALID")
    elif expected_git_commit and context.get("git_commit") != expected_git_commit:
        errors.append("LIGHT_CONTEXT_GIT_COMMIT_MISMATCH")
    run_id = str(context.get("run_id") or "")
    run_attempt = str(context.get("run_attempt") or "")
    if not run_id.isdigit() or not run_attempt.isdigit() or int(run_attempt) < 1:
        errors.append("LIGHT_CONTEXT_RUN_ID_INVALID")
    if expected_run_id and run_id != str(expected_run_id):
        errors.append("LIGHT_CONTEXT_RUN_ID_MISMATCH")
    if expected_run_attempt and run_attempt != str(expected_run_attempt):
        errors.append("LIGHT_CONTEXT_RUN_ATTEMPT_MISMATCH")
    if context.get("plan_sha256") != plan_sha256:
        errors.append("LIGHT_CONTEXT_PLAN_MISMATCH")
    if not isinstance(context.get("frozen_at"), str) or not context["frozen_at"]:
        errors.append("LIGHT_CONTEXT_FROZEN_AT_INVALID")
    return errors


def validate_documents(snapshot: list[Any], snapshot_sha256: str,
                       plan: dict[str, Any], results: Any, gate: Any,
                       *, expected_context: dict[str, Any] | None = None,
                       require_ok: bool = True,
                       expected_git_commit: str = "",
                       expected_run_id: str = "",
                       expected_run_attempt: str = "",
                       expected_collection: str | None = None,
                       expected_seed: str = "") -> dict[str, Any]:
    """Fail-closed structural validation for lightweight plan/results/gate."""
    if not isinstance(results, dict) or results.get("schema_version") != 1 or results.get("kind") != LIGHT_RESULTS_KIND:
        raise ValueError("LIGHT_RESULTS_INVALID")
    if not isinstance(gate, dict) or gate.get("schema_version") != 1 or gate.get("kind") != LIGHT_GATE_KIND:
        raise ValueError("LIGHT_GATE_INVALID")
    if not isinstance(plan, dict) or plan.get("kind") != LIGHT_PLAN_KIND:
        raise ValueError("LIGHT_PLAN_INVALID")
    if md3_pilot._scan_summary(results):
        raise ValueError("LIGHT_RESULTS_NOT_SANITIZED")
    if md3_pilot._scan_summary(gate):
        raise ValueError("LIGHT_GATE_NOT_SANITIZED")
    if require_ok:
        if gate.get("ok") is not True or gate.get("errors"):
            raise ValueError("LIGHT_GATE_FAILED")
    if results.get("snapshot_sha256") != snapshot_sha256 or gate.get("snapshot_sha256") != snapshot_sha256:
        raise ValueError("LIGHT_SNAPSHOT_MISMATCH")
    if results.get("upstream_commit") != gate.get("upstream_commit"):
        raise ValueError("LIGHT_UPSTREAM_MISMATCH")
    if plan.get("snapshot_sha256") != snapshot_sha256 or plan.get("total_sources") != len(snapshot):
        raise ValueError("LIGHT_PLAN_SNAPSHOT_MISMATCH")
    psha = plan_sha256(plan)
    if results.get("plan_sha256") != psha or gate.get("plan_sha256") != psha:
        raise ValueError("LIGHT_PLAN_SHA_MISMATCH")
    if results.get("seed") != plan.get("seed") or results.get("batch_size") != plan.get("batch_size"):
        raise ValueError("LIGHT_PLAN_PARAM_MISMATCH")
    seed = results.get("seed")
    if not isinstance(seed, str) or not LIGHT_SEED_RE.fullmatch(seed):
        raise ValueError("LIGHT_SEED_INVALID")
    if expected_seed and seed != str(expected_seed):
        raise ValueError("LIGHT_SEED_MISMATCH")
    ctx_errors = _context_errors(
        gate.get("context"),
        expected_collection=expected_collection if expected_collection is not None else "",
        expected_git_commit=expected_git_commit,
        expected_run_id=expected_run_id,
        expected_run_attempt=expected_run_attempt,
        snapshot_sha256=snapshot_sha256,
        upstream_commit=results.get("upstream_commit") or "",
        plan_sha256=psha,
    )
    if ctx_errors:
        raise ValueError(ctx_errors[0])
    entries = results.get("results")
    if not isinstance(entries, list) or len(entries) != len(snapshot):
        raise ValueError("LIGHT_RESULTS_INDEX_COUNT_MISMATCH")
    batch_by_index = {
        index: batch["batch_id"] for batch in plan["batches"]
        for index in batch["snapshot_indices"]
    }
    if len(batch_by_index) != len(snapshot) or any(not b.get("snapshot_indices") for b in plan["batches"]):
        raise ValueError("LIGHT_PLAN_BATCH_EMPTY")
    by_index: dict[int, dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("LIGHT_RESULTS_ENTRY_INVALID")
        index = entry.get("snapshot_index")
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(snapshot):
            raise ValueError("LIGHT_RESULTS_INDEX_INVALID")
        if index in by_index:
            raise ValueError("LIGHT_RESULTS_DUPLICATE_INDEX")
        by_index[index] = entry
    if set(by_index) != set(range(len(snapshot))):
        raise ValueError("LIGHT_RESULTS_MISSING_INDEX")
    for index, source in enumerate(snapshot):
        entry = by_index[index]
        if entry.get("batch_id") != batch_by_index[index]:
            raise ValueError("LIGHT_ENTRY_ATTRIBUTION_MISMATCH")
        state = entry.get("state")
        eligible = md3_pilot._eligible(source) is True
        if state == "REJECTED":
            if eligible:
                raise ValueError("LIGHT_ENTRY_ATTRIBUTION_MISMATCH")
            if entry.get("rejection_reason_codes") != legado_full.rejection_reasons(source):
                raise ValueError("LIGHT_REJECTION_REASON_MISMATCH")
            if entry.get("network") is not None or entry.get("verification") is not None:
                raise ValueError("LIGHT_REJECTED_ENTRY_INVALID")
            continue
        if state != "RAN":
            raise ValueError("LIGHT_ENTRY_STATE_INVALID")
        if not eligible:
            raise ValueError("LIGHT_ENTRY_ATTRIBUTION_MISMATCH")
        network = entry.get("network")
        verification = entry.get("verification")
        if not isinstance(network, dict) or not isinstance(verification, dict):
            raise ValueError("LIGHT_ENTRY_SHAPE_INVALID")
        if network.get("status") not in NETWORK_STATUSES:
            raise ValueError("LIGHT_NETWORK_STATUS_INVALID")
        if network.get("verdict") != NETWORK_VERDICT[network["status"]]:
            raise ValueError("LIGHT_NETWORK_VERDICT_INVALID")
        if not isinstance(network.get("reason_code"), str) or not network["reason_code"]:
            raise ValueError("LIGHT_NETWORK_REASON_MISSING")
        http_status = network.get("http_status")
        if http_status is not None and (not isinstance(http_status, int) or isinstance(http_status, bool)):
            raise ValueError("LIGHT_NETWORK_HTTP_STATUS_INVALID")
        vstatus = verification.get("status")
        if vstatus not in VERIFY_STATUSES:
            raise ValueError("LIGHT_VERIFICATION_STATUS_INVALID")
        if not isinstance(verification.get("reason_code"), str) or not verification["reason_code"]:
            raise ValueError("LIGHT_VERIFICATION_REASON_MISSING")
        checks = verification.get("checks")
        if not isinstance(checks, dict) or set(checks) != set(_CHECK_KEYS):
            raise ValueError("LIGHT_CHECKS_INVALID")
        if any(not isinstance(checks[k], str) or not checks[k] for k in _CHECK_KEYS):
            raise ValueError("LIGHT_CHECKS_INVALID")
        if entry.get("error_kind") not in (None, "internal_exception"):
            raise ValueError("LIGHT_ENTRY_ERROR_KIND_INVALID")
        if entry.get("error_kind") == "internal_exception" and vstatus != VERIFY_FAILED:
            raise ValueError("LIGHT_INTERNAL_EXCEPTION_ENTRY_INVALID")
        if vstatus == VERIFY_PASSED:
            if network["status"] != NETWORK_REACHABLE or checks["network"] != "ok":
                raise ValueError("LIGHT_PASS_WITHOUT_NETWORK")
            if verification.get("access_path") != "search" or checks["search"] != "ok":
                raise ValueError("LIGHT_PASS_WITHOUT_SEARCH")
            if any(checks[k] != "ok" for k in ("search", "detail", "toc", "chapter")):
                raise ValueError("LIGHT_PASS_CHECKS_INCOMPLETE")
            sampling = verification.get("sampling")
            if not isinstance(sampling, dict) or sampling.get("mode") != "random_one":
                raise ValueError("LIGHT_SAMPLING_STANDARD_MISSING")
            if not isinstance(sampling.get("seed"), str) or not sampling.get("seed"):
                raise ValueError("LIGHT_SAMPLING_SEED_MISSING")
            if sampling.get("seed") != seed:
                raise ValueError("LIGHT_SAMPLING_SEED_MISMATCH")
            if sampling.get("algorithm") != LIGHT_ALGORITHM:
                raise ValueError("LIGHT_SAMPLING_ALGORITHM_INVALID")
            expected_key = source_identity_digest(source)
            if sampling.get("source_key_sha256") != expected_key:
                raise ValueError("LIGHT_SAMPLING_SOURCE_MISMATCH")
            idx = sampling.get("index")
            cc = sampling.get("chapter_count")
            if (not isinstance(idx, int) or isinstance(idx, bool) or
                    not isinstance(cc, int) or isinstance(cc, bool) or
                    cc < 1 or not 0 <= idx < cc):
                raise ValueError("LIGHT_SAMPLING_INDEX_INVALID")
            expected_idx = select_random_chapter_index(cc, seed, expected_key)
            if idx != expected_idx:
                raise ValueError("LIGHT_SAMPLING_INDEX_MISMATCH")
            samples = verification.get("samples")
            if not isinstance(samples, list) or len(samples) != 1:
                raise ValueError("LIGHT_SAMPLING_SAMPLES_INVALID")
            sample = samples[0]
            if not isinstance(sample, dict) or sample.get("ok") is not True or sample.get("chapter_index") != idx:
                raise ValueError("LIGHT_SAMPLING_SAMPLE_MISMATCH")
            digest = sample.get("sha256")
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError("LIGHT_SAMPLE_DIGEST_INVALID")
            chars = sample.get("chars")
            cjk = sample.get("cjk")
            ratio = sample.get("text_ratio")
            if (not isinstance(chars, int) or isinstance(chars, bool) or chars < LIGHT_MIN_CONTENT_CHARS or
                    not isinstance(cjk, int) or isinstance(cjk, bool) or cjk < LIGHT_MIN_CONTENT_CJK):
                raise ValueError("LIGHT_SAMPLE_QUALITY_INVALID")
            if (not isinstance(ratio, (int, float)) or isinstance(ratio, bool) or ratio < 0.35):
                raise ValueError("LIGHT_SAMPLE_QUALITY_INVALID")
        if vstatus == VERIFY_PENDING and verification.get("category") not in (
            "unsupported", "js_unsupported", "unsupported_rule"
        ):
            raise ValueError("LIGHT_PENDING_REVIEW_REASON_INVALID")
    totals = _totals(entries)
    if results.get("total_sources") != len(snapshot):
        raise ValueError("LIGHT_RESULTS_TOTAL_MISMATCH")
    if results.get("eligible_sources") != totals["eligible_sources"] or results.get("rejected_sources") != totals["rejected_sources"]:
        raise ValueError("LIGHT_RESULTS_COUNT_MISMATCH")
    if results.get("batch_count") != len(plan["batches"]):
        raise ValueError("LIGHT_RESULTS_BATCH_COUNT_MISMATCH")
    if results.get("network_groups") != totals["network_groups"]:
        raise ValueError("LIGHT_NETWORK_GROUPS_MISMATCH")
    if results.get("verification_counts") != totals["verification_counts"]:
        raise ValueError("LIGHT_VERIFICATION_COUNTS_MISMATCH")
    summaries = results.get("batches")
    expected_summaries = _batch_summaries(plan, by_index)
    if not isinstance(summaries, list):
        raise ValueError("LIGHT_BATCH_ATTRIBUTION_MISMATCH")
    for summary in summaries:
        if not isinstance(summary, dict):
            raise ValueError("LIGHT_BATCH_ATTRIBUTION_MISMATCH")
        if not isinstance(summary.get("count"), int) or isinstance(summary.get("count"), bool) or summary["count"] <= 0:
            raise ValueError("LIGHT_BATCH_EMPTY")
        if summary.get("status") != "ok" and require_ok:
            raise ValueError("LIGHT_BATCH_ABNORMAL")
    if summaries != expected_summaries:
        raise ValueError("LIGHT_BATCH_ATTRIBUTION_MISMATCH")
    for summary in summaries:
        if sum(summary["verification_counts"].values()) + summary["rejected_count"] != summary["count"]:
            raise ValueError("LIGHT_BATCH_INCOMPLETE")
    if gate.get("total_sources") != len(snapshot) or gate.get("eligible_sources") != totals["eligible_sources"] or gate.get("rejected_sources") != totals["rejected_sources"]:
        raise ValueError("LIGHT_GATE_COUNT_MISMATCH")
    if gate.get("batch_count") != len(plan["batches"]) or gate.get("batch_ids") != [b["batch_id"] for b in plan["batches"]]:
        raise ValueError("LIGHT_GATE_BATCH_MISMATCH")
    if gate.get("network_groups") != totals["network_groups"] or gate.get("verification_counts") != totals["verification_counts"]:
        raise ValueError("LIGHT_GATE_SUMMARY_MISMATCH")
    if expected_context is not None and gate.get("context") != expected_context:
        raise ValueError("LIGHT_CONTEXT_MISMATCH")
    return {
        "plan": plan,
        "entries_by_index": by_index,
        "network_groups": totals["network_groups"],
        "verification_counts": totals["verification_counts"],
        "eligible_sources": totals["eligible_sources"],
        "rejected_sources": totals["rejected_sources"],
        "batch_count": len(plan["batches"]),
        "plan_sha256": psha,
    }


def merge_light_entries(snapshot: list[Any], entries_by_index: dict[int, dict[str, Any]],
                        *, snapshot_sha256: str, upstream_commit: str,
                        generated_at: str | None = None,
                        candidate_summary: dict[str, Any] | None = None,
                        sampling_seed: str | None = None) -> tuple[list[Any], dict[str, Any]]:
    imported: list[Any] = []
    report_entries: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    pending_review: list[dict[str, Any]] = []
    unclassified: list[dict[str, Any]] = []
    network_reason_counts: Counter[str] = Counter()
    verification_reason_counts: Counter[str] = Counter()
    rejection_reason_counts: Counter[str] = Counter()
    for index, source in enumerate(snapshot):
        entry = entries_by_index[index]
        item = copy.deepcopy(source)
        if entry.get("state") == "REJECTED":
            codes = list(entry.get("rejection_reason_codes") or [])
            for code in codes:
                rejection_reason_counts[code] += 1
            rejected.append({
                "snapshot_index": index,
                "rejection_reason_codes": codes,
            })
            report_entries.append({
                "snapshot_index": index,
                "state": "REJECTED",
                "batch_id": entry.get("batch_id"),
                "network_status": None,
                "network_verdict": None,
                "network_reason": "NOT_ELIGIBLE",
                "verification_status": None,
                "verification_reason": None,
            })
            imported.append(item)
            continue
        network = entry["network"]
        verification = entry["verification"]
        verdict = network["verdict"]
        if verdict in (legado_full.GROUP_REACHABLE, legado_full.GROUP_ABNORMAL):
            # Only explicit reachable/abnormal updates the automatic network tag.
            legado_full._set_network_group(item, verdict)
            expected = copy.deepcopy(source)
            legado_full._set_network_group(expected, verdict)
            if item != expected:
                raise ValueError(f"LIGHT_UNEXPECTED_FIELD_MUTATION: {index}")
        else:
            # Unknown/unjudged leaves any original automatic network group intact.
            if item != source:
                raise ValueError(f"LIGHT_UNEXPECTED_FIELD_MUTATION: {index}")
        network_reason_counts[network["reason_code"]] += 1
        verification_reason_counts[verification["reason_code"]] += 1
        if verdict not in (legado_full.GROUP_REACHABLE, legado_full.GROUP_ABNORMAL):
            unclassified.append({
                "snapshot_index": index,
                "network_status": network["status"],
                "reason_code": network["reason_code"],
            })
        if verification["status"] == VERIFY_PENDING:
            pending_review.append({
                "snapshot_index": index,
                "reason_code": verification["reason_code"],
                "network_verdict": verdict,
            })
        report_entries.append({
            "snapshot_index": index,
            "state": "RAN",
            "batch_id": entry.get("batch_id"),
            "error_kind": entry.get("error_kind"),
            "network_status": network["status"],
            "network_verdict": verdict,
            "network_reason": network["reason_code"],
            "verification_status": verification["status"],
            "verification_reason": verification["reason_code"],
            "verification_category": verification.get("category"),
            "checks": dict(verification.get("checks") or {}),
            "sampling_index": (verification.get("sampling") or {}).get("index"),
            "sampling_chapter_count": (verification.get("sampling") or {}).get("chapter_count"),
            "sampling_seed": (verification.get("sampling") or {}).get("seed"),
            "access_path": verification.get("access_path"),
        })
        imported.append(item)
    totals = _totals([entries_by_index[i] for i in range(len(snapshot))])
    import_sha = _sha256_bytes(_json_bytes(imported))
    actual_seeds = {
        str((entries_by_index[i].get("verification") or {}).get("sampling", {}).get("seed"))
        for i in range(len(snapshot))
        if isinstance(entries_by_index[i].get("verification"), dict)
        and (entries_by_index[i].get("verification") or {}).get("sampling")
        and (entries_by_index[i].get("verification") or {}).get("sampling", {}).get("seed")
    }
    if sampling_seed is None:
        sampling_seed = next(iter(actual_seeds)) if len(actual_seeds) == 1 else None
    if actual_seeds and (len(actual_seeds) != 1 or str(sampling_seed) not in actual_seeds):
        raise ValueError("LIGHT_REPORT_SEED_MISMATCH")
    report: dict[str, Any] = {
        "schema_version": 1,
        "kind": LIGHT_REPORT_KIND,
        "generated_at": generated_at or utc_now(),
        "snapshot_sha256": snapshot_sha256,
        "upstream_commit": upstream_commit,
        "validation_mode": LIGHT_MODE,
        "lightweight_validation": {
            "engine_dependencies": [],
            "no_js_execution": True,
            "no_engine_or_apk_dependency": True,
            "sampling": "network connectivity + valid search + detail + toc + one reproducible random chapter",
            "sampling_seed": sampling_seed,
            "prefilter_sampling_seed": LIGHT_PREFILTER_SEED,
            "prefilter_note": "Weekly pre-screen uses fixed seed 20261224 only for candidate queue metadata; current-round fresh lightweight validation/publish uses sampling_seed (plan date YYYYMMDD).",
            "network_and_spotcheck_separated": True,
            "pending_review_retained": True,
            "old_standard_preserved": "Legacy early+late reading evidence and historical official-flow docs/artifacts remain unchanged for comparison.",
        },
        "total_sources": len(snapshot),
        "eligible_sources": totals["eligible_sources"],
        "rejected_sources": totals["rejected_sources"],
        "ran_sources": totals["eligible_sources"],
        "rejected_verified": totals["rejected_sources"],
        "batch_count": len({e.get("batch_id") for e in entries_by_index.values() if e.get("batch_id")}),
        "network_groups": totals["network_groups"],
        "verification_counts": totals["verification_counts"],
        "reading_status_counts": {
            "PASS": totals["verification_counts"][VERIFY_PASSED],
            "FAIL": totals["verification_counts"][VERIFY_FAILED],
            "PENDING_REVIEW": totals["verification_counts"][VERIFY_PENDING],
            "NOT_RUN": totals["verification_counts"][VERIFY_NOT_RUN],
        },
        "classification_counts": dict(sorted(verification_reason_counts.items())),
        "network_reason_counts": dict(sorted(network_reason_counts.items())),
        "verification_reason_counts": dict(sorted(verification_reason_counts.items())),
        "rejection_reason_counts": dict(sorted(rejection_reason_counts.items())),
        "pending_review": pending_review,
        "unclassified": unclassified,
        "rejected": rejected,
        "entries": report_entries,
        "import_fields_preserved": True,
        "duplicate_or_missing_indices": 0,
        "import_sha256": import_sha,
    }
    if candidate_summary is not None:
        report["candidate_summary"] = candidate_summary
    return imported, report


def _update_readme_light(existing: str, report: dict[str, Any], snapshot_sha: str,
                         candidate_summary: dict[str, Any] | None = None) -> str:
    network = report["network_groups"]
    counts = report["verification_counts"]
    lines = [
        README_BEGIN,
        "## 自动更新状态（无引擎轻量验证，自动生成）",
        "",
        "- 清单路径：`dist/refresh-20261220/legado-free-text-sources.json`（在用完整版，独立于默认 86 条入口）",
        f"- 最近轻量验证时间：`{report.get('generated_at')}`；上游提交：`{report.get('upstream_commit')}`",
        f"- 书源总数：{report['total_sources']}；已运行：{report['ran_sources']}；"
        f"规则拒绝（保留供复核）：{report['rejected_verified']}；批次数：{report['batch_count']}",
        f"- 文件 SHA-256：`{snapshot_sha}`",
        f"- 网络分组（与抽检结果分开）：网络可达 {network.get('网络可达', 0)}；"
        f"网络异常 {network.get('网络异常', 0)}；未判定 {network.get('未判定', 0)}",
        f"- 轻量抽检状态：通过 {counts.get('passed', 0)}；未通过 {counts.get('failed', 0)}；"
        f"待复核（保留，不误通过）{counts.get('pending_review', 0)}；未运行 {counts.get('not_run', 0)}",
        "- 验证标准：网络连通、有效搜索、必要详情/目录、随机一章有效正文（可复现抽样）；"
        "不依赖阅读引擎、APK、模拟器、JS 运行时或 LegadoParser；动态源不执行不可信代码，"
        "无法验证的源显式标记待复核并保留，不直接删除。",
        "- 网络问题单列保留（网络异常/未判定不丢失源）；抽检未通过仅不追加网络标签，源与原字段保留。",
    ]
    if candidate_summary:
        lines.append(
            f"- 本周/月度候选增入：{candidate_summary.get('accepted_total', 0)} 条（仅抽检通过且网络可达）；"
            f"当日单次轻量验证存量 {candidate_summary.get('tested_existing_count', report['total_sources'])} 条、"
            f"候选 {candidate_summary.get('tested_candidate_count', 0)} 条，丢弃 {candidate_summary.get('dropped_total', 0)} 条"
            "（待复核/未通过候选保留记录，不误通过、不删除候选源文件）"
        )
    lines.extend([
        "- 旧标准证据与官方阅读引擎流程文档保留为历史对照，不再由日常自动化触发。",
        "- 脱敏报告：[reports/legado-full-report.md](../../reports/legado-full-report.md) 与 "
        "[reports/legado-full-report.json](../../reports/legado-full-report.json)",
        README_END,
    ])
    section = "\n".join(lines)
    if README_BEGIN in existing and README_END in existing:
        start = existing.index(README_BEGIN)
        end = existing.index(README_END, start) + len(README_END)
        return existing[:start] + section + existing[end:]
    stripped = existing.rstrip("\n")
    return (stripped + "\n\n" + section + "\n") if stripped else section + "\n"


def render_light_report_md(report: dict[str, Any]) -> str:
    lines = [
        "# Legado #303 无引擎轻量验证本地合并报告",
        "",
        f"- 快照 SHA-256：`{report['snapshot_sha256']}`",
        f"- 上游提交：`{report['upstream_commit']}`",
        f"- 验证模式：`{report['validation_mode']}`（Python HTTP + 声明式规则求值；不执行 JS/不可信代码；不依赖阅读引擎/APK/模拟器/LegadoParser）",
        f"- 总书源：{report['total_sources']}；符合规则已运行：{report['ran_sources']}；"
        f"规则拒绝（保留供复核）：{report['rejected_verified']}；批次数：{report['batch_count']}",
        f"- 防重漏：重复/缺失索引 {report['duplicate_or_missing_indices']}；原字段保留：{report['import_fields_preserved']}",
        f"- 本地导入 JSON SHA-256：`{report['import_sha256']}`",
        "- 本地导入 JSON 含原始书源规则，仅保存在本机，不进入 CI 日志或上传制品。",
        "",
        "## 网络连通分组（与抽检结果分开；网络问题单列保留）",
        "",
        "| 网络分组 | 数量 |",
        "| --- | ---: |",
    ]
    for key in (legado_full.GROUP_REACHABLE, legado_full.GROUP_ABNORMAL, legado_full.UNJUDGED):
        lines.append(f"| {key} | {report['network_groups'].get(key, 0)} |")
    lines.extend([
        "",
        "## 轻量抽检结果（网络连通、有效搜索、必要详情目录、随机一章有效正文）",
        "",
        "| 抽检状态 | 数量 |",
        "| --- | ---: |",
    ])
    for key in (VERIFY_PASSED, VERIFY_FAILED, VERIFY_PENDING, VERIFY_NOT_RUN):
        lines.append(f"| {key} | {report['verification_counts'].get(key, 0)} |")
    lines.extend([
        "",
        f"待复核显式保留：{len(report['pending_review'])} 条；同步不误通过、不直接删除源。"
        "网络异常/未判定同样保留源，不追加自动网络标签。",
        "",
        "## 待复核明细（未执行不可信代码，仅记录可验证范围）",
        "",
        "| 快照索引 | 原因码 | 网络分组 |",
        "| ---: | --- | --- |",
    ])
    for item in report["pending_review"]:
        lines.append(
            f"| {item['snapshot_index']} | {item['reason_code']} | {item['network_verdict']} |"
        )
    lines.extend([
        "",
        "## 网络未判定明细",
        "",
        f"共 {len(report['unclassified'])} 条未追加网络分组。",
        "",
        "| 快照索引 | 网络状态 | 原因码 |",
        "| ---: | --- | --- |",
    ])
    for item in report["unclassified"]:
        lines.append(f"| {item['snapshot_index']} | {item['network_status']} | {item['reason_code']} |")
    lines.extend([
        "",
        "## 规则拒绝原因（非敏感，原条目保留供复核）",
        "",
        "| 原因码 | 数量 |",
        "| --- | ---: |",
    ])
    for key, value in report["rejection_reason_counts"].items():
        lines.append(f"| {key} | {value} |")
    if report.get("candidate_summary"):
        summary = report["candidate_summary"]
        lines.extend([
            "",
            "## 当日候选增入（仅抽检通过且网络可达）",
            "",
            f"- 存量：{summary.get('tested_existing_count', 0)}；候选：{summary.get('tested_candidate_count', 0)}；"
            f"增入：{summary.get('accepted_total', 0)}；丢弃/保留记录：{summary.get('dropped_total', 0)}",
        ])
    lines.append("")
    return "\n".join(lines)


def _candidate_meta_by_index(manifest: dict[str, Any]) -> dict[int, dict[str, Any]]:
    out = {}
    for item in manifest.get("candidates") or []:
        if isinstance(item, dict) and isinstance(item.get("candidate_index"), int):
            out[item["candidate_index"]] = item
    return out


def prepare_light_publish(
    base_dir: Path,
    results_path: Path,
    gate_path: Path,
    out_dir: Path,
    candidate_packages: list[dict[str, Any]] | None = None,
    expected_base_sha: str | None = None,
    *,
    expected_run_id: str = "",
    expected_run_attempt: str = "",
    expected_git_commit: str = "",
    expected_seed: str = "",
) -> dict[str, Any]:
    base_dir = Path(base_dir).resolve()
    out_dir = Path(out_dir).resolve()
    snapshot_path = base_dir / FULL_SNAPSHOT
    checksum_path = base_dir / FULL_CHECKSUM
    if not snapshot_path.is_file():
        raise ValueError("FULL_SNAPSHOT_MISSING")
    raw_base = snapshot_path.read_bytes()
    base_sha = _sha256_bytes(raw_base)
    if expected_base_sha is not None and base_sha != expected_base_sha:
        raise ValueError("FULL_SNAPSHOT_BASE_SHA_MISMATCH")
    if not checksum_path.is_file():
        raise ValueError("FULL_CHECKSUM_MISSING")
    fields = checksum_path.read_text("utf-8").split()
    if not fields or fields[0] != base_sha:
        raise ValueError("FULL_CHECKSUM_BASE_MISMATCH")
    base_snapshot = json.loads(raw_base.decode("utf-8"))
    if not isinstance(base_snapshot, list) or not base_snapshot:
        raise ValueError("FULL_SNAPSHOT_NOT_ARRAY")
    if _json_bytes(base_snapshot) != raw_base:
        raise ValueError("FULL_SNAPSHOT_NOT_CANONICAL")
    if not results_path or not Path(results_path).is_file():
        raise ValueError("LIGHT_RESULTS_MISSING")
    if not gate_path or not Path(gate_path).is_file():
        raise ValueError("LIGHT_GATE_MISSING")
    base_results_doc = json.loads(Path(results_path).read_text("utf-8"))
    base_gate = json.loads(Path(gate_path).read_text("utf-8"))
    if not isinstance(base_results_doc, dict) or base_results_doc.get("kind") != LIGHT_RESULTS_KIND:
        raise ValueError("LIGHT_RESULTS_INVALID")
    if not isinstance(base_gate, dict) or base_gate.get("kind") != LIGHT_GATE_KIND:
        raise ValueError("LIGHT_GATE_INVALID")
    base_plan = build_light_plan(
        len(base_snapshot), base_sha, base_results_doc.get("seed"),
        base_results_doc.get("batch_size"),
    )
    validated_base = validate_documents(
        base_snapshot, base_sha, base_plan, base_results_doc, base_gate,
        expected_collection="base",
        expected_git_commit=expected_git_commit,
        expected_run_id=expected_run_id,
        expected_run_attempt=expected_run_attempt,
        expected_seed=expected_seed,
        require_ok=True,
    )
    final_snapshot: list[Any] = [copy.deepcopy(source) for source in base_snapshot]
    final_entries: dict[int, dict[str, Any]] = {
        index: copy.deepcopy(validated_base["entries_by_index"][index])
        for index in range(len(base_snapshot))
    }
    candidate_summary: dict[str, Any] | None = None
    if candidate_packages:
        if len(candidate_packages) != 1:
            raise ValueError("SINGLE_DAILY_VALIDATION_REQUIRED")
        package = candidate_packages[0]
        for key in ("results", "gate", "manifest", "source_export", "source_meta"):
            if not package.get(key) or not Path(package[key]).is_file():
                raise ValueError(f"LIGHT_CANDIDATE_ARTIFACT_MISSING: {key}")
        export_path = Path(package["source_export"])
        meta_path = Path(package["source_meta"])
        manifest_path = Path(package["manifest"])
        kind = package["kind"]
        cand_results_doc = json.loads(Path(package["results"]).read_text("utf-8"))
        cand_gate_doc = json.loads(Path(package["gate"]).read_text("utf-8"))
        if not isinstance(cand_results_doc, dict) or cand_results_doc.get("kind") != LIGHT_RESULTS_KIND:
            raise ValueError("LIGHT_RESULTS_INVALID")
        if not isinstance(cand_gate_doc, dict) or cand_gate_doc.get("kind") != LIGHT_GATE_KIND:
            raise ValueError("LIGHT_GATE_INVALID")
        cand_snapshot, recomputed = legado_candidates.prepare_candidate_extension(
            snapshot_path, export_path, meta_path, kind,
            candidates_only=True,
        )
        if not cand_snapshot:
            raise ValueError("LIGHT_CANDIDATE_SNAPSHOT_EMPTY")
        raw_manifest = json.loads(manifest_path.read_text("utf-8"))
        if not isinstance(raw_manifest, dict):
            raise ValueError("CANDIDATE_MANIFEST_INVALID")
        if set(raw_manifest) != set(recomputed):
            raise ValueError("CANDIDATE_MANIFEST_MISMATCH: keys")
        for field in (
            "schema_version", "kind", "snapshot_mode", "base_snapshot_sha256",
            "base_total_sources",
            "source_export_sha256", "source_meta_sha256", "snapshot_sha256",
            "candidate_count", "total_sources", "candidates", "source_total",
            "rejected_count", "rejected_reasons", "filter_pipeline",
        ):
            if raw_manifest.get(field) != recomputed.get(field):
                raise ValueError(f"CANDIDATE_MANIFEST_MISMATCH: {field}")
        cand_sha = recomputed["snapshot_sha256"]
        if _sha256_bytes(_json_bytes(cand_snapshot)) != cand_sha:
            raise ValueError("CANDIDATE_SNAPSHOT_RECOMPUTE_MISMATCH")
        if (cand_results_doc.get("snapshot_sha256") != cand_sha or
                cand_gate_doc.get("snapshot_sha256") != cand_sha):
            raise ValueError("LIGHT_CANDIDATE_SNAPSHOT_MISMATCH")
        cand_seed = cand_results_doc.get("seed")
        if expected_seed and cand_seed != expected_seed:
            raise ValueError("LIGHT_SEED_MISMATCH")
        if not expected_seed and cand_seed != base_results_doc.get("seed"):
            raise ValueError("LIGHT_SEED_MISMATCH")
        cand_plan = build_light_plan(
            len(cand_snapshot), cand_sha, cand_seed,
            cand_results_doc.get("batch_size"),
        )
        validated_cand = validate_documents(
            cand_snapshot, cand_sha, cand_plan, cand_results_doc, cand_gate_doc,
            expected_collection="candidates",
            expected_git_commit=expected_git_commit,
            expected_run_id=expected_run_id,
            expected_run_attempt=expected_run_attempt,
            expected_seed=expected_seed or str(base_results_doc.get("seed") or ""),
            require_ok=True,
        )
        meta_by_index = _candidate_meta_by_index(raw_manifest)
        accepted_summary: list[dict[str, Any]] = []
        dropped_summary: list[dict[str, Any]] = []
        accepted = 0
        for offset, source in enumerate(cand_snapshot):
            entry = validated_cand["entries_by_index"][offset]
            info = meta_by_index.get(offset) or {}
            candidate_id = info.get("candidate_id")
            network = entry.get("network") or {}
            verification = entry.get("verification") or {}
            ok = (
                entry.get("state") == "RAN"
                and entry.get("error_kind") != "internal_exception"
                and network.get("status") == NETWORK_REACHABLE
                and network.get("verdict") == legado_full.GROUP_REACHABLE
                and verification.get("status") == VERIFY_PASSED
            )
            if ok:
                new_index = len(final_snapshot)
                final_snapshot.append(copy.deepcopy(source))
                copied = copy.deepcopy(entry)
                copied["snapshot_index"] = new_index
                final_entries[new_index] = copied
                accepted += 1
                accepted_summary.append({
                    "candidate_id": candidate_id,
                    "candidate_index": offset,
                    "global_snapshot_index": len(base_snapshot) + offset,
                    "snapshot_index": new_index,
                    "origins": info.get("origins", []),
                    "verification_status": VERIFY_PASSED,
                    "network_verdict": legado_full.GROUP_REACHABLE,
                })
            else:
                if entry.get("state") == "REJECTED":
                    reason = "STATE_REJECTED"
                elif entry.get("error_kind") == "internal_exception":
                    reason = "INTERNAL_EXCEPTION"
                elif verification.get("status") == VERIFY_PENDING:
                    reason = "PENDING_REVIEW"
                elif network.get("status") == NETWORK_UNREACHABLE:
                    reason = "NETWORK_NOT_REACHABLE"
                elif verification.get("status") == VERIFY_NOT_RUN:
                    reason = "VERIFICATION_NOT_RUN"
                elif network.get("status") != NETWORK_REACHABLE:
                    reason = "NETWORK_UNJUDGED"
                else:
                    reason = "READING_NOT_PASS"
                dropped_summary.append({
                    "candidate_id": candidate_id,
                    "candidate_index": offset,
                    "reason": reason,
                    "verification_status": verification.get("status"),
                    "network_verdict": network.get("verdict"),
                    "origins": info.get("origins", []),
                })
        candidate_summary = {
            "mode": "split_base_plus_candidates_lightweight",
            "kind": kind,
            "candidate_sha256": cand_sha,
            "base_snapshot_sha256": base_sha,
            "tested_existing_count": len(base_snapshot),
            "tested_candidate_count": len(cand_snapshot),
            "candidate_count": len(cand_snapshot),
            "accepted_total": accepted,
            "accepted_count": accepted,
            "dropped_total": len(dropped_summary),
            "dropped_count": len(dropped_summary),
            "accepted": accepted_summary,
            "dropped": dropped_summary,
        }
    final_sha = _sha256_bytes(_json_bytes(final_snapshot))
    if candidate_summary is not None:
        candidate_summary.update({
            "published_total_sources": len(final_snapshot),
            "published_snapshot_sha256": final_sha,
            "tested_snapshot_sha256": candidate_summary["candidate_sha256"],
        })
    merged, report = merge_light_entries(
        final_snapshot, final_entries,
        snapshot_sha256=final_sha,
        upstream_commit=base_results_doc.get("upstream_commit") or LIGHT_DEFAULT_UPSTREAM,
        generated_at=utc_now(),
        candidate_summary=candidate_summary,
        sampling_seed=str(base_results_doc.get("seed") or ""),
    )
    _auto_tag_check(merged)
    if md3_pilot._scan_summary(report):
        raise ValueError("FULL_REPORT_NOT_SANITIZED")
    # Canonical bytes exactly match what validation/checksum/manifests hash
    # (including the trailing newline); never write a different serialization.
    merged_bytes = _json_bytes(merged)
    merged_sha = _sha256_bytes(merged_bytes)
    if final_sha != _sha256_bytes(_json_bytes(final_snapshot)):
        raise ValueError("LIGHT_PUBLISH_CANONICAL_SHA_MISMATCH")
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / FULL_SNAPSHOT
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(merged_bytes)
    (out_dir / FULL_CHECKSUM).parent.mkdir(parents=True, exist_ok=True)
    (out_dir / FULL_CHECKSUM).write_text(
        f"{merged_sha}  legado-free-text-sources.json\n", encoding="utf-8", newline="\n"
    )
    existing_readme = (base_dir / FULL_README).read_text("utf-8") if (base_dir / FULL_README).is_file() else ""
    (out_dir / FULL_README).write_text(
        _update_readme_light(existing_readme, report, merged_sha, candidate_summary),
        encoding="utf-8", newline="\n",
    )
    _write_json(out_dir / FULL_REPORT_JSON, report)
    (out_dir / FULL_REPORT_MD).parent.mkdir(parents=True, exist_ok=True)
    (out_dir / FULL_REPORT_MD).write_text(
        render_light_report_md(report), encoding="utf-8", newline="\n"
    )
    manifest = {
        "schema_version": 1,
        "kind": "legado-publish-manifest",
        "validation_mode": LIGHT_MODE,
        "snapshot_path": FULL_SNAPSHOT,
        "snapshot_sha256_before": base_sha,
        "snapshot_sha256_after": merged_sha,
        "import_sha256": report["import_sha256"],
        "total_sources": report["total_sources"],
        "base_total_sources": len(base_snapshot),
        "ran_sources": report["ran_sources"],
        "rejected_sources": report["rejected_verified"],
        "batch_count": report["batch_count"],
        "network_groups": report["network_groups"],
        "verification_counts": report["verification_counts"],
        "reading_failed_reachable": 0,
        "reading_status_counts": report["reading_status_counts"],
        "classification_counts": report["classification_counts"],
        "generated_at": report["generated_at"],
        "tested_existing_count": len(base_snapshot),
        "tested_candidate_count": (
            candidate_summary["tested_candidate_count"] if candidate_summary else 0
        ),
        "candidate_accepted_total": (
            candidate_summary["accepted_total"] if candidate_summary else 0
        ),
        "candidate_summary": candidate_summary,
        "changed_files": list(FULL_PUBLISH_FILES),
        "publish_allowed": False,
        "publish_note": "manifest only; publication requires default-branch publish guard and push step",
    }
    _write_json(out_dir / "publish-manifest.json", manifest)
    return manifest


def _auto_tag_check(items: list[Any]) -> None:
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        group = item.get("bookSourceGroup")
        if not isinstance(group, str):
            continue
        tokens = [part.strip() for part in re.split(r"[,，]", group) if part.strip()]
        if "网络可达" in tokens and "网络异常" in tokens:
            raise ValueError(f"double automatic network tag at snapshot index: {index}")
        if tokens.count("网络可达") > 1 or tokens.count("网络异常") > 1:
            raise ValueError(f"duplicate automatic network tag at snapshot index: {index}")


def validate_snapshot_inputs(base_snapshot_path: Path, source_export: Path | None,
                             source_meta: Path | None, kind: str,
                             collection: str | None,
                             *, candidates_only: bool = False) -> tuple[list[Any], dict[str, Any] | None, str]:
    raw = Path(base_snapshot_path).read_bytes()
    base_snapshot = json.loads(raw.decode("utf-8"))
    if not isinstance(base_snapshot, list) or not base_snapshot:
        raise ValueError("LIGHT_SNAPSHOT_EMPTY_OR_INVALID")
    if _json_bytes(base_snapshot) != raw:
        raise ValueError("LIGHT_SNAPSHOT_NOT_CANONICAL")
    if source_export is not None or source_meta is not None:
        if source_export is None or source_meta is None:
            raise ValueError("LIGHT_CANDIDATE_SOURCE_PAIR_REQUIRED")
        snapshot, manifest = legado_candidates.prepare_candidate_extension(
            base_snapshot_path, source_export, source_meta, kind,
            candidates_only=candidates_only,
        )
        if not snapshot:
            raise ValueError("LIGHT_CANDIDATE_SNAPSHOT_EMPTY")
        return snapshot, manifest, collection or ("candidates" if candidates_only else "daily_extended")
    if candidates_only:
        raise ValueError("LIGHT_CANDIDATE_SOURCE_PAIR_REQUIRED")
    return base_snapshot, None, collection or "base"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    val = sub.add_parser("validate", help="run engine-less lightweight validation")
    val.add_argument("--base-dir", type=Path, default=Path("."))
    val.add_argument("--base-snapshot", type=Path)
    val.add_argument("--output-dir", type=Path, required=True)
    val.add_argument("--source-export", type=Path)
    val.add_argument("--source-meta", type=Path)
    val.add_argument("--kind", default="daily", choices=["daily", "weekly", "history"])
    val.add_argument("--collection", default="")
    val.add_argument("--candidates-only", action="store_true",
                     help="validate only deduplicated new candidates from source export/meta")
    val.add_argument("--upstream-commit", default=LIGHT_DEFAULT_UPSTREAM)
    val.add_argument("--seed", default="")
    val.add_argument("--batch-size", type=int, default=LIGHT_DEFAULT_BATCH_SIZE)
    val.add_argument("--workers", type=int, default=8)
    val.add_argument("--timeout", type=float, default=4.0)
    val.add_argument("--max-retries", type=int, default=1)
    val.add_argument("--host-min-interval", type=float, default=0.5)
    val.add_argument("--git-commit", default="0" * 40)
    val.add_argument("--run-id", default="0")
    val.add_argument("--run-attempt", default="1")
    val.add_argument("--frozen-at", default="")
    args = parser.parse_args(argv)
    if args.command != "validate":
        return 2
    base_snapshot_path = args.base_snapshot or (args.base_dir / FULL_SNAPSHOT)
    try:
        snapshot, manifest, collection = validate_snapshot_inputs(
            base_snapshot_path, args.source_export, args.source_meta, args.kind,
            args.collection, candidates_only=args.candidates_only,
        )
    except Exception as exc:
        print(f"LIGHT_INPUT_INVALID: {exc}", file=sys.stderr)
        return 2
    snapshot_sha = _sha256_bytes(_json_bytes(snapshot))
    stamp = utc_now()
    frozen_at = args.frozen_at or stamp
    seed = args.seed or default_light_seed()
    if not LIGHT_SEED_RE.fullmatch(seed):
        print("LIGHT_SEED_INVALID", file=sys.stderr)
        return 2
    plan = build_light_plan(len(snapshot), snapshot_sha, seed, args.batch_size)
    context = {
        "collection": collection,
        "git_commit": args.git_commit,
        "upstream_commit": args.upstream_commit,
        "snapshot_sha256": snapshot_sha,
        "plan_sha256": plan_sha256(plan),
        "run_id": str(args.run_id),
        "run_attempt": str(args.run_attempt),
        "frozen_at": frozen_at,
    }
    out = args.output_dir
    out.mkdir(parents=True, exist_ok=True)
    try:
        bundle = run_validation(
            snapshot,
            snapshot_sha256=snapshot_sha,
            upstream_commit=args.upstream_commit,
            seed=seed,
            batch_size=args.batch_size,
            context=context,
            generated_at=stamp,
            workers=args.workers,
            timeout=args.timeout,
            max_retries=args.max_retries,
            host_min_interval=args.host_min_interval,
        )
    except Exception as exc:
        print(f"LIGHT_VALIDATION_ERROR: {exc}", file=sys.stderr)
        return 3
    results = bundle["results"]
    gate = bundle["gate"]
    plan_doc = bundle["plan"]
    _write_json(out / "light-plan.json", plan_doc)
    _write_json(out / "light-results.json", results)
    _write_json(out / "light-gate.json", gate)
    if manifest is not None:
        _write_json(out / "candidate-manifest.json", manifest)
    entries = bundle["results"]["results"]
    entries_by_index = {e["snapshot_index"]: e for e in entries}
    _merged, report = merge_light_entries(
        snapshot, entries_by_index,
        snapshot_sha256=snapshot_sha,
        upstream_commit=args.upstream_commit,
        generated_at=stamp,
        sampling_seed=seed,
    )
    _write_json(out / "light-report.json", report)
    (out / "light-report.md").write_text(
        render_light_report_md(report), encoding="utf-8", newline="\n"
    )
    summary = {
        "ok": bool(gate.get("ok")),
        "kind": results.get("kind"),
        "total_sources": results.get("total_sources"),
        "eligible_sources": results.get("eligible_sources"),
        "rejected_sources": results.get("rejected_sources"),
        "batch_count": results.get("batch_count"),
        "network_groups": results.get("network_groups"),
        "verification_counts": results.get("verification_counts"),
        "candidate_count": (manifest or {}).get("candidate_count", 0),
        "errors": gate.get("errors", []),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if not gate.get("ok"):
        print("LIGHT_GATE_FAILED", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
