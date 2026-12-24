import copy
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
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


if __name__ == "__main__":
    unittest.main()
