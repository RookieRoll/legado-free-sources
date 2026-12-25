"""Collect anonymous public reading lists. No credentials or imported scripts."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import gzip
import io
import json
import math
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from legado_audit.cache import (
    CACHE_SCHEMA_VERSION, DEFAULT_CACHE_MAX_AGE_HOURS, cache_entry_fresh,
    json_digest, rule_digest, sanitize_cached_result,
)
from legado_audit.pipeline import analyze_candidates, select_best_per_site
from legado_audit.publication import flagged, select
from legado_audit.sites import site_key
from legado_audit.verifier import (
    HostCircuitBreaker, HostRateLimiter, HttpClient, Verifier, VerifyConfig,
)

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
FEED_CACHE_SCHEMA_VERSION = 2
FEED_CONFIG_VERSION = "web_sources.collect/v2"
MIAO_INDEX_URL = "https://yuedu.miaogongzi.net/gx.html"
UNSAFE = re.compile(r"(?i)@js:|<js>|javascript:|bearer |authorization|access_token|api[_-]?key|cookie[\x22']?\s*:|<script|\b(?:eval|java|fetch)\s*[.(]")
SKIP = re.compile(r"(?i)漫画|有声|影视|广播剧|听书|视频|音乐|付费|试看|试读|音频|短剧|图源|图片|写真|\bVIP\b|福利|黄[色网]|H漫|禁书|黄站|色文|H书|小黄|黄网|肉屋|禁忌|乱伦|情色|成人|无码|番号")


def miao_links(client):
    import html
    url = MIAO_INDEX_URL
    response = client.fetch(url)
    pattern = r"""<h1[^>]*>([^<]+)</h1>|href=["']yuedu://booksource/importonline\?src=([^"']+)"""
    links = {}
    title = ""
    for heading, target in re.findall(pattern, response.text, re.I):
        if heading:
            title = html.unescape(heading.strip())
        elif target.startswith("https://"):
            links[html.unescape(target)] = title
    if not links:
        raise ValueError("No book-source import links found")
    return links


def unpack(data):
    if data.startswith(bytes.fromhex("1f8b")):
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as reader:
            data = reader.read(25_000_001)
    if len(data) > 25_000_000:
        return []
    return json.loads(data.decode("utf-8-sig"))


def _parse_iso_epoch(value) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            return None
        return parsed.timestamp()
    except (TypeError, ValueError):
        return None


def feed_config_digest(group: str) -> str:
    """Digest feed URLs/parser config so config changes invalidate cached feeds."""
    if group == "web":
        source_config = list(FEEDS)
    elif group == "miao":
        source_config = {"index_url": MIAO_INDEX_URL, "parser": "importonline-links"}
    else:
        source_config = {"group": group}
    return json_digest({
        "schema_version": FEED_CACHE_SCHEMA_VERSION,
        "config_version": FEED_CONFIG_VERSION,
        "group": group,
        "source_config": source_config,
    })


def _feed_group_from_path(feeds_path: Path) -> str:
    match = re.fullmatch(r"(.+)-feeds\.json", Path(feeds_path).name)
    return match.group(1) if match else ""


def _feed_meta_path(cache_dir: Path, group: str) -> Path:
    return Path(cache_dir) / f"{group}-cache-meta.json"


def _atomic_write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf8")
    os.replace(tmp, path)


def write_feed_cache(cache_dir: Path, group: str, feeds: list, records: list,
                     *, written_at_epoch: float | None = None) -> None:
    cache_dir = Path(cache_dir)
    _atomic_write_json(cache_dir / f"{group}-feeds.json", feeds)
    _atomic_write_json(cache_dir / f"{group}-records.json", records)
    _atomic_write_json(_feed_meta_path(cache_dir, group), {
        "schema_version": FEED_CACHE_SCHEMA_VERSION,
        "group": group,
        "config_sha256": feed_config_digest(group),
        "written_at_epoch": time.time() if written_at_epoch is None else float(written_at_epoch),
    })


def _feed_content_valid(group: str, feeds: list, records: list) -> bool:
    feed_by_url = {}
    for item in feeds:
        if not isinstance(item, dict):
            return False
        url = item.get("url")
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            return False
        if url in feed_by_url:
            return False
        status = item.get("status")
        count = item.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            return False
        if status == "excluded":
            if count != 0:
                return False
        elif status is None or _parse_iso_epoch(item.get("retrieved_at")) is None:
            return False
        feed_by_url[url] = item
    if group == "web":
        if set(feed_by_url) != set(FEEDS):
            return False
        if any(item.get("status") != 200 for item in feed_by_url.values()):
            return False
    elif not feed_by_url:
        return False
    else:
        fetched = [item for item in feed_by_url.values() if item.get("status") != "excluded"]
        if any(item.get("status") != 200 for item in fetched):
            return False

    record_counts = Counter()
    seen_ids = set()
    for rec in records:
        if not isinstance(rec, dict) or not isinstance(rec.get("source"), dict):
            return False
        url = rec.get("source_url")
        idx = rec.get("raw_index")
        cid = rec.get("candidate_id")
        feed = feed_by_url.get(url) if isinstance(url, str) else None
        if not feed or feed.get("status") != 200:
            return False
        if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0:
            return False
        expected_id = "web_" + hashlib.sha256(f"{url}:{idx}".encode()).hexdigest()[:16]
        if cid != expected_id or cid in seen_ids:
            return False
        seen_ids.add(cid)
        parsed = urlsplit(url)
        if rec.get("repo") != parsed.hostname or rec.get("file") != parsed.path:
            return False
        if _parse_iso_epoch(rec.get("retrieved_at")) is None:
            return False
        record_counts[url] += 1
    for url, feed in feed_by_url.items():
        expected_count = feed.get("count") if feed.get("status") == 200 else 0
        if record_counts.get(url, 0) != expected_count:
            return False
    return True


def _feed_cache_fresh(feeds_path: Path, records_path: Path, max_age_hours: float,
                      *, group: str | None = None,
                      now_epoch: float | None = None) -> bool:
    if max_age_hours <= 0 or not feeds_path.is_file() or not records_path.is_file():
        return False
    group = group or _feed_group_from_path(feeds_path)
    meta_path = _feed_meta_path(feeds_path.parent, group)
    if not group or not meta_path.is_file():
        return False
    try:
        meta = json.loads(meta_path.read_text("utf8"))
        feeds = json.loads(feeds_path.read_text("utf8"))
        records = json.loads(records_path.read_text("utf8"))
    except Exception:
        return False
    if not isinstance(meta, dict) or not isinstance(feeds, list) or not isinstance(records, list):
        return False
    if meta.get("schema_version") != FEED_CACHE_SCHEMA_VERSION or meta.get("group") != group:
        return False
    if meta.get("config_sha256") != feed_config_digest(group):
        return False
    written = meta.get("written_at_epoch")
    if isinstance(written, bool) or not isinstance(written, (int, float)):
        return False
    if not math.isfinite(written):
        return False
    now = time.time() if now_epoch is None else float(now_epoch)
    if written > now + 300.0 or now - written > float(max_age_hours) * 3600.0:
        return False
    return _feed_content_valid(group, feeds, records)


def collect(group, base_dir=".", *, max_age_hours=0.0, client=None, limiter=None,
            breaker=None, failure_threshold=3, failure_cooldown=60.0):
    cache_dir = Path(base_dir) / "cache" / "web"
    cache_dir.mkdir(exist_ok=True, parents=True)
    feeds_path = cache_dir / f"{group}-feeds.json"
    records_path = cache_dir / f"{group}-records.json"
    started = time.monotonic()
    if _feed_cache_fresh(feeds_path, records_path, max_age_hours):
        feeds = json.loads(feeds_path.read_text("utf8"))
        records = json.loads(records_path.read_text("utf8"))
        return {"group": group, "cached": True, "requests": 0, "feeds": len(feeds),
                "records": len(records), "ok_feeds": sum(
                    1 for item in feeds if isinstance(item, dict) and item.get("status") == 200),
                "elapsed_sec": round(time.monotonic() - started, 3)}
    if client is None:
        client = HttpClient(timeout=9, max_retries=0, min_interval=1, max_bytes=22_000_000,
                            limiter=limiter, circuit_breaker=breaker,
                            failure_threshold=failure_threshold,
                            failure_cooldown=failure_cooldown)
    requests_before = getattr(client, "request_count", 0)
    records, audit = [], []
    links = miao_links(client) if group == "miao" else dict.fromkeys(FEEDS, "")
    for url, heading in links.items():
        if "漫画" in heading or flagged(heading):
            audit.append(dict(url=url, title=heading, status="excluded", count=0))
            continue
        res = client.fetch(url)
        try:
            rows = unpack(res.body) if res.ok and not res.truncated else []
        except (UnicodeError, ValueError, OSError, EOFError):
            rows = []
        if not isinstance(rows, list):
            rows = []
        accepted = [source for source in rows if isinstance(source, dict)]
        ts = datetime.now(timezone.utc).isoformat()
        audit.append(dict(url=url, title=heading, status=res.status, count=len(accepted), retrieved_at=ts,
                          truncated=res.truncated, size=len(res.body)))
        print(url, res.status, len(accepted), flush=True)
        for idx, source in enumerate(rows):
            if not isinstance(source, dict):
                continue
            cid = "web_" + hashlib.sha256(f"{url}:{idx}".encode()).hexdigest()[:16]
            records.append(dict(candidate_id=cid, source=source, repo=urlsplit(url).hostname,
                                source_url=url, file=urlsplit(url).path, raw_index=idx,
                                retrieved_at=ts, dedup_new=True))
    write_feed_cache(cache_dir, group, audit, records)
    return {"group": group, "cached": False,
            "requests": getattr(client, "request_count", 0) - requests_before,
            "feeds": len(audit), "records": len(records),
            "ok_feeds": sum(1 for item in audit if item.get("status") == 200),
            "elapsed_sec": round(time.monotonic() - started, 3)}


def collect_all(base_dir=".", groups=("web", "miao"), workers=2, max_age_hours=0.0,
                failure_threshold=3, failure_cooldown=60.0):
    """Collect independent public-feed channels with bounded parallelism and shared host limits."""
    groups = tuple(groups)
    limiter = HostRateLimiter(1.0)
    breaker = HostCircuitBreaker(failure_threshold, failure_cooldown)
    started = time.monotonic()
    results = {}
    errors = []
    with ThreadPoolExecutor(max_workers=max(1, min(int(workers), len(groups) or 1))) as pool:
        futures = {
            pool.submit(collect, group, base_dir, max_age_hours=max_age_hours,
                        limiter=limiter, breaker=breaker,
                        failure_threshold=failure_threshold,
                        failure_cooldown=failure_cooldown): group
            for group in groups
        }
        for future, group in futures.items():
            try:
                results[group] = future.result()
            except Exception as exc:
                errors.append((group, exc))
    if errors:
        raise errors[0][1]
    return {
        "groups": results,
        "requests": sum(int(item.get("requests") or 0) for item in results.values()),
        "records": sum(int(item.get("records") or 0) for item in results.values()),
        "cached_groups": sum(1 for item in results.values() if item.get("cached")),
        "elapsed_sec": round(time.monotonic() - started, 3),
    }


def verify_new(reuse=False, base_dir=".", cache_max_age_hours=DEFAULT_CACHE_MAX_AGE_HOURS,
               workers=16, limiter=None, breaker=None, failure_threshold=3,
               failure_cooldown=60.0):
    import collections
    from legado_audit.publication import endpoints
    root = Path(base_dir)
    cache_dir = root / "cache" / "web"
    current = json.loads((root / "dist/legado-free-text-sources.meta.json").read_bytes())["items"]
    known = {key for m in current for key in endpoints(m) | {site_key(m["bookSourceUrl"])}}
    recs, feeds = [], []
    for prefix in ("miao-", "web-"):
        feeds.extend(json.loads((cache_dir / (prefix + "feeds.json")).read_bytes()))
        recs.extend(json.loads((cache_dir / (prefix + "records.json")).read_bytes()))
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
    })
    max_age_seconds = max(0.0, float(cache_max_age_hours) * 3600.0)
    source_by_id = {
        r["candidate_id"]: r["source"] for r in recs
        if isinstance(r, dict) and isinstance(r.get("source"), dict)
    }
    audit = analysis["audit"]
    saved = cache_dir / "attempts.jsonl"
    finished = set()
    if saved.exists() and reuse:
        now_epoch = time.time()
        for line in saved.read_text("utf8").splitlines():
            try:
                rows = json.loads(line)
            except Exception:
                continue
            if not isinstance(rows, dict):
                continue
            for cid, cached in rows.items():
                if cid not in audit or not isinstance(cached, dict):
                    continue
                if cached.get("site_key") != audit[cid]["site_key"]:
                    continue
                src = source_by_id.get(cid)
                if not isinstance(src, dict):
                    continue
                if not cache_entry_fresh(
                    cached, rule_sha256=rule_digest(src), config_sha256=web_config_sig,
                    max_age_seconds=max_age_seconds, now_epoch=now_epoch,
                ):
                    continue
                clean = sanitize_cached_result(cached)
                for field in (
                    "status", "category", "reason_code", "reason", "access_path",
                    "steps", "evidence", "started_at", "elapsed_sec", "http_stats",
                ):
                    if field in clean:
                        audit[cid][field] = clean[field]
                audit[cid]["cache_reused"] = True
                finished.add(cid)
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
                result = dict(status="failed", category="other",
                              reason_code=type(exc).__name__)
            entry = audit[key]
            for field in ("status", "reason_code", "access_path", "evidence",
                          "started_at", "elapsed_sec", "http_stats"):
                if field in result:
                    entry[field] = result[field]
            row = {key: cache_row(entry, r["source"])}
            with log_lock:
                print(json.dumps(row, ensure_ascii=False), file=log, flush=True)
            if result["status"] == "passed":
                break
        return {r["candidate_id"]: audit[r["candidate_id"]] for r in group}

    from concurrent.futures import as_completed
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool, saved.open(
        "a" if reuse else "w", encoding="utf8"
    ) as log:
        futures = [
            pool.submit(run, g) for g in jobs
            if not all(r["candidate_id"] in finished for r in g)
        ]
        for future in as_completed(futures):
            future.result()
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
    evidence = Path("reports/verified_sources.json")
    checked = json.loads(evidence.read_bytes())
    if checked["sha256"] != hashlib.sha256(EXPORT.read_bytes()).hexdigest():
        raise ValueError("old export checksum mismatch")
    seen = {key for m in manifest["items"] for key in endpoints(m) | {site_key(m["bookSourceUrl"])}}
    added = []
    for source, meta in review["rows"]:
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
    write(Path("reports/public_feeds.json"), dict(feeds=review["feeds"],
          statistics=review["statistics"], added=added, published_count=len(data),
          generated_at=manifest["generated_at"]))
    report = REPORT.read_text("utf8").split("## 站外增量")[0].rstrip()
    report += (f"\n\n## 站外增量\n\n[公开合集记录](public_feeds.json) 本轮新增 {len(added)} 条，"
               f"合并后共 {len(data)} 条。见 [最新网站清单](../SITES.md)。\n")
    REPORT.write_text(report, encoding="utf8", newline="\n")

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reuse-cache", action="store_true")
    parser.add_argument("--cache-max-age-hours", type=float,
                        default=DEFAULT_CACHE_MAX_AGE_HOURS)
    parser.add_argument("--channel-workers", type=int, default=2)
    parser.add_argument("--failure-threshold", type=int, default=3)
    parser.add_argument("--failure-cooldown", type=float, default=60.0)
    parser.add_argument("--merge", nargs="+", metavar="REVIEWED_ID")
    args = parser.parse_args()
    if args.merge:
        merge(args.merge)
    elif args.reuse_cache:
        verify_new(
            reuse=True,
            cache_max_age_hours=args.cache_max_age_hours,
            failure_threshold=args.failure_threshold,
            failure_cooldown=args.failure_cooldown,
        )
    else:
        collect_all(
            Path("."), workers=args.channel_workers,
            max_age_hours=0.0,
            failure_threshold=args.failure_threshold,
            failure_cooldown=args.failure_cooldown,
        )
        verify_new(
            reuse=False,
            cache_max_age_hours=0.0,
            failure_threshold=args.failure_threshold,
            failure_cooldown=args.failure_cooldown,
        )
