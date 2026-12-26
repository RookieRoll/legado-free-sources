#!/usr/bin/env python3
"""Weekly/monthly candidate extension, strict filtering and publish binding.

All candidate rules come from repository artefacts (the default 86-source
export or the in-use complete snapshot).  No private historical path, raw
110624-row metadata corpus or network request is needed or permitted here.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import legado_full  # noqa: E402
import md3_pilot  # noqa: E402
from legado_audit.cache import (  # noqa: E402
    artifact_safety_errors, sanitize_source_metadata,
)
from legado_audit.genre_filter import apply_filter  # noqa: E402
from legado_audit.publication import endpoints, excluded, select as publication_select  # noqa: E402
from legado_audit.sites import identity_token, site_key  # noqa: E402

REFERENCE_HISTORY_METADATA_TOTAL = 110624
RETAINED_EXISTING_STATUSES = frozenset({
    "failed", "unsupported", "pending_review", "unverified", "duplicate", "rejected",
})
REFERENCE_HISTORY_STATUS_COUNTS = {
    "duplicate": 40593,
    "unsupported": 29745,
    "failed": 27784,
    "rejected": 11270,
    "passed": 1232,
}
DEFAULT_EXPORT = "dist/legado-free-text-sources.json"
DEFAULT_META = "dist/legado-free-text-sources.meta.json"
CANDIDATE_KINDS = ("weekly", "history", "daily")
DEFAULT_PUBLISH_FILES = (
    "dist/legado-free-text-sources.json",
    "dist/legado-free-text-sources.meta.json",
    "SITES.md",
    "reports/verified_sources.json",
    "reports/verification_report.md",
    "reports/export_validation.json",
    "reports/public_feeds.json",
)


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_json_bytes(value))


def _source_keys(source: dict[str, Any]) -> set[str]:
    keys = {site_key(str(source.get("bookSourceUrl") or ""))}
    keys.discard("")
    return keys


def _candidate_id(source: dict[str, Any], meta: dict[str, Any], offset: int) -> str:
    existing = meta.get("candidate_id")
    if isinstance(existing, str) and existing.strip():
        return existing
    raw = json.dumps(source, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return "cand_" + _sha256_bytes(raw)[:16] + f"_{offset}"


def _source_identity(source: dict[str, Any]) -> str:
    raw = json.dumps(source, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _sha256_bytes(raw)


def _origin_key(origin: dict[str, Any]) -> str:
    return json.dumps(origin, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _normalize_origins(item: dict[str, Any], default_origins: list[dict[str, Any]]) -> list[dict[str, Any]]:
    raw = item.get("candidate_origins") if isinstance(item, dict) else None
    origins = [copy.deepcopy(origin) for origin in raw if isinstance(origin, dict)] if isinstance(raw, list) else []
    if not origins:
        origins = copy.deepcopy(default_origins)
    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for origin in origins:
        key = _origin_key(origin)
        if key not in seen:
            seen.add(key)
            deduped.append(sanitize_source_metadata(origin))
    return deduped


def _meta_rank(item: dict[str, Any]) -> tuple[float, int]:
    try:
        score = float(item.get("stability_score"))
    except (TypeError, ValueError):
        score = float("-inf")
    evidence = item.get("evidence") if isinstance(item, dict) else None
    samples = evidence.get("samples") if isinstance(evidence, dict) else None
    return score, len(samples) if isinstance(samples, list) else 0


def merge_candidate_sources(
    source_packages: list[dict[str, Any]],
) -> tuple[list[Any], list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """Collect weekly/monthly sources, merge exact duplicates and retain origins.

    Same-site different rules are intentionally kept for the shared
    publication.select() ranking step in prepare_candidate_extension(); only
    byte-identical source objects are collapsed here.  Every retained row keeps
    a sanitized origin list (week/month and, for history, commit/path).
    """
    combined_sources: list[Any] = []
    combined_items: list[dict[str, Any]] = []
    index_by_identity: dict[str, int] = {}
    candidate_id_identity: dict[str, str] = {}
    origin_counts: dict[str, int] = {}
    input_total = 0
    exact_duplicates_merged = 0
    package_summary: list[dict[str, Any]] = []
    for package in source_packages:
        kind = str(package.get("kind") or "")
        if not kind:
            raise ValueError("CANDIDATE_SOURCE_KIND_MISSING")
        sources = package.get("sources") or []
        items = package.get("items") or []
        if not isinstance(sources, list) or not isinstance(items, list) or len(sources) != len(items):
            raise ValueError("CANDIDATE_SOURCE_EXPORT_META_MISALIGNED")
        default_origins = package.get("default_origins") or [
            {"kind": kind, "origin": f"{kind}_source"}
        ]
        kind_rows = 0
        for source, item in zip(sources, items):
            if not isinstance(source, dict) or not isinstance(item, dict):
                raise ValueError("CANDIDATE_SOURCE_MALFORMED")
            input_total += 1
            origins = _normalize_origins(item, default_origins)
            cloned_item = sanitize_source_metadata(copy.deepcopy(item))
            cloned_item["candidate_origins"] = origins
            identity = _source_identity(source)
            if identity in index_by_identity:
                existing_index = index_by_identity[identity]
                existing_item = combined_items[existing_index]
                merged_origins = _normalize_origins(existing_item, origins)
                seen = {_origin_key(o) for o in merged_origins}
                for origin in origins:
                    if _origin_key(origin) not in seen:
                        merged_origins.append(origin)
                        seen.add(_origin_key(origin))
                if _meta_rank(cloned_item) > _meta_rank(existing_item):
                    combined_sources[existing_index] = copy.deepcopy(source)
                    cloned_item["candidate_origins"] = merged_origins
                    combined_items[existing_index] = cloned_item
                else:
                    existing_item["candidate_origins"] = merged_origins
                exact_duplicates_merged += 1
            else:
                raw_cid = cloned_item.get("candidate_id")
                if isinstance(raw_cid, str) and raw_cid.strip():
                    prior_identity = candidate_id_identity.get(raw_cid)
                    if prior_identity is not None and prior_identity != identity:
                        new_cid = f"{raw_cid}__{identity[:8]}"
                        suffix = 1
                        while new_cid in candidate_id_identity:
                            suffix += 1
                            new_cid = f"{raw_cid}__{identity[:8]}_{suffix}"
                        cloned_item["candidate_id"] = new_cid
                        raw_cid = new_cid
                    candidate_id_identity[raw_cid] = identity
                index_by_identity[identity] = len(combined_sources)
                combined_sources.append(copy.deepcopy(source))
                combined_items.append(cloned_item)
                kind_rows += 1
        package_summary.append({
            "kind": kind,
            "source_count": len(sources),
            "rows_new_to_combined": kind_rows,
        })
    for item in combined_items:
        for origin in item.get("candidate_origins") or []:
            kind = str(origin.get("kind") or "unknown")
            origin_counts[kind] = origin_counts.get(kind, 0) + 1
    meta_doc = {
        "schema_version": 1,
        "count": len(combined_items),
        "items": combined_items,
    }
    manifest = {
        "schema_version": 1,
        "kind": "legado-daily-candidate-sources",
        "source_packages": package_summary,
        "input_source_total": input_total,
        "combined_source_total": len(combined_sources),
        "exact_duplicates_merged": exact_duplicates_merged,
        "distinct_sites": len({k for s in combined_sources if isinstance(s, dict) for k in _source_keys(s)}),
        "origin_counts": dict(sorted(origin_counts.items())),
        "origin_tag_total": sum(origin_counts.values()),
        "combined_sources_sha256": _sha256_bytes(_json_bytes(combined_sources)),
        "combined_meta_sha256": _sha256_bytes(_json_bytes(meta_doc)),
    }
    return combined_sources, combined_items, meta_doc, manifest


def _is_historical_anomaly(source: Any) -> bool:
    if not isinstance(source, dict):
        return True
    if md3_pilot._eligible(source) is not True:
        return True
    group = source.get("bookSourceGroup")
    if isinstance(group, str) and "网络异常" in [p.strip() for p in group.replace("，", ",").split(",")]:
        return True
    return False


def prepare_candidate_extension(
    base_snapshot_path: Path,
    source_export_path: Path,
    source_meta_path: Path,
    kind: str,
    history_recovery: dict[str, Any] | None = None,
    *,
    candidates_only: bool = False,
) -> tuple[list[Any], dict[str, Any]]:
    """Build an extended-snapshot candidate list using existing strict gates.

    Steps mirror the default-list publication path: publication.select applies
    the female/non-text filter, legacy exclusions and same-site best selection;
    md3_pilot._eligible additionally enforces public URL, text-only, entry and
    credential/cookie/proxy restrictions.  Existing complete-snapshot sites and
    duplicates are rejected before the official Android engine sees the list.
    """
    if kind not in CANDIDATE_KINDS:
        raise ValueError("unsupported candidate kind")
    base_raw = Path(base_snapshot_path).read_bytes()
    base_sha = _sha256_bytes(base_raw)
    base_snapshot = json.loads(base_raw.decode("utf-8"))
    if not isinstance(base_snapshot, list):
        raise ValueError("base snapshot must be an array")
    source_export_raw = Path(source_export_path).read_bytes()
    source_meta_raw = Path(source_meta_path).read_bytes()
    export = json.loads(source_export_raw.decode("utf-8"))
    meta_doc = json.loads(source_meta_raw.decode("utf-8"))
    items = meta_doc.get("items") if isinstance(meta_doc, dict) else None
    if not isinstance(export, list) or not isinstance(items, list) or len(export) != len(items):
        raise ValueError("source export and metadata are not aligned")
    base_keys: set[str] = set()
    base_urls: set[str] = set()
    for source in base_snapshot:
        if isinstance(source, dict):
            base_keys.update(_source_keys(source))
            base_urls.add(str(source.get("bookSourceUrl") or "").strip().lower())
    rows = list(zip(export, items))
    records = [
        {
            "candidate_id": item.get("candidate_id"),
            "name": source.get("bookSourceName"),
            "status": "passed",
            "evidence": item.get("evidence"),
        }
        for source, item in rows
    ]
    selected, _ = publication_select(rows, records) if rows else ([], 0)
    selected_ids = {item.get("candidate_id") for _, item in selected}

    candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
    rejected: list[dict[str, Any]] = []
    seen_keys: set[str] = set(base_keys)
    seen_urls: set[str] = set(base_urls)
    for source, item in rows:
        cid = _candidate_id(source, item, len(rejected) + len(candidates))
        reason = None
        keys = _source_keys(source)
        url = str(source.get("bookSourceUrl") or "").strip().lower()
        if cid not in selected_ids:
            reason = "PUBLICATION_SELECT_FILTER_OR_SAME_SITE_BEST"
        elif not isinstance(source, dict) or not isinstance(item, dict):
            reason = "MALFORMED_SOURCE"
        elif keys & (seen_keys - base_keys) or url in (seen_urls - base_urls):
            reason = "DUPLICATE_CANDIDATE"
        elif keys & base_keys or url in base_urls:
            reason = "EXISTING_COMPLETE_SITE"
        elif keys & seen_keys or url in seen_urls:
            reason = "EXISTING_COMPLETE_SITE"
        elif excluded(source, item) or apply_filter(source, item).get("action") != "keep":
            reason = "FEMALE_OR_NON_TEXT_FILTER"
        elif item.get("retained_existing") is True and item.get("current_status") not in (None, "passed"):
            reason = "RETAINED_EXISTING_NOT_PASSED"
        elif md3_pilot._eligible(source) is not True:
            reason = "NO_CREDENTIALS_OR_ENTRY_INELIGIBLE"
        elif len(endpoints(item)) != 1 or "" in endpoints(item):
            reason = "ENDPOINT_CONFLICT_OR_UNVERIFIED"
        else:
            evidence = item.get("evidence") or {}
            samples = evidence.get("samples") or []
            indices = evidence.get("sampled_indices") or []
            sampling = evidence.get("sampling") if isinstance(evidence.get("sampling"), dict) else {}
            if sampling.get("mode") == "random_one":
                # Engine-less lightweight standard: one reproducible random
                # valid chapter; legacy two-chapter evidence stays accepted.
                idx = sampling.get("index")
                chapter_count = sampling.get("chapter_count")
                if (
                    not isinstance(sampling.get("seed"), str) or not sampling.get("seed")
                    or len(samples) < 1
                    or not all(sample.get("ok") for sample in samples)
                    or len(indices) < 1
                    or not all(isinstance(i, int) and not isinstance(i, bool) for i in indices)
                    or indices[0] != idx
                    or not isinstance(idx, int) or isinstance(idx, bool)
                    or not isinstance(chapter_count, int) or isinstance(chapter_count, bool)
                    or chapter_count < 1 or not 0 <= idx < chapter_count
                    or not samples[0].get("sha256")
                    or not (samples[0].get("final_url_sha256") or samples[0].get("final_url"))
                ):
                    reason = "READING_EVIDENCE_INCOMPLETE"
            elif (
                len(samples) < 2
                or not all(sample.get("ok") for sample in samples)
                or len(indices) < 2
                or indices[-1] <= indices[0]
                or len({sample.get("sha256") for sample in samples}) < 2
                or len({sample.get("final_url_sha256") or sample.get("final_url") for sample in samples}) < 2
            ):
                reason = "READING_EVIDENCE_INCOMPLETE"
        if reason:
            rejected.append({
                "candidate_id": cid,
                "reason": reason,
                "origins": _normalize_origins(item, [{"kind": kind, "origin": f"{kind}_source"}]),
            })
            continue
        candidates.append((copy.deepcopy(source), copy.deepcopy(item)))
        seen_keys.update(keys)
        seen_urls.add(url)

    if candidates_only:
        # Split validation: candidates are tested as an independent frozen set
        # with local indices 0..M-1; global snapshot position is recorded for
        # later deterministic combine with the independently tested base set.
        candidate_snapshot = [copy.deepcopy(source) for source, _ in candidates]
        candidate_meta = [
            {
                "candidate_id": _candidate_id(source, item, offset),
                "candidate_index": offset,
                "global_snapshot_index": len(base_snapshot) + offset,
                "entry": md3_pilot._choose_entry(source)[0],
                "mode": md3_pilot._mode_for_entry(source, *md3_pilot._choose_entry(source))[0],
                "origins": _normalize_origins(item, [{"kind": kind, "origin": f"{kind}_source"}]),
            }
            for offset, (source, item) in enumerate(candidates)
        ]
        snapshot_mode = "candidates_only"
    else:
        candidate_snapshot = copy.deepcopy(base_snapshot) + [source for source, _ in candidates]
        candidate_meta = [
            {
                "candidate_id": _candidate_id(source, item, offset),
                "candidate_index": len(base_snapshot) + offset,
                "entry": md3_pilot._choose_entry(source)[0],
                "mode": md3_pilot._mode_for_entry(source, *md3_pilot._choose_entry(source))[0],
                "origins": _normalize_origins(item, [{"kind": kind, "origin": f"{kind}_source"}]),
            }
            for offset, (source, item) in enumerate(candidates)
        ]
        snapshot_mode = "extended"
    candidate_raw = _json_bytes(candidate_snapshot)
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "kind": f"legado-candidate-{kind}",
        "snapshot_mode": snapshot_mode,
        "base_snapshot_sha256": base_sha,
        "base_total_sources": len(base_snapshot),
        "source_export_sha256": _sha256_bytes(source_export_raw),
        "source_meta_sha256": _sha256_bytes(source_meta_raw),
        "source_total": len(rows),
        "candidate_count": len(candidates),
        "candidates": candidate_meta,
        "rejected_count": len(rejected),
        "rejected_reasons": _count_reasons(rejected),
        "snapshot_sha256": _sha256_bytes(candidate_raw),
        "total_sources": len(candidate_snapshot),
        "filter_pipeline": [
            "publication.select(female/non-text + legacy + same-site best)",
            "excluded + apply_filter keep",
            "md3_pilot._eligible(public/text/entry/no credentials)",
            "existing complete-site and candidate dedupe",
            "reading evidence prefilter (lightweight one random chapter or legacy early+late queue metadata; fresh current-round lightweight validation still required)",
        ],
    }
    if kind == "history":
        repo_rules = {
            (str(s.get("bookSourceUrl") or "").strip().lower(), str(s.get("bookSourceName") or ""))
            for s in list(base_snapshot) + list(export)
            if isinstance(s, dict)
        }
        anomalies = [s for s in base_snapshot if _is_historical_anomaly(s)]
        historical_coverage = {
            "coverage_scope": "repository_reproducible_rules_only",
            "partial_coverage": True,
            "reference_history_metadata_total": REFERENCE_HISTORY_METADATA_TOTAL,
            "reference_history_status_counts": REFERENCE_HISTORY_STATUS_COUNTS,
            "repo_reproducible_unique_rules": len(repo_rules),
            "repo_base_complete_rules": len(base_snapshot),
            "repo_default_rules": len(export),
            "repo_recoverable_candidates": len(candidates),
            "repo_rejected_candidates": len(rejected),
            "preserved_anomalies": len(anomalies),
            "actual_scope": {
                "complete_snapshot_rules": len(base_snapshot),
                "default_and_recovered_source_rows": len(export),
                "source_rows_after_filter": len(candidates),
                "source_rows_rejected_after_filter": len(rejected),
            },
            "missing_items": [
                "frozen_per_candidate_rules_for_non_repo_history",
                "cache/probe upstream raw candidate bins",
                "cache/discovery/extracted_sources.json",
                "cache/retry-jobs-v3.json and retry results log",
            ],
            "missing_reason": "FROZEN_HISTORY_RULES_AND_CACHE_NOT_IN_REPOSITORY",
            "no_private_local_path_dependency": True,
            "raw_history_uploaded": False,
        }
        if history_recovery is not None:
            historical_coverage["tracked_history_recovery"] = copy.deepcopy(history_recovery)
        manifest["historical_coverage"] = historical_coverage
    return candidate_snapshot, manifest


def _git_bytes(base_dir: Path, args: list[str]) -> bytes | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(base_dir), *args],
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 else None


def recover_tracked_history(
    base_dir: Path,
    base_snapshot_path: Path,
    default_export_path: Path,
    default_meta_path: Path,
) -> tuple[list[Any], list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """Recover non-current rules from locally tracked git history.

    Only the locally available git objects are read; no remote fetch or private
    historical corpus is used.  Historical default export/meta pairs are bound
    together, rows already in the current base/default lists are skipped, and
    surviving non-current rows keep commit/path provenance for the shared
    filter and official-engine run.
    """
    base_dir = Path(base_dir).resolve()
    base_snapshot_path = Path(base_snapshot_path).resolve()
    default_export_path = Path(default_export_path).resolve()
    default_meta_path = Path(default_meta_path).resolve()
    base_snapshot = json.loads(base_snapshot_path.read_text("utf-8"))
    if not isinstance(base_snapshot, list):
        raise ValueError("base snapshot must be an array")
    current_export = json.loads(default_export_path.read_text("utf-8"))
    current_meta = json.loads(default_meta_path.read_text("utf-8"))
    current_items = current_meta.get("items") if isinstance(current_meta, dict) else None
    if not isinstance(current_export, list) or not isinstance(current_items, list) or len(current_export) != len(current_items):
        raise ValueError("source export and metadata are not aligned")
    try:
        rel_export = default_export_path.relative_to(base_dir).as_posix()
        rel_meta = default_meta_path.relative_to(base_dir).as_posix()
    except ValueError:
        rel_export = ""
        rel_meta = ""
    current_origins = [{"kind": "history", "origin": "current_default"}]
    current_package_items = []
    for item in current_items:
        cloned = copy.deepcopy(item)
        cloned["candidate_origins"] = current_origins
        current_package_items.append(cloned)
    current_export_identities = {_source_identity(source) for source in current_export if isinstance(source, dict)}
    base_identities = {_source_identity(source) for source in base_snapshot if isinstance(source, dict)}

    inside = _git_bytes(base_dir, ["rev-parse", "--is-inside-work-tree"]) if rel_export else None
    git_available = inside is not None and inside.strip() == b"true"
    shallow = False
    commit_count = 0
    versions: list[dict[str, Any]] = []
    historical_by_identity: dict[str, dict[str, Any]] = {}
    historical_rows_seen = 0
    existing_complete_skipped = 0
    invalid_versions = 0
    missing_reason: str | None = None
    if git_available:
        shallow_raw = _git_bytes(base_dir, ["rev-parse", "--is-shallow-repository"])
        shallow = shallow_raw is not None and shallow_raw.strip() == b"true"
        count_raw = _git_bytes(base_dir, ["rev-list", "--all", "--count"])
        try:
            commit_count = int(count_raw.decode("utf-8").strip()) if count_raw else 0
        except ValueError:
            commit_count = 0
        commits_raw = _git_bytes(base_dir, ["rev-list", "--all", "--", rel_export])
        commits = [line.strip() for line in (commits_raw or b"").decode("utf-8").splitlines() if line.strip()]
        for commit in commits:
            export_raw = _git_bytes(base_dir, ["show", f"{commit}:{rel_export}"])
            meta_raw = _git_bytes(base_dir, ["show", f"{commit}:{rel_meta}"])
            if export_raw is None or meta_raw is None:
                invalid_versions += 1
                continue
            try:
                old_sources = json.loads(export_raw.decode("utf-8"))
                old_meta = json.loads(meta_raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                invalid_versions += 1
                continue
            old_items = old_meta.get("items") if isinstance(old_meta, dict) else None
            if not isinstance(old_sources, list) or not isinstance(old_items, list) or len(old_sources) != len(old_items):
                invalid_versions += 1
                continue
            versions.append({"commit": commit, "path": rel_export, "row_count": len(old_sources)})
            for source, item in zip(old_sources, old_items):
                if not isinstance(source, dict) or not isinstance(item, dict):
                    continue
                historical_rows_seen += 1
                identity = _source_identity(source)
                if identity in current_export_identities:
                    continue
                if identity in base_identities:
                    existing_complete_skipped += 1
                    continue
                origin = {
                    "kind": "history",
                    "origin": "git_history",
                    "commit": commit,
                    "path": rel_export,
                }
                if identity not in historical_by_identity:
                    cloned = copy.deepcopy(item)
                    cloned["candidate_origins"] = [origin]
                    historical_by_identity[identity] = {"source": copy.deepcopy(source), "item": cloned}
                else:
                    existing = historical_by_identity[identity]["item"]
                    origins = existing.setdefault("candidate_origins", [])
                    if origin not in origins:
                        origins.append(origin)
    else:
        missing_reason = "LOCAL_GIT_HISTORY_UNAVAILABLE"

    historical_sources = [entry["source"] for entry in historical_by_identity.values()]
    historical_items = [entry["item"] for entry in historical_by_identity.values()]
    packages = [{
        "kind": "history",
        "sources": current_export,
        "items": current_package_items,
    }]
    if historical_sources:
        packages.append({
            "kind": "history",
            "sources": historical_sources,
            "items": historical_items,
        })
    combined_sources, combined_items, combined_meta, combined_manifest = merge_candidate_sources(packages)
    if missing_reason is None and not historical_sources:
        if shallow:
            missing_reason = "LOCAL_SHALLOW_HISTORY_NO_EARLIER_TRACKED_RULE_VERSIONS"
        else:
            missing_reason = "NO_NON_CURRENT_TRACKED_RULE_VERSIONS"
    report = {
        "schema_version": 1,
        "kind": "legado-history-git-recovery",
        "status": "recovered" if historical_sources else ("unavailable" if not git_available else "no_non_current_tracked_rules"),
        "repo_git_available": git_available,
        "local_history_is_shallow": shallow,
        "local_tracked_commit_count": commit_count,
        "tracked_rule_versions_scanned": len(versions),
        "tracked_rule_versions": versions,
        "invalid_tracked_versions_skipped": invalid_versions,
        "historical_rows_seen": historical_rows_seen,
        "historical_non_current_unique_rules": len(historical_by_identity),
        "historical_existing_complete_rows_skipped": existing_complete_skipped,
        "historical_recovered_source_rows": len(historical_sources),
        "repo_reproducible_source_rows_before_filter": len(combined_sources),
        "source_merge": {
            k: combined_manifest[k]
            for k in (
                "input_source_total",
                "combined_source_total",
                "exact_duplicates_merged",
                "distinct_sites",
                "origin_counts",
                "origin_tag_total",
            )
        },
        "missing_reason": missing_reason,
        "missing_items": (
            ["earlier tracked rule versions predate the local shallow clone boundary"]
            if shallow and not historical_sources
            else []
        ),
        "no_private_local_path_dependency": True,
        "raw_history_uploaded": False,
    }
    return combined_sources, combined_items, combined_meta, report


def _count_reasons(rows: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        reason = str(row.get("reason") or "UNKNOWN")
        counts[reason] = counts.get(reason, 0) + 1
    return dict(sorted(counts.items()))


_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_GATE_CONTEXT_KEYS = {
    "collection", "git_commit", "upstream_commit", "snapshot_sha256",
    "plan_sha256", "run_id", "run_attempt", "frozen_at",
}
_CANDIDATE_MANIFEST_MODES = ("extended", "candidates_only")


def _validate_candidate_gate_proof(
    gate: dict[str, Any],
    candidate_sha: str,
    results_doc: dict[str, Any],
    snapshot_mode: str,
    *,
    expected_git_commit: str = "",
    expected_run_id: str = "",
    expected_run_attempt: str = "",
) -> None:
    has_shards = "shards" in gate
    has_context = "context" in gate and gate.get("context") is not None
    if not has_shards and not has_context:
        # Legal legacy single-job gate (pre-sharding) carries neither proof.
        return
    if not has_context:
        raise ValueError("CANDIDATE_GATE_CONTEXT_MISSING")
    if not has_shards:
        raise ValueError("CANDIDATE_GATE_SHARDS_MISSING")
    context = gate.get("context")
    if not isinstance(context, dict) or set(context) != _GATE_CONTEXT_KEYS:
        raise ValueError("CANDIDATE_GATE_CONTEXT_INVALID")
    expected_collection = "candidates" if snapshot_mode == "candidates_only" else "base"
    if context.get("collection") != expected_collection:
        raise ValueError("CANDIDATE_GATE_CONTEXT_COLLECTION_MISMATCH")
    if context.get("snapshot_sha256") != candidate_sha:
        raise ValueError("CANDIDATE_GATE_CONTEXT_SNAPSHOT_MISMATCH")
    if context.get("upstream_commit") != results_doc.get("upstream_commit"):
        raise ValueError("CANDIDATE_GATE_CONTEXT_UPSTREAM_MISMATCH")
    if not isinstance(context.get("git_commit"), str) or not _SHA40_RE.fullmatch(context["git_commit"]):
        raise ValueError("CANDIDATE_GATE_CONTEXT_GIT_COMMIT_MISMATCH")
    if expected_git_commit and context.get("git_commit") != expected_git_commit:
        raise ValueError("CANDIDATE_GATE_CONTEXT_GIT_COMMIT_MISMATCH")
    run_id = str(context.get("run_id") or "")
    run_attempt = str(context.get("run_attempt") or "")
    if not run_id.isdigit() or not run_attempt.isdigit() or int(run_attempt) < 1:
        raise ValueError("CANDIDATE_GATE_CONTEXT_RUN_ID_MISMATCH")
    if expected_run_id and run_id != str(expected_run_id):
        raise ValueError("CANDIDATE_GATE_CONTEXT_RUN_ID_MISMATCH")
    if expected_run_attempt and run_attempt != str(expected_run_attempt):
        raise ValueError("CANDIDATE_GATE_CONTEXT_RUN_ATTEMPT_MISMATCH")
    plan_sha = context.get("plan_sha256")
    if not isinstance(plan_sha, str) or not _DIGEST_RE.fullmatch(plan_sha):
        raise ValueError("CANDIDATE_GATE_CONTEXT_PLAN_MISMATCH")
    if not isinstance(context.get("frozen_at"), str) or not context["frozen_at"]:
        raise ValueError("CANDIDATE_GATE_CONTEXT_INVALID")
    shards = gate.get("shards")
    if not isinstance(shards, dict):
        raise ValueError("CANDIDATE_GATE_SHARDS_FAILED")
    if shards.get("plan_sha256") != plan_sha:
        raise ValueError("CANDIDATE_GATE_SHARD_PLAN_MISMATCH")
    context_sha = shards.get("context_sha256")
    if not isinstance(context_sha, str) or not _DIGEST_RE.fullmatch(context_sha):
        raise ValueError("CANDIDATE_GATE_SHARD_CONTEXT_MISMATCH")
    apk_sha = shards.get("apk_manifest_sha256")
    if not isinstance(apk_sha, str) or not _DIGEST_RE.fullmatch(apk_sha):
        raise ValueError("CANDIDATE_GATE_SHARD_APK_MISMATCH")


def validate_candidate_package(
    base_snapshot_path: Path,
    source_export_path: Path,
    source_meta_path: Path,
    kind: str,
    manifest_path: Path,
    results_path: Path,
    gate_path: Path,
    *,
    expected_git_commit: str = "",
    expected_run_id: str = "",
    expected_run_attempt: str = "",
) -> dict[str, Any]:
    """Bind one official-engine validation result back to its recomputed rules.

    In the daily single-run flow the result/gate snapshot is base + selected
    candidates, tested once.  The return value separates existing base entries
    from new candidate entries so publish keeps every base row (including old
    anomalies) and only appends reading-PASS candidates.  Legacy manifests
    without snapshot_mode are normalized to extended in memory only.
    """
    if kind not in CANDIDATE_KINDS:
        raise ValueError("unsupported candidate kind")
    raw_manifest = json.loads(Path(manifest_path).read_text("utf-8"))
    if not isinstance(raw_manifest, dict):
        raise ValueError("CANDIDATE_MANIFEST_UNKNOWN_SNAPSHOT_MODE")
    manifest = copy.deepcopy(raw_manifest)
    if "snapshot_mode" not in manifest:
        manifest["snapshot_mode"] = "extended"
    snapshot_mode = manifest.get("snapshot_mode")
    if snapshot_mode not in _CANDIDATE_MANIFEST_MODES:
        raise ValueError("CANDIDATE_MANIFEST_UNKNOWN_SNAPSHOT_MODE")
    candidate_snapshot, recomputed = prepare_candidate_extension(
        base_snapshot_path, source_export_path, source_meta_path, kind,
        candidates_only=(snapshot_mode == "candidates_only"),
    )
    for field in (
        "schema_version",
        "kind",
        "snapshot_mode",
        "base_snapshot_sha256",
        "source_export_sha256",
        "source_meta_sha256",
        "snapshot_sha256",
        "candidate_count",
        "total_sources",
        "candidates",
    ):
        if manifest.get(field) != recomputed.get(field):
            raise ValueError(f"CANDIDATE_MANIFEST_MISMATCH: {field}")
    if set(manifest) != set(recomputed):
        raise ValueError("CANDIDATE_MANIFEST_MISMATCH: keys")
    candidate_raw = _json_bytes(candidate_snapshot)
    candidate_sha = _sha256_bytes(candidate_raw)
    if candidate_sha != recomputed["snapshot_sha256"]:
        raise ValueError("CANDIDATE_SNAPSHOT_RECOMPUTE_MISMATCH")
    gate = json.loads(Path(gate_path).read_text("utf-8"))
    if not isinstance(gate, dict) or gate.get("ok") is not True or gate.get("errors"):
        raise ValueError("CANDIDATE_GATE_FAILED")
    results_doc = json.loads(Path(results_path).read_text("utf-8"))
    if not isinstance(results_doc, dict):
        raise ValueError("CANDIDATE_RESULTS_INVALID")
    if gate.get("snapshot_sha256") != candidate_sha or results_doc.get("snapshot_sha256") != candidate_sha:
        raise ValueError("CANDIDATE_RESULTS_SNAPSHOT_MISMATCH")
    if gate.get("upstream_commit") != results_doc.get("upstream_commit"):
        raise ValueError("CANDIDATE_GATE_UPSTREAM_MISMATCH")
    for field in ("total_sources", "eligible_sources", "rejected_sources", "batch_count", "network_groups"):
        if gate.get(field) != results_doc.get(field):
            raise ValueError(f"CANDIDATE_GATE_RESULTS_MISMATCH: {field}")
    if results_doc.get("total_sources") != len(candidate_snapshot):
        raise ValueError("CANDIDATE_RESULTS_TOTAL_MISMATCH")
    # Full schema/case validation: the candidate run must pass the same merge gate.
    legado_full.merge_results(candidate_snapshot, candidate_sha, results_doc)
    shard_errors = legado_full.shard_gate_errors(gate)
    if shard_errors:
        raise ValueError("CANDIDATE_GATE_SHARDS_FAILED: " + ",".join(shard_errors))
    _validate_candidate_gate_proof(
        gate, candidate_sha, results_doc, snapshot_mode,
        expected_git_commit=expected_git_commit,
        expected_run_id=expected_run_id,
        expected_run_attempt=expected_run_attempt,
    )
    by_index = {entry["snapshot_index"]: entry for entry in results_doc["results"]}
    if snapshot_mode == "candidates_only":
        base_len = 0
        base_entries: list[dict[str, Any]] = []
        candidate_base_index = 0
    else:
        base_len = len(candidate_snapshot) - len(recomputed["candidates"])
        base_entries = [copy.deepcopy(by_index[index]) for index in range(base_len)]
        candidate_base_index = base_len
    meta_by_index = {item["candidate_index"]: item for item in manifest.get("candidates", [])}
    accepted: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for offset in range(len(recomputed["candidates"])):
        index = candidate_base_index + offset
        source = candidate_snapshot[index]
        entry = by_index.get(index)
        info = meta_by_index.get(index) or recomputed["candidates"][offset]
        if (
            isinstance(entry, dict)
            and entry.get("state") == "RAN"
            and isinstance(entry.get("case"), dict)
            and entry["case"].get("status") == "PASS"
            and entry["case"].get("classification") == "OK"
            and entry["case"].get("path_verified") is True
            and entry.get("network_verdict") == legado_full.GROUP_REACHABLE
        ):
            accepted.append({"index": index, "source": copy.deepcopy(source), "entry": copy.deepcopy(entry), "info": info})
        else:
            state = entry.get("state") if isinstance(entry, dict) else "MISSING"
            case = entry.get("case") if isinstance(entry, dict) else {}
            status = case.get("status") if isinstance(case, dict) else None
            classification = case.get("classification") if isinstance(case, dict) else None
            dropped.append({
                "candidate_id": info.get("candidate_id"),
                "candidate_index": index,
                "reason": "READING_NOT_PASS" if state == "RAN" else f"STATE_{state}",
                "reading_status": status,
                "classification": classification,
                "origins": info.get("origins", []),
            })
    return {
        "kind": kind,
        "snapshot_mode": snapshot_mode,
        "manifest": manifest,
        "candidate_sha256": candidate_sha,
        "base_len": base_len,
        "base_entries": base_entries,
        "gate": copy.deepcopy(gate),
        "results_doc": copy.deepcopy(results_doc),
        "tested_existing_count": base_len,
        "tested_candidate_count": len(recomputed["candidates"]),
        "accepted": accepted,
        "dropped": dropped,
    }


def combine_candidate_results(
    base_snapshot: list[Any],
    base_results_doc: dict[str, Any],
    packages: list[dict[str, Any]],
) -> tuple[list[Any], dict[str, Any], dict[str, Any]]:
    """Append only reading-PASS candidate rules to base snapshot/results."""
    snapshot = copy.deepcopy(base_snapshot)
    entries_by_index = {entry["snapshot_index"]: copy.deepcopy(entry) for entry in base_results_doc["results"]}
    if len(entries_by_index) != len(base_snapshot):
        raise ValueError("BASE_RESULTS_NOT_ALIGNED")
    seen_keys = {key for source in base_snapshot if isinstance(source, dict) for key in _source_keys(source)}
    summary_packages: list[dict[str, Any]] = []
    accepted_total = 0
    for package in packages:
        accepted_summary = []
        dropped_summary = list(package.get("dropped") or [])
        for item in package.get("accepted") or []:
            source = item["source"]
            keys = _source_keys(source)
            candidate_id = item["info"].get("candidate_id")
            if keys & seen_keys:
                dropped_summary.append({
                    "candidate_id": candidate_id,
                    "candidate_index": item["index"],
                    "reason": "DUPLICATE_ACROSS_CANDIDATE_SETS",
                })
                continue
            new_index = len(snapshot)
            snapshot.append(copy.deepcopy(source))
            entry = copy.deepcopy(item["entry"])
            entry["snapshot_index"] = new_index
            entries_by_index[new_index] = entry
            seen_keys.update(keys)
            accepted_total += 1
            accepted_summary.append({
                "candidate_id": candidate_id,
                "snapshot_index": new_index,
                "entry": item["info"].get("entry"),
                "mode": item["info"].get("mode"),
                "reading_status": "PASS",
                "classification": "OK",
                "network_verdict": legado_full.GROUP_REACHABLE,
            })
        summary_packages.append({
            "kind": package["kind"],
            "candidate_sha256": package["candidate_sha256"],
            "accepted": accepted_summary,
            "accepted_count": len(accepted_summary),
            "dropped_count": len(dropped_summary),
            "dropped": dropped_summary,
        })
    ordered_entries = [entries_by_index[index] for index in range(len(snapshot))]
    network_groups = {legado_full.GROUP_REACHABLE: 0, legado_full.GROUP_ABNORMAL: 0, legado_full.UNJUDGED: 0}
    batch_ids = set()
    for entry in ordered_entries:
        if entry.get("state") == "RAN":
            verdict = entry.get("network_verdict") or legado_full.UNJUDGED
            network_groups[verdict] = network_groups.get(verdict, 0) + 1
            if isinstance(entry.get("batch_id"), str):
                batch_ids.add(entry["batch_id"])
    results_doc = copy.deepcopy(base_results_doc)
    snapshot_sha = _sha256_bytes(_json_bytes(snapshot))
    results_doc.update({
        "snapshot_sha256": snapshot_sha,
        "total_sources": len(snapshot),
        "eligible_sources": sum(1 for e in ordered_entries if e.get("state") == "RAN"),
        "rejected_sources": sum(1 for e in ordered_entries if e.get("state") == "REJECTED"),
        "batch_count": len(batch_ids),
        "network_groups": network_groups,
        "results": ordered_entries,
    })
    summary = {
        "accepted_total": accepted_total,
        "base_total_sources": len(base_snapshot),
        "published_total_sources": len(snapshot),
        "extended_snapshot_sha256": snapshot_sha,
        "packages": summary_packages,
    }
    return snapshot, results_doc, summary


def combine_tested_results(
    base_snapshot: list[Any],
    package: dict[str, Any],
) -> tuple[list[Any], dict[str, Any], dict[str, Any]]:
    """Split one combined official-engine run into base results + PASS additions.

    The single run covered base + all selected candidates exactly once.  Every
    base row is retained with its own tested result; only candidates whose
    reading status is PASS/OK/path_verified are appended.  Failed/UNVERIFIED
    candidates stay in the sanitized dropped list and are absent from publish.
    """
    base_len = len(base_snapshot)
    base_entries = package.get("base_entries")
    if not isinstance(base_entries, list) or len(base_entries) != base_len:
        raise ValueError("TESTED_BASE_RESULTS_MISSING_OR_MISALIGNED")
    if package.get("base_len") != base_len:
        raise ValueError("TESTED_BASE_LENGTH_MISMATCH")
    entries_by_index = {
        entry["snapshot_index"]: copy.deepcopy(entry)
        for entry in base_entries
        if isinstance(entry, dict) and isinstance(entry.get("snapshot_index"), int)
    }
    if set(entries_by_index) != set(range(base_len)):
        raise ValueError("TESTED_BASE_RESULTS_MISSING_OR_DUPLICATED")
    snapshot = copy.deepcopy(base_snapshot)
    seen_keys = {key for source in base_snapshot if isinstance(source, dict) for key in _source_keys(source)}
    accepted_summary: list[dict[str, Any]] = []
    dropped_summary = list(package.get("dropped") or [])
    for item in package.get("accepted") or []:
        source = item["source"]
        keys = _source_keys(source)
        info = item.get("info") or {}
        candidate_id = info.get("candidate_id")
        if keys & seen_keys:
            dropped_summary.append({
                "candidate_id": candidate_id,
                "candidate_index": item["index"],
                "reason": "DUPLICATE_ACROSS_CANDIDATE_SETS",
                "origins": info.get("origins", []),
            })
            continue
        new_index = len(snapshot)
        snapshot.append(copy.deepcopy(source))
        entry = copy.deepcopy(item["entry"])
        entry["snapshot_index"] = new_index
        entries_by_index[new_index] = entry
        seen_keys.update(keys)
        accepted_summary.append({
            "candidate_id": candidate_id,
            "candidate_index": item["index"],
            "snapshot_index": new_index,
            "entry": info.get("entry"),
            "mode": info.get("mode"),
            "origins": info.get("origins", []),
            "reading_status": "PASS",
            "classification": "OK",
            "network_verdict": legado_full.GROUP_REACHABLE,
        })
    ordered_entries = [entries_by_index[index] for index in range(len(snapshot))]
    network_groups = {legado_full.GROUP_REACHABLE: 0, legado_full.GROUP_ABNORMAL: 0, legado_full.UNJUDGED: 0}
    batch_ids: set[str] = set()
    ran = rejected = 0
    for entry in ordered_entries:
        state = entry.get("state")
        if state == "RAN":
            ran += 1
            verdict = entry.get("network_verdict") or legado_full.UNJUDGED
            network_groups[verdict] = network_groups.get(verdict, 0) + 1
            if isinstance(entry.get("batch_id"), str):
                batch_ids.add(entry["batch_id"])
        elif state == "REJECTED":
            rejected += 1
        else:
            raise ValueError("TESTED_RESULT_STATE_INVALID")
    results_template = package.get("results_doc") or {}
    results_doc = {
        "schema_version": 1,
        "kind": legado_full.FULL_RESULTS_KIND,
        "generated_at": results_template.get("generated_at"),
        "snapshot_sha256": _sha256_bytes(_json_bytes(snapshot)),
        "seed": results_template.get("seed"),
        "upstream_commit": results_template.get("upstream_commit"),
        "total_sources": len(snapshot),
        "eligible_sources": ran,
        "rejected_sources": rejected,
        "batch_count": len(batch_ids),
        "network_groups": network_groups,
        "batches": [],
        "results": ordered_entries,
    }
    final_sha = results_doc["snapshot_sha256"]
    package_summary = {
        "kind": package.get("kind"),
        "candidate_sha256": package.get("candidate_sha256"),
        "tested_existing_count": base_len,
        "tested_candidate_count": package.get("tested_candidate_count", 0),
        "candidate_count": package.get("manifest", {}).get("candidate_count"),
        "accepted": accepted_summary,
        "accepted_count": len(accepted_summary),
        "dropped_count": len(dropped_summary),
        "dropped": dropped_summary,
    }
    summary = {
        "mode": "single_daily_run",
        "base_total_sources": base_len,
        "tested_existing_count": base_len,
        "tested_candidate_count": package.get("tested_candidate_count", 0),
        "candidate_count": package.get("tested_candidate_count", 0),
        "accepted_total": len(accepted_summary),
        "dropped_total": len(dropped_summary),
        "published_total_sources": len(snapshot),
        "extended_snapshot_sha256": final_sha,
        "published_snapshot_sha256": final_sha,
        "tested_snapshot_sha256": package.get("candidate_sha256"),
        "packages": [package_summary],
    }
    return snapshot, results_doc, summary


def history_coverage_report(base_dir: Path, manifest: dict[str, Any] | None = None) -> dict[str, Any]:
    base = Path(base_dir)
    base_snapshot = json.loads((base / "dist/refresh-20261220/legado-free-text-sources.json").read_text("utf-8"))
    default_export = json.loads((base / DEFAULT_EXPORT).read_text("utf-8"))
    if manifest is None:
        _, manifest = prepare_candidate_extension(
            base / "dist/refresh-20261220/legado-free-text-sources.json",
            base / DEFAULT_EXPORT,
            base / DEFAULT_META,
            "history",
        )
    coverage = manifest.get("historical_coverage", {})
    baseline = None
    baseline_path = base / "reports/history_metadata_baseline.json"
    if baseline_path.is_file():
        baseline = json.loads(baseline_path.read_text("utf-8"))
    return {
        "schema_version": 1,
        "kind": "legado-history-recheck-coverage",
        "status": "partial",
        "partial_coverage": True,
        "execution_mode": "repo_reproducible_rules_official_engine",
        "repo_base_complete_rules": len(base_snapshot),
        "repo_default_rules": len(default_export),
        "repo_reproducible_unique_rules": coverage.get("repo_reproducible_unique_rules"),
        "actual_scope": coverage.get("actual_scope"),
        "tracked_history_recovery": coverage.get("tracked_history_recovery"),
        "historical_metadata_baseline": baseline,
        "historical_coverage": coverage,
        "missing_reason": coverage.get("missing_reason"),
        "missing_items": coverage.get("missing_items", []),
        "no_private_local_path_dependency": True,
        "raw_history_uploaded": False,
        "safe_to_mutate_subscription": False,
        "note": "月度实际复查以仓库可复现规则（完整版 + 默认清单）与保留异常为队列，候选走同一筛选和同版官方引擎隔离实测；仓库外冻结历史规则/缓存缺失，明确标记部分覆盖，不伪造。",
    }


def verify_default_artifacts(source_dir: Path, base_dir: Path) -> dict[str, Any]:
    """Require the complete fixed default-86 product set, never partial copies."""
    source_dir = Path(source_dir)
    base_dir = Path(base_dir)
    missing = [rel for rel in DEFAULT_PUBLISH_FILES if not (source_dir / rel).is_file()]
    if missing:
        raise ValueError("DEFAULT_ARTIFACT_SET_INCOMPLETE: " + ",".join(missing))
    url_errors = artifact_safety_errors(source_dir, DEFAULT_PUBLISH_FILES)
    if url_errors:
        raise ValueError(
            "DEFAULT_ARTIFACT_SENSITIVE_URL: " + "; ".join(url_errors[:5])
        )
    # Validate internal consistency of the candidate default export set.
    export = json.loads((source_dir / DEFAULT_EXPORT).read_text("utf-8"))
    meta = json.loads((source_dir / DEFAULT_META).read_text("utf-8"))
    verified = json.loads((source_dir / "reports/verified_sources.json").read_text("utf-8"))
    validation = json.loads((source_dir / "reports/export_validation.json").read_text("utf-8"))
    meta_items = meta.get("items") if isinstance(meta, dict) else None
    if (not isinstance(export, list) or not isinstance(meta_items, list)
            or len(export) != meta.get("count") or len(export) != len(meta_items)):
        raise ValueError("DEFAULT_EXPORT_META_MISMATCH")
    if not isinstance(verified, dict) or not isinstance(verified.get("results"), list):
        raise ValueError("DEFAULT_VERIFIED_RESULTS_INVALID")
    export_sha = _sha256_bytes((source_dir / DEFAULT_EXPORT).read_bytes())
    if verified.get("sha256") != export_sha or validation.get("sha256") not in (None, export_sha):
        raise ValueError("DEFAULT_VERIFIED_SHA_MISMATCH")
    if validation.get("count") != len(export) or validation.get("errors"):
        raise ValueError("DEFAULT_VALIDATION_INCOMPLETE")
    if not str((source_dir / "SITES.md").read_text("utf-8")).strip():
        raise ValueError("DEFAULT_SITES_EMPTY")
    baseline_export = json.loads((base_dir / DEFAULT_EXPORT).read_text("utf-8"))
    if not isinstance(baseline_export, list):
        raise ValueError("DEFAULT_BASELINE_EXPORT_INVALID")

    def _identities(sources: Any) -> list[tuple[str, str]]:
        out = []
        for source in sources or []:
            if isinstance(source, dict):
                out.append((
                    str(source.get("bookSourceUrl") or "").strip().lower(),
                    str(source.get("bookSourceName") or "").strip(),
                ))
        return out

    baseline_ids = _identities(baseline_export)
    new_ids = _identities(export)
    missing_stock = sorted(set(baseline_ids) - set(new_ids))
    if len(new_ids) < len(baseline_ids):
        raise ValueError(
            "WEEKLY_DEFAULT_SHRINK: missing=" + str(len(missing_stock))
        )
    if len(new_ids) == len(baseline_ids) and sorted(new_ids) != sorted(baseline_ids):
        raise ValueError(
            "WEEKLY_DEFAULT_IDENTITY_REPLACED: missing=" + str(len(missing_stock))
        )
    if missing_stock:
        raise ValueError(
            "WEEKLY_DEFAULT_STOCK_MISSING: " + str(len(missing_stock))
        )
    baseline_id_set = set(baseline_ids)
    baseline_tokens = {
        identity_token(source) for source in baseline_export if isinstance(source, dict)
    }
    declared_tokens = verified.get("baseline_identities")
    if declared_tokens is not None:
        declared = {x for x in declared_tokens if isinstance(x, str)} if isinstance(declared_tokens, list) else set()
        if not isinstance(declared_tokens, list) or declared != baseline_tokens:
            raise ValueError("DEFAULT_BASELINE_IDENTITIES_MISMATCH")
    results_by_id: dict[str, dict[str, Any]] = {}
    for record in verified.get("results") or []:
        if not isinstance(record, dict) or not isinstance(record.get("candidate_id"), str):
            raise ValueError("DEFAULT_VERIFIED_RESULTS_INVALID")
        cid = record["candidate_id"]
        if cid in results_by_id:
            raise ValueError("DEFAULT_RESULT_DUPLICATE: " + cid)
        results_by_id[cid] = record
    meta_seen: set[str] = set()
    for index, (source, item) in enumerate(zip(export, meta_items, strict=True)):
        if not isinstance(source, dict) or not isinstance(item, dict):
            raise ValueError("DEFAULT_EXPORT_META_MISMATCH")
        source_identity = (
            str(source.get("bookSourceUrl") or "").strip().lower(),
            str(source.get("bookSourceName") or "").strip(),
        )
        meta_identity = (
            str(item.get("bookSourceUrl") or "").strip().lower(),
            str(item.get("bookSourceName") or "").strip(),
        )
        if source_identity != meta_identity:
            raise ValueError("DEFAULT_EXPORT_META_ALIGNMENT_MISMATCH: " + str(index))
        cid = item.get("candidate_id")
        if not isinstance(cid, str) or not cid:
            raise ValueError("DEFAULT_META_ID_INVALID: " + str(index))
        if cid in meta_seen:
            raise ValueError("DEFAULT_META_ID_DUPLICATE: " + cid)
        meta_seen.add(cid)
        record = results_by_id.get(cid)
        if record is None:
            raise ValueError("DEFAULT_RESULT_MISSING: " + str(cid))
        retained_markers = (
            item.get("retained_existing") is True
            or "current_status" in item
            or record.get("retained_existing") is True
        )
        if retained_markers:
            meta_status = item.get("current_status")
            if (
                item.get("retained_existing") is not True
                or record.get("retained_existing") is not True
                or meta_status not in RETAINED_EXISTING_STATUSES
                or record.get("status") != meta_status
            ):
                raise ValueError("DEFAULT_RETAINED_STATUS_INCONSISTENT: " + str(cid))
            if source_identity not in baseline_id_set:
                raise ValueError("DEFAULT_RETAINED_NOT_BASELINE: " + str(cid))
        elif record.get("status") != "passed":
            raise ValueError("DEFAULT_NONPASSED_SOURCE: " + str(cid))
    return {
        "schema_version": 1,
        "kind": "legado-default-artifact-check",
        "complete": True,
        "files": list(DEFAULT_PUBLISH_FILES),
        "count": len(export),
        "sha256": export_sha,
        "base_count": len(baseline_export),
        "existing_stock_preserved": True,
        "existing_stock_count": len(baseline_ids),
        "new_source_count": max(0, len(new_ids) - len(baseline_ids)),
    }


def _emit_github_output(path: Path | None, values: dict[str, str]) -> None:
    if path is None:
        return
    with Path(path).open("a", encoding="utf-8", newline="\n") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    prep = sub.add_parser("prepare-snapshot", help="prepare filtered candidate extension snapshot")
    prep.add_argument("--base-dir", type=Path, default=Path("."))
    prep.add_argument("--base-snapshot", type=Path, required=True)
    prep.add_argument("--source-export", type=Path, required=True)
    prep.add_argument("--source-meta", type=Path, required=True)
    prep.add_argument("--kind", choices=CANDIDATE_KINDS, required=True)
    prep.add_argument("--out-snapshot", type=Path, required=True)
    prep.add_argument("--manifest", type=Path, required=True)
    prep.add_argument("--history-coverage", type=Path)
    prep.add_argument("--history-recovery", type=Path)
    prep.add_argument("--candidates-only", action="store_true",
                      help="only append selected new candidates as an independent snapshot (split validation)")

    merge = sub.add_parser("merge-sources", help="collect weekly/monthly sources with origin records")
    merge.add_argument("--output-dir", type=Path, required=True)
    merge.add_argument("--manifest", type=Path, required=True)
    merge.add_argument("--source-kind", action="append", default=[])
    merge.add_argument("--source-export", action="append", default=[])
    merge.add_argument("--source-meta", action="append", default=[])

    recover = sub.add_parser("recover-history", help="recover non-current rules from locally tracked git history")
    recover.add_argument("--base-dir", type=Path, default=Path("."))
    recover.add_argument("--base-snapshot", type=Path, required=True)
    recover.add_argument("--default-export", type=Path, required=True)
    recover.add_argument("--default-meta", type=Path, required=True)
    recover.add_argument("--output-dir", type=Path, required=True)
    recover.add_argument("--report", type=Path, required=True)

    hist = sub.add_parser("history-coverage", help="write sanitized partial-coverage monthly report")
    hist.add_argument("--base-dir", type=Path, default=Path("."))
    hist.add_argument("--base-snapshot", type=Path, required=True)
    hist.add_argument("--source-export", type=Path, required=True)
    hist.add_argument("--source-meta", type=Path, required=True)
    hist.add_argument("--output", type=Path, required=True)
    hist.add_argument("--manifest", type=Path)

    verify = sub.add_parser("verify-default-artifacts", help="require complete default-86 artifact set")
    verify.add_argument("--source-dir", type=Path, required=True)
    verify.add_argument("--base-dir", type=Path, default=Path("."))
    verify.add_argument("--output", type=Path)

    args = parser.parse_args(argv)
    if args.command == "prepare-snapshot":
        history_recovery = None
        if args.history_recovery is not None:
            history_recovery = json.loads(Path(args.history_recovery).read_text("utf-8"))
        snapshot, manifest = prepare_candidate_extension(
            args.base_snapshot, args.source_export, args.source_meta, args.kind,
            history_recovery=history_recovery, candidates_only=args.candidates_only,
        )
        args.out_snapshot.parent.mkdir(parents=True, exist_ok=True)
        args.out_snapshot.write_bytes(_json_bytes(snapshot))
        _write_json(args.manifest, manifest)
        if args.history_coverage is not None:
            _write_json(args.history_coverage, history_coverage_report(args.base_dir, manifest))
        print(json.dumps({k: manifest[k] for k in ("kind", "snapshot_mode", "base_total_sources", "candidate_count", "total_sources", "snapshot_sha256", "rejected_reasons")}, ensure_ascii=False, indent=2))
        return 0
    if args.command == "merge-sources":
        if not (len(args.source_kind) == len(args.source_export) == len(args.source_meta)):
            raise ValueError("merge-sources flags must be supplied in matching groups")
        source_packages = []
        for kind, export_path, meta_path in zip(args.source_kind, args.source_export, args.source_meta):
            sources = json.loads(Path(export_path).read_text("utf-8"))
            meta_doc = json.loads(Path(meta_path).read_text("utf-8"))
            items = meta_doc.get("items") if isinstance(meta_doc, dict) else None
            if not isinstance(sources, list) or not isinstance(items, list):
                raise ValueError("CANDIDATE_SOURCE_INVALID")
            source_packages.append({"kind": kind, "sources": sources, "items": items})
        combined_sources, combined_items, combined_meta, manifest = merge_candidate_sources(source_packages)
        output_dir = Path(args.output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "export.json").write_bytes(_json_bytes(combined_sources))
        (output_dir / "meta.json").write_bytes(_json_bytes(combined_meta))
        _write_json(args.manifest, manifest)
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
        return 0
    if args.command == "recover-history":
        sources, items, meta_doc, report = recover_tracked_history(
            args.base_dir, args.base_snapshot, args.default_export, args.default_meta
        )
        output_dir = Path(args.output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "export.json").write_bytes(_json_bytes(sources))
        (output_dir / "meta.json").write_bytes(_json_bytes(meta_doc))
        _write_json(args.report, report)
        print(json.dumps({
            k: report[k]
            for k in (
                "status", "repo_git_available", "local_history_is_shallow",
                "tracked_rule_versions_scanned", "historical_recovered_source_rows",
                "repo_reproducible_source_rows_before_filter", "missing_reason",
            )
        }, ensure_ascii=False, indent=2))
        return 0
    if args.command == "history-coverage":
        manifest = None
        if args.manifest and args.manifest.is_file():
            manifest = json.loads(args.manifest.read_text("utf-8"))
        else:
            _, manifest = prepare_candidate_extension(
                args.base_snapshot, args.source_export, args.source_meta, "history"
            )
        report = history_coverage_report(args.base_dir, manifest)
        _write_json(args.output, report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.command == "verify-default-artifacts":
        result = verify_default_artifacts(args.source_dir, args.base_dir)
        if args.output:
            _write_json(args.output, result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
