#!/usr/bin/env python3
"""Offline full-snapshot validation planning, aggregation and local merge.

This module never fetches a source.  It deterministically splits the fixed
snapshot's eligible sources into batches, verifies and aggregates already
sanitized batch summaries, locates interrupted batches, and locally combines
sanitized results with the original snapshot while appending network groups
and preserving every original field and existing group.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import md3_pilot  # noqa: E402

DEFAULT_SEED = "20261224"
DEFAULT_BATCH_SIZE = 20
MAX_BATCH_SIZE = 50
PER_SOURCE_TIMEOUT_SECONDS = 90
BATCH_OVERHEAD_SECONDS = 120
FULL_PLAN_KIND = "legado-full-plan"
FULL_RESULTS_KIND = "legado-full-results"
FULL_REPORT_KIND = "legado-full-merge-report"
FULL_PROGRESS_KIND = "legado-full-progress"
FULL_FREEZE_CONTEXT_KIND = "legado-full-freeze-context"
FULL_SHARD_KIND = "legado-full-shard"
FULL_SHARD_SCHEMA_VERSION = 1
DEFAULT_MAX_SHARDS = 5
SHARD_ARTIFACT_SUFFIXES = ("", "-daily", "-daily-candidates", "-trial")
RESUME_CONTEXT_KEYS = {
    "schema_version", "kind", "git_commit", "upstream_commit",
    "snapshot_sha256", "seed", "batch_size", "batch_ids",
}
RESUME_GATE_KEYS = (
    "ok", "errors", "phase", "upstream_commit", "plan_selected",
    "sample_total", "sample_passed", "sample_failed", "sample_verified",
    "sample_unverified", "unverified_ids", "classifications",
    "only_summary_checked",
)
GROUP_REACHABLE = "网络可达"
GROUP_ABNORMAL = "网络异常"
UNJUDGED = "未判定"
BATCH_ID_RE = re.compile(r"^batch_[0-9]{3}$")
DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
NETWORK_ERROR_CLASSIFICATIONS = {
    "TIMEOUT", "DNS_ERROR", "TLS_ERROR", "CONNECT_ERROR", "NETWORK_ERROR",
}
NETWORK_ERROR_KINDS = {"TIMEOUT", "DNS_ERROR", "TLS_ERROR", "CONNECT_ERROR", "IO_ERROR"}
NO_VERDICT_CLASSIFICATIONS = {
    "PATH_UNVERIFIED", "SEARCH_DIAGNOSTIC_MISSING", "SEARCH_DIAGNOSTIC_INCOMPLETE",
    "SEARCH_STATUS_UNKNOWN", "CANCELLED", "ASSERTION_MISMATCH", "UNSUPPORTED_ENTRY",
    "SAMPLE_COUNT_INVALID", "SAMPLE_PLAN_COUNT_MISMATCH", "ISOLATION_MODE_MISMATCH",
    "SYSTEM_PROXY_ACTIVE", "ISOLATION_HOST_REACHABLE", "NETWORK_POLICY_UNVERIFIED",
    "ISOLATION_CANARY_CONFIG_INVALID", "ISOLATION_CANARY_PROBE_TIMEOUT",
    "ISOLATION_CANARY_PROBE_ERROR",
}
_REJECTED_FIELDS = (
    "loginUrl", "loginUi", "loginJs", "loginCheckJs",
)


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _write_bytes_atomic(path: Path, data: bytes, *, private: bool = False) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    if private:
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
    temporary.replace(path)
    return hashlib.sha256(data).hexdigest()


def _write_json_atomic(path: Path, value: Any, *, private: bool = False) -> str:
    return _write_bytes_atomic(path, _json_bytes(value), private=private)


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).upper()


def rejection_reasons(source: Any) -> list[str]:
    """Return non-sensitive reason codes for a source rejected by md3_pilot."""
    if not isinstance(source, dict):
        return ["NOT_OBJECT"]
    reasons: list[str] = []
    if source.get("bookSourceType") != 0:
        reasons.append("BOOK_SOURCE_TYPE_NOT_TEXT")
    if source.get("enabled") is not True:
        reasons.append("DISABLED")
    for field, code in (
        ("loginUrl", "CREDENTIALS_LOGIN_URL"),
        ("loginUi", "CREDENTIALS_LOGIN_UI"),
        ("loginJs", "CREDENTIALS_LOGIN_JS"),
        ("loginCheckJs", "CREDENTIALS_LOGIN_CHECK_JS"),
    ):
        if str(source.get(field) or "").strip():
            reasons.append(code)
    if source.get("enabledCookieJar") is True:
        reasons.append("CREDENTIALS_COOKIE_JAR")
    header = source.get("header")
    if isinstance(header, str) and header.strip():
        try:
            parsed = json.loads(header)
        except Exception:
            reasons.append("CREDENTIALS_HEADER_UNPARSEABLE")
        else:
            if not isinstance(parsed, dict):
                reasons.append("CREDENTIALS_HEADER_NON_OBJECT")
            else:
                for key, value in parsed.items():
                    if (
                        str(key).lower() in md3_pilot._SENSITIVE_HEADER_KEYS
                        and str(value or "").strip()
                    ):
                        reasons.append("CREDENTIALS_SENSITIVE_HEADER")
                        break
    if not md3_pilot.is_public_source_url(source.get("bookSourceUrl")):
        reasons.append("BASE_URL_NOT_PUBLIC")
    toc = source.get("ruleToc")
    content = source.get("ruleContent")
    if not isinstance(toc, dict) or not str(toc.get("chapterList") or "").strip():
        reasons.append("TOC_RULE_MISSING")
    if not isinstance(content, dict) or not str(content.get("content") or "").strip():
        reasons.append("CONTENT_RULE_MISSING")
    entry, explore_url = md3_pilot._choose_entry(source)
    if not entry:
        reasons.append("ENTRY_MISSING")
    else:
        base = str(source.get("bookSourceUrl") or "")
        raw_entry = str(source.get("searchUrl") or "") if entry == "search" else explore_url
        _, _, malformed = md3_pilot._split_url_option(raw_entry)
        entry_url = md3_pilot._resolved_url(base, raw_entry)
        if malformed:
            reasons.append("ENTRY_URL_OPTIONS_MALFORMED")
        elif not entry_url or not md3_pilot.is_public_source_url(entry_url):
            reasons.append("ENTRY_URL_NOT_PUBLIC")
    for key in md3_pilot.RULE_KEYS:
        if md3_pilot._rule_modes(source.get(key))[2]:
            reasons.append(f"AMBIGUOUS_RULE_{_snake(key.removeprefix('rule'))}")
    if md3_pilot._url_modes(source.get("searchUrl"))[2]:
        reasons.append("AMBIGUOUS_SEARCH_URL")
    if md3_pilot._url_modes(explore_url)[2]:
        reasons.append("AMBIGUOUS_EXPLORE_URL")
    for key in ("searchUrl", "exploreUrl", *md3_pilot.RULE_KEYS):
        if not md3_pilot._public_url_literals(source.get(key)):
            reasons.append("PRIVATE_URL_LITERAL")
            break
    return sorted(set(reasons)) or ["ELIGIBILITY_REJECTED"]


def build_full_plan(
    snapshot: list[Any],
    snapshot_sha256: str,
    seed: str = DEFAULT_SEED,
    batch_size: int = DEFAULT_BATCH_SIZE,
    *,
    batch_mode: str = "fixed",
    duration_history: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(snapshot, list):
        raise ValueError("snapshot root must be an array")
    if not isinstance(seed, str) or not seed.strip():
        raise ValueError("seed must be a non-empty string")
    if batch_mode not in ("fixed", "balanced"):
        raise ValueError("batch_mode must be fixed or balanced")
    if (
        not isinstance(batch_size, int)
        or isinstance(batch_size, bool)
        or not 1 <= batch_size <= MAX_BATCH_SIZE
    ):
        raise ValueError(f"batch_size must be between 1 and {MAX_BATCH_SIZE}")
    eligible: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for index, source in enumerate(snapshot):
        if md3_pilot._eligible(source):
            entry, explore_url = md3_pilot._choose_entry(source)
            mode, _ = md3_pilot._mode_for_entry(source, entry, explore_url)
            eligible.append({
                "snapshot_index": index,
                "entry": entry,
                "mode": mode,
            })
        else:
            rejected.append({
                "snapshot_index": index,
                "reason_codes": rejection_reasons(source),
            })

    def _make_batch(batch_number: int, items: list[dict[str, Any]]) -> dict[str, Any]:
        batch_id = f"batch_{batch_number:03d}"
        samples = [
            {
                "id": f"sample_{offset}",
                "mode": item["mode"],
                "entry": item["entry"],
                "snapshot_index": item["snapshot_index"],
            }
            for offset, item in enumerate(items, 1)
        ]
        return {
            "batch_id": batch_id,
            "sample_count": len(samples),
            "timeout_seconds": PER_SOURCE_TIMEOUT_SECONDS * len(samples) + BATCH_OVERHEAD_SECONDS,
            "samples": samples,
        }

    batches: list[dict[str, Any]] = []
    if batch_mode == "balanced" and eligible:
        # Greedy longest-processing-time balancing by historical per-source
        # durations; sources without history fall back to unit count.  Batch
        # count and max batch size stay identical to the fixed planner.
        history = duration_history or {}
        if isinstance(history, dict) and isinstance(history.get("source_durations"), dict):
            history = history["source_durations"]
        if not isinstance(history, dict):
            history = {}

        def _estimate(item: dict[str, Any]) -> float:
            value = history.get(str(item["snapshot_index"]))
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return 1.0
            number = float(value)
            if number <= 0 or number != number or number == float("inf"):
                return 1.0
            return number

        batch_count = (len(eligible) + batch_size - 1) // batch_size
        loads = [0.0] * batch_count
        buckets: list[list[dict[str, Any]]] = [[] for _ in range(batch_count)]
        ordered = sorted(
            range(len(eligible)),
            key=lambda idx: (-_estimate(eligible[idx]), eligible[idx]["snapshot_index"]),
        )
        for idx in ordered:
            candidates = [b for b in range(batch_count) if len(buckets[b]) < batch_size]
            target = min(candidates, key=lambda b: (loads[b], len(buckets[b]), b))
            buckets[target].append(eligible[idx])
            loads[target] += _estimate(eligible[idx])
        for batch_number, bucket in enumerate(buckets, 1):
            bucket.sort(key=lambda item: item["snapshot_index"])
            batches.append(_make_batch(batch_number, bucket))
    else:
        for batch_number, start in enumerate(range(0, len(eligible), batch_size), 1):
            chunk = eligible[start:start + batch_size]
            batches.append(_make_batch(batch_number, chunk))
    plan = {
        "schema_version": 1,
        "kind": FULL_PLAN_KIND,
        "snapshot_sha256": snapshot_sha256,
        "seed": seed,
        "total_sources": len(snapshot),
        "eligible_sources": len(eligible),
        "rejected_sources": len(rejected),
        "batch_size": batch_size,
        "batch_count": len(batches),
        "per_source_timeout_seconds": PER_SOURCE_TIMEOUT_SECONDS,
        "batch_overhead_seconds": BATCH_OVERHEAD_SECONDS,
        "batches": batches,
        "rejected": rejected,
    }
    if batch_mode == "balanced":
        plan["batch_mode"] = "balanced"
        plan["batch_balancing"] = "greedy_history_duration_or_unit_count"
    return plan


def _validate_plan_shape(plan: Any) -> None:
    if not isinstance(plan, dict):
        raise ValueError("full plan must be an object")
    if plan.get("schema_version") != 1 or plan.get("kind") != FULL_PLAN_KIND:
        raise ValueError("invalid full plan schema")
    batch_size = plan.get("batch_size")
    if (
        not isinstance(batch_size, int)
        or isinstance(batch_size, bool)
        or not 1 <= batch_size <= MAX_BATCH_SIZE
    ):
        raise ValueError("invalid full plan batch_size")
    total_sources = plan.get("total_sources")
    if (
        not isinstance(total_sources, int)
        or isinstance(total_sources, bool)
        or total_sources < 0
    ):
        raise ValueError("invalid full plan total_sources")
    batches = plan.get("batches")
    if not isinstance(batches, list):
        raise ValueError("full plan batches must be a list")
    seen_ids: set[str] = set()
    seen_indices: set[int] = set()
    for batch in batches:
        if not isinstance(batch, dict):
            raise ValueError("malformed batch entry")
        batch_id = batch.get("batch_id")
        if not isinstance(batch_id, str) or not BATCH_ID_RE.fullmatch(batch_id):
            raise ValueError("invalid batch id")
        if batch_id in seen_ids:
            raise ValueError("duplicate batch id")
        seen_ids.add(batch_id)
        samples = batch.get("samples")
        if not isinstance(samples, list) or not 1 <= len(samples) <= MAX_BATCH_SIZE:
            raise ValueError("invalid batch samples")
        if batch.get("sample_count") != len(samples):
            raise ValueError("batch sample_count mismatch")
        timeout = batch.get("timeout_seconds")
        if timeout != PER_SOURCE_TIMEOUT_SECONDS * len(samples) + BATCH_OVERHEAD_SECONDS:
            raise ValueError("batch timeout mismatch")
        for offset, sample in enumerate(samples, 1):
            if not isinstance(sample, dict):
                raise ValueError("malformed batch sample")
            if sample.get("id") != f"sample_{offset}":
                raise ValueError("batch sample ids must be sequential")
            if sample.get("mode") not in md3_pilot.MODES:
                raise ValueError("invalid batch sample mode")
            if sample.get("entry") not in md3_pilot.ENTRIES:
                raise ValueError("invalid batch sample entry")
            index = sample.get("snapshot_index")
            if (
                not isinstance(index, int)
                or isinstance(index, bool)
                or not 0 <= index < total_sources
            ):
                raise ValueError("invalid batch snapshot index")
            if index in seen_indices:
                raise ValueError("duplicate snapshot index in full plan")
            seen_indices.add(index)
    rejected = plan.get("rejected")
    if not isinstance(rejected, list):
        raise ValueError("full plan rejected must be a list")
    for item in rejected:
        if not isinstance(item, dict):
            raise ValueError("malformed rejected entry")
        index = item.get("snapshot_index")
        if (
            not isinstance(index, int)
            or isinstance(index, bool)
            or not 0 <= index < total_sources
        ):
            raise ValueError("invalid rejected snapshot index")
        if index in seen_indices:
            raise ValueError("duplicate snapshot index between rejected and batches")
        seen_indices.add(index)
        codes = item.get("reason_codes")
        if (
            not isinstance(codes, list)
            or not codes
            or not all(isinstance(code, str) and code for code in codes)
        ):
            raise ValueError("invalid rejection reason codes")
    if seen_indices != set(range(total_sources)):
        raise ValueError("full plan indices do not cover snapshot exactly once")


def verify_plan_against_snapshot(
    plan: Any,
    snapshot: list[Any],
    snapshot_sha256: str,
) -> dict[str, Any]:
    _validate_plan_shape(plan)
    if plan.get("snapshot_sha256") != snapshot_sha256:
        raise ValueError("full plan snapshot hash does not match snapshot")
    if plan.get("batch_mode") == "balanced":
        # Balanced plans use the same batch schema/capacity/coverage contract
        # but assignment depends on the frozen historical duration snapshot, so
        # verify eligibility/rejection coverage and sorted sample bindings.
        eligible_indices = {
            index for index, source in enumerate(snapshot) if md3_pilot._eligible(source)
        }
        rejected_expected = {
            index for index, source in enumerate(snapshot) if not md3_pilot._eligible(source)
        }
        if plan.get("eligible_sources") != len(eligible_indices):
            raise ValueError("balanced full plan eligible count mismatch")
        if plan.get("rejected_sources") != len(rejected_expected):
            raise ValueError("balanced full plan rejected count mismatch")
        seen_batches: set[int] = set()
        batch_size = plan.get("batch_size")
        expected_batch_count = ((len(eligible_indices) + batch_size - 1) // batch_size)
        if plan.get("batch_count") != expected_batch_count or len(plan["batches"]) != expected_batch_count:
            raise ValueError("balanced full plan batch count mismatch")
        for batch in plan["batches"]:
            indices = [sample["snapshot_index"] for sample in batch["samples"]]
            if indices != sorted(indices):
                raise ValueError("balanced full plan batch samples not in snapshot order")
            if len(indices) > batch_size:
                raise ValueError("balanced full plan batch exceeds batch_size")
            for sample in batch["samples"]:
                index = sample["snapshot_index"]
                if index not in eligible_indices or index in seen_batches:
                    raise ValueError("balanced full plan eligible index mismatch or duplicate")
                entry, explore_url = md3_pilot._choose_entry(snapshot[index])
                mode, _ = md3_pilot._mode_for_entry(snapshot[index], entry, explore_url)
                if sample["entry"] != entry or sample["mode"] != mode:
                    raise ValueError("balanced full plan sample binding changed")
                seen_batches.add(index)
        if seen_batches != eligible_indices:
            raise ValueError("balanced full plan does not cover every eligible source")
        rejected_seen = set()
        for item in plan["rejected"]:
            index = item["snapshot_index"]
            if index not in rejected_expected or index in rejected_seen:
                raise ValueError("balanced full plan rejected index mismatch or duplicate")
            if item["reason_codes"] != rejection_reasons(snapshot[index]):
                raise ValueError("balanced full plan rejection reason mismatch")
            rejected_seen.add(index)
        if rejected_seen != rejected_expected:
            raise ValueError("balanced full plan rejected coverage mismatch")
        return plan
    expected = build_full_plan(
        snapshot,
        snapshot_sha256,
        str(plan.get("seed", DEFAULT_SEED)),
        int(plan.get("batch_size", DEFAULT_BATCH_SIZE)),
    )
    normalized = plan
    if plan.get("batch_mode") == "fixed":
        normalized = dict(plan)
        normalized.pop("batch_mode")
    if expected != normalized:
        raise ValueError("full plan does not match snapshot eligibility and batches")
    return plan


def freeze_full_context(
    plan: dict[str, Any],
    snapshot_sha256: str,
    upstream_commit: str,
    git_commit: str,
    run_id: str = "",
    run_attempt: str = "",
    collection: str = "base",
    frozen_at: str | None = None,
) -> dict[str, Any]:
    """Freeze baseline/code/upstream/date/run-attempt bindings for one daily run."""
    _validate_plan_shape(plan)
    if plan.get("snapshot_sha256") != snapshot_sha256:
        raise ValueError("freeze context snapshot mismatch")
    if not isinstance(upstream_commit, str) or not re.fullmatch(r"[0-9a-f]{40}", upstream_commit):
        raise ValueError("freeze context upstream commit invalid")
    if not isinstance(git_commit, str) or not re.fullmatch(r"[0-9a-f]{40}", git_commit):
        raise ValueError("freeze context git commit invalid")
    for value in (run_id, run_attempt):
        if value and not re.fullmatch(r"[0-9]+", str(value)):
            raise ValueError("freeze context run id/attempt invalid")
    if collection not in ("base", "candidates", "daily", "weekly", "monthly", "trial"):
        raise ValueError("freeze context collection invalid")
    now = frozen_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    plan_sha = hashlib.sha256(_json_bytes(plan)).hexdigest()
    return {
        "schema_version": 1,
        "kind": FULL_FREEZE_CONTEXT_KIND,
        "collection": collection,
        "git_commit": git_commit,
        "upstream_commit": upstream_commit,
        "snapshot_sha256": snapshot_sha256,
        "plan_sha256": plan_sha,
        "seed": plan.get("seed"),
        "batch_size": plan.get("batch_size"),
        "batch_mode": plan.get("batch_mode", "fixed"),
        "batch_ids": [batch["batch_id"] for batch in plan.get("batches", [])],
        "run_id": str(run_id),
        "run_attempt": str(run_attempt),
        "frozen_at": now,
    }


def _context_errors(context: Any, plan: dict[str, Any], snapshot_sha256: str,
                    upstream_commit: str | None = None) -> list[str]:
    errors: list[str] = []
    if not isinstance(context, dict):
        return ["FREEZE_CONTEXT_INVALID"]
    if context.get("schema_version") != 1 or context.get("kind") != FULL_FREEZE_CONTEXT_KIND:
        errors.append("FREEZE_CONTEXT_KIND_INVALID")
    plan_sha = hashlib.sha256(_json_bytes(plan)).hexdigest()
    if context.get("plan_sha256") != plan_sha:
        errors.append("FREEZE_CONTEXT_PLAN_MISMATCH")
    if context.get("snapshot_sha256") != snapshot_sha256:
        errors.append("FREEZE_CONTEXT_SNAPSHOT_MISMATCH")
    if upstream_commit and context.get("upstream_commit") != upstream_commit:
        errors.append("FREEZE_CONTEXT_UPSTREAM_MISMATCH")
    if not isinstance(context.get("git_commit"), str) or not re.fullmatch(
            r"[0-9a-f]{40}", str(context.get("git_commit") or "")):
        errors.append("FREEZE_CONTEXT_GIT_COMMIT_INVALID")
    if context.get("batch_ids") != [batch["batch_id"] for batch in plan.get("batches", [])]:
        errors.append("FREEZE_CONTEXT_BATCH_IDS_MISMATCH")
    if context.get("seed") != plan.get("seed") or context.get("batch_size") != plan.get("batch_size"):
        errors.append("FREEZE_CONTEXT_PLAN_PARAMS_MISMATCH")
    return errors


def build_shards(plan: dict[str, Any], max_shards: int = DEFAULT_MAX_SHARDS,
                 select: str = "") -> list[dict[str, Any]]:
    """Deterministically balance batches across at most max_shards shards.

    select restricts execution to the exact validated batch_id set while
    preserving the ownership mapping of the full balanced matrix.
    """
    _validate_plan_shape(plan)
    batches = plan.get("batches") or []
    if not batches:
        return []
    selected_ids = set(batch_list(plan, select)) if select else None
    limit = max(1, int(max_shards))
    shard_count = min(limit, len(batches))
    loads = [0] * shard_count
    assigned: list[list[dict[str, Any]]] = [[] for _ in range(shard_count)]
    ordered = sorted(
        batches,
        key=lambda b: (-int(b["timeout_seconds"]), b["batch_id"]),
    )
    plan_order = {b["batch_id"]: i for i, b in enumerate(batches)}
    for batch in ordered:
        target = min(range(shard_count), key=lambda i: (loads[i], len(assigned[i]), i))
        assigned[target].append(batch)
        loads[target] += int(batch["timeout_seconds"])
    shards = []
    for index, items in enumerate(assigned, 1):
        items.sort(key=lambda b: plan_order[b["batch_id"]])
        if selected_ids is not None:
            items = [b for b in items if b["batch_id"] in selected_ids]
        if not items:
            continue
        shards.append({
            "shard_id": f"shard_{index:02d}",
            "batches": [b["batch_id"] for b in items],
            "batch_timeout_sum_seconds": sum(int(b["timeout_seconds"]) for b in items),
        })
    return shards


def validate_shard_documents(
    plan: dict[str, Any],
    shard_documents: Any,
    *,
    expected_shards: list[dict[str, Any]] | None = None,
    context: dict[str, Any] | None = None,
    plan_sha256: str | None = None,
    context_sha256: str | None = None,
    expected_apk_manifest_sha256: str | None = None,
) -> dict[str, Any]:
    """Strictly verify shard ownership/status/context before central aggregation."""
    _validate_plan_shape(plan)
    plan_sha = plan_sha256 or hashlib.sha256(_json_bytes(plan)).hexdigest()
    expected = expected_shards if expected_shards is not None else build_shards(plan)
    expected_map = {item["shard_id"]: list(item["batches"]) for item in expected}
    expected_union = {bid for item in expected for bid in item["batches"]}
    expected_batches = [
        b["batch_id"] for b in plan.get("batches", [])
        if b["batch_id"] in expected_union
    ]
    if shard_documents is None:
        raise ValueError("SHARDS_MISSING")
    if isinstance(shard_documents, dict):
        docs = list(shard_documents.values())
    elif isinstance(shard_documents, list):
        docs = list(shard_documents)
    else:
        raise ValueError("SHARDS_INVALID")
    enforce_context_sha = context_sha256 is not None
    if context_sha256 is None and context is not None:
        context_sha256 = hashlib.sha256(_json_bytes(context)).hexdigest()
    by_id: dict[str, dict[str, Any]] = {}
    doc_apk_digests: list[str] = []
    errors: list[str] = []
    for doc in docs:
        if not isinstance(doc, dict):
            errors.append("SHARD_DOCUMENT_INVALID")
            continue
        shard_id = doc.get("shard_id")
        if not isinstance(shard_id, str) or shard_id not in expected_map:
            errors.append("SHARD_UNEXPECTED_ID")
            continue
        if shard_id in by_id:
            errors.append("SHARD_DUPLICATE_ID")
            continue
        by_id[shard_id] = doc
        if doc.get("schema_version") != FULL_SHARD_SCHEMA_VERSION or doc.get("kind") != FULL_SHARD_KIND:
            errors.append("SHARD_SCHEMA_INVALID")
        if doc.get("status") != "ok":
            errors.append("SHARD_STATUS_NOT_OK")
        if doc.get("timed_out") not in (False, None):
            errors.append("SHARD_TIMED_OUT")
        if doc.get("isolation_ok") is not True:
            errors.append("SHARD_ISOLATION_FAILED")
        if doc.get("apk_verified") is not True:
            errors.append("SHARD_APK_NOT_VERIFIED")
        apk_digest = doc.get("apk_manifest_sha256")
        if not isinstance(apk_digest, str) or not DIGEST_RE.fullmatch(apk_digest):
            errors.append("SHARD_APK_MANIFEST_MISSING")
        else:
            doc_apk_digests.append(apk_digest)
        if (expected_apk_manifest_sha256 is not None
                and apk_digest != expected_apk_manifest_sha256):
            errors.append("SHARD_APK_MANIFEST_MISMATCH")
        if doc.get("plan_sha256") != plan_sha:
            errors.append("SHARD_PLAN_MISMATCH")
        if context is not None:
            if doc.get("snapshot_sha256") != context.get("snapshot_sha256"):
                errors.append("SHARD_SNAPSHOT_MISMATCH")
            if doc.get("upstream_commit") != context.get("upstream_commit"):
                errors.append("SHARD_UPSTREAM_MISMATCH")
            if doc.get("git_commit") != context.get("git_commit"):
                errors.append("SHARD_GIT_COMMIT_MISMATCH")
            if str(doc.get("run_id") or "") != str(context.get("run_id") or ""):
                errors.append("SHARD_RUN_ID_MISMATCH")
            if str(doc.get("run_attempt") or "") != str(context.get("run_attempt") or ""):
                errors.append("SHARD_RUN_ATTEMPT_MISMATCH")
        if enforce_context_sha and doc.get("context_sha256") != context_sha256:
            errors.append("SHARD_CONTEXT_SHA_MISMATCH")
        assigned = doc.get("assigned_batches")
        verified = doc.get("verified_batches")
        if assigned != expected_map[shard_id]:
            errors.append("SHARD_ASSIGNED_BATCHES_MISMATCH")
        if not isinstance(verified, list) or verified != assigned:
            errors.append("SHARD_VERIFIED_BATCHES_INCOMPLETE")
        if doc.get("errors"):
            errors.append("SHARD_ERRORS_PRESENT")
    if len(set(doc_apk_digests)) > 1:
        errors.append("SHARD_APK_MANIFEST_MISMATCH")
    if expected_apk_manifest_sha256 is None and doc_apk_digests:
        if len(set(doc_apk_digests)) == 1 and len(doc_apk_digests) == len(by_id):
            expected_apk_manifest_sha256 = doc_apk_digests[0]
    missing_shards = [sid for sid in expected_map if sid not in by_id]
    missing_batches: list[str] = []
    duplicate_batches: list[str] = []
    seen_batches: list[str] = []
    for sid, doc in by_id.items():
        for bid in doc.get("verified_batches") or []:
            if not isinstance(bid, str) or bid not in expected_batches:
                errors.append("SHARD_UNKNOWN_BATCH")
                continue
            if bid in seen_batches:
                duplicate_batches.append(bid)
            seen_batches.append(bid)
            if bid not in expected_map[sid]:
                errors.append("SHARD_BATCH_NOT_OWNED")
    for bid in expected_batches:
        if bid not in seen_batches:
            missing_batches.append(bid)
    if missing_shards:
        errors.append("SHARDS_MISSING")
    if missing_batches:
        errors.append("SHARD_BATCHES_MISSING")
    if duplicate_batches:
        errors.append("SHARD_BATCHES_DUPLICATED")
    errors = list(dict.fromkeys(errors))
    if errors:
        raise ValueError("SHARD_VERIFICATION_FAILED: " + ",".join(errors))
    return {
        "ok": True,
        "expected_shards": [item["shard_id"] for item in expected],
        "verified_shards": [item["shard_id"] for item in expected],
        "verified_batches": list(expected_batches),
        "missing_shards": [],
        "missing_batches": [],
        "duplicate_batches": [],
        "unexpected_shards": [],
        "apk_verified": True,
        "isolation_ok": True,
        "timed_out": False,
        "plan_sha256": plan_sha,
        "context_sha256": context_sha256,
        "apk_manifest_sha256": expected_apk_manifest_sha256,
        "all_ok": True,
    }


def shard_gate_errors(gate: Any) -> list[str]:
    """Return strict shard-gate failures when a gate carries sharded proof."""
    if not isinstance(gate, dict) or "shards" not in gate:
        return []
    shards = gate.get("shards")
    if not isinstance(shards, dict):
        return ["FULL_GATE_SHARDS_INVALID"]
    errors: list[str] = []
    if shards.get("all_ok") is not True:
        errors.append("FULL_GATE_SHARDS_NOT_OK")
    for key in ("missing_shards", "missing_batches", "duplicate_batches", "unexpected_shards"):
        if shards.get(key):
            errors.append(f"FULL_GATE_{key.upper()}")
    for key in ("apk_verified", "isolation_ok"):
        if shards.get(key) is not True:
            errors.append(f"FULL_GATE_{key.upper()}_FALSE")
    if shards.get("timed_out") is not False:
        errors.append("FULL_GATE_SHARD_TIMEOUT")
    if not shards.get("verified_batches"):
        errors.append("FULL_GATE_SHARD_BATCHES_EMPTY")
    return errors


def batch_plan_for(plan: dict[str, Any], batch_id: str) -> dict[str, Any]:
    _validate_plan_shape(plan)
    if not isinstance(batch_id, str) or not BATCH_ID_RE.fullmatch(batch_id):
        raise ValueError("invalid batch id")
    for batch in plan.get("batches", []):
        if batch.get("batch_id") == batch_id:
            return {
                "schema_version": 2,
                "selected": len(batch["samples"]),
                "seed": plan["seed"],
                "snapshot_sha256": plan["snapshot_sha256"],
                "samples": [
                    {
                        "id": sample["id"],
                        "mode": sample["mode"],
                        "entry": sample["entry"],
                    }
                    for sample in batch["samples"]
                ],
            }
    raise ValueError(f"unknown batch id: {batch_id}")


def batch_meta(plan: dict[str, Any], batch_id: str) -> tuple[int, int]:
    _validate_plan_shape(plan)
    if not isinstance(batch_id, str) or not BATCH_ID_RE.fullmatch(batch_id):
        raise ValueError("invalid batch id")
    for batch in plan.get("batches", []):
        if batch.get("batch_id") == batch_id:
            return int(batch["sample_count"]), int(batch["timeout_seconds"])
    raise ValueError(f"unknown batch id: {batch_id}")


def batch_list(plan: dict[str, Any], select: str = "") -> list[str]:
    _validate_plan_shape(plan)
    known = [batch["batch_id"] for batch in plan.get("batches", [])]
    if not select:
        return known
    requested: list[str] = []
    for raw in select.split(","):
        token = raw.strip()
        if not token or not BATCH_ID_RE.fullmatch(token):
            raise ValueError("invalid batch selection")
        if token in requested:
            raise ValueError("duplicate batch selection")
        if token not in known:
            raise ValueError("unknown batch selection")
        requested.append(token)
    return [batch_id for batch_id in known if batch_id in requested]


def batch_samples_for(
    plan: dict[str, Any],
    snapshot: list[Any],
    snapshot_sha256: str,
    batch_id: str,
) -> list[dict[str, Any]]:
    verify_plan_against_snapshot(plan, snapshot, snapshot_sha256)
    if not isinstance(batch_id, str) or not BATCH_ID_RE.fullmatch(batch_id):
        raise ValueError("invalid batch id")
    for batch in plan.get("batches", []):
        if batch.get("batch_id") != batch_id:
            continue
        samples: list[dict[str, Any]] = []
        for planned in batch["samples"]:
            index = planned["snapshot_index"]
            source = snapshot[index]
            if not md3_pilot._eligible(source):
                raise ValueError("planned source is not eligible")
            entry, explore_url = md3_pilot._choose_entry(source)
            mode, _ = md3_pilot._mode_for_entry(source, entry, explore_url)
            if entry != planned["entry"] or mode != planned["mode"]:
                raise ValueError("planned source binding changed")
            device_source = copy.deepcopy(source)
            # Official BookSource.kt defaults enabledCookieJar to true when the
            # JSON field is absent.  The device plan is a private copy used only
            # for this test process; make that default explicit false so the
            # credential gate does not reject otherwise eligible sources.  An
            # explicit true value is still rejected by eligibility above and
            # the original snapshot/import JSON is never mutated.
            if "enabledCookieJar" not in device_source:
                device_source["enabledCookieJar"] = False
            samples.append({
                "id": planned["id"],
                "mode": mode,
                "entry": entry,
                "keyword": md3_pilot._sample_keyword(source) if entry == "search" else "",
                "exploreUrl": explore_url if entry == "explore" else "",
                "source": device_source,
            })
        return samples
    raise ValueError(f"unknown batch id: {batch_id}")


def _known_2xx(attempt: dict[str, Any]) -> bool:
    status = attempt.get("http_status")
    return (
        attempt.get("http_status_known") is True
        and isinstance(status, int)
        and not isinstance(status, bool)
        and 200 <= status <= 299
        and attempt.get("interception") == "NONE"
    )


def network_verdict(case: dict[str, Any]) -> tuple[str | None, str]:
    """Map one verified sanitized sample case to a network group or no verdict."""
    status = case.get("status")
    classification = str(case.get("classification") or "UNKNOWN")
    planned_entry = case.get("planned_entry")
    if status == "UNVERIFIED" or classification == "PATH_UNVERIFIED":
        return None, "PATH_UNVERIFIED"
    if classification in NO_VERDICT_CLASSIFICATIONS:
        return None, classification
    if classification.startswith("ENGINE_ERROR_"):
        return None, "ENGINE_ERROR"
    if status == "PASS" and classification == "OK":
        return GROUP_REACHABLE, "READING_OK"
    if classification in NETWORK_ERROR_CLASSIFICATIONS:
        return GROUP_ABNORMAL, f"NETWORK_ERROR_{classification}"
    if classification == "CONTENT_QUALITY_LOW":
        return GROUP_REACHABLE, "READING_QUALITY_LOW"
    diagnostics = case.get("search_diagnostics")
    attempts = diagnostics.get("attempts", []) if isinstance(diagnostics, dict) else []
    if not attempts:
        if planned_entry == "explore":
            return None, "NO_NETWORK_DIAGNOSTIC_EXPLORE"
        return None, f"NO_NETWORK_DIAGNOSTIC_{classification}"
    last = attempts[-1]
    outcome = last.get("outcome")
    if outcome == "INTERCEPTED":
        interception = str(last.get("interception") or "UNKNOWN")
        return GROUP_ABNORMAL, f"INTERCEPTED_{interception}"
    if outcome == "RATE_LIMITED":
        return GROUP_ABNORMAL, "RATE_LIMITED"
    if outcome == "HTTP_ERROR":
        http_status = last.get("http_status")
        if (
            isinstance(http_status, int)
            and not isinstance(http_status, bool)
            and 100 <= http_status <= 599
        ):
            return GROUP_ABNORMAL, f"HTTP_STATUS_{http_status}"
        return None, "HTTP_STATUS_UNKNOWN"
    if outcome == "NO_RESPONSE":
        error_kind = str(last.get("error_kind") or "UNKNOWN")
        if error_kind in NETWORK_ERROR_KINDS:
            return GROUP_ABNORMAL, f"NETWORK_ERROR_{error_kind}"
        return None, f"ERROR_KIND_{error_kind}"
    if outcome == "STATUS_UNKNOWN":
        return None, "HTTP_STATUS_UNKNOWN"
    if outcome == "RESULT_UNKNOWN":
        return None, "RESULT_UNKNOWN"
    if outcome == "RESULTS":
        if _known_2xx(last):
            return GROUP_REACHABLE, "HTTP_2XX_RESULTS_READING_FAILED"
        return None, "RESULTS_STATUS_UNKNOWN"
    if outcome == "EMPTY_RESULT":
        if _known_2xx(last):
            return GROUP_REACHABLE, "HTTP_2XX_SEARCH_EMPTY_READING_FAILED"
        return None, "EMPTY_RESULT_STATUS_UNKNOWN"
    return None, "OUTCOME_UNKNOWN"


def _verify_and_sanitize_batch(
    plan: dict[str, Any],
    batch: dict[str, Any],
    summary: Any,
    upstream_commit: str,
) -> tuple[dict[str, Any] | None, list[str]]:
    batch_id = batch["batch_id"]
    batch_plan = batch_plan_for(plan, batch_id)
    expected_count = len(batch["samples"])
    result = md3_pilot.verify_samples(
        summary,
        batch_plan,
        upstream_commit,
        expected_samples=expected_count,
        max_samples=MAX_BATCH_SIZE,
        batch_id=batch_id,
    )
    if not result["ok"]:
        return None, [f"{batch_id}: {error}" for error in result["errors"]]
    try:
        clean = md3_pilot.sanitize_samples(
            summary,
            batch_plan,
            upstream_commit,
            expected_samples=expected_count,
            max_samples=MAX_BATCH_SIZE,
            batch_id=batch_id,
        )
    except ValueError:
        return None, [f"{batch_id}: sanitized summary rebuild failed"]
    return clean, []


def _failed_gate(
    errors: list[str],
    missing_batches: list[str],
    invalid_batches: list[str],
) -> dict[str, Any]:
    return {
        "ok": False,
        "errors": errors[:80],
        "phase": "full",
        "missing_batches": missing_batches,
        "invalid_batches": invalid_batches,
    }


def _expected_frozen_shards(plan: dict[str, Any], frozen_shards: Any) -> list[dict[str, Any]]:
    plan_sha = hashlib.sha256(_json_bytes(plan)).hexdigest()
    if not isinstance(frozen_shards, dict):
        raise ValueError("FROZEN_SHARDS_INVALID")
    if frozen_shards.get("schema_version") != 1 or frozen_shards.get("kind") != "legado-full-shards":
        raise ValueError("FROZEN_SHARDS_INVALID")
    if frozen_shards.get("plan_sha256") != plan_sha:
        raise ValueError("FROZEN_SHARDS_PLAN_MISMATCH")
    max_shards = frozen_shards.get("max_shards")
    if not isinstance(max_shards, int) or isinstance(max_shards, bool) or not 1 <= max_shards <= DEFAULT_MAX_SHARDS:
        raise ValueError("FROZEN_SHARDS_INVALID")
    listed = frozen_shards.get("shards")
    computed = build_shards(plan, max_shards)
    if not isinstance(listed, list) or not listed:
        raise ValueError("FROZEN_SHARDS_MATRIX_MISMATCH")
    if listed == computed:
        return computed
    selected = frozen_shards.get("selected_batches")
    if not isinstance(selected, list) or not selected:
        raise ValueError("FROZEN_SHARDS_MATRIX_MISMATCH")
    if len(selected) != len(set(selected)):
        raise ValueError("FROZEN_SHARDS_MATRIX_MISMATCH")
    plan_ids = [batch["batch_id"] for batch in plan["batches"]]
    if any(bid not in plan_ids for bid in selected) or selected != [bid for bid in plan_ids if bid in set(selected)]:
        raise ValueError("FROZEN_SHARDS_MATRIX_MISMATCH")
    selected_set = set(selected)
    timeout_by_id = {batch["batch_id"]: int(batch["timeout_seconds"]) for batch in plan["batches"]}
    expected_filtered = []
    for item in computed:
        batches = [bid for bid in item["batches"] if bid in selected_set]
        if not batches:
            continue
        expected_filtered.append({
            "shard_id": item["shard_id"],
            "batches": batches,
            "batch_timeout_sum_seconds": sum(timeout_by_id[bid] for bid in batches),
        })
    if listed != expected_filtered:
        raise ValueError("FROZEN_SHARDS_MATRIX_MISMATCH")
    return expected_filtered


def _stage_shard_batch_pair(
    plan: dict[str, Any],
    batch: dict[str, Any],
    summary_path: Path,
    gate_path: Path,
    upstream_commit: str,
    dest_batch_dir: Path,
) -> None:
    batch_id = batch["batch_id"]
    if not summary_path.is_file() or not gate_path.is_file():
        raise ValueError(f"SHARD_BATCH_PROOF_INCOMPLETE: {batch_id}")
    try:
        summary = json.loads(summary_path.read_text("utf-8"))
        gate = json.loads(gate_path.read_text("utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"SHARD_BATCH_INVALID: {batch_id}") from exc
    clean, _errors = _verify_and_sanitize_batch(plan, batch, summary, upstream_commit)
    if clean is None or clean.get("batch_id") != batch_id:
        raise ValueError(f"SHARD_BATCH_INVALID: {batch_id}")
    if not isinstance(gate, dict) or set(gate) != set(RESUME_GATE_KEYS):
        raise ValueError(f"SHARD_BATCH_GATE_INVALID: {batch_id}")
    verification = md3_pilot.verify_samples(
        clean,
        batch_plan_for(plan, batch_id),
        upstream_commit,
        expected_samples=len(batch["samples"]),
        max_samples=MAX_BATCH_SIZE,
        batch_id=batch_id,
    )
    if verification.get("ok") is not True or verification.get("errors"):
        raise ValueError(f"SHARD_BATCH_VERIFY_FAILED: {batch_id}")
    fresh_gate = {key: verification.get(key) for key in RESUME_GATE_KEYS}
    if gate != fresh_gate:
        raise ValueError(f"SHARD_BATCH_GATE_MISMATCH: {batch_id}")
    summary_out = dest_batch_dir / f"full-batch-{batch_id}.json"
    gate_out = dest_batch_dir / f"full-batch-{batch_id}.gate.json"
    if summary_out.exists() or gate_out.exists():
        raise ValueError(f"SHARD_BATCH_DUPLICATE: {batch_id}")
    _write_json_atomic(summary_out, clean, private=True)
    _write_json_atomic(gate_out, fresh_gate, private=True)


def stage_shard_artifacts(
    plan: dict[str, Any],
    snapshot: list[Any],
    snapshot_sha256: str,
    upstream_commit: str,
    context: dict[str, Any],
    frozen_shards: dict[str, Any],
    artifacts_dir: Path,
    shard_docs_dir: Path,
    batch_dir: Path,
    *,
    expected_apk_manifest_sha256: str | None = None,
    context_sha256: str | None = None,
    resume_batch_dir: Path | None = None,
) -> dict[str, Any]:
    """Bind frozen matrix shard directories, declarations, batches and gates."""
    verify_plan_against_snapshot(plan, snapshot, snapshot_sha256)
    context_errors = _context_errors(context, plan, snapshot_sha256, upstream_commit)
    if context_errors:
        raise ValueError("SHARD_STAGE_CONTEXT_INVALID: " + ",".join(context_errors))
    expected_shards = _expected_frozen_shards(plan, frozen_shards)
    expected_map = {item["shard_id"]: list(item["batches"]) for item in expected_shards}
    artifacts_dir = Path(artifacts_dir)
    if not artifacts_dir.is_dir():
        raise ValueError("SHARD_ARTIFACTS_DIR_MISSING")
    entries = sorted(p.name for p in artifacts_dir.iterdir())
    unexpected_dirs = [name for name in entries if name not in expected_map or not (artifacts_dir / name).is_dir()]
    if unexpected_dirs:
        raise ValueError("SHARD_ARTIFACT_UNEXPECTED: " + ",".join(unexpected_dirs))
    shard_docs_dir.mkdir(parents=True, exist_ok=True)
    batch_dir.mkdir(parents=True, exist_ok=True)
    plan_batches = {batch["batch_id"]: batch for batch in plan["batches"]}
    staged_docs: list[dict[str, Any]] = []
    staged_batches: list[str] = []
    missing_shards: list[str] = []
    missing_batches: list[str] = []
    for sid, assigned in expected_map.items():
        shard_dir = artifacts_dir / sid
        if not shard_dir.is_dir():
            missing_shards.append(sid)
            missing_batches.extend(assigned)
            continue
        doc_paths = sorted(shard_dir.rglob("full-shard.json"))
        if len(doc_paths) != 1 or not doc_paths[0].is_file():
            raise ValueError("SHARD_DOCUMENT_MISSING_OR_AMBIGUOUS: " + sid)
        try:
            document = json.loads(doc_paths[0].read_text("utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("SHARD_DOCUMENT_INVALID: " + sid) from exc
        if not isinstance(document, dict) or document.get("shard_id") != sid:
            raise ValueError("SHARD_ARTIFACT_OWNER_MISMATCH: " + sid)
        if document.get("assigned_batches") != assigned:
            raise ValueError("SHARD_ARTIFACT_ASSIGNED_MISMATCH: " + sid)
        actual_files: dict[str, dict[str, Path]] = {
            bid: {"summary": [], "gate": []} for bid in assigned  # type: ignore[dict-item]
        }
        for path in sorted(shard_dir.rglob("*")):
            if not path.is_file() or not path.name.startswith("full-batch-"):
                continue
            if path.name.endswith(".gate.json"):
                bid = path.name[len("full-batch-"):-len(".gate.json")]
                kind = "gate"
            elif path.name.endswith(".json"):
                bid = path.name[len("full-batch-"):-len(".json")]
                kind = "summary"
            else:
                continue
            if bid not in assigned:
                raise ValueError("SHARD_ARTIFACT_UNOWNED_BATCH: " + path.name)
            actual_files[bid][kind].append(path)
        staged_for_shard: list[str] = []
        for bid in assigned:
            summaries = actual_files[bid]["summary"]
            gates = actual_files[bid]["gate"]
            if not summaries and not gates:
                missing_batches.append(bid)
                continue
            if len(summaries) != 1 or len(gates) != 1:
                raise ValueError("SHARD_BATCH_PROOF_INCOMPLETE: " + bid)
            _stage_shard_batch_pair(
                plan, plan_batches[bid], summaries[0], gates[0],
                upstream_commit, batch_dir,
            )
            staged_batches.append(bid)
            staged_for_shard.append(bid)
        if document.get("verified_batches") != staged_for_shard:
            raise ValueError("SHARD_ARTIFACT_VERIFIED_MISMATCH: " + sid)
        out_doc = shard_docs_dir / f"full-shard-{sid}.json"
        if out_doc.exists():
            raise ValueError("SHARD_DOCUMENT_DUPLICATE: " + sid)
        _write_json_atomic(out_doc, document)
        staged_docs.append(document)
    staged_resume_batches: list[str] = []
    if resume_batch_dir is not None:
        resume_batch_dir = Path(resume_batch_dir)
        if not resume_batch_dir.is_dir():
            raise ValueError("SHARD_RESUME_BATCH_DIR_MISSING")
        expected_union = {
            bid for assigned in expected_map.values() for bid in assigned
        }
        for batch in plan["batches"]:
            bid = batch["batch_id"]
            if bid in expected_union:
                continue
            summaries = sorted(resume_batch_dir.rglob(f"full-batch-{bid}.json"))
            gates = sorted(resume_batch_dir.rglob(f"full-batch-{bid}.gate.json"))
            if not summaries and not gates:
                raise ValueError("SHARD_RESUME_BATCH_MISSING: " + bid)
            if len(summaries) != 1 or len(gates) != 1:
                raise ValueError("SHARD_RESUME_BATCH_AMBIGUOUS: " + bid)
            _stage_shard_batch_pair(
                plan, batch, summaries[0], gates[0], upstream_commit, batch_dir,
            )
            staged_batches.append(bid)
            staged_resume_batches.append(bid)
    validation_kwargs = {
        "expected_shards": expected_shards,
        "context": context,
        "context_sha256": (
            context_sha256 if context_sha256 is not None
            else hashlib.sha256(_json_bytes(context)).hexdigest()
        ),
        "expected_apk_manifest_sha256": expected_apk_manifest_sha256,
    }
    if missing_shards:
        try:
            validation = validate_shard_documents(
                plan, staged_docs, **validation_kwargs,
            )
        except ValueError as exc:
            prefix = "SHARD_VERIFICATION_FAILED: "
            message = str(exc)
            codes = message[len(prefix):].split(",") if message.startswith(prefix) else []
            if not codes or any(
                code not in {"SHARDS_MISSING", "SHARD_BATCHES_MISSING"}
                for code in codes
            ):
                raise
            validation = {
                "ok": False,
                "errors": codes,
                "expected_shards": [item["shard_id"] for item in expected_shards],
                "verified_shards": [doc.get("shard_id") for doc in staged_docs],
                "missing_shards": missing_shards,
                "missing_batches": missing_batches,
                "duplicate_batches": [],
                "unexpected_shards": [],
                "all_ok": False,
            }
    else:
        validation = validate_shard_documents(
            plan, staged_docs, **validation_kwargs,
        )
    ok = validation.get("ok") is True
    return {
        "schema_version": 1,
        "kind": "legado-full-shard-staging",
        "ok": ok,
        "complete": ok,
        "staged_shards": [item["shard_id"] for item in staged_docs],
        "staged_batches": staged_batches,
        "staged_resume_batches": staged_resume_batches,
        "missing_shards": missing_shards,
        "missing_batches": missing_batches,
        "validation": validation,
    }


def aggregate_full_results(
    plan: dict[str, Any],
    snapshot: list[Any],
    snapshot_sha256: str,
    upstream_commit: str,
    batch_summaries: dict[str, Any],
    *,
    shard_documents: Any = None,
    context: dict[str, Any] | None = None,
    expected_shards: list[dict[str, Any]] | None = None,
    expected_apk_manifest_sha256: str | None = None,
    context_sha256: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    errors: list[str] = []
    try:
        verify_plan_against_snapshot(plan, snapshot, snapshot_sha256)
    except (ValueError, TypeError, KeyError):
        return None, _failed_gate(["invalid full plan or snapshot binding"], [], [])
    shard_gate = None
    if shard_documents is not None or context is not None:
        context_errors = _context_errors(context, plan, snapshot_sha256, upstream_commit)
        if context_errors:
            return None, _failed_gate(context_errors, [], [])
        try:
            shard_gate = validate_shard_documents(
                plan, shard_documents, expected_shards=expected_shards, context=context,
                expected_apk_manifest_sha256=expected_apk_manifest_sha256,
                context_sha256=context_sha256,
            )
        except (ValueError, TypeError, KeyError) as exc:
            return None, _failed_gate([str(exc)[:200]], [], [])

    batches_meta: list[dict[str, Any]] = []
    ran_by_index: dict[int, dict[str, Any]] = {}
    missing_batches: list[str] = []
    invalid_batches: list[str] = []
    for batch in plan["batches"]:
        batch_id = batch["batch_id"]
        if batch_id not in batch_summaries or batch_summaries[batch_id] is None:
            missing_batches.append(batch_id)
            continue
        clean, batch_errors = _verify_and_sanitize_batch(
            plan, batch, batch_summaries[batch_id], upstream_commit
        )
        if clean is None:
            invalid_batches.append(batch_id)
            errors.extend(batch_errors)
            continue
        clean_by_id = {case["id"]: case for case in clean["cases"]}
        batch_indices: list[int] = []
        for planned in batch["samples"]:
            snapshot_index = planned["snapshot_index"]
            clean_case = clean_by_id.get(planned["id"])
            if clean_case is None:
                errors.append(f"{batch_id}: missing verified case {planned['id']}")
                continue
            if snapshot_index in ran_by_index:
                errors.append(f"duplicate snapshot index in batches: {snapshot_index}")
                continue
            verdict, reason = network_verdict(clean_case)
            ran_by_index[snapshot_index] = {
                "snapshot_index": snapshot_index,
                "state": "RAN",
                "batch_id": batch_id,
                "network_verdict": verdict,
                "network_reason": reason,
                "case": clean_case,
            }
            batch_indices.append(snapshot_index)
        batches_meta.append({
            "batch_id": batch_id,
            "sample_count": len(batch["samples"]),
            "snapshot_indices": batch_indices,
            "status": "VERIFIED",
            "summary_sha256": hashlib.sha256(_json_bytes(clean)).hexdigest(),
        })

    rejected_by_index: dict[int, dict[str, Any]] = {}
    for item in plan["rejected"]:
        index = item["snapshot_index"]
        if index in rejected_by_index or index in ran_by_index:
            errors.append(f"duplicate snapshot index across plan: {index}")
            continue
        source = snapshot[index]
        expected_reasons = rejection_reasons(source)
        if source is not None and md3_pilot._eligible(source):
            errors.append(f"rejected source is eligible at snapshot index: {index}")
            continue
        if item["reason_codes"] != expected_reasons:
            errors.append(f"rejected reason codes changed at snapshot index: {index}")
            continue
        rejected_by_index[index] = {
            "snapshot_index": index,
            "state": "REJECTED",
            "reason_codes": list(item["reason_codes"]),
            "network_verdict": None,
            "network_reason": "NOT_ELIGIBLE",
        }
    expected_indices = set(range(plan["total_sources"]))
    actual_indices = set(ran_by_index) | set(rejected_by_index)
    if actual_indices != expected_indices:
        missing = sorted(expected_indices - actual_indices)
        extra = sorted(actual_indices - expected_indices)
        if missing:
            errors.append(f"missing snapshot indices: {missing[:20]}")
        if extra:
            errors.append(f"unexpected snapshot indices: {extra[:20]}")
    if len(ran_by_index) != plan["eligible_sources"]:
        errors.append("ran source count does not match eligible count")
    if len(rejected_by_index) != plan["rejected_sources"]:
        errors.append("rejected source count does not match rejected count")
    if missing_batches or invalid_batches or errors:
        return None, _failed_gate(errors, missing_batches, invalid_batches)

    results = [
        item
        for _, item in sorted(
            list(ran_by_index.items()) + list(rejected_by_index.items()),
            key=lambda pair: pair[0],
        )
    ]
    verdict_counts = Counter(
        item["network_verdict"] or UNJUDGED
        for item in results
        if item["state"] == "RAN"
    )
    network_groups = {
        GROUP_REACHABLE: verdict_counts.get(GROUP_REACHABLE, 0),
        GROUP_ABNORMAL: verdict_counts.get(GROUP_ABNORMAL, 0),
        UNJUDGED: verdict_counts.get(UNJUDGED, 0),
    }
    gate = {
        "ok": True,
        "errors": [],
        "phase": "full",
        "snapshot_sha256": snapshot_sha256,
        "upstream_commit": upstream_commit,
        "total_sources": plan["total_sources"],
        "eligible_sources": plan["eligible_sources"],
        "rejected_sources": plan["rejected_sources"],
        "batch_count": len(plan["batches"]),
        "ran_sources": len(ran_by_index),
        "rejected_verified": len(rejected_by_index),
        "network_groups": network_groups,
    }
    document = {
        "schema_version": 1,
        "kind": FULL_RESULTS_KIND,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "snapshot_sha256": snapshot_sha256,
        "seed": plan["seed"],
        "upstream_commit": upstream_commit,
        "total_sources": plan["total_sources"],
        "eligible_sources": plan["eligible_sources"],
        "rejected_sources": plan["rejected_sources"],
        "batch_count": len(plan["batches"]),
        "network_groups": network_groups,
        "batches": batches_meta,
        "results": results,
    }
    if shard_gate is not None:
        gate["shards"] = shard_gate
        if context is not None:
            gate["context"] = {
                "collection": context.get("collection"),
                "git_commit": context.get("git_commit"),
                "upstream_commit": context.get("upstream_commit"),
                "snapshot_sha256": context.get("snapshot_sha256"),
                "plan_sha256": context.get("plan_sha256"),
                "run_id": context.get("run_id"),
                "run_attempt": context.get("run_attempt"),
                "frozen_at": context.get("frozen_at"),
            }
        document["shards"] = shard_gate
        if context is not None:
            document["context"] = gate.get("context")
    return document, gate


def build_progress(
    plan: dict[str, Any],
    snapshot: list[Any],
    snapshot_sha256: str,
    upstream_commit: str,
    batch_summaries: dict[str, Any],
    current_batch: str | None = None,
    failed_batch: str | None = None,
) -> dict[str, Any]:
    verify_plan_against_snapshot(plan, snapshot, snapshot_sha256)
    known = [batch["batch_id"] for batch in plan["batches"]]
    for value in (current_batch, failed_batch):
        if value and value not in known:
            raise ValueError("unknown progress batch id")
    completed: list[str] = []
    missing: list[str] = []
    invalid: list[str] = []
    completed_indices: set[int] = set()
    for batch in plan["batches"]:
        batch_id = batch["batch_id"]
        if batch_id not in batch_summaries or batch_summaries[batch_id] is None:
            missing.append(batch_id)
            continue
        clean, _ = _verify_and_sanitize_batch(
            plan, batch, batch_summaries[batch_id], upstream_commit
        )
        if clean is None:
            invalid.append(batch_id)
            continue
        clean_by_id = {case["id"]: case for case in clean["cases"]}
        if any(planned["id"] not in clean_by_id for planned in batch["samples"]):
            invalid.append(batch_id)
            continue
        completed.append(batch_id)
        completed_indices.update(
            planned["snapshot_index"] for planned in batch["samples"]
        )
    missing_indices: list[int] = []
    for batch in plan["batches"]:
        if batch["batch_id"] in completed:
            continue
        missing_indices.extend(sample["snapshot_index"] for sample in batch["samples"])
    next_batch_id = next(
        (batch_id for batch_id in known if batch_id not in completed), None
    )
    return {
        "schema_version": 1,
        "kind": FULL_PROGRESS_KIND,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "snapshot_sha256": snapshot_sha256,
        "seed": plan["seed"],
        "upstream_commit": upstream_commit,
        "total_batches": len(known),
        "total_eligible_sources": plan["eligible_sources"],
        "completed_batches": completed,
        "completed_batch_count": len(completed),
        "missing_batches": missing,
        "invalid_batches": invalid,
        "completed_sources": len(completed_indices),
        "missing_snapshot_indices": sorted(missing_indices),
        "remaining_sources": len(missing_indices),
        "complete": not missing and not invalid,
        "next_batch_id": next_batch_id,
        "current_batch_id": current_batch or None,
        "failed_batch_id": failed_batch or None,
    }


AUTOMATIC_NETWORK_GROUPS = (GROUP_REACHABLE, GROUP_ABNORMAL)


def _rewrite_network_group(existing: Any, token: str | None) -> Any:
    """Replace both automatic network tags with the current explicit verdict.

    Only the two automatic network tags are rewritten.  Every other original
    group token, separator and non-group field is preserved.  A token of None
    means the current run has no explicit network conclusion: stale automatic
    tags are removed, while other groups are left untouched.
    """
    if token is not None and token not in AUTOMATIC_NETWORK_GROUPS:
        raise ValueError("unsupported automatic network group")
    if not isinstance(existing, str) or not existing.strip():
        return existing if token is None else token
    parts = re.split(r"[,，]", existing)
    auto_positions = [
        index
        for index, part in enumerate(parts)
        if part.strip() in AUTOMATIC_NETWORK_GROUPS
    ]
    separator = "，" if "，" in existing and "," not in existing else ","
    if token is None:
        if not auto_positions:
            return existing
        kept = [
            part for index, part in enumerate(parts) if index not in auto_positions
        ]
        return separator.join(kept)
    if len(auto_positions) == 1 and parts[auto_positions[0]] == token:
        return existing
    if not auto_positions:
        return existing + separator + token
    first = auto_positions[0]
    rewritten = [
        token if index == first else part
        for index, part in enumerate(parts)
        if index == first or index not in auto_positions
    ]
    return separator.join(rewritten)


def _append_group(existing: Any, token: str) -> str:
    if token not in AUTOMATIC_NETWORK_GROUPS:
        raise ValueError("unsupported automatic network group")
    result = _rewrite_network_group(existing, token)
    return result if isinstance(result, str) else token


def _set_network_group(item: Any, token: str | None) -> None:
    if not isinstance(item, dict):
        return
    has_key = "bookSourceGroup" in item
    existing = item.get("bookSourceGroup")
    rewritten = _rewrite_network_group(existing, token)
    if token is not None:
        item["bookSourceGroup"] = rewritten
    elif has_key and rewritten != existing:
        item["bookSourceGroup"] = rewritten


def _validate_case_shape(case: Any) -> None:
    if not isinstance(case, dict):
        raise ValueError("RAN result lacks sanitized case")
    if not set(case) <= md3_pilot._SAMPLE_CASE_KEYS:
        raise ValueError("case contains unexpected fields")
    for key in (
        "id", "kind", "planned_entry", "planned_mode", "entry", "mode",
        "observed_modes", "verification", "path_verified", "status",
        "classification", "stage",
    ):
        if key not in case:
            raise ValueError(f"case lacks required field: {key}")
    if case.get("kind") != "sample":
        raise ValueError("case kind is invalid")
    if case.get("status") not in {"PASS", "FAIL", "UNVERIFIED"}:
        raise ValueError("case status is invalid")
    if not md3_pilot._valid_sample_classification(case.get("classification")):
        raise ValueError("case classification is invalid")
    if md3_pilot._scan_summary(case):
        raise ValueError("case contains forbidden content-like fields")


def merge_results(
    snapshot: list[Any],
    snapshot_sha256: str,
    results_doc: dict[str, Any],
) -> tuple[list[Any], dict[str, Any]]:
    if not isinstance(results_doc, dict):
        raise ValueError("results document must be an object")
    if (
        results_doc.get("schema_version") != 1
        or results_doc.get("kind") != FULL_RESULTS_KIND
    ):
        raise ValueError("invalid full results schema")
    if results_doc.get("snapshot_sha256") != snapshot_sha256:
        raise ValueError("results snapshot hash does not match snapshot")
    if results_doc.get("total_sources") != len(snapshot):
        raise ValueError("results source count does not match snapshot")
    if md3_pilot._scan_summary(results_doc):
        raise ValueError("results document contains forbidden content-like fields")
    entries = results_doc.get("results")
    if not isinstance(entries, list) or len(entries) != len(snapshot):
        raise ValueError("results must contain exactly one entry per snapshot source")
    by_index: dict[int, dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("malformed result entry")
        index = entry.get("snapshot_index")
        if (
            not isinstance(index, int)
            or isinstance(index, bool)
            or not 0 <= index < len(snapshot)
        ):
            raise ValueError("result snapshot_index is invalid")
        if index in by_index:
            raise ValueError(f"duplicate result snapshot index: {index}")
        by_index[index] = entry
    if set(by_index) != set(range(len(snapshot))):
        missing = sorted(set(range(len(snapshot))) - set(by_index))
        raise ValueError(f"missing result snapshot indices: {missing[:20]}")

    imported: list[Any] = []
    entries_report: list[dict[str, Any]] = []
    network_groups: Counter[str] = Counter()
    status_counts: Counter[str] = Counter()
    classification_counts: Counter[str] = Counter()
    network_reason_counts: Counter[str] = Counter()
    rejection_counts: Counter[str] = Counter()
    batch_counts: Counter[str] = Counter()
    unclassified: list[dict[str, Any]] = []
    reading_failed_reachable = 0
    ran_count = 0
    rejected_count = 0
    for index, source in enumerate(snapshot):
        entry = by_index[index]
        state = entry.get("state")
        item = copy.deepcopy(source)
        if state == "RAN":
            ran_count += 1
            if md3_pilot._eligible(source) is not True:
                raise ValueError(f"results mark ineligible source as RAN: {index}")
            case = entry.get("case")
            _validate_case_shape(case)
            assert isinstance(case, dict)
            verdict, reason = network_verdict(case)
            if entry.get("network_verdict") != verdict or entry.get("network_reason") != reason:
                raise ValueError(f"network verdict mismatch at snapshot index: {index}")
            batch_id = entry.get("batch_id")
            if not isinstance(batch_id, str) or not BATCH_ID_RE.fullmatch(batch_id):
                raise ValueError(f"invalid batch id at snapshot index: {index}")
            batch_counts[batch_id] += 1
            status = str(case.get("status", "UNKNOWN"))
            classification = str(case.get("classification", "UNKNOWN"))
            status_counts[status] += 1
            classification_counts[classification] += 1
            network_reason_counts[reason] += 1
            if verdict in AUTOMATIC_NETWORK_GROUPS:
                network_groups[verdict] += 1
                _set_network_group(item, verdict)
                if verdict == GROUP_REACHABLE and status != "PASS":
                    reading_failed_reachable += 1
            else:
                network_groups[UNJUDGED] += 1
                _set_network_group(item, None)
                unclassified.append({
                    "snapshot_index": index,
                    "classification": classification,
                    "network_reason": reason,
                })
            expected_item = copy.deepcopy(source)
            _set_network_group(
                expected_item,
                verdict if verdict in AUTOMATIC_NETWORK_GROUPS else None,
            )
            if item != expected_item:
                raise ValueError(f"unexpected field mutation at snapshot index: {index}")
            entries_report.append({
                "snapshot_index": index,
                "state": "RAN",
                "batch_id": batch_id,
                "network_verdict": verdict,
                "network_reason": reason,
                "reading_status": status,
                "classification": classification,
                "path_verified": case.get("path_verified"),
            })
        elif state == "REJECTED":
            rejected_count += 1
            if md3_pilot._eligible(source) is True:
                raise ValueError(f"results mark eligible source as REJECTED: {index}")
            expected_reasons = rejection_reasons(source)
            if entry.get("reason_codes") != expected_reasons:
                raise ValueError(f"rejection reason mismatch at snapshot index: {index}")
            if entry.get("network_verdict") is not None:
                raise ValueError(f"rejected source cannot carry a network group: {index}")
            if entry.get("network_reason") != "NOT_ELIGIBLE":
                raise ValueError(f"rejected source carries a network verdict reason: {index}")
            if item != source:
                raise ValueError(f"rejected source fields changed at snapshot index: {index}")
            for code in expected_reasons:
                rejection_counts[code] += 1
            entries_report.append({
                "snapshot_index": index,
                "state": "REJECTED",
                "batch_id": None,
                "network_verdict": None,
                "network_reason": "NOT_ELIGIBLE",
                "reading_status": None,
                "classification": None,
                "path_verified": None,
                "rejection_reason_codes": list(expected_reasons),
            })
        else:
            raise ValueError(f"unknown result state at snapshot index: {index}")
        imported.append(item)
    if ran_count != results_doc.get("eligible_sources") or rejected_count != results_doc.get("rejected_sources"):
        raise ValueError("results state counts do not match metadata")
    if results_doc.get("batch_count") != len(batch_counts):
        raise ValueError("results batch count does not match entries")
    computed_groups = {
        GROUP_REACHABLE: network_groups.get(GROUP_REACHABLE, 0),
        GROUP_ABNORMAL: network_groups.get(GROUP_ABNORMAL, 0),
        UNJUDGED: network_groups.get(UNJUDGED, 0),
    }
    if results_doc.get("network_groups") != computed_groups:
        raise ValueError("results network group summary does not match entries")
    import_sha256 = hashlib.sha256(_json_bytes(imported)).hexdigest()
    report = {
        "schema_version": 1,
        "kind": FULL_REPORT_KIND,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "snapshot_sha256": snapshot_sha256,
        "seed": results_doc.get("seed"),
        "upstream_commit": results_doc.get("upstream_commit"),
        "total_sources": len(snapshot),
        "eligible_sources": results_doc.get("eligible_sources"),
        "rejected_sources": results_doc.get("rejected_sources"),
        "ran_sources": ran_count,
        "rejected_verified": rejected_count,
        "batch_count": results_doc.get("batch_count"),
        "network_groups": computed_groups,
        "reading_failed_reachable": reading_failed_reachable,
        "reading_status_counts": dict(sorted(status_counts.items())),
        "classification_counts": dict(sorted(classification_counts.items())),
        "network_reason_counts": dict(sorted(network_reason_counts.items())),
        "rejection_reason_counts": dict(sorted(rejection_counts.items())),
        "unclassified": unclassified,
        "rejected": [
            entry for entry in entries_report if entry["state"] == "REJECTED"
        ],
        "entries": entries_report,
        "import_fields_preserved": True,
        "duplicate_or_missing_indices": 0,
        "import_sha256": import_sha256,
    }
    return imported, report


def _report_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Legado #303 全量验证本地合并报告",
        "",
        f"- 快照 SHA-256：`{report['snapshot_sha256']}`",
        f"- 上游提交：`{report['upstream_commit']}`",
        f"- 总书源：{report['total_sources']}；符合规则已运行：{report['ran_sources']}；"
        f"规则拒绝：{report['rejected_verified']}；批次数：{report['batch_count']}",
        f"- 防重漏：重复/缺失索引 {report['duplicate_or_missing_indices']}；"
        f"原字段保留：{report['import_fields_preserved']}",
        f"- 本地导入 JSON SHA-256：`{report['import_sha256']}`",
        "- 本地导入 JSON 含原始书源规则，仅保存在本机，不进入 CI 日志或上传制品。",
        "",
        "## 网络分组（仅符合规则已运行的源；与阅读状态分开）",
        "",
        "| 网络分组 | 数量 |",
        "| --- | ---: |",
    ]
    for key in (GROUP_REACHABLE, GROUP_ABNORMAL, UNJUDGED):
        lines.append(f"| {key} | {report['network_groups'].get(key, 0)} |")
    lines.extend([
        f"\n网络可达中阅读失败/质量不足：{report['reading_failed_reachable']}（仍只追加“{GROUP_REACHABLE}”，"
        f"不覆盖或改写阅读状态字段）。规则拒绝的 {report['rejected_verified']} 条不参与网络分组，也不追加任何网络标签。",
        "",
        "## 阅读状态与分类（仅已运行源）",
        "",
        "| 阅读状态 | 数量 |",
        "| --- | ---: |",
    ])
    for key, value in report["reading_status_counts"].items():
        lines.append(f"| {key} | {value} |")
    lines.extend(["", "| 样本分类 | 数量 |", "| --- | ---: |"])
    for key, value in report["classification_counts"].items():
        lines.append(f"| {key} | {value} |")
    lines.extend(["", "## 网络判定原因", "", "| 原因码 | 数量 |", "| --- | ---: |"])
    for key, value in report["network_reason_counts"].items():
        lines.append(f"| {key} | {value} |")
    lines.extend([
        "",
        "## 规则拒绝原因（非敏感）",
        "",
        "| 原因码 | 数量 |",
        "| --- | ---: |",
    ])
    for key, value in report["rejection_reason_counts"].items():
        lines.append(f"| {key} | {value} |")
    lines.extend([
        "",
        "| 快照索引 | 非敏感原因码 |",
        "| ---: | --- |",
    ])
    for item in report["rejected"]:
        lines.append(
            f"| {item['snapshot_index']} | {', '.join(item['rejection_reason_codes'])} |"
        )
    lines.extend([
        "",
        "## 未判定明细（未测/环境失败/状态未知/诊断缺失不推定）",
        "",
        f"共 {len(report['unclassified'])} 条未追加网络分组。",
        "",
        "| 快照索引 | 分类 | 原因码 |",
        "| ---: | --- | --- |",
    ])
    for item in report["unclassified"]:
        lines.append(
            f"| {item['snapshot_index']} | {item['classification']} | {item['network_reason']} |"
        )
    lines.append("")
    return "\n".join(lines)


def _read_snapshot(path: Path) -> tuple[list[Any], str]:
    raw = path.read_bytes()
    snapshot = json.loads(raw.decode("utf-8"))
    if not isinstance(snapshot, list):
        raise ValueError("snapshot root must be an array")
    return snapshot, hashlib.sha256(raw).hexdigest()


def _load_verified_plan(plan_path: Path, snapshot_path: Path) -> tuple[dict[str, Any], list[Any], str]:
    plan = json.loads(plan_path.read_text("utf-8"))
    snapshot, sha = _read_snapshot(snapshot_path)
    verify_plan_against_snapshot(plan, snapshot, sha)
    return plan, snapshot, sha


def _load_batch_summaries(plan: dict[str, Any], batch_dir: Path) -> dict[str, Any]:
    summaries: dict[str, Any] = {}
    for batch in plan["batches"]:
        batch_id = batch["batch_id"]
        path = batch_dir / f"full-batch-{batch_id}.json"
        if not path.is_file():
            continue
        try:
            summaries[batch_id] = json.loads(path.read_text("utf-8"))
        except Exception:
            summaries[batch_id] = {"__invalid_json__": True}
    return summaries


def resume_verified_batches(
    plan: dict[str, Any],
    snapshot: list[Any],
    snapshot_sha256: str,
    upstream_commit: str,
    resume_dir: Path,
    target_batch_dir: Path,
    expected_git_commit: str = "",
) -> dict[str, Any]:
    """Import prior verified sanitized batches only when plan/snapshot/commit match.

    A resume artifact is accepted only after:
    * its full-plan is identical to the current verified plan for this snapshot;
    * its context (when present) binds the same Git commit/snapshot/upstream;
    * every imported summary passes the normal verify+sanitize batch gate for
      its own batch id, sample bindings and upstream commit.
    Missing batches remain missing; a partial import never fabricates data.
    """
    resume_dir = Path(resume_dir)
    target_batch_dir = Path(target_batch_dir)
    resume_plan_path = resume_dir / "full-plan.json"
    if not resume_plan_path.is_file():
        raise ValueError("RESUME_PLAN_MISSING")
    try:
        resume_plan = json.loads(resume_plan_path.read_text("utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("RESUME_PLAN_INVALID") from exc
    verify_plan_against_snapshot(plan, snapshot, snapshot_sha256)
    verify_plan_against_snapshot(resume_plan, snapshot, snapshot_sha256)
    if resume_plan != plan:
        raise ValueError("RESUME_PLAN_MISMATCH")
    context_path = resume_dir / "full-validation-context.json"
    if not context_path.is_file():
        raise ValueError("RESUME_CONTEXT_MISSING")
    try:
        context = json.loads(context_path.read_text("utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("RESUME_CONTEXT_INVALID") from exc
    if not isinstance(context, dict):
        raise ValueError("RESUME_CONTEXT_INVALID")
    context_extra = set(context) - RESUME_CONTEXT_KEYS
    if context_extra:
        raise ValueError(
            "RESUME_CONTEXT_EXTRA_FIELD: " + ",".join(sorted(context_extra))
        )
    if context.get("schema_version") != 1 or context.get("kind") != "legado-full-context":
        raise ValueError("RESUME_CONTEXT_INVALID")
    if context.get("snapshot_sha256") != snapshot_sha256:
        raise ValueError("RESUME_SNAPSHOT_MISMATCH")
    if context.get("upstream_commit") != upstream_commit:
        raise ValueError("RESUME_UPSTREAM_MISMATCH")
    context_commit = context.get("git_commit")
    if not isinstance(context_commit, str) or not re.fullmatch(r"[0-9a-f]{40}", context_commit):
        raise ValueError("RESUME_CONTEXT_COMMIT_MISSING")
    if not expected_git_commit:
        raise ValueError("RESUME_EXPECTED_GIT_COMMIT_MISSING")
    if context_commit != expected_git_commit:
        raise ValueError("RESUME_GIT_COMMIT_MISMATCH")
    if context.get("seed") != plan["seed"] or context.get("batch_size") != plan["batch_size"]:
        raise ValueError("RESUME_CONTEXT_PLAN_MISMATCH")
    if context.get("batch_ids") != [
        batch["batch_id"] for batch in plan["batches"]
    ]:
        raise ValueError("RESUME_CONTEXT_BATCH_IDS_MISMATCH")

    target_batch_dir.mkdir(parents=True, exist_ok=True)
    resumed: list[str] = []
    missing: list[str] = []
    source_batches = resume_dir / "full-batches"
    expected_batch_files = {
        f"full-batch-{batch['batch_id']}{suffix}"
        for batch in plan["batches"]
        for suffix in (".json", ".gate.json")
    }
    if source_batches.is_dir():
        for child in source_batches.iterdir():
            if child.name not in expected_batch_files or not child.is_file():
                raise ValueError(f"RESUME_UNEXPECTED_BATCH_FILE: {child.name}")
    for batch in plan["batches"]:
        batch_id = batch["batch_id"]
        summary_path = source_batches / f"full-batch-{batch_id}.json"
        gate_path = source_batches / f"full-batch-{batch_id}.gate.json"
        if not summary_path.is_file():
            if gate_path.exists():
                raise ValueError(f"RESUME_UNEXPECTED_BATCH_FILE: {gate_path.name}")
            missing.append(batch_id)
            continue
        if not gate_path.is_file():
            raise ValueError(f"RESUME_BATCH_GATE_MISSING: {batch_id}")
        try:
            summary = json.loads(summary_path.read_text("utf-8"))
            gate = json.loads(gate_path.read_text("utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"RESUME_BATCH_INVALID: {batch_id}") from exc
        clean, _errors = _verify_and_sanitize_batch(
            plan, batch, summary, upstream_commit
        )
        if clean is None or clean.get("batch_id") != batch_id:
            raise ValueError(f"RESUME_BATCH_INVALID: {batch_id}")
        if not isinstance(gate, dict):
            raise ValueError(f"RESUME_BATCH_GATE_INVALID: {batch_id}")
        gate_extra = set(gate) - set(RESUME_GATE_KEYS)
        if gate_extra:
            raise ValueError(
                f"RESUME_BATCH_GATE_EXTRA_FIELD: {batch_id}: "
                + ",".join(sorted(gate_extra))
            )
        if set(gate) != set(RESUME_GATE_KEYS):
            raise ValueError(f"RESUME_BATCH_GATE_INVALID: {batch_id}")
        # Rebuild the gate from a fresh verification of the sanitized summary;
        # never copy the prior artifact's gate document.
        verification = md3_pilot.verify_samples(
            clean,
            batch_plan_for(plan, batch_id),
            upstream_commit,
            expected_samples=len(batch["samples"]),
            max_samples=MAX_BATCH_SIZE,
            batch_id=batch_id,
        )
        if verification.get("ok") is not True or verification.get("errors"):
            raise ValueError(f"RESUME_BATCH_VERIFY_FAILED: {batch_id}")
        fresh_gate = {key: verification.get(key) for key in RESUME_GATE_KEYS}
        if gate != fresh_gate:
            raise ValueError(f"RESUME_BATCH_GATE_MISMATCH: {batch_id}")
        _write_json_atomic(
            target_batch_dir / f"full-batch-{batch_id}.json", clean, private=True
        )
        _write_json_atomic(
            target_batch_dir / f"full-batch-{batch_id}.gate.json",
            fresh_gate,
            private=True,
        )
        resumed.append(batch_id)
    return {
        "schema_version": 1,
        "kind": "legado-full-resume",
        "plan_snapshot_sha256": snapshot_sha256,
        "git_commit": expected_git_commit or None,
        "upstream_commit": upstream_commit,
        "resumed_batches": resumed,
        "resumed_count": len(resumed),
        "missing_batches": missing,
        "complete": not missing,
        "source_batch_dir": "verified sanitized prior artifact",
    }


def _find_resume_shard_files(root: Path, name: str) -> list[Path]:
    return sorted(path for path in root.rglob(name) if path.is_file())


def _find_resume_shard_file(root: Path, name: str) -> Path:
    matches = _find_resume_shard_files(root, name)
    if len(matches) != 1:
        raise ValueError(f"RESUME_SHARD_FILE_MISSING_OR_AMBIGUOUS: {name}")
    return matches[0]


def _validate_legacy_resume_context(
    context: Any,
    plan: dict[str, Any],
    snapshot_sha256: str,
    upstream_commit: str,
    expected_git_commit: str,
) -> None:
    if not isinstance(context, dict):
        raise ValueError("RESUME_SHARD_CONTEXT_INVALID")
    extra = set(context) - RESUME_CONTEXT_KEYS
    if extra:
        raise ValueError("RESUME_SHARD_CONTEXT_EXTRA_FIELD: " + ",".join(sorted(extra)))
    missing = RESUME_CONTEXT_KEYS - set(context)
    if missing:
        raise ValueError("RESUME_SHARD_CONTEXT_MISSING_FIELD: " + ",".join(sorted(missing)))
    if context.get("schema_version") != 1 or context.get("kind") != "legado-full-context":
        raise ValueError("RESUME_SHARD_CONTEXT_INVALID")
    if context.get("snapshot_sha256") != snapshot_sha256:
        raise ValueError("RESUME_SHARD_CONTEXT_MISMATCH: snapshot_sha256")
    if context.get("upstream_commit") != upstream_commit:
        raise ValueError("RESUME_SHARD_CONTEXT_MISMATCH: upstream_commit")
    commit = context.get("git_commit")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("RESUME_SHARD_CONTEXT_GIT_COMMIT_INVALID")
    if not expected_git_commit or commit != expected_git_commit:
        raise ValueError("RESUME_SHARD_CONTEXT_MISMATCH: git_commit")
    if context.get("seed") != plan.get("seed") or context.get("batch_size") != plan.get("batch_size"):
        raise ValueError("RESUME_SHARD_CONTEXT_MISMATCH: batch_params")
    if context.get("batch_ids") != [batch["batch_id"] for batch in plan.get("batches", [])]:
        raise ValueError("RESUME_SHARD_CONTEXT_MISMATCH: batch_ids")


def resume_plan_mode(resume_dir: Path) -> str:
    """Return the trusted prior plan's actual batch mode (legacy default fixed)."""
    resume_dir = Path(resume_dir)
    if not resume_dir.is_dir():
        raise ValueError("RESUME_SHARD_DIR_MISSING")
    prior_plan_path = _find_resume_shard_file(resume_dir, "full-plan.json")
    try:
        prior_plan = json.loads(prior_plan_path.read_text("utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("RESUME_SHARD_PLAN_OR_CONTEXT_INVALID") from exc
    _validate_plan_shape(prior_plan)
    mode = prior_plan.get("batch_mode", "fixed")
    if mode not in ("fixed", "balanced"):
        raise ValueError("RESUME_SHARD_PLAN_MODE_INVALID")
    return mode


def adopt_legacy_fixed_resume_plan(
    snapshot: list[Any],
    snapshot_sha256: str,
    upstream_commit: str,
    resume_dir: Path,
    expected_git_commit: str,
    output_plan: Path,
) -> dict[str, Any]:
    """Adopt a trusted fixed plan/context for compatible resume.

    This path is limited to fixed plans, including pre-sharding plans whose
    ``batch_mode`` field is absent and fixed plans that already carry a
    freeze context from an earlier interrupted resume.  Balanced plans
    continue through the normal fresh-plan comparison path.
    """
    resume_dir = Path(resume_dir)
    if not resume_dir.is_dir():
        raise ValueError("RESUME_SHARD_DIR_MISSING")
    prior_plan_path = _find_resume_shard_file(resume_dir, "full-plan.json")
    freeze_paths = _find_resume_shard_files(resume_dir, "full-freeze-context.json")
    legacy_paths = _find_resume_shard_files(resume_dir, "full-validation-context.json")
    if len(freeze_paths) > 1 or len(legacy_paths) > 1:
        raise ValueError("RESUME_SHARD_CONTEXT_AMBIGUOUS")
    if freeze_paths:
        prior_context_path = freeze_paths[0]
        context_kind = "freeze"
    elif legacy_paths:
        prior_context_path = legacy_paths[0]
        context_kind = "legacy"
    else:
        raise ValueError("RESUME_SHARD_CONTEXT_MISSING")
    try:
        prior_plan = json.loads(prior_plan_path.read_text("utf-8"))
        prior_context = json.loads(prior_context_path.read_text("utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("RESUME_SHARD_PLAN_OR_CONTEXT_INVALID") from exc
    verify_plan_against_snapshot(prior_plan, snapshot, snapshot_sha256)
    if prior_plan.get("batch_mode", "fixed") != "fixed":
        raise ValueError("RESUME_SHARD_LEGACY_PLAN_NOT_FIXED")
    if context_kind == "freeze":
        context_errors = _context_errors(
            prior_context, prior_plan, snapshot_sha256, upstream_commit
        )
        if context_errors:
            raise ValueError("RESUME_SHARD_CONTEXT_INVALID: " + ",".join(context_errors))
        if not expected_git_commit or prior_context.get("git_commit") != expected_git_commit:
            raise ValueError("RESUME_SHARD_CONTEXT_MISMATCH: git_commit")
        if prior_context.get("batch_mode") != "fixed":
            raise ValueError("RESUME_SHARD_CONTEXT_MISMATCH: batch_mode")
        if prior_context.get("collection") != "base":
            raise ValueError("RESUME_SHARD_CONTEXT_MISMATCH: collection")
    else:
        _validate_legacy_resume_context(
            prior_context, prior_plan, snapshot_sha256, upstream_commit, expected_git_commit
        )
    _write_json_atomic(Path(output_plan), prior_plan)
    return {
        "schema_version": 1,
        "kind": "legado-full-legacy-fixed-resume-plan",
        "adopted": True,
        "batch_mode": "fixed",
        "plan_sha256": hashlib.sha256(_json_bytes(prior_plan)).hexdigest(),
        "batch_count": len(prior_plan.get("batches", [])),
        "batch_ids": [batch["batch_id"] for batch in prior_plan.get("batches", [])],
    }


def prepare_sharded_resume(
    plan: dict[str, Any],
    snapshot: list[Any],
    snapshot_sha256: str,
    upstream_commit: str,
    current_context: dict[str, Any],
    resume_dir: Path,
    normalized_dir: Path,
    check_batch_dir: Path,
    expected_git_commit: str,
) -> dict[str, Any]:
    """Verify trusted prior sharded plan/context and adapt verified batches.

    Only missing batches remain to be executed.  The prior plan must equal the
    frozen plan (balanced plans compare exactly against the fresh balanced plan;
    legacy fixed plans are adopted by the workflow before freeze-context and
    must match that fixed plan exactly).  The prior context must bind the same
    snapshot, upstream, git commit, plan digest/params and collection.  Only
    run_id/run_attempt/frozen_at may differ for this attempt.
    """
    verify_plan_against_snapshot(plan, snapshot, snapshot_sha256)
    plan_mode = plan.get("batch_mode", "fixed")
    if plan_mode not in ("balanced", "fixed"):
        raise ValueError("RESUME_SHARD_PLAN_MODE_INVALID")
    resume_dir = Path(resume_dir)
    if not resume_dir.is_dir():
        raise ValueError("RESUME_SHARD_DIR_MISSING")
    prior_plan_path = _find_resume_shard_file(resume_dir, "full-plan.json")
    freeze_paths = _find_resume_shard_files(resume_dir, "full-freeze-context.json")
    legacy_paths = _find_resume_shard_files(resume_dir, "full-validation-context.json")
    if len(freeze_paths) > 1 or len(legacy_paths) > 1:
        raise ValueError("RESUME_SHARD_CONTEXT_AMBIGUOUS")
    if freeze_paths:
        prior_context_path = freeze_paths[0]
        context_kind = "freeze"
    elif legacy_paths:
        prior_context_path = legacy_paths[0]
        context_kind = "legacy"
    else:
        raise ValueError("RESUME_SHARD_CONTEXT_MISSING")
    try:
        prior_plan = json.loads(prior_plan_path.read_text("utf-8"))
        prior_context = json.loads(prior_context_path.read_text("utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("RESUME_SHARD_PLAN_OR_CONTEXT_INVALID") from exc
    verify_plan_against_snapshot(prior_plan, snapshot, snapshot_sha256)
    if prior_plan != plan:
        if (
            context_kind == "legacy"
            and prior_plan.get("batch_mode", "fixed") == "fixed"
            and plan_mode == "balanced"
        ):
            # A fresh balanced plan may be compared against a trusted legacy
            # fixed artifact (pre-sharding).  Adopt the prior fixed plan only
            # through the strict legacy context checks below; any balanced
            # mismatch or invalid context still fails closed.
            plan = prior_plan
            plan_mode = "fixed"
            current_context = dict(current_context)
            current_context.update({
                "plan_sha256": hashlib.sha256(_json_bytes(plan)).hexdigest(),
                "batch_mode": "fixed",
                "seed": plan.get("seed"),
                "batch_size": plan.get("batch_size"),
                "batch_ids": [batch["batch_id"] for batch in plan.get("batches", [])],
            })
        else:
            raise ValueError("RESUME_SHARD_PLAN_MISMATCH")
    expected_git = expected_git_commit or current_context.get("git_commit") or ""
    if context_kind == "freeze":
        context_errors = _context_errors(prior_context, prior_plan, snapshot_sha256, upstream_commit)
        if context_errors:
            raise ValueError("RESUME_SHARD_CONTEXT_INVALID: " + ",".join(context_errors))
        bindings = (
            "snapshot_sha256", "upstream_commit", "git_commit", "plan_sha256",
            "seed", "batch_size", "batch_mode", "batch_ids", "collection",
        )
        for key in bindings:
            if prior_context.get(key) != current_context.get(key):
                raise ValueError("RESUME_SHARD_CONTEXT_MISMATCH: " + key)
    else:
        if plan_mode != "fixed":
            raise ValueError("RESUME_SHARD_LEGACY_PLAN_NOT_FIXED")
        if current_context.get("collection") != "base":
            raise ValueError("RESUME_SHARD_LEGACY_COLLECTION_UNSUPPORTED")
        _validate_legacy_resume_context(
            prior_context, prior_plan, snapshot_sha256, upstream_commit,
            str(expected_git),
        )
        for key in (
            "snapshot_sha256", "upstream_commit", "git_commit",
            "seed", "batch_size", "batch_ids",
        ):
            if prior_context.get(key) != current_context.get(key):
                raise ValueError("RESUME_SHARD_CONTEXT_MISMATCH: " + key)
        if current_context.get("batch_mode") != "fixed":
            raise ValueError("RESUME_SHARD_CONTEXT_MISMATCH: batch_mode")
    legacy_context = {
        "schema_version": 1,
        "kind": "legado-full-context",
        "git_commit": current_context["git_commit"],
        "upstream_commit": upstream_commit,
        "snapshot_sha256": snapshot_sha256,
        "seed": plan["seed"],
        "batch_size": plan["batch_size"],
        "batch_ids": [batch["batch_id"] for batch in plan["batches"]],
    }
    source_batches = resume_dir / "full-batches"
    if source_batches.is_dir():
        batch_files = sorted(p for p in source_batches.iterdir() if p.is_file())
    else:
        batch_files = sorted(
            p for p in resume_dir.rglob("full-batch-*.json") if p.is_file()
        )
    if not batch_files:
        raise ValueError("RESUME_SHARD_BATCHES_MISSING")
    normalized_dir = Path(normalized_dir)
    source_dir = normalized_dir / "source"
    source_batch_dir = source_dir / "full-batches"
    source_batch_dir.mkdir(parents=True, exist_ok=True)
    normalized_dir.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(source_dir / "full-plan.json", prior_plan)
    _write_json_atomic(source_dir / "full-validation-context.json", legacy_context)
    seen_names: set[str] = set()
    expected_names = {
        f"full-batch-{batch['batch_id']}{suffix}"
        for batch in plan["batches"]
        for suffix in (".json", ".gate.json")
    }
    for path in batch_files:
        if path.name not in expected_names:
            raise ValueError("RESUME_SHARD_BATCH_UNEXPECTED: " + path.name)
        if path.name in seen_names:
            raise ValueError("RESUME_SHARD_BATCH_AMBIGUOUS: " + path.name)
        seen_names.add(path.name)
        (source_batch_dir / path.name).write_bytes(path.read_bytes())
    if not expected_git:
        raise ValueError("RESUME_SHARD_EXPECTED_GIT_MISSING")
    check_batch_dir = Path(check_batch_dir)
    report = resume_verified_batches(
        plan, snapshot, snapshot_sha256, upstream_commit,
        source_dir, check_batch_dir, expected_git_commit=str(expected_git),
    )
    # Script-compatible normalized dir: plan + legacy context + clean batches.
    _write_json_atomic(normalized_dir / "full-plan.json", plan)
    _write_json_atomic(normalized_dir / "full-validation-context.json", legacy_context)
    resume_batches = normalized_dir / "full-batches"
    resume_batches.mkdir(parents=True, exist_ok=True)
    for child in check_batch_dir.iterdir():
        if child.is_file() and child.name in expected_names:
            (resume_batches / child.name).write_bytes(child.read_bytes())
    report["schema_version"] = 1
    report["kind"] = "legado-full-shard-resume"
    report["resumed_only"] = True
    report["plan_mode"] = plan_mode
    report["prior_context_kind"] = context_kind
    return report


def build_shard_downloads(
    plan: dict[str, Any],
    frozen_shards: Any,
    *,
    run_id: str,
    run_attempt: str,
    artifact_suffix: str,
) -> dict[str, Any]:
    """Return exact shard artifact names/directories from the frozen matrix."""
    if not isinstance(run_id, str) or not re.fullmatch(r"[1-9][0-9]*", run_id):
        raise ValueError("SHARD_DOWNLOAD_RUN_ID_INVALID")
    if not isinstance(run_attempt, str) or not re.fullmatch(r"[1-9][0-9]*", run_attempt):
        raise ValueError("SHARD_DOWNLOAD_RUN_ATTEMPT_INVALID")
    if artifact_suffix not in SHARD_ARTIFACT_SUFFIXES:
        raise ValueError("SHARD_DOWNLOAD_SUFFIX_INVALID")
    expected_shards = _expected_frozen_shards(plan, frozen_shards)
    downloads = [
        {
            "shard_id": item["shard_id"],
            "artifact_name": (
                f"legado-full-shard-{item['shard_id']}-{run_id}-{run_attempt}{artifact_suffix}"
            ),
            "directory": item["shard_id"],
        }
        for item in expected_shards
    ]
    if not downloads:
        raise ValueError("SHARD_DOWNLOAD_EMPTY")
    return {
        "schema_version": 1,
        "kind": "legado-full-shard-downloads",
        "plan_sha256": hashlib.sha256(_json_bytes(plan)).hexdigest(),
        "run_id": run_id,
        "run_attempt": run_attempt,
        "artifact_suffix": artifact_suffix,
        "shard_ids": [item["shard_id"] for item in expected_shards],
        "downloads": downloads,
    }


def download_shard_artifacts(
    plan: dict[str, Any],
    snapshot: list[Any],
    snapshot_sha256: str,
    upstream_commit: str,
    frozen_shards: Any,
    *,
    run_id: str,
    run_attempt: str,
    artifact_suffix: str,
    repository: str,
    destination: Path,
    command_runner: Any = subprocess.run,
) -> dict[str, Any]:
    verify_plan_against_snapshot(plan, snapshot, snapshot_sha256)
    if not isinstance(repository, str) or not re.fullmatch(r"[^/\s]+/[^/\s]+", repository):
        raise ValueError("SHARD_DOWNLOAD_REPOSITORY_INVALID")
    specs = build_shard_downloads(
        plan, frozen_shards,
        run_id=run_id, run_attempt=run_attempt, artifact_suffix=artifact_suffix,
    )
    destination = Path(destination)
    if destination.exists():
        if not destination.is_dir() or any(destination.iterdir()):
            raise ValueError("SHARD_DOWNLOAD_DESTINATION_NOT_EMPTY")
    else:
        destination.mkdir(parents=True)
    specs["downloaded"] = []
    specs["failed_shards"] = []
    specs["failures"] = []
    for item in specs["downloads"]:
        target = destination / item["directory"]
        if target.exists():
            raise ValueError("SHARD_DOWNLOAD_TARGET_EXISTS: " + item["shard_id"])
        try:
            # Download outside the formal artifacts directory so a failed
            # download can never be staged even if cleanup fails.
            staging = Path(tempfile.mkdtemp(
                prefix=f".{destination.name}-{item['shard_id']}-",
                dir=str(destination.parent),
            ))
        except OSError:
            specs["failed_shards"].append(item["shard_id"])
            specs["failures"].append({
                "shard_id": item["shard_id"],
                "error": "SHARD_DOWNLOAD_STAGING_FAILED",
            })
            continue
        command = [
            "gh", "run", "download", str(run_id),
            "--repo", repository,
            "--name", item["artifact_name"],
            "--dir", str(staging),
        ]
        failure = None
        try:
            completed = command_runner(
                command, capture_output=True, text=True, encoding="utf-8",
                errors="replace", check=False,
            )
        except OSError:
            failure = "SHARD_DOWNLOAD_COMMAND_FAILED"
        else:
            if completed.returncode != 0:
                failure = "SHARD_DOWNLOAD_FAILED"
            elif not staging.is_dir() or not any(staging.iterdir()):
                failure = "SHARD_DOWNLOAD_EMPTY_ARTIFACT"
        if failure:
            # Best-effort cleanup only; correctness does not depend on it.
            shutil.rmtree(staging, ignore_errors=True)
            specs["failed_shards"].append(item["shard_id"])
            specs["failures"].append({"shard_id": item["shard_id"], "error": failure})
            continue
        if target.exists():
            shutil.rmtree(staging, ignore_errors=True)
            specs["failed_shards"].append(item["shard_id"])
            specs["failures"].append({
                "shard_id": item["shard_id"],
                "error": "SHARD_DOWNLOAD_TARGET_EXISTS",
            })
            continue
        try:
            # Same-parent atomic move: only a successful non-empty download
            # becomes visible in the formal shard directory.
            os.replace(staging, target)
        except OSError:
            shutil.rmtree(staging, ignore_errors=True)
            specs["failed_shards"].append(item["shard_id"])
            specs["failures"].append({
                "shard_id": item["shard_id"],
                "error": "SHARD_DOWNLOAD_PUBLISH_FAILED",
            })
            continue
        specs["downloaded"].append(item["shard_id"])
    specs["destination"] = str(destination)
    specs["missing_shards"] = list(specs["failed_shards"])
    specs["ok"] = not specs["failures"]
    specs["complete"] = not specs["failures"]
    return specs

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    plan_parser = sub.add_parser("plan", help="build deterministic full-validation batches")
    plan_parser.add_argument("--snapshot", type=Path, required=True)
    plan_parser.add_argument("--seed", default=DEFAULT_SEED)
    plan_parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    plan_parser.add_argument("--balanced", action="store_true",
                             help="balance batches by historical duration (missing falls back to count)")
    plan_parser.add_argument("--history", type=Path,
                             help="optional JSON duration history {snapshot_index: seconds} or {source_durations:{...}}")
    plan_parser.add_argument("--output", type=Path, required=True)
    plan_parser.add_argument("--expect-total", type=int)
    plan_parser.add_argument("--expect-eligible", type=int)
    plan_parser.add_argument("--expect-rejected", type=int)

    verify_plan_parser = sub.add_parser("verify-plan", help="verify a full plan against the snapshot")
    verify_plan_parser.add_argument("--plan", type=Path, required=True)
    verify_plan_parser.add_argument("--snapshot", type=Path, required=True)

    batch_plan_parser = sub.add_parser("batch-plan", help="write a sanitized batch plan")
    batch_plan_parser.add_argument("--plan", type=Path, required=True)
    batch_plan_parser.add_argument("--snapshot", type=Path, required=True)
    batch_plan_parser.add_argument("--batch-id", required=True)
    batch_plan_parser.add_argument("--output", type=Path, required=True)

    batch_samples_parser = sub.add_parser("batch-samples", help="write a private device sample plan for one batch")
    batch_samples_parser.add_argument("--plan", type=Path, required=True)
    batch_samples_parser.add_argument("--snapshot", type=Path, required=True)
    batch_samples_parser.add_argument("--batch-id", required=True)
    batch_samples_parser.add_argument("--output", type=Path, required=True)

    batch_meta_parser = sub.add_parser("batch-meta", help="print sample count and timeout for one batch")
    batch_meta_parser.add_argument("--plan", type=Path, required=True)
    batch_meta_parser.add_argument("--snapshot", type=Path, required=True)
    batch_meta_parser.add_argument("--batch-id", required=True)

    batch_list_parser = sub.add_parser("batch-list", help="print selected batch ids in plan order")
    batch_list_parser.add_argument("--plan", type=Path, required=True)
    batch_list_parser.add_argument("--snapshot", type=Path, required=True)
    batch_list_parser.add_argument("--select", default="")

    verify_batch_parser = sub.add_parser("verify-batch", help="gate and sanitize one full batch summary")
    verify_batch_parser.add_argument("--summary", type=Path, required=True)
    verify_batch_parser.add_argument("--plan", type=Path, required=True)
    verify_batch_parser.add_argument("--batch-id", required=True)
    verify_batch_parser.add_argument("--upstream-commit", required=True)
    verify_batch_parser.add_argument("--expected-samples", type=int, required=True)
    verify_batch_parser.add_argument("--max-samples", type=int, default=MAX_BATCH_SIZE)
    verify_batch_parser.add_argument("--output", type=Path)
    verify_batch_parser.add_argument("--sanitized-summary", type=Path)

    agg_parser = sub.add_parser("aggregate", help="verify and aggregate all sanitized batch summaries")
    agg_parser.add_argument("--plan", type=Path, required=True)
    agg_parser.add_argument("--snapshot", type=Path, required=True)
    agg_parser.add_argument("--upstream-commit", required=True)
    agg_parser.add_argument("--batch-dir", type=Path, required=True)
    agg_parser.add_argument("--output", type=Path, required=True)
    agg_parser.add_argument("--gate-output", type=Path, required=True)
    agg_parser.add_argument("--shards-dir", type=Path)
    agg_parser.add_argument("--context", type=Path)
    agg_parser.add_argument("--max-shards", type=int, default=DEFAULT_MAX_SHARDS)
    agg_parser.add_argument("--shards-manifest", type=Path)
    agg_parser.add_argument("--apk-manifest-sha256", default="")
    stage_parser = sub.add_parser("stage-shards", help="stage frozen-matrix shard dirs, declarations and batch gates")
    stage_parser.add_argument("--plan", type=Path, required=True)
    stage_parser.add_argument("--snapshot", type=Path, required=True)
    stage_parser.add_argument("--upstream-commit", required=True)
    stage_parser.add_argument("--context", type=Path, required=True)
    stage_parser.add_argument("--frozen-shards", type=Path, required=True)
    stage_parser.add_argument("--artifacts-dir", type=Path, required=True)
    stage_parser.add_argument("--shard-docs-dir", type=Path, required=True)
    stage_parser.add_argument("--batch-dir", type=Path, required=True)
    stage_parser.add_argument("--apk-manifest-sha256", default="")
    stage_parser.add_argument("--resume-batch-dir", type=Path)
    stage_parser.add_argument("--grid-output", type=Path)
    stage_parser.add_argument("--output", type=Path)

    freeze_parser = sub.add_parser("freeze-context", help="freeze plan/snapshot/code/upstream/run bindings")
    freeze_parser.add_argument("--plan", type=Path, required=True)
    freeze_parser.add_argument("--snapshot", type=Path, required=True)
    freeze_parser.add_argument("--upstream-commit", required=True)
    freeze_parser.add_argument("--git-commit", required=True)
    freeze_parser.add_argument("--run-id", default="")
    freeze_parser.add_argument("--run-attempt", default="")
    freeze_parser.add_argument("--collection", default="base")
    freeze_parser.add_argument("--frozen-at", default="")
    freeze_parser.add_argument("--output", type=Path, required=True)
    freeze_parser.add_argument("--github-output", type=Path)

    shards_parser = sub.add_parser("shards", help="compute deterministic balanced shard batch matrix")
    shards_parser.add_argument("--plan", type=Path, required=True)
    shards_parser.add_argument("--snapshot", type=Path, required=True)
    shards_parser.add_argument("--max-shards", type=int, default=DEFAULT_MAX_SHARDS)
    shards_parser.add_argument("--select", default="",
                               help="optional comma-separated exact batch subset")
    shards_parser.add_argument("--output", type=Path, required=True)
    shards_parser.add_argument("--github-output", type=Path)

    verify_shards_parser = sub.add_parser("verify-shards", help="strictly verify shard ownership/status/context")
    verify_shards_parser.add_argument("--plan", type=Path, required=True)
    verify_shards_parser.add_argument("--snapshot", type=Path, required=True)
    verify_shards_parser.add_argument("--shards-dir", type=Path, required=True)
    verify_shards_parser.add_argument("--context", type=Path)
    verify_shards_parser.add_argument("--shards-manifest", type=Path)
    verify_shards_parser.add_argument("--max-shards", type=int, default=DEFAULT_MAX_SHARDS)
    verify_shards_parser.add_argument("--apk-manifest-sha256", default="")
    verify_shards_parser.add_argument("--output", type=Path)

    status_parser = sub.add_parser("status", help="verify available batches and write sanitized progress")
    status_parser.add_argument("--plan", type=Path, required=True)
    status_parser.add_argument("--snapshot", type=Path, required=True)
    status_parser.add_argument("--upstream-commit", required=True)
    status_parser.add_argument("--batch-dir", type=Path, required=True)
    status_parser.add_argument("--output", type=Path, required=True)
    status_parser.add_argument("--current-batch", default="")
    status_parser.add_argument("--failed-batch", default="")
    status_parser.add_argument("--strict", action="store_true")

    resume_parser = sub.add_parser(
        "resume-batches",
        help="verify and import prior sanitized batches for the same plan/snapshot/commit",
    )
    resume_parser.add_argument("--plan", type=Path, required=True)
    resume_parser.add_argument("--snapshot", type=Path, required=True)
    resume_parser.add_argument("--upstream-commit", required=True)
    resume_parser.add_argument("--resume-dir", type=Path, required=True)
    resume_parser.add_argument("--target-batch-dir", type=Path, required=True)
    resume_parser.add_argument("--expected-git-commit", default="")
    resume_parser.add_argument("--output", type=Path)

    resume_shard_parser = sub.add_parser(
        "prepare-shard-resume",
        help="verify prior sharded plan/context and adapt verified batches for missing-only rerun",
    )
    resume_shard_parser.add_argument("--plan", type=Path, required=True)
    resume_shard_parser.add_argument("--snapshot", type=Path, required=True)
    resume_shard_parser.add_argument("--upstream-commit", required=True)
    resume_shard_parser.add_argument("--context", type=Path, required=True)
    resume_shard_parser.add_argument("--resume-dir", type=Path, required=True)
    resume_shard_parser.add_argument("--normalized-dir", type=Path, required=True)
    resume_shard_parser.add_argument("--check-batch-dir", type=Path, required=True)
    resume_shard_parser.add_argument("--expected-git-commit", default="")
    resume_shard_parser.add_argument("--output", type=Path)
    resume_shard_parser.add_argument("--github-output", type=Path)

    resume_mode_parser = sub.add_parser(
        "resume-plan-mode",
        help="report prior plan batch mode for resume routing",
    )
    resume_mode_parser.add_argument("--resume-dir", type=Path, required=True)
    adopt_legacy_parser = sub.add_parser(
        "adopt-legacy-plan",
        help="validate and adopt a trusted pre-sharding fixed plan for compatible resume",
    )
    adopt_legacy_parser.add_argument("--snapshot", type=Path, required=True)
    adopt_legacy_parser.add_argument("--upstream-commit", required=True)
    adopt_legacy_parser.add_argument("--resume-dir", type=Path, required=True)
    adopt_legacy_parser.add_argument("--expected-git-commit", default="")
    adopt_legacy_parser.add_argument("--output", type=Path, required=True)

    shard_downloads_parser = sub.add_parser(
        "shard-downloads",
        help="resolve exact shard artifact names/directories from the frozen matrix",
    )
    shard_downloads_parser.add_argument("--plan", type=Path, required=True)
    shard_downloads_parser.add_argument("--snapshot", type=Path, required=True)
    shard_downloads_parser.add_argument("--frozen-shards", type=Path, required=True)
    shard_downloads_parser.add_argument("--run-id", required=True)
    shard_downloads_parser.add_argument("--run-attempt", required=True)
    shard_downloads_parser.add_argument("--artifact-suffix", default="")
    shard_downloads_parser.add_argument("--output", type=Path)

    download_parser = sub.add_parser(
        "download-shards",
        help="download exact shard artifacts named by the frozen shard matrix",
    )
    download_parser.add_argument("--plan", type=Path, required=True)
    download_parser.add_argument("--snapshot", type=Path, required=True)
    download_parser.add_argument("--upstream-commit", required=True)
    download_parser.add_argument("--frozen-shards", type=Path, required=True)
    download_parser.add_argument("--run-id", required=True)
    download_parser.add_argument("--run-attempt", required=True)
    download_parser.add_argument("--artifact-suffix", default="")
    download_parser.add_argument("--repository", required=True)
    download_parser.add_argument("--destination", type=Path, required=True)
    download_parser.add_argument("--output", type=Path)

    merge_parser = sub.add_parser("merge", help="merge verified results into local import JSON and report")
    merge_parser.add_argument("--snapshot", type=Path, required=True)
    merge_parser.add_argument("--results", type=Path, required=True)
    merge_parser.add_argument("--import-output", type=Path, required=True)
    merge_parser.add_argument("--report-json", type=Path, required=True)
    merge_parser.add_argument("--report-md", type=Path, required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "plan":
            snapshot, sha = _read_snapshot(args.snapshot)
            history = None
            if args.history is not None and args.history.is_file():
                try:
                    history = json.loads(args.history.read_text("utf-8"))
                except (OSError, json.JSONDecodeError):
                    history = None
            plan = build_full_plan(
                snapshot, sha, args.seed, args.batch_size,
                batch_mode="balanced" if args.balanced else "fixed",
                duration_history=history,
            )
            if args.expect_total is not None and plan["total_sources"] != args.expect_total:
                raise ValueError("snapshot total source count mismatch")
            if args.expect_eligible is not None and plan["eligible_sources"] != args.expect_eligible:
                raise ValueError("snapshot eligible source count mismatch")
            if args.expect_rejected is not None and plan["rejected_sources"] != args.expect_rejected:
                raise ValueError("snapshot rejected source count mismatch")
            _write_json_atomic(args.output, plan)
            print(json.dumps({
                "kind": FULL_PLAN_KIND,
                "snapshot_sha256": sha,
                "total_sources": plan["total_sources"],
                "eligible_sources": plan["eligible_sources"],
                "rejected_sources": plan["rejected_sources"],
                "batch_count": plan["batch_count"],
                "batch_size": plan["batch_size"],
            }, ensure_ascii=False))
            return 0
        if args.command == "verify-plan":
            plan, snapshot, sha = _load_verified_plan(args.plan, args.snapshot)
            print(json.dumps({
                "ok": True,
                "snapshot_sha256": sha,
                "eligible_sources": plan["eligible_sources"],
                "batch_count": plan["batch_count"],
            }, ensure_ascii=False))
            return 0
        if args.command == "batch-plan":
            plan, snapshot, sha = _load_verified_plan(args.plan, args.snapshot)
            batch_plan = batch_plan_for(plan, args.batch_id)
            _write_json_atomic(args.output, batch_plan)
            return 0
        if args.command == "batch-samples":
            plan, snapshot, sha = _load_verified_plan(args.plan, args.snapshot)
            samples = batch_samples_for(plan, snapshot, sha, args.batch_id)
            _write_json_atomic(args.output, samples, private=True)
            return 0
        if args.command == "batch-meta":
            plan, snapshot, sha = _load_verified_plan(args.plan, args.snapshot)
            count, timeout = batch_meta(plan, args.batch_id)
            print(f"{count} {timeout}")
            return 0
        if args.command == "batch-list":
            plan, snapshot, sha = _load_verified_plan(args.plan, args.snapshot)
            selected = batch_list(plan, args.select)
            print("\n".join(selected))
            return 0
        if args.command == "verify-batch":
            if not BATCH_ID_RE.fullmatch(args.batch_id):
                raise ValueError("invalid batch id")
            summary = json.loads(args.summary.read_text("utf-8"))
            batch_plan = json.loads(args.plan.read_text("utf-8"))
            result = md3_pilot.verify_samples(
                summary,
                batch_plan,
                args.upstream_commit,
                expected_samples=args.expected_samples,
                max_samples=args.max_samples,
                batch_id=args.batch_id,
            )
            sanitized: dict[str, Any] | None = None
            if result["ok"]:
                try:
                    sanitized = md3_pilot.sanitize_samples(
                        summary,
                        batch_plan,
                        args.upstream_commit,
                        expected_samples=args.expected_samples,
                        max_samples=args.max_samples,
                        batch_id=args.batch_id,
                    )
                except ValueError:
                    result = {
                        **result,
                        "ok": False,
                        "errors": list(result["errors"]) + ["sanitized batch summary rebuild failed"],
                    }
            if args.sanitized_summary:
                if result["ok"] and sanitized is not None:
                    _write_json_atomic(args.sanitized_summary, sanitized, private=True)
                else:
                    args.sanitized_summary.unlink(missing_ok=True)
            if args.output:
                _write_json_atomic(args.output, result)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["ok"] else 1
        if args.command == "freeze-context":
            plan, snapshot, sha = _load_verified_plan(args.plan, args.snapshot)
            context = freeze_full_context(
                plan, sha, args.upstream_commit, args.git_commit,
                run_id=args.run_id, run_attempt=args.run_attempt,
                collection=args.collection,
                frozen_at=args.frozen_at or None,
            )
            _write_json_atomic(args.output, context)
            if args.github_output:
                plan_sha = hashlib.sha256(_json_bytes(plan)).hexdigest()
                context_sha = hashlib.sha256(_json_bytes(context)).hexdigest()
                with args.github_output.open("a", encoding="utf-8", newline="\n") as handle:
                    handle.write(f"plan_sha256={plan_sha}\ncontext_sha256={context_sha}\n")
            print(json.dumps(context, ensure_ascii=False))
            return 0
        if args.command == "shards":
            plan, snapshot, sha = _load_verified_plan(args.plan, args.snapshot)
            shard_list = build_shards(plan, args.max_shards, select=args.select)
            document = {
                "schema_version": 1,
                "kind": "legado-full-shards",
                "plan_sha256": hashlib.sha256(_json_bytes(plan)).hexdigest(),
                "max_shards": args.max_shards,
                "shards": shard_list,
            }
            if args.select:
                document["selected_batches"] = batch_list(plan, args.select)
            _write_json_atomic(args.output, document)
            if args.github_output:
                include = [
                    {
                        "shard_id": item["shard_id"],
                        "batches": ",".join(item["batches"]),
                        "batch_timeout_sum_seconds": item["batch_timeout_sum_seconds"],
                    }
                    for item in shard_list
                ]
                matrix = json.dumps({"include": include}, separators=(",", ":"))
                with args.github_output.open("a", encoding="utf-8", newline="\n") as handle:
                    handle.write(f"matrix={matrix}\n")
                    handle.write(f"shard_count={len(shard_list)}\n")
            print(json.dumps(document, ensure_ascii=False))
            return 0
        if args.command == "verify-shards":
            plan, snapshot, sha = _load_verified_plan(args.plan, args.snapshot)
            context = None
            context_sha256 = None
            if args.context is not None:
                context_raw = args.context.read_bytes()
                context = json.loads(context_raw.decode("utf-8"))
                context_sha256 = hashlib.sha256(context_raw).hexdigest()
            docs = []
            for path in sorted(Path(args.shards_dir).glob("full-shard-*.json")):
                try:
                    docs.append(json.loads(path.read_text("utf-8")))
                except (OSError, json.JSONDecodeError):
                    docs.append({"shard_id": None, "__invalid__": True})
            if context is not None:
                context_errors = _context_errors(context, plan, sha)
                if context_errors:
                    raise ValueError("SHARD_VERIFICATION_FAILED: " + ",".join(context_errors))
            expected_shards = build_shards(plan, args.max_shards)
            if args.shards_manifest is not None:
                frozen = json.loads(args.shards_manifest.read_text("utf-8"))
                expected_shards = _expected_frozen_shards(plan, frozen)
            result = validate_shard_documents(
                plan, docs,
                expected_shards=expected_shards,
                context=context,
                context_sha256=context_sha256,
                expected_apk_manifest_sha256=args.apk_manifest_sha256 or None,
            )
            if args.output:
                _write_json_atomic(args.output, result)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == "stage-shards":
            plan, snapshot, sha = _load_verified_plan(args.plan, args.snapshot)
            context_raw = args.context.read_bytes()
            context = json.loads(context_raw.decode("utf-8"))
            frozen_shards = json.loads(args.frozen_shards.read_text("utf-8"))
            report = stage_shard_artifacts(
                plan, snapshot, sha, args.upstream_commit, context, frozen_shards,
                args.artifacts_dir, args.shard_docs_dir, args.batch_dir,
                expected_apk_manifest_sha256=args.apk_manifest_sha256 or None,
                context_sha256=hashlib.sha256(context_raw).hexdigest(),
                resume_batch_dir=args.resume_batch_dir,
            )
            if args.output:
                _write_json_atomic(args.output, report)
            print(json.dumps(report, ensure_ascii=False))
            return 0
        if args.command == "aggregate":
            plan, snapshot, sha = _load_verified_plan(args.plan, args.snapshot)
            summaries = _load_batch_summaries(plan, args.batch_dir)
            shard_docs = None
            context = None
            context_sha256 = None
            if args.context is not None:
                context_raw = args.context.read_bytes()
                context = json.loads(context_raw.decode("utf-8"))
                context_sha256 = hashlib.sha256(context_raw).hexdigest()
            if args.shards_dir is not None:
                shard_docs = []
                for path in sorted(Path(args.shards_dir).glob("full-shard-*.json")):
                    try:
                        shard_docs.append(json.loads(path.read_text("utf-8")))
                    except (OSError, json.JSONDecodeError):
                        shard_docs.append({"shard_id": None, "__invalid__": True})
            expected_shards = None
            if context is not None:
                expected_shards = build_shards(plan, args.max_shards)
                if args.shards_manifest is not None:
                    frozen = json.loads(args.shards_manifest.read_text("utf-8"))
                    expected_shards = _expected_frozen_shards(plan, frozen)
            document, gate = aggregate_full_results(
                plan, snapshot, sha, args.upstream_commit, summaries,
                shard_documents=shard_docs, context=context,
                expected_shards=expected_shards,
                expected_apk_manifest_sha256=args.apk_manifest_sha256 or None,
                context_sha256=context_sha256,
            )
            _write_json_atomic(args.gate_output, gate)
            if document is None or not gate.get("ok"):
                args.output.unlink(missing_ok=True)
                print(json.dumps(gate, ensure_ascii=False))
                return 1
            _write_json_atomic(args.output, document)
            print(json.dumps(gate, ensure_ascii=False))
            return 0
        if args.command == "status":
            plan, snapshot, sha = _load_verified_plan(args.plan, args.snapshot)
            summaries = _load_batch_summaries(plan, args.batch_dir)
            progress = build_progress(
                plan,
                snapshot,
                sha,
                args.upstream_commit,
                summaries,
                current_batch=args.current_batch or None,
                failed_batch=args.failed_batch or None,
            )
            _write_json_atomic(args.output, progress)
            print(json.dumps(progress, ensure_ascii=False))
            if args.strict and not progress["complete"]:
                return 1
            return 0
        if args.command == "resume-batches":
            plan, snapshot, sha = _load_verified_plan(args.plan, args.snapshot)
            report = resume_verified_batches(
                plan,
                snapshot,
                sha,
                args.upstream_commit,
                args.resume_dir,
                args.target_batch_dir,
                expected_git_commit=args.expected_git_commit,
            )
            if args.output:
                _write_json_atomic(args.output, report)
            print(json.dumps(report, ensure_ascii=False))
            return 0
        if args.command == "prepare-shard-resume":
            plan, snapshot, sha = _load_verified_plan(args.plan, args.snapshot)
            context = json.loads(args.context.read_text("utf-8"))
            report = prepare_sharded_resume(
                plan, snapshot, sha, args.upstream_commit, context,
                args.resume_dir, args.normalized_dir, args.check_batch_dir,
                args.expected_git_commit,
            )
            if args.output:
                _write_json_atomic(args.output, report)
            if args.github_output:
                with args.github_output.open("a", encoding="utf-8", newline="\n") as handle:
                    handle.write("missing_batches=" + ",".join(report["missing_batches"]) + "\n")
                    handle.write("resume_complete=" + ("true" if report["complete"] else "false") + "\n")
                    handle.write("resumed_batches=" + ",".join(report["resumed_batches"]) + "\n")
            print(json.dumps(report, ensure_ascii=False))
            return 0
        if args.command == "resume-plan-mode":
            print(resume_plan_mode(args.resume_dir))
            return 0
        if args.command == "adopt-legacy-plan":
            snapshot, sha = _read_snapshot(args.snapshot)
            report = adopt_legacy_fixed_resume_plan(
                snapshot, sha, args.upstream_commit, args.resume_dir,
                args.expected_git_commit, args.output,
            )
            print(json.dumps(report, ensure_ascii=False))
            return 0
        if args.command == "shard-downloads":
            plan, _snapshot, _sha = _load_verified_plan(args.plan, args.snapshot)
            frozen_shards = json.loads(args.frozen_shards.read_text("utf-8"))
            report = build_shard_downloads(
                plan, frozen_shards,
                run_id=args.run_id, run_attempt=args.run_attempt,
                artifact_suffix=args.artifact_suffix,
            )
            if args.output:
                _write_json_atomic(args.output, report)
            print(json.dumps(report, ensure_ascii=False))
            return 0
        if args.command == "download-shards":
            plan, snapshot, sha = _load_verified_plan(args.plan, args.snapshot)
            frozen_shards = json.loads(args.frozen_shards.read_text("utf-8"))
            report = download_shard_artifacts(
                plan, snapshot, sha, args.upstream_commit, frozen_shards,
                run_id=args.run_id, run_attempt=args.run_attempt,
                artifact_suffix=args.artifact_suffix, repository=args.repository,
                destination=args.destination,
            )
            if args.output:
                _write_json_atomic(args.output, report)
            print(json.dumps(report, ensure_ascii=False))
            return 0
        if args.command == "merge":
            snapshot, sha = _read_snapshot(args.snapshot)
            results_doc = json.loads(args.results.read_text("utf-8"))
            imported, report = merge_results(snapshot, sha, results_doc)
            import_sha = _write_json_atomic(args.import_output, imported)
            if import_sha != report["import_sha256"]:
                raise ValueError("local import digest mismatch")
            _write_json_atomic(args.report_json, report)
            args.report_md.parent.mkdir(parents=True, exist_ok=True)
            args.report_md.write_text(_report_markdown(report), encoding="utf-8", newline="\n")
            print(json.dumps({
                "ok": True,
                "import_output": str(args.import_output),
                "report_json": str(args.report_json),
                "report_md": str(args.report_md),
                "network_groups": report["network_groups"],
                "import_sha256": report["import_sha256"],
            }, ensure_ascii=False))
            return 0
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        # Never echo potentially sensitive snapshot/result field values from an exception.
        print("full-validation error: invalid input or verification failure", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
