"""Collect anonymous public reading lists. No credentials or imported scripts."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import gzip
import io
import json
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from legado_audit.cache import (
    CACHE_SCHEMA_VERSION, DEFAULT_CACHE_MAX_AGE_HOURS, cache_entry_fresh,
    is_transient_failure, json_digest, redact_text_urls, redact_url,
    rule_digest, sanitize_cached_result, sanitize_feed,
    sanitize_source_metadata,
)
from legado_audit.pipeline import analyze_candidates, select_best_per_site
from legado_audit.publication import flagged, select
from legado_audit.sites import site_key
from legado_sharding import (
    ConcurrencyGate, consolidate_attempt_cache, deterministic_partition,
    deterministic_site_shards, merge_shard_audits, relay_payload,
)
from legado_audit.verifier import (
    HostCircuitBreaker, HostRateLimiter, HttpClient, Verifier, VerifyConfig,
)

_FEED_FAILURE_OUTCOMES = frozenset({
    "request_failed", "truncated", "decode_error", "parse_error", "invalid_shape",
})
_FEED_OK_OUTCOMES = frozenset({"ok", "empty"})

FEEDS = [
    "https://bitbucket.org/xiu2/yuedu/raw/master/shuyuan",
    "https://shuyuan.nyasama.cc/shuyuan/665afdacc506a084c87c207f9d9ad4ec.json",
    "https://yuedu.xiu2.xyz/shuyuan",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1320.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1308.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1353.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1340.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1368.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1358.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1343.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1298.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1335.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1367.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/790.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/755.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1325.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1366.json"
]
CACHE = Path("cache/web")
MAX_FEED_BYTES = 25_000_000
MIAO_INDEX_URL = "https://yuedu.miaogongzi.net/gx.html"
UNSAFE = re.compile(r"(?i)@js:|<js>|javascript:|bearer |authorization|access_token|api[_-]?key|cookie[\x22']?\s*:|<script|\b(?:eval|java|fetch)\s*[.(]")
SKIP = re.compile(r"(?i)漫画|有声|影视|广播剧|听书|视频|音乐|付费|试看|试读|音频|短剧|图源|图片|写真|\bVIP\b|福利|黄[色网]|H漫|禁书|黄站|色文|H书|小黄|黄网|肉屋|禁忌|乱伦|情色|成人|无码|番号")


def _miao_directory(client):
    """Fetch and parse the dynamic miao directory with explicit outcomes."""
    result = {
        "ok": False, "outcome": "", "links": {},
        "status": None, "error_type": "", "truncated": False, "size": 0,
    }
    try:
        response = client.fetch(MIAO_INDEX_URL)
    except Exception as exc:
        result.update(outcome="request_failed", error_type=type(exc).__name__)
        return result
    result["status"] = getattr(response, "status", None)
    result["error_type"] = getattr(response, "error_type", "") or ""
    result["truncated"] = bool(getattr(response, "truncated", False))
    result["size"] = len(getattr(response, "body", b"") or b"")
    if not getattr(response, "ok", True):
        result["outcome"] = "request_failed"
        if not result["error_type"]:
            result["error_type"] = "request_failed"
        return result
    if result["truncated"]:
        result["outcome"] = "truncated"
        result["error_type"] = "truncated"
        return result
    try:
        text = response.text
        if not isinstance(text, str):
            raise UnicodeError("directory text unavailable")
    except Exception as exc:
        result.update(outcome="decode_error", error_type=type(exc).__name__)
        return result
    import html
    pattern = r"""<h1[^>]*>([^<]+)</h1>|href=["']yuedu://booksource/importonline\?src=([^"']+)"""
    links = {}
    title = ""
    for heading, target in re.findall(pattern, text, re.I):
        if heading:
            title = html.unescape(heading.strip())
        elif target.startswith("https://"):
            links[html.unescape(target)] = title
    if not links:
        result["outcome"] = "no_links"
        return result
    result.update(ok=True, outcome="ok", links=links)
    return result


def miao_links(client):
    result = _miao_directory(client)
    if not result.get("ok"):
        raise ValueError("No book-source import links found")
    return result["links"]


class PayloadTooLarge(ValueError):
    """Explicit failure for plain or decompressed feed payloads over the limit."""


def unpack(data):
    if data.startswith(bytes.fromhex("1f8b")):
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as reader:
            data = reader.read(MAX_FEED_BYTES + 1)
    if len(data) > MAX_FEED_BYTES:
        raise PayloadTooLarge(
            f"feed payload exceeds {MAX_FEED_BYTES} bytes"
        )
    return json.loads(data.decode("utf-8-sig"))


def _atomic_write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf8")
    os.replace(tmp, path)


FEED_WORKERS = 4


def collect(group, base_dir=".", *, client=None, limiter=None,
            breaker=None, failure_threshold=3, failure_cooldown=60.0,
            feed_workers=None, slots=None, _links=None, _paths=None,
            shard_id=None):
    """Fetch a feed group's list/directory on every run.

    List entries are the upstream source-of-truth and are never reused from a
    previous week's cache without a fresh request.  Rule-level pre-screen
    results are cached separately in verify_new()/attempts.jsonl.

    Independent feeds are fetched with a small bounded worker pool sharing the
    same HttpClient host limiter/circuit breaker; results are always merged in
    the original feed order so audit rows and records stay deterministic.
    """
    cache_dir = Path(base_dir) / "cache" / "web"
    cache_dir.mkdir(exist_ok=True, parents=True)
    feeds_path = cache_dir / f"{group}-feeds.json"
    records_path = cache_dir / f"{group}-records.json"
    if _paths is not None:
        feeds_path, records_path = (Path(item) for item in _paths)
        feeds_path.parent.mkdir(parents=True, exist_ok=True)
        records_path.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    if client is None:
        client = HttpClient(timeout=9, max_retries=0, min_interval=1, max_bytes=22_000_000,
                            limiter=limiter, circuit_breaker=breaker,
                            failure_threshold=failure_threshold,
                            failure_cooldown=failure_cooldown)
        # Production/default client path may use bounded feed concurrency.
        default_workers = FEED_WORKERS
    else:
        # Custom/fake clients stay serial unless concurrency is requested
        # explicitly; production HttpClient instances opt in below.
        default_workers = FEED_WORKERS if isinstance(client, HttpClient) else 1
    workers = max(1, int(feed_workers)) if feed_workers is not None else max(1, default_workers)
    requests_before = getattr(client, "request_count", 0)
    records, audit = [], []
    if _links is not None:
        directory = {"ok": True, "outcome": "ok", "links": dict(_links)}
    else:
        directory = _miao_directory(client) if group == "miao" else None
    if group == "miao" and not directory.get("ok") and _links is None:
        # A failed dynamic directory is a channel-level failure.  Clear this
        # run's intermediates atomically so stale prior records cannot survive.
        _atomic_write_json(feeds_path, [])
        _atomic_write_json(records_path, [])
        return {
            "group": group, "ok": False, "cached": False, "list_refreshed": False,
            "directory_ok": False,
            "directory_outcome": directory.get("outcome") or "directory_failed",
            "directory_status": directory.get("status"),
            "directory_error_type": directory.get("error_type") or "",
            "requests": getattr(client, "request_count", 0) - requests_before,
            "feeds": 0, "records": 0, "ok_feeds": 0, "empty_feeds": 0,
            "failed_feeds": 0, "excluded_feeds": 0, "attempted_feeds": 0,
            "failed_feeds_request": 0, "failed_feeds_truncated": 0,
            "failed_feeds_decode": 0, "failed_feeds_parse": 0,
            "failed_feeds_invalid_shape": 0,
            "failed_directories": 1,
            "failure_counts": {
                "directory_" + str(directory.get("outcome") or "failed"): 1
            },
            "elapsed_sec": round(time.monotonic() - started, 3),
        }
    links = directory["links"] if _links is not None else (
        directory["links"] if group == "miao" else dict.fromkeys(FEEDS, "")
    )
    items = list(links.items())
    failure_counts = {}

    def fetch_one(feed_index: int, url: str, heading: str):
        safe_url = redact_url(url)
        safe_title = redact_text_urls(heading)
        ts = datetime.now(timezone.utc).isoformat()
        if "漫画" in heading or flagged(heading):
            return {
                "kind": "excluded", "url": url,
                "audit": dict(
                    url=safe_url, title=safe_title, status="excluded", error_type="",
                    count=0, outcome="excluded", retrieved_at=ts,
                    truncated=False, size=0,
                ),
                "rows": None,
            }
        outcome = ""
        error_type = ""
        rows = []
        status = None
        truncated = False
        size = 0
        try:
            try:
                if slots is not None:
                    with slots:
                        res = client.fetch(url)
                else:
                    res = client.fetch(url)
            except Exception as exc:
                res = None
                outcome = "request_failed"
                error_type = type(exc).__name__
            if res is not None:
                status = getattr(res, "status", None)
                error_type = getattr(res, "error_type", "") or ""
                truncated = bool(getattr(res, "truncated", False))
                body = getattr(res, "body", b"") or b""
                size = len(body)
                if not getattr(res, "ok", True):
                    outcome = "request_failed"
                    if not error_type:
                        error_type = "request_failed"
                elif truncated:
                    outcome = "truncated"
                    error_type = error_type or "truncated"
                elif size > MAX_FEED_BYTES:
                    outcome = "truncated"
                    error_type = "PayloadTooLarge"
                else:
                    try:
                        parsed_rows = unpack(body)
                    except PayloadTooLarge as exc:
                        outcome = "truncated"
                        error_type = type(exc).__name__
                    except (UnicodeError, OSError, EOFError) as exc:
                        outcome = "decode_error"
                        error_type = type(exc).__name__
                    except (ValueError, TypeError) as exc:
                        outcome = "parse_error"
                        error_type = type(exc).__name__
                    else:
                        if not isinstance(parsed_rows, list):
                            outcome = "invalid_shape"
                            error_type = "invalid_shape"
                        else:
                            rows = parsed_rows
                            outcome = "empty" if not rows else "ok"
        except Exception as exc:
            # Isolate one feed's unexpected failure without echoing its URL.
            res = None
            outcome = "request_failed"
            error_type = type(exc).__name__
            rows = []
            status = None
            truncated = False
            size = 0
        accepted = [source for source in rows if isinstance(source, dict)] \
            if outcome not in _FEED_FAILURE_OUTCOMES else []
        return {
            "kind": "feed", "url": url,
            "audit": dict(url=safe_url, title=safe_title, status=status,
                          error_type=error_type, count=len(accepted),
                          outcome=outcome, retrieved_at=ts,
                          truncated=truncated, size=size),
            "rows": rows,
        }

    task_futures = []
    if workers > 1 and len(items) > 1:
        with ThreadPoolExecutor(max_workers=min(workers, len(items))) as pool:
            task_futures = [
                pool.submit(fetch_one, idx, url, heading)
                for idx, (url, heading) in enumerate(items, 1)
            ]
            ordered = [fut.result() for fut in task_futures]
    else:
        ordered = [
            fetch_one(idx, url, heading)
            for idx, (url, heading) in enumerate(items, 1)
        ]
    for feed_index, (item, (url, _heading)) in enumerate(zip(ordered, items), 1):
        row = item["audit"]
        audit.append(row)
        outcome = row["outcome"]
        if outcome in _FEED_FAILURE_OUTCOMES:
            failure_counts[outcome] = failure_counts.get(outcome, 0) + 1
        # Never print dynamic feed URLs (miao directory URLs may carry tokens).
        print("feed", feed_index, outcome, row.get("count", 0), flush=True)
        if outcome in _FEED_FAILURE_OUTCOMES or outcome == "excluded":
            continue
        ts = row["retrieved_at"]
        safe_url = row["url"]
        for idx, source in enumerate(item.get("rows") or []):
            if not isinstance(source, dict):
                continue
            cid_seed = json.dumps(
                [url, idx, str(source.get("bookSourceUrl") or ""),
                 str(source.get("bookSourceName") or "")],
                ensure_ascii=False, separators=(",", ":"),
            )
            cid = "web_" + hashlib.sha256(cid_seed.encode("utf-8")).hexdigest()[:16]
            records.append(dict(candidate_id=cid, source=source, repo=urlsplit(url).hostname,
                                source_url=safe_url, file=urlsplit(url).path, raw_index=idx,
                                retrieved_at=ts, dedup_new=True))
    # Current-run manifest only: written atomically after a real fetch.  No
    # cross-run freshness/meta file is consulted, so failures/host_deferred are
    # retried on the next scheduled run.
    _atomic_write_json(feeds_path, audit)
    _atomic_write_json(records_path, records)
    ok_feeds = sum(1 for item in audit if item.get("outcome") in _FEED_OK_OUTCOMES)
    empty_feeds = sum(1 for item in audit if item.get("outcome") == "empty")
    failed_feeds = sum(1 for item in audit if item.get("outcome") in _FEED_FAILURE_OUTCOMES)
    excluded_feeds = sum(1 for item in audit if item.get("outcome") == "excluded")
    attempted_feeds = len(audit) - excluded_feeds
    directory_ok = bool(directory.get("ok")) if group == "miao" else True
    # A channel fails only when its required directory failed or every
    # attempted feed failed.  Valid empty arrays count as success; single feed
    # failures are counted and retried next week without discarding good feeds.
    channel_ok = bool(directory_ok and (attempted_feeds == 0 or ok_feeds > 0))
    return {"group": group, "ok": channel_ok, "cached": False,
            "list_refreshed": bool(directory_ok),
            "directory_ok": directory_ok,
            "directory_outcome": (directory.get("outcome") if directory else "ok"),
            "requests": getattr(client, "request_count", 0) - requests_before,
            "feeds": len(audit), "records": len(records),
            "ok_feeds": ok_feeds, "empty_feeds": empty_feeds,
            "failed_feeds": failed_feeds, "excluded_feeds": excluded_feeds,
            "attempted_feeds": attempted_feeds,
            "failed_feeds_request": failure_counts.get("request_failed", 0),
            "failed_feeds_truncated": failure_counts.get("truncated", 0),
            "failed_feeds_decode": failure_counts.get("decode_error", 0),
            "failed_feeds_parse": failure_counts.get("parse_error", 0)
                                  + failure_counts.get("invalid_shape", 0),
            "failed_feeds_invalid_shape": failure_counts.get("invalid_shape", 0),
            "failed_directories": 0,
            "failure_counts": failure_counts,
            "elapsed_sec": round(time.monotonic() - started, 3)}


def collect_all(base_dir=".", groups=("web", "miao"), workers=2,
                failure_threshold=3, failure_cooldown=60.0, feed_workers=None):
    """Collect independent public-feed channels with bounded parallelism and shared host limits."""
    groups = tuple(groups)
    limiter = HostRateLimiter(1.0)
    breaker = HostCircuitBreaker(failure_threshold, failure_cooldown)
    started = time.monotonic()
    results = {}
    collect_kwargs = dict(
        limiter=limiter, breaker=breaker,
        failure_threshold=failure_threshold,
        failure_cooldown=failure_cooldown,
    )
    if feed_workers is not None:
        collect_kwargs["feed_workers"] = feed_workers
    with ThreadPoolExecutor(max_workers=max(1, min(int(workers), len(groups) or 1))) as pool:
        futures = {
            pool.submit(collect, group, base_dir, **collect_kwargs): group
            for group in groups
        }
        for future, group in futures.items():
            try:
                item = future.result()
                if not isinstance(item, dict):
                    item = {"group": group, "ok": False, "cached": False,
                            "list_refreshed": False, "error_code": "INVALID_COLLECT_RESULT"}
                results[group] = item
            except Exception as exc:
                # Keep structured per-channel failure data; never include the
                # exception text (it may contain a dynamic URL).
                results[group] = {
                    "group": group, "ok": False, "cached": False,
                    "list_refreshed": False,
                    "directory_ok": False if group == "miao" else True,
                    "directory_outcome": "exception",
                    "requests": 0, "records": 0, "feeds": 0,
                    "ok_feeds": 0, "empty_feeds": 0, "failed_feeds": 0,
                    "failed_feeds_request": 0, "failed_feeds_truncated": 0,
                    "failed_feeds_decode": 0, "failed_feeds_parse": 0,
                    "failed_directories": 1 if group == "miao" else 0,
                    "failure_counts": {},
                    "error_code": type(exc).__name__.upper(),
                }
    failed_groups = sorted(
        str(group) for group, item in results.items() if not item.get("ok", True)
    )

    def total(key):
        return sum(int(item.get(key) or 0) for item in results.values())

    return {
        "ok": not failed_groups,
        "failed_groups": failed_groups,
        "groups": results,
        "requests": total("requests"),
        "records": total("records"),
        "cached_groups": 0,
        "refreshed_groups": sum(1 for item in results.values()
                                if item.get("list_refreshed")),
        "feeds": total("feeds"),
        "ok_feeds": total("ok_feeds"),
        "empty_feeds": total("empty_feeds"),
        "failed_feeds": total("failed_feeds"),
        "failed_feeds_request": total("failed_feeds_request"),
        "failed_feeds_truncated": total("failed_feeds_truncated"),
        "failed_feeds_decode": total("failed_feeds_decode"),
        "failed_feeds_parse": total("failed_feeds_parse"),
        "failed_directories": total("failed_directories"),
        "elapsed_sec": round(time.monotonic() - started, 3),
    }


def collect_all_sharded(base_dir=".", groups=("web", "miao"), workers=2,
                        shard_count=6, max_total_concurrency=12,
                        failure_threshold=3, failure_cooldown=60.0,
                        feed_workers=None):
    """Refresh dynamic directories once, spread feeds across bounded shards,
    relay only sanitized audit summaries, and merge deterministically.

    The shared semaphore caps active feed fetches (including coordination
    headroom) at <= max_total_concurrency; shared HostRateLimiter and
    HostCircuitBreaker enforce per-host rate limiting/fail-open deferral.
    """
    groups = tuple(groups)
    shard_count = max(1, int(shard_count))
    limit = max(1, min(int(max_total_concurrency), 12))
    # Keep one slot of coordinator headroom when running multiple shards.
    gate_limit = max(1, limit - 1) if shard_count > 1 else limit
    gate = ConcurrencyGate(gate_limit)
    limiter = HostRateLimiter(1.0)
    breaker = HostCircuitBreaker(failure_threshold, failure_cooldown)
    started = time.monotonic()
    cache_dir = Path(base_dir) / "cache" / "web"
    cache_dir.mkdir(parents=True, exist_ok=True)
    shard_dir = cache_dir / "shards"
    if shard_dir.exists():
        import shutil
        shutil.rmtree(shard_dir, ignore_errors=True)
    shard_dir.mkdir(parents=True, exist_ok=True)
    results: dict[str, dict] = {}
    relay_by_group: dict[str, list[dict]] = {}
    failures: list[str] = []
    directory_requests = 0
    links_by_group: dict[str, dict] = {}

    if "miao" in groups:
        directory_client = HttpClient(
            timeout=9, max_retries=0, min_interval=1, max_bytes=22_000_000,
            limiter=limiter, circuit_breaker=breaker,
            failure_threshold=failure_threshold, failure_cooldown=failure_cooldown,
        )
        with gate:
            directory = _miao_directory(directory_client)
        directory_requests = int(getattr(directory_client, "request_count", 0))
        if directory.get("ok"):
            links_by_group["miao"] = directory["links"]
        else:
            results["miao"] = {
                "group": "miao", "ok": False, "cached": False, "list_refreshed": False,
                "directory_ok": False,
                "directory_outcome": directory.get("outcome") or "directory_failed",
                "directory_status": directory.get("status"),
                "directory_error_type": directory.get("error_type") or "",
                "requests": directory_requests,
                "feeds": 0, "records": 0, "ok_feeds": 0, "empty_feeds": 0,
                "failed_feeds": 0, "excluded_feeds": 0, "attempted_feeds": 0,
                "failed_feeds_request": 0, "failed_feeds_truncated": 0,
                "failed_feeds_decode": 0, "failed_feeds_parse": 0,
                "failed_feeds_invalid_shape": 0, "failed_directories": 1,
                "failure_counts": {"directory_" + str(directory.get("outcome") or "failed"): 1},
                "elapsed_sec": round(time.monotonic() - started, 3),
                "shards": 0, "shard_count": shard_count,
            }
            failures.append("miao")
    if "web" in groups:
        links_by_group["web"] = dict.fromkeys(FEEDS, "")

    tasks = []
    for group, links in links_by_group.items():
        chunks = deterministic_partition(list(links.items()), shard_count)
        for index, chunk in enumerate(chunks, 1):
            shard_id = f"{group}-shard-{index:02d}"
            tasks.append((
                group, shard_id, chunk,
                (shard_dir / f"{group}-{index:02d}-feeds.json",
                 shard_dir / f"{group}-{index:02d}-records.json"),
            ))
    shard_errors: dict[str, list[str]] = {}
    shard_stats: dict[str, list[dict]] = {group: [] for group in links_by_group}
    if tasks:
        pool_workers = max(1, min(len(tasks), gate_limit))
        with ThreadPoolExecutor(max_workers=pool_workers) as pool:
            futures = []
            for group, shard_id, chunk, paths in tasks:
                kwargs = dict(
                    limiter=limiter, breaker=breaker,
                    failure_threshold=failure_threshold,
                    failure_cooldown=failure_cooldown,
                    slots=gate, _links=dict(chunk), _paths=paths, shard_id=shard_id,
                )
                if feed_workers is not None:
                    kwargs["feed_workers"] = feed_workers
                futures.append((group, shard_id, pool.submit(collect, group, base_dir, **kwargs)))
            for group, shard_id, future in futures:
                try:
                    item = future.result()
                    if not isinstance(item, dict):
                        raise ValueError("INVALID_COLLECT_RESULT")
                    shard_stats[group].append(item)
                except Exception as exc:
                    shard_errors.setdefault(group, []).append(
                        f"{shard_id}:{type(exc).__name__.upper()}"
                    )

    for group, links in links_by_group.items():
        expected_urls = list(links.keys())
        if shard_errors.get(group):
            failures.append(group)
            results[group] = {
                "group": group, "ok": False, "cached": False, "list_refreshed": True,
                "directory_ok": True, "requests": sum(int(s.get("requests") or 0) for s in shard_stats[group]),
                "feeds": 0, "records": 0, "ok_feeds": 0, "empty_feeds": 0,
                "failed_feeds": 0, "excluded_feeds": 0, "attempted_feeds": 0,
                "failed_feeds_request": 0, "failed_feeds_truncated": 0,
                "failed_feeds_decode": 0, "failed_feeds_parse": 0,
                "failed_feeds_invalid_shape": 0, "failed_directories": 0,
                "failure_counts": {}, "elapsed_sec": round(time.monotonic() - started, 3),
                "shards": len(shard_stats[group]), "shard_count": shard_count,
                "shard_errors": list(shard_errors[group]),
            }
            continue
        chunks = deterministic_partition(expected_urls, shard_count)
        audited_shards: list[list[dict]] = []
        merged_records: list[dict] = []
        relay_rows: list[dict] = []
        failure_counts: dict[str, int] = {}
        index = 0
        for chunk in chunks:
            index += 1
            feeds_file = shard_dir / f"{group}-{index:02d}-feeds.json"
            records_file = shard_dir / f"{group}-{index:02d}-records.json"
            rows = json.loads(feeds_file.read_text("utf-8")) if feeds_file.is_file() else []
            recs = json.loads(records_file.read_text("utf-8")) if records_file.is_file() else []
            audited_shards.append(rows)
            merged_records.extend(recs)
            for row in rows:
                if row.get("outcome") in _FEED_FAILURE_OUTCOMES:
                    outcome = row["outcome"]
                    failure_counts[outcome] = failure_counts.get(outcome, 0) + 1
            relay_rows.append(relay_payload(f"{group}-shard-{index:02d}", rows, len(recs)))
        merged_audit = merge_shard_audits(
            audited_shards, [redact_url(url) for url in expected_urls]
        )
        _atomic_write_json(cache_dir / f"{group}-feeds.json", merged_audit)
        _atomic_write_json(cache_dir / f"{group}-records.json", merged_records)
        # Only sanitized relay documents are retained for observability; raw
        # shard record copies are removed after the deterministic merge.
        _atomic_write_json(
            cache_dir / f"{group}-shards.json",
            {"schema_version": 1, "kind": "legado-feed-shard-relays", "shards": relay_rows},
        )
        for chunk_index in range(1, len(chunks) + 1):
            for stem in ("feeds", "records"):
                try:
                    (shard_dir / f"{group}-{chunk_index:02d}-{stem}.json").unlink()
                except FileNotFoundError:
                    pass
        ok_feeds = sum(1 for item in merged_audit if item.get("outcome") in _FEED_OK_OUTCOMES)
        empty_feeds = sum(1 for item in merged_audit if item.get("outcome") == "empty")
        failed_feeds = sum(1 for item in merged_audit if item.get("outcome") in _FEED_FAILURE_OUTCOMES)
        excluded_feeds = sum(1 for item in merged_audit if item.get("outcome") == "excluded")
        attempted_feeds = len(merged_audit) - excluded_feeds
        channel_ok = bool(directory.get("ok")) if group == "miao" else True
        channel_ok = bool(channel_ok and (attempted_feeds == 0 or ok_feeds > 0))
        if not channel_ok:
            failures.append(group)
        results[group] = {
            "group": group, "ok": channel_ok, "cached": False,
            "list_refreshed": True, "directory_ok": True,
            "directory_outcome": "ok",
            "requests": sum(int(s.get("requests") or 0) for s in shard_stats[group])
                        + (directory_requests if group == "miao" else 0),
            "feeds": len(merged_audit), "records": len(merged_records),
            "ok_feeds": ok_feeds, "empty_feeds": empty_feeds,
            "failed_feeds": failed_feeds, "excluded_feeds": excluded_feeds,
            "attempted_feeds": attempted_feeds,
            "failed_feeds_request": failure_counts.get("request_failed", 0),
            "failed_feeds_truncated": failure_counts.get("truncated", 0),
            "failed_feeds_decode": failure_counts.get("decode_error", 0),
            "failed_feeds_parse": failure_counts.get("parse_error", 0)
                                  + failure_counts.get("invalid_shape", 0),
            "failed_feeds_invalid_shape": failure_counts.get("invalid_shape", 0),
            "failed_directories": 0,
            "failure_counts": failure_counts,
            "shards": len(chunks), "shard_count": shard_count,
            "elapsed_sec": round(time.monotonic() - started, 3),
        }
    try:
        shard_dir.rmdir()
    except OSError:
        pass

    def total(key):
        return sum(int(item.get(key) or 0) for item in results.values())

    failed_groups = sorted(set(failures) | {
        str(group) for group, item in results.items() if not item.get("ok", True)
    })
    return {
        "ok": not failed_groups,
        "failed_groups": failed_groups,
        "groups": results,
        "requests": total("requests"),
        "records": total("records"),
        "cached_groups": 0,
        "refreshed_groups": sum(1 for item in results.values() if item.get("list_refreshed")),
        "feeds": total("feeds"),
        "ok_feeds": total("ok_feeds"),
        "empty_feeds": total("empty_feeds"),
        "failed_feeds": total("failed_feeds"),
        "failed_feeds_request": total("failed_feeds_request"),
        "failed_feeds_truncated": total("failed_feeds_truncated"),
        "failed_feeds_decode": total("failed_feeds_decode"),
        "failed_feeds_parse": total("failed_feeds_parse"),
        "failed_directories": total("failed_directories"),
        "elapsed_sec": round(time.monotonic() - started, 3),
        "shard_count": shard_count,
        "max_total_concurrency": limit,
        "concurrency_peak": gate.snapshot()["peak"],
    }


def verify_new(reuse=False, base_dir=".", cache_max_age_hours=DEFAULT_CACHE_MAX_AGE_HOURS,
               workers=16, limiter=None, breaker=None, failure_threshold=3,
               failure_cooldown=60.0, shard_count=1,
               sampling_mode="legacy_early_late", sampling_seed="20261224"):
    import collections
    from legado_audit.publication import endpoints
    root = Path(base_dir)
    cache_dir = root / "cache" / "web"
    current = json.loads((root / "dist/legado-free-text-sources.meta.json").read_bytes())["items"]
    known = {key for m in current for key in endpoints(m) | {site_key(m["bookSourceUrl"])}}
    recs, feeds = [], []
    for prefix in ("miao-", "web-"):
        loaded_feeds = json.loads((cache_dir / (prefix + "feeds.json")).read_bytes())
        loaded_records = json.loads((cache_dir / (prefix + "records.json")).read_bytes())
        feeds.extend(sanitize_feed(item) for item in loaded_feeds)
        for item in loaded_records:
            if not isinstance(item, dict):
                continue
            record = dict(item)
            loc = sanitize_source_metadata({
                "file": item.get("file"), "source_url": item.get("source_url"),
            })
            record["file"] = loc["file"]
            record["source_url"] = loc["source_url"]
            recs.append(record)
    blocked = set((root / "tools/excluded_sites.txt").read_text("utf8").split())
    for r in recs:
        s = r["source"]
        if flagged(s.get("bookSourceName")) or flagged(s.get("bookSourceGroup")):
            blocked.add(site_key(s.get("bookSourceUrl", "")))
    eligible = []
    for r in recs:
        s = r["source"]
        u = str(s.get("bookSourceUrl") or "")
        if not re.match(r"^https?://[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}(?:/|#|$)", u):
            continue
        if site_key(u) in known | blocked | {"sudugu.org"}:
            continue
        text = " ".join(str(s.get(k) or "") for k in ("bookSourceName", "bookSourceGroup", "bookSourceComment", "exploreUrl"))
        if SKIP.search(text) or flagged(text) or s.get("bookSourceType", 0) != 0:
            continue
        if s.get("loginUrl") or s.get("jsLib") or s.get("loginUi"):
            continue
        if UNSAFE.search(json.dumps(s, ensure_ascii=False)) or any(
                (s.get(k) or {}).get("webJs") for k in ("ruleContent", "ruleSearch") if isinstance(s.get(k), dict)):
            continue
        eligible.append(r)
    analysis = analyze_candidates(eligible)
    jobs = [d["pending"] for d in analysis["sites"].values() if d["pending"]]
    print("raw, screened, pending rules, sites", len(recs), len(eligible), len(analysis["pending"]), len(jobs), flush=True)
    config = VerifyConfig(
        timeout=5, max_retries=0, host_min_interval=0.7,
        failure_threshold=failure_threshold, failure_cooldown=failure_cooldown,
        sampling_mode=sampling_mode, sampling_seed=sampling_seed,
    )
    shared_limiter = limiter if limiter is not None else HostRateLimiter(0.7)
    shared_breaker = breaker if breaker is not None else HostCircuitBreaker(
        failure_threshold, failure_cooldown
    )
    client = HttpClient(
        timeout=5, max_retries=0, min_interval=0.7,
        limiter=shared_limiter, circuit_breaker=shared_breaker,
        failure_threshold=failure_threshold, failure_cooldown=failure_cooldown,
    )
    requests_before = getattr(client, "request_count", 0)
    web_config_sig = json_digest({
        "channel": "web", "cache_schema": CACHE_SCHEMA_VERSION, "verifier_schema": 3,
        "timeout": 5, "max_retries": 0, "host_min_interval": 0.7,
        "failure_threshold": failure_threshold, "failure_cooldown": failure_cooldown,
        "sampling_mode": sampling_mode, "sampling_seed": sampling_seed,
    })
    max_age_seconds = max(0.0, float(cache_max_age_hours) * 3600.0)
    source_by_id = {
        r["candidate_id"]: r["source"] for r in recs
        if isinstance(r, dict) and isinstance(r.get("source"), dict)
    }
    audit = analysis["audit"]
    saved = cache_dir / "attempts.jsonl"
    finished = set()
    existing_attempt_lines = []
    if saved.exists() and reuse:
        now_epoch = time.time()
        for line in saved.read_text("utf8").splitlines():
            try:
                rows = json.loads(line)
            except Exception:
                continue
            if not isinstance(rows, dict):
                continue
            clean_rows = {}
            for cid, cached in rows.items():
                if not isinstance(cached, dict):
                    continue
                clean_cached = sanitize_cached_result(cached)
                if not clean_cached:
                    continue
                clean_rows[cid] = clean_cached
                if cid not in audit:
                    continue
                if clean_cached.get("site_key") != audit[cid]["site_key"]:
                    continue
                src = source_by_id.get(cid)
                if not isinstance(src, dict):
                    continue
                if not cache_entry_fresh(
                    clean_cached, rule_sha256=rule_digest(src), config_sha256=web_config_sig,
                    max_age_seconds=max_age_seconds, now_epoch=now_epoch,
                ):
                    continue
                for field in (
                    "status", "category", "reason_code", "reason", "access_path",
                    "steps", "evidence", "started_at", "elapsed_sec", "http_stats",
                ):
                    if field in clean_cached:
                        audit[cid][field] = clean_cached[field]
                audit[cid]["cache_reused"] = True
                finished.add(cid)
            if clean_rows:
                existing_attempt_lines.append(
                    json.dumps(clean_rows, ensure_ascii=False)
                )
    log_lock = threading.Lock()
    attempted = [0]

    def cache_row(entry, source):
        row = sanitize_cached_result(dict(
            entry,
            rule_sha256=rule_digest(source),
            _verify_config_sha256=web_config_sig,
            verified_at_epoch=time.time(),
            site_key=entry.get("site_key"),
        ))
        row["cache_reused"] = False
        return row

    def run(group):
        for r in group:
            key = r["candidate_id"]
            if key in finished:
                if audit[key]["status"] == "passed":
                    break
                continue
            try:
                with log_lock:
                    attempted[0] += 1
                result = Verifier(config, client).verify(r["source"], key)
            except Exception as exc:
                if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
                    result = dict(status="failed", category="network",
                                  reason_code="network",
                                  reason="transient network failure")
                else:
                    result = dict(status="failed", category="other",
                                  reason_code=type(exc).__name__)
            entry = audit[key]
            for field in ("status", "category", "reason_code", "reason", "access_path", "evidence",
                          "started_at", "elapsed_sec", "http_stats"):
                if field in result:
                    entry[field] = result[field]
            # Transient network/breaker failures are retried next run, not
            # persisted into the cross-run rule-level attempt cache.
            if not is_transient_failure(entry):
                row = {key: cache_row(entry, r["source"])}
                with log_lock:
                    print(json.dumps(row, ensure_ascii=False), file=log, flush=True)
            if result["status"] == "passed":
                break
        return {r["candidate_id"]: audit[r["candidate_id"]] for r in group}

    from concurrent.futures import as_completed
    shard_count = max(1, int(shard_count))
    if shard_count > 1 and len(jobs) > 1:
        shard_groups = deterministic_site_shards(jobs, shard_count)
    else:
        shard_groups = [[job] for job in jobs]

    def run_shard(shard_jobs):
        for job in shard_jobs:
            run(job)

    max_pool = max(1, int(workers)) if shard_count <= 1 else max(1, min(len(shard_groups), shard_count))
    with ThreadPoolExecutor(max_workers=max_pool) as pool, saved.open(
        "w", encoding="utf8"
    ) as log:
        # Rewrite previously loaded rows sanitized (also drops any legacy
        # unsanitized row) before appending this run's new attempts.
        for line in existing_attempt_lines:
            log.write(line + "\n")
        if existing_attempt_lines:
            log.flush()
        futures = [
            pool.submit(run_shard, shard) for shard in shard_groups
            if any(not all(r["candidate_id"] in finished for r in g) for g in shard)
        ]
        for future in as_completed(futures):
            future.result()
    consolidate_attempt_cache(
        saved, candidate_ids=set(audit),
        max_age_seconds=max_age_seconds if max_age_seconds > 0 else None,
    )
    picked = select_best_per_site(audit, analysis["sources_by_id"], {})
    rows = list(zip(picked["export"], picked["export_meta"]))
    rows = [(s, m) for s, m in rows if not endpoints(m) & (known | blocked)]
    kept, _ = select(rows, audit.values())
    reused_total = sum(
        1 for r in analysis["pending"] if audit[r["candidate_id"]].get("cache_reused")
    )
    stats = dict(raw=len(recs), filtered=len(eligible), sites=len(jobs),
                 # Unverified entries are alternatives skipped after a working result on the same site.
                 status=dict(collections.Counter(audit[r["candidate_id"]]["status"] for r in analysis["pending"])),
                 retained=len(kept), cache_reused=reused_total,
                 verified_this_run=attempted[0],
                 requests=getattr(client, "request_count", 0) - requests_before)
    print(stats)
    (cache_dir / "review.json").write_text(
        json.dumps(dict(rows=kept, feeds=feeds, statistics=stats), ensure_ascii=False),
        encoding="utf8",
    )
    return {"statistics": stats, "rows": kept, "feeds": feeds}


def merge(approved):
    """Merge explicitly reviewed candidate IDs, and never replace a prior site."""
    from prepare_release import EXPORT, META, REPORT, write, sites
    from legado_audit.publication import endpoints, excluded
    from legado_audit.genre_filter import apply_filter, meta_with_filter_notes
    review = json.loads((CACHE/"review.json").read_bytes())
    manifest = json.loads(META.read_bytes())
    data = json.loads(EXPORT.read_bytes())
    safe_feeds = [sanitize_feed(item) for item in (review.get("feeds") or [])]
    manifest["items"] = [
        sanitize_source_metadata(item) for item in (manifest.get("items") or [])
    ]
    evidence = Path("reports/verified_sources.json")
    checked = json.loads(evidence.read_bytes())
    if checked["sha256"] != hashlib.sha256(EXPORT.read_bytes()).hexdigest():
        raise ValueError("old export checksum mismatch")
    seen = {key for m in manifest["items"] for key in endpoints(m) | {site_key(m["bookSourceUrl"])}}
    added = []
    for source, meta in review["rows"]:
        meta = sanitize_source_metadata(meta)
        cid = meta["candidate_id"]
        if cid not in approved:
            continue
        keys = endpoints(meta) | {site_key(source["bookSourceUrl"])}
        blocked = set(Path("tools/excluded_sites.txt").read_text("utf8").splitlines())
        filtered = apply_filter(source, meta)
        if filtered["action"] == "drop":
            raise ValueError("conflict: female/genre filter: " + cid)
        source = filtered["source"]
        meta = meta_with_filter_notes(meta, filtered)
        if (seen | blocked) & keys or excluded(source, meta) or len(endpoints(meta)) != 1:
            raise ValueError("conflict: " + cid)
        seen.update(keys)
        data.append(source)
        added.append(cid)
        manifest["items"].append({k: v for k, v in meta.items()
                                  if k not in ("duplicate_sources", "alternatives")})
        checked["results"].append(dict(candidate_id=cid, status="passed",
                                       access_path=meta["evidence"]["access_path"]))
    if set(added) != set(approved):
        raise ValueError("missing evidence for requested ID")
    manifest.update(count=len(data), generated_at=datetime.now(timezone.utc).isoformat())
    write(EXPORT, data)
    write(META, manifest)
    checked["sha256"] = hashlib.sha256(EXPORT.read_bytes()).hexdigest()
    write(evidence, checked)
    Path("SITES.md").write_text(sites(manifest["items"]), encoding="utf8", newline="\n")
    write(Path("reports/public_feeds.json"), dict(feeds=safe_feeds,
          statistics=review["statistics"], added=added, published_count=len(data),
          generated_at=manifest["generated_at"]))
    report = redact_text_urls(
        REPORT.read_text("utf8").split("## 站外增量")[0].rstrip()
    )
    report += (f"\n\n## 站外增量\n\n[公开合集记录](public_feeds.json) 本轮新增 {len(added)} 条，"
               f"合并后共 {len(data)} 条。见 [最新网站清单](../SITES.md)。\n")
    REPORT.write_text(report, encoding="utf8", newline="\n")

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reuse-cache", action="store_true",
                        help="reuse recent rule-level pre-screen attempts; lists are still refreshed")
    parser.add_argument("--cache-max-age-hours", type=float,
                        default=DEFAULT_CACHE_MAX_AGE_HOURS)
    parser.add_argument("--channel-workers", type=int, default=2)
    parser.add_argument("--feed-workers", type=int, default=None,
                        help="bounded concurrent feeds per channel (default 4 for production client)")
    parser.add_argument("--failure-threshold", type=int, default=3)
    parser.add_argument("--failure-cooldown", type=float, default=60.0)
    parser.add_argument("--merge", nargs="+", metavar="REVIEWED_ID")
    args = parser.parse_args()
    if args.merge:
        merge(args.merge)
    else:
        # Lists and the dynamic miao directory are fetched every run; only
        # rule-level verification attempts may be reused across runs.
        collect_all(
            Path("."), workers=args.channel_workers,
            failure_threshold=args.failure_threshold,
            failure_cooldown=args.failure_cooldown,
            feed_workers=args.feed_workers,
        )
        verify_new(
            reuse=args.reuse_cache,
            cache_max_age_hours=args.cache_max_age_hours,
            failure_threshold=args.failure_threshold,
            failure_cooldown=args.failure_cooldown,
        )
