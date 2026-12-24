#!/usr/bin/env python3
"""Offline-testable orchestration helpers for the Legado #303 automation candidate.

This module intentionally does not perform any network, Android, git push or
publish side effects.  It provides:

* Beijing-time schedule planning (daily full, Saturday incremental, monthly
  history recheck, merged and de-duplicated per calendar day);
* frozen-history availability preflight (fail-closed reporting);
* full-result merge preparation for the in-use complete snapshot, including
  checksum, README and sanitized report updates;
* publish guards: default-branch only, fixed whitelist, optimistic base SHA
  conflict protection;
* strict candidate extraction for the existing public-feed channel.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import legado_candidates  # noqa: E402
import legado_full  # noqa: E402
import md3_pilot  # noqa: E402

BEIJING_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")
SCHEDULE_CRON_UTC = "17 19 * * *"  # 03:17 Asia/Shanghai next calendar day
DEFAULT_BRANCH = "refs/heads/main"
TRIAL_BRANCH = "refs/heads/ci/md3-automation-trial"

FULL_SNAPSHOT = "dist/refresh-20261220/legado-free-text-sources.json"
FULL_CHECKSUM = "dist/refresh-20261220/SHA256SUMS.txt"
FULL_README = "dist/refresh-20261220/README.md"
FULL_REPORT_JSON = "reports/legado-full-report.json"
FULL_REPORT_MD = "reports/legado-full-report.md"
FULL_PUBLISH_FILES = (
    FULL_SNAPSHOT,
    FULL_CHECKSUM,
    FULL_README,
    FULL_REPORT_JSON,
    FULL_REPORT_MD,
)

DEFAULT_PUBLISH_FILES = (
    "dist/legado-free-text-sources.json",
    "dist/legado-free-text-sources.meta.json",
    "SITES.md",
    "reports/verified_sources.json",
    "reports/verification_report.md",
    "reports/export_validation.json",
    "reports/public_feeds.json",
)
PUBLISH_WHITELIST = FULL_PUBLISH_FILES + DEFAULT_PUBLISH_FILES
PROTECTED_DEFAULT_PATHS = (
    "dist/legado-free-text-sources.json",
    "dist/legado-free-text-sources.meta.json",
    "SITES.md",
)

TASK_ORDER = ("full", "weekly_incremental", "monthly_history")
TASK_JOBS = {
    "full": "full-validation",
    "weekly_incremental": "weekly-incremental",
    "monthly_history": "monthly-history",
}

HISTORY_REQUIRED_PATHS = (
    "reports/verification_results.json",
    "cache/retry-jobs-v3.json",
    "cache/retry-results-v3.jsonl",
    "cache/retry-home-v3.json",
    "cache/probe/luanmuc_books.bin",
    "cache/probe/speauty_active.bin",
    "cache/probe/orokapei_legado.bin",
    "cache/probe/suwa_all.bin",
    "cache/probe/suwa_bili.bin",
    "cache/probe/suwa_fanqie.bin",
    "cache/probe/entr0pia_bookSource.bin",
    "cache/discovery/aoaostar_full.bin",
    "cache/discovery/extracted_sources.json",
)
HISTORY_AGGREGATE_ONLY = (
    "reports/retry_summary.json",
    "reports/retry_expanded.json",
    "reports/verified_sources.json",
)
HISTORY_NOTES = (
    "公开仓库只包含聚合统计 reports/retry_summary.json、reports/retry_expanded.json、"
    "默认 86 条精简 reports/verified_sources.json 和 211 条快照；"
    "retry_sources.py --prepare 所需的冻结逐候选 reports/verification_results.json、"
    "cache/probe 原始候选、cache/discovery/extracted_sources.json 以及 "
    "retry-jobs-v3.json/retry-results-v3.jsonl/retry-home-v3.json 未入库。"
    "缺少这些数据时月度历史复查明确标记 blocked，绝不伪造复查结果或改动订阅。"
)

README_BEGIN = "<!-- LEGADO-AUTO-BEGIN -->"
README_END = "<!-- LEGADO-AUTO-END -->"


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_json_bytes(value))


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_path(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def parse_utc(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc).replace(microsecond=0)
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError("UTC timestamp must include an explicit timezone")
    return parsed.astimezone(timezone.utc).replace(microsecond=0)


def beijing_time(now_utc: datetime) -> datetime:
    if now_utc.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware")
    return now_utc.astimezone(BEIJING_TZ)


def merge_due_tasks(tasks: list[str] | tuple[str, ...]) -> list[str]:
    """De-duplicate tasks and return them in deterministic execution order."""
    unknown = [task for task in tasks if task not in TASK_ORDER]
    if unknown:
        raise ValueError(f"unknown automation task: {unknown[0]}")
    present = set(tasks)
    return [task for task in TASK_ORDER if task in present]


def build_schedule_plan(now_utc: datetime | str | None = None) -> dict[str, Any]:
    """Compute all due tasks for one Beijing calendar day as a single merged run."""
    moment = parse_utc(now_utc) if isinstance(now_utc, str) or now_utc is None else now_utc.astimezone(timezone.utc)
    local = beijing_time(moment)
    due = ["full"]
    if local.weekday() == 5:  # Saturday in Asia/Shanghai
        due.append("weekly_incremental")
    if local.day == 1:  # default monthly recheck day, Beijing calendar
        due.append("monthly_history")
    task_ids = merge_due_tasks(due)
    return {
        "schema_version": 1,
        "kind": "legado-automation-plan",
        "schedule_cron_utc": SCHEDULE_CRON_UTC,
        "timezone": "Asia/Shanghai",
        "now_utc": moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "beijing_time": local.isoformat(timespec="seconds"),
        "beijing_date": local.strftime("%Y-%m-%d"),
        "run_key": local.strftime("%Y%m%d"),
        "weekday": local.weekday(),
        "is_saturday": local.weekday() == 5,
        "is_month_day_1": local.day == 1,
        "task_ids": task_ids,
        "tasks": [
            {"id": task, "job": TASK_JOBS[task], "once_per_day": True}
            for task in task_ids
        ],
        "merged_same_day": len(task_ids) > 1,
        "deduplicated": len(due) != len(set(due)),
        "publish_requires_default_branch": True,
    }


def history_status(base_dir: Path) -> dict[str, Any]:
    """Report whether the frozen historical dataset needed by retry tools exists."""
    base_dir = Path(base_dir)
    present = [rel for rel in HISTORY_REQUIRED_PATHS if (base_dir / rel).is_file()]
    missing = [rel for rel in HISTORY_REQUIRED_PATHS if not (base_dir / rel).is_file()]
    aggregate_present = [rel for rel in HISTORY_AGGREGATE_ONLY if (base_dir / rel).is_file()]
    available = not missing
    return {
        "schema_version": 1,
        "kind": "legado-history-preflight",
        "available": available,
        "status": "available" if available else "blocked",
        "blocked_reason": None if available else "HISTORY_FROZEN_DATA_UNAVAILABLE",
        "required_paths": list(HISTORY_REQUIRED_PATHS),
        "present_required": present,
        "missing_required": missing,
        "aggregate_only_present": aggregate_present,
        "safe_to_mutate_subscription": False if not available else True,
        "notes": list(HISTORY_NOTES),
    }


def _update_readme(
    existing: str,
    report: dict[str, Any],
    snapshot_sha: str,
    candidate_summary: dict[str, Any] | None = None,
) -> str:
    network = report["network_groups"]
    reading = report["reading_status_counts"]
    lines = [
        README_BEGIN,
        "## 自动更新状态（自动生成）",
        "",
        "- 清单路径：`dist/refresh-20261220/legado-free-text-sources.json`（在用完整版，独立于默认 86 条入口）",
        f"- 最近完整验证时间：`{report.get('generated_at')}`；上游提交：`{report.get('upstream_commit')}`",
        f"- 书源总数：{report['total_sources']}；已运行：{report['ran_sources']}；"
        f"规则拒绝（保留供复核）：{report['rejected_verified']}；批次数：{report['batch_count']}",
        f"- 文件 SHA-256：`{snapshot_sha}`",
        f"- 网络分组（与阅读状态分开）：网络可达 {network.get('网络可达', 0)}；"
        f"网络异常 {network.get('网络异常', 0)}；未判定 {network.get('未判定', 0)}",
        f"- 阅读状态：{'；'.join(f'{k} {v}' for k, v in reading.items()) or '无'}",
    ]
    if candidate_summary:
        lines.append(
            f"- 本周/月度候选增入：{candidate_summary.get('accepted_total', 0)} 条（仅阅读 PASS）；"
            f"旧源保留 {candidate_summary.get('base_total_sources', report['total_sources'])} 条"
        )
    lines.extend([
        "- 说明：仅按当次明确网络结论替换自动网络标签；未测/未判定不追加；"
        "规则拒绝条目原文保留供复核；本地导入 JSON 含规则，不进入 CI 制品或日志。",
        "- 脱敏报告：[reports/legado-full-report.md](../../reports/legado-full-report.md) 与 "
        "[reports/legado-full-report.json](../../reports/legado-full-report.json)",
        README_END,
    ])
    section = "\n".join(lines)
    if README_BEGIN in existing and README_END in existing:
        start = existing.index(README_BEGIN)
        end = existing.index(README_END, start) + len(README_END)
        prefix, suffix = existing[:start], existing[end:]
        return prefix + section + suffix
    stripped = existing.rstrip("\n")
    return (stripped + "\n\n" + section + "\n") if stripped else section + "\n"


def _auto_tag_invariants(items: list[Any]) -> None:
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


def _validate_base_gate_and_results(
    base_sha: str,
    snapshot: list[Any],
    results_path: Path,
    gate_path: Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not Path(gate_path).is_file():
        raise ValueError("FULL_GATE_MISSING")
    gate = json.loads(Path(gate_path).read_text("utf-8"))
    if not isinstance(gate, dict) or gate.get("ok") is not True:
        raise ValueError("FULL_GATE_FAILED")
    if gate.get("errors"):
        raise ValueError("FULL_GATE_FAILED")
    if not Path(results_path).is_file():
        raise ValueError("FULL_RESULTS_MISSING")
    results = json.loads(Path(results_path).read_text("utf-8"))
    if not isinstance(results, dict):
        raise ValueError("FULL_RESULTS_INVALID")
    if gate.get("snapshot_sha256") != base_sha:
        raise ValueError("FULL_GATE_SNAPSHOT_MISMATCH")
    if gate.get("upstream_commit") != results.get("upstream_commit"):
        raise ValueError("FULL_GATE_UPSTREAM_MISMATCH")
    for field in (
        "total_sources",
        "eligible_sources",
        "rejected_sources",
        "batch_count",
        "network_groups",
    ):
        if gate.get(field) != results.get(field):
            raise ValueError(f"FULL_GATE_RESULTS_MISMATCH: {field}")
    # Validate the base full result document shape before any extension.
    base_merged, base_report = legado_full.merge_results(snapshot, base_sha, results)
    if len(base_merged) != len(snapshot):
        raise ValueError("FULL_MERGE_CHANGED_SOURCE_COUNT")
    if md3_pilot._scan_summary(base_report):
        raise ValueError("FULL_REPORT_NOT_SANITIZED")
    return results, gate


def prepare_publish_candidate(
    base_dir: Path,
    results_path: Path,
    gate_path: Path,
    out_dir: Path,
    expected_base_sha: str | None = None,
    candidate_packages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Re-merge sanitized full results and write fixed-whitelist candidate files.

    The candidate directory is separate from the checkout; nothing in base_dir
    is modified.  Any missing gate, failed gate, hash mismatch, incomplete
    result document or forbidden field mutation fails closed.  Optional
    candidate packages (weekly/monthly official-engine runs) add only reading
    PASS candidates after binding rules, manifest, results and gate by hash.
    """
    base_dir = Path(base_dir).resolve()
    out_dir = Path(out_dir).resolve()
    snapshot_path = base_dir / FULL_SNAPSHOT
    checksum_path = base_dir / FULL_CHECKSUM
    if not snapshot_path.is_file():
        raise ValueError("FULL_SNAPSHOT_MISSING")
    raw = snapshot_path.read_bytes()
    base_sha = _sha256_bytes(raw)
    if expected_base_sha is not None and base_sha != expected_base_sha:
        raise ValueError("FULL_SNAPSHOT_BASE_SHA_MISMATCH")
    if not checksum_path.is_file():
        raise ValueError("FULL_CHECKSUM_MISSING")
    checksum_fields = checksum_path.read_text("utf-8").split()
    if not checksum_fields or checksum_fields[0] != base_sha:
        raise ValueError("FULL_CHECKSUM_BASE_MISMATCH")
    snapshot = json.loads(raw.decode("utf-8"))
    if not isinstance(snapshot, list):
        raise ValueError("FULL_SNAPSHOT_NOT_ARRAY")

    results, _base_gate = _validate_base_gate_and_results(base_sha, snapshot, results_path, gate_path)
    candidate_summary = None
    if candidate_packages:
        validated = []
        for package in candidate_packages:
            validated.append(
                legado_candidates.validate_candidate_package(
                    snapshot_path,
                    Path(package["source_export"]),
                    Path(package["source_meta"]),
                    package["kind"],
                    Path(package["manifest"]),
                    Path(package["results"]),
                    Path(package["gate"]),
                )
            )
        extended_snapshot, extended_results, candidate_summary = legado_candidates.combine_candidate_results(
            snapshot, results, validated
        )
        final_snapshot = extended_snapshot
        extended_sha = candidate_summary["extended_snapshot_sha256"]
        merged, report = legado_full.merge_results(final_snapshot, extended_sha, extended_results)
        if len(merged) != len(final_snapshot):
            raise ValueError("FULL_MERGE_CHANGED_SOURCE_COUNT")
    else:
        merged, report = legado_full.merge_results(snapshot, base_sha, results)
        if len(merged) != len(snapshot):
            raise ValueError("FULL_MERGE_CHANGED_SOURCE_COUNT")
    _auto_tag_invariants(merged)
    if md3_pilot._scan_summary(report):
        raise ValueError("FULL_REPORT_NOT_SANITIZED")
    merged_bytes = json.dumps(merged, ensure_ascii=False, indent=2).encode("utf-8")
    merged_sha = _sha256_bytes(merged_bytes)

    out_dir.mkdir(parents=True, exist_ok=True)
    target_snapshot = out_dir / FULL_SNAPSHOT
    target_snapshot.parent.mkdir(parents=True, exist_ok=True)
    target_snapshot.write_bytes(merged_bytes)
    (out_dir / FULL_CHECKSUM).parent.mkdir(parents=True, exist_ok=True)
    (out_dir / FULL_CHECKSUM).write_text(
        f"{merged_sha}  legado-free-text-sources.json\n", encoding="utf-8", newline="\n"
    )
    readme_path = base_dir / FULL_README
    existing_readme = readme_path.read_text("utf-8") if readme_path.is_file() else ""
    (out_dir / FULL_README).write_text(
        _update_readme(existing_readme, report, merged_sha, candidate_summary),
        encoding="utf-8", newline="\n",
    )
    _write_json(out_dir / FULL_REPORT_JSON, report)
    (out_dir / FULL_REPORT_MD).parent.mkdir(parents=True, exist_ok=True)
    (out_dir / FULL_REPORT_MD).write_text(
        legado_full._report_markdown(report), encoding="utf-8", newline="\n"
    )
    manifest = {
        "schema_version": 1,
        "kind": "legado-publish-manifest",
        "snapshot_path": FULL_SNAPSHOT,
        "snapshot_sha256_before": base_sha,
        "snapshot_sha256_after": merged_sha,
        "import_sha256": report["import_sha256"],
        "total_sources": report["total_sources"],
        "base_total_sources": len(snapshot),
        "ran_sources": report["ran_sources"],
        "rejected_sources": report["rejected_verified"],
        "batch_count": report["batch_count"],
        "network_groups": report["network_groups"],
        "reading_failed_reachable": report["reading_failed_reachable"],
        "reading_status_counts": report["reading_status_counts"],
        "classification_counts": report["classification_counts"],
        "generated_at": report["generated_at"],
        "candidate_summary": candidate_summary,
        "changed_files": list(FULL_PUBLISH_FILES),
        "publish_allowed": False,
        "publish_note": "manifest only; publication requires default-branch publish guard and push step",
    }
    _write_json(out_dir / "publish-manifest.json", manifest)
    return manifest


def apply_prepared_candidate(prepared_dir: Path, base_dir: Path) -> list[str]:
    """Copy only fixed-whitelist prepared files into a checkout; never other files."""
    prepared_dir = Path(prepared_dir).resolve()
    base_dir = Path(base_dir).resolve()
    written = []
    for rel in FULL_PUBLISH_FILES:
        source = prepared_dir / rel
        if not source.is_file():
            raise ValueError(f"PUBLISH_PREPARED_FILE_MISSING: {rel}")
        target = base_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        written.append(rel)
    for manifest_name in ("publish-manifest.json",):
        if not (prepared_dir / manifest_name).is_file():
            raise ValueError(f"PUBLISH_MANIFEST_MISSING: {manifest_name}")
    return written


def verify_publish_guard(
    *,
    base_sha: str,
    remote_sha: str,
    branch: str,
    changed_files: list[str] | tuple[str, ...],
    expected_groups: list[str] | tuple[str, ...] = ("full",),
    trial: bool = False,
) -> dict[str, Any]:
    """Fail-closed publish guard: branch, concurrent version conflict, whitelist."""
    normalized_branch = branch.removeprefix("refs/heads/")
    if trial:
        if normalized_branch != "ci/md3-automation-trial":
            raise ValueError("PUBLISH_TRIAL_BRANCH_REJECTED")
    elif normalized_branch != "main":
        raise ValueError("PUBLISH_DEFAULT_BRANCH_ONLY")
    if not base_sha or not remote_sha:
        raise ValueError("PUBLISH_SHA_MISSING")
    if not trial and base_sha != remote_sha:
        raise ValueError("PUBLISH_VERSION_CONFLICT_RETAIN_LAST")
    changed = [rel.replace("\\", "/") for rel in changed_files]
    if len(changed) != len(set(changed)):
        raise ValueError("PUBLISH_DUPLICATE_CHANGED_FILE")
    if not changed:
        return {
            "schema_version": 1,
            "kind": "legado-publish-guard",
            "ok": True,
            "publish_allowed": False,
            "reason": "NO_CHANGES",
            "branch": normalized_branch,
            "base_sha": base_sha,
            "remote_sha": remote_sha,
            "changed_files": [],
            "trial": trial,
        }
    forbidden = [rel for rel in changed if rel not in PUBLISH_WHITELIST]
    if forbidden:
        raise ValueError("PUBLISH_WHITELIST_VIOLATION: " + ",".join(forbidden))
    full_group = [rel for rel in FULL_PUBLISH_FILES if rel in changed]
    default_group = [rel for rel in changed if rel in DEFAULT_PUBLISH_FILES]
    if full_group and len(full_group) != len(FULL_PUBLISH_FILES):
        raise ValueError("PUBLISH_FULL_GROUP_INCOMPLETE")
    for group in expected_groups:
        if group == "full" and not full_group:
            raise ValueError("PUBLISH_FULL_GROUP_MISSING")
        if group == "weekly" and not default_group:
            raise ValueError("PUBLISH_WEEKLY_GROUP_MISSING")
        if group not in ("full", "weekly"):
            raise ValueError("PUBLISH_EXPECTED_GROUP_UNKNOWN")
    return {
        "schema_version": 1,
        "kind": "legado-publish-guard",
        "ok": True,
        "publish_allowed": not trial,
        "reason": "DRY_RUN_TRIAL_ONLY" if trial else "GUARD_PASSED",
        "branch": normalized_branch,
        "base_sha": base_sha,
        "remote_sha": remote_sha,
        "changed_files": changed,
        "expected_groups": list(expected_groups),
        "trial": trial,
    }


def strict_web_candidates(base_dir: Path) -> dict[str, Any]:
    """Select public-feed candidates that satisfy the existing strict gates.

    The review file is produced by tools/web_sources.py verify_new(), which uses
    the same verifier, female/non-text filter and same-site best selection as the
    default export.  This helper re-checks the invariant fields before returning
    candidate IDs for the existing web_sources.py --merge entry point.
    """
    from legado_audit.genre_filter import apply_filter
    from legado_audit.publication import endpoints, excluded, select as publication_select
    from legado_audit.sites import site_key

    root = Path(base_dir)
    review_path = root / "cache/web/review.json"
    meta_path = root / "dist/legado-free-text-sources.meta.json"
    if not review_path.is_file():
        return {"available": False, "reason": "WEB_REVIEW_CACHE_MISSING", "approved": [], "rejected": []}
    review = json.loads(review_path.read_text("utf-8"))
    meta = json.loads(meta_path.read_text("utf-8"))
    seen = {
        key
        for item in meta.get("items", [])
        for key in endpoints(item) | {site_key(item.get("bookSourceUrl") or "")}
    }
    approved: list[str] = []
    rejected: list[dict[str, Any]] = []
    rows = review.get("rows") or []
    if not isinstance(rows, list):
        return {"available": False, "reason": "WEB_REVIEW_INVALID", "approved": [], "rejected": []}
    # Re-run the existing publication selector over all rows as a final gate.
    pairs = []
    for pair in rows:
        if not (isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], dict) and isinstance(pair[1], dict)):
            continue
        pairs.append((pair[0], pair[1]))
    records = [
        {
            "candidate_id": item.get("candidate_id"),
            "name": source.get("bookSourceName"),
            "status": "passed",
            "evidence": item.get("evidence"),
        }
        for source, item in pairs
    ]
    selected, _ = publication_select(pairs, records) if pairs else ([], 0)
    selected_ids = {item.get("candidate_id") for _, item in selected}
    for source, item in pairs:
        cid = item.get("candidate_id")
        evidence = item.get("evidence") or {}
        keys = endpoints(item) | {site_key(source.get("bookSourceUrl") or "")}
        samples = evidence.get("samples") or []
        indices = evidence.get("sampled_indices") or []
        reason = None
        if cid not in selected_ids:
            reason = "PUBLICATION_SELECT_GATE"
        elif cid in seen:
            reason = "EXISTING_SITE"
        elif keys & seen or len(endpoints(item)) != 1 or "" in endpoints(item):
            reason = "SITE_OR_ENDPOINT_CONFLICT"
        elif excluded(source, item) or apply_filter(source, item).get("action") != "keep":
            reason = "FEMALE_OR_NON_TEXT_FILTER"
        elif len(samples) < 2 or not all(sample.get("ok") for sample in samples):
            reason = "READING_SAMPLES_NOT_OK"
        elif len(indices) < 2 or indices[-1] <= indices[0]:
            reason = "LATE_CHAPTER_NOT_SAMPLED"
        elif len({sample.get("sha256") for sample in samples}) < 2:
            reason = "READING_SAMPLES_NOT_DISTINCT"
        elif len({sample.get("final_url") for sample in samples}) < 2:
            reason = "READING_URLS_NOT_DISTINCT"
        if reason:
            rejected.append({"candidate_id": cid, "reason": reason})
            continue
        approved.append(cid)
        seen.update(keys)
    return {
        "available": True,
        "reviewed": len(pairs),
        "approved": approved,
        "rejected": rejected,
        "statistics": review.get("statistics"),
    }


def _synthetic_full_results(
    snapshot: list[Any],
    snapshot_sha256: str,
    *,
    fail_candidate_indices: set[int] | None = None,
    upstream_commit: str = "8cd66ced42bb8452ae811859b49bcd8c62be4049",
    seed: str = "20261224",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build a valid sanitized result document for offline trial simulations.

    It never evaluates any book source rule; it only exercises the merge,
    candidate-acceptance and publish guards with deterministic PASS/rejected
    metadata.  Rejected entries use the real rejection_reasons() code path.
    """
    fail_candidate_indices = fail_candidate_indices or set()
    entries: list[dict[str, Any]] = []
    network_groups = {legado_full.GROUP_REACHABLE: 0, legado_full.GROUP_ABNORMAL: 0, legado_full.UNJUDGED: 0}
    batch_ids: set[str] = set()
    ran = rejected = 0
    for index, source in enumerate(snapshot):
        if md3_pilot._eligible(source) is not True:
            reasons = legado_full.rejection_reasons(source)
            rejected += 1
            entries.append({
                "snapshot_index": index,
                "state": "REJECTED",
                "batch_id": None,
                "network_verdict": None,
                "network_reason": "NOT_ELIGIBLE",
                "reading_status": None,
                "classification": None,
                "path_verified": None,
                "reason_codes": list(reasons),
            })
            continue
        entry_name, explore_url = md3_pilot._choose_entry(source)
        mode, _ = md3_pilot._mode_for_entry(source, entry_name, explore_url)
        failed = index in fail_candidate_indices
        case = {
            "id": "sample_1",
            "kind": "sample",
            "planned_entry": entry_name,
            "planned_mode": mode,
            "entry": entry_name,
            "mode": mode,
            "observed_modes": [mode],
            "verification": "UNVERIFIED" if failed else "VERIFIED",
            "path_verified": not failed,
            "status": "UNVERIFIED" if failed else "PASS",
            "classification": "PATH_UNVERIFIED" if failed else "OK",
            "stage": entry_name if failed else "content",
            "duration_ms": 100,
        }
        verdict, reason = legado_full.network_verdict(case)
        ran += 1
        batch_ids.add("batch_001")
        network_groups[verdict or legado_full.UNJUDGED] += 1
        entries.append({
            "snapshot_index": index,
            "state": "RAN",
            "batch_id": "batch_001",
            "network_verdict": verdict,
            "network_reason": reason,
            "reading_status": case["status"],
            "classification": case["classification"],
            "path_verified": case["path_verified"],
            "case": case,
        })
    generated_at = "2026-12-24T00:00:00+08:00"
    results_doc = {
        "schema_version": 1,
        "kind": legado_full.FULL_RESULTS_KIND,
        "generated_at": generated_at,
        "snapshot_sha256": snapshot_sha256,
        "seed": seed,
        "upstream_commit": upstream_commit,
        "total_sources": len(snapshot),
        "eligible_sources": ran,
        "rejected_sources": rejected,
        "batch_count": len(batch_ids),
        "network_groups": network_groups,
        "batches": [],
        "results": entries,
    }
    gate = {
        "ok": True,
        "errors": [],
        "phase": "full",
        "snapshot_sha256": snapshot_sha256,
        "upstream_commit": upstream_commit,
        "total_sources": len(snapshot),
        "eligible_sources": ran,
        "rejected_sources": rejected,
        "batch_count": len(batch_ids),
        "ran_sources": ran,
        "rejected_verified": rejected,
        "network_groups": network_groups,
    }
    return results_doc, gate


def find_same_day_calendar_tick() -> str:
    """Return a real UTC tick whose Beijing date is both Saturday and day 1."""
    day = datetime(2027, 1, 1, tzinfo=BEIJING_TZ)
    for _ in range(800):
        if day.weekday() == 5 and day.day == 1:
            moment = day.replace(hour=3, minute=17).astimezone(timezone.utc)
            return moment.strftime("%Y-%m-%dT%H:%M:%SZ")
        day += timedelta(days=1)
    raise ValueError("no Saturday/day-1 date found")


def trial_simulate(base_dir: Path, now_utc: str | None = None) -> dict[str, Any]:
    """Offline end-to-end trial: merged schedule, candidate extension, PASS-only
    addition, simulated publish prepare and read-only trial guard."""
    base_dir = Path(base_dir).resolve()
    tick = now_utc or find_same_day_calendar_tick()
    plan = build_schedule_plan(tick)
    if plan["task_ids"] != ["full", "weekly_incremental", "monthly_history"]:
        raise ValueError("TRIAL_SIMULATION_TICK_MUST_HAVE_MERGED_TASKS")
    snapshot_path = base_dir / FULL_SNAPSHOT
    base_raw = snapshot_path.read_bytes()
    base_sha = _sha256_bytes(base_raw)
    base_snapshot = json.loads(base_raw.decode("utf-8"))
    base_anomalies = sum(1 for s in base_snapshot if md3_pilot._eligible(s) is not True)
    candidate_snapshot, candidate_manifest = legado_candidates.prepare_candidate_extension(
        snapshot_path, base_dir / legado_candidates.DEFAULT_EXPORT,
        base_dir / legado_candidates.DEFAULT_META, "weekly",
    )
    candidate_raw = legado_candidates._json_bytes(candidate_snapshot)
    candidate_sha = _sha256_bytes(candidate_raw)
    if candidate_sha != candidate_manifest["snapshot_sha256"]:
        raise ValueError("TRIAL_CANDIDATE_SHA_MISMATCH")
    base_len = len(base_snapshot)
    # Simulate one candidate failing reading (dropped) and all others PASS.
    fail_indices = {base_len} if len(candidate_snapshot) > base_len else set()
    candidate_results, candidate_gate = _synthetic_full_results(
        candidate_snapshot, candidate_sha, fail_candidate_indices=fail_indices
    )
    base_results, base_gate = _synthetic_full_results(base_snapshot, base_sha)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        paths = {
            "base_results": tmp / "base-results.json",
            "base_gate": tmp / "base-gate.json",
            "cand_results": tmp / "candidate-results.json",
            "cand_gate": tmp / "candidate-gate.json",
            "cand_manifest": tmp / "candidate-manifest.json",
        }
        _write_json(paths["base_results"], base_results)
        _write_json(paths["base_gate"], base_gate)
        _write_json(paths["cand_results"], candidate_results)
        _write_json(paths["cand_gate"], candidate_gate)
        _write_json(paths["cand_manifest"], candidate_manifest)
        out = tmp / "prepared"
        manifest = prepare_publish_candidate(
            base_dir,
            paths["base_results"],
            paths["base_gate"],
            out,
            expected_base_sha=base_sha,
            candidate_packages=[{
                "kind": "weekly",
                "source_export": base_dir / legado_candidates.DEFAULT_EXPORT,
                "source_meta": base_dir / legado_candidates.DEFAULT_META,
                "manifest": paths["cand_manifest"],
                "results": paths["cand_results"],
                "gate": paths["cand_gate"],
            }],
        )
        prepared_snapshot = json.loads((out / FULL_SNAPSHOT).read_text("utf-8"))
        prepared_anomalies = sum(1 for s in prepared_snapshot if md3_pilot._eligible(s) is not True)
        old_prefix_preserved = (
            [{k: v for k, v in s.items() if k != "bookSourceGroup"} for s in prepared_snapshot[:base_len]]
            == [{k: v for k, v in s.items() if k != "bookSourceGroup"} for s in base_snapshot]
        )
        guard = verify_publish_guard(
            base_sha=base_sha,
            remote_sha=base_sha,
            branch=TRIAL_BRANCH,
            changed_files=manifest["changed_files"],
            expected_groups=["full"],
            trial=True,
        )
        default_check = legado_candidates.verify_default_artifacts(base_dir, base_dir)
        if not old_prefix_preserved or prepared_anomalies != base_anomalies:
            raise ValueError("TRIAL_BASE_ANOMALIES_NOT_PRESERVED")
        if not guard["ok"] or guard["publish_allowed"] or guard["reason"] != "DRY_RUN_TRIAL_ONLY":
            raise ValueError("TRIAL_GUARD_NOT_READ_ONLY")
        summary = {
            "schema_version": 1,
            "kind": "legado-trial-simulation",
            "now_utc": tick,
            "schedule_task_ids": plan["task_ids"],
            "schedule_merged_same_day": plan["merged_same_day"],
            "schedule_unique_tasks": len(set(plan["task_ids"])) == len(plan["task_ids"]),
            "base_total_sources": base_len,
            "candidate_count": candidate_manifest["candidate_count"],
            "candidate_failed_dropped": len(fail_indices),
            "accepted_total": (manifest.get("candidate_summary") or {}).get("accepted_total", 0),
            "published_total_sources": manifest["total_sources"],
            "base_anomalies_preserved": prepared_anomalies,
            "old_prefix_non_group_fields_preserved": old_prefix_preserved,
            "publish_guard": guard,
            "publish_allowed": guard["publish_allowed"],
            "default_artifact_check": default_check,
            "repo_snapshot_unchanged": _sha256_bytes(snapshot_path.read_bytes()) == base_sha,
            "simulated_manifest": manifest,
        }
        return summary


def _emit_github_output(path: Path | None, values: dict[str, str]) -> None:
    if path is None:
        return
    with Path(path).open("a", encoding="utf-8", newline="\n") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    plan_parser = sub.add_parser("plan", help="build merged daily/scheduled task plan")
    plan_parser.add_argument("--now-utc", default="", help="ISO timestamp with timezone; default now")
    plan_parser.add_argument("--output", type=Path, required=True)
    plan_parser.add_argument("--github-output", type=Path)

    history_parser = sub.add_parser("history-status", help="check frozen history availability")
    history_parser.add_argument("--base-dir", type=Path, default=Path("."))
    history_parser.add_argument("--output", type=Path, required=True)
    history_parser.add_argument("--require", action="store_true", help="exit 3 when unavailable")

    prep_parser = sub.add_parser("publish-prepare", help="prepare fixed-whitelist full publish candidate")
    prep_parser.add_argument("--base-dir", type=Path, required=True)
    prep_parser.add_argument("--results", type=Path, required=True)
    prep_parser.add_argument("--gate", type=Path, required=True)
    prep_parser.add_argument("--out-dir", type=Path, required=True)
    prep_parser.add_argument("--expected-base-sha", default="")
    for flag in (
        "--candidate-results", "--candidate-gate", "--candidate-manifest",
        "--candidate-source-export", "--candidate-source-meta", "--candidate-kind",
    ):
        prep_parser.add_argument(flag, action="append", default=[])

    trial_parser = sub.add_parser("trial-simulate", help="offline merged-schedule + candidate-to-publish dry run")
    trial_parser.add_argument("--base-dir", type=Path, default=Path("."))
    trial_parser.add_argument("--now-utc", default="")
    trial_parser.add_argument("--output", type=Path, required=True)

    apply_parser = sub.add_parser("publish-apply", help="copy prepared fixed-whitelist files into checkout")
    apply_parser.add_argument("--prepared-dir", type=Path, required=True)
    apply_parser.add_argument("--base-dir", type=Path, required=True)

    guard_parser = sub.add_parser("publish-guard", help="verify default branch, conflict and whitelist guard")
    guard_parser.add_argument("--base-sha", required=True)
    guard_parser.add_argument("--remote-sha", required=True)
    guard_parser.add_argument("--branch", required=True)
    guard_parser.add_argument("--changed-file", action="append", default=[])
    guard_parser.add_argument("--expected-group", action="append", default=[])
    guard_parser.add_argument("--trial", action="store_true")
    guard_parser.add_argument("--output", type=Path)

    web_parser = sub.add_parser("web-candidates", help="strictly select public-feed IDs for web_sources merge")
    web_parser.add_argument("--base-dir", type=Path, required=True)
    web_parser.add_argument("--output", type=Path, required=True)

    args = parser.parse_args(argv)
    if args.command == "plan":
        plan = build_schedule_plan(args.now_utc or None)
        _write_json(args.output, plan)
        _emit_github_output(
            args.github_output,
            {
                "run_key": plan["run_key"],
                "tasks": ",".join(plan["task_ids"]),
                "has_full": str(plan["task_ids"].count("full") == 1).lower(),
                "has_weekly": str("weekly_incremental" in plan["task_ids"]).lower(),
                "has_monthly": str("monthly_history" in plan["task_ids"]).lower(),
            },
        )
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    if args.command == "history-status":
        status = history_status(args.base_dir)
        _write_json(args.output, status)
        print(json.dumps(status, ensure_ascii=False, indent=2))
        if args.require and not status["available"]:
            return 3
        return 0
    if args.command == "publish-prepare":
        lists = (
            args.candidate_results, args.candidate_gate, args.candidate_manifest,
            args.candidate_source_export, args.candidate_source_meta, args.candidate_kind,
        )
        if any(lists) and len({len(x) for x in lists}) != 1:
            raise ValueError("candidate package flags must be supplied in matching groups")
        packages = [
            {
                "results": lists[0][idx],
                "gate": lists[1][idx],
                "manifest": lists[2][idx],
                "source_export": lists[3][idx],
                "source_meta": lists[4][idx],
                "kind": lists[5][idx],
            }
            for idx in range(len(lists[0]))
        ]
        manifest = prepare_publish_candidate(
            args.base_dir,
            args.results,
            args.gate,
            args.out_dir,
            expected_base_sha=args.expected_base_sha or None,
            candidate_packages=packages or None,
        )
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
        return 0
    if args.command == "trial-simulate":
        summary = trial_simulate(args.base_dir, args.now_utc or None)
        _write_json(args.output, summary)
        print(json.dumps({
            "kind": summary["kind"],
            "schedule_task_ids": summary["schedule_task_ids"],
            "base_total_sources": summary["base_total_sources"],
            "candidate_count": summary["candidate_count"],
            "accepted_total": summary["accepted_total"],
            "published_total_sources": summary["published_total_sources"],
            "publish_allowed": summary["publish_allowed"],
        }, ensure_ascii=False, indent=2))
        return 0
    if args.command == "publish-apply":
        written = apply_prepared_candidate(args.prepared_dir, args.base_dir)
        print(json.dumps({"written": written}, ensure_ascii=False, indent=2))
        return 0
    if args.command == "publish-guard":
        result = verify_publish_guard(
            base_sha=args.base_sha,
            remote_sha=args.remote_sha,
            branch=args.branch,
            changed_files=args.changed_file,
            expected_groups=args.expected_group or ["full"],
            trial=args.trial,
        )
        if args.output:
            _write_json(args.output, result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "web-candidates":
        result = strict_web_candidates(args.base_dir)
        _write_json(args.output, result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
