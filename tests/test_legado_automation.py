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
sys.path.insert(0, str(ROOT / "tools"))
import legado_automation as auto  # noqa: E402
import legado_full  # noqa: E402
import legado_weekly as weekly_mod  # noqa: E402

try:  # unittest discover -s tests imports top-level modules
    import test_legado_full as tf  # type: ignore
except ImportError:  # pragma: no cover
    from tests import test_legado_full as tf  # type: ignore

AUTOMATION_WORKFLOW = ROOT / ".github/workflows/legado-automation.yml"
TRIAL_WORKFLOW = ROOT / ".github/workflows/legado-automation-trial.yml"
FULL_WORKFLOW = ROOT / ".github/workflows/legado-full.yml"
SOURCES_WORKFLOW = ROOT / ".github/workflows/sources.yml"


def dt(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


class ScheduleTests(unittest.TestCase):
    def test_utc_tick_maps_to_next_beijing_day_and_merges_due_tasks(self):
        # UTC Thursday 19:17 -> Beijing Friday 03:17: daily full only.
        plan = auto.build_schedule_plan("2026-12-24T19:17:00Z")
        self.assertEqual(plan["beijing_date"], "2026-12-25")
        self.assertEqual(plan["beijing_time"], "2026-12-25T03:17:00+08:00")
        self.assertEqual(plan["task_ids"], ["full"])
        self.assertFalse(plan["merged_same_day"])

        # UTC Friday 19:17 -> Beijing Saturday 03:17: full + weekly once.
        plan = auto.build_schedule_plan("2026-12-25T19:17:00Z")
        self.assertEqual(plan["beijing_date"], "2026-12-26")
        self.assertEqual(plan["weekday"], 5)
        self.assertEqual(plan["task_ids"], ["full", "weekly_incremental"])
        self.assertTrue(plan["merged_same_day"])
        self.assertEqual([t["id"] for t in plan["tasks"]], ["full", "weekly_incremental"])
        self.assertEqual(len(set(plan["task_ids"])), len(plan["task_ids"]))

        # UTC Saturday 19:17 -> Beijing Sunday: no Saturday task.
        plan = auto.build_schedule_plan("2026-12-26T19:17:00Z")
        self.assertEqual(plan["beijing_date"], "2026-12-27")
        self.assertEqual(plan["task_ids"], ["full"])

        # UTC Dec 31 19:17 -> Beijing Jan 1 03:17: monthly recheck despite UTC
        # calendar day still being Dec 31.
        plan = auto.build_schedule_plan("2026-12-31T19:17:00Z")
        self.assertEqual(plan["beijing_date"], "2027-01-01")
        self.assertEqual(plan["task_ids"], ["full", "monthly_history"])
        self.assertTrue(plan["is_month_day_1"])

        # UTC Jan 1 19:17 -> Beijing Jan 2 Saturday: weekly only on Jan 2.
        plan = auto.build_schedule_plan("2027-01-01T19:17:00Z")
        self.assertEqual(plan["beijing_date"], "2027-01-02")
        self.assertEqual(plan["task_ids"], ["full", "weekly_incremental"])

    def test_same_day_saturday_and_month_day_1_merges_all_once(self):
        # Find a real calendar date that is both Saturday and day 1 in Beijing.
        candidates = [
            "2027-05-01", "2027-08-01", "2028-01-01", "2028-04-01",
            "2028-07-01", "2029-09-01", "2029-12-01",
        ]
        chosen = None
        for date in candidates:
            if datetime.fromisoformat(date).weekday() == 5:
                chosen = date
                break
        self.assertIsNotNone(chosen)
        previous_utc = (
            datetime.fromisoformat(chosen).replace(
                tzinfo=auto.BEIJING_TZ, hour=3, minute=17
            )
        ).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        plan = auto.build_schedule_plan(previous_utc)
        self.assertEqual(plan["beijing_date"], chosen)
        self.assertEqual(plan["task_ids"], ["full", "weekly_incremental", "monthly_history"])
        self.assertTrue(plan["merged_same_day"])
        self.assertEqual(len(plan["tasks"]), 3)

    def test_duplicate_task_inputs_are_deduplicated_in_stable_order(self):
        self.assertEqual(
            auto.merge_due_tasks(["monthly_history", "full", "weekly_incremental", "full"]),
            ["full", "weekly_incremental", "monthly_history"],
        )
        with self.assertRaises(ValueError):
            auto.merge_due_tasks(["full", "unknown"])

    def test_plan_cli_writes_sanitized_plan_and_github_outputs(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out = tmp / "plan.json"
            gh = tmp / "github-output.txt"
            proc = subprocess.run(
                [
                    sys.executable, "-B", "tools/legado_automation.py", "plan",
                    "--now-utc", "2026-12-25T19:17:00Z",
                    "--output", str(out), "--github-output", str(gh),
                ],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True,
            )
            plan = json.loads(out.read_text("utf-8"))
            self.assertEqual(plan["task_ids"], ["full", "weekly_incremental"])
            outputs = gh.read_text("utf-8")
            self.assertIn("run_key=20261226", outputs)
            self.assertIn("tasks=full,weekly_incremental", outputs)
            self.assertIn("has_weekly=true", outputs)
            self.assertIn("has_monthly=false", outputs)
            self.assertNotIn("bookSourceUrl", out.read_text("utf-8"))

    def test_naive_timestamp_is_rejected(self):
        with self.assertRaises(ValueError):
            auto.build_schedule_plan("2026-12-25T19:17:00")


class HistoryAvailabilityTests(unittest.TestCase):
    def test_repository_history_gap_is_explicit_and_fail_closed(self):
        # Fixed gap expectations use an independent fixture (aggregate reports
        # present, frozen required caches absent) instead of assuming the live
        # checkout never has reports/verification_results.json.
        with tempfile.TemporaryDirectory() as td:
            fixture = Path(td)
            for rel in auto.HISTORY_AGGREGATE_ONLY:
                p = fixture / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("{}", encoding="utf-8")
            status = auto.history_status(fixture)
            self.assertFalse(status["available"])
            self.assertEqual(status["status"], "blocked")
            self.assertEqual(status["blocked_reason"], "HISTORY_FROZEN_DATA_UNAVAILABLE")
            self.assertIn("reports/verification_results.json", status["missing_required"])
            self.assertEqual(status["present_required"], [])
            self.assertEqual(status["aggregate_only_present"],
                             list(auto.HISTORY_AGGREGATE_ONLY))
            self.assertFalse(status["safe_to_mutate_subscription"])

            # Refreshed-run scenario: verification_results.json now exists,
            # but retry/probe required files still missing -> stays blocked.
            refreshed = Path(td) / "refreshed"
            for rel in auto.HISTORY_AGGREGATE_ONLY:
                p = refreshed / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("{}", encoding="utf-8")
            vr = refreshed / "reports/verification_results.json"
            vr.parent.mkdir(parents=True, exist_ok=True)
            vr.write_text('{"results": []}', encoding="utf-8")
            refreshed_status = auto.history_status(refreshed)
            self.assertFalse(refreshed_status["available"])
            self.assertEqual(refreshed_status["status"], "blocked")
            self.assertEqual(refreshed_status["blocked_reason"],
                             "HISTORY_FROZEN_DATA_UNAVAILABLE")
            self.assertIn("reports/verification_results.json",
                          refreshed_status["present_required"])
            self.assertNotIn("reports/verification_results.json",
                             refreshed_status["missing_required"])
            self.assertIn("cache/retry-jobs-v3.json",
                          refreshed_status["missing_required"])
            self.assertFalse(refreshed_status["safe_to_mutate_subscription"])

        # Live checkout is checked against its actual current files; a run
        # may legitimately have generated verification_results.json.
        live = auto.history_status(ROOT)
        expected_present = [
            rel for rel in auto.HISTORY_REQUIRED_PATHS if (ROOT / rel).is_file()
        ]
        expected_missing = [
            rel for rel in auto.HISTORY_REQUIRED_PATHS if not (ROOT / rel).is_file()
        ]
        self.assertEqual(live["present_required"], expected_present)
        self.assertEqual(live["missing_required"], expected_missing)
        self.assertEqual(live["available"], not expected_missing)
        self.assertEqual(live["status"],
                         "available" if not expected_missing else "blocked")
        self.assertEqual(live["blocked_reason"],
                         None if not expected_missing else "HISTORY_FROZEN_DATA_UNAVAILABLE")
        self.assertEqual(live["safe_to_mutate_subscription"], not expected_missing)
        self.assertEqual(
            live["aggregate_only_present"],
            [rel for rel in auto.HISTORY_AGGREGATE_ONLY if (ROOT / rel).is_file()],
        )
        if (ROOT / "reports/verification_results.json").is_file():
            self.assertIn("reports/verification_results.json", live["present_required"])
            self.assertNotIn("reports/verification_results.json", live["missing_required"])
        else:
            self.assertIn("reports/verification_results.json", live["missing_required"])
        if expected_missing:
            self.assertFalse(live["available"])
            self.assertFalse(live["safe_to_mutate_subscription"])

    def test_history_preflight_available_only_when_all_required_files_exist(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for rel in auto.HISTORY_REQUIRED_PATHS:
                p = base / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("{}", encoding="utf-8")
            status = auto.history_status(base)
            self.assertTrue(status["available"])
            self.assertEqual(status["status"], "available")
            self.assertIsNone(status["blocked_reason"])
            out = base / "status.json"
            proc = subprocess.run(
                [
                    sys.executable, "-B", "tools/legado_automation.py", "history-status",
                    "--base-dir", str(base), "--output", str(out), "--require",
                ],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(json.loads(out.read_text("utf-8"))["available"])

    def test_history_cli_require_exits_nonzero_when_missing(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            out = base / "status.json"
            proc = subprocess.run(
                [
                    sys.executable, "-B", "tools/legado_automation.py", "history-status",
                    "--base-dir", str(base), "--output", str(out), "--require",
                ],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 3)
            self.assertEqual(json.loads(out.read_text("utf-8"))["status"], "blocked")


class PublishPreparationTests(unittest.TestCase):
    def _fixture(self, tmp):
        snapshot = copy.deepcopy(tf.synthetic_snapshot())
        snapshot[0]["bookSourceGroup"] = "网络异常,原组A"
        snapshot[1]["bookSourceGroup"] = "原组B,网络可达"
        snapshot[3]["bookSourceGroup"] = "原组D,网络异常,网络异常"
        sha = hashlib.sha256(legado_full._json_bytes(snapshot)).hexdigest()
        base = tmp / "repo"
        (base / "dist/refresh-20261220").mkdir(parents=True)
        (base / "dist/refresh-20261220/legado-free-text-sources.json").write_bytes(
            legado_full._json_bytes(snapshot)
        )
        (base / "dist/refresh-20261220/SHA256SUMS.txt").write_text(
            f"{sha}  legado-free-text-sources.json\n", encoding="utf-8", newline="\n"
        )
        (base / "dist/refresh-20261220/README.md").write_text(
            "# legacy snapshot readme\n\n原有筛选说明保持不变。\n", encoding="utf-8", newline="\n"
        )
        default = base / "dist/legado-free-text-sources.json"
        default.write_text('[{"default": 86}]\n', encoding="utf-8", newline="\n")
        default_bytes = default.read_bytes()
        plan = legado_full.build_full_plan(snapshot, sha, batch_size=2)
        b1, b2, b3 = [batch["batch_id"] for batch in plan["batches"]]
        kinds = {
            b1: ["PASS", "TIMEOUT"],
            b2: ["EMPTY_AFTER_RETRY", "UNVERIFIED"],
            b3: ["QUALITY_LOW", "CANCELLED"],
        }
        summaries = {
            bid: tf.batch_summary(plan, bid, kinds[bid]) for bid in (b1, b2, b3)
        }
        document, gate = legado_full.aggregate_full_results(
            plan, snapshot, sha, tf.COMMIT, summaries
        )
        self.assertTrue(gate["ok"], gate)
        results = tmp / "full-results.json"
        gate_path = tmp / "full-gate.json"
        write_json(results, document)
        write_json(gate_path, gate)
        return base, snapshot, sha, results, gate_path, default_bytes

    def test_prepare_candidate_updates_snapshot_checksum_readme_and_sanitized_report_only(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            base, snapshot, base_sha, results, gate, default_bytes = self._fixture(tmp)
            out = tmp / "prepared"
            manifest = auto.prepare_publish_candidate(base, results, gate, out, expected_base_sha=base_sha)
            self.assertEqual(manifest["snapshot_sha256_before"], base_sha)
            self.assertFalse(manifest["publish_allowed"])
            self.assertEqual(manifest["total_sources"], len(snapshot))
            self.assertEqual(manifest["network_groups"], {"网络可达": 3, "网络异常": 1, "未判定": 2})
            self.assertEqual(manifest["reading_failed_reachable"], 2)
            self.assertIn("FAIL", manifest["reading_status_counts"])
            self.assertEqual(set(manifest["changed_files"]), set(auto.FULL_PUBLISH_FILES))

            merged_bytes = (out / auto.FULL_SNAPSHOT).read_bytes()
            merged_sha = hashlib.sha256(merged_bytes).hexdigest()
            self.assertEqual(manifest["snapshot_sha256_after"], merged_sha)
            self.assertEqual(
                (out / auto.FULL_CHECKSUM).read_text("utf-8"),
                f"{merged_sha}  legado-free-text-sources.json\n",
            )
            readme = (out / auto.FULL_README).read_text("utf-8")
            self.assertIn("原有筛选说明保持不变", readme)
            self.assertIn(auto.README_BEGIN, readme)
            self.assertIn(merged_sha, readme)
            self.assertIn("网络可达 3；网络异常 1；未判定 2", readme)
            self.assertIn("独立于默认 86 条入口", readme)
            report = json.loads((out / auto.FULL_REPORT_JSON).read_text("utf-8"))
            self.assertEqual(report["network_groups"], {"网络可达": 3, "网络异常": 1, "未判定": 2})
            self.assertEqual(report["reading_status_counts"].get("FAIL"), 4)
            self.assertEqual(report["reading_status_counts"].get("UNVERIFIED"), 1)
            md = (out / auto.FULL_REPORT_MD).read_text("utf-8")
            self.assertIn("网络分组（仅符合规则已运行的源；与阅读状态分开）", md)
            self.assertNotIn("https://", (out / auto.FULL_REPORT_JSON).read_text("utf-8"))
            self.assertNotIn("bookSourceUrl", (out / auto.FULL_REPORT_JSON).read_text("utf-8"))

            merged = json.loads(merged_bytes.decode("utf-8"))
            for index, (old, new) in enumerate(zip(snapshot, merged)):
                self.assertEqual(
                    {k: v for k, v in new.items() if k != "bookSourceGroup"},
                    {k: v for k, v in old.items() if k != "bookSourceGroup"},
                )
                group = new.get("bookSourceGroup") or ""
                tokens = [p.strip() for p in re.split(r"[,，]", group) if p.strip()]
                self.assertFalse("网络可达" in tokens and "网络异常" in tokens, index)
            self.assertEqual(merged[0]["bookSourceGroup"], "网络可达,原组A")
            self.assertEqual(merged[1]["bookSourceGroup"], "原组B,网络异常")
            self.assertEqual(merged[3]["bookSourceGroup"], "原组D")
            self.assertEqual(merged[4], snapshot[4])
            self.assertEqual(merged[7], snapshot[7])
            self.assertEqual(merged[8], snapshot[8])

            # Re-running the same validation over the same base is deterministic.
            out2 = tmp / "prepared2"
            auto.prepare_publish_candidate(base, results, gate, out2, expected_base_sha=base_sha)
            self.assertEqual((out2 / auto.FULL_SNAPSHOT).read_bytes(), merged_bytes)
            self.assertEqual(
                (out2 / auto.FULL_README).read_text("utf-8"),
                (out / auto.FULL_README).read_text("utf-8"),
            )
            # Apply copies only the fixed whitelist; default 86 endpoint untouched.
            auto.apply_prepared_candidate(out, base)
            self.assertEqual((base / auto.FULL_SNAPSHOT).read_bytes(), merged_bytes)
            self.assertEqual((base / auto.FULL_CHECKSUM).read_text("utf-8").split()[0], merged_sha)
            self.assertEqual((base / auto.FULL_REPORT_MD).read_text("utf-8"), md)
            self.assertEqual((base / "dist/legado-free-text-sources.json").read_bytes(), default_bytes)
            # README auto section is replaced in place, never duplicated.
            self.assertEqual((base / auto.FULL_README).read_text("utf-8").count(auto.README_BEGIN), 1)

    def test_prepare_fails_closed_on_missing_or_failed_gate_hash_mismatch_and_bad_results(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            base, snapshot, base_sha, results, gate, _ = self._fixture(tmp)
            out = tmp / "prepared"
            with self.assertRaisesRegex(ValueError, "FULL_GATE_MISSING"):
                auto.prepare_publish_candidate(base, results, tmp / "missing.json", out)
            bad_gate = tmp / "bad-gate.json"
            write_json(bad_gate, {"ok": False, "errors": ["missing batch"]})
            with self.assertRaisesRegex(ValueError, "FULL_GATE_FAILED"):
                auto.prepare_publish_candidate(base, results, bad_gate, out)
            with self.assertRaisesRegex(ValueError, "FULL_SNAPSHOT_BASE_SHA_MISMATCH"):
                auto.prepare_publish_candidate(base, results, gate, out, expected_base_sha="0" * 64)
            tampered_gate = tmp / "tampered-gate.json"
            gate_doc = json.loads(gate.read_text("utf-8"))
            gate_doc["snapshot_sha256"] = "f" * 64
            write_json(tampered_gate, gate_doc)
            with self.assertRaisesRegex(ValueError, "FULL_GATE_SNAPSHOT_MISMATCH"):
                auto.prepare_publish_candidate(base, results, tampered_gate, out)
            # Missing result index fails closed and out dir is not populated.
            bad_results = tmp / "bad-results.json"
            doc = json.loads(results.read_text("utf-8"))
            doc["results"] = doc["results"][:-1]
            write_json(bad_results, doc)
            out_bad = tmp / "prepared-bad"
            with self.assertRaises(ValueError):
                auto.prepare_publish_candidate(base, bad_results, gate, out_bad)
            self.assertFalse((out_bad / auto.FULL_SNAPSHOT).exists())
            # Base snapshot and checksum were never mutated by failed attempts.
            self.assertEqual(legado_full._json_bytes(snapshot), (base / auto.FULL_SNAPSHOT).read_bytes())
            self.assertEqual((base / auto.FULL_CHECKSUM).read_text("utf-8").split()[0], base_sha)

    def test_prepare_preserves_current_snapshot_shape_dynamically_when_growing(self):
        # Dynamic check: uses the in-repo snapshot and derives all counts from
        # its current length; must keep working after verified additions.
        snapshot_path = ROOT / auto.FULL_SNAPSHOT
        sha = hashlib.sha256(snapshot_path.read_bytes()).hexdigest()
        self.assertEqual(sha, (ROOT / auto.FULL_CHECKSUM).read_text("utf-8").split()[0])
        snapshot = json.loads(snapshot_path.read_text("utf-8"))
        plan = legado_full.build_full_plan(snapshot, sha)
        self.assertGreaterEqual(len(snapshot), 211)
        self.assertEqual(plan["total_sources"], len(snapshot))
        self.assertEqual(plan["eligible_sources"] + plan["rejected_sources"], len(snapshot))
        self.assertEqual(len(plan["batches"]), (plan["eligible_sources"] + 19) // 20)


class PublishGuardTests(unittest.TestCase):
    def test_guard_allows_only_default_branch_matching_sha_and_fixed_whitelist(self):
        result = auto.verify_publish_guard(
            base_sha="a" * 40,
            remote_sha="a" * 40,
            branch="refs/heads/main",
            changed_files=list(auto.FULL_PUBLISH_FILES),
            expected_groups=["full"],
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["publish_allowed"])
        self.assertEqual(result["reason"], "GUARD_PASSED")

    def test_guard_allows_partial_full_changes_and_rejects_branch_whitelist_or_other_groups(self):
        with self.assertRaisesRegex(ValueError, "PUBLISH_VERSION_CONFLICT_RETAIN_LAST"):
            auto.verify_publish_guard(
                base_sha="a" * 40, remote_sha="b" * 40, branch="refs/heads/main",
                changed_files=list(auto.FULL_PUBLISH_FILES),
            )
        with self.assertRaisesRegex(ValueError, "PUBLISH_DEFAULT_BRANCH_ONLY"):
            auto.verify_publish_guard(
                base_sha="a" * 40, remote_sha="a" * 40, branch="refs/heads/feature",
                changed_files=list(auto.FULL_PUBLISH_FILES),
            )
        with self.assertRaisesRegex(ValueError, "PUBLISH_WHITELIST_VIOLATION"):
            auto.verify_publish_guard(
                base_sha="a" * 40, remote_sha="a" * 40, branch="refs/heads/main",
                changed_files=list(auto.FULL_PUBLISH_FILES) + [".github/workflows/sources.yml"],
            )
        with self.assertRaisesRegex(ValueError, "PUBLISH_WHITELIST_VIOLATION"):
            auto.verify_publish_guard(
                base_sha="a" * 40, remote_sha="a" * 40, branch="refs/heads/main",
                changed_files=["tools/legado_full.py"],
                expected_groups=[],
            )
        # Actual git changes may legitimately be a subset of the complete
        # artifact set (e.g. only a report content changed).
        partial = auto.verify_publish_guard(
            base_sha="a" * 40, remote_sha="a" * 40, branch="refs/heads/main",
            changed_files=[auto.FULL_REPORT_MD],
            expected_groups=["full"],
        )
        self.assertTrue(partial["publish_allowed"])
        self.assertEqual(partial["reason"], "GUARD_PASSED")
        self.assertEqual(partial["changed_files"], [auto.FULL_REPORT_MD])
        with self.assertRaisesRegex(ValueError, "PUBLISH_FULL_GROUP_MISSING"):
            auto.verify_publish_guard(
                base_sha="a" * 40, remote_sha="a" * 40, branch="refs/heads/main",
                changed_files=["reports/public_feeds.json"],
                expected_groups=["full"],
            )

    def test_snapshot_sha_cli_reads_file_digest_and_verifies_checksum(self):
        snapshot_sha = hashlib.sha256((ROOT / auto.FULL_SNAPSHOT).read_bytes()).hexdigest()
        proc = subprocess.run(
            [sys.executable, "-B", "tools/legado_automation.py", "snapshot-sha", "--base-dir", str(ROOT)],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), snapshot_sha)
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "dist/refresh-20261220").mkdir(parents=True)
            shutil.copyfile(ROOT / auto.FULL_SNAPSHOT, base / auto.FULL_SNAPSHOT)
            (base / auto.FULL_CHECKSUM).write_text("0" * 64 + "  legado-free-text-sources.json\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "FULL_SNAPSHOT_CHECKSUM_MISMATCH"):
                auto.snapshot_file_sha256(base)
            bad = subprocess.run(
                [sys.executable, "-B", "tools/legado_automation.py", "snapshot-sha", "--base-dir", str(base)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
            )
            self.assertNotEqual(bad.returncode, 0)

    def test_publish_prepare_cli_uses_snapshot_file_digest_and_rejects_wrong_digest(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            helper = PublishPreparationTests()
            base, snapshot, base_sha, results, gate, _ = helper._fixture(tmp)
            snap_proc = subprocess.run(
                [sys.executable, "-B", "tools/legado_automation.py", "snapshot-sha", "--base-dir", str(base)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(snap_proc.returncode, 0, snap_proc.stderr)
            self.assertEqual(snap_proc.stdout.strip(), base_sha)
            common = [
                sys.executable, "-B", "tools/legado_automation.py", "publish-prepare",
                "--base-dir", str(base), "--results", str(results), "--gate", str(gate),
            ]
            out = tmp / "prepared-cli"
            ok = subprocess.run(
                [*common, "--out-dir", str(out), "--expected-base-sha", base_sha],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            manifest = json.loads((out / "publish-manifest.json").read_text("utf-8"))
            self.assertEqual(manifest["snapshot_sha256_before"], base_sha)
            # Git commit SHAs (40 hex) and a wrong snapshot digest must reject.
            for index, bad_sha in enumerate(("a" * 40, "0" * 64)):
                bad_out = tmp / f"prepared-bad-{index}"
                bad = subprocess.run(
                    [*common, "--out-dir", str(bad_out), "--expected-base-sha", bad_sha],
                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
                self.assertNotEqual(bad.returncode, 0)
                self.assertIn("FULL_SNAPSHOT_BASE_SHA_MISMATCH", bad.stderr)
                self.assertFalse((bad_out / "publish-manifest.json").exists())
            # A tampered checksum file is rejected by snapshot-sha itself.
            (base / auto.FULL_CHECKSUM).write_text(
                "0" * 64 + "  legado-free-text-sources.json\n", encoding="utf-8"
            )
            tampered = subprocess.run(
                [sys.executable, "-B", "tools/legado_automation.py", "snapshot-sha", "--base-dir", str(base)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(tampered.returncode, 0)
            self.assertIn("FULL_SNAPSHOT_CHECKSUM_MISMATCH", tampered.stderr)

    def test_verify_full_artifacts_rejects_missing_file_and_sanitized_report(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            helper = PublishPreparationTests()
            base, snapshot, base_sha, results, gate, _ = helper._fixture(tmp)
            out = tmp / "prepared"
            auto.prepare_publish_candidate(base, results, gate, out, expected_base_sha=base_sha)
            result = auto.verify_full_artifacts(out)
            self.assertTrue(result["complete"])
            self.assertEqual(set(result["files"]), set(auto.FULL_PUBLISH_FILES))
            self.assertEqual(result["snapshot_sha256"], hashlib.sha256((out / auto.FULL_SNAPSHOT).read_bytes()).hexdigest())
            (out / auto.FULL_REPORT_JSON).unlink()
            with self.assertRaisesRegex(ValueError, "FULL_ARTIFACT_SET_INCOMPLETE"):
                auto.verify_full_artifacts(out)

    def test_temp_git_actual_status_first_untracked_reports_partial_change_and_commit_selection(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            helper = PublishPreparationTests()
            base, snapshot, base_sha, results, gate, _ = helper._fixture(tmp)
            shutil.copyfile(ROOT / ".gitignore", base / ".gitignore")
            subprocess.run(["git", "-C", str(base), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(base), "config", "user.email", "test@example.org"], check=True)
            subprocess.run(["git", "-C", str(base), "config", "user.name", "test"], check=True)
            initial = [
                ".gitignore",
                auto.FULL_SNAPSHOT,
                auto.FULL_CHECKSUM,
                auto.FULL_README,
                "dist/legado-free-text-sources.json",
            ]
            subprocess.run(["git", "-C", str(base), "add", "--", *initial], check=True)
            subprocess.run(["git", "-C", str(base), "commit", "-q", "-m", "baseline"], check=True)
            out = tmp / "prepared"
            auto.prepare_publish_candidate(base, results, gate, out, expected_base_sha=base_sha)
            auto.apply_prepared_candidate(out, base)
            self.assertTrue(auto.verify_full_artifacts(base)["complete"])
            gitignore = (base / ".gitignore").read_text("utf-8")
            self.assertIn("!/reports/legado-full-report.json", gitignore)
            self.assertIn("!/reports/legado-full-report.md", gitignore)

            def git_status():
                proc = subprocess.run(
                    ["git", "-C", str(base), "status", "--porcelain=v1", "-uall"],
                    capture_output=True, text=True, encoding="utf-8", check=True,
                )
                return [line[3:] for line in proc.stdout.splitlines() if line.strip()]

            changed = git_status()
            ignored_candidate = base / "reports/should-stay-ignored.txt"
            ignored_candidate.write_text("ignored\n", encoding="utf-8")
            self.assertNotIn("reports/should-stay-ignored.txt", git_status())
            for rel in (auto.FULL_REPORT_JSON, auto.FULL_REPORT_MD):
                check = subprocess.run(
                    ["git", "-C", str(base), "check-ignore", "-q", rel],
                    capture_output=True,
                )
                self.assertNotEqual(check.returncode, 0, rel)
            self.assertIn(auto.FULL_REPORT_JSON, changed)
            self.assertIn(auto.FULL_REPORT_MD, changed)
            self.assertIn(auto.FULL_SNAPSHOT, changed)
            self.assertEqual(set(changed), set(changed) & set(auto.PUBLISH_WHITELIST))
            guard = auto.verify_publish_guard(
                base_sha="a" * 40, remote_sha="a" * 40, branch="refs/heads/main",
                changed_files=changed, expected_groups=["full"],
            )
            self.assertTrue(guard["publish_allowed"])
            subprocess.run(["git", "-C", str(base), "add", "--", *changed], check=True)
            subprocess.run(["git", "-C", str(base), "commit", "-q", "-m", "first publish"], check=True)
            committed = subprocess.run(
                ["git", "-C", str(base), "show", "--name-only", "--format=", "HEAD"],
                capture_output=True, text=True, encoding="utf-8", check=True,
            ).stdout.splitlines()
            self.assertEqual(set(committed), set(changed))

            # Only one report content changes: guard allows the partial subset
            # and commit selection stages/commits only that single path.
            report_md = base / auto.FULL_REPORT_MD
            report_md.write_text(report_md.read_text("utf-8") + "\npartial report change\n", encoding="utf-8")
            self.assertTrue(auto.verify_full_artifacts(base)["complete"])
            changed = git_status()
            self.assertEqual(changed, [auto.FULL_REPORT_MD])
            partial = auto.verify_publish_guard(
                base_sha="b" * 40, remote_sha="b" * 40, branch="refs/heads/main",
                changed_files=changed, expected_groups=["full"],
            )
            self.assertTrue(partial["publish_allowed"])
            subprocess.run(["git", "-C", str(base), "add", "--", *changed], check=True)
            subprocess.run(["git", "-C", str(base), "commit", "-q", "-m", "partial report"], check=True)
            committed = subprocess.run(
                ["git", "-C", str(base), "show", "--name-only", "--format=", "HEAD"],
                capture_output=True, text=True, encoding="utf-8", check=True,
            ).stdout.splitlines()
            self.assertEqual(committed, [auto.FULL_REPORT_MD])

            # Zero actual changes: guard returns NO_CHANGES and commit selection skips.
            self.assertEqual(git_status(), [])
            noop = auto.verify_publish_guard(
                base_sha="c" * 40, remote_sha="c" * 40, branch="refs/heads/main",
                changed_files=git_status(), expected_groups=["full"],
            )
            self.assertFalse(noop["publish_allowed"])
            self.assertEqual(noop["reason"], "NO_CHANGES")

            # Missing a required full artifact still fails completeness check.
            (base / auto.FULL_REPORT_JSON).unlink()
            with self.assertRaisesRegex(ValueError, "FULL_ARTIFACT_SET_INCOMPLETE"):
                auto.verify_full_artifacts(base)

    def test_no_changes_is_safe_noop(self):
        result = auto.verify_publish_guard(
            base_sha="a" * 40, remote_sha="a" * 40, branch="refs/heads/main",
            changed_files=[], expected_groups=["full"],
        )
        self.assertFalse(result["publish_allowed"])
        self.assertEqual(result["reason"], "NO_CHANGES")

    def test_trial_guard_is_dry_run_only_and_never_publishable(self):
        result = auto.verify_publish_guard(
            base_sha="a" * 40, remote_sha="b" * 40,
            branch="refs/heads/ci/md3-automation-trial",
            changed_files=list(auto.FULL_PUBLISH_FILES),
            expected_groups=["full"], trial=True,
        )
        self.assertTrue(result["ok"])
        self.assertFalse(result["publish_allowed"])
        self.assertEqual(result["reason"], "DRY_RUN_TRIAL_ONLY")
        with self.assertRaisesRegex(ValueError, "PUBLISH_TRIAL_BRANCH_REJECTED"):
            auto.verify_publish_guard(
                base_sha="a" * 40, remote_sha="a" * 40, branch="refs/heads/main",
                changed_files=list(auto.FULL_PUBLISH_FILES), trial=True,
            )

    def test_guard_cli_roundtrip_and_nonzero_on_conflict(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "guard.json"
            args = [
                sys.executable, "-B", "tools/legado_automation.py", "publish-guard",
                "--base-sha", "a" * 40, "--remote-sha", "a" * 40,
                "--branch", "refs/heads/main", "--expected-group", "full",
                "--output", str(out),
            ]
            for rel in auto.FULL_PUBLISH_FILES:
                args += ["--changed-file", rel]
            proc = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(json.loads(out.read_text("utf-8"))["publish_allowed"])
            args[args.index("--remote-sha") + 1] = "b" * 40
            proc = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("PUBLISH_VERSION_CONFLICT_RETAIN_LAST", proc.stderr)


class WorkflowContractTests(unittest.TestCase):
    def test_single_scheduler_contract_and_no_duplicate_saturday_discovery(self):
        sources = SOURCES_WORKFLOW.read_text("utf-8")
        self.assertNotIn("cron:", sources)
        self.assertIn("workflow_dispatch", sources)
        self.assertIn("branches: [main]", sources)
        self.assertIn("contents: write", sources)
        automation = AUTOMATION_WORKFLOW.read_text("utf-8")
        self.assertIn("cron: '17 19 * * *'", automation)
        self.assertIn("tools/legado_automation.py plan", automation)
        self.assertIn("has_weekly", automation)
        self.assertIn("has_monthly", automation)
        self.assertNotIn("uses: ./.github/workflows/legado-full.yml", automation)
        self.assertNotIn("apk-prepare", automation)
        self.assertNotIn("run-emulator-pilot.sh", automation)
        self.assertNotIn("source-browser-test", automation)
        self.assertNotIn("LegadoParser", automation)
        self.assertNotIn("setup-java", automation)
        self.assertNotIn("pull_request", automation)
        self.assertNotIn("secrets.", automation)
        self.assertNotIn("${{ secrets", automation)
        self.assertNotIn("--force", automation)
        # Top-level permissions read-only; only the independent publish job writes.
        self.assertEqual(automation.count("contents: write"), 1)
        publish = automation.split("  publish:", 1)[1]
        self.assertIn("contents: write", publish)
        self.assertIn("github.ref == 'refs/heads/main'", publish)
        self.assertIn("github.event_name == 'schedule'", publish)
        self.assertIn("needs.full-validation.result == 'success'", publish)
        self.assertIn("environment: legado-automation-publish", publish)
        self.assertIn("tools/legado_automation.py publish-guard", publish)
        self.assertIn("publish-prepare", publish)
        self.assertIn('tools/legado_automation.py "${ARGS[@]}"', publish)
        self.assertIn("--require-lightweight", publish)
        self.assertIn('--expected-seed "$PLAN_RUN_KEY"', publish)
        self.assertIn("tools/legado_automation.py publish-apply", publish)
        # The snapshot file digest (checked against SHA256SUMS) binds publish
        # preparation; the Git commit SHA is used only for version-conflict
        # detection in publish-guard.
        self.assertIn("snapshot-sha --base-dir .", publish)
        self.assertIn('--expected-base-sha "$BASE_FILE_SHA"', publish)
        self.assertNotIn('--expected-base-sha "$BASE_SHA"', publish)
        self.assertNotIn('--expected-base-sha "$GITHUB_SHA"', publish)
        self.assertIn('--base-sha "$GIT_SHA"', publish)
        self.assertIn('--remote-sha "$REMOTE_SHA"', publish)
        self.assertIn("verify-full-artifacts", publish)
        self.assertIn("git status --porcelain=v1 -uall", publish)
        # Current production path is engine-less lightweight validation; the
        # official engine workflow is historical reference only and never
        # called or dual-run by production automation.
        self.assertEqual(automation.count("uses: ./.github/workflows/legado-full.yml"), 0)
        self.assertNotIn("weekly-candidate-validation", automation)
        self.assertNotIn("monthly-history-validation", automation)
        self.assertIn("daily-candidates-validation", automation)
        self.assertNotIn("legacy-full-validation", automation)
        self.assertIn("prepare-daily-candidates", automation)
        self.assertIn("merge-sources", automation)
        self.assertIn("recover-history", automation)
        self.assertIn("tools/legado_light.py validate", automation)
        self.assertIn("--collection base", automation)
        self.assertIn("--collection candidates", automation)
        self.assertIn("--candidates-only", automation)
        self.assertIn("--candidate-kind daily", automation)
        self.assertIn("legado-daily-candidates-${{ github.run_id }}-${{ github.run_attempt }}", automation)
        self.assertIn("legado-light-${{ github.run_id }}-${{ github.run_attempt }}-base", automation)
        self.assertIn("legado-light-${{ github.run_id }}-${{ github.run_attempt }}-candidates", automation)
        self.assertNotIn("light-${{ github.run_id }}-${{ github.run_attempt }}-daily", automation)
        self.assertIn("light-results.json", automation)
        self.assertIn("light-gate.json", automation)
        self.assertIn("candidate-manifest.json", automation)
        monthly = automation.split("  monthly-history:\n", 1)[1].split("  prepare-daily-candidates:", 1)[0]
        self.assertIn("fetch-depth: 0", monthly)
        self.assertIn("recover-history", monthly)
        self.assertIn("--kind history", monthly)
        self.assertIn("--history-recovery", monthly)
        self.assertIn("--history-coverage", monthly)
        self.assertIn("history-candidate-manifest.json", monthly)
        self.assertNotIn("if: steps.history.outputs.available", monthly)
        self.assertIn("legado-daily-candidates", automation.split("  publish:", 1)[1])
        self.assertIn("legado-light-${{ github.run_id }}-${{ github.run_attempt }}-base", publish)
        self.assertIn("legado-light-${{ github.run_id }}-${{ github.run_attempt }}-candidates", publish)
        self.assertIn("--candidate-results \"$CAND_RESULTS\"", publish)
        self.assertIn("PUBLISH_EXPECTED_ARTIFACT_MISSING", publish)
        self.assertIn("--candidate-kind daily", publish)
        self.assertNotIn("full-weekly-download", publish)
        self.assertNotIn("full-history-download", publish)
        self.assertIn("legado_candidates.py verify-default-artifacts", publish)
        self.assertIn("DEFAULT_ARTIFACT_SET_INCOMPLETE", publish)
        self.assertIn("publish_allowed", publish)
        self.assertIn("GUARD_PASSED", publish)
        self.assertIn("light-results.json", publish)
        self.assertIn("light-gate.json", publish)
        self.assertLess(
            automation.index("  full-validation:\n"), automation.index("  publish:\n")
        )
        self.assertIn("NO_CHANGES", publish)
        self.assertIn('if [ ${#CHANGED[@]} -gt 0 ]; then', publish)
        self.assertIn(': > "$RUNNER_TEMP/changed-files.txt"', publish)
        self.assertIn('[ -z "${CHANGED[0]}" ]', publish)
        self.assertIn("git push origin HEAD:refs/heads/main", publish)
        self.assertNotIn("git push --force", automation)
        # Write-permission stage never executes external rules or source tools.
        for forbidden in (
            "tools/discover.py", "tools/build.py", "tools/web_sources.py",
            "run-emulator-pilot.sh", "adb ", "retry_sources.py", "review_retry.py",
            "legado_full.py merge", "upstream-observation.patch",
        ):
            self.assertNotIn(forbidden, publish)
        for line in automation.splitlines():
            if "uses:" in line and "uses: ./" not in line:
                self.assertRegex(line, r"@[0-9a-f]{40}\b")

    def test_full_workflow_reusable_call_keeps_dedicated_branch_and_read_only(self):
        text = FULL_WORKFLOW.read_text("utf-8")
        # Historical official-engine flow: manual/reusable only, no push/schedule.
        self.assertIn("历史对照", text)
        self.assertIn("workflow_call:", text)
        self.assertIn("workflow_dispatch:", text)
        self.assertNotIn("\n  push:\n", text)
        self.assertNotIn("branches:\n      - ci/md3-pilot-full\n", text)
        self.assertNotIn("schedule:", text)
        self.assertNotIn("contents: write", text)
        self.assertIn("candidate_artifact", text)
        self.assertIn("candidate_kind", text)
        self.assertIn("daily", text)
        self.assertIn("artifact_suffix", text)
        self.assertIn("legado_candidates.py prepare-snapshot", text)
        self.assertNotIn("--expect-total 211", text)
        self.assertNotIn("--expect-eligible 195", text)
        self.assertNotIn("--expect-rejected 16", text)

    def test_full_validation_callers_and_callee_align_actions_read_and_guard_resume_download(self):
        def job_block(text, name):
            marker = f"  {name}:\n"
            start = text.index(marker) + len(marker)
            match = re.search(r"(?m)^  [A-Za-z0-9_-]+:\s*$", text[start:])
            return text[start:start + match.start()] if match else text[start:]

        # Production automation no longer calls the official-engine workflow.
        automation_text = AUTOMATION_WORKFLOW.read_text("utf-8")
        self.assertNotIn("uses: ./.github/workflows/legado-full.yml", automation_text)
        self.assertIn("tools/legado_light.py validate", automation_text)
        expected_action_jobs = {
            "automation": {"full-validation", "daily-candidates-validation", "prepare-daily-candidates"},
            "trial": {"full-validation", "prepare-candidates"},
        }
        for path, label in (
            (AUTOMATION_WORKFLOW, "automation"),
            (TRIAL_WORKFLOW, "trial"),
        ):
            with self.subTest(caller=label):
                text = path.read_text("utf-8")
                if label == "trial":
                    full_call = job_block(text, "full-validation")
                    self.assertRegex(
                        full_call,
                        r"(?m)^    permissions:\n      actions: read\n      contents: read\n"
                        r"    uses: \./\.github/workflows/legado-full\.yml\n",
                    )
                    self.assertEqual(full_call.count("permissions:"), 1)
                    self.assertNotIn("contents: write", full_call)
                    call_inputs = full_call.split("    with:\n", 1)[1]
                    self.assertRegex(
                        call_inputs,
                        r"(?m)^      resume_run_id: \$\{\{ github\.event\.inputs\.resume_run_id \|\| '' \}\}$",
                    )
                    self.assertRegex(
                        call_inputs,
                        r"(?m)^      resume_artifact: \$\{\{ github\.event\.inputs\.resume_artifact \|\| '' \}\}$",
                    )
                # Top-level permissions stay read-only contents; actions: read
                # is only on the read-only collection/resume and validation jobs.
                top = text.split("\njobs:\n", 1)[0]
                self.assertIn("permissions:\n  contents: read\n", top)
                self.assertNotIn("actions: read", top)
                self.assertNotIn("actions: write", text)
                job_names = re.findall(r"(?m)^  ([A-Za-z0-9_-]+):\s*$", text.split("\njobs:\n", 1)[1])
                actual_action_jobs = {
                    name for name in job_names if "actions: read" in job_block(text, name)
                }
                self.assertEqual(actual_action_jobs, expected_action_jobs[label])
        automation = AUTOMATION_WORKFLOW.read_text("utf-8")
        publish_job = job_block(automation, "publish")
        self.assertIn("permissions:\n      contents: write\n", publish_job)
        self.assertNotIn("actions: read", publish_job)
        self.assertEqual(automation.count("contents: write"), 1)
        trial = TRIAL_WORKFLOW.read_text("utf-8")
        self.assertNotIn("contents: write", trial)

        # Callee job already declares actions: read + contents: read.
        full_text = FULL_WORKFLOW.read_text("utf-8")
        callee = job_block(full_text, "android-full")
        self.assertIn(
            "permissions:\n      actions: read\n      contents: read\n",
            callee,
        )
        self.assertEqual(callee.count("permissions:"), 1)
        self.assertNotIn("contents: write", full_text)
        full_top = full_text.split("\njobs:\n", 1)[0]
        self.assertIn("permissions:\n  contents: read\n", full_top)
        self.assertNotIn("actions: read", full_top)

        # Every artifact download in the callee is explicitly gated: the
        # same-commit resume download only runs when resume_artifact is set.
        steps = re.findall(
            r"(?ms)^      - name: .*?(?=^      - |\Z)", callee
        )
        downloads = [
            step for step in steps
            if "uses: actions/download-artifact@" in step
        ]
        self.assertEqual(len(downloads), 2)
        guarded = {
            re.search(r"(?m)^        if: (.+)$", step).group(1): step
            for step in downloads
        }
        self.assertEqual(
            set(guarded),
            {
                "inputs.candidate_artifact != ''",
                "inputs.resume_artifact != ''",
            },
        )
        resume_download = guarded["inputs.resume_artifact != ''"]
        self.assertIn(
            "- name: Download prior incomplete batch artifact for same-commit resume",
            resume_download,
        )
        self.assertIn("run-id: ${{ inputs.resume_run_id }}", resume_download)
        self.assertIn("github-token: ${{ github.token }}", resume_download)
        normalize = next(
            step for step in steps
            if "- name: Normalize prior batch artifact for ownership verification" in step
        )
        self.assertIn("if: inputs.resume_artifact != ''", normalize)
        # Both trigger declarations default resume inputs to empty, so callers
        # that omit them never select the prior-artifact download step.
        for name in ("resume_run_id", "resume_artifact"):
            blocks = re.findall(
                rf"(?m)^      {name}:\n((?:        [^\n]*\n)+)", full_text
            )
            self.assertEqual(len(blocks), 2, name)
            for block in blocks:
                self.assertIn("default: ''", block)

    def test_weekly_optimization_stages_progress_failure_fallback_and_safe_cache(self):
        def job_block(text, name):
            marker = f"  {name}:\n"
            start = text.index(marker) + len(marker)
            match = re.search(r"(?m)^  [A-Za-z0-9_-]+:\s*$", text[start:])
            return text[start:start + match.start()] if match else text[start:]

        automation = AUTOMATION_WORKFLOW.read_text("utf-8")
        weekly = job_block(automation, "weekly-incremental")
        self.assertIn("timeout-minutes: 330", weekly)
        self.assertIn("github.event_name == 'schedule'", weekly)
        self.assertIn("tools/legado_weekly.py run", weekly)
        self.assertIn("--progress automation-output/weekly-progress.json", weekly)
        self.assertIn("--incremental", weekly)
        self.assertIn("--cache-max-age-hours", weekly)
        self.assertIn("--failure-threshold 3", weekly)
        self.assertIn("--failure-cooldown 60", weekly)
        self.assertNotIn("discover.py --refresh", weekly)
        self.assertNotIn("build.py --refresh", weekly)

        # Stage progress is uploaded even on failure; the weekly candidate
        # artifact stays success-only so a failed/partial run is never merged.
        progress_step = weekly.split("Upload sanitized weekly progress", 1)[1].split(
            "Save sanitized weekly cache", 1
        )[0]
        self.assertIn("if: always()", progress_step)
        self.assertIn("legado-weekly-progress-${{ github.run_id }}-${{ github.run_attempt }}", progress_step)
        self.assertIn("automation-output/weekly-progress.json", progress_step)
        candidate_upload = weekly.split("Upload fixed-whitelist weekly candidate", 1)[1]
        self.assertNotIn("always()", candidate_upload.split("- name:", 1)[0])

        # Cross-run cache restore/save is a strict allowlist, tied to branch and
        # reviewed workflow/tool hashes, with no cross-branch restore key.
        self.assertIn("actions/cache/restore@0057852bfaa89a56745cba8c7296529d2fc39830", weekly)
        self.assertIn("actions/cache/save@0057852bfaa89a56745cba8c7296529d2fc39830", weekly)
        self.assertNotIn("cache/probe", weekly)
        self.assertNotIn("cache/web/review.json", weekly)
        # Cross-run cache is a minimal safe allowlist: sanitized rule-level
        # pre-screen results only. Feed lists/records, raw extracted rules,
        # repo scan metadata, tree/search caches and raw probe payloads must
        # never ride along; missing safe data falls back to rescan/reverify.
        self.assertEqual(
            tuple(weekly_mod.SAFE_CACHE_PATHS),
            ("cache/verification/results.json", "cache/web/attempts.jsonl"),
        )
        for excluded in ("web-feeds.json", "web-records.json", "web-cache-meta.json",
                         "miao-feeds.json", "miao-records.json", "miao-cache-meta.json",
                         "cache/discovery/extracted_sources.json",
                         "cache/discovery/repo_scans", "cache/discovery/tree_cache.json",
                         "cache/discovery/github_search.json", "cache/probe"):
            self.assertNotIn(excluded, weekly)
        # Cache is saved only after the final validation and candidate upload
        # succeed; a failed weekly run never persists cache state.
        self.assertLess(
            weekly.index("Run staged weekly collection with sanitized progress"),
            weekly.index("Validate candidate export and fast contracts"),
        )
        self.assertLess(
            weekly.index("Validate candidate export and fast contracts"),
            weekly.index("Upload fixed-whitelist weekly candidate for publisher"),
        )
        self.assertLess(
            weekly.index("Upload fixed-whitelist weekly candidate for publisher"),
            weekly.index("Save sanitized weekly cache"),
        )
        save_step = weekly.split("Save sanitized weekly cache", 1)[1]
        self.assertIn("if: success() && steps.weekly-cache-restore.outputs.cache-hit != 'true'", save_step)
        cache_hash = (
            "${{ hashFiles('.github/workflows/legado-automation.yml', 'tools/legado_weekly.py', "
            "'tools/legado_audit/cache.py', 'tools/legado_audit/pipeline.py', "
            "'tools/legado_audit/verifier.py', 'tools/discover.py', 'tools/web_sources.py') }}"
        )
        # Restore-keys never cross branch/tool-hash boundaries, and each
        # successful run saves an immutable run-scoped key so expired TTL
        # entries can be replaced by fresh ones.  v2 avoids restoring legacy
        # v1 archives that contained raw rules/extracted payloads.
        self.assertNotIn("legado-weekly-safe-v1-", weekly)
        self.assertIn(
            "key: legado-weekly-safe-v2-${{ github.ref_name }}-" + cache_hash
            + "-${{ github.run_id }}-${{ github.run_attempt }}",
            weekly,
        )
        self.assertIn(
            "restore-keys: |\n            legado-weekly-safe-v2-${{ github.ref_name }}-"
            + cache_hash + "-\n",
            weekly,
        )
        restore = weekly.split("Restore sanitized weekly cache", 1)[1].split(
            "Offline fast contract preflight before incremental channels", 1
        )[0]
        restore_keys = re.findall(r"(?m)^            (legado-weekly-safe-[^\n]+)$", restore)
        self.assertEqual(len(restore_keys), 1)
        self.assertTrue(restore_keys[0].startswith(
            "legado-weekly-safe-v2-${{ github.ref_name }}-" + cache_hash + "-"
        ))
        for step_name in ("Restore sanitized weekly cache", "Save sanitized weekly cache"):
            block = weekly.split(step_name, 1)[1]
            paths = re.findall(r"(?m)^            (cache/[^\n]+)$", block.split("          key:", 1)[0])
            self.assertEqual(tuple(paths), tuple(weekly_mod.SAFE_CACHE_PATHS))

        # A failed/timed-out weekly search no longer blocks daily stock
        # validation; successful artifacts are still required for downloads.
        prepare = job_block(automation, "prepare-daily-candidates")
        self.assertIn("needs.weekly-incremental.result == 'failure'", prepare)
        self.assertIn("needs.monthly-history.result == 'failure'", prepare)
        self.assertIn("needs.plan.result == 'success'", prepare)
        weekly_download = prepare.split("Download weekly candidate source if due", 1)[1].split(
            "Download monthly history candidate source if due", 1
        )[0]
        self.assertIn("needs.weekly-incremental.result == 'success'", weekly_download)
        monthly_download = prepare.split("Download monthly history candidate source if due", 1)[1].split(
            "Merge same-day sources", 1
        )[0]
        self.assertIn("needs.monthly-history.result == 'success'", monthly_download)
        self.assertIn("WEEKLY_RESULT: ${{ needs.weekly-incremental.result }}", prepare)
        # Production uses one lightweight Python validation job after same-day
        # merge/dedupe; no official-engine call or parallel duplicate run.
        self.assertEqual(automation.count("uses: ./.github/workflows/legado-full.yml"), 0)
        full_job = job_block(automation, "full-validation")
        self.assertIn("tools/legado_light.py validate", full_job)
        self.assertIn("--collection base", full_job)
        self.assertNotIn("prepare-daily-candidates", full_job)
        cand_job = job_block(automation, "daily-candidates-validation")
        self.assertIn("tools/legado_light.py validate", cand_job)
        self.assertIn("--candidates-only", cand_job)
        self.assertIn("needs.prepare-daily-candidates.result == 'success'", cand_job)
        publish = job_block(automation, "publish")
        self.assertIn("github.event_name == 'schedule'", publish)
        self.assertIn("needs.daily-candidates-validation.result == 'success'", publish)
        self.assertNotIn("resume_artifact", publish)
        self.assertIn("contents: write", publish)
        # Production keeps fast contracts/output/publish checks only, never
        # the full suite or old Shell/emulator slow tests.
        self.assertNotIn("unittest discover", automation)
        self.assertNotIn("tests.test_legado_full -v", automation)
        self.assertNotIn("tests.test_legado_weekly -v", automation)
        self.assertNotIn("tests.test_legado_candidates -v", automation)
        self.assertNotIn("run-emulator-pilot.sh", automation)

    def test_resume_input_pair_guard_is_earliest_and_blocks_always_downstream(self):
        def job_block(text, name):
            marker = f"  {name}:\n"
            start = text.index(marker) + len(marker)
            match = re.search(r"(?m)^  [A-Za-z0-9_-]+:\s*$", text[start:])
            return text[start:start + match.start()] if match else text[start:]

        def steps(block):
            return [part for part in re.split(r"(?m)(?=^      - )", block) if part.startswith("      - ")]

        for path, label, mode in (
            (TRIAL_WORKFLOW, "trial", "trial"),
        ):
            with self.subTest(caller=label):
                text = path.read_text("utf-8")
                plan = job_block(text, "plan")
                plan_steps = steps(plan)
                guard = plan_steps[0]
                self.assertIn("id: resume-input-guard", guard)
                self.assertIn(f"RESUME_MODE: {mode}", guard)
                self.assertIn(
                    "RESUME_RUN_ID: ${{ github.event.inputs.resume_run_id || '' }}", guard
                )
                self.assertIn(
                    "RESUME_ARTIFACT: ${{ github.event.inputs.resume_artifact || '' }}", guard
                )
                self.assertNotRegex(guard, r"(?m)^        if:")
                self.assertNotIn("continue-on-error", guard)
                guard_pos = plan.index("id: resume-input-guard")
                markers = [
                    "actions/checkout@",
                    "actions/setup-python@",
                    "tools/legado_automation.py plan",
                    "Upload sanitized",
                ]
                if label == "trial":
                    markers.append("ScheduleTests")
                for marker in markers:
                    self.assertLess(guard_pos, plan.index(marker), marker)
                # A failing guard is the first step, so no later plan step with
                # an unconditional/always condition may keep working.
                for step in plan_steps[1:]:
                    self.assertNotRegex(step, r"(?m)^        if:\s*(always|failure)\(\)")
                    self.assertNotIn("continue-on-error: true", step)
                if label == "automation":
                    weekly = job_block(text, "weekly-incremental")
                    monthly = job_block(text, "monthly-history")
                    prepare = job_block(text, "prepare-daily-candidates")
                    full = job_block(text, "full-validation")
                    publish = job_block(text, "publish")
                    self.assertIn("needs.plan.outputs.has_weekly == 'true'", weekly)
                    self.assertIn("github.event_name == 'schedule'", weekly)
                    self.assertIn("needs.plan.outputs.has_monthly == 'true'", monthly)
                    self.assertIn("github.event_name == 'schedule'", monthly)
                    # Job-level always() cannot bypass a failed plan guard.
                    self.assertIn("always()", prepare)
                    self.assertIn("needs.plan.result == 'success'", prepare)
                    self.assertIn("always()", full)
                    self.assertIn("needs.plan.outputs.has_full == 'true'", full)
                    self.assertIn("needs.prepare-daily-candidates.result == 'success'", full)
                    self.assertIn("tools/legado_light.py validate", full)
                    self.assertNotIn("uses: ./.github/workflows/legado-full.yml", full)
                    self.assertIn("always()", publish)
                    self.assertIn("needs.plan.result == 'success'", publish)
                    self.assertIn("github.event_name == 'schedule'", publish)
                else:
                    prepare = job_block(text, "prepare-candidates")
                    full = job_block(text, "full-validation")
                    dry = job_block(text, "dry-run-publish")
                    self.assertIn("needs: plan", prepare)
                    self.assertNotIn("always()", prepare)
                    self.assertIn("- plan", full)
                    self.assertIn("- prepare-candidates", full)
                    self.assertIn("- plan", dry)
                    self.assertIn("- full-validation", dry)

        # Production explicitly disabled the old official-engine recovery
        # inputs/steps for lightweight failure artifacts; historical trial/full
        # retain the original flow.
        automation = AUTOMATION_WORKFLOW.read_text("utf-8")
        plan = job_block(automation, "plan")
        self.assertNotIn("resume-input-guard", plan)
        self.assertNotIn("resume_run_id", automation)
        self.assertNotIn("resume_artifact", automation)
        self.assertNotIn("legado_resume.py", automation)
        self.assertNotIn("resume-metadata", automation)
        self.assertNotIn("resume-input-guard", automation)
        full_job = job_block(automation, "full-validation")
        self.assertIn("id: plan", plan)
        self.assertIn("tools/legado_automation.py plan", plan)
        self.assertIn("needs.plan.result == 'success'", full_job)
        self.assertIn("--collection base", full_job)
        self.assertIn("tools/legado_light.py validate", full_job)
        self.assertNotIn("uses: ./.github/workflows/legado-full.yml", full_job)
        full_text = FULL_WORKFLOW.read_text("utf-8")
        callee = job_block(full_text, "android-full")
        callee_steps = steps(callee)
        guard = callee_steps[0]
        self.assertIn("id: resume-input-guard", guard)
        self.assertIn("ARTIFACT_SUFFIX: ${{ inputs.artifact_suffix || '' }}", guard)
        self.assertIn("RESUME_RUN_ID: ${{ inputs.resume_run_id || '' }}", guard)
        self.assertIn("RESUME_ARTIFACT: ${{ inputs.resume_artifact || '' }}", guard)
        self.assertNotRegex(guard, r"(?m)^        if:")
        self.assertNotIn("continue-on-error", guard)
        guard_pos = callee.index("id: resume-input-guard")
        for marker in (
            "actions/checkout@",
            "actions/setup-python@",
            "python -B -m unittest discover -s tests -v",
            "Download candidate source artifact",
            "Download prior incomplete batch artifact for same-commit resume",
            "Verify trusted prior full run metadata before any resume download",
            "tools/legado_full.py plan",
            "Run isolated full validation on standard ubuntu with KVM",
        ):
            self.assertLess(guard_pos, callee.index(marker), marker)
        always_steps = [
            step for step in callee_steps
            if re.search(r"(?m)^        if:.*always\(\)", step)
        ]
        self.assertGreaterEqual(len(always_steps), 2)
        for step in always_steps:
            self.assertIn("steps.resume-input-guard.outcome == 'success'", step)
        for step in callee_steps[1:]:
            self.assertNotRegex(step, r"(?m)^        if:\s*failure\(\)")

    def test_resume_entrypoints_require_verified_metadata_and_skip_recollection(self):
        automation = AUTOMATION_WORKFLOW.read_text("utf-8")
        trial = TRIAL_WORKFLOW.read_text("utf-8")
        full_text = FULL_WORKFLOW.read_text("utf-8")

        for label, text in (("trial", trial),):
            with self.subTest(caller=label):
                for name in ("resume_run_id", "resume_artifact"):
                    blocks = re.findall(
                        rf"(?m)^      {name}:\n((?:        [^\n]*\n)+)", text.split("\njobs:\n", 1)[0]
                    )
                    self.assertEqual(len(blocks), 1, (label, name))
                    self.assertIn("default: ''", blocks[0])
                self.assertIn("tools/legado_resume.py verify-metadata", text)
                self.assertIn("tools/legado_resume.py reuse-candidate", text)
                self.assertIn('--expected-repo "$GITHUB_REPOSITORY"', text)
                self.assertIn('--expected-sha "$GITHUB_SHA"', text)
                self.assertIn('--artifact-role both', text)
                self.assertIn('--expected-artifact "$RESUME_ARTIFACT"', text)
                self.assertIn('--expected-branch "$GITHUB_REF_NAME"', text)
                self.assertIn("${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/actions/runs/${RESUME_RUN_ID}", text)
                self.assertIn("/actions/runs/${RESUME_RUN_ID}/artifacts?per_page=100", text)
                self.assertIn("name: ${{ steps.resume-metadata.outputs.candidate_artifact }}", text)
                self.assertIn("run-id: ${{ github.event.inputs.resume_run_id }}", text)
                self.assertIn("--require-history-recovery" if label == "trial" else "--output automation-output/candidate-resume.json", text)

        trial_prepare = trial.split("  prepare-candidates:\n", 1)[1].split("  full-validation:", 1)[0]
        self.assertIn("if: github.event_name != 'workflow_dispatch' || github.event.inputs.resume_artifact == ''", trial_prepare)
        self.assertIn("if: github.event_name == 'workflow_dispatch' && github.event.inputs.resume_artifact != ''", trial_prepare)
        self.assertIn("--isolation trial", trial_prepare)
        normal_trial = trial_prepare.split("      - name: Verify trusted prior trial run metadata", 1)[0]
        self.assertIn("recover-history", normal_trial)
        self.assertIn("merge-sources", normal_trial)
        resume_trial = trial_prepare.split("      - name: Verify trusted prior trial run metadata", 1)[1]
        self.assertNotIn("recover-history", resume_trial)
        self.assertNotIn("merge-sources", resume_trial)
        self.assertIn("from trusted prior candidate source without recollection", resume_trial)
        full_call_trial = trial.split("  full-validation:\n", 1)[1].split("  dry-run-publish:", 1)[0]
        self.assertIn("resume_run_id: ${{ github.event.inputs.resume_run_id || '' }}", full_call_trial)
        self.assertIn("resume_artifact: ${{ github.event.inputs.resume_artifact || '' }}", full_call_trial)

        formal_prepare = automation.split("  prepare-daily-candidates:\n", 1)[1].split("  full-validation:", 1)[0]
        self.assertRegex(
            formal_prepare,
            r"(?m)^    permissions:\n      actions: read\n      contents: read\n",
        )
        # Production always dedupes new candidates; old official-engine resume
        # metadata/download/recollection-bypass steps are disabled there.
        self.assertIn("merge-sources", formal_prepare)
        self.assertIn("--candidates-only", formal_prepare)
        self.assertNotIn("resume_", formal_prepare)
        self.assertNotIn("--isolation production", formal_prepare)
        self.assertNotIn("Verify trusted prior run metadata", formal_prepare)
        self.assertNotIn("reuse-candidate", formal_prepare)
        self.assertNotIn("from trusted prior candidate source without recollection", formal_prepare)
        trial_prepare = trial.split("  prepare-candidates:\n", 1)[1].split("  full-validation:", 1)[0]
        self.assertLess(
            trial_prepare.index("Verify trusted prior trial run metadata"),
            trial_prepare.index("Download trusted prior trial candidate source"),
        )
        full_call_formal = automation.split("  full-validation:\n", 1)[1].split("  publish:", 1)[0]
        # The production lightweight validation job does not call the official
        # engine workflow and carries no engine resume artifact inputs.
        self.assertIn("tools/legado_light.py validate", full_call_formal)
        self.assertNotIn("uses: ./.github/workflows/legado-full.yml", full_call_formal)
        self.assertNotIn("resume_run_id", full_call_formal)
        self.assertNotIn("resume_artifact", full_call_formal)
        # Manual dispatch/resume can never publish; schedule default behavior is unchanged.
        publish = automation.split("  publish:", 1)[1]
        self.assertIn("github.event_name == 'schedule'", publish)
        self.assertNotIn("resume_artifact", publish)
        self.assertNotIn("resume_run_id", publish)
        weekly = automation.split("  weekly-incremental:\n", 1)[1].split("  monthly-history:", 1)[0]
        monthly = automation.split("  monthly-history:\n", 1)[1].split("  prepare-daily-candidates:", 1)[0]
        for block in (weekly, monthly):
            self.assertIn("github.event_name == 'schedule'", block)

        # Full workflow verifies GitHub run metadata before downloading any
        # resume artifact and passes isolation derived from the caller suffix.
        verify_pos = full_text.index("Verify trusted prior full run metadata before any resume download")
        download_pos = full_text.index("Download prior incomplete batch artifact for same-commit resume")
        self.assertLess(verify_pos, download_pos)
        verify_step = full_text[verify_pos:download_pos]
        for token in (
            "-trial) ISOLATION=trial ;;",
            "-daily) ISOLATION=production ;;",
            "'') ISOLATION=standalone ;;",
            "--artifact-role full",
            "--expected-artifact \"$RESUME_ARTIFACT\"",
            "--isolation \"$ISOLATION\"",
            "pilot-output/full-resume-metadata.json",
        ):
            self.assertIn(token, verify_step)
        self.assertIn("name: ${{ steps.resume-metadata.outputs.full_artifact }}", full_text[download_pos:])
        self.assertIn("pilot-output/full-resume-metadata.json", full_text.split("Upload sanitized full validation evidence", 1)[1])

    def test_trial_workflow_uses_repo_real_candidates_through_real_engine_and_artifacts(self):
        text = TRIAL_WORKFLOW.read_text("utf-8")
        self.assertIn("历史对照", text)
        self.assertIn("workflow_dispatch:", text)
        self.assertNotIn("\n  push:\n", text)
        # The trial path must exercise the same real candidate preparation,
        # reusable official-engine workflow and publish gate as main; never a
        # synthetic trial-simulate shortcut.
        self.assertNotIn("trial-simulate", text)
        self.assertNotIn("trial_simulation", text)
        self.assertNotIn("_synthetic", text)
        self.assertIn("prepare-candidates", text)
        self.assertIn("recover-history", text)
        self.assertIn("merge-sources", text)
        self.assertIn("legado-trial-candidates-${{ github.run_id }}-${{ github.run_attempt }}", text)
        self.assertIn("uses: ./.github/workflows/legado-full.yml", text)
        self.assertEqual(text.count("uses: ./.github/workflows/legado-full.yml"), 1)
        full_call = text.split("  full-validation:\n", 1)[1].split("  dry-run-publish:", 1)[0]
        self.assertIn("candidate_artifact: legado-trial-candidates-${{ github.run_id }}-${{ github.run_attempt }}", full_call)
        self.assertIn("candidate_kind: daily", full_call)
        self.assertIn("artifact_suffix: -trial", full_call)
        dry = text.split("  dry-run-publish:\n", 1)[1]
        plan_job = text.split("  plan:\n", 1)[1].split("  prepare-candidates:", 1)[0]
        # The 5-minute trial plan only plans and checks scheduling; the full
        # offline test suite stays in the reusable full workflow exactly once.
        self.assertIn("tools/legado_automation.py plan", plan_job)
        self.assertIn("ScheduleTests", plan_job)
        self.assertNotIn("unittest discover -s tests", plan_job)
        self.assertNotIn("check_output.py", plan_job)
        self.assertIn("snapshot-sha --base-dir .", dry)
        self.assertIn('--expected-base-sha "$BASE_FILE_SHA"', dry)
        self.assertNotIn('--expected-base-sha "$GITHUB_SHA"', dry)
        self.assertIn('--base-sha "$GIT_SHA"', dry)
        self.assertIn("verify-full-artifacts", dry)
        self.assertIn("legado-full-${{ github.run_id }}-${{ github.run_attempt }}-trial", dry)
        self.assertIn("--candidate-results", dry)
        self.assertIn("--candidate-gate", dry)
        self.assertIn("--candidate-manifest", dry)
        self.assertIn("--candidate-source-export", dry)
        self.assertIn("--candidate-source-meta", dry)
        self.assertIn("--candidate-kind daily", dry)
        self.assertIn("full-candidate-manifest.json", dry)
        self.assertIn("prep and official-engine candidate manifests differ", dry)
        self.assertIn("--trial", dry)
        self.assertIn("publish_allowed", dry)
        self.assertIn("DRY_RUN_TRIAL_ONLY", dry)
        self.assertIn("verify-default-artifacts", dry)
        self.assertNotIn("contents: write", text)
        self.assertNotIn("git push", text)
        # The read-only cross-run resume path may use the implicit token only
        # for metadata API reads and the guarded artifact download.
        prepare = text.split("  prepare-candidates:\n", 1)[1].split("  full-validation:", 1)[0]
        self.assertEqual(text.count("github.token"), 2)
        self.assertEqual(prepare.count("github.token"), 2)
        self.assertIn("GH_TOKEN: ${{ github.token }}", prepare)
        self.assertIn("github-token: ${{ github.token }}", prepare)
        self.assertIn("if: github.event_name == 'workflow_dispatch' && github.event.inputs.resume_artifact != ''", prepare)
        self.assertNotIn("secrets.", text)
        self.assertNotIn("persist-credentials: true", text)
        self.assertNotIn("publish-apply", text)
        self.assertIn("contents: read", text)
        for line in text.splitlines():
            if "uses:" in line and "uses: ./" not in line:
                self.assertRegex(line, r"@[0-9a-f]{40}\b")


class StrictWebCandidateTests(unittest.TestCase):
    def test_missing_web_review_cache_is_reported_without_approval(self):
        with tempfile.TemporaryDirectory() as td:
            result = auto.strict_web_candidates(Path(td))
            self.assertFalse(result["available"])
            self.assertEqual(result["reason"], "WEB_REVIEW_CACHE_MISSING")
            self.assertEqual(result["approved"], [])

    def test_strict_gate_approves_reading_verified_same_site_candidate_only(self):
        def source(name="通用测试书源", group="", explore="", **extra):
            src = {
                "bookSourceName": name,
                "bookSourceUrl": "https://newbook.org",
                "bookSourceType": 0,
                "enabled": True,
                "searchUrl": "/s?q={{key}}",
                "exploreUrl": explore,
                "bookSourceGroup": group,
                "ruleSearch": {"bookList": "li", "name": "a@text", "bookUrl": "a@href"},
                "ruleToc": {"chapterList": "li", "chapterName": "a@text", "chapterUrl": "a@href"},
                "ruleContent": {"content": "div@text"},
            }
            src.update(extra)
            return src

        def meta(candidate_id, src, ok_samples=2, late_index=80):
            samples = []
            for pos, index in enumerate([0, late_index][:ok_samples]):
                samples.append({
                    "status": "ok", "http_status": 200, "final_url": f"https://newbook.org/c/{index + 1}.html",
                    "chars": 1200 + pos, "cjk": 1000, "alnum": 10, "text_ratio": 0.9,
                    "sha256": ("a" if pos == 0 else "b") * 64, "ok": True,
                    "reason": "ok", "category": "ok", "detail": "valid text",
                    "chapter_index": index, "chapter_total": 100, "chapter_name": f"第{index + 1}章",
                    "chapter_url": f"https://newbook.org/c/{index + 1}.html",
                })
            return {
                "candidate_id": candidate_id,
                "bookSourceName": src["bookSourceName"],
                "bookSourceUrl": src["bookSourceUrl"],
                "canonical_site_key": "newbook.org",
                "original_site_keys": ["newbook.org"],
                "site_aliased": False,
                "repo": "public-feed",
                "file": "fixture.json",
                "source_url": "https://public.example/fixture.json",
                "license": None,
                "retrieved_at": "2026-12-24T00:00:00Z",
                "verified_at": "2026-12-24T00:00:00Z",
                "stability_score": 70.0,
                "sanitization": [],
                "evidence": {
                    "access_path": "search",
                    "book_title": "测试小说",
                    "author": "作者",
                    "book_url": "https://newbook.org/book/1",
                    "toc_url": "https://newbook.org/book/1/all",
                    "chapter_count": 100,
                    "toc_extra_pages": 0,
                    "sampled_indices": [0, late_index][:ok_samples],
                    "samples": samples,
                    "redirects": [],
                },
            }

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "cache/web").mkdir(parents=True)
            (base / "dist").mkdir(parents=True)
            write_json(base / "dist/legado-free-text-sources.meta.json", {"items": []})
            good_src = source()
            good_meta = meta("web_good", good_src)
            write_json(base / "cache/web/review.json", {"rows": [[good_src, good_meta]], "statistics": {"raw": 1}})
            result = auto.strict_web_candidates(base)
            self.assertTrue(result["available"])
            self.assertEqual(result["approved"], ["web_good"])
            self.assertEqual(result["rejected"], [])

            # Female-only general site is rejected by the existing genre gate.
            female_src = source(name="某女频书屋", group="女频言情")
            female_meta = meta("web_female", female_src)
            write_json(base / "cache/web/review.json", {"rows": [[female_src, female_meta]], "statistics": {}})
            result = auto.strict_web_candidates(base)
            self.assertEqual(result["approved"], [])
            self.assertIn(
                result["rejected"][0]["reason"],
                {"FEMALE_OR_NON_TEXT_FILTER", "PUBLICATION_SELECT_GATE"},
            )

            # Single early sample / same final URL / missing late chapter is rejected.
            short_src = source()
            short_meta = meta("web_short", short_src, ok_samples=1)
            write_json(base / "cache/web/review.json", {"rows": [[short_src, short_meta]], "statistics": {}})
            result = auto.strict_web_candidates(base)
            self.assertEqual(result["approved"], [])
            self.assertIn(result["rejected"][0]["reason"], {"READING_SAMPLES_NOT_OK", "LATE_CHAPTER_NOT_SAMPLED"})

            bad_late_src = source()
            bad_late_meta = meta("web_late_same", bad_late_src, late_index=0)
            bad_late_meta["evidence"]["sampled_indices"] = [0, 0]
            write_json(base / "cache/web/review.json", {"rows": [[bad_late_src, bad_late_meta]], "statistics": {}})
            result = auto.strict_web_candidates(base)
            self.assertEqual(result["approved"], [])
            self.assertEqual(result["rejected"][0]["reason"], "LATE_CHAPTER_NOT_SAMPLED")

    def test_invalid_web_review_rows_are_not_approved(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "cache/web").mkdir(parents=True)
            (base / "dist").mkdir(parents=True)
            write_json(base / "cache/web/review.json", {"rows": [["bad"], {"not": "a row"}]})
            write_json(base / "dist/legado-free-text-sources.meta.json", {"items": []})
            result = auto.strict_web_candidates(base)
            self.assertTrue(result["available"])
            self.assertEqual(result["approved"], [])
            self.assertEqual(result["reviewed"], 0)


if __name__ == "__main__":
    unittest.main()
