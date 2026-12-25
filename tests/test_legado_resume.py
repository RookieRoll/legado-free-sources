import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GIT_BASH = Path(r"D:\Program Files\Git\bin\bash.exe")
GIT_CYGPATH = Path(r"D:\Program Files\Git\usr\bin\cygpath.exe")
BASH = str(GIT_BASH) if GIT_BASH.exists() else shutil.which("bash")
WORKFLOWS = {
    "trial": (ROOT / ".github/workflows/legado-automation-trial.yml", "plan"),
    "production": (ROOT / ".github/workflows/legado-automation.yml", "plan"),
    "standalone": (ROOT / ".github/workflows/legado-full.yml", "android-full"),
}
# Production automation explicitly removed the historical official-engine
# resume guard/inputs; historical trial and standalone full keep them.
HISTORICAL_WORKFLOWS = {
    key: value for key, value in WORKFLOWS.items() if key != "production"
}
sys.path.insert(0, str(ROOT / "tools"))
import legado_candidates as candidates  # noqa: E402
import legado_resume as resume  # noqa: E402

FIX = ROOT / "tests/fixtures"
SNAPSHOT = FIX / "legado-211-baseline.json"
DEFAULT_EXPORT = FIX / "legado-86-export.json"
DEFAULT_META = FIX / "legado-86-meta.json"
REPO = "RookieRoll/legado-free-sources"
SHA = "b064f446e27060ec4b7b3df95252b0a86ebc214f"
RUN_ID = 51633962742
NOW = datetime(2026, 12, 25, 1, 0, 0, tzinfo=timezone.utc)


def run_fixture(*, isolation="trial", run_id=RUN_ID, attempt=1, event=None,
                branch=None, path=None, sha=SHA, repo=REPO, head_repo=None,
                status="completed", conclusion="failure", pull_requests=None):
    defaults = {
        "trial": (".github/workflows/legado-automation-trial.yml", "push", "ci/md3-automation-trial"),
        "production": (".github/workflows/legado-automation.yml", "schedule", "main"),
        "standalone": (".github/workflows/legado-full.yml", "push", "ci/md3-pilot-full"),
    }
    d_path, d_event, d_branch = defaults[isolation]
    return {
        "id": run_id,
        "run_attempt": attempt,
        "path": path if path is not None else d_path,
        "event": event if event is not None else d_event,
        "head_branch": branch if branch is not None else d_branch,
        "head_sha": sha,
        "status": status,
        "conclusion": conclusion,
        "pull_requests": [] if pull_requests is None else pull_requests,
        "repository": {"id": 1500242569, "full_name": repo, "fork": False},
        "head_repository": {"id": 1500242569, "full_name": head_repo if head_repo is not None else repo},
    }


def artifact(name, run_meta, *, artifact_id=101, expired=False,
             expires_at="2026-12-25T17:25:06Z", owner=None, size=1234,
             digest="sha256:" + "a" * 64):
    wr = owner if owner is not None else {
        "id": run_meta["id"],
        "repository_id": run_meta["repository"]["id"],
        "head_repository_id": run_meta["head_repository"]["id"],
        "head_branch": run_meta["head_branch"],
        "head_sha": run_meta["head_sha"],
    }
    return {
        "id": artifact_id,
        "name": name,
        "size_in_bytes": size,
        "expired": expired,
        "expires_at": expires_at,
        "digest": digest,
        "archive_download_url": "https://api.github.com/not-to-be-recorded",
        "workflow_run": wr,
    }


def artifacts_doc(run_meta, *items):
    return {"total_count": len(items), "artifacts": list(items)}


def candidate_names(isolation, run_meta):
    run_id = run_meta["id"]
    attempt = run_meta["run_attempt"]
    candidate = {
        "trial": f"legado-trial-candidates-{run_id}-{attempt}",
        "production": f"legado-daily-candidates-{run_id}-{attempt}",
    }.get(isolation)
    suffix = {"trial": "-trial", "production": "-daily", "standalone": ""}[isolation]
    return candidate, f"legado-full-{run_id}-{attempt}{suffix}"


class GitHubResumeMetadataTests(unittest.TestCase):
    def verify(self, run_meta, artifacts, **overrides):
        options = {
            "expected_repo": REPO,
            "expected_sha": SHA,
            "expected_run_id": str(RUN_ID),
            "isolation": "trial",
            "artifact_role": "both",
            "now": NOW,
        }
        options.update(overrides)
        candidate, full = candidate_names(options["isolation"], run_meta)
        if "expected_artifact" not in options and options["artifact_role"] in ("full", "both"):
            options["expected_artifact"] = full
        return resume.verify_github_resume_metadata(run_meta, artifacts, **options)

    def valid_trial(self):
        run_meta = run_fixture()
        candidate, full = candidate_names("trial", run_meta)
        artifacts = artifacts_doc(
            run_meta,
            artifact(candidate, run_meta, artifact_id=101),
            artifact("legado-trial-plan-51633962742-1", run_meta, artifact_id=102),
            artifact(full, run_meta, artifact_id=103),
        )
        return run_meta, artifacts, candidate, full

    def test_trial_production_standalone_positive_provenance(self):
        run_meta, artifacts, candidate, full = self.valid_trial()
        result = self.verify(run_meta, artifacts)
        self.assertTrue(result["verified"])
        self.assertEqual(result["candidate_artifact"], candidate)
        self.assertEqual(result["full_artifact"], full)
        self.assertEqual(result["run_attempt"], 1)
        self.assertEqual(result["workflow_path"], ".github/workflows/legado-automation-trial.yml")
        text = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("http", text)
        self.assertNotIn("archive_download_url", text)

        for isolation, event in (("production", "schedule"), ("production", "workflow_dispatch")):
            with self.subTest(isolation=isolation, event=event):
                run_meta = run_fixture(isolation=isolation, event=event)
                candidate, full = candidate_names(isolation, run_meta)
                artifacts = artifacts_doc(
                    run_meta,
                    artifact(candidate, run_meta, artifact_id=201),
                    artifact(full, run_meta, artifact_id=202),
                )
                result = self.verify(
                    run_meta, artifacts, isolation=isolation,
                )
                self.assertEqual(result["candidate_artifact"], candidate)
                self.assertEqual(result["full_artifact"], full)
                self.assertEqual(result["isolation"], "production")
        run_meta = run_fixture(isolation="standalone")
        _candidate, full = candidate_names("standalone", run_meta)
        artifacts = artifacts_doc(run_meta, artifact(full, run_meta, artifact_id=301))
        result = self.verify(
            run_meta, artifacts, isolation="standalone", artifact_role="full",
            expected_artifact=full, expected_branch="ci/md3-pilot-full",
        )
        self.assertEqual(result["full_artifact"], full)
        self.assertEqual(result["workflow_path"], ".github/workflows/legado-full.yml")

    def test_rejects_wrong_repository_fork_workflow_event_branch_commit_run_and_attempt(self):
        run_meta, artifacts, _candidate, full = self.valid_trial()
        cases = [
            ("RESUME_REPOSITORY_MISMATCH", run_fixture(repo="elsewhere/repo"), artifacts),
            ("RESUME_FORK_OR_SOURCE_REPO_REJECTED", run_fixture(head_repo="fork/repo"), artifacts),
            ("RESUME_WORKFLOW_PATH_MISMATCH", run_fixture(path=".github/workflows/other.yml"), artifacts),
            ("RESUME_EVENT_REJECTED", run_fixture(event="pull_request"), artifacts),
            ("RESUME_EVENT_REJECTED", run_fixture(event="pull_request_target"), artifacts),
            ("RESUME_EVENT_REJECTED", run_fixture(event="fork"), artifacts),
            ("RESUME_BRANCH_MISMATCH", run_fixture(branch="main"), artifacts),
            ("RESUME_COMMIT_MISMATCH", run_fixture(sha="0" * 40), artifacts),
            ("RESUME_RUN_ID_MISMATCH", run_fixture(run_id=RUN_ID + 1), artifacts),
            ("RESUME_RUN_NOT_COMPLETED", run_fixture(status="in_progress", conclusion=None), artifacts),
            ("RESUME_PULL_REQUEST_REJECTED", run_fixture(pull_requests=[{"number": 1}]), artifacts),
        ]
        for code, bad_run, bad_artifacts in cases:
            with self.subTest(code=code, bad_run=bad_run):
                with self.assertRaisesRegex(ValueError, code):
                    self.verify(bad_run, bad_artifacts)

        # An artifact created by another run/attempt cannot be adopted.
        other_candidate = artifact("legado-trial-candidates-51633962742-2", run_meta)
        wrong_attempt = artifacts_doc(
            run_meta, other_candidate, artifact(full, run_meta, artifact_id=103)
        )
        with self.assertRaisesRegex(ValueError, "RESUME_ARTIFACT_MISSING"):
            self.verify(run_meta, wrong_attempt)
        with self.assertRaisesRegex(ValueError, "RESUME_RUN_ATTEMPT_MISMATCH"):
            self.verify(run_meta, artifacts, expected_run_attempt="2")

    def test_rejects_artifact_expiry_mismatched_ownership_extra_or_cross_isolation(self):
        run_meta, _artifacts, candidate, full = self.valid_trial()
        bad_artifacts_cases = [
            ("RESUME_ARTIFACT_EXPIRED", artifacts_doc(
                run_meta, artifact(candidate, run_meta, expired=True),
                artifact(full, run_meta, artifact_id=103))),
            ("RESUME_ARTIFACT_EXPIRED", artifacts_doc(
                run_meta, artifact(candidate, run_meta, expires_at="2026-12-24T00:00:00Z"),
                artifact(full, run_meta, artifact_id=103))),
            ("RESUME_ARTIFACT_OWNERSHIP_MISMATCH", artifacts_doc(
                run_meta, artifact(candidate, run_meta, owner={
                    "id": RUN_ID + 1,
                    "repository_id": run_meta["repository"]["id"],
                    "head_repository_id": run_meta["head_repository"]["id"],
                    "head_branch": run_meta["head_branch"],
                    "head_sha": run_meta["head_sha"],
                }), artifact(full, run_meta, artifact_id=103))),
            ("RESUME_ARTIFACT_OWNERSHIP_MISMATCH", artifacts_doc(
                run_meta, artifact(candidate, run_meta, owner={
                    "id": RUN_ID,
                    "repository_id": run_meta["repository"]["id"],
                    "head_repository_id": run_meta["head_repository"]["id"],
                    "head_branch": run_meta["head_branch"],
                    "head_sha": "0" * 40,
                }), artifact(full, run_meta, artifact_id=103))),
            ("RESUME_ARTIFACT_AMBIGUOUS", artifacts_doc(
                run_meta, artifact(candidate, run_meta, artifact_id=101),
                artifact(candidate, run_meta, artifact_id=104),
                artifact(full, run_meta, artifact_id=103))),
        ]
        for code, bad in bad_artifacts_cases:
            with self.subTest(code=code):
                with self.assertRaisesRegex(ValueError, code):
                    self.verify(run_meta, bad)
        # Trial artifacts/name template cannot be used in production isolation.
        production = run_fixture(isolation="production")
        with self.assertRaisesRegex(ValueError, "RESUME_ARTIFACT_MISSING"):
            self.verify(
                production, _artifacts, isolation="production",
                expected_artifact=full,
            )
        with self.assertRaisesRegex(ValueError, "RESUME_ARTIFACT_NAME_MISMATCH"):
            self.verify(run_meta, _artifacts, expected_artifact="legado-full-wrong")
        with self.assertRaisesRegex(ValueError, "RESUME_CANDIDATE_ISOLATION_UNSUPPORTED"):
            standalone = run_fixture(isolation="standalone")
            self.verify(
                standalone, artifacts_doc(standalone),
                isolation="standalone", artifact_role="candidate",
            )

    def test_rejects_run_id_with_whitespace_sign_or_leading_zero(self):
        run_meta, artifacts, _candidate, _full = self.valid_trial()
        for bad_run_id in ("0", "0123", "-1", "+123", " 123", "123 ", "12 3", "１２３"):
            with self.subTest(run_id=bad_run_id):
                with self.assertRaisesRegex(ValueError, "RESUME_RUN_ID_INVALID"):
                    self.verify(run_meta, artifacts, expected_run_id=bad_run_id)

    def test_verify_metadata_cli_writes_sanitized_report_and_github_output(self):
        run_meta, artifacts, candidate, full = self.valid_trial()
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            run_path = tmp / "run.json"
            artifacts_path = tmp / "artifacts.json"
            out_path = tmp / "verified.json"
            output_path = tmp / "github-output.txt"
            run_path.write_text(json.dumps(run_meta), encoding="utf-8")
            artifacts_path.write_text(json.dumps(artifacts), encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable, "-B", "tools/legado_resume.py", "verify-metadata",
                    "--run-json", str(run_path),
                    "--artifacts-json", str(artifacts_path),
                    "--expected-repo", REPO,
                    "--expected-sha", SHA,
                    "--run-id", str(RUN_ID),
                    "--isolation", "trial",
                    "--artifact-role", "both",
                    "--expected-artifact", full,
                    "--expected-branch", "ci/md3-automation-trial",
                    "--now", "2026-12-25T01:00:00Z",
                    "--output", str(out_path),
                    "--github-output", str(output_path),
                ],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads(out_path.read_text("utf-8"))
            self.assertTrue(report["verified"])
            self.assertNotIn("http", json.dumps(report))
            outputs = output_path.read_text("utf-8")
            self.assertIn(f"candidate_artifact={candidate}\n", outputs)
            self.assertIn(f"full_artifact={full}\n", outputs)
            self.assertIn("run_attempt=1\n", outputs)


class CandidateResumeValidationTests(unittest.TestCase):
    def make_prior(self, tmp):
        prior = tmp / "prior"
        prior.mkdir()
        export = json.loads(DEFAULT_EXPORT.read_text("utf-8"))
        meta = json.loads(DEFAULT_META.read_text("utf-8"))
        sources, items, meta_doc, summary = candidates.merge_candidate_sources([
            {"kind": "weekly", "sources": export, "items": meta["items"]},
            {"kind": "history", "sources": copy.deepcopy(export), "items": copy.deepcopy(meta["items"])},
        ])
        export_bytes = candidates._json_bytes(sources)
        meta_bytes = candidates._json_bytes(meta_doc)
        (prior / "export.json").write_bytes(export_bytes)
        (prior / "meta.json").write_bytes(meta_bytes)
        (prior / "daily-candidate-source.json").write_bytes(candidates._json_bytes(summary))
        _snapshot, manifest = candidates.prepare_candidate_extension(
            SNAPSHOT, prior / "export.json", prior / "meta.json", "daily"
        )
        (prior / "daily-candidate-manifest.json").write_bytes(candidates._json_bytes(manifest))
        (prior / "history-recovery.json").write_bytes(candidates._json_bytes({
            "status": "recovered",
            "raw_history_uploaded": False,
            "historical_recovered_source_rows": 0,
        }))
        return prior, manifest

    def test_reuse_candidate_rebuilds_same_snapshot_and_manifest_without_collection(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            prior, manifest = self.make_prior(tmp)
            out = tmp / "out"
            report = resume.reuse_candidate_sources(
                prior, ROOT, SNAPSHOT, "daily", out, require_history_recovery=True
            )
            self.assertTrue(report["reused"])
            self.assertEqual(report["candidate_count"], 38)
            self.assertEqual(report["total_sources"], 249)
            self.assertEqual(report["snapshot_sha256"], manifest["snapshot_sha256"])
            self.assertEqual(
                (out / "daily-candidate-manifest.json").read_bytes(),
                candidates._json_bytes(manifest),
            )
            rebuilt = json.loads((out / "daily-candidate-manifest.json").read_text("utf-8"))
            self.assertEqual(rebuilt, manifest)
            snapshot_bytes = (out / "daily-candidate-snapshot.json").read_bytes()
            self.assertEqual(
                hashlib.sha256(snapshot_bytes).hexdigest(), manifest["snapshot_sha256"]
            )
            self.assertEqual(
                (out / "daily-candidate-source/export.json").read_bytes(),
                (prior / "export.json").read_bytes(),
            )
            self.assertTrue((out / "history-recovery.json").is_file())
            self.assertTrue((out / "candidate-resume.json").is_file())
            self.assertNotIn("http", json.dumps(report))

    def test_rejects_tampered_digests_manifest_extra_fields_expired_and_unsafe_history(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            prior, _manifest = self.make_prior(tmp)

            def expect(code, mutate):
                bad = tmp / f"bad-{code}"
                shutil.copytree(prior, bad)
                mutate(bad)
                with self.assertRaisesRegex(ValueError, code):
                    resume.reuse_candidate_sources(
                        bad, ROOT, SNAPSHOT, "daily", tmp / f"out-{code}",
                        require_history_recovery=True,
                    )

            def edit_json(path, fn):
                doc = json.loads(path.read_text("utf-8"))
                fn(doc)
                path.write_bytes(candidates._json_bytes(doc))

            expect("RESUME_CANDIDATE_SOURCE_EXPORT_DIGEST_MISMATCH", lambda p: (
                (p / "export.json").write_bytes((p / "export.json").read_bytes() + b" ")
            ))
            expect("RESUME_CANDIDATE_SOURCE_EXTRA_FIELD", lambda p: edit_json(
                p / "daily-candidate-source.json", lambda d: d.__setitem__("extra", True)
            ))
            expect("RESUME_CANDIDATE_MANIFEST_EXTRA_FIELD", lambda p: edit_json(
                p / "daily-candidate-manifest.json", lambda d: d.__setitem__("extra", True)
            ))
            expect("RESUME_CANDIDATE_BASE_MISMATCH", lambda p: edit_json(
                p / "daily-candidate-manifest.json",
                lambda d: d.__setitem__("base_snapshot_sha256", "0" * 64),
            ))
            expect("RESUME_HISTORY_RECOVERY_UNSAFE", lambda p: edit_json(
                p / "history-recovery.json",
                lambda d: d.__setitem__("note", "https://leak.example.org"),
            ))
            expect("RESUME_HISTORY_RECOVERY_MISSING", lambda p: (
                (p / "history-recovery.json").unlink()
            ))
            # Rebuilt manifest must match the prior manifest exactly.
            expect("RESUME_CANDIDATE_MANIFEST_MISMATCH", lambda p: edit_json(
                p / "daily-candidate-manifest.json",
                lambda d: d["candidates"][0].__setitem__("candidate_id", "tampered"),
            ))
            # Legacy manifests without snapshot_mode normalize to extended in
            # memory only; the original manifest bytes/digest stay unchanged.
            legacy = tmp / "legacy-manifest"
            shutil.copytree(prior, legacy)
            manifest_path = legacy / "daily-candidate-manifest.json"
            doc = json.loads(manifest_path.read_text("utf-8"))
            doc.pop("snapshot_mode")
            manifest_path.write_bytes(candidates._json_bytes(doc))
            original_digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
            legacy_out = tmp / "legacy-out"
            legacy_report = resume.reuse_candidate_sources(
                legacy, ROOT, SNAPSHOT, "daily", legacy_out,
                require_history_recovery=True,
            )
            self.assertTrue(legacy_report["reused"])
            self.assertEqual(legacy_report["preview_manifest_sha256"], original_digest)
            self.assertEqual(manifest_path.read_bytes(), candidates._json_bytes(doc))
            rebuilt_legacy = json.loads((legacy_out / "daily-candidate-manifest.json").read_text("utf-8"))
            self.assertEqual(rebuilt_legacy["snapshot_mode"], "extended")
            self.assertEqual(rebuilt_legacy, dict(doc, snapshot_mode="extended"))

            # Unknown snapshot_mode is rejected rather than defaulted.
            unknown = tmp / "unknown-mode"
            shutil.copytree(prior, unknown)
            edit_json(unknown / "daily-candidate-manifest.json",
                      lambda d: d.__setitem__("snapshot_mode", "unknown"))
            with self.assertRaisesRegex(ValueError, "RESUME_CANDIDATE_MANIFEST_INVALID"):
                resume.reuse_candidate_sources(
                    unknown, ROOT, SNAPSHOT, "daily", tmp / "unknown-out",
                    require_history_recovery=True,
                )

    def test_candidates_only_rebuild_is_strict_by_mode_and_local_global_indices(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            prior, _ = self.make_prior(tmp)
            # Rebuild the same trusted source as candidates_only with local
            # indices 0..M-1 and global_snapshot_index = base_count + local.
            mode_dir = tmp / "mode-prior"
            mode_dir.mkdir()
            for name in ("export.json", "meta.json", "daily-candidate-source.json",
                         "history-recovery.json"):
                (mode_dir / name).write_bytes((prior / name).read_bytes())
            snapshot, manifest = candidates.prepare_candidate_extension(
                SNAPSHOT, mode_dir / "export.json", mode_dir / "meta.json",
                "daily", candidates_only=True,
            )
            (mode_dir / "daily-candidate-manifest.json").write_bytes(
                candidates._json_bytes(manifest)
            )
            out = tmp / "mode-out"
            report = resume.reuse_candidate_sources(
                mode_dir, ROOT, SNAPSHOT, "daily", out,
                require_history_recovery=True,
            )
            self.assertTrue(report["reused"])
            self.assertEqual(report["candidate_count"], len(snapshot))
            self.assertEqual(report["total_sources"], len(snapshot))
            rebuilt = json.loads((out / "daily-candidate-manifest.json").read_text("utf-8"))
            self.assertEqual(rebuilt["snapshot_mode"], "candidates_only")
            self.assertEqual([c["candidate_index"] for c in rebuilt["candidates"]],
                             list(range(len(snapshot))))
            base_count = len(json.loads(SNAPSHOT.read_text("utf-8")))
            self.assertEqual(
                [c["global_snapshot_index"] for c in rebuilt["candidates"]],
                [base_count + i for i in range(len(snapshot))],
            )

            def edit_mode_manifest(fn):
                bad = tmp / "mode-bad"
                if bad.exists():
                    shutil.rmtree(bad)
                shutil.copytree(mode_dir, bad)
                path = bad / "daily-candidate-manifest.json"
                doc = json.loads(path.read_text("utf-8"))
                fn(doc)
                path.write_bytes(candidates._json_bytes(doc))
                return bad

            for label, fn in (
                ("index", lambda d: d["candidates"][0].__setitem__("candidate_index", 1)),
                ("global", lambda d: d["candidates"][0].__setitem__("global_snapshot_index", 0)),
                ("extra", lambda d: d.__setitem__("extra", True)),
                ("missing-mode", lambda d: d.pop("snapshot_mode")),
            ):
                bad = edit_mode_manifest(fn)
                expected = "RESUME_CANDIDATE_MANIFEST_INVALID" if label in ("index", "global") else "RESUME_CANDIDATE_MANIFEST"
                with self.assertRaisesRegex(ValueError, expected):
                    resume.reuse_candidate_sources(
                        bad, ROOT, SNAPSHOT, "daily", tmp / f"bad-out-{label}",
                        require_history_recovery=True,
                    )


def _bash_path(path: Path) -> str:
    if os.name != "nt":
        return str(path)
    if GIT_CYGPATH.exists():
        result = subprocess.run(
            [str(GIT_CYGPATH), "-u", str(path)], capture_output=True, text=True, check=True
        )
        return result.stdout.strip()
    return path.as_posix()


def _job_block(text: str, name: str) -> str:
    marker = f"  {name}:\n"
    start = text.index(marker) + len(marker)
    match = re.search(r"(?m)^  [A-Za-z0-9_-]+:\s*$", text[start:])
    return text[start:start + match.start()] if match else text[start:]


def _job_steps(text: str, name: str) -> list[str]:
    job = _job_block(text, name)
    return [part for part in re.split(r"(?m)(?=^      - )", job) if part.startswith("      - ")]


def run_entry_guard(workflow: Path, job_name: str, *, run_id: str, artifact: str,
                    artifact_suffix: str | None = None, extra_env: dict[str, str] | None = None):
    """Execute the workflow's actual first-step guard in an isolated offline shell."""
    if not BASH:
        raise unittest.SkipTest("bash is required for workflow guard execution")
    steps = _job_steps(workflow.read_text("utf-8"), job_name)
    matches = [step for step in steps if "id: resume-input-guard" in step]
    if len(matches) != 1:
        raise AssertionError("workflow must have exactly one resume-input-guard step")
    step = matches[0]
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("RESUME_") or key in {
            "ARTIFACT_SUFFIX", "SNAPSHOT_MODE", "CANDIDATE_KIND", "CANDIDATE_ARTIFACT",
        }:
            env.pop(key)
    run_marker = "        run: |\n"
    env_block, run_block = step.split(run_marker, 1)
    for line in env_block.splitlines():
        match = re.match(r"^          ([A-Za-z0-9_]+): (.+)$", line)
        if match and "${{" not in match.group(2):
            env[match.group(1)] = match.group(2).strip().strip("'\"")
    env["RESUME_RUN_ID"] = run_id
    env["RESUME_ARTIFACT"] = artifact
    if artifact_suffix is not None:
        env["ARTIFACT_SUFFIX"] = artifact_suffix
    if extra_env:
        env.update(extra_env)
    script_lines = []
    for line in run_block.splitlines():
        if line.startswith("          "):
            script_lines.append(line[10:])
        elif line == "":
            script_lines.append("")
        else:
            break
    script = "\n".join(script_lines) + "\n"
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        fake_bin = root / "bin"
        fake_bin.mkdir()
        work = root / "work"
        work.mkdir()
        log = root / "forbidden.log"
        for command in ("curl", "gh", "adb", "git", "python", "python3"):
            fake = fake_bin / command
            fake.write_text(
                "#!/usr/bin/env bash\n"
                "printf '%s %s\\n' \"$0\" \"$*\" >> \"$RESUME_FORBIDDEN_LOG\"\n"
                "exit 99\n",
                encoding="utf-8", newline="\n",
            )
            os.chmod(fake, 0o755)
        env["PATH"] = f"{_bash_path(fake_bin)}:{env.get('PATH', '')}"
        env["RESUME_FORBIDDEN_LOG"] = _bash_path(log)
        proc = subprocess.run(
            [BASH, "-c", script],
            cwd=str(work), env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30,
        )
        forbidden = log.read_text("utf-8") if log.exists() else ""
        created = [str(path.relative_to(work)) for path in work.rglob("*")]
    return proc, forbidden, created


class ResumeInputGuardTests(unittest.TestCase):
    SUFFIXES = {"trial": "-trial", "production": "-daily", "standalone": ""}

    def artifact_for(self, mode: str, run_id: str = "51633962742", attempt: str = "1") -> str:
        return f"legado-full-{run_id}-{attempt}{self.SUFFIXES[mode]}"

    def assert_guard(self, mode: str, run_id: str, artifact: str, *,
                     ok: bool, code: str | None = None, suffix: str | None = None):
        workflow, job = WORKFLOWS[mode]
        actual_suffix = suffix if suffix is not None else self.SUFFIXES[mode]
        proc, forbidden, created = run_entry_guard(
            workflow, job, run_id=run_id, artifact=artifact,
            artifact_suffix=actual_suffix,
        )
        self.assertEqual(forbidden, "", "guard must not execute external commands")
        self.assertEqual(created, [], "guard must not create files or artifacts")
        if ok:
            self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
            report = json.loads(proc.stdout)
            self.assertTrue(report["resume_enabled"], report)
            self.assertEqual(report["mode"], mode)
            self.assertNotIn("http", proc.stdout)
        else:
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            self.assertEqual(proc.stdout, "")
            if code:
                self.assertIn(code, proc.stderr)

    def test_double_empty_keeps_first_and_scheduled_paths_valid(self):
        for mode in HISTORICAL_WORKFLOWS:
            with self.subTest(mode=mode):
                workflow, job = WORKFLOWS[mode]
                proc, forbidden, created = run_entry_guard(
                    workflow, job, run_id="", artifact="",
                    artifact_suffix=self.SUFFIXES[mode],
                )
                self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
                self.assertEqual(json.loads(proc.stdout)["resume_enabled"], False)
                self.assertEqual(forbidden, "")
                self.assertEqual(created, [])
        # The callee keeps valid double-empty for workflow_call suffixes too.
        workflow, job = WORKFLOWS["standalone"]
        for suffix in self.SUFFIXES.values():
            with self.subTest(callee_suffix=suffix):
                proc, forbidden, created = run_entry_guard(
                    workflow, job, run_id="", artifact="", artifact_suffix=suffix,
                )
                self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
                self.assertEqual(json.loads(proc.stdout)["resume_enabled"], False)
                self.assertEqual(forbidden, "")
                self.assertEqual(created, [])

    def test_valid_paired_run_id_and_artifact_across_modes(self):
        for mode in ("trial",):
            with self.subTest(mode=mode):
                self.assert_guard(mode, "51633962742", self.artifact_for(mode), ok=True)
                self.assert_guard(mode, "9", self.artifact_for(mode, "9", "27"), ok=True)
        # Direct full workflow standalone mode and reusable-call suffix modes.
        workflow, job = WORKFLOWS["standalone"]
        for mode in ("trial", "production", "standalone"):
            with self.subTest(callee_mode=mode):
                proc, forbidden, created = run_entry_guard(
                    workflow, job,
                    run_id="51633962742", artifact=self.artifact_for(mode),
                    artifact_suffix=self.SUFFIXES[mode],
                )
                self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
                report = json.loads(proc.stdout)
                self.assertEqual(report["resume_enabled"], True)
                self.assertEqual(report["mode"], mode)
                self.assertEqual(forbidden, "")
                self.assertEqual(created, [])

    def test_rejects_missing_blank_or_invalid_run_id_before_any_work(self):
        valid = {mode: self.artifact_for(mode) for mode in HISTORICAL_WORKFLOWS}
        for mode in HISTORICAL_WORKFLOWS:
            with self.subTest(mode=mode):
                self.assert_guard(
                    mode, "51633962742", "", ok=False, code="RESUME_INPUT_PAIR_REQUIRED"
                )
                self.assert_guard(
                    mode, "", valid[mode], ok=False, code="RESUME_INPUT_PAIR_REQUIRED"
                )
                self.assert_guard(
                    mode, " ", valid[mode], ok=False, code="RESUME_RUN_ID_INVALID"
                )
                self.assert_guard(
                    mode, "51633962742", " ", ok=False,
                    code="RESUME_ARTIFACT_NAME_MISMATCH",
                )
                self.assert_guard(
                    mode, " ", " ", ok=False, code="RESUME_RUN_ID_INVALID"
                )
                for bad_run_id in (
                    "0", "00", "0123", "-1", "+123", "12a", "1 2", "123 ",
                    " 123", "123\n", "１２３",
                ):
                    with self.subTest(mode=mode, bad_run_id=bad_run_id):
                        self.assert_guard(
                            mode, bad_run_id, valid[mode], ok=False,
                            code="RESUME_RUN_ID_INVALID",
                        )

    def test_rejects_artifact_not_matching_mode_run_id_or_positive_attempt(self):
        for mode in HISTORICAL_WORKFLOWS:
            run_id = "51633962742"
            bad_artifacts = [
                self.artifact_for(mode, "51633962743"),
                f"legado-full-{run_id}-0{self.SUFFIXES[mode]}",
                f"legado-full-{run_id}-01{self.SUFFIXES[mode]}",
                f"legado-full-{run_id}-{self.SUFFIXES[mode]}",
                f"legado-full-{run_id}-x{self.SUFFIXES[mode]}",
                f"legado-full-{run_id}-1{self.SUFFIXES[mode]}x",
                f"legado-full-{run_id}-1{self.SUFFIXES[mode]} ",
                f"legado-full-{run_id}-1{self.SUFFIXES[mode]}\n",
                f" legado-full-{run_id}-1{self.SUFFIXES[mode]}",
                f"legado-full-0{run_id}-1{self.SUFFIXES[mode]}",
                f"legado-trial-candidates-{run_id}-1",
                f"legado-daily-candidates-{run_id}-1",
            ]
            # Every other isolation's suffix is rejected in this mode.
            for other_mode, suffix in self.SUFFIXES.items():
                if other_mode != mode:
                    bad_artifacts.append(f"legado-full-{run_id}-1{suffix}")
            for artifact in bad_artifacts:
                with self.subTest(mode=mode, artifact=artifact):
                    self.assert_guard(
                        mode, run_id, artifact, ok=False,
                        code="RESUME_ARTIFACT_NAME_MISMATCH",
                    )

    def test_production_resume_guard_removed_historical_entrypoints_retained(self):
        automation = ROOT / ".github/workflows/legado-automation.yml"
        text = automation.read_text("utf-8")
        top = text.split("\njobs:\n", 1)[0]
        self.assertIn("workflow_dispatch:", top)
        self.assertIn("now_utc:", top)
        for removed in (
            "resume_run_id:", "resume_artifact:", "id: resume-input-guard",
            "resume-metadata", "legado_resume.py", "Download trusted prior daily candidate source",
            "from trusted prior candidate source without recollection",
            "--isolation production",
        ):
            self.assertNotIn(removed, text, removed)
        plan = _job_block(text, "plan")
        self.assertNotIn("resume-input-guard", plan)
        # The first plan step is now ordinary checkout, with no guard that
        # would conflict with PR/main sources.yml unittest discover.
        steps = _job_steps(text, "plan")
        self.assertIn("actions/checkout@", steps[0])
        self.assertIn("tools/legado_automation.py plan", plan)
        # Historical trial and official-engine full still execute their actual
        # resume input guard, including production suffix passed to the callee.
        for mode in ("trial", "standalone"):
            workflow, job = HISTORICAL_WORKFLOWS[mode]
            guard_text = workflow.read_text("utf-8")
            self.assertIn("resume_run_id:", guard_text)
            self.assertIn("resume_artifact:", guard_text)
            self.assertIn("id: resume-input-guard", guard_text)
            self.assertIn("legado_resume.py", guard_text)
            proc, forbidden, created = run_entry_guard(
                workflow, job, run_id="", artifact="",
                artifact_suffix=self.SUFFIXES[mode],
            )
            self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
            self.assertEqual(json.loads(proc.stdout)["resume_enabled"], False)
            self.assertEqual(forbidden, "")
            self.assertEqual(created, [])
        proc, forbidden, created = run_entry_guard(
            WORKFLOWS["standalone"][0], WORKFLOWS["standalone"][1],
            run_id="51633962742", artifact=self.artifact_for("production"),
            artifact_suffix="-daily",
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        self.assertTrue(json.loads(proc.stdout)["resume_enabled"])
        self.assertEqual(forbidden, "")
        self.assertEqual(created, [])
        # Production current lightweight workflow still exists and has no old
        # official-engine recovery steps.
        self.assertIn("tools/legado_light.py validate", text)
        self.assertIn("--candidates-only", text)

    def test_daily_candidates_suffix_only_allows_production_candidates_only_new_run(self):
        workflow = ROOT / ".github/workflows/legado-full.yml"
        candidates_env = {
            "SNAPSHOT_MODE": "candidates_only",
            "CANDIDATE_KIND": "daily",
            "CANDIDATE_ARTIFACT": "legado-daily-candidates-51633962742-1",
        }
        for job in ("android-full", "shard-plan"):
            with self.subTest(job=job):
                proc, forbidden, created = run_entry_guard(
                    workflow, job, run_id="", artifact="",
                    artifact_suffix="-daily-candidates", extra_env=candidates_env,
                )
                self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
                report = json.loads(proc.stdout)
                self.assertEqual(report["mode"], "production")
                self.assertFalse(report["resume_enabled"])
                self.assertEqual(forbidden, "")
                self.assertEqual(created, [])

                wrong_mode_env = dict(candidates_env, SNAPSHOT_MODE="extended")
                proc, forbidden, created = run_entry_guard(
                    workflow, job, run_id="", artifact="",
                    artifact_suffix="-daily-candidates", extra_env=wrong_mode_env,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("RESUME_SNAPSHOT_MODE_MISMATCH", proc.stderr)
                self.assertEqual(forbidden, "")
                self.assertEqual(created, [])

                # Production base suffix rejects candidates_only mode.
                proc, _forbidden, _created = run_entry_guard(
                    workflow, job, run_id="", artifact="",
                    artifact_suffix="-daily",
                    extra_env={"SNAPSHOT_MODE": "candidates_only"},
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("RESUME_SNAPSHOT_MODE_MISMATCH", proc.stderr)

                for field, value, code in (
                    ("CANDIDATE_KIND", "weekly", "DAILY_CANDIDATES_KIND_INVALID"),
                    ("CANDIDATE_ARTIFACT", "", "DAILY_CANDIDATES_ARTIFACT_REQUIRED"),
                ):
                    bad_env = dict(candidates_env)
                    bad_env[field] = value
                    proc, _forbidden, _created = run_entry_guard(
                        workflow, job, run_id="", artifact="",
                        artifact_suffix="-daily-candidates", extra_env=bad_env,
                    )
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn(code, proc.stderr)

                # Any resume parameter conflicts with production candidates-only.
                for run_id, artifact in (
                    ("51633962742", "legado-full-51633962742-1-daily-candidates"),
                    ("51633962742", ""),
                    ("", "legado-full-51633962742-1-daily-candidates"),
                ):
                    proc, _forbidden, _created = run_entry_guard(
                        workflow, job, run_id=run_id, artifact=artifact,
                        artifact_suffix="-daily-candidates", extra_env=candidates_env,
                    )
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn("RESUME_DAILY_CANDIDATES_FORBIDDEN", proc.stderr)

                proc, forbidden, created = run_entry_guard(
                    workflow, job, run_id="", artifact="",
                    artifact_suffix="-weekly", extra_env=candidates_env,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("RESUME_ARTIFACT_SUFFIX_INVALID", proc.stderr)
                self.assertEqual(forbidden, "")
                self.assertEqual(created, [])

    def test_full_workflow_rejects_unknown_artifact_suffix_at_entry(self):
        workflow, job = WORKFLOWS["standalone"]
        for run_id, artifact in (
            ("", ""),
            ("51633962742", self.artifact_for("standalone")),
        ):
            with self.subTest(run_id=run_id):
                proc, forbidden, created = run_entry_guard(
                    workflow, job, run_id=run_id, artifact=artifact,
                    artifact_suffix="-weekly",
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("RESUME_ARTIFACT_SUFFIX_INVALID", proc.stderr)
                self.assertEqual(forbidden, "")
                self.assertEqual(created, [])


if __name__ == "__main__":
    unittest.main()
