import copy
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import legado_automation as auto  # noqa: E402
import legado_candidates  # noqa: E402
candidates = legado_candidates
import legado_full  # noqa: E402
import md3_pilot  # noqa: E402

FIX = ROOT / "tests/fixtures"
SNAPSHOT = FIX / "legado-211-baseline.json"
CHECKSUM = FIX / "legado-211-baseline.SHA256SUMS.txt"
DEFAULT_EXPORT = FIX / "legado-86-export.json"
DEFAULT_META = FIX / "legado-86-meta.json"
CURRENT_SNAPSHOT = ROOT / "dist/refresh-20261220/legado-free-text-sources.json"
CURRENT_CHECKSUM = ROOT / "dist/refresh-20261220/SHA256SUMS.txt"
FIXTURE_FILES = {
    "dist/refresh-20261220/legado-free-text-sources.json": FIX / "legado-211-baseline.json",
    "dist/refresh-20261220/SHA256SUMS.txt": FIX / "legado-211-baseline.SHA256SUMS.txt",
    "dist/refresh-20261220/README.md": ROOT / "dist/refresh-20261220/README.md",
    "dist/legado-free-text-sources.json": FIX / "legado-86-export.json",
    "dist/legado-free-text-sources.meta.json": FIX / "legado-86-meta.json",
    "SITES.md": FIX / "legado-86-SITES.md",
    "reports/verified_sources.json": FIX / "legado-86-verified_sources.json",
    "reports/verification_report.md": FIX / "legado-86-verification_report.md",
    "reports/export_validation.json": FIX / "legado-86-export_validation.json",
    "reports/public_feeds.json": FIX / "legado-86-public_feeds.json",
    "reports/history_metadata_baseline.json": ROOT / "reports/history_metadata_baseline.json",
}


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def fixture_workspace(tmp):
    ws = Path(tmp) / "workspace"
    for rel, src in FIXTURE_FILES.items():
        target = ws / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)
    return ws


class CandidateExtensionTests(unittest.TestCase):
    def test_weekly_candidates_are_filtered_and_base_snapshot_is_untouched(self):
        before = SNAPSHOT.read_bytes()
        base = json.loads(before.decode("utf-8"))
        candidate_snapshot, manifest = candidates.prepare_candidate_extension(
            SNAPSHOT, DEFAULT_EXPORT, DEFAULT_META, "weekly"
        )
        self.assertEqual(SNAPSHOT.read_bytes(), before)
        self.assertEqual(len(base), manifest["base_total_sources"])
        self.assertEqual(manifest["source_total"], 86)
        self.assertEqual(manifest["candidate_count"], 38)
        self.assertEqual(manifest["total_sources"], len(base) + 38)
        self.assertEqual(len(candidate_snapshot), len(base) + 38)
        self.assertEqual(candidate_snapshot[: len(base)], base)
        self.assertEqual(manifest["snapshot_sha256"], hashlib.sha256(candidates._json_bytes(candidate_snapshot)).hexdigest())
        self.assertGreater(manifest["rejected_count"], 0)
        self.assertIn("EXISTING_COMPLETE_SITE", manifest["rejected_reasons"])
        self.assertIn("NO_CREDENTIALS_OR_ENTRY_INELIGIBLE", manifest["rejected_reasons"])
        base_keys = {candidates.site_key(s.get("bookSourceUrl") or "") for s in base}
        added_keys = set()
        for index, source in enumerate(candidate_snapshot[len(base):]):
            self.assertIsInstance(source, dict)
            self.assertTrue(md3_pilot._eligible(source), index)
            self.assertIsNot(source.get("enabledCookieJar"), True)
            self.assertEqual(candidates.apply_filter(source).get("action"), "keep", index)
            key = candidates.site_key(source.get("bookSourceUrl") or "")
            self.assertNotIn(key, base_keys)
            self.assertNotIn(key, added_keys)
            added_keys.add(key)
        self.assertEqual(len(added_keys), 38)
        # Manifest is sanitized (no rules/URLs/names/credentials).
        text = json.dumps(manifest, ensure_ascii=False)
        self.assertNotIn("bookSourceUrl", text)
        self.assertNotIn("ruleSearch", text)
        self.assertNotIn("http://", text)
        self.assertNotIn("https://", text)

    def test_history_recheck_is_partial_repo_reproducible_coverage_without_private_path(self):
        with tempfile.TemporaryDirectory() as td:
            ws = fixture_workspace(td)
            report = candidates.history_coverage_report(ws)
        self.assertEqual(report["status"], "partial")
        self.assertTrue(report["partial_coverage"])
        self.assertEqual(report["execution_mode"], "repo_reproducible_rules_official_engine")
        self.assertTrue(report["no_private_local_path_dependency"])
        self.assertFalse(report["raw_history_uploaded"])
        self.assertFalse(report["safe_to_mutate_subscription"])
        cov = report["historical_coverage"]
        self.assertEqual(cov["reference_history_metadata_total"], 110624)
        self.assertEqual(cov["reference_history_status_counts"]["passed"], 1232)
        self.assertEqual(cov["missing_reason"], "FROZEN_HISTORY_RULES_AND_CACHE_NOT_IN_REPOSITORY")
        self.assertIn("frozen_per_candidate_rules_for_non_repo_history", cov["missing_items"])
        self.assertEqual(cov["repo_recoverable_candidates"], 38)
        self.assertEqual(cov["preserved_anomalies"], 16)
        baseline = report["historical_metadata_baseline"]
        self.assertEqual(baseline["total"], 110624)
        self.assertFalse(baseline["raw_history_uploaded"])
        self.assertNotIn("legado-free-sources", json.dumps(report, ensure_ascii=False))
        self.assertNotIn("D:\\\\Study", json.dumps(report, ensure_ascii=False))
        self.assertNotIn("bookSourceUrl", json.dumps(report, ensure_ascii=False))
        # The repository current snapshot may have grown after publish rounds;
        # coverage report must stay dynamic and never depend on the old count.
        live = candidates.history_coverage_report(ROOT)
        self.assertEqual(live["status"], "partial")
        self.assertGreaterEqual(live["repo_base_complete_rules"], 211)
        self.assertGreaterEqual(live["historical_coverage"]["preserved_anomalies"], 16)

    def test_validation_binding_rejects_tampered_manifest_or_results(self):
        candidate_snapshot, manifest = candidates.prepare_candidate_extension(
            SNAPSHOT, DEFAULT_EXPORT, DEFAULT_META, "weekly"
        )
        sha = hashlib.sha256(candidates._json_bytes(candidate_snapshot)).hexdigest()
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cand_snap = tmp / "candidate-snapshot.json"
            cand_snap.write_bytes(candidates._json_bytes(candidate_snapshot))
            manifest_path = tmp / "candidate-manifest.json"
            write_json(manifest_path, manifest)
            results, gate = auto._synthetic_full_results(candidate_snapshot, sha)
            results_path = tmp / "results.json"
            gate_path = tmp / "gate.json"
            write_json(results_path, results)
            write_json(gate_path, gate)
            validated = candidates.validate_candidate_package(
                SNAPSHOT, DEFAULT_EXPORT, DEFAULT_META, "weekly",
                manifest_path, results_path, gate_path,
            )
            self.assertEqual(len(validated["accepted"]), manifest["candidate_count"])
            self.assertEqual(validated["dropped"], [])
            self.assertEqual(validated["base_len"], len(json.loads(SNAPSHOT.read_text("utf-8"))))

            bad_manifest = copy.deepcopy(manifest)
            bad_manifest["snapshot_sha256"] = "0" * 64
            write_json(manifest_path, bad_manifest)
            with self.assertRaisesRegex(ValueError, "CANDIDATE_MANIFEST_MISMATCH"):
                candidates.validate_candidate_package(
                    SNAPSHOT, DEFAULT_EXPORT, DEFAULT_META, "weekly",
                    manifest_path, results_path, gate_path,
                )
            write_json(manifest_path, manifest)
            bad_gate = copy.deepcopy(gate)
            bad_gate["snapshot_sha256"] = "0" * 64
            write_json(gate_path, bad_gate)
            with self.assertRaisesRegex(ValueError, "CANDIDATE_RESULTS_SNAPSHOT_MISMATCH"):
                candidates.validate_candidate_package(
                    SNAPSHOT, DEFAULT_EXPORT, DEFAULT_META, "weekly",
                    manifest_path, results_path, gate_path,
                )

    def test_only_reading_pass_candidates_are_accepted_and_failures_dropped(self):
        base_snapshot = json.loads(SNAPSHOT.read_text("utf-8"))
        candidate_snapshot, manifest = candidates.prepare_candidate_extension(
            SNAPSHOT, DEFAULT_EXPORT, DEFAULT_META, "weekly"
        )
        sha = hashlib.sha256(candidates._json_bytes(candidate_snapshot)).hexdigest()
        base_len = len(base_snapshot)
        fail_indices = {base_len, base_len + 1}
        results, gate = auto._synthetic_full_results(
            candidate_snapshot, sha, fail_candidate_indices=fail_indices
        )
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            manifest_path = tmp / "manifest.json"
            results_path = tmp / "results.json"
            gate_path = tmp / "gate.json"
            write_json(manifest_path, manifest)
            write_json(results_path, results)
            write_json(gate_path, gate)
            validated = candidates.validate_candidate_package(
                SNAPSHOT, DEFAULT_EXPORT, DEFAULT_META, "weekly",
                manifest_path, results_path, gate_path,
            )
            self.assertEqual(len(validated["accepted"]), 38 - 2)
            self.assertEqual(len(validated["dropped"]), 2)
            self.assertTrue(all(d["reason"] == "READING_NOT_PASS" for d in validated["dropped"]))
            base_results, base_gate = auto._synthetic_full_results(
                base_snapshot, hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest()
            )
            extended, extended_results, summary = candidates.combine_candidate_results(
                base_snapshot, base_results, [validated]
            )
            self.assertEqual(len(extended), base_len + 36)
            self.assertEqual(summary["accepted_total"], 36)
            self.assertEqual(extended[:base_len], base_snapshot)
            added = json.loads(candidates._json_bytes(extended))
            failed_keys = {
                candidates.site_key(candidate_snapshot[i].get("bookSourceUrl") or "")
                for i in fail_indices
            }
            present_keys = {
                candidates.site_key(s.get("bookSourceUrl") or "")
                for s in added[base_len:]
            }
            self.assertFalse(failed_keys & present_keys)
            merged, report = legado_full.merge_results(
                extended, extended_results["snapshot_sha256"], extended_results
            )
            self.assertEqual(len(merged), base_len + 36)
            self.assertEqual(report["rejected_verified"], 16)
            self.assertEqual(len(report["rejected"]), 16)
            self.assertEqual(report["reading_status_counts"].get("PASS"), 195 + 36)
            self.assertEqual(report["network_groups"]["网络可达"], 195 + 36)


class TrialAndGrowthTests(unittest.TestCase):
    def test_trial_simulation_covers_merged_schedule_candidate_drop_and_read_only_guard(self):
        with tempfile.TemporaryDirectory() as td:
            ws = fixture_workspace(td)
            before = (ws / auto.FULL_SNAPSHOT).read_bytes()
            summary = auto.trial_simulate(ws)
            self.assertEqual((ws / auto.FULL_SNAPSHOT).read_bytes(), before)
        self.assertEqual(summary["schedule_task_ids"], ["full", "weekly_incremental", "monthly_history"])
        self.assertTrue(summary["schedule_merged_same_day"])
        self.assertTrue(summary["schedule_unique_tasks"])
        self.assertEqual(summary["base_total_sources"], 211)
        self.assertEqual(summary["candidate_count"], 38)
        self.assertEqual(summary["candidate_failed_dropped"], 1)
        self.assertEqual(summary["accepted_total"], 37)
        self.assertEqual(summary["published_total_sources"], 248)
        self.assertEqual(summary["base_anomalies_preserved"], 16)
        self.assertTrue(summary["old_prefix_non_group_fields_preserved"])
        self.assertFalse(summary["publish_allowed"])
        self.assertEqual(summary["publish_guard"]["reason"], "DRY_RUN_TRIAL_ONLY")
        self.assertTrue(summary["repo_snapshot_unchanged"])
        self.assertTrue(summary["default_artifact_check"]["complete"])
        self.assertEqual(summary["default_artifact_check"]["count"], 86)
        # Trial artifact is sanitized: no source rules or URLs.
        text = json.dumps(summary, ensure_ascii=False)
        self.assertNotIn("bookSourceUrl", text)
        self.assertNotIn("ruleSearch", text)
        self.assertNotIn("http://", text)
        self.assertNotIn("https://", text)

    def test_trial_simulation_is_dynamic_on_repository_current_snapshot(self):
        base = json.loads(CURRENT_SNAPSHOT.read_text("utf-8"))
        summary = auto.trial_simulate(ROOT)
        self.assertGreaterEqual(summary["base_total_sources"], 211)
        self.assertEqual(summary["base_total_sources"], len(base))
        self.assertEqual(summary["published_total_sources"], summary["base_total_sources"] + summary["accepted_total"])
        self.assertGreaterEqual(summary["base_anomalies_preserved"], 16)
        self.assertFalse(summary["publish_allowed"])
        self.assertTrue(summary["repo_snapshot_unchanged"])
        self.assertTrue(summary["default_artifact_check"]["complete"])

    def test_two_round_list_growth_keeps_plan_publish_and_checks_dynamic(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws = fixture_workspace(tmp)
            base_path = ws / auto.FULL_SNAPSHOT
            base_raw = base_path.read_bytes()
            base_sha = hashlib.sha256(base_raw).hexdigest()
            base_snapshot = json.loads(base_raw.decode("utf-8"))
            default_before = (ws / legado_candidates.DEFAULT_EXPORT).read_bytes()
            candidate_snapshot, manifest = candidates.prepare_candidate_extension(
                base_path, ws / legado_candidates.DEFAULT_EXPORT,
                ws / legado_candidates.DEFAULT_META, "weekly",
            )
            cand_sha = hashlib.sha256(candidates._json_bytes(candidate_snapshot)).hexdigest()
            cand_results, cand_gate = auto._synthetic_full_results(candidate_snapshot, cand_sha)
            base_results, base_gate = auto._synthetic_full_results(base_snapshot, base_sha)
            files = {
                "cand_manifest": tmp / "cand-manifest.json",
                "cand_results": tmp / "cand-results.json",
                "cand_gate": tmp / "cand-gate.json",
                "base_results": tmp / "base-results.json",
                "base_gate": tmp / "base-gate.json",
            }
            write_json(files["cand_manifest"], manifest)
            write_json(files["cand_results"], cand_results)
            write_json(files["cand_gate"], cand_gate)
            write_json(files["base_results"], base_results)
            write_json(files["base_gate"], base_gate)
            out1 = tmp / "round1"
            pub1 = auto.prepare_publish_candidate(
                ws, files["base_results"], files["base_gate"], out1,
                expected_base_sha=base_sha,
                candidate_packages=[{
                    "kind": "weekly",
                    "source_export": ws / legado_candidates.DEFAULT_EXPORT,
                    "source_meta": ws / legado_candidates.DEFAULT_META,
                    "manifest": files["cand_manifest"],
                    "results": files["cand_results"],
                    "gate": files["cand_gate"],
                }],
            )
            self.assertEqual(pub1["base_total_sources"], 211)
            self.assertEqual(pub1["total_sources"], 249)
            self.assertEqual(pub1["candidate_summary"]["accepted_total"], 38)
            auto.apply_prepared_candidate(out1, ws)
            round1_sha = hashlib.sha256(base_path.read_bytes()).hexdigest()
            self.assertEqual(round1_sha, pub1["snapshot_sha256_after"])
            self.assertEqual((ws / legado_candidates.DEFAULT_EXPORT).read_bytes(), default_before)

            # Round 2: next full run on the grown 249-entry list with no 211/195
            # hardcoding anywhere; defaults remain independent and untouched.
            grown = json.loads(base_path.read_text("utf-8"))
            self.assertEqual(len(grown), 249)
            grown_sha = hashlib.sha256(base_path.read_bytes()).hexdigest()
            plan = legado_full.build_full_plan(grown, grown_sha)
            self.assertEqual(plan["total_sources"], len(grown))
            self.assertEqual(plan["eligible_sources"] + plan["rejected_sources"], len(grown))
            self.assertEqual(plan["rejected_sources"], 16)
            indices = [s["snapshot_index"] for b in plan["batches"] for s in b["samples"]]
            indices += [r["snapshot_index"] for r in plan["rejected"]]
            self.assertEqual(sorted(indices), list(range(len(grown))))
            # All default86 sites are now already in complete snapshot: no duplicate growth.
            next_snapshot, next_manifest = candidates.prepare_candidate_extension(
                base_path, ws / legado_candidates.DEFAULT_EXPORT,
                ws / legado_candidates.DEFAULT_META, "weekly",
            )
            self.assertEqual(next_manifest["candidate_count"], 0)
            self.assertEqual(len(next_snapshot), len(grown))
            round2_results, round2_gate = auto._synthetic_full_results(grown, grown_sha)
            r2_results = tmp / "round2-results.json"
            r2_gate = tmp / "round2-gate.json"
            write_json(r2_results, round2_results)
            write_json(r2_gate, round2_gate)
            out2 = tmp / "round2"
            pub2 = auto.prepare_publish_candidate(
                ws, r2_results, r2_gate, out2, expected_base_sha=round1_sha
            )
            self.assertEqual(pub2["base_total_sources"], 249)
            self.assertEqual(pub2["total_sources"], 249)
            self.assertEqual(pub2["rejected_sources"], 16)
            self.assertIsNone(pub2["candidate_summary"])
            auto.apply_prepared_candidate(out2, ws)
            self.assertEqual((ws / legado_candidates.DEFAULT_EXPORT).read_bytes(), default_before)
            # check_output snapshot validation also handles the grown list.
            sys.path.insert(0, str(ROOT / "tools"))
            from check_output import check_snapshot
            checked = check_snapshot(ws)
            self.assertEqual(checked["count"], 249)
            self.assertEqual(checked["errors"], [])

    def test_default_artifacts_must_be_complete_and_consistent(self):
        result = candidates.verify_default_artifacts(ROOT, ROOT)
        self.assertTrue(result["complete"])
        live_default = json.loads((ROOT / legado_candidates.DEFAULT_EXPORT).read_text("utf-8"))
        self.assertEqual(result["count"], len(live_default))
        self.assertGreaterEqual(result["count"], 86)
        self.assertEqual(len(json.loads(DEFAULT_EXPORT.read_text("utf-8"))), 86)
        with tempfile.TemporaryDirectory() as td:
            ws = fixture_workspace(td)
            (ws / "reports/public_feeds.json").unlink()
            with self.assertRaisesRegex(ValueError, "DEFAULT_ARTIFACT_SET_INCOMPLETE"):
                candidates.verify_default_artifacts(ws, ws)
        with tempfile.TemporaryDirectory() as td:
            ws = fixture_workspace(td)
            verified = json.loads((ws / "reports/verified_sources.json").read_text("utf-8"))
            verified["sha256"] = "0" * 64
            write_json(ws / "reports/verified_sources.json", verified)
            with self.assertRaisesRegex(ValueError, "DEFAULT_VERIFIED_SHA_MISMATCH"):
                candidates.verify_default_artifacts(ws, ws)

    def test_publish_prepare_cli_with_candidate_package_adds_only_passing_candidates(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws = fixture_workspace(tmp)
            base_path = ws / auto.FULL_SNAPSHOT
            base_sha = hashlib.sha256(base_path.read_bytes()).hexdigest()
            base_snapshot = json.loads(base_path.read_text("utf-8"))
            cand_snapshot, manifest = candidates.prepare_candidate_extension(
                base_path, ws / legado_candidates.DEFAULT_EXPORT,
                ws / legado_candidates.DEFAULT_META, "weekly",
            )
            # Drop the first candidate by marking it UNVERIFIED in results.
            cand_sha = hashlib.sha256(candidates._json_bytes(cand_snapshot)).hexdigest()
            base_len = len(base_snapshot)
            cand_results, cand_gate = auto._synthetic_full_results(
                cand_snapshot, cand_sha, fail_candidate_indices={base_len}
            )
            base_results, base_gate = auto._synthetic_full_results(base_snapshot, base_sha)
            paths = {
                "cand_manifest": tmp / "manifest.json",
                "cand_results": tmp / "cresults.json",
                "cand_gate": tmp / "cgate.json",
                "base_results": tmp / "bresults.json",
                "base_gate": tmp / "bgate.json",
            }
            write_json(paths["cand_manifest"], manifest)
            write_json(paths["cand_results"], cand_results)
            write_json(paths["cand_gate"], cand_gate)
            write_json(paths["base_results"], base_results)
            write_json(paths["base_gate"], base_gate)
            out = tmp / "prepared"
            proc = subprocess.run(
                [
                    sys.executable, "-B", "-X", "utf8", "tools/legado_automation.py", "publish-prepare",
                    "--base-dir", str(ws),
                    "--results", str(paths["base_results"]),
                    "--gate", str(paths["base_gate"]),
                    "--out-dir", str(out),
                    "--expected-base-sha", base_sha,
                    "--candidate-results", str(paths["cand_results"]),
                    "--candidate-gate", str(paths["cand_gate"]),
                    "--candidate-manifest", str(paths["cand_manifest"]),
                    "--candidate-source-export", str(ws / legado_candidates.DEFAULT_EXPORT),
                    "--candidate-source-meta", str(ws / legado_candidates.DEFAULT_META),
                    "--candidate-kind", "weekly",
                ],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True,
            )
            data = json.loads((out / "publish-manifest.json").read_text("utf-8"))
            self.assertEqual(data["base_total_sources"], 211)
            self.assertEqual(data["total_sources"], 211 + 37)
            self.assertEqual(data["candidate_summary"]["accepted_total"], 37)
            self.assertEqual(data["candidate_summary"]["packages"][0]["dropped"][0]["reason"], "READING_NOT_PASS")
            prepared = json.loads((out / auto.FULL_SNAPSHOT).read_text("utf-8"))
            self.assertEqual(len(prepared), 211 + 37)
            readme = (out / auto.FULL_README).read_text("utf-8")
            self.assertIn("本周/月度候选增入：37 条", readme)
            self.assertNotIn("bookSourceUrl", proc.stdout)

    def test_candidate_cli_prepare_snapshot_writes_manifest_and_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            snap = tmp / "candidate.json"
            manifest = tmp / "manifest.json"
            coverage = tmp / "coverage.json"
            proc = subprocess.run(
                [
                    sys.executable, "-B", "-X", "utf8", "tools/legado_candidates.py", "prepare-snapshot",
                    "--base-dir", str(ROOT), "--base-snapshot", str(SNAPSHOT),
                    "--source-export", str(DEFAULT_EXPORT), "--source-meta", str(DEFAULT_META),
                    "--kind", "history", "--out-snapshot", str(snap),
                    "--manifest", str(manifest), "--history-coverage", str(coverage),
                ],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True,
            )
            self.assertTrue(snap.is_file())
            self.assertEqual(json.loads(manifest.read_text("utf-8"))["candidate_count"], 38)
            cov = json.loads(coverage.read_text("utf-8"))
            self.assertEqual(cov["status"], "partial")
            self.assertEqual(cov["execution_mode"], "repo_reproducible_rules_official_engine")
            self.assertNotIn("bookSourceUrl", proc.stdout)


if __name__ == "__main__":
    unittest.main()
