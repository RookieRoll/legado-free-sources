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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from legado_audit.cache import artifact_safety_errors  # noqa: E402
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
            f"当日单次实测存量 {candidate_summary.get('tested_existing_count', candidate_summary.get('base_total_sources', report['total_sources']))} 条、"
            f"候选 {candidate_summary.get('tested_candidate_count', 0)} 条，丢弃 {candidate_summary.get('dropped_total', 0)} 条；"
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


_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_GATE_CONTEXT_KEYS = {
    "collection", "git_commit", "upstream_commit", "snapshot_sha256",
    "plan_sha256", "run_id", "run_attempt", "frozen_at",
}


def _validate_base_gate_and_results(
    base_sha: str,
    snapshot: list[Any],
    results_path: Path,
    gate_path: Path,
    expected_git_commit: str = "",
    expected_run_id: str = "",
    expected_run_attempt: str = "",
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
    shard_errors = legado_full.shard_gate_errors(gate)
    if shard_errors:
        raise ValueError("FULL_GATE_SHARDS_FAILED: " + ",".join(shard_errors))
    has_shards = "shards" in gate
    has_context = "context" in gate and gate.get("context") is not None
    if has_shards and not has_context:
        raise ValueError("FULL_GATE_CONTEXT_MISSING")
    if has_context and not has_shards:
        raise ValueError("FULL_GATE_SHARDS_MISSING")
    context = gate.get("context")
    if context is not None:
        if not isinstance(context, dict) or set(context) - _GATE_CONTEXT_KEYS:
            raise ValueError("FULL_GATE_CONTEXT_INVALID")
        if has_context and set(context) != _GATE_CONTEXT_KEYS:
            raise ValueError("FULL_GATE_CONTEXT_INVALID")
        if has_context and context.get("collection") != "base":
            raise ValueError("FULL_GATE_CONTEXT_COLLECTION_MISMATCH")
        if context.get("snapshot_sha256") != base_sha:
            raise ValueError("FULL_GATE_CONTEXT_SNAPSHOT_MISMATCH")
        if context.get("upstream_commit") != results.get("upstream_commit"):
            raise ValueError("FULL_GATE_CONTEXT_UPSTREAM_MISMATCH")
        if has_context and not (
            isinstance(context.get("git_commit"), str)
            and _SHA40_RE.fullmatch(context["git_commit"])
        ):
            raise ValueError("FULL_GATE_CONTEXT_GIT_COMMIT_MISMATCH")
        if expected_git_commit and context.get("git_commit") != expected_git_commit:
            raise ValueError("FULL_GATE_CONTEXT_GIT_COMMIT_MISMATCH")
        if has_context:
            run_id = str(context.get("run_id") or "")
            run_attempt = str(context.get("run_attempt") or "")
            if not run_id.isdigit() or not run_attempt.isdigit() or int(run_attempt) < 1:
                raise ValueError("FULL_GATE_CONTEXT_RUN_ID_MISMATCH")
            plan_sha = context.get("plan_sha256")
            if not isinstance(plan_sha, str) or not _DIGEST_RE.fullmatch(plan_sha):
                raise ValueError("FULL_GATE_CONTEXT_PLAN_MISMATCH")
            if not isinstance(context.get("frozen_at"), str) or not context["frozen_at"]:
                raise ValueError("FULL_GATE_CONTEXT_INVALID")
        if expected_run_id and str(context.get("run_id") or "") != str(expected_run_id):
            raise ValueError("FULL_GATE_CONTEXT_RUN_ID_MISMATCH")
        if expected_run_attempt and str(context.get("run_attempt") or "") != str(expected_run_attempt):
            raise ValueError("FULL_GATE_CONTEXT_RUN_ATTEMPT_MISMATCH")
        if has_shards:
            shards = gate.get("shards")
            if not isinstance(shards, dict):
                raise ValueError("FULL_GATE_SHARDS_FAILED")
            if shards.get("plan_sha256") != context.get("plan_sha256"):
                raise ValueError("FULL_GATE_SHARD_PLAN_MISMATCH")
            context_sha = shards.get("context_sha256")
            if not isinstance(context_sha, str) or not _DIGEST_RE.fullmatch(context_sha):
                raise ValueError("FULL_GATE_SHARD_CONTEXT_MISMATCH")
            apk_sha = shards.get("apk_manifest_sha256")
            if not isinstance(apk_sha, str) or not _DIGEST_RE.fullmatch(apk_sha):
                raise ValueError("FULL_GATE_SHARD_APK_MISMATCH")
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
    *,
    expected_run_id: str = "",
    expected_run_attempt: str = "",
    expected_git_commit: str = "",
    expected_seed: str = "",
    require_lightweight: bool = False,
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

    _raw_results = None
    if results_path is not None and Path(results_path).is_file():
        try:
            _raw_results = json.loads(Path(results_path).read_text("utf-8"))
        except (OSError, ValueError):
            _raw_results = None
    if isinstance(_raw_results, dict) and _raw_results.get("kind") == "legado-light-results":
        import legado_light  # local import avoids an import cycle at start-up
        if gate_path is None or not Path(gate_path).is_file():
            raise ValueError("LIGHT_GATE_MISSING")
        return legado_light.prepare_light_publish(
            base_dir, results_path, gate_path, out_dir,
            candidate_packages=candidate_packages,
            expected_base_sha=expected_base_sha,
            expected_run_id=expected_run_id,
            expected_run_attempt=expected_run_attempt,
            expected_git_commit=expected_git_commit,
            expected_seed=expected_seed,
        )
    if require_lightweight:
        # Production publish accepts only engine-less lightweight results;
        # legacy full-results evidence remains historical/pre-screen only.
        raise ValueError("LIGHTWEIGHT_RESULTS_REQUIRED")

    candidate_summary = None
    if candidate_packages:
        if len(candidate_packages) != 1:
            raise ValueError("SINGLE_DAILY_VALIDATION_REQUIRED")
        package = candidate_packages[0]
        validated = legado_candidates.validate_candidate_package(
            snapshot_path,
            Path(package["source_export"]),
            Path(package["source_meta"]),
            package["kind"],
            Path(package["manifest"]),
            Path(package["results"]),
            Path(package["gate"]),
            expected_git_commit=expected_git_commit,
            expected_run_id=expected_run_id,
            expected_run_attempt=expected_run_attempt,
        )
        if validated.get("snapshot_mode") == "candidates_only":
            if results_path is None or gate_path is None:
                raise ValueError("SPLIT_BASE_RESULTS_OR_GATE_MISSING")
            base_results, base_gate = _validate_base_gate_and_results(
                base_sha, snapshot, results_path, gate_path,
                expected_git_commit=expected_git_commit,
                expected_run_id=expected_run_id,
                expected_run_attempt=expected_run_attempt,
            )
            candidate_gate = validated.get("gate")
            base_has_shard_proof = (
                "shards" in base_gate or base_gate.get("context") is not None
            )
            candidate_has_shard_proof = (
                isinstance(candidate_gate, dict)
                and ("shards" in candidate_gate or candidate_gate.get("context") is not None)
            )
            if base_has_shard_proof or candidate_has_shard_proof:
                if not (base_has_shard_proof and candidate_has_shard_proof):
                    raise ValueError("CANDIDATE_SHARD_PROOF_PAIR_INCOMPLETE")
                base_apk = (base_gate.get("shards") or {}).get("apk_manifest_sha256")
                candidate_apk = (candidate_gate.get("shards") or {}).get("apk_manifest_sha256")
                if not base_apk or base_apk != candidate_apk:
                    raise ValueError("CANDIDATE_SHARD_APK_MANIFEST_MISMATCH")
            final_snapshot, final_results, candidate_summary = legado_candidates.combine_candidate_results(
                snapshot, base_results, [validated]
            )
            candidate_summary.update({
                "mode": "split_base_plus_candidates",
                "tested_existing_count": len(snapshot),
                "tested_candidate_count": validated.get("tested_candidate_count", 0),
                "candidate_count": validated.get("tested_candidate_count", 0),
            })
            final_sha = candidate_summary["extended_snapshot_sha256"]
            merged, report = legado_full.merge_results(final_snapshot, final_sha, final_results)
            if len(merged) != len(final_snapshot):
                raise ValueError("FULL_MERGE_CHANGED_SOURCE_COUNT")
        else:
            if results_path is not None or gate_path is not None:
                raise ValueError("LEGACY_CANDIDATE_PACKAGE_WITH_BASE_RESULTS_UNSUPPORTED")
            final_snapshot, final_results, candidate_summary = legado_candidates.combine_tested_results(
                snapshot, validated
            )
            final_sha = candidate_summary["published_snapshot_sha256"]
            merged, report = legado_full.merge_results(final_snapshot, final_sha, final_results)
            if len(merged) != len(final_snapshot):
                raise ValueError("FULL_MERGE_CHANGED_SOURCE_COUNT")
    else:
        if results_path is None or gate_path is None:
            raise ValueError("FULL_RESULTS_OR_GATE_MISSING")
        results, _base_gate = _validate_base_gate_and_results(
            base_sha, snapshot, results_path, gate_path,
            expected_git_commit=expected_git_commit,
            expected_run_id=expected_run_id,
            expected_run_attempt=expected_run_attempt,
        )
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
        "tested_existing_count": (
            candidate_summary.get("tested_existing_count", len(snapshot))
            if candidate_summary else len(snapshot)
        ),
        "tested_candidate_count": (
            candidate_summary.get("tested_candidate_count", 0) if candidate_summary else 0
        ),
        "candidate_accepted_total": (
            candidate_summary.get("accepted_total", 0) if candidate_summary else 0
        ),
        "candidate_summary": candidate_summary,
        "changed_files": list(FULL_PUBLISH_FILES),
        "publish_allowed": False,
        "publish_note": "manifest only; publication requires default-branch publish guard and push step",
    }
    _write_json(out_dir / "publish-manifest.json", manifest)
    return manifest


def snapshot_file_sha256(base_dir: Path) -> str:
    """Return the trusted baseline full-snapshot file SHA256 after checksum check.

    Git commit SHAs and snapshot content SHAs are different identifiers: the
    publish-preparation binding uses this file digest, while publish-guard
    compares Git commit SHAs for concurrent version conflicts.
    """
    base_dir = Path(base_dir)
    snapshot_path = base_dir / FULL_SNAPSHOT
    checksum_path = base_dir / FULL_CHECKSUM
    if not snapshot_path.is_file():
        raise ValueError("FULL_SNAPSHOT_MISSING")
    if not checksum_path.is_file():
        raise ValueError("FULL_CHECKSUM_MISSING")
    raw = snapshot_path.read_bytes()
    sha = _sha256_bytes(raw)
    fields = checksum_path.read_text("utf-8").split()
    if not fields or fields[0] != sha:
        raise ValueError("FULL_SNAPSHOT_CHECKSUM_MISMATCH")
    return sha


def verify_full_artifacts(base_dir: Path) -> dict[str, Any]:
    """Verify the complete generated full-artifact set independently of git status."""
    base_dir = Path(base_dir)
    missing = [rel for rel in FULL_PUBLISH_FILES if not (base_dir / rel).is_file()]
    if missing:
        raise ValueError("FULL_ARTIFACT_SET_INCOMPLETE: " + ",".join(missing))
    url_errors = artifact_safety_errors(base_dir, FULL_PUBLISH_FILES)
    if url_errors:
        raise ValueError("FULL_ARTIFACT_SENSITIVE_URL: " + "; ".join(url_errors[:5]))
    snapshot_sha = snapshot_file_sha256(base_dir)
    try:
        report = json.loads((base_dir / FULL_REPORT_JSON).read_text("utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("FULL_REPORT_INVALID") from exc
    if not isinstance(report, dict) or md3_pilot._scan_summary(report):
        raise ValueError("FULL_REPORT_INVALID")
    if not str((base_dir / FULL_REPORT_MD).read_text("utf-8")).strip():
        raise ValueError("FULL_REPORT_MD_EMPTY")
    readme = (base_dir / FULL_README).read_text("utf-8")
    if README_BEGIN not in readme or README_END not in readme:
        raise ValueError("FULL_README_INCOMPLETE")
    return {
        "schema_version": 1,
        "kind": "legado-full-artifact-check",
        "complete": True,
        "files": list(FULL_PUBLISH_FILES),
        "snapshot_sha256": snapshot_sha,
        "report_kind": report.get("kind"),
    }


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
    # Artifact completeness is checked separately by verify_full_artifacts();
    # this guard validates only the actual git-changed whitelist, so partial
    # content changes and first-time untracked reports are allowed.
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
        elif isinstance(evidence.get("sampling"), dict) and evidence["sampling"].get("mode") == "random_one":
            sampling = evidence["sampling"]
            idx = sampling.get("index")
            chapter_count = sampling.get("chapter_count")
            if (
                not sampling.get("seed") or len(samples) < 1
                or not all(sample.get("ok") for sample in samples)
                or len(indices) < 1 or indices[0] != idx
                or not isinstance(idx, int) or isinstance(idx, bool)
                or not isinstance(chapter_count, int) or isinstance(chapter_count, bool)
                or chapter_count < 1 or not 0 <= idx < chapter_count
                or not samples[0].get("sha256")
                or not (samples[0].get("final_url_sha256") or samples[0].get("final_url"))
            ):
                reason = "RANDOM_CHAPTER_EVIDENCE_NOT_OK"
        elif len(samples) < 2 or not all(sample.get("ok") for sample in samples):
            reason = "READING_SAMPLES_NOT_OK"
        elif len(indices) < 2 or indices[-1] <= indices[0]:
            reason = "LATE_CHAPTER_NOT_SAMPLED"
        elif len({sample.get("sha256") for sample in samples}) < 2:
            reason = "READING_SAMPLES_NOT_DISTINCT"
        elif len({sample.get("final_url_sha256") or sample.get("final_url") for sample in samples}) < 2:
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
    """Build a deterministic sanitized result fixture for offline unit tests only.

    Production and trial workflows never call this helper: the trial branch
    runs the real official-engine legado-full.yml workflow on repo-real
    candidate artifacts and passes those real artifacts to publish-prepare.
    It never evaluates any book source rule; it only exercises merge,
    PASS-only candidate acceptance, missing-result rejection and guards.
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
    prep_parser.add_argument("--results", type=Path)
    prep_parser.add_argument("--gate", type=Path)
    prep_parser.add_argument("--out-dir", type=Path, required=True)
    prep_parser.add_argument("--expected-base-sha", default="")
    prep_parser.add_argument("--expected-run-id", default="")
    prep_parser.add_argument("--expected-run-attempt", default="")
    prep_parser.add_argument("--expected-git-commit", default="")
    prep_parser.add_argument("--expected-seed", default="")
    prep_parser.add_argument("--require-lightweight", action="store_true")
    for flag in (
        "--candidate-results", "--candidate-gate", "--candidate-manifest",
        "--candidate-source-export", "--candidate-source-meta", "--candidate-kind",
    ):
        prep_parser.add_argument(flag, action="append", default=[])

    snapshot_sha_parser = sub.add_parser(
        "snapshot-sha", help="print trusted baseline full-snapshot file SHA256 after checksum check"
    )
    snapshot_sha_parser.add_argument("--base-dir", type=Path, default=Path("."))

    verify_full_parser = sub.add_parser(
        "verify-full-artifacts", help="verify complete published full-artifact set on disk"
    )
    verify_full_parser.add_argument("--base-dir", type=Path, required=True)
    verify_full_parser.add_argument("--output", type=Path)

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
        if packages:
            if len(packages) != 1:
                raise ValueError("SINGLE_DAILY_VALIDATION_REQUIRED")
        elif args.results is None or args.gate is None:
            raise ValueError("FULL_RESULTS_OR_GATE_MISSING")
        manifest = prepare_publish_candidate(
            args.base_dir,
            args.results,
            args.gate,
            args.out_dir,
            expected_base_sha=args.expected_base_sha or None,
            candidate_packages=packages or None,
            expected_run_id=args.expected_run_id,
            expected_run_attempt=args.expected_run_attempt,
            expected_git_commit=args.expected_git_commit,
            expected_seed=args.expected_seed,
            require_lightweight=args.require_lightweight,
        )
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
        return 0
    if args.command == "snapshot-sha":
        print(snapshot_file_sha256(args.base_dir))
        return 0
    if args.command == "verify-full-artifacts":
        result = verify_full_artifacts(args.base_dir)
        if args.output:
            _write_json(args.output, result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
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
