"""Candidate loading, filtering, site grouping, verification orchestration and export."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .cache import (
    CACHE_SCHEMA_VERSION, DEFAULT_CACHE_MAX_AGE_HOURS, EXCLUSION_FLAG_KEY,
    cache_entry_fresh, is_transient_failure, rule_digest,
    sanitize_cached_result, sanitize_source_metadata, source_digest,
)
from .rules import detect_js_unsupported
from .sites import (
    apply_alias_map, derive_aliases_from_redirects, normalize_host,
    site_key, split_url_list,
)
from .upstream import (
    RAW_UPSTREAM_FILES, file_mtime_iso, license_for_repo,
    load_upstream_manifest, priority_for_repo,
)
from .verifier import HttpClient, Verifier, VerifyConfig, pre_screen_source, utc_now
from legado_sharding import consolidate_verification_cache, deterministic_partition


NON_TEXT_KEYWORD_RE = re.compile(r"漫画|漫畫|听书|听書|有声书|有聲書|广播剧|廣播劇|音乐|音樂|歌曲")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _source_fingerprint(source: dict) -> str:
    return source_digest(source)


def _rule_fingerprint(source: dict) -> str:
    """Deterministic fingerprint of the rule-bearing part of a book source."""
    return rule_digest(source)


def _candidate_id(repo: str, file: str, index: int, source) -> str:
    if isinstance(source, dict):
        ident = f"{repo}|{file}|{index}|{source.get('bookSourceUrl','')}|{source.get('bookSourceName','')}"
    else:
        ident = f"{repo}|{file}|{index}|invalid"
    return "c_" + sha256_text(ident)[:16]


def load_raw_candidates(base_dir: str = ".", include_discovered: bool = True) -> dict:
    root = Path(base_dir)
    raw = []
    file_stats = []
    errors = []
    for spec in RAW_UPSTREAM_FILES:
        p = root / spec["cache"]
        if not p.exists():
            errors.append({"key": spec["key"], "error": "cache file missing", "path": spec["cache"]})
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            errors.append({"key": spec["key"], "error": f"json parse error: {e}", "path": spec["cache"]})
            continue
        items = data if isinstance(data, list) else []
        if not isinstance(data, list):
            errors.append({"key": spec["key"], "error": "not a JSON array", "path": spec["cache"]})
        retrieved = file_mtime_iso(str(p))
        for i, item in enumerate(items):
            raw.append({
                "candidate_id": _candidate_id(spec["repo"], spec["file"], i, item),
                "source": item,
                "raw_index": i,
                "repo": spec["repo"],
                "file": spec["file"],
                "source_url": spec["url"],
                "license": spec.get("license"),
                "retrieved_at": retrieved,
                "cache_path": spec["cache"],
                "dedup_new": False,
            })
        file_stats.append({
            "key": spec["key"], "repo": spec["repo"], "file": spec["file"],
            "url": spec["url"], "count": len(items), "status": "ok",
            "retrieved_at": retrieved, "cache_path": spec["cache"],
        })
    disc = root / "cache" / "discovery" / "extracted_sources.json"
    if include_discovered and disc.exists():
        try:
            d = json.loads(disc.read_text(encoding="utf-8"))
            for fspec in d.get("files", []):
                repo = fspec.get("repo", "unknown")
                fname = fspec.get("file", "extracted.json")
                items = fspec.get("sources") or []
                for i, item in enumerate(items):
                    raw.append({
                        "candidate_id": _candidate_id(repo, fname, i, item),
                        "source": item,
                        "raw_index": i,
                        "repo": repo,
                        "file": fname,
                        "source_url": fspec.get("url"),
                        "license": fspec.get("license"),
                        "retrieved_at": fspec.get("retrieved_at") or utc_now(),
                        "cache_path": "cache/discovery/extracted_sources.json",
                        "dedup_new": bool(fspec.get("dedup_new")),
                    })
                file_stats.append({
                    "key": f"discovered:{repo}:{fname}", "repo": repo, "file": fname,
                    "url": fspec.get("url"), "count": len(items), "status": "ok",
                    "retrieved_at": fspec.get("retrieved_at"), "cache_path": "cache/discovery/extracted_sources.json",
                })
        except Exception as e:
            errors.append({"key": "discovered_extracted", "error": f"parse error: {e}"})
    # Reverify reviewed public-feed and adapted sources in the next regular build.
    catalogue = root / "dist/legado-free-text-sources.json"
    metadata = catalogue.with_suffix(".meta.json")
    if include_discovered and catalogue.exists() and metadata.exists():
        entries = json.loads(metadata.read_bytes())["items"]
        for source, item in zip(json.loads(catalogue.read_bytes()), entries, strict=True):
            if item["candidate_id"].startswith(("web_", "retry_")):
                record = {key: item.get(key) for key in ("candidate_id", "repo", "file",
                           "source_url", "retrieved_at", "license")}
                raw.append(dict(record, source=source, raw_index=None, dedup_new=True))
    return {"raw": raw, "files": file_stats, "errors": errors}


def analyze_candidates(raw_records: list, upstream_manifest: dict | None = None) -> dict:
    manifest = upstream_manifest or {}
    audit = {}
    pending = []
    sources_by_id = {}
    sites = defaultdict(lambda: {"pending": [], "static": [], "all": []})
    pre_reasons = Counter()
    type_breakdown = Counter()
    dedup_of = {}
    dup_aliases = defaultdict(list)
    seen_rule = {}
    # Deterministic pre-verification dedup for newly collected sources; prior candidates stay canonical.
    for rec in raw_records:
        if rec.get("dedup_new"):
            continue
        src = rec.get("source")
        if isinstance(src, dict):
            fp = _rule_fingerprint(src)
            if fp and fp not in seen_rule:
                seen_rule[fp] = rec["candidate_id"]
    for rec in raw_records:
        if not rec.get("dedup_new"):
            continue
        src = rec.get("source")
        if not isinstance(src, dict):
            continue
        fp = _rule_fingerprint(src)
        if not fp:
            continue
        cid = rec["candidate_id"]
        if fp in seen_rule:
            rep = seen_rule[fp]
            dedup_of[cid] = rep
            dup_aliases[rep].append({
                "candidate_id": cid,
                "repo": rec.get("repo"), "file": rec.get("file"),
                "raw_index": rec.get("raw_index"), "source_url": rec.get("source_url"),
                "retrieved_at": rec.get("retrieved_at"), "license": rec.get("license"),
            })
        else:
            seen_rule[fp] = cid

    def base_entry(rec, source):
        obj = source if isinstance(source, dict) else {}
        sk = ""
        if isinstance(obj, dict):
            try:
                sk = site_key(str(obj.get("bookSourceUrl", "") or ""))
            except Exception:
                sk = ""
        loc = sanitize_source_metadata({
            "file": rec.get("file"), "source_url": rec.get("source_url"),
        })
        return {
            "candidate_id": rec["candidate_id"],
            "name": str(obj.get("bookSourceName", "") or "") if isinstance(obj, dict) else "",
            "bookSourceUrl": str(obj.get("bookSourceUrl", "") or "") if isinstance(obj, dict) else "",
            "site_key": sk,
            "repo": rec.get("repo"),
            "file": loc["file"],
            "source_url": loc["source_url"],
            "license": rec.get("license") or license_for_repo(manifest, rec.get("repo") or ""),
            "retrieved_at": rec.get("retrieved_at"),
            "raw_index": rec.get("raw_index"),
            "eligible": False,
            "status": "rejected",
            "category": "prefilter",
            "reason_code": "",
            "reason": "",
            "evidence": {},
            "steps": {},
            "started_at": None,
            "elapsed_sec": 0.0,
            "http_stats": {"requests": 0, "errors": 0},
        }

    for rec in raw_records:
        src = rec["source"]
        entry = base_entry(rec, src)
        cid = rec["candidate_id"]
        if not isinstance(src, dict):
            entry.update(status="rejected", category="prefilter", reason_code="invalid_source",
                         reason="candidate is not a JSON object")
            pre_reasons["invalid_source"] += 1
            audit[cid] = entry
            continue
        if cid in dedup_of:
            rep = dedup_of[cid]
            entry.update(status="duplicate", category="deduplicated", reason_code="duplicate_rule",
                         reason=f"identical rule already represented by {rep}; source reference preserved",
                         duplicate_of=rep, rule_sha256=_rule_fingerprint(src))
            audit[cid] = entry
            continue
        sources_by_id[cid] = src
        name = str(src.get("bookSourceName", "") or "").strip()
        url = str(src.get("bookSourceUrl", "") or "").strip()
        btype = src.get("bookSourceType", 0)
        if not name or not url:
            entry.update(status="rejected", category="prefilter", reason_code="missing_fields",
                         reason="missing bookSourceName or bookSourceUrl")
            pre_reasons["missing_fields"] += 1
            audit[cid] = entry
            continue
        if btype not in (0, "0", None):
            key = f"non_text_type_{btype}"
            type_breakdown[str(btype)] += 1
            entry.update(status="rejected", category="prefilter", reason_code="non_text_type",
                         reason=f"bookSourceType={btype!r} is not text (0)")
            pre_reasons["non_text_type"] += 1
            audit[cid] = entry
            continue
        if NON_TEXT_KEYWORD_RE.search(name) or NON_TEXT_KEYWORD_RE.search(str(src.get("bookSourceGroup", "") or "")):
            entry.update(status="rejected", category="prefilter", reason_code="non_text_keyword",
                         reason="non-text keyword (comic/audio) in name/group")
            pre_reasons["non_text_keyword"] += 1
            audit[cid] = entry
            continue
        if not entry["site_key"]:
            entry.update(status="rejected", category="prefilter", reason_code="invalid_url",
                         reason="bookSourceUrl is empty or unparseable")
            pre_reasons["invalid_url"] += 1
            audit[cid] = entry
            continue
        screen = pre_screen_source(src)
        if screen is not None and screen.get("reason_code") == "invalid_url":
            entry.update(status="rejected", category="prefilter",
                         reason_code="invalid_url",
                         reason="bookSourceUrl is not a public http(s) URL")
            pre_reasons["invalid_url"] += 1
            audit[cid] = entry
            continue
        entry["eligible"] = True
        if screen is not None:
            entry.update({
                "status": screen["status"],
                "category": screen["category"],
                "reason_code": screen["reason_code"],
                "reason": screen.get("reason", ""),
            })
            audit[cid] = entry
            sites[entry["site_key"]]["static"].append(cid)
            sites[entry["site_key"]]["all"].append(cid)
            continue
        entry.update(status="unverified", category="unverified",
                     reason_code="not_attempted", reason="pending verification")
        audit[cid] = entry
        rec2 = dict(rec)
        rec2["source"] = src
        rec2["site_key"] = entry["site_key"]
        pending.append(rec2)
        sites[entry["site_key"]]["pending"].append(rec2)
        sites[entry["site_key"]]["all"].append(cid)

    for rep, aliases in dup_aliases.items():
        if rep in audit:
            audit[rep]["duplicate_sources"] = aliases
            audit[rep]["duplicate_source_count"] = len(aliases)
            if isinstance(sources_by_id.get(rep), dict):
                audit[rep]["rule_sha256"] = _rule_fingerprint(sources_by_id[rep])
    stats = {
        "raw_candidates_total": len(raw_records),
        "prefilter_rejected_total": sum(pre_reasons.values()),
        "prefilter_reasons": dict(pre_reasons),
        "non_text_type_breakdown": dict(type_breakdown),
        "eligible_text_candidates": sum(1 for e in audit.values() if e.get("eligible")),
        "static_unsupported_candidates": sum(1 for e in audit.values() if e.get("eligible") and e.get("status") == "unsupported"),
        "static_failed_candidates": sum(1 for e in audit.values() if e.get("eligible") and e.get("status") == "failed"),
        "pending_candidates": len(pending),
        "deduplicated_candidates": len(dedup_of),
        "duplicate_rule_groups": len(dup_aliases),
        "duplicate_source_refs_preserved": sum(len(v) for v in dup_aliases.values()),
        "unique_sites_eligible": len({e["site_key"] for e in audit.values() if e.get("eligible") and e.get("site_key")}),
        "unique_sites_pending": len([k for k, v in sites.items() if v["pending"]]),
    }
    return {
        "audit": audit, "pending": pending, "sources_by_id": sources_by_id,
        "sites": dict(sites), "stats": stats,
    }


def site_priority(site_key_value: str, site_group: dict) -> tuple:
    recs = site_group.get("pending") or []
    ranks = [priority_for_repo(r.get("repo")) for r in recs]
    min_rank = min(ranks) if ranks else 99
    return (min_rank, len(recs), site_key_value)


def select_sites_for_verification(sites: dict, max_sites: int = 0,
                                  max_candidates: int = 0) -> tuple[list[str], list[str]]:
    ordered = sorted((k for k, v in sites.items() if v.get("pending")),
                     key=lambda k: site_priority(k, sites[k]))
    selected = []
    skipped = []
    chosen_count = 0
    unlimited_sites = not max_sites or max_sites <= 0
    unlimited_candidates = not max_candidates or max_candidates <= 0
    for sk in ordered:
        n = len(sites[sk]["pending"])
        if not unlimited_sites and len(selected) >= max_sites:
            skipped.append(sk)
            continue
        if not unlimited_candidates and selected and chosen_count + n > max_candidates:
            skipped.append(sk)
            continue
        if not unlimited_candidates and not selected and n > max_candidates:
            # Never partially test a site; skip oversized site if budget is tiny.
            skipped.append(sk)
            continue
        selected.append(sk)
        chosen_count += n
    return selected, skipped


def stability_score(result: dict, repo_priority: int = 7) -> float:
    if result.get("status") != "passed":
        return -1000.0
    ev = result.get("evidence") or {}
    samples = ev.get("samples") or []
    min_chars = min([int(s.get("chars") or 0) for s in samples] or [0])
    chapters = int(ev.get("chapter_count") or 0)
    score = 30.0
    score += min(20.0, min_chars / 50.0)
    score += min(15.0, chapters / 20.0 * 15.0)
    path = ev.get("access_path") or result.get("access_path")
    score += 5.0 if path == "search" else 2.0
    errors = int((result.get("http_stats") or {}).get("errors") or 0)
    score += 5.0 if errors == 0 else 0.0
    if ev.get("stripped_sensitive_headers"):
        score -= 5.0
    score += float(8 - min(7, max(1, int(repo_priority))))
    return round(score, 3)


def derive_alias_map(audit: dict) -> dict:
    records = []
    for e in audit.values():
        if e.get("status") != "passed":
            continue
        for rd in (e.get("evidence") or {}).get("redirects") or []:
            records.append({
                "from_host": rd.get("from_host"),
                "to_host": rd.get("to_host"),
                "status": rd.get("status"),
            })
    return derive_aliases_from_redirects(records)


def sanitize_source(source: dict, access_path: str | None = None) -> tuple[dict, list[str]]:
    clean = copy.deepcopy(source)
    changes = []
    if "loginUrl" in clean:
        clean.pop("loginUrl", None)
        changes.append("removed loginUrl")
    header = clean.get("header")
    banned = lambda k: (str(k).lower() in {
        "cookie", "cookie2", "set-cookie", "authorization", "proxy-authorization",
        "token", "x-token", "x-auth-token", "x-access-token", "auth",
    } or "token" in str(k).lower() or "cookie" in str(k).lower() or "auth" in str(k).lower())
    if isinstance(header, dict):
        removed = sorted(k for k in header if banned(k))
        if removed:
            clean["header"] = {k: v for k, v in header.items() if not banned(k)}
            changes.append("removed sensitive headers: " + ",".join(removed))
    elif isinstance(header, str) and header.strip():
        try:
            hd = json.loads(header)
            if isinstance(hd, dict):
                removed = sorted(k for k in hd if banned(k))
                if removed:
                    clean["header"] = json.dumps({k: v for k, v in hd.items() if not banned(k)},
                                                 ensure_ascii=False, separators=(",", ":"))
                    changes.append("removed sensitive headers: " + ",".join(removed))
        except Exception:
            if re.search(r"(?i)cookie|authorization|token", header):
                clean.pop("header", None)
                changes.append("removed unparseable sensitive header")
    if clean.get("enabledCookieJar"):
        clean["enabledCookieJar"] = False
        changes.append("disabled enabledCookieJar")
    if "bookSourceType" not in clean or clean.get("bookSourceType") is None:
        clean["bookSourceType"] = 0
        changes.append("set default bookSourceType=0")
    else:
        try:
            clean["bookSourceType"] = int(clean["bookSourceType"])
        except Exception:
            clean["bookSourceType"] = 0
    clean["bookSourceUrl"] = str(clean.get("bookSourceUrl", "")).strip()
    clean["bookSourceName"] = str(clean.get("bookSourceName", "")).strip()
    if clean.get("enabled") is not True:
        clean["enabled"] = True
        changes.append("enabled=true")
    has_search = (bool(str(clean.get("searchUrl") or "").strip())
                  and isinstance(clean.get("ruleSearch"), dict)
                  and bool(clean["ruleSearch"].get("bookList")))
    needs_explore = (access_path == "explore"
                     or (bool(str(clean.get("exploreUrl") or "").strip())
                         and isinstance(clean.get("ruleExplore"), dict)
                         and bool(clean["ruleExplore"].get("bookList"))
                         and not has_search))
    if needs_explore and clean.get("enabledExplore") is not True:
        clean["enabledExplore"] = True
        changes.append("enabledExplore=true")
    return clean, changes


def select_best_per_site(audit: dict, sources_by_id: dict, alias_map: dict,
                         upstream_manifest: dict | None = None) -> dict:
    manifest = upstream_manifest or {}
    eligible_site_keys = {e.get("site_key") for e in audit.values()
                          if e.get("eligible") and e.get("site_key")}
    canonical = apply_alias_map(list(eligible_site_keys), alias_map)
    groups = defaultdict(list)
    orig_keys = defaultdict(set)
    for cid, e in audit.items():
        if not e.get("eligible") or not e.get("site_key"):
            continue
        canon = canonical.get(e["site_key"], e["site_key"])
        e["canonical_site_key"] = canon
        groups[canon].append(e)
        orig_keys[canon].add(e["site_key"])

    export = []
    export_meta = []
    site_summaries = []

    def summarize(e):
        loc = sanitize_source_metadata({
            "file": e.get("file"), "source_url": e.get("source_url"),
        })
        return {
            "candidate_id": e["candidate_id"], "status": e["status"],
            "category": e.get("category"), "reason_code": e.get("reason_code"),
            "reason": e.get("reason"), "repo": e.get("repo"), "file": loc["file"],
            "source_url": loc["source_url"],
        }

    def export_usable(e: dict) -> bool:
        src = sources_by_id.get(e.get("candidate_id"))
        if not isinstance(src, dict):
            return False
        path = e.get("access_path") or (e.get("evidence") or {}).get("access_path")
        if path == "search":
            rs = src.get("ruleSearch") if isinstance(src.get("ruleSearch"), dict) else {}
            return bool(str(src.get("searchUrl") or "").strip()) and bool(rs.get("bookList"))
        if path == "explore":
            rex = src.get("ruleExplore") if isinstance(src.get("ruleExplore"), dict) else {}
            return bool(str(src.get("exploreUrl") or "").strip()) and bool(rex.get("bookList"))
        return False

    for canon in sorted(groups):
        entries = groups[canon]
        passed = [e for e in entries if e.get("status") == "passed"]
        usable_passed = []
        for e in passed:
            if export_usable(e):
                usable_passed.append(e)
            else:
                e["_export_blocked_reason"] = "access_path_not_usable"
        status_counts = Counter(e.get("status") for e in entries)
        summary = {
            "canonical_site_key": canon,
            "original_site_keys": sorted(orig_keys[canon]),
            "aliased": len(orig_keys[canon]) > 1 or any(k != canon for k in orig_keys[canon]),
            "candidate_count": len(entries),
            "status_counts": dict(status_counts),
            "usable": bool(usable_passed),
        }
        if not usable_passed:
            summary["top_failures"] = dict(Counter(
                e.get("reason_code") or e.get("category") or "unknown"
                for e in entries if e.get("status") in ("failed", "unsupported")
            ).most_common(5))
            if passed:
                summary["export_blocked_reason"] = "access_path_not_usable"
            site_summaries.append(summary)
            continue
        for e in usable_passed:
            e["_stability_score"] = stability_score(e, priority_for_repo(e.get("repo")))
        usable_passed.sort(key=lambda e: (-e["_stability_score"], e["candidate_id"]))
        chosen = usable_passed[0]
        src = sources_by_id.get(chosen["candidate_id"])
        if not isinstance(src, dict):
            continue
        chosen_path = chosen.get("access_path") or (chosen.get("evidence") or {}).get("access_path")
        clean, changes = sanitize_source(src, chosen_path)
        export.append(clean)
        chosen_e = chosen
        chosen_evidence = chosen_e.get("evidence") or {}
        meta_evidence = {
            "access_path": chosen_e.get("access_path"),
            "book_title": chosen_evidence.get("book_title"),
            "author": chosen_evidence.get("author"),
            "book_url": chosen_evidence.get("book_url"),
            "toc_url": chosen_evidence.get("toc_url"),
            "chapter_count": chosen_evidence.get("chapter_count"),
            "toc_extra_pages": chosen_evidence.get("toc_extra_pages"),
            "sampled_indices": chosen_evidence.get("sampled_indices"),
            "samples": chosen_evidence.get("samples"),
            "sampling": chosen_evidence.get("sampling"),
            "checks": chosen_evidence.get("checks"),
            "redirects": chosen_evidence.get("redirects"),
        }
        if chosen_evidence.get(EXCLUSION_FLAG_KEY) is True:
            meta_evidence[EXCLUSION_FLAG_KEY] = True
        meta = {
            "canonical_site_key": canon,
            "original_site_keys": sorted(orig_keys[canon]),
            "site_aliased": len(orig_keys[canon]) > 1 or any(k != canon for k in orig_keys[canon]),
            "bookSourceName": clean.get("bookSourceName"),
            "bookSourceUrl": clean.get("bookSourceUrl"),
            "candidate_id": chosen_e["candidate_id"],
            "repo": chosen_e.get("repo"),
            "file": chosen_e.get("file"),
            "source_url": chosen_e.get("source_url"),
            "license": chosen_e.get("license") or license_for_repo(manifest, chosen_e.get("repo") or ""),
            "retrieved_at": chosen_e.get("retrieved_at"),
            "verified_at": chosen_e.get("started_at"),
            "stability_score": chosen_e["_stability_score"],
            "sanitization": changes,
            "evidence": meta_evidence,
            "alternatives": [summarize(e) | {
                "score": e.get("_stability_score")
            } for e in entries],
            "duplicate_sources": chosen_e.get("duplicate_sources") or [],
        }
        meta = sanitize_source_metadata(meta)
        export_meta.append(meta)
        summary.update({
            "usable": True,
            "selected_candidate_id": chosen_e["candidate_id"],
            "selected_repo": chosen_e.get("repo"),
            "selected_score": chosen_e["_stability_score"],
            "passed_candidates": len(usable_passed),
            "evidence": meta["evidence"],
        })
        site_summaries.append(summary)

    return {
        "export": export, "export_meta": export_meta,
        "site_summaries": site_summaries,
        "unique_sites_normalized": len(eligible_site_keys),
        "unique_sites_after_alias": len(groups),
        "alias_map": alias_map,
    }


def run_verification(selected_sites: list[str], sites: dict, pending: list,
                     base_dir: str, config: VerifyConfig, workers: int = 4,
                     refresh: bool = False,
                     cache_max_age_hours: float = DEFAULT_CACHE_MAX_AGE_HOURS,
                     shard_count: int | None = None) -> dict:
    root = Path(base_dir)
    cache_dir = root / "cache" / "verification"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / "results.json"
    cache = {}
    loaded_changed = False
    if cache_path.exists() and not refresh:
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for cid, entry in loaded.items():
                    if not isinstance(entry, dict):
                        loaded_changed = True
                        continue
                    cleaned = sanitize_cached_result(entry)
                    if cleaned != entry:
                        loaded_changed = True
                    if cleaned:
                        cache[cid] = cleaned
        except Exception:
            cache = {}
            loaded_changed = False
    lock = threading.Lock()
    results = {}
    cached_reused = 0
    cache_max_age_seconds = max(0.0, float(cache_max_age_hours) * 3600.0)
    config_sig = sha256_text(json.dumps({
        "verifier_schema": 3,
        "cache_schema": CACHE_SCHEMA_VERSION,
        "timeout": config.timeout, "max_retries": config.max_retries,
        "host_min_interval": config.host_min_interval,
        "failure_threshold": config.failure_threshold,
        "failure_cooldown": config.failure_cooldown,
        "keywords": list(config.keywords),
        "max_search_keywords": config.max_search_keywords,
        "min_content_chars": config.min_content_chars,
        "min_content_cjk": config.min_content_cjk,
        "max_toc_pages": config.max_toc_pages,
        "max_content_pages": config.max_content_pages,
        "sampling_mode": config.sampling_mode,
        "sampling_seed": config.sampling_seed,
    }, sort_keys=True))
    shared_http = HttpClient(timeout=config.timeout, max_retries=config.max_retries,
                             min_interval=config.host_min_interval,
                             max_bytes=config.max_bytes,
                             failure_threshold=config.failure_threshold,
                             failure_cooldown=config.failure_cooldown)
    pending_by_id = {r["candidate_id"]: r for r in pending}
    last_save = [0.0]
    cache_dirty = [loaded_changed]

    def save_cache(force: bool = False):
        if not cache_dirty[0]:
            return
        now = time.monotonic()
        if not force and now - last_save[0] < 5.0:
            return
        tmp = cache_path.with_suffix(".json.tmp")
        try:
            safe_cache = {
                cid: sanitize_cached_result(entry)
                for cid, entry in cache.items()
                if isinstance(entry, dict)
            }
            tmp.write_text(json.dumps(safe_cache, ensure_ascii=False, separators=(",", ":")),
                           encoding="utf-8")
            for attempt in range(5):
                try:
                    os.replace(tmp, cache_path)
                    break
                except OSError:
                    if attempt == 4:
                        return  # keep dirty and retry on the next save; never lose verified in-memory results
                    time.sleep(0.1 * (attempt + 1))
        except OSError:
            return
        last_save[0] = now
        cache_dirty[0] = False

    def verify_site(site_key_value: str):
        local = []
        verifier = Verifier(config, shared_http)
        for rec in sites[site_key_value]["pending"]:
            cid = rec["candidate_id"]
            src = rec["source"]
            fp = _source_fingerprint(src)
            rule_sha = _rule_fingerprint(src)
            cached = None
            if not refresh:
                c = cache.get(cid)
                if cache_entry_fresh(
                    c, rule_sha256=rule_sha, config_sha256=config_sig,
                    max_age_seconds=cache_max_age_seconds,
                ):
                    cached = c
            if cached is not None:
                res = copy.deepcopy(cached)
                res["candidate_id"] = cid
                res["name"] = str(src.get("bookSourceName") or "")
                res["bookSourceUrl"] = str(src.get("bookSourceUrl") or "").strip()
                res["source_repo"] = rec.get("repo")
                res["source_file"] = rec.get("file")
                res["source_url"] = rec.get("source_url")
                res["source_license"] = rec.get("license")
                res["cache_reused"] = True
                with lock:
                    results[cid] = res
                    nonlocal_cached[0] += 1
                local.append(res)
                continue
            meta = {
                "repo": rec.get("repo"), "file": rec.get("file"),
                "url": rec.get("source_url"), "license": rec.get("license"),
            }
            res = verifier.verify(src, cid, meta)
            res["source_sha256"] = fp
            res["rule_sha256"] = rule_sha
            res["_verify_config_sha256"] = config_sig
            res["verified_at_epoch"] = time.time()
            res["cache_reused"] = False
            transient = is_transient_failure(res)
            with lock:
                if transient:
                    # A network failure / circuit-breaker deferral must not
                    # suppress a retry on the next run; drop any stale entry.
                    if cache.pop(cid, None) is not None:
                        cache_dirty[0] = True
                else:
                    cache[cid] = sanitize_cached_result(res)
                    cache_dirty[0] = True
                results[cid] = res
                save_cache()
            local.append(res)
        return local

    nonlocal_cached = [0]
    selected_pending_ids = {r["candidate_id"] for sk in selected_sites for r in sites[sk]["pending"]}
    sharded = shard_count is not None and int(shard_count) > 1 and len(selected_sites) > 1
    site_chunks = (
        deterministic_partition(sorted(selected_sites), int(shard_count))
        if sharded else [[sk] for sk in selected_sites]
    )

    def verify_shard(shard_sites):
        for sk in shard_sites:
            verify_site(sk)

    pool_workers = max(1, min(len(site_chunks), int(shard_count))) if sharded else max(1, int(workers))
    with ThreadPoolExecutor(max_workers=pool_workers) as pool:
        futs = {pool.submit(verify_shard, chunk): index for index, chunk in enumerate(site_chunks)}
        for fut in as_completed(futs):
            fut.result()
    if cache_dirty[0]:
        with lock:
            save_cache(force=True)
    # Merge independent worker outcomes in the original pending order.
    ordered_results = {}
    for rec in pending:
        cid = rec["candidate_id"]
        if cid in results:
            ordered_results[cid] = results[cid]
    for cid, value in results.items():
        if cid not in ordered_results:
            ordered_results[cid] = value
    results = ordered_results
    try:
        consolidate_verification_cache(
            cache_path,
            max_age_seconds=cache_max_age_seconds if cache_max_age_seconds > 0 else None,
        )
    except OSError:
        pass
    # Ensure cached reused count across threads:
    cached_reused = sum(1 for cid in selected_pending_ids if (results.get(cid) or {}).get("cache_reused"))
    return {"results": results, "cached_reused": cached_reused,
            "requests": shared_http.request_count,
            "errors": shared_http.error_count,
            "cache_path": str(cache_path), "cache": cache,
            "config_sig": config_sig,
            "shard_count": len(site_chunks) if sharded else 1}


def build_outputs(base_dir: str = ".", max_sites: int = 0, max_candidates: int = 0,
                  workers: int = 4, refresh: bool = False,
                  timeout: float = 8.0, max_retries: int = 1,
                  host_min_interval: float = 0.6, min_content_chars: int = 300,
                  min_content_cjk: int = 80, keywords: tuple = ("剑", "我"),
                  max_search_keywords: int = 2, write_outputs: bool = True,
                  cache_max_age_hours: float = DEFAULT_CACHE_MAX_AGE_HOURS,
                  verify_shards: int | None = None,
                  sampling_mode: str = "legacy_early_late",
                  sampling_seed: str = "20261224") -> dict:
    root = Path(base_dir)
    manifest = load_upstream_manifest(str(root))
    loaded = load_raw_candidates(str(root))
    analyzed = analyze_candidates(loaded["raw"], manifest)
    audit = analyzed["audit"]
    pending = analyzed["pending"]
    sources_by_id = analyzed["sources_by_id"]
    sites = analyzed["sites"]
    stats = analyzed["stats"]

    selected_sites, skipped_sites = select_sites_for_verification(
        sites, max_sites=max_sites, max_candidates=max_candidates)
    config = VerifyConfig(
        timeout=timeout, max_retries=max_retries, host_min_interval=host_min_interval,
        keywords=tuple(keywords), max_search_keywords=max_search_keywords,
        min_content_chars=min_content_chars, min_content_cjk=min_content_cjk,
        sampling_mode=sampling_mode, sampling_seed=sampling_seed,
    )
    if selected_sites:
        ver = run_verification(selected_sites, sites, pending, str(root), config,
                               workers=workers, refresh=refresh,
                               cache_max_age_hours=cache_max_age_hours,
                               shard_count=verify_shards)
        results_by_id = ver["results"]
        cached_reused = ver["cached_reused"]
        cache_entries = ver.get("cache") or {}
        cache_config_sig = ver.get("config_sig")
        cache_max_age_seconds = max(0.0, float(cache_max_age_hours) * 3600.0)
        verification_requests = ver.get("requests", 0)
        verification_errors = ver.get("errors", 0)
    else:
        results_by_id = {}
        cached_reused = 0
        cache_entries = {}
        cache_config_sig = None
        cache_max_age_seconds = max(0.0, float(cache_max_age_hours) * 3600.0)
        verification_requests = 0
        verification_errors = 0

    selected_set = set(selected_sites)
    attempted_candidates = 0
    extra_cached_sites = 0
    extra_cached_candidates = 0

    def merge_result_into_entry(entry, res):
        for k in ("status", "category", "reason_code", "reason",
                  "access_path", "steps", "evidence", "started_at",
                  "elapsed_sec", "http_stats", "cache_reused", "source_sha256"):
            if k in res:
                entry[k] = res[k]

    # For sites outside this run's budget, reuse only complete prior cache sets
    # (all candidates of that site already have matching cached verification).
    recoverable = {}
    for sk, group in sites.items():
        if sk in selected_set:
            continue
        recs = group.get("pending") or []
        if not recs:
            continue
        cached_all = []
        for rec in recs:
            c = cache_entries.get(rec["candidate_id"])
            if cache_entry_fresh(
                c,
                rule_sha256=_rule_fingerprint(rec["source"]),
                config_sha256=cache_config_sig or "",
                max_age_seconds=cache_max_age_seconds,
            ):
                cached_all.append(c)
            else:
                break
        if len(cached_all) == len(recs):
            recoverable[sk] = cached_all
            extra_cached_sites += 1
            extra_cached_candidates += len(cached_all)

    recovered_ids = set()
    for sk, cached_all in recoverable.items():
        for c in cached_all:
            recovered_ids.add(c.get("candidate_id"))
            results_by_id[c["candidate_id"]] = c

    for rec in pending:
        cid = rec["candidate_id"]
        entry = audit[cid]
        if rec["site_key"] in selected_set:
            res = results_by_id.get(cid)
            if res is None:
                entry.update(status="failed", category="other", reason_code="missing_result",
                             reason="selected candidate had no verification result")
            else:
                merge_result_into_entry(entry, res)
                attempted_candidates += 1
        elif cid in recovered_ids:
            res = results_by_id[cid]
            merge_result_into_entry(entry, res)
            entry["cache_reused"] = True
            entry["recovered_from_complete_site_cache"] = True
            attempted_candidates += 1
        else:
            entry.update({
                "status": "unverified", "category": "unverified",
                "reason_code": "not_attempted_budget",
                "reason": "site not selected within verification budget",
            })

    alias_map = derive_alias_map(audit)
    selection = select_best_per_site(audit, sources_by_id, alias_map, manifest)
    export = selection["export"]
    export_meta = selection["export_meta"]

    # Resolve canonical counts including unverified sites
    all_eligible_sites = {
        e["site_key"] for e in audit.values() if e.get("eligible") and e.get("site_key")
    }
    canonical_map = apply_alias_map(list(all_eligible_sites), alias_map)
    unique_sites_after_alias = len(set(canonical_map.values()))

    status_counts = Counter(e.get("status") for e in audit.values() if e.get("eligible"))
    all_site_summaries = selection["site_summaries"]
    usable_site_summaries = [s for s in all_site_summaries if s.get("usable")]
    verified_failed_summaries = [
        s for s in all_site_summaries
        if not s.get("usable") and any(k in (s.get("status_counts") or {}) for k in ("failed", "unsupported"))
    ]
    unverified_only_summaries = [
        s for s in all_site_summaries
        if not s.get("usable") and not any(k in (s.get("status_counts") or {}) for k in ("failed", "unsupported"))
    ]
    categories = Counter(e.get("category") for e in audit.values()
                         if e.get("eligible") and e.get("status") in ("failed", "unsupported"))
    reason_counts = Counter(e.get("reason_code") for e in audit.values()
                            if e.get("eligible") and e.get("status") in ("failed", "unsupported"))
    passed_candidates = sum(1 for e in audit.values() if e.get("status") == "passed")
    unverified_candidates = sum(1 for e in audit.values()
                                if e.get("eligible") and e.get("status") == "unverified")
    usable_sites = len(export)

    generated_at = utc_now()
    report = {
        "generated_at": generated_at,
        "workspace": str(root.resolve()),
        "tool": "tools/build.py (legado_audit.pipeline)",
        "android_real_device_verified": False,
        "summary": {
            "raw_candidates_total": stats["raw_candidates_total"],
            "prefilter_rejected_total": stats["prefilter_rejected_total"],
            "prefilter_reasons": stats["prefilter_reasons"],
            "non_text_type_breakdown": stats["non_text_type_breakdown"],
            "eligible_text_candidates": stats["eligible_text_candidates"],
            "static_unsupported_candidates": stats["static_unsupported_candidates"],
            "static_failed_candidates": stats["static_failed_candidates"],
            "pending_candidates": stats["pending_candidates"],
            "selected_sites": len(selected_sites),
            "skipped_sites_budget": len(skipped_sites),
            "deduplicated_candidates": stats.get("deduplicated_candidates", 0),
            "duplicate_rule_groups": stats.get("duplicate_rule_groups", 0),
            "duplicate_source_refs_preserved": stats.get("duplicate_source_refs_preserved", 0),
            "attempted_candidates": attempted_candidates,
            "cached_results_reused": cached_reused,
            "verification_requests": verification_requests,
            "verification_errors": verification_errors,
            "cached_extra_sites_recovered": extra_cached_sites,
            "cached_extra_candidates_recovered": extra_cached_candidates,
            "status_counts": dict(status_counts),
            "passed_candidates": passed_candidates,
            "failed_candidates": sum(1 for e in audit.values() if e.get("eligible") and e.get("status") == "failed"),
            "unsupported_candidates": sum(1 for e in audit.values() if e.get("eligible") and e.get("status") == "unsupported"),
            "unverified_candidates": unverified_candidates,
            "usable_sites": usable_sites,
            "verified_failed_sites": len(verified_failed_summaries),
            "unverified_sites": len(unverified_only_summaries),
            "unique_sites_normalized": selection["unique_sites_normalized"],
            "unique_sites_after_alias": unique_sites_after_alias,
            "unique_sites_eligible_raw": stats["unique_sites_eligible"],
            "failure_categories": dict(categories),
            "failure_reasons": dict(reason_counts.most_common(30)),
            "upstream_files_loaded": len(loaded["files"]),
            "upstream_manifest_files": len((manifest.get("files") or manifest.get("entries") or [])),
            "upstream_manifest_repos": len(manifest.get("repositories") or []),
            "upstream_discovery_summary": manifest.get("discovery_summary"),
            "alias_map": alias_map,
        },
        "verification_budget": {
            "max_sites": max_sites, "max_candidates": max_candidates,
            "workers": workers, "refreshed_live": refresh, "timeout": timeout,
            "max_retries": max_retries, "host_min_interval": host_min_interval,
            "max_search_keywords": max_search_keywords,
            "cache_max_age_hours": cache_max_age_hours,
            "failure_threshold": config.failure_threshold,
            "failure_cooldown": config.failure_cooldown,
            "sampling_mode": config.sampling_mode,
            "sampling_seed": config.sampling_seed,
        },
        "android_verification": {
            "verified": False,
            "note": "未在安卓真机 Legado 上导入验证；仅以 HTTP 规则求值与内容校验确认。",
        },
        "limitations": [
            "未在安卓真机 Legado 上实测导入与阅读；仅按声明式规则模拟验证。",
            "仅执行声明式规则子集（legacy CSS/Jsoup-like、CSS、JSONPath、XPath 子集、正则替换）；含 JS 的源标记 unsupported，不执行。",
            (f"验证预算内尚有 {unverified_candidates} 条候选未验证（unverified），不代表不可用。"
             if unverified_candidates else
             "本阶段已覆盖全部待验候选（未验证 0）；当前网络/声明式规则子集下的 failed/unsupported 不代表其他网络或后续改版后不可用。"),
            "正文只保留字数/哈希/分类等证据摘要，不保存正文。",
            "仅使用公开匿名请求；已剥离 Cookie/Authorization/Token 等敏感请求头，未登录、未使用 Cookie/token。",
        ],
        "usable_sites": usable_site_summaries,
        "verified_failed_site_summaries": verified_failed_summaries,
        "unverified_site_summaries": unverified_only_summaries,
        "export_manifest": export_meta,
        "test_command": "python -X utf8 -m unittest discover -s tests -v",
    }

    if write_outputs:
        dist = root / "dist"
        reports = root / "reports"
        dist.mkdir(exist_ok=True)
        reports.mkdir(exist_ok=True)
        (dist / "legado-free-text-sources.json").write_text(
            json.dumps(export, ensure_ascii=False, indent=2), encoding="utf-8")
        (dist / "legado-free-text-sources.meta.json").write_text(
            json.dumps({"generated_at": generated_at, "count": len(export), "items": export_meta},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        audit_list = sorted(audit.values(), key=lambda e: (e.get("repo") or "", e.get("file") or "", e.get("raw_index") or 0))
        (reports / "verification_results.json").write_text(
            json.dumps({"generated_at": generated_at, "total": len(audit_list),
                        "results": audit_list}, ensure_ascii=False, indent=1), encoding="utf-8")
        (reports / "verification_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        (reports / "verification_report.md").write_text(
            render_report_md(report), encoding="utf-8")
    return {"report": report, "export": export, "export_meta": export_meta,
            "audit": audit, "loaded": loaded, "selection": selection}


def render_report_md(report: dict) -> str:
    s = report["summary"]
    lines = []
    lines.append("# Legado 免费文字书源验证报告")
    lines.append("")
    lines.append(f"- 生成时间 (UTC): {report['generated_at']}")
    lines.append(f"- 安卓真机 Legado 验证: 未验证（{report['android_verification']['note']}）")
    lines.append("")
    lines.append("## 统计")
    lines.append("")
    budget = report.get("verification_budget") or {}
    if budget:
        lines.append(f"- 验证预算: {json.dumps(budget, ensure_ascii=False)}")
    for k in ("raw_candidates_total", "prefilter_rejected_total", "eligible_text_candidates",
              "static_unsupported_candidates", "static_failed_candidates", "pending_candidates",
              "deduplicated_candidates", "duplicate_rule_groups", "duplicate_source_refs_preserved",
              "selected_sites", "skipped_sites_budget", "attempted_candidates",
              "cached_results_reused", "passed_candidates", "failed_candidates",
              "unsupported_candidates", "unverified_candidates", "usable_sites",
              "unique_sites_normalized", "unique_sites_after_alias"):
        lines.append(f"- {k}: {s.get(k)}")
    lines.append(f"- prefilter_reasons: {json.dumps(s.get('prefilter_reasons'), ensure_ascii=False)}")
    lines.append(f"- status_counts: {json.dumps(s.get('status_counts'), ensure_ascii=False)}")
    lines.append(f"- failure_categories: {json.dumps(s.get('failure_categories'), ensure_ascii=False)}")
    lines.append(f"- failure_reasons: {json.dumps(s.get('failure_reasons'), ensure_ascii=False)}")
    lines.append(f"- 上游文件已加载: {s.get('upstream_files_loaded')}；manifest 文件/仓库: {s.get('upstream_manifest_files')}/{s.get('upstream_manifest_repos')}")
    disc = s.get("upstream_discovery_summary")
    if disc:
        lines.append(f"- GitHub 发现: {json.dumps(disc, ensure_ascii=False)}")
    lines.append("")
    lines.append("## 可用站点（实测通过并导出）")
    lines.append("")
    lines.append("| 站点归一key | 书源名 | 候选通过/总数 | 章节数 | 抽查章节 | 来源仓库 |")
    lines.append("|---|---|---|---|---|---|")
    for u in report.get("usable_sites") or []:
        ev = u.get("evidence") or {}
        samples = ev.get("samples") or []
        sample_desc = ", ".join(
            f"{x.get('chapter_index')}:{x.get('chars')}字/{x.get('cjk')}CJK" for x in samples)
        lines.append("| {} | {} | {}/{} | {} | {} | {} |".format(
            u.get("canonical_site_key"), str(next((m.get("bookSourceName") for m in report.get("export_manifest", [])
                                                   if m.get("canonical_site_key") == u.get("canonical_site_key")), "")).replace("|", "/"),
            u.get("passed_candidates"), u.get("candidate_count"),
            ev.get("chapter_count"), sample_desc.replace("|", "/"), u.get("selected_repo")))
    lines.append("")
    lines.append("## 限制")
    lines.append("")
    for x in report.get("limitations") or []:
        lines.append(f"- {x}")
    lines.append("")
    return "\n".join(lines)
