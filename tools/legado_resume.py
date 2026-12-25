#!/usr/bin/env python3
"""Trusted, read-only resume verification for Legado trial/automation runs.

GitHub run metadata is checked before accepting any prior artifact.  Candidate
source artifacts are then re-bound to the current base snapshot and manifests;
full-validation batches are re-verified in legado_full.py and their gates are
rebuilt from fresh verification results rather than copied from the artifact.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import legado_candidates  # noqa: E402
import md3_pilot  # noqa: E402

ISOLATIONS: dict[str, dict[str, Any]] = {
    "trial": {
        "workflow_path": ".github/workflows/legado-automation-trial.yml",
        "branch": "ci/md3-automation-trial",
        "allowed_events": ("push", "workflow_dispatch"),
    },
    "production": {
        "workflow_path": ".github/workflows/legado-automation.yml",
        "branch": "main",
        "allowed_events": ("schedule", "workflow_dispatch"),
    },
    "standalone": {
        "workflow_path": ".github/workflows/legado-full.yml",
        "branch": None,
        "allowed_events": ("push", "workflow_dispatch"),
    },
}

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_RUN_ID_RE = re.compile(r"^[1-9][0-9]*$")
_ARTIFACT_ROLES = ("candidate", "full", "both")

SOURCE_SUMMARY_KEYS = {
    "schema_version",
    "kind",
    "source_packages",
    "input_source_total",
    "combined_source_total",
    "exact_duplicates_merged",
    "distinct_sites",
    "origin_counts",
    "origin_tag_total",
    "combined_sources_sha256",
    "combined_meta_sha256",
}
SOURCE_PACKAGE_KEYS = {"kind", "source_count", "rows_new_to_combined"}
CANDIDATE_MANIFEST_KEYS = {
    "schema_version",
    "kind",
    "snapshot_mode",
    "base_snapshot_sha256",
    "base_total_sources",
    "source_export_sha256",
    "source_meta_sha256",
    "source_total",
    "candidate_count",
    "candidates",
    "rejected_count",
    "rejected_reasons",
    "snapshot_sha256",
    "total_sources",
    "filter_pipeline",
}
CANDIDATE_MANIFEST_MODES = ("extended", "candidates_only")
CANDIDATE_ENTRY_KEYS = {"candidate_id", "candidate_index", "entry", "mode", "origins"}
CANDIDATE_ENTRY_KEYS_BY_MODE = {
    "extended": CANDIDATE_ENTRY_KEYS,
    "candidates_only": CANDIDATE_ENTRY_KEYS | {"global_snapshot_index"},
}


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_json_bytes(value))


def _read_json(path: Path, error: str) -> Any:
    try:
        return json.loads(path.read_text("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(error) from exc


def _parse_positive_decimal(value: Any, error: str) -> int:
    if isinstance(value, bool):
        raise ValueError(error)
    if isinstance(value, int):
        if value <= 0:
            raise ValueError(error)
        return value
    if not isinstance(value, str) or not _RUN_ID_RE.fullmatch(value):
        raise ValueError(error)
    try:
        return int(value)
    except ValueError as exc:
        raise ValueError(error) from exc


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _iso_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _artifact_template(isolation: str, role: str, run_id: int, attempt: int) -> str:
    if role == "candidate":
        if isolation == "trial":
            return f"legado-trial-candidates-{run_id}-{attempt}"
        if isolation == "production":
            return f"legado-daily-candidates-{run_id}-{attempt}"
        raise ValueError("RESUME_CANDIDATE_ISOLATION_UNSUPPORTED")
    if role == "full":
        suffix = {"trial": "-trial", "production": "-daily", "standalone": ""}[isolation]
        return f"legado-full-{run_id}-{attempt}{suffix}"
    raise ValueError("RESUME_ARTIFACT_ROLE_INVALID")


def _verify_artifact(
    artifacts: list[Any],
    *,
    role: str,
    expected_name: str,
    run_meta: dict[str, Any],
    run_id: int,
    run_attempt: int,
    repository_id: int,
    head_repository_id: int,
    branch: str,
    sha: str,
    now: datetime,
) -> dict[str, Any]:
    matches = [
        artifact for artifact in artifacts
        if isinstance(artifact, dict) and artifact.get("name") == expected_name
    ]
    if not matches:
        raise ValueError(f"RESUME_ARTIFACT_MISSING: {role}: {expected_name}")
    if len(matches) != 1:
        raise ValueError(f"RESUME_ARTIFACT_AMBIGUOUS: {role}: {expected_name}")
    artifact = matches[0]
    if artifact.get("expired") is not False:
        raise ValueError(f"RESUME_ARTIFACT_EXPIRED: {role}: {expected_name}")
    expires_at = _parse_utc(artifact.get("expires_at"))
    if expires_at is None:
        raise ValueError(f"RESUME_ARTIFACT_EXPIRY_MISSING: {role}: {expected_name}")
    if expires_at <= now:
        raise ValueError(f"RESUME_ARTIFACT_EXPIRED: {role}: {expected_name}")
    artifact_id = artifact.get("id")
    if not isinstance(artifact_id, int) or isinstance(artifact_id, bool) or artifact_id <= 0:
        raise ValueError(f"RESUME_ARTIFACT_INVALID: {role}: {expected_name}")
    workflow_run = artifact.get("workflow_run")
    if not isinstance(workflow_run, dict):
        raise ValueError(f"RESUME_ARTIFACT_OWNERSHIP_MISMATCH: {role}: {expected_name}")
    expected_owner = {
        "id": run_id,
        "repository_id": repository_id,
        "head_repository_id": head_repository_id,
        "head_branch": branch,
        "head_sha": sha,
    }
    for key, expected in expected_owner.items():
        actual = workflow_run.get(key)
        if isinstance(actual, str) and isinstance(expected, str):
            same = actual.lower() == expected.lower() if key == "head_sha" else actual == expected
        else:
            same = actual == expected
        if not same:
            raise ValueError(
                f"RESUME_ARTIFACT_OWNERSHIP_MISMATCH: {role}: {key}: {expected_name}"
            )
    # The artifact endpoint returns no path/attempt; validate those against the
    # verified run metadata and require the exact run/attempt name template.
    if run_meta.get("id") != run_id or run_meta.get("run_attempt") != run_attempt:
        raise ValueError("RESUME_RUN_ATTEMPT_MISMATCH")
    size = artifact.get("size_in_bytes")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise ValueError(f"RESUME_ARTIFACT_INVALID: {role}: {expected_name}")
    digest = artifact.get("digest")
    if digest is not None and not isinstance(digest, str):
        raise ValueError(f"RESUME_ARTIFACT_INVALID: {role}: {expected_name}")
    sanitized: dict[str, Any] = {
        "role": role,
        "name": expected_name,
        "id": artifact_id,
        "size_in_bytes": size,
        "expired": False,
        "expires_at": _iso_utc(expires_at),
    }
    if isinstance(digest, str) and digest:
        sanitized["digest"] = digest
    return sanitized


def verify_github_resume_metadata(
    run_meta: Any,
    artifacts_doc: Any,
    *,
    expected_repo: str,
    expected_sha: str,
    expected_run_id: str | int,
    isolation: str,
    artifact_role: str,
    expected_artifact: str = "",
    expected_branch: str = "",
    expected_run_attempt: str | int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Verify GitHub run/artifact provenance before any prior data is accepted."""
    if isolation not in ISOLATIONS:
        raise ValueError("RESUME_ISOLATION_INVALID")
    if artifact_role not in _ARTIFACT_ROLES:
        raise ValueError("RESUME_ARTIFACT_ROLE_INVALID")
    if not isinstance(expected_repo, str) or expected_repo.count("/") != 1:
        raise ValueError("RESUME_EXPECTED_REPO_INVALID")
    if not isinstance(expected_sha, str) or not _SHA_RE.fullmatch(expected_sha.lower()):
        raise ValueError("RESUME_EXPECTED_SHA_INVALID")
    sha = expected_sha.lower()
    run_id = _parse_positive_decimal(expected_run_id, "RESUME_RUN_ID_INVALID")
    if not isinstance(run_meta, dict) or not isinstance(artifacts_doc, dict):
        raise ValueError("RESUME_METADATA_INVALID")

    rule = ISOLATIONS[isolation]
    repository = run_meta.get("repository")
    head_repository = run_meta.get("head_repository")
    if not isinstance(repository, dict) or not isinstance(head_repository, dict):
        raise ValueError("RESUME_REPOSITORY_MISSING")
    if str(repository.get("full_name") or "").casefold() != expected_repo.casefold():
        raise ValueError("RESUME_REPOSITORY_MISMATCH")
    if str(head_repository.get("full_name") or "").casefold() != expected_repo.casefold():
        raise ValueError("RESUME_FORK_OR_SOURCE_REPO_REJECTED")
    repository_id = repository.get("id")
    head_repository_id = head_repository.get("id")
    if (
        not isinstance(repository_id, int)
        or isinstance(repository_id, bool)
        or repository_id <= 0
        or not isinstance(head_repository_id, int)
        or isinstance(head_repository_id, bool)
        or head_repository_id <= 0
    ):
        raise ValueError("RESUME_REPOSITORY_ID_MISSING")
    if repository_id != head_repository_id:
        raise ValueError("RESUME_REPOSITORY_ID_MISMATCH")
    if run_meta.get("id") != run_id:
        raise ValueError("RESUME_RUN_ID_MISMATCH")
    if run_meta.get("path") != rule["workflow_path"]:
        raise ValueError("RESUME_WORKFLOW_PATH_MISMATCH")
    event = run_meta.get("event")
    if not isinstance(event, str) or event not in rule["allowed_events"]:
        raise ValueError("RESUME_EVENT_REJECTED")
    pull_requests = run_meta.get("pull_requests")
    if pull_requests:
        raise ValueError("RESUME_PULL_REQUEST_REJECTED")
    if str(run_meta.get("head_sha") or "").lower() != sha:
        raise ValueError("RESUME_COMMIT_MISMATCH")
    branch = run_meta.get("head_branch")
    if not isinstance(branch, str) or not branch:
        raise ValueError("RESUME_BRANCH_MISMATCH")
    if rule["branch"] is not None:
        if branch != rule["branch"]:
            raise ValueError("RESUME_BRANCH_MISMATCH")
        if expected_branch and expected_branch != rule["branch"]:
            raise ValueError("RESUME_BRANCH_MISMATCH")
    else:
        if branch not in {"ci/md3-pilot-full", "main"}:
            raise ValueError("RESUME_BRANCH_MISMATCH")
        if event == "push" and branch != "ci/md3-pilot-full":
            raise ValueError("RESUME_BRANCH_MISMATCH")
        if expected_branch and branch != expected_branch:
            raise ValueError("RESUME_BRANCH_MISMATCH")
    if run_meta.get("status") != "completed":
        raise ValueError("RESUME_RUN_NOT_COMPLETED")
    conclusion = run_meta.get("conclusion")
    if not isinstance(conclusion, str) or not conclusion:
        raise ValueError("RESUME_RUN_NOT_COMPLETED")
    run_attempt = run_meta.get("run_attempt")
    if not isinstance(run_attempt, int) or isinstance(run_attempt, bool) or run_attempt < 1:
        raise ValueError("RESUME_RUN_ATTEMPT_INVALID")
    if expected_run_attempt is not None and str(expected_run_attempt).strip():
        try:
            requested_attempt = int(str(expected_run_attempt))
        except ValueError as exc:
            raise ValueError("RESUME_RUN_ATTEMPT_INVALID") from exc
        if requested_attempt != run_attempt:
            raise ValueError("RESUME_RUN_ATTEMPT_MISMATCH")

    artifacts = artifacts_doc.get("artifacts")
    if not isinstance(artifacts, list):
        raise ValueError("RESUME_ARTIFACTS_INVALID")
    current_now = now or datetime.now(timezone.utc)
    if current_now.tzinfo is None:
        raise ValueError("RESUME_NOW_INVALID")
    current_now = current_now.astimezone(timezone.utc)

    result_artifacts: dict[str, Any] = {}
    candidate_name: str | None = None
    full_name: str | None = None
    if artifact_role in ("candidate", "both"):
        candidate_name = _artifact_template(isolation, "candidate", run_id, run_attempt)
        if expected_artifact and artifact_role == "candidate" and expected_artifact != candidate_name:
            raise ValueError("RESUME_ARTIFACT_NAME_MISMATCH")
        result_artifacts["candidate"] = _verify_artifact(
            artifacts,
            role="candidate",
            expected_name=candidate_name,
            run_meta=run_meta,
            run_id=run_id,
            run_attempt=run_attempt,
            repository_id=repository_id,
            head_repository_id=head_repository_id,
            branch=branch,
            sha=sha,
            now=current_now,
        )
    if artifact_role in ("full", "both"):
        full_name = _artifact_template(isolation, "full", run_id, run_attempt)
        if not expected_artifact or expected_artifact != full_name:
            raise ValueError("RESUME_ARTIFACT_NAME_MISMATCH")
        result_artifacts["full"] = _verify_artifact(
            artifacts,
            role="full",
            expected_name=full_name,
            run_meta=run_meta,
            run_id=run_id,
            run_attempt=run_attempt,
            repository_id=repository_id,
            head_repository_id=head_repository_id,
            branch=branch,
            sha=sha,
            now=current_now,
        )
    return {
        "schema_version": 1,
        "kind": "legado-github-resume-metadata",
        "verified": True,
        "repository": expected_repo,
        "repository_id": repository_id,
        "head_repository_id": head_repository_id,
        "workflow_path": rule["workflow_path"],
        "event": event,
        "branch": branch,
        "git_commit": sha,
        "run_id": run_id,
        "run_attempt": run_attempt,
        "run_status": "completed",
        "run_conclusion": conclusion,
        "isolation": isolation,
        "artifact_role": artifact_role,
        "candidate_artifact": candidate_name,
        "full_artifact": full_name,
        "artifacts": result_artifacts,
    }


def _find_unique(prior_dir: Path, name: str, *, required: bool = True) -> Path | None:
    matches = [
        path for path in prior_dir.rglob(name)
        if path.is_file()
    ]
    if not matches:
        if required:
            raise ValueError(f"RESUME_CANDIDATE_FILE_MISSING: {name}")
        return None
    if len(matches) != 1:
        raise ValueError(f"RESUME_CANDIDATE_FILE_AMBIGUOUS: {name}")
    return matches[0]


def _validate_source_summary(
    summary: Any,
    export_bytes: bytes,
    meta_bytes: bytes,
    export: Any,
    meta_doc: Any,
) -> None:
    if not isinstance(summary, dict):
        raise ValueError("RESUME_CANDIDATE_SOURCE_INVALID")
    keys = set(summary)
    extra = keys - SOURCE_SUMMARY_KEYS
    if extra:
        raise ValueError("RESUME_CANDIDATE_SOURCE_EXTRA_FIELD: " + ",".join(sorted(extra)))
    missing = SOURCE_SUMMARY_KEYS - keys
    if missing:
        raise ValueError("RESUME_CANDIDATE_SOURCE_INVALID: " + ",".join(sorted(missing)))
    if summary.get("schema_version") != 1 or summary.get("kind") != "legado-daily-candidate-sources":
        raise ValueError("RESUME_CANDIDATE_SOURCE_INVALID")
    items = meta_doc.get("items") if isinstance(meta_doc, dict) else None
    if (
        not isinstance(export, list)
        or not isinstance(items, list)
        or len(export) != len(items)
        or summary.get("combined_source_total") != len(export)
        or meta_doc.get("count") != len(items)
    ):
        raise ValueError("RESUME_CANDIDATE_SOURCE_COUNT_MISMATCH")
    if summary.get("combined_sources_sha256") != _sha256_bytes(export_bytes):
        raise ValueError("RESUME_CANDIDATE_SOURCE_EXPORT_DIGEST_MISMATCH")
    if summary.get("combined_meta_sha256") != _sha256_bytes(meta_bytes):
        raise ValueError("RESUME_CANDIDATE_SOURCE_META_DIGEST_MISMATCH")
    packages = summary.get("source_packages")
    if not isinstance(packages, list):
        raise ValueError("RESUME_CANDIDATE_SOURCE_INVALID")
    package_total = 0
    rows_new = 0
    for package in packages:
        if not isinstance(package, dict) or set(package) != SOURCE_PACKAGE_KEYS:
            raise ValueError("RESUME_CANDIDATE_SOURCE_INVALID")
        if not isinstance(package.get("kind"), str) or not package["kind"]:
            raise ValueError("RESUME_CANDIDATE_SOURCE_INVALID")
        for key in ("source_count", "rows_new_to_combined"):
            value = package.get(key)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError("RESUME_CANDIDATE_SOURCE_INVALID")
        package_total += package["source_count"]
        rows_new += package["rows_new_to_combined"]
    input_total = summary.get("input_source_total")
    merged = summary.get("exact_duplicates_merged")
    if (
        not isinstance(input_total, int)
        or isinstance(input_total, bool)
        or input_total < len(export)
        or not isinstance(merged, int)
        or isinstance(merged, bool)
        or merged != input_total - len(export)
        or package_total != input_total
        or rows_new != len(export)
    ):
        raise ValueError("RESUME_CANDIDATE_SOURCE_COUNT_MISMATCH")
    origin_counts = summary.get("origin_counts")
    if (
        not isinstance(origin_counts, dict)
        or any(
            not isinstance(key, str) or not key
            or not isinstance(value, int) or isinstance(value, bool) or value < 0
            for key, value in origin_counts.items()
        )
        or summary.get("origin_tag_total") != sum(origin_counts.values())
    ):
        raise ValueError("RESUME_CANDIDATE_SOURCE_INVALID")


def _validate_candidate_manifest(manifest: Any) -> dict[str, Any]:
    """Strictly validate one candidate manifest and normalize legacy mode.

    Older manifests produced before split validation have no snapshot_mode
    field.  They are normalized to "extended" in memory only; the original
    artifact bytes and their recorded digest are never modified.
    """
    if not isinstance(manifest, dict):
        raise ValueError("RESUME_CANDIDATE_MANIFEST_INVALID")
    normalized = dict(manifest)
    mode = normalized.get("snapshot_mode", "extended")
    if mode not in CANDIDATE_MANIFEST_MODES:
        raise ValueError("RESUME_CANDIDATE_MANIFEST_INVALID")
    normalized["snapshot_mode"] = mode
    keys = set(normalized)
    extra = keys - CANDIDATE_MANIFEST_KEYS
    if extra:
        raise ValueError(
            "RESUME_CANDIDATE_MANIFEST_EXTRA_FIELD: " + ",".join(sorted(extra))
        )
    missing = CANDIDATE_MANIFEST_KEYS - keys
    if missing:
        raise ValueError(
            "RESUME_CANDIDATE_MANIFEST_INVALID: " + ",".join(sorted(missing))
        )
    base_total = normalized.get("base_total_sources")
    candidate_count = normalized.get("candidate_count")
    total_sources = normalized.get("total_sources")
    if (
        not isinstance(base_total, int) or isinstance(base_total, bool) or base_total < 0
        or not isinstance(candidate_count, int) or isinstance(candidate_count, bool)
        or candidate_count < 0
        or not isinstance(total_sources, int) or isinstance(total_sources, bool)
    ):
        raise ValueError("RESUME_CANDIDATE_MANIFEST_INVALID")
    candidates = normalized.get("candidates")
    if not isinstance(candidates, list) or len(candidates) != candidate_count:
        raise ValueError("RESUME_CANDIDATE_MANIFEST_INVALID")
    expected_total = candidate_count if mode == "candidates_only" else base_total + candidate_count
    if total_sources != expected_total:
        raise ValueError("RESUME_CANDIDATE_MANIFEST_INVALID")
    entry_keys = CANDIDATE_ENTRY_KEYS_BY_MODE[mode]
    for offset, candidate in enumerate(candidates):
        if (
            not isinstance(candidate, dict)
            or set(candidate) != entry_keys
            or not isinstance(candidate.get("candidate_id"), str)
            or not candidate["candidate_id"]
            or not isinstance(candidate.get("candidate_index"), int)
            or isinstance(candidate.get("candidate_index"), bool)
            or not isinstance(candidate.get("entry"), str)
            or not isinstance(candidate.get("mode"), str)
            or not isinstance(candidate.get("origins"), list)
            or not candidate["origins"]
            or not all(isinstance(origin, dict) for origin in candidate["origins"])
        ):
            raise ValueError("RESUME_CANDIDATE_MANIFEST_INVALID")
        expected_local = offset if mode == "candidates_only" else base_total + offset
        if candidate["candidate_index"] != expected_local:
            raise ValueError("RESUME_CANDIDATE_MANIFEST_INVALID")
        if mode == "candidates_only":
            global_index = candidate.get("global_snapshot_index")
            if (
                not isinstance(global_index, int) or isinstance(global_index, bool)
                or global_index != base_total + offset
            ):
                raise ValueError("RESUME_CANDIDATE_MANIFEST_INVALID")
    rejected = normalized.get("rejected_reasons")
    if (
        not isinstance(rejected, dict)
        or any(
            not isinstance(key, str) or not isinstance(value, int)
            or isinstance(value, bool) or value < 0
            for key, value in rejected.items()
        )
        or normalized.get("rejected_count") != sum(rejected.values())
    ):
        raise ValueError("RESUME_CANDIDATE_MANIFEST_INVALID")
    return normalized


def reuse_candidate_sources(
    prior_dir: Path,
    base_dir: Path,
    base_snapshot_path: Path,
    kind: str,
    out_dir: Path,
    *,
    require_history_recovery: bool = False,
) -> dict[str, Any]:
    """Validate trusted prior candidate sources and rebuild the same extension."""
    if kind != "daily":
        raise ValueError("RESUME_CANDIDATE_KIND_UNSUPPORTED")
    prior_dir = Path(prior_dir).resolve()
    base_snapshot_path = Path(base_snapshot_path).resolve()
    out_dir = Path(out_dir)
    export_path = _find_unique(prior_dir, "export.json")
    meta_path = _find_unique(prior_dir, "meta.json")
    source_summary_path = _find_unique(prior_dir, "daily-candidate-source.json")
    preview_manifest_path = _find_unique(prior_dir, "daily-candidate-manifest.json")
    assert export_path is not None and meta_path is not None
    assert source_summary_path is not None and preview_manifest_path is not None
    export_bytes = export_path.read_bytes()
    meta_bytes = meta_path.read_bytes()
    source_summary_bytes = source_summary_path.read_bytes()
    preview_manifest_bytes = preview_manifest_path.read_bytes()
    export = _read_json(export_path, "RESUME_CANDIDATE_INVALID")
    meta_doc = _read_json(meta_path, "RESUME_CANDIDATE_INVALID")
    source_summary = _read_json(source_summary_path, "RESUME_CANDIDATE_SOURCE_INVALID")
    preview_manifest = _read_json(preview_manifest_path, "RESUME_CANDIDATE_MANIFEST_INVALID")
    _validate_source_summary(source_summary, export_bytes, meta_bytes, export, meta_doc)
    preview_manifest = _validate_candidate_manifest(preview_manifest)

    base_bytes = base_snapshot_path.read_bytes()
    base_sha = _sha256_bytes(base_bytes)
    base_snapshot = json.loads(base_bytes.decode("utf-8"))
    if not isinstance(base_snapshot, list):
        raise ValueError("RESUME_CANDIDATE_BASE_INVALID")
    if preview_manifest.get("kind") != f"legado-candidate-{kind}":
        raise ValueError("RESUME_CANDIDATE_MANIFEST_INVALID")
    if preview_manifest.get("base_snapshot_sha256") != base_sha:
        raise ValueError("RESUME_CANDIDATE_BASE_MISMATCH")
    if preview_manifest.get("base_total_sources") != len(base_snapshot):
        raise ValueError("RESUME_CANDIDATE_BASE_MISMATCH")
    if preview_manifest.get("source_export_sha256") != _sha256_bytes(export_bytes):
        raise ValueError("RESUME_CANDIDATE_SOURCE_EXPORT_DIGEST_MISMATCH")
    if preview_manifest.get("source_meta_sha256") != _sha256_bytes(meta_bytes):
        raise ValueError("RESUME_CANDIDATE_SOURCE_META_DIGEST_MISMATCH")
    if preview_manifest.get("source_total") != len(export):
        raise ValueError("RESUME_CANDIDATE_SOURCE_COUNT_MISMATCH")

    rebuilt_snapshot, rebuilt_manifest = legado_candidates.prepare_candidate_extension(
        base_snapshot_path, export_path, meta_path, kind,
        candidates_only=(preview_manifest["snapshot_mode"] == "candidates_only"),
    )
    if rebuilt_manifest != preview_manifest:
        raise ValueError("RESUME_CANDIDATE_MANIFEST_MISMATCH")
    rebuilt_snapshot_bytes = legado_candidates._json_bytes(rebuilt_snapshot)
    if _sha256_bytes(rebuilt_snapshot_bytes) != preview_manifest.get("snapshot_sha256"):
        raise ValueError("RESUME_CANDIDATE_SNAPSHOT_MISMATCH")

    history_path = _find_unique(
        prior_dir, "history-recovery.json", required=False
    )
    if require_history_recovery and history_path is None:
        raise ValueError("RESUME_HISTORY_RECOVERY_MISSING")
    history_bytes: bytes | None = None
    if history_path is not None:
        history_doc = _read_json(history_path, "RESUME_HISTORY_RECOVERY_INVALID")
        if not isinstance(history_doc, dict) or md3_pilot._scan_summary(history_doc):
            raise ValueError("RESUME_HISTORY_RECOVERY_UNSAFE")
        if history_doc.get("raw_history_uploaded") is True:
            raise ValueError("RESUME_HISTORY_RECOVERY_UNSAFE")
        history_bytes = history_path.read_bytes()

    out_dir.mkdir(parents=True, exist_ok=True)
    source_dir = out_dir / "daily-candidate-source"
    source_dir.mkdir(parents=True, exist_ok=True)
    (source_dir / "export.json").write_bytes(export_bytes)
    (source_dir / "meta.json").write_bytes(meta_bytes)
    (out_dir / "daily-candidate-source.json").write_bytes(source_summary_bytes)
    (out_dir / "daily-candidate-manifest.json").write_bytes(
        legado_candidates._json_bytes(rebuilt_manifest)
    )
    (out_dir / "daily-candidate-snapshot.json").write_bytes(rebuilt_snapshot_bytes)
    if history_bytes is not None:
        (out_dir / "history-recovery.json").write_bytes(history_bytes)
    report: dict[str, Any] = {
        "schema_version": 1,
        "kind": "legado-resume-candidate",
        "reused": True,
        "kind_daily": kind,
        "base_snapshot_sha256": base_sha,
        "source_export_sha256": _sha256_bytes(export_bytes),
        "source_meta_sha256": _sha256_bytes(meta_bytes),
        "source_summary_sha256": _sha256_bytes(source_summary_bytes),
        "preview_manifest_sha256": _sha256_bytes(preview_manifest_bytes),
        "rebuilt_manifest_sha256": _sha256_bytes(
            legado_candidates._json_bytes(rebuilt_manifest)
        ),
        "snapshot_sha256": preview_manifest.get("snapshot_sha256"),
        "base_total_sources": preview_manifest.get("base_total_sources"),
        "source_total": preview_manifest.get("source_total"),
        "candidate_count": preview_manifest.get("candidate_count"),
        "total_sources": preview_manifest.get("total_sources"),
        "origin_counts": source_summary.get("origin_counts"),
        "history_recovery_included": history_bytes is not None,
        "history_recovery_sha256": (
            _sha256_bytes(history_bytes) if history_bytes is not None else None
        ),
    }
    _write_json(out_dir / "candidate-resume.json", report)
    return report


def _emit_github_output(path: Path | None, values: dict[str, str]) -> None:
    if path is None:
        return
    with Path(path).open("a", encoding="utf-8", newline="\n") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    meta = sub.add_parser("verify-metadata", help="verify GitHub run/artifact metadata")
    meta.add_argument("--run-json", type=Path, required=True)
    meta.add_argument("--artifacts-json", type=Path, required=True)
    meta.add_argument("--expected-repo", required=True)
    meta.add_argument("--expected-sha", required=True)
    meta.add_argument("--run-id", required=True)
    meta.add_argument("--isolation", choices=tuple(ISOLATIONS), required=True)
    meta.add_argument("--artifact-role", choices=_ARTIFACT_ROLES, required=True)
    meta.add_argument("--expected-artifact", default="")
    meta.add_argument("--expected-branch", default="")
    meta.add_argument("--expected-run-attempt", default="")
    meta.add_argument("--now", default="")
    meta.add_argument("--output", type=Path)
    meta.add_argument("--github-output", type=Path)

    reuse = sub.add_parser("reuse-candidate", help="validate and rebuild prior candidate source")
    reuse.add_argument("--prior-dir", type=Path, required=True)
    reuse.add_argument("--base-dir", type=Path, default=Path("."))
    reuse.add_argument("--base-snapshot", type=Path, required=True)
    reuse.add_argument("--kind", choices=("daily",), default="daily")
    reuse.add_argument("--out-dir", type=Path, required=True)
    reuse.add_argument("--require-history-recovery", action="store_true")
    reuse.add_argument("--output", type=Path)

    args = parser.parse_args(argv)
    if args.command == "verify-metadata":
        run_meta = _read_json(args.run_json, "RESUME_METADATA_INVALID")
        artifacts_doc = _read_json(args.artifacts_json, "RESUME_METADATA_INVALID")
        requested_now = _parse_utc(args.now) if args.now else datetime.now(timezone.utc)
        if requested_now is None:
            raise ValueError("RESUME_NOW_INVALID")
        result = verify_github_resume_metadata(
            run_meta,
            artifacts_doc,
            expected_repo=args.expected_repo,
            expected_sha=args.expected_sha,
            expected_run_id=args.run_id,
            isolation=args.isolation,
            artifact_role=args.artifact_role,
            expected_artifact=args.expected_artifact,
            expected_branch=args.expected_branch,
            expected_run_attempt=args.expected_run_attempt or None,
            now=requested_now,
        )
        if args.output:
            _write_json(args.output, result)
        _emit_github_output(
            args.github_output,
            {
                "run_attempt": str(result["run_attempt"]),
                "candidate_artifact": result.get("candidate_artifact") or "",
                "full_artifact": result.get("full_artifact") or "",
                "verified_isolation": result["isolation"],
                "verified_workflow_path": result["workflow_path"],
            },
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "reuse-candidate":
        report = reuse_candidate_sources(
            args.prior_dir,
            args.base_dir,
            args.base_snapshot,
            args.kind,
            args.out_dir,
            require_history_recovery=args.require_history_recovery,
        )
        if args.output:
            _write_json(args.output, report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
