#!/usr/bin/env python3
"""Deterministic shard planning and sanitized relay/cache consolidation helpers.

No network or device side effects.  The helpers are shared by the weekly
sharded collection/prescreen stages and offline tests for bounded concurrency,
deterministic ordering, coverage preservation and safe relay payloads.
"""
from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Iterable

from legado_audit.cache import (
    cache_entry_fresh, is_transient_failure, json_digest, sanitize_cached_result,
    sanitize_feed, sanitize_source_metadata,
)

SHARD_COUNT_DEFAULT = 6
MAX_TOTAL_CONCURRENCY = 12
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.I)


def deterministic_partition(items: Iterable[Any], shard_count: int = SHARD_COUNT_DEFAULT) -> list[list[Any]]:
    """Partition items into contiguous shards preserving original order."""
    values = list(items)
    count = max(1, int(shard_count))
    if not values:
        return []
    count = min(count, len(values))
    base, extra = divmod(len(values), count)
    shards: list[list[Any]] = []
    start = 0
    for index in range(count):
        size = base + (1 if index < extra else 0)
        shards.append(values[start:start + size])
        start += size
    return shards


def site_group_key(group: Any) -> str:
    keys = []
    if isinstance(group, dict):
        records = group.get("pending") or []
    elif isinstance(group, list):
        records = group
    else:
        records = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        key = rec.get("site_key") or rec.get("candidate_id") or ""
        keys.append(str(key))
    return "|".join(sorted(keys))


def deterministic_site_shards(jobs: list[Any],
                              shard_count: int = SHARD_COUNT_DEFAULT) -> list[list[Any]]:
    """Group already alias-resolved site jobs into deterministic shards.

    Jobs are ordered by their canonical site/candidate keys before contiguous
    partitioning so the same site never lands in two shards and order is stable
    across processes.
    """
    ordered = sorted(jobs, key=site_group_key)
    return deterministic_partition(ordered, shard_count)


def sanitize_relay_audit_row(row: Any) -> dict[str, Any]:
    """Whitelist a feed audit row for safe shard relay/artifact exchange."""
    cleaned = sanitize_feed(row) if isinstance(row, dict) else {}
    out: dict[str, Any] = {}
    for key in ("url", "title", "status", "error_type", "count", "outcome",
                "retrieved_at", "truncated", "size", "shard_id"):
        if key in cleaned and isinstance(cleaned[key], (str, int, bool, type(None))):
            out[key] = cleaned[key]
    return out


def relay_payload(shard_id: str, audit: list[Any], records_count: int,
                  failure_counts: dict[str, int] | None = None) -> dict[str, Any]:
    """Safe shard result payload: sanitized audit summary and numeric counts only.

    Raw feed records/rules, response bodies and any URL query/credentials are
    never part of the relay document.
    """
    return {
        "schema_version": 1,
        "kind": "legado-feed-shard-relay",
        "shard_id": str(shard_id),
        "audit": [sanitize_relay_audit_row(row) for row in audit],
        "records": int(records_count),
        "failure_counts": {str(k): int(v) for k, v in (failure_counts or {}).items()},
        "relay_sha256": json_digest([sanitize_relay_audit_row(row) for row in audit]),
    }


def merge_shard_audits(shards: list[list[dict[str, Any]]],
                       expected_urls: list[str] | None = None) -> list[dict[str, Any]]:
    """Merge per-shard audit rows deterministically; reject duplicates/omissions."""
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rows in shards:
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("SHARD_AUDIT_ROW_INVALID")
            key = str(row.get("url") or "") + "\0" + str(row.get("outcome") or "")
            if key in seen:
                raise ValueError("SHARD_AUDIT_DUPLICATE")
            seen.add(key)
            merged.append(dict(row))
    if expected_urls is not None:
        order = {url: index for index, url in enumerate(expected_urls)}
        if len(merged) != len(order):
            raise ValueError("SHARD_AUDIT_COVERAGE_MISMATCH")
        if sorted(str(r.get("url") or "") for r in merged) != sorted(order):
            raise ValueError("SHARD_AUDIT_COVERAGE_MISMATCH")
        merged.sort(key=lambda r: order[str(r.get("url") or "")])
    return merged


def consolidate_attempt_cache(path: Path, *, candidate_ids: set[str] | None = None,
                              max_age_seconds: float | None = 192.0 * 3600.0,
                              now_epoch: float | None = None) -> dict[str, Any]:
    """Centrally sanitize/dedupe web pre-screen attempts.jsonl.

    Later valid rows for the same candidate supersede older rows; transient
    failures are dropped, unsanitized/oversized values are stripped through
    sanitize_cached_result.  The file is rewritten atomically only when valid.
    """
    import time
    path = Path(path)
    now = time.time() if now_epoch is None else float(now_epoch)
    merged: dict[str, dict[str, Any]] = {}
    rows_seen = 0
    dropped = 0
    if path.is_file():
        for line in path.read_text("utf-8").splitlines():
            try:
                row = json.loads(line)
            except Exception:
                dropped += 1
                continue
            if not isinstance(row, dict):
                dropped += 1
                continue
            rows_seen += len(row)
            for cid, entry in row.items():
                if not isinstance(cid, str) or not isinstance(entry, dict):
                    dropped += 1
                    continue
                if candidate_ids is not None and cid not in candidate_ids:
                    continue
                clean = sanitize_cached_result(entry)
                if not clean or is_transient_failure(clean):
                    dropped += 1
                    continue
                stamp = clean.get("verified_at_epoch")
                if (isinstance(stamp, bool) or not isinstance(stamp, (int, float))
                        or (max_age_seconds is not None and now - float(stamp) > max_age_seconds)):
                    dropped += 1
                    continue
                merged[cid] = clean
    if merged:
        tmp = path.with_name(path.name + ".tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            for cid in sorted(merged):
                handle.write(json.dumps({cid: merged[cid]}, ensure_ascii=False, sort_keys=True) + "\n")
        os.replace(tmp, path)
    elif path.exists():
        path.write_text("", encoding="utf-8")
    return {"rows_seen": rows_seen, "deduped": len(merged), "dropped": dropped}


def consolidate_verification_cache(path: Path, *, max_age_seconds: float | None = 192.0 * 3600.0,
                                   now_epoch: float | None = None) -> dict[str, Any]:
    """Centrally sanitize/dedupe pipeline pre-screen cache results.json."""
    import time
    path = Path(path)
    if not path.is_file():
        return {"rows_seen": 0, "deduped": 0, "dropped": 0}
    now = time.time() if now_epoch is None else float(now_epoch)
    try:
        loaded = json.loads(path.read_text("utf-8"))
    except Exception:
        return {"rows_seen": 0, "deduped": 0, "dropped": 1}
    if not isinstance(loaded, dict):
        return {"rows_seen": 0, "deduped": 0, "dropped": 1}
    merged: dict[str, dict[str, Any]] = {}
    dropped = 0
    for cid, entry in loaded.items():
        if not isinstance(cid, str) or not isinstance(entry, dict):
            dropped += 1
            continue
        clean = sanitize_cached_result(entry)
        stamp = clean.get("verified_at_epoch") if clean else None
        if (not clean or is_transient_failure(clean)
                or isinstance(stamp, bool) or not isinstance(stamp, (int, float))
                or (max_age_seconds is not None and now - float(stamp) > max_age_seconds)):
            dropped += 1
            continue
        merged[cid] = clean
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                   encoding="utf-8")
    os.replace(tmp, path)
    return {"rows_seen": len(loaded), "deduped": len(merged), "dropped": dropped}


class ConcurrencyGate:
    """Shared bounded-semaphore gate accounting active/peak workers."""

    def __init__(self, limit: int = MAX_TOTAL_CONCURRENCY):
        self.limit = max(1, int(limit))
        self._semaphore = threading.BoundedSemaphore(self.limit)
        self._lock = threading.Lock()
        self.active = 0
        self.peak = 0

    def __enter__(self):
        self._semaphore.acquire()
        with self._lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        return self

    def __exit__(self, *exc):
        with self._lock:
            self.active -= 1
        self._semaphore.release()
        return False

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {"limit": self.limit, "active": self.active, "peak": self.peak}
