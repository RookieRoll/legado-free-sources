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
import shutil
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import legado_full  # noqa: E402
import md3_pilot  # noqa: E402
from legado_audit.genre_filter import apply_filter  # noqa: E402
from legado_audit.publication import endpoints, excluded, select as publication_select  # noqa: E402
from legado_audit.sites import site_key  # noqa: E402

REFERENCE_HISTORY_METADATA_TOTAL = 110624
REFERENCE_HISTORY_STATUS_COUNTS = {
    "duplicate": 40593,
    "unsupported": 29745,
    "failed": 27784,
    "rejected": 11270,
    "passed": 1232,
}
DEFAULT_EXPORT = "dist/legado-free-text-sources.json"
DEFAULT_META = "dist/legado-free-text-sources.meta.json"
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
) -> tuple[list[Any], dict[str, Any]]:
    """Build an extended-snapshot candidate list using existing strict gates.

    Steps mirror the default-list publication path: publication.select applies
    the female/non-text filter, legacy exclusions and same-site best selection;
    md3_pilot._eligible additionally enforces public URL, text-only, entry and
    credential/cookie/proxy restrictions.  Existing complete-snapshot sites and
    duplicates are rejected before the official Android engine sees the list.
    """
    if kind not in ("weekly", "history"):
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
        elif md3_pilot._eligible(source) is not True:
            reason = "NO_CREDENTIALS_OR_ENTRY_INELIGIBLE"
        elif len(endpoints(item)) != 1 or "" in endpoints(item):
            reason = "ENDPOINT_CONFLICT_OR_UNVERIFIED"
        else:
            evidence = item.get("evidence") or {}
            samples = evidence.get("samples") or []
            indices = evidence.get("sampled_indices") or []
            if (
                len(samples) < 2
                or not all(sample.get("ok") for sample in samples)
                or len(indices) < 2
                or indices[-1] <= indices[0]
                or len({sample.get("sha256") for sample in samples}) < 2
                or len({sample.get("final_url") for sample in samples}) < 2
            ):
                reason = "READING_EVIDENCE_INCOMPLETE"
        if reason:
            rejected.append({"candidate_id": cid, "reason": reason})
            continue
        candidates.append((copy.deepcopy(source), copy.deepcopy(item)))
        seen_keys.update(keys)
        seen_urls.add(url)

    candidate_snapshot = copy.deepcopy(base_snapshot) + [source for source, _ in candidates]
    candidate_meta = [
        {
            "candidate_id": _candidate_id(source, item, offset),
            "candidate_index": len(base_snapshot) + offset,
            "entry": md3_pilot._choose_entry(source)[0],
            "mode": md3_pilot._mode_for_entry(source, *md3_pilot._choose_entry(source))[0],
        }
        for offset, (source, item) in enumerate(candidates)
    ]
    candidate_raw = _json_bytes(candidate_snapshot)
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "kind": f"legado-candidate-{kind}",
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
            "dual reading evidence (early+late, distinct sha/url)",
        ],
    }
    if kind == "history":
        repo_rules = {
            (str(s.get("bookSourceUrl") or "").strip().lower(), str(s.get("bookSourceName") or ""))
            for s in list(base_snapshot) + list(export)
            if isinstance(s, dict)
        }
        anomalies = [s for s in base_snapshot if _is_historical_anomaly(s)]
        manifest["historical_coverage"] = {
            "coverage_scope": "repository_reproducible_rules_only",
            "partial_coverage": True,
            "reference_history_metadata_total": REFERENCE_HISTORY_METADATA_TOTAL,
            "reference_history_status_counts": REFERENCE_HISTORY_STATUS_COUNTS,
            "repo_reproducible_unique_rules": len(repo_rules),
            "repo_base_complete_rules": len(base_snapshot),
            "repo_default_rules": len(export),
            "repo_recoverable_candidates": len(candidates),
            "preserved_anomalies": len(anomalies),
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
    return candidate_snapshot, manifest


def _count_reasons(rows: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        reason = str(row.get("reason") or "UNKNOWN")
        counts[reason] = counts.get(reason, 0) + 1
    return dict(sorted(counts.items()))


def validate_candidate_package(
    base_snapshot_path: Path,
    source_export_path: Path,
    source_meta_path: Path,
    kind: str,
    manifest_path: Path,
    results_path: Path,
    gate_path: Path,
) -> dict[str, Any]:
    """Bind one candidate validation result back to its recomputed rules."""
    candidate_snapshot, recomputed = prepare_candidate_extension(
        base_snapshot_path, source_export_path, source_meta_path, kind
    )
    manifest = json.loads(Path(manifest_path).read_text("utf-8"))
    for field in (
        "schema_version",
        "kind",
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
    by_index = {entry["snapshot_index"]: entry for entry in results_doc["results"]}
    base_len = len(candidate_snapshot) - len(recomputed["candidates"])
    meta_by_index = {item["candidate_index"]: item for item in manifest.get("candidates", [])}
    accepted: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for offset in range(len(recomputed["candidates"])):
        index = base_len + offset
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
            })
    return {
        "kind": kind,
        "manifest": manifest,
        "candidate_sha256": candidate_sha,
        "base_len": base_len,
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
    # Validate internal consistency of the candidate default export set.
    export = json.loads((source_dir / DEFAULT_EXPORT).read_text("utf-8"))
    meta = json.loads((source_dir / DEFAULT_META).read_text("utf-8"))
    verified = json.loads((source_dir / "reports/verified_sources.json").read_text("utf-8"))
    validation = json.loads((source_dir / "reports/export_validation.json").read_text("utf-8"))
    if not isinstance(export, list) or len(export) != meta.get("count") or len(export) != len(meta.get("items") or []):
        raise ValueError("DEFAULT_EXPORT_META_MISMATCH")
    export_sha = _sha256_bytes((source_dir / DEFAULT_EXPORT).read_bytes())
    if verified.get("sha256") != export_sha or validation.get("sha256") not in (None, export_sha):
        raise ValueError("DEFAULT_VERIFIED_SHA_MISMATCH")
    if validation.get("count") != len(export) or validation.get("errors"):
        raise ValueError("DEFAULT_VALIDATION_INCOMPLETE")
    if not str((source_dir / "SITES.md").read_text("utf-8")).strip():
        raise ValueError("DEFAULT_SITES_EMPTY")
    baseline_export = json.loads((base_dir / DEFAULT_EXPORT).read_text("utf-8"))
    return {
        "schema_version": 1,
        "kind": "legado-default-artifact-check",
        "complete": True,
        "files": list(DEFAULT_PUBLISH_FILES),
        "count": len(export),
        "sha256": export_sha,
        "base_count": len(baseline_export),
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
    prep.add_argument("--kind", choices=("weekly", "history"), required=True)
    prep.add_argument("--out-snapshot", type=Path, required=True)
    prep.add_argument("--manifest", type=Path, required=True)
    prep.add_argument("--history-coverage", type=Path)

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
        snapshot, manifest = prepare_candidate_extension(
            args.base_snapshot, args.source_export, args.source_meta, args.kind
        )
        args.out_snapshot.parent.mkdir(parents=True, exist_ok=True)
        args.out_snapshot.write_bytes(_json_bytes(snapshot))
        _write_json(args.manifest, manifest)
        if args.history_coverage is not None:
            _write_json(args.history_coverage, history_coverage_report(args.base_dir, manifest))
        print(json.dumps({k: manifest[k] for k in ("kind", "base_total_sources", "candidate_count", "total_sources", "snapshot_sha256", "rejected_reasons")}, ensure_ascii=False, indent=2))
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
