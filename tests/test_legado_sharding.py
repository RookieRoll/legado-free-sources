import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import legado_automation as auto  # noqa: E402
import legado_candidates as candidates  # noqa: E402
import legado_full  # noqa: E402
import legado_sharding as sharding  # noqa: E402
import md3_apk_cache as apk_cache  # noqa: E402
import web_sources  # noqa: E402
from legado_audit import pipeline  # noqa: E402
from legado_audit.verifier import VerifyConfig  # noqa: E402

try:  # unittest discover -s tests imports top-level modules
    import test_legado_full as tf  # type: ignore
except ImportError:  # pragma: no cover
    from tests import test_legado_full as tf  # type: ignore

FIX = ROOT / "tests/fixtures"
SNAPSHOT = FIX / "legado-211-baseline.json"
DEFAULT_EXPORT = FIX / "legado-86-export.json"
DEFAULT_META = FIX / "legado-86-meta.json"
FIXTURE_FILES = {
    "dist/refresh-20261220/legado-free-text-sources.json": SNAPSHOT,
    "dist/refresh-20261220/SHA256SUMS.txt": FIX / "legado-211-baseline.SHA256SUMS.txt",
    "dist/refresh-20261220/README.md": ROOT / "dist/refresh-20261220/README.md",
    "dist/legado-free-text-sources.json": DEFAULT_EXPORT,
    "dist/legado-free-text-sources.meta.json": DEFAULT_META,
    "SITES.md": FIX / "legado-86-SITES.md",
    "reports/verified_sources.json": FIX / "legado-86-verified_sources.json",
    "reports/verification_report.md": FIX / "legado-86-verification_report.md",
    "reports/export_validation.json": FIX / "legado-86-export_validation.json",
    "reports/public_feeds.json": FIX / "legado-86-public_feeds.json",
}


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8", newline="\n")


def fixture_workspace(tmp):
    ws = Path(tmp) / "workspace"
    for rel, src in FIXTURE_FILES.items():
        target = ws / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)
    return ws


def sample_source(name, url, **extra):
    source = {
        "bookSourceName": name, "bookSourceUrl": url, "bookSourceGroup": "测试",
        "bookSourceType": 0, "enabled": True, "enabledExplore": True,
        "searchUrl": "/search?q={{key}}",
        "ruleSearch": {"bookList": "div.item", "name": "h1", "bookUrl": "a@href"},
        "ruleToc": {"chapterList": "li a"},
        "ruleContent": {"content": "article"},
    }
    source.update(extra)
    return source


def sample_evidence(index=0):
    return {
        "access_path": "search", "book_title": f"测试小说{index}", "author": "作者",
        "book_url": f"https://good-{index}.org/book/1",
        "toc_url": f"https://good-{index}.org/book/1/all",
        "chapter_count": 20, "toc_extra_pages": 0, "sampled_indices": [0, 19],
        "samples": [
            {"chapter_index": 0, "final_url": f"https://good-{index}.org/c/1", "ok": True,
             "chars": 500, "cjk": 300, "sha256": "a" * 64},
            {"chapter_index": 19, "final_url": f"https://good-{index}.org/c/2", "ok": True,
             "chars": 520, "cjk": 320, "sha256": "b" * 64},
        ],
    }


class ShardPlanAndContextTests(unittest.TestCase):
    def test_balanced_plan_shards_cover_each_batch_exactly_once_and_preserve_global_indices(self):
        snapshot = json.loads(SNAPSHOT.read_text("utf-8"))
        sha = hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest()
        fixed = legado_full.build_full_plan(snapshot, sha, "20261224", 20)
        self.assertEqual((fixed["total_sources"], fixed["eligible_sources"], fixed["batch_count"]), (211, 195, 10))
        # Synthetic historical durations: heavy late sources should spread
        # across batches instead of piling into the last fixed batch.
        history = {str(i): (50.0 if i % 11 == 0 else 1.0) for i in range(len(snapshot))}
        balanced = legado_full.build_full_plan(
            snapshot, sha, "20261224", 20, batch_mode="balanced", duration_history=history,
        )
        self.assertEqual(balanced["batch_mode"], "balanced")
        self.assertEqual(balanced["batch_count"], fixed["batch_count"])
        all_indices = []
        for batch in balanced["batches"]:
            indices = [sample["snapshot_index"] for sample in batch["samples"]]
            self.assertEqual(indices, sorted(indices))
            self.assertLessEqual(len(indices), 20)
            all_indices.extend(indices)
        eligible_expected = sorted(
            index for index, source in enumerate(snapshot) if legado_full.md3_pilot._eligible(source)
        )
        self.assertEqual(sorted(all_indices), eligible_expected)
        self.assertEqual(len(all_indices), len(set(all_indices)))
        # Heavy indices are distributed rather than concentrated in one batch.
        heavy_batches = {
            batch["batch_id"] for batch in balanced["batches"]
            for sample in batch["samples"] if int(sample["snapshot_index"]) % 11 == 0
        }
        self.assertGreaterEqual(len(heavy_batches), 5)
        legado_full.verify_plan_against_snapshot(balanced, snapshot, sha)
        tampered = json.loads(json.dumps(balanced))
        tampered["batches"][0]["samples"][0]["snapshot_index"] = tampered["batches"][1]["samples"][0]["snapshot_index"]
        with self.assertRaises(ValueError):
            legado_full.verify_plan_against_snapshot(tampered, snapshot, sha)

        shards = legado_full.build_shards(balanced, 5)
        self.assertEqual(len(shards), 5)
        self.assertEqual(len({tuple(s["batches"]) for s in shards}), 5)
        planned_batches = sorted(b["batch_id"] for b in balanced["batches"])
        assigned = sorted(batch for shard in shards for batch in shard["batches"])
        self.assertEqual(assigned, planned_batches)
        self.assertEqual(len(assigned), len(set(assigned)))
        # Deterministic across repeated calls.
        self.assertEqual(shards, legado_full.build_shards(balanced, 5))

    def test_freeze_context_and_strict_shard_documents_reject_missing_wrong_or_duplicate(self):
        snapshot = json.loads(SNAPSHOT.read_text("utf-8"))
        sha = hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest()
        plan = legado_full.build_full_plan(
            snapshot, sha, "20261224", 20, batch_mode="balanced",
            duration_history={str(i): float(i % 7 + 1) for i in range(len(snapshot))},
        )
        context = legado_full.freeze_full_context(
            plan, sha, "a" * 40, "b" * 40, run_id="123", run_attempt="2",
            collection="daily", frozen_at="2026-12-25T00:00:00Z",
        )
        self.assertEqual(context["kind"], legado_full.FULL_FREEZE_CONTEXT_KIND)
        plan_sha = hashlib.sha256(legado_full._json_bytes(plan)).hexdigest()
        self.assertEqual(context["plan_sha256"], plan_sha)
        self.assertEqual(legado_full._context_errors(context, plan, sha, "a" * 40), [])
        self.assertIn("FREEZE_CONTEXT_UPSTREAM_MISMATCH",
                      legado_full._context_errors(context, plan, sha, "c" * 40))

        shards = legado_full.build_shards(plan, 5)
        docs = [
            {
                "schema_version": 1, "kind": legado_full.FULL_SHARD_KIND,
                "shard_id": item["shard_id"], "status": "ok",
                "assigned_batches": item["batches"], "verified_batches": item["batches"],
                "plan_sha256": plan_sha, "snapshot_sha256": sha,
                "upstream_commit": "a" * 40, "git_commit": "b" * 40,
                "run_id": "123", "run_attempt": "2", "timed_out": False,
                "isolation_ok": True, "apk_verified": True,
                "apk_manifest_sha256": "d" * 64, "errors": [],
            }
            for item in shards
        ]
        result = legado_full.validate_shard_documents(plan, docs, context=context)
        self.assertTrue(result["all_ok"])
        self.assertEqual(result["verified_batches"],
                         [b["batch_id"] for b in plan["batches"]])
        self.assertEqual(legado_full.shard_gate_errors({"ok": True, "shards": result}), [])

        missing = docs[:-1]
        with self.assertRaises(ValueError) as ctx:
            legado_full.validate_shard_documents(plan, missing, context=context)
        self.assertIn("SHARDS_MISSING", str(ctx.exception))
        duplicated = docs + [docs[0]]
        with self.assertRaises(ValueError) as ctx:
            legado_full.validate_shard_documents(plan, duplicated, context=context)
        self.assertIn("SHARD_DUPLICATE_ID", str(ctx.exception))
        wrong = json.loads(json.dumps(docs))
        wrong[0]["verified_batches"] = wrong[1]["assigned_batches"]
        with self.assertRaises(ValueError) as ctx:
            legado_full.validate_shard_documents(plan, wrong, context=context)
        self.assertIn("SHARD_BATCHES_DUPLICATED", str(ctx.exception))
        for mutation, code in (
            ({"status": "failed"}, "SHARD_STATUS_NOT_OK"),
            ({"timed_out": True}, "SHARD_TIMED_OUT"),
            ({"isolation_ok": False}, "SHARD_ISOLATION_FAILED"),
            ({"apk_verified": False}, "SHARD_APK_NOT_VERIFIED"),
            ({"plan_sha256": "0" * 64}, "SHARD_PLAN_MISMATCH"),
            ({"run_attempt": "3"}, "SHARD_RUN_ATTEMPT_MISMATCH"),
        ):
            tampered = json.loads(json.dumps(docs))
            tampered[0].update(mutation)
            with self.assertRaises(ValueError) as ctx:
                legado_full.validate_shard_documents(plan, tampered, context=context)
            self.assertIn(code, str(ctx.exception))
        bad_gate = {"ok": True, "shards": dict(result, missing_batches=["batch_001"])}
        self.assertIn("FULL_GATE_MISSING_BATCHES", legado_full.shard_gate_errors(bad_gate))


class SplitCandidateValidationTests(unittest.TestCase):
    def _package(self, ws, tmp, kind="weekly"):
        snapshot, manifest = candidates.prepare_candidate_extension(
            ws / auto.FULL_SNAPSHOT, ws / candidates.DEFAULT_EXPORT,
            ws / candidates.DEFAULT_META, kind, candidates_only=True,
        )
        sha = hashlib.sha256(candidates._json_bytes(snapshot)).hexdigest()
        results, gate = auto._synthetic_full_results(
            snapshot, sha, fail_candidate_indices={1} if len(snapshot) > 1 else set(),
        )
        run_dir = Path(tmp) / "candidate-run"
        package = {
            "kind": kind,
            "source_export": ws / candidates.DEFAULT_EXPORT,
            "source_meta": ws / candidates.DEFAULT_META,
            "manifest": run_dir / "candidate-manifest.json",
            "results": run_dir / "full-results.json",
            "gate": run_dir / "full-gate.json",
        }
        write_json(package["manifest"], manifest)
        write_json(package["results"], results)
        write_json(package["gate"], gate)
        return package, snapshot, manifest

    def test_candidates_only_snapshot_has_independent_indices_and_zero_new_skips(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = fixture_workspace(tmp)
            base = json.loads((ws / auto.FULL_SNAPSHOT).read_text("utf-8"))
            package, candidate_snapshot, manifest = self._package(ws, tmp)
            self.assertEqual(manifest["snapshot_mode"], "candidates_only")
            self.assertGreater(manifest["candidate_count"], 0)
            self.assertEqual(len(candidate_snapshot), manifest["candidate_count"])
            self.assertEqual([item["candidate_index"] for item in manifest["candidates"]],
                             list(range(len(candidate_snapshot))))
            self.assertEqual([item["global_snapshot_index"] for item in manifest["candidates"]],
                             [len(base) + i for i in range(len(candidate_snapshot))])
            # Every candidate is a new site not present in the base snapshot.
            base_keys = {candidates.site_key(s.get("bookSourceUrl") or "") for s in base}
            self.assertFalse(any(candidates.site_key(s.get("bookSourceUrl") or "") in base_keys
                                 for s in candidate_snapshot))

            # Zero new candidates: empty candidate snapshot is valid and adds nothing.
            empty_dir = Path(tmp) / "empty"
            empty_dir.mkdir()
            empty_export = empty_dir / "export.json"
            empty_meta = empty_dir / "meta.json"
            write_json(empty_export, [])
            write_json(empty_meta, {"schema_version": 1, "count": 0, "items": []})
            empty_snapshot, empty_manifest = candidates.prepare_candidate_extension(
                ws / auto.FULL_SNAPSHOT, empty_export, empty_meta, "weekly",
                candidates_only=True,
            )
            self.assertEqual(empty_snapshot, [])
            self.assertEqual(empty_manifest["candidate_count"], 0)
            self.assertEqual(empty_manifest["snapshot_mode"], "candidates_only")

    def test_split_publish_combines_independent_base_and_candidate_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = fixture_workspace(tmp)
            base = json.loads((ws / auto.FULL_SNAPSHOT).read_text("utf-8"))
            base_sha = hashlib.sha256((ws / auto.FULL_SNAPSHOT).read_bytes()).hexdigest()
            base_results, base_gate = auto._synthetic_full_results(base, base_sha)
            base_dir = Path(tmp) / "base-run"
            write_json(base_dir / "results.json", base_results)
            write_json(base_dir / "gate.json", base_gate)
            package, candidate_snapshot, manifest = self._package(ws, tmp)
            validated = candidates.validate_candidate_package(
                ws / auto.FULL_SNAPSHOT, package["source_export"], package["source_meta"],
                package["kind"], package["manifest"], package["results"], package["gate"],
            )
            self.assertEqual(validated["snapshot_mode"], "candidates_only")
            self.assertEqual(validated["base_len"], 0)
            self.assertEqual(validated["tested_existing_count"], 0)
            self.assertEqual(validated["tested_candidate_count"], len(candidate_snapshot))
            self.assertEqual(len(validated["accepted"]), len(candidate_snapshot) - 1)
            self.assertEqual(len(validated["dropped"]), 1)

            out = Path(tmp) / "prepared"
            publish_manifest = auto.prepare_publish_candidate(
                ws, base_dir / "results.json", base_dir / "gate.json", out,
                expected_base_sha=base_sha, candidate_packages=[package],
            )
            summary = publish_manifest["candidate_summary"]
            self.assertEqual(summary["mode"], "split_base_plus_candidates")
            self.assertEqual(summary["tested_existing_count"], len(base))
            self.assertEqual(summary["tested_candidate_count"], len(candidate_snapshot))
            self.assertEqual(summary["accepted_total"], len(candidate_snapshot) - 1)
            merged = json.loads((out / auto.FULL_SNAPSHOT).read_text("utf-8"))
            self.assertEqual(len(merged), len(base) + len(candidate_snapshot) - 1)
            self.assertEqual([s["bookSourceUrl"] for s in merged[:len(base)]],
                             [s["bookSourceUrl"] for s in base])
            self.assertEqual([s["bookSourceName"] for s in merged[:len(base)]],
                             [s["bookSourceName"] for s in base])
            self.assertEqual(publish_manifest["base_total_sources"], len(base))

            # Sharded/shard-failed base gate must block publication.
            bad_gate = dict(base_gate, shards={
                "all_ok": False, "verified_batches": ["batch_001"],
                "missing_batches": ["batch_002"], "duplicate_batches": [],
                "unexpected_shards": [], "apk_verified": True, "isolation_ok": True,
                "timed_out": False,
            })
            bad_base = Path(tmp) / "bad-base"
            write_json(bad_base / "results.json", base_results)
            write_json(bad_base / "gate.json", bad_gate)
            with self.assertRaises(ValueError) as ctx:
                auto.prepare_publish_candidate(
                    ws, bad_base / "results.json", bad_base / "gate.json",
                    Path(tmp) / "bad-out", expected_base_sha=base_sha,
                    candidate_packages=[package],
                )
            self.assertIn("FULL_GATE_SHARDS_FAILED", str(ctx.exception))

            # Candidate gate with failed shard proof is rejected too.
            bad_candidate_gate = dict(json.loads(Path(package["gate"]).read_text("utf-8")),
                                      shards={"all_ok": False, "verified_batches": []})
            write_json(package["gate"], bad_candidate_gate)
            with self.assertRaises(ValueError) as ctx:
                candidates.validate_candidate_package(
                    ws / auto.FULL_SNAPSHOT, package["source_export"], package["source_meta"],
                    package["kind"], package["manifest"], package["results"], package["gate"],
                )
            self.assertIn("CANDIDATE_GATE_SHARDS_FAILED", str(ctx.exception))


class WorkflowShardingContractTests(unittest.TestCase):
    def test_daily_split_base_starts_immediately_and_candidates_are_test_only_after_merge(self):
        auto_text = (ROOT / ".github/workflows/legado-automation.yml").read_text("utf-8")
        full_text = (ROOT / ".github/workflows/legado-full.yml").read_text("utf-8")
        script = (ROOT / "ci/md3-pilot/run-emulator-pilot.sh").read_text("utf-8")
        # Base validation no longer waits for weekly/monthly candidate prep.
        full_job = auto_text.split("  full-validation:\n", 1)[1].split(
            "  daily-candidates-validation:\n", 1
        )[0]
        self.assertNotIn("prepare-daily-candidates", full_job)
        self.assertIn("needs:\n      - plan", full_job)
        candidate_job = auto_text.split("  daily-candidates-validation:\n", 1)[1].split(
            "  publish:\n", 1
        )[0]
        self.assertIn("prepare-daily-candidates.result == 'success'", candidate_job)
        self.assertIn("candidate_count != '0'", candidate_job)
        self.assertIn("snapshot_mode: candidates_only", candidate_job)
        self.assertIn("artifact_suffix: -daily-candidates", candidate_job)
        # Candidate-only emulator shards wait for the base validation job to
        # succeed, keeping concurrent production shards within one 5-shard
        # matrix while base still runs in parallel with weekly/monthly prep.
        self.assertIn("      - full-validation\n", candidate_job)
        self.assertIn("needs.full-validation.result == 'success'", candidate_job)
        self.assertNotIn("needs.prepare-daily-candidates", full_job)
        self.assertNotIn("needs.full-validation.result", full_job)
        legacy_job = auto_text.split("  legacy-full-validation:\n", 1)[1].split(
            "  publish:\n", 1
        )[0]
        self.assertIn("vars.LEGADO_SHARDING_ENABLED == '0'", legacy_job)
        self.assertIn("needs:\n      - plan\n      - prepare-daily-candidates", legacy_job)
        self.assertIn("needs.prepare-daily-candidates.result == 'success'", legacy_job)
        self.assertIn("snapshot_mode: extended", legacy_job)
        self.assertIn("candidate_artifact: legado-daily-candidates", legacy_job)
        self.assertIn("artifact_suffix: -daily\n", legacy_job)
        self.assertIn("vars.LEGADO_SHARDING_ENABLED != '0'", full_job)
        self.assertIn("vars.LEGADO_SHARDING_ENABLED != '0'", candidate_job)
        publish = auto_text.split("  publish:\n", 1)[1]
        self.assertIn("daily-candidates-validation.result == 'success'", publish)
        self.assertIn("legacy-full-validation'].result == 'success'", publish)
        self.assertIn("LEGACY_MANIFEST", publish)
        self.assertIn("CANDIDATE_COUNT", publish)
        self.assertIn("--candidate-results \"$CAND_RESULTS\"", publish)
        self.assertIn("--candidate-kind daily", publish)
        # Sharded weekly job passes 6 collect + 6 prescreen shards and rollback variable.
        weekly = auto_text.split("  weekly-incremental:\n", 1)[1].split("  monthly-history:\n", 1)[0]
        self.assertIn("--web-shards \"$WEEKLY_WEB_SHARDS\"", weekly)
        self.assertIn("--verify-shards \"$WEEKLY_VERIFY_SHARDS\"", weekly)
        self.assertIn("vars.LEGADO_WEEKLY_SHARDS || '6'", weekly)
        self.assertIn("--max-total-concurrency \"$WEEKLY_MAX_TOTAL_CONCURRENCY\"", weekly)
        # Full workflow sharded jobs: one plan/context freeze, one APK prepare,
        # bounded matrix shards, strict aggregate; legacy job is the rollback.
        self.assertIn("if: vars.LEGADO_SHARDING_ENABLED == '0'", full_text)
        self.assertIn("if: vars.LEGADO_SHARDING_ENABLED != '0'", full_text)
        self.assertIn("matrix: ${{ fromJson(needs.shard-plan.outputs.matrix) }}", full_text)
        self.assertIn("legado_full.py shards", full_text)
        self.assertIn("freeze-context", full_text)
        self.assertIn("snapshot_mode:", full_text)
        shard_job = full_text.split("  android-shard:\n", 1)[1].split("  aggregate:\n", 1)[0]
        self.assertIn("md3_apk_cache.py verify-pair", shard_job)
        self.assertIn("FULL_SHARD_MODE: \"1\"", shard_job)
        self.assertIn("FULL_SHARD_ID: ${{ matrix.shard_id }}", shard_job)
        self.assertIn("FULL_BATCHES: ${{ matrix.batches }}", shard_job)
        self.assertNotIn("unittest discover", shard_job)
        self.assertNotIn("check_output.py", shard_job)
        agg_job = full_text.split("  aggregate:\n", 1)[1]
        self.assertIn("legado_full.py verify-shards", agg_job)
        self.assertIn("--shards-dir pilot-output/shard-docs", agg_job)
        self.assertIn("--context pilot-output/full-freeze-context.json", agg_job)
        self.assertIn("legado_full.py aggregate", agg_job)
        self.assertIn("needs:\n      - shard-plan\n      - apk-prepare\n      - android-shard", agg_job)
        self.assertIn("legado-full-${{ github.run_id }}-${{ github.run_attempt }}${{ inputs.artifact_suffix }}", agg_job)
        # Emulator script shard mode: validates explicit ownership, skips central
        # aggregate/merge, emits sanitized shard document for strict central merge.
        self.assertIn('FULL_SHARD_MODE="${FULL_SHARD_MODE:-0}"', script)
        self.assertIn("Shard mode requires explicit FULL_BATCHES ownership", script)
        self.assertIn('if [ "$FULL_SHARD_MODE" = "1" ]; then', script)
        self.assertIn('"kind": "legado-full-shard"', script)
        self.assertIn("SHARD_APK_NOT_VERIFIED", script)
        self.assertIn("FULL_APK_MANIFEST_SHA256", script)
        # Candidate snapshots use a workspace-relative path; the script accepts
        # both absolute and workspace-relative arguments without double-joining.
        self.assertNotIn("$RUNNER_TEMP/candidate-snapshot.json", full_text)
        self.assertIn("SNAPSHOT=\"pilot-output/candidate-snapshot.json\"", full_text)
        self.assertIn("CANDIDATE_SNAPSHOT_DIGEST_MISMATCH", full_text)
        self.assertIn('case "$FULL_SNAPSHOT_REL" in', script)
        self.assertIn("/*|[A-Za-z]:/*)", script)
        # Raw snapshot rules are never upload paths in any full-workflow job.
        for upload_block in full_text.split("uses: actions/upload-artifact@")[1:]:
            paths = upload_block.split("path: |", 1)[1].split("if-no-files-found", 1)[0]
            self.assertNotIn("candidate-snapshot", paths)
            self.assertNotIn("legado-free-text-sources.json", paths)
        # Production prepares exactly one shared APK pair in parallel with
        # collection and passes the same artifact/key/manifest digest to both
        # base and candidate validation groups; trial stays self-prepared.
        trial_text = (ROOT / ".github/workflows/legado-automation-trial.yml").read_text("utf-8")
        self.assertNotIn("apk_pair_artifact", trial_text)
        apk_job = auto_text.split("  apk-prepare:\n", 1)[1].split("  weekly-incremental:\n", 1)[0]
        self.assertIn("needs: plan", apk_job)
        self.assertIn("vars.LEGADO_SHARDING_ENABLED != '0'", apk_job)
        self.assertEqual(apk_job.count("name: legado-apk-pair-${{ github.run_id }}-${{ github.run_attempt }}"), 1)
        self.assertIn("apk_manifest_sha256: ${{ steps.manifest-sha.outputs.sha256 }}", apk_job)
        self.assertIn("apk_pair_artifact: legado-apk-pair-${{ github.run_id }}-${{ github.run_attempt }}", full_job)
        self.assertIn("apk_manifest_sha256: ${{ needs.apk-prepare.outputs.apk_manifest_sha256 }}", full_job)
        self.assertIn("apk_pair_artifact: legado-apk-pair-${{ github.run_id }}-${{ github.run_attempt }}", candidate_job)
        self.assertIn("apk_manifest_sha256: ${{ needs.apk-prepare.outputs.apk_manifest_sha256 }}", candidate_job)
        self.assertIn("if: vars.LEGADO_SHARDING_ENABLED != '0' && inputs.apk_pair_artifact == ''", full_text)
        self.assertIn("APK_PAIR_MANIFEST_DIGEST_MISMATCH", shard_job)
        self.assertIn("APK_PAIR_MANIFEST_DIGEST_MISMATCH", agg_job)
        # Resume parameters are guarded first in sharded plan; batch_ids select
        # an exact validated set; prior balanced plan/freeze context are checked.
        shard_plan = full_text.split("  shard-plan:\n", 1)[1].split("  apk-prepare:\n", 1)[0]
        self.assertLess(shard_plan.index("id: resume-input-guard"),
                        shard_plan.index("actions/checkout@"))
        self.assertIn("Verify trusted prior full run metadata before any sharded resume download", shard_plan)
        self.assertIn("Download prior sharded full artifact after metadata verification", shard_plan)
        self.assertIn("prepare-shard-resume", shard_plan)
        self.assertIn("--select \"$FULL_BATCHES\"", shard_plan)
        self.assertIn("FULL_RESUME_DIR", shard_job)
        self.assertNotIn("Download shard_01 artifact", agg_job)
        self.assertNotIn("Download shard_05 artifact", agg_job)
        self.assertIn("legado_full.py download-shards", agg_job)
        self.assertIn("--frozen-shards pilot-output/full-shards.json", agg_job)
        self.assertIn("--destination \"$RUNNER_TEMP/shards\"", agg_job)
        self.assertIn("legado_full.py stage-shards", agg_job)
        self.assertIn("--resume-batch-dir pilot-output/resume-batches/full-batches", agg_job)
        self.assertIn("VERIFY_RC=0", agg_job)
        self.assertIn("|| VERIFY_RC=$?", agg_job)
        self.assertIn("AGGREGATE_RC=0", agg_job)
        self.assertIn("|| AGGREGATE_RC=$?", agg_job)
        self.assertIn("SHARD_VERIFICATION_OR_AGGREGATION_FAILED", agg_job)
        self.assertIn("--shards-manifest pilot-output/full-shards.json", agg_job)
        self.assertIn("--frozen-shards pilot-output/full-shards.json", agg_job)
        self.assertIn("--apk-manifest-sha256", agg_job)
        # Production candidate-only new runs are accepted only with the exact
        # suffix/mode/no-resume combination; wrong mode/suffix and resume conflict
        # are rejected at the earliest guard.
        self.assertIn("-daily-candidates) RESUME_MODE=production; EXPECTED_SUFFIX=-daily-candidates; EXPECTED_SNAPSHOT=candidates_only ;;", full_text)
        self.assertIn("RESUME_SNAPSHOT_MODE_MISMATCH", full_text)
        self.assertIn("RESUME_DAILY_CANDIDATES_FORBIDDEN", full_text)
        self.assertIn("DAILY_CANDIDATES_KIND_INVALID", full_text)
        self.assertIn("DAILY_CANDIDATES_ARTIFACT_REQUIRED", full_text)
        # Branch/event protection covers default sharded mode before plan and
        # both prepare/plan jobs; APK failure and plan failure block downstream.
        self.assertIn("Verify dedicated full validation ref", full_text)
        self.assertGreaterEqual(full_text.count("Verify dedicated full validation ref"), 3)
        sp = full_text.split("  shard-plan:\n", 1)[1].split("  apk-prepare:\n", 1)[0]
        self.assertLess(sp.index("Verify dedicated full validation ref"),
                        sp.index("tools/legado_full.py plan"))
        self.assertLess(sp.index("Verify dedicated full validation ref"),
                        sp.index("actions/checkout@"))
        apk = full_text.split("  apk-prepare:\n", 1)[1].split("  android-shard:\n", 1)[0]
        self.assertLess(apk.index("Verify dedicated full validation ref"),
                        apk.index("actions/checkout@"))
        self.assertIn("needs.shard-plan.result == 'success'", shard_job)
        self.assertIn("needs.apk-prepare.result == 'success'", full_job)
        self.assertIn("needs.apk-prepare.result == 'success'", candidate_job)
        self.assertIn("group: legado-full-${{ github.ref }}-${{ inputs.artifact_suffix || '' }}", full_text)
        self.assertIn("cancel-in-progress: false", full_text.split("\njobs:\n", 1)[0])
        # Balanced prior plans stay equal to the fresh plan; trusted legacy fixed
        # plans are adopted before freeze and missing-only shard selection.
        self.assertLess(sp.index("Adopt trusted legacy fixed resume plan before freezing context"),
                        sp.index("id: freeze"))
        self.assertLess(sp.index("id: freeze"), sp.index("id: resume-shard"))
        self.assertLess(sp.index("id: resume-shard"), sp.index("id: shards"))
        self.assertIn("adopt-legacy-plan", sp)
        self.assertIn("resume-plan-mode", sp)
        self.assertIn("case \"$PLAN_MODE\" in", sp)
        self.assertNotIn("if find \"$RUNNER_TEMP/resume-full\" -type f -name full-freeze-context.json", sp)
        self.assertIn("RESUME_SHARD_NO_MISSING_BATCHES", sp)
        self.assertIn("--github-output \"$GITHUB_OUTPUT\"", sp)
        # Zero candidate count is never inferred from a failed parse.
        count_step = auto_text.split("Read daily candidate count for split validation", 1)[1].split(
            "Upload one combined daily candidate source", 1
        )[0]
        self.assertNotIn("except Exception", count_step)
        self.assertIn("DAILY_CANDIDATE_COUNT_INVALID", count_step)
        self.assertIn("DAILY_CANDIDATE_COUNT_MISMATCH", count_step)

    def test_candidate_validation_waits_for_base_and_serializes_shards_without_blocking_collection(self):
        auto_text = (ROOT / ".github/workflows/legado-automation.yml").read_text("utf-8")
        jobs_text = auto_text.split("\njobs:\n", 1)[1]
        job_names = re.findall(r"(?m)^  ([A-Za-z0-9_-]+):\s*$", jobs_text)
        blocks = {}
        for name in job_names:
            marker = f"  {name}:\n"
            start = jobs_text.index(marker) + len(marker)
            match = re.search(r"(?m)^  [A-Za-z0-9_-]+:\s*$", jobs_text[start:])
            blocks[name] = jobs_text[start:start + match.start()] if match else jobs_text[start:]

        def job_needs(block):
            match = re.search(r"(?m)^    needs:\n((?:      - [A-Za-z0-9_-]+\n)+)", block)
            if not match:
                return []
            return re.findall(r"^      - ([A-Za-z0-9_-]+)$", match.group(1), re.M)

        def job_if(block):
            match = re.search(r"(?m)^    if: \|\n((?:      .*\n|\n)+)", block)
            self.assertIsNotNone(match)
            lines = []
            for line in match.group(1).splitlines():
                if line.startswith("      "):
                    lines.append(line[6:])
                elif line == "":
                    lines.append("")
                else:
                    break
            return "\n".join(lines)

        def evaluate(expr, *, results=None, outputs=None, variables=None, github=None):
            results = results or {}
            outputs = outputs or {}
            variables = variables or {}
            github = github or {}
            text = re.sub(r"always\(\)", "True", expr)
            text = re.sub(
                r"needs\['([A-Za-z0-9_-]+)'\]\.result",
                lambda m: repr(results.get(m.group(1))), text,
            )
            text = re.sub(
                r"needs\.([A-Za-z0-9_-]+)\.result",
                lambda m: repr(results.get(m.group(1))), text,
            )
            text = re.sub(
                r"needs\.([A-Za-z0-9_-]+)\.outputs\.([A-Za-z0-9_]+)",
                lambda m: repr(outputs.get(m.group(1), {}).get(m.group(2), "")), text,
            )
            text = re.sub(
                r"vars\.([A-Za-z0-9_]+)",
                lambda m: repr(variables.get(m.group(1), "")), text,
            )
            text = re.sub(
                r"github\.ref\b", lambda m: repr(github.get("ref", "")), text
            )
            text = re.sub(
                r"github\.event_name\b",
                lambda m: repr(github.get("event_name", "")), text,
            )
            text = text.replace("&&", " and ").replace("||", " or ")
            return bool(eval("(" + text + ")", {"__builtins__": {}}, {}))

        # Dependency graph must be acyclic and keep collection independent.
        graph = {name: job_needs(block) for name, block in blocks.items()}
        state = {}

        def visit(node):
            if state.get(node) == 1:
                return False
            if state.get(node) == 2:
                return True
            state[node] = 1
            for dep in graph[node]:
                self.assertIn(dep, graph, (node, dep))
                if not visit(dep):
                    return False
            state[node] = 2
            return True

        self.assertTrue(all(visit(name) for name in graph))
        full_block = blocks["full-validation"]
        candidate_block = blocks["daily-candidates-validation"]
        legacy_block = blocks["legacy-full-validation"]
        publish_block = blocks["publish"]
        self.assertEqual(job_needs(full_block), ["plan", "apk-prepare"])
        self.assertIn("full-validation", job_needs(candidate_block))
        self.assertIn("prepare-daily-candidates", job_needs(candidate_block))
        self.assertNotIn("full-validation", job_needs(blocks["prepare-daily-candidates"]))
        self.assertNotIn("daily-candidates-validation", job_needs(full_block))
        self.assertNotIn("full-validation", job_needs(legacy_block))

        full_if = job_if(full_block)
        candidate_if = job_if(candidate_block)
        legacy_if = job_if(legacy_block)
        publish_if = job_if(publish_block)
        main_gh = {"ref": "refs/heads/main", "event_name": "schedule"}
        enabled = {"LEGADO_SHARDING_ENABLED": "1"}
        disabled = {"LEGADO_SHARDING_ENABLED": "0"}
        base_results = {
            "plan": "success", "prepare-daily-candidates": "success",
            "apk-prepare": "success", "full-validation": "success",
            "daily-candidates-validation": "success",
            "legacy-full-validation": "skipped",
            "weekly-incremental": "skipped", "monthly-history": "skipped",
        }
        large_outputs = {
            "plan": {"has_full": "true"},
            "prepare-daily-candidates": {"candidate_count": "150"},
        }
        # Base starts as soon as plan/APK are ready, independent of collection.
        self.assertTrue(evaluate(
            full_if,
            results={"plan": "success", "apk-prepare": "success"},
            outputs={"plan": {"has_full": "true"}}, variables=enabled, github=main_gh,
        ))
        # Large candidate batch: candidate validation only after base success.
        self.assertTrue(evaluate(
            candidate_if, results=base_results, outputs=large_outputs,
            variables=enabled, github=main_gh,
        ))
        # Base failure blocks candidate validation even with always(), and blocks publish.
        failed_base = dict(base_results, **{"full-validation": "failure"})
        self.assertFalse(evaluate(
            candidate_if, results=failed_base, outputs=large_outputs,
            variables=enabled, github=main_gh,
        ))
        self.assertFalse(evaluate(
            publish_if,
            results=dict(failed_base, **{"daily-candidates-validation": "success"}),
            outputs=large_outputs, variables=enabled, github=main_gh,
        ))
        self.assertFalse(evaluate(
            publish_if,
            results=dict(failed_base, **{"daily-candidates-validation": "skipped"}),
            outputs=large_outputs, variables=enabled, github=main_gh,
        ))
        # Zero new candidates: skip candidate-only validation, base still publishes.
        zero_results = dict(base_results, **{"daily-candidates-validation": "skipped"})
        zero_outputs = {
            "plan": {"has_full": "true"},
            "prepare-daily-candidates": {"candidate_count": "0"},
        }
        self.assertFalse(evaluate(
            candidate_if, results=base_results, outputs=zero_outputs,
            variables=enabled, github=main_gh,
        ))
        self.assertTrue(evaluate(
            publish_if, results=zero_results, outputs=zero_outputs,
            variables=enabled, github=main_gh,
        ))
        # Sharding-off rollback uses legacy single validation, never candidate split.
        off_results = {
            "plan": "success", "prepare-daily-candidates": "success",
            "legacy-full-validation": "success", "full-validation": "skipped",
            "daily-candidates-validation": "skipped",
            "weekly-incremental": "skipped", "monthly-history": "skipped",
        }
        self.assertFalse(evaluate(
            full_if, results={"plan": "success", "apk-prepare": "success"},
            outputs=large_outputs, variables=disabled, github=main_gh,
        ))
        self.assertFalse(evaluate(
            candidate_if, results=base_results, outputs=large_outputs,
            variables=disabled, github=main_gh,
        ))
        self.assertTrue(evaluate(
            legacy_if,
            results={"plan": "success", "prepare-daily-candidates": "success"},
            outputs=large_outputs, variables=disabled, github=main_gh,
        ))
        self.assertTrue(evaluate(
            publish_if, results=off_results, outputs=large_outputs,
            variables=disabled, github=main_gh,
        ))
        # Candidate validation reuses the single shared APK artifact/key/digest.
        self.assertIn(
            "apk_pair_artifact: legado-apk-pair-${{ github.run_id }}-${{ github.run_attempt }}",
            candidate_block,
        )
        self.assertIn("apk_key: ${{ needs.apk-prepare.outputs.apk_key }}", candidate_block)
        self.assertIn(
            "apk_manifest_sha256: ${{ needs.apk-prepare.outputs.apk_manifest_sha256 }}",
            candidate_block,
        )
        self.assertNotIn("actions/cache", candidate_block)
        self.assertNotIn("md3_apk_cache.py stage", candidate_block)

    def test_ref_event_guard_executes_before_work_and_rejects_unsupported_branch_events(self):
        full_text = (ROOT / ".github/workflows/legado-full.yml").read_text("utf-8")
        bash = r"D:\Program Files\Git\bin\bash.exe"
        if not Path(bash).exists():
            bash = shutil.which("bash") or ""
        if not bash:
            self.skipTest("bash is required for workflow ref guard execution")
        for job in ("shard-plan", "apk-prepare"):
            block = full_text.split(f"  {job}:\n", 1)[1]
            match = re.search(r"(?m)^  [A-Za-z0-9_-]+:\s*$", block)
            if match:
                block = block[:match.start()]
            step = block.split("      - name: Verify dedicated full validation ref\n", 1)[1].split(
                "\n      - ", 1
            )[0]
            script_lines = []
            for line in step.split("        run: |\n", 1)[1].splitlines():
                if line.startswith("          "):
                    script_lines.append(line[10:])
                elif line == "":
                    script_lines.append("")
                else:
                    break
            script = "\n".join(script_lines) + "\n"
            for ref, event, ok in (
                ("refs/heads/main", "schedule", True),
                ("refs/heads/main", "workflow_dispatch", True),
                ("refs/heads/main", "push", False),
                ("refs/heads/ci/md3-automation-trial", "push", True),
                ("refs/heads/ci/md3-automation-trial", "schedule", False),
                ("refs/heads/ci/md3-pilot-full", "push", True),
                ("refs/heads/feature", "push", False),
            ):
                with self.subTest(job=job, ref=ref, event=event):
                    env = os.environ.copy()
                    env.update({"GITHUB_REF": ref, "GITHUB_EVENT_NAME": event})
                    proc = subprocess.run(
                        [bash, "-c", script], capture_output=True, text=True,
                        encoding="utf-8", errors="replace", env=env, timeout=30, check=False,
                    )
                    self.assertEqual(proc.returncode == 0, ok, (proc.stdout, proc.stderr))
                    if not ok and ref == "refs/heads/feature":
                        self.assertIn("unsupported full validation ref/event", proc.stderr)


class ApkPairManifestTests(unittest.TestCase):
    @staticmethod
    def write_signed_apk(path: Path, marker: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("AndroidManifest.xml", b"manifest-" + marker)
            archive.writestr("classes.dex", b"dex-" + marker)
            archive.writestr("META-INF/CERT.SF", b"Signature-Version: 1.0\n")
            archive.writestr("META-INF/CERT.RSA", b"fake-cert-" + marker)

    def test_prepare_once_verify_every_shard_and_reject_digest_or_key_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            upstream = root / "upstream"
            main = upstream / apk_cache.MAIN_APK_DIR / "app-debug.apk"
            test = upstream / apk_cache.TEST_APK_DIR / "app-debug-androidTest.apk"
            self.write_signed_apk(main, b"main")
            self.write_signed_apk(test, b"test")
            cache_dir = root / "pilot-apk-cache"
            manifest = root / "apk-pair-manifest.json"
            apk_cache.stage_built_pair(
                upstream, cache_dir, manifest, key="md3-apk-pair-v1-" + "a" * 64,
                upstream_commit="c" * 40,
            )
            verified = apk_cache.verify_pair_manifest(
                manifest, cache_dir / apk_cache.APP_CACHE_NAME,
                cache_dir / apk_cache.TEST_CACHE_NAME,
                expected_key="md3-apk-pair-v1-" + "a" * 64,
                expected_upstream_commit="c" * 40,
            )
            self.assertTrue(verified["valid"])
            self.assertTrue(verified["signature_verified"])
            # Each shard materializes the same verified pair bytes.
            shard_upstream = root / "shard-upstream"
            apk_cache.materialize_verified_pair(
                cache_dir / apk_cache.APP_CACHE_NAME,
                cache_dir / apk_cache.TEST_CACHE_NAME, shard_upstream,
            )
            self.assertEqual(
                (shard_upstream / apk_cache.MAIN_APK_DIR / apk_cache.CACHED_MAIN_NAME).read_bytes(),
                (cache_dir / apk_cache.APP_CACHE_NAME).read_bytes(),
            )
            with self.assertRaises(apk_cache.CacheError):
                apk_cache.verify_pair_manifest(
                    manifest, cache_dir / apk_cache.APP_CACHE_NAME,
                    cache_dir / apk_cache.TEST_CACHE_NAME,
                    expected_key="md3-apk-pair-v1-" + "b" * 64,
                )
            with self.assertRaises(apk_cache.CacheError):
                apk_cache.verify_pair_manifest(
                    manifest, cache_dir / apk_cache.APP_CACHE_NAME,
                    cache_dir / apk_cache.TEST_CACHE_NAME,
                    expected_upstream_commit="d" * 40,
                )
            # Tampered bytes / unsigned archive are blocked.
            tampered = root / "tampered.apk"
            self.write_signed_apk(tampered, b"main-tampered")
            with self.assertRaises(apk_cache.CacheError):
                apk_cache.verify_pair_manifest(
                    manifest, tampered, cache_dir / apk_cache.TEST_CACHE_NAME,
                )
            unsigned = root / "unsigned.apk"
            with zipfile.ZipFile(unsigned, "w") as archive:
                archive.writestr("AndroidManifest.xml", b"manifest")
                archive.writestr("classes.dex", b"dex")
            with self.assertRaises(apk_cache.CacheError):
                apk_cache.verify_apk_signature(unsigned)


class WeeklyShardTests(unittest.TestCase):
    def test_sharded_collection_refreshes_directory_once_bounds_concurrency_and_relays_sanitized(self):
        web_feeds = [f"https://feed-{index}.example/list.json" for index in range(12)]
        miao_feeds = {f"https://miao-{index}.example/a.json?token=SENTINEL_{index}": f"目录{index}"
                      for index in range(4)}
        html = "".join(
            f'<h1>目录{i}</h1><a href="yuedu://booksource/importonline?src={url}">x</a>'
            for i, url in enumerate(miao_feeds)
        )
        lock = threading.Lock()
        active = [0]
        peak = [0]

        class FakeHttpClient:
            def __init__(self, *args, **kwargs):
                self.request_count = 0

            def fetch(self, url):
                with lock:
                    self.request_count += 1
                    active[0] += 1
                    peak[0] = max(peak[0], active[0])
                time.sleep(0.02)
                with lock:
                    active[0] -= 1
                if url == web_sources.MIAO_INDEX_URL:
                    body = html.encode("utf-8")
                    return type("R", (), {
                        "ok": True, "status": 200, "body": body, "text": html,
                        "truncated": False, "error_type": "",
                    })()
                if "token=" in url:
                    slug = url.split("//", 1)[1].split(".", 1)[0]
                    rows = [sample_source("妙源" + slug, f"https://{slug}.example")]
                else:
                    slug = url.split("//", 1)[1].split(".", 1)[0]
                    rows = [sample_source("网页源" + slug, f"https://{slug}.example")]
                return type("R", (), {
                    "ok": True, "status": 200,
                    "body": json.dumps(rows, ensure_ascii=False).encode("utf-8"),
                    "text": "", "truncated": False, "error_type": "",
                })()

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(web_sources, "FEEDS", web_feeds), \
             mock.patch.object(web_sources, "HttpClient", FakeHttpClient), \
             mock.patch("builtins.print"):
            root = Path(td)
            result = web_sources.collect_all_sharded(
                str(root), groups=("web", "miao"), shard_count=6,
                max_total_concurrency=8, feed_workers=4,
            )
            web_audit = json.loads((root / "cache/web/web-feeds.json").read_text("utf-8"))
            web_records = json.loads((root / "cache/web/web-records.json").read_text("utf-8"))
            miao_audit = json.loads((root / "cache/web/miao-feeds.json").read_text("utf-8"))
            miao_records = json.loads((root / "cache/web/miao-records.json").read_text("utf-8"))
            relays = json.loads((root / "cache/web/web-shards.json").read_text("utf-8"))
            shard_dir_entries = list((root / "cache/web/shards").glob("*")) \
                if (root / "cache/web/shards").exists() else []
        self.assertTrue(result["ok"])
        self.assertEqual(result["failed_groups"], [])
        self.assertEqual(result["groups"]["web"]["shards"], 6)
        self.assertEqual(result["groups"]["miao"]["shards"], 4)
        self.assertGreater(peak[0], 1)
        self.assertLessEqual(peak[0], 8)
        self.assertEqual(result["requests"], 1 + len(web_feeds) + len(miao_feeds))
        self.assertEqual([row["url"] for row in web_audit], web_feeds)
        self.assertEqual([r["source_url"] for r in web_records], web_feeds)
        self.assertEqual([row["url"] for row in miao_audit],
                         [web_sources.redact_url(u) for u in miao_feeds])
        self.assertEqual([r["source_url"] for r in miao_records],
                         [web_sources.redact_url(u) for u in miao_feeds])
        self.assertEqual(len(relays["shards"]), 6)
        relay_text = json.dumps(relays)
        self.assertNotIn("token=", relay_text)
        self.assertNotIn("SENTINEL", relay_text)
        self.assertNotIn("bookSourceUrl", relay_text)
        self.assertEqual(shard_dir_entries, [])

    def test_site_shards_are_deterministic_and_alias_grouped_sites_never_split(self):
        jobs = [
            [{"candidate_id": f"c{i}", "site_key": f"site{i}.example"}]
            for i in range(11)
        ]
        shards = sharding.deterministic_site_shards(jobs, 6)
        self.assertEqual(len(shards), 6)
        flat = [job[0]["candidate_id"] for shard in shards for job in shard]
        self.assertEqual(sorted(flat), sorted(job[0]["candidate_id"] for job in jobs))
        self.assertEqual(len(flat), len(set(flat)))
        self.assertEqual(shards, sharding.deterministic_site_shards(list(reversed(jobs)), 6))

    def test_web_and_pipeline_prescreen_six_shards_match_serial_and_consolidate_caches(self):
        class FakeWebVerifier:
            def __init__(self, config, http_client):
                self.http = http_client

            def verify(self, source, source_id="", source_meta=None):
                time.sleep(0.01)
                self.http.request_count = getattr(self.http, "request_count", 0) + 1
                return {
                    "status": "passed", "category": "ok", "reason_code": "passed", "reason": "ok",
                    "access_path": "search", "evidence": sample_evidence(int(source_id.split("_")[-1])),
                    "started_at": "2026-12-25T00:00:00Z", "elapsed_sec": 0.01,
                    "http_stats": {"requests": 1, "errors": 0},
                }

        class FakePipelineVerifier:
            def __init__(self, config, http_client):
                pass

            def verify(self, source, source_id="", source_meta=None):
                time.sleep(0.01)
                index = int(source_id.split("_")[-1])
                return {
                    "candidate_id": source_id, "name": source.get("bookSourceName"),
                    "bookSourceUrl": source.get("bookSourceUrl"),
                    "started_at": "2026-12-25T00:00:00Z", "elapsed_sec": 0.01,
                    "status": "passed", "category": "ok", "reason_code": "passed", "reason": "ok",
                    "access_path": "search", "steps": {"search": {"status": "ok"}},
                    "evidence": sample_evidence(index), "http_stats": {"requests": 1, "errors": 0},
                }

        def prepare_web_root(root):
            (root / "dist").mkdir(parents=True, exist_ok=True)
            (root / "tools").mkdir(parents=True, exist_ok=True)
            write_json(root / "dist/legado-free-text-sources.meta.json", {"items": []})
            (root / "tools/excluded_sites.txt").write_text("", encoding="utf-8")
            cache = root / "cache/web"
            cache.mkdir(parents=True, exist_ok=True)
            records = [
                {"candidate_id": f"web_{i}",
                 "source": sample_source(f"站{i}", f"https://web-{i}.org"),
                 "repo": f"feed-{i}.example", "source_url": f"https://feed-{i}.example/list",
                 "file": "/list", "raw_index": 0, "retrieved_at": "2026-12-25T00:00:00Z",
                 "dedup_new": True}
                for i in range(12)
            ]
            write_json(cache / "web-feeds.json", [])
            write_json(cache / "miao-feeds.json", [])
            write_json(cache / "web-records.json", records)
            write_json(cache / "miao-records.json", [])

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(web_sources, "Verifier", FakeWebVerifier):
            import contextlib, io
            base = Path(td)
            serial_root = base / "serial"
            sharded_root = base / "sharded"
            for root in (serial_root, sharded_root):
                prepare_web_root(root)
            with contextlib.redirect_stdout(io.StringIO()):
                serial = web_sources.verify_new(
                    reuse=False, base_dir=str(serial_root), cache_max_age_hours=192.0, workers=1,
                )
                sharded = web_sources.verify_new(
                    reuse=False, base_dir=str(sharded_root), cache_max_age_hours=192.0,
                    workers=16, shard_count=6,
                )
            self.assertEqual(serial["statistics"]["requests"], 12)
            self.assertEqual(sharded["statistics"]["requests"], 12)
            self.assertEqual(sharded["statistics"]["verified_this_run"], 12)
            self.assertEqual([m["candidate_id"] for _, m in serial["rows"]],
                             [m["candidate_id"] for _, m in sharded["rows"]])
            self.assertEqual(serial["rows"], sharded["rows"])
            attempts = [
                json.loads(line) for line in
                (sharded_root / "cache/web/attempts.jsonl").read_text("utf-8").splitlines()
                if line.strip()
            ]
            ids = [cid for row in attempts for cid in row]
            self.assertEqual(len(ids), 12)
            self.assertEqual(len(ids), len(set(ids)))
            self.assertEqual(sorted(ids), sorted(f"web_{i}" for i in range(12)))
            attempt_text = (sharded_root / "cache/web/attempts.jsonl").read_text("utf-8")
            self.assertNotIn("token=", attempt_text)
            self.assertNotIn("PRIVATE", attempt_text)

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(pipeline, "Verifier", FakePipelineVerifier):
            base = Path(td)
            pending = [
                {"candidate_id": f"c_{i}", "site_key": f"site-{i}.org",
                 "source": sample_source(f"候选{i}", f"https://site-{i}.org"),
                 "repo": "bench/repo", "file": "candidates.json",
                 "source_url": "https://raw.example/candidates.json", "license": "MIT"}
                for i in range(12)
            ]
            sites = {}
            for rec in pending:
                sites.setdefault(rec["site_key"], {"pending": []})["pending"].append(rec)

            def run(root, shard_count, workers):
                cfg = VerifyConfig(timeout=1, max_retries=0, host_min_interval=0.0)
                return pipeline.run_verification(
                    sorted(sites), sites, pending, str(root), cfg, workers=workers,
                    refresh=False, cache_max_age_hours=192.0, shard_count=shard_count,
                )

            serial_root = base / "serial"
            sharded_root = base / "sharded"
            serial = run(serial_root, None, 1)
            sharded = run(sharded_root, 6, 16)
            self.assertEqual(list(serial["results"]), list(sharded["results"]))
            self.assertEqual(serial["cached_reused"], 0)
            self.assertEqual(sharded["cached_reused"], 0)
            self.assertEqual(sharded["shard_count"], 6)
            for cid in serial["results"]:
                self.assertEqual(serial["results"][cid]["status"], "passed")
                self.assertEqual(sharded["results"][cid]["status"], "passed")
            cache = json.loads((sharded_root / "cache/verification/results.json").read_text("utf-8"))
            self.assertEqual(sorted(cache), sorted(f"c_{i}" for i in range(12)))
            cache_text = (sharded_root / "cache/verification/results.json").read_text("utf-8")
            self.assertNotIn("PRIVATE", cache_text)
            self.assertNotIn("token=", cache_text)

    def test_consolidated_prescreen_caches_dedupe_drop_transient_and_strip_credentials(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            attempts = root / "attempts.jsonl"
            rows = [
                {"c1": {"status": "failed", "category": "network", "reason_code": "timeout",
                        "verified_at_epoch": now}},
                {"c1": {"status": "passed", "category": "ok", "reason_code": "passed",
                        "verified_at_epoch": now, "rule_sha256": "r1",
                        "evidence": {"samples": [{"final_url": "https://x.org/c?token=SECRET"}],
                                     "text": "PRIVATE"}}},
                {"c1": {"status": "passed", "category": "ok", "reason_code": "passed",
                        "verified_at_epoch": now, "rule_sha256": "r2",
                        "evidence": {"samples": [{"final_url": "https://x.org/c?token=SECRET"}],
                                     "text": "PRIVATE"}}},
                {"c2": {"status": "failed", "category": "network", "reason_code": "host_deferred",
                        "verified_at_epoch": now}},
            ]
            attempts.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            stats = sharding.consolidate_attempt_cache(attempts, max_age_seconds=None)
            self.assertEqual(stats["deduped"], 1)
            text = attempts.read_text("utf-8")
            self.assertIn('"c1"', text)
            self.assertNotIn('"c2"', text)
            self.assertNotIn("SECRET", text)
            self.assertNotIn("PRIVATE", text)
            self.assertNotIn("token=", text)
            self.assertIn("final_url_sha256", text)

            verification = root / "results.json"
            verification.write_text(json.dumps({
                "ok1": {"status": "passed", "verified_at_epoch": now, "rule_sha256": "r",
                        "evidence": {"final_url": "https://x.org/c?token=SECRET", "text": "PRIVATE"}},
                "temp": {"status": "failed", "category": "network", "reason_code": "timeout",
                         "verified_at_epoch": now},
            }), encoding="utf-8")
            vstats = sharding.consolidate_verification_cache(verification, max_age_seconds=None)
            self.assertEqual(vstats["deduped"], 1)
            vtext = verification.read_text("utf-8")
            self.assertNotIn("SECRET", vtext)
            self.assertNotIn("PRIVATE", vtext)
            self.assertNotIn('"temp"', vtext)
            self.assertIn("final_url_sha256", vtext)


class ShardStagingResumeAndGateProofTests(unittest.TestCase):
    UPSTREAM = tf.COMMIT
    GIT = "b" * 40
    RUN_ID = "51633962742"
    RUN_ATTEMPT = "2"
    APK_SHA = "d" * 64

    def _plan_context(self):
        snapshot = tf.synthetic_snapshot()
        sha = hashlib.sha256(legado_full._json_bytes(snapshot)).hexdigest()
        plan = legado_full.build_full_plan(
            snapshot, sha, "20261224", 2, batch_mode="balanced",
        )
        context = legado_full.freeze_full_context(
            plan, sha, self.UPSTREAM, self.GIT,
            run_id=self.RUN_ID, run_attempt=self.RUN_ATTEMPT,
            collection="base", frozen_at="2026-12-25T00:00:00Z",
        )
        return snapshot, sha, plan, context

    def _batch_pair(self, plan, batch):
        batch_id = batch["batch_id"]
        summary = tf.batch_summary(plan, batch_id)
        verification = legado_full.md3_pilot.verify_samples(
            summary, legado_full.batch_plan_for(plan, batch_id),
            self.UPSTREAM, expected_samples=len(batch["samples"]),
            max_samples=legado_full.MAX_BATCH_SIZE, batch_id=batch_id,
        )
        self.assertTrue(verification["ok"], verification)
        return summary, verification

    def _write_shard_artifacts(self, root, plan, context, frozen, *,
                               tamper=None, selected_ids=None):
        context_sha = hashlib.sha256(legado_full._json_bytes(context)).hexdigest()
        plan_sha = hashlib.sha256(legado_full._json_bytes(plan)).hexdigest()
        root.mkdir(parents=True, exist_ok=True)
        for item in frozen["shards"]:
            sid = item["shard_id"]
            batches = item["batches"]
            if selected_ids is not None and sid not in selected_ids:
                continue
            shard_dir = root / sid / "pilot-output"
            batch_dir = shard_dir / "full-batches"
            batch_dir.mkdir(parents=True, exist_ok=True)
            doc = {
                "schema_version": 1, "kind": legado_full.FULL_SHARD_KIND,
                "shard_id": sid, "status": "ok", "errors": [],
                "assigned_batches": list(batches), "verified_batches": list(batches),
                "plan_sha256": plan_sha, "context_sha256": context_sha,
                "snapshot_sha256": context["snapshot_sha256"],
                "upstream_commit": self.UPSTREAM, "git_commit": self.GIT,
                "run_id": context.get("run_id", self.RUN_ID),
                "run_attempt": context.get("run_attempt", self.RUN_ATTEMPT),
                "timed_out": False, "isolation_ok": True, "apk_verified": True,
                "apk_manifest_sha256": self.APK_SHA,
            }
            batch_map = {b["batch_id"]: b for b in plan["batches"]}
            for bid in batches:
                summary, gate = self._batch_pair(plan, batch_map[bid])
                (batch_dir / f"full-batch-{bid}.json").write_text(
                    json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8", newline="\n",
                )
                (batch_dir / f"full-batch-{bid}.gate.json").write_text(
                    json.dumps(gate, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8", newline="\n",
                )
            if tamper is not None:
                tamper(sid, doc, batch_dir)
            (shard_dir / "full-shard.json").write_text(
                json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8", newline="\n",
            )

    def _frozen(self, plan):
        return {
            "schema_version": 1, "kind": "legado-full-shards",
            "plan_sha256": hashlib.sha256(legado_full._json_bytes(plan)).hexdigest(),
            "max_shards": 5,
            "shards": legado_full.build_shards(plan, 5),
        }

    def test_stage_shard_artifacts_binds_frozen_matrix_batches_gates_and_context_digest(self):
        snapshot, sha, plan, context = self._plan_context()
        frozen = self._frozen(plan)
        context_sha = hashlib.sha256(legado_full._json_bytes(context)).hexdigest()
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            root = tmp / "artifacts"
            self._write_shard_artifacts(root, plan, context, frozen)
            report = legado_full.stage_shard_artifacts(
                plan, snapshot, sha, self.UPSTREAM, context, frozen,
                root, tmp / "docs", tmp / "batches",
                expected_apk_manifest_sha256=self.APK_SHA,
                context_sha256=context_sha,
            )
            self.assertTrue(report["ok"])
            self.assertEqual(report["missing_batches"], [])
            self.assertEqual(sorted(report["staged_batches"]),
                             sorted(b["batch_id"] for b in plan["batches"]))

            def expect(code, *, tamper=None, frozen_mut=None, apk=None,
                       context_sha_arg=context_sha, root_mut=None):
                case = tmp / f"case-{abs(hash((code, str(tamper)))) % 100000}"
                art = case / "artifacts"
                self._write_shard_artifacts(art, plan, context, frozen, tamper=tamper)
                if root_mut is not None:
                    root_mut(art)
                frozen_doc = copy.deepcopy(frozen)
                if frozen_mut is not None:
                    frozen_mut(frozen_doc)
                with self.assertRaisesRegex(ValueError, code):
                    legado_full.stage_shard_artifacts(
                        plan, snapshot, sha, self.UPSTREAM, context, frozen_doc,
                        art, case / "docs", case / "batches",
                        expected_apk_manifest_sha256=apk or self.APK_SHA,
                        context_sha256=context_sha_arg,
                    )

            expect("SHARD_BATCH_GATE_MISMATCH", tamper=lambda sid, doc, b:
                   (b / f"full-batch-{doc['assigned_batches'][0]}.gate.json").write_text(
                       json.dumps(dict(json.loads(
                           (b / f"full-batch-{doc['assigned_batches'][0]}.gate.json").read_text("utf-8")
                       ), sample_total=999), ensure_ascii=False) + "\n", encoding="utf-8"))
            expect("SHARD_BATCH_PROOF_INCOMPLETE", tamper=lambda sid, doc, b:
                   (b / f"full-batch-{doc['assigned_batches'][0]}.gate.json").unlink())
            expect("SHARD_ARTIFACT_VERIFIED_MISMATCH", tamper=lambda sid, doc, b:
                   doc.__setitem__("verified_batches", []))
            expect("SHARD_ARTIFACT_OWNER_MISMATCH", tamper=lambda sid, doc, b:
                   doc.__setitem__("shard_id", "shard_99"))
            expect("SHARD_APK_MANIFEST_MISMATCH", apk="e" * 64)
            expect("SHARD_CONTEXT_SHA_MISMATCH", context_sha_arg="0" * 64)
            expect("FROZEN_SHARDS_MATRIX_MISMATCH", frozen_mut=lambda d:
                   d["shards"][0]["batches"].append("batch_999"))
            expect("SHARD_ARTIFACT_UNEXPECTED", root_mut=lambda art:
                   (art / "shard_99").mkdir())

            # Batch files cannot be duplicated across shard directories and
            # claims cannot list batches they do not own.
            def duplicate_batch(art):
                sources = sorted(art.glob("shard_*/pilot-output/full-batches/full-batch-*.json"))
                first = sources[0]
                shard_dirs = sorted(art.glob("shard_*"))
                target = shard_dirs[-1] / "pilot-output" / "full-batches"
                target.mkdir(parents=True, exist_ok=True)
                (target / first.name).write_bytes(first.read_bytes())
            expect("SHARD_ARTIFACT_UNOWNED_BATCH|SHARD_BATCH_DUPLICATE", root_mut=duplicate_batch)

    def test_sharded_resume_verifies_balanced_plan_freeze_context_and_adapts_batches(self):
        snapshot, sha, plan, context = self._plan_context()
        prior_context = legado_full.freeze_full_context(
            plan, sha, self.UPSTREAM, self.GIT,
            run_id="123", run_attempt="1", collection="base",
            frozen_at="2026-12-24T00:00:00Z",
        )
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            resume_dir = tmp / "resume-full" / "pilot-output"
            batch_dir = resume_dir / "full-batches"
            batch_dir.mkdir(parents=True)
            first = plan["batches"][0]
            summary, gate = self._batch_pair(plan, first)
            (batch_dir / f"full-batch-{first['batch_id']}.json").write_text(
                json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8", newline="\n",
            )
            (batch_dir / f"full-batch-{first['batch_id']}.gate.json").write_text(
                json.dumps(gate, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8", newline="\n",
            )
            (resume_dir / "full-plan.json").write_bytes(legado_full._json_bytes(plan))
            (resume_dir / "full-freeze-context.json").write_bytes(
                legado_full._json_bytes(prior_context)
            )
            report = legado_full.prepare_sharded_resume(
                plan, snapshot, sha, self.UPSTREAM, context,
                tmp / "resume-full", tmp / "normalized", tmp / "check",
                expected_git_commit=self.GIT,
            )
            self.assertEqual(report["resumed_batches"], [first["batch_id"]])
            self.assertEqual(report["missing_batches"],
                             [b["batch_id"] for b in plan["batches"][1:]])
            adapted = json.loads((tmp / "normalized" / "full-validation-context.json").read_text("utf-8"))
            self.assertEqual(adapted["kind"], "legado-full-context")
            self.assertEqual(adapted["git_commit"], self.GIT)
            self.assertTrue((tmp / "normalized" / "full-batches" /
                             f"full-batch-{first['batch_id']}.json").is_file())

            bad_git = tmp / "bad-git"
            shutil.copytree(tmp / "resume-full", bad_git)
            bad_context = json.loads((bad_git / "pilot-output" / "full-freeze-context.json").read_text("utf-8"))
            bad_context["git_commit"] = "c" * 40
            (bad_git / "pilot-output" / "full-freeze-context.json").write_bytes(
                legado_full._json_bytes(bad_context)
            )
            with self.assertRaisesRegex(ValueError, "RESUME_SHARD_CONTEXT_MISMATCH"):
                legado_full.prepare_sharded_resume(
                    plan, snapshot, sha, self.UPSTREAM, context,
                    bad_git, tmp / "bad-norm", tmp / "bad-check",
                    expected_git_commit=self.GIT,
                )

            other_plan = legado_full.build_full_plan(
                snapshot, sha, "20261224", 3, batch_mode="balanced",
            )
            other_ctx = legado_full.freeze_full_context(
                other_plan, sha, self.UPSTREAM, self.GIT,
                run_id="123", run_attempt="1", collection="base",
                frozen_at="2026-12-24T00:00:00Z",
            )
            bad_plan = tmp / "bad-plan"
            (bad_plan / "full-batches").mkdir(parents=True)
            (bad_plan / "full-plan.json").write_bytes(legado_full._json_bytes(other_plan))
            (bad_plan / "full-freeze-context.json").write_bytes(legado_full._json_bytes(other_ctx))
            with self.assertRaisesRegex(ValueError, "RESUME_SHARD_PLAN_MISMATCH"):
                legado_full.prepare_sharded_resume(
                    plan, snapshot, sha, self.UPSTREAM, context,
                    bad_plan, tmp / "bad-plan-norm", tmp / "bad-plan-check",
                    expected_git_commit=self.GIT,
                )

            tampered = tmp / "tampered-gate"
            shutil.copytree(tmp / "resume-full", tampered)
            gate_path = (tampered / "pilot-output" / "full-batches" /
                         f"full-batch-{first['batch_id']}.gate.json")
            gate_doc = json.loads(gate_path.read_text("utf-8"))
            gate_doc["sample_total"] = 999
            gate_path.write_bytes(legado_full._json_bytes(gate_doc))
            with self.assertRaisesRegex(ValueError, "RESUME_BATCH_GATE_MISMATCH"):
                legado_full.prepare_sharded_resume(
                    plan, snapshot, sha, self.UPSTREAM, context,
                    tampered, tmp / "tamper-norm", tmp / "tamper-check",
                    expected_git_commit=self.GIT,
                )

    def _cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", str(ROOT / "tools" / "legado_full.py"), *map(str, args)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False,
        )

    def test_freeze_context_cli_without_frozen_at_uses_utc(self):
        from datetime import datetime, timezone
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            snapshot = tf.synthetic_snapshot()
            snap_path = tmp / "snapshot.json"
            snap_path.write_bytes(legado_full._json_bytes(snapshot))
            plan_path = tmp / "full-plan.json"
            plan_proc = self._cli(
                "plan", "--snapshot", snap_path, "--seed", "20261224",
                "--batch-size", "20", "--balanced", "--output", plan_path,
            )
            self.assertEqual(plan_proc.returncode, 0, plan_proc.stderr)
            before = datetime.now(timezone.utc).timestamp()
            ctx_path = tmp / "full-freeze-context.json"
            gh_out = tmp / "github-output.txt"
            proc = self._cli(
                "freeze-context", "--plan", plan_path, "--snapshot", snap_path,
                "--upstream-commit", self.UPSTREAM, "--git-commit", self.GIT,
                "--run-id", self.RUN_ID, "--run-attempt", self.RUN_ATTEMPT,
                "--collection", "base", "--output", ctx_path,
                "--github-output", gh_out,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            context = json.loads(ctx_path.read_text("utf-8"))
            frozen_at = context["frozen_at"]
            self.assertRegex(frozen_at, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
            parsed = datetime.fromisoformat(frozen_at.replace("Z", "+00:00"))
            self.assertIsNotNone(parsed.tzinfo)
            self.assertLess(abs(parsed.timestamp() - before), 120)
            self.assertEqual(parsed.utcoffset(), timezone.utc.utcoffset(None))
            output_text = gh_out.read_text("utf-8")
            self.assertIn("plan_sha256=", output_text)
            self.assertIn("context_sha256=", output_text)

    def test_download_shards_uses_exact_frozen_ids_for_03_0205_full_and_missing_resume(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            snapshot = tf.synthetic_snapshot()
            snap_path = tmp / "snapshot.json"
            snap_path.write_bytes(legado_full._json_bytes(snapshot))
            sha = hashlib.sha256(snap_path.read_bytes()).hexdigest()
            plan_path = tmp / "full-plan.json"
            plan_proc = self._cli(
                "plan", "--snapshot", snap_path, "--seed", "20261224",
                "--batch-size", "1", "--balanced", "--output", plan_path,
            )
            self.assertEqual(plan_proc.returncode, 0, plan_proc.stderr)
            plan = json.loads(plan_path.read_text("utf-8"))

            def frozen_for(name, select=""):
                out = tmp / f"frozen-{name}.json"
                args = [
                    "shards", "--plan", plan_path, "--snapshot", snap_path,
                    "--max-shards", "5",
                ]
                if select:
                    args += ["--select", select]
                args += ["--output", out]
                proc = self._cli(*args)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                return out

            def specs_for(name, select, *, run_id=self.RUN_ID, attempt=self.RUN_ATTEMPT,
                          suffix="-daily"):
                frozen = frozen_for(name, select)
                out = tmp / f"specs-{name}.json"
                proc = self._cli(
                    "shard-downloads", "--plan", plan_path, "--snapshot", snap_path,
                    "--frozen-shards", frozen, "--run-id", run_id,
                    "--run-attempt", attempt, "--artifact-suffix=" + suffix,
                    "--output", out,
                )
                return proc, out, frozen

            # Only batch_003 is owned by shard_03; count=1 must not select shard_01.
            proc, out, frozen_03 = specs_for("only03", "batch_003")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            spec03 = json.loads(out.read_text("utf-8"))
            self.assertEqual(spec03["shard_ids"], ["shard_03"])
            self.assertEqual(
                spec03["downloads"][0]["artifact_name"],
                f"legado-full-shard-shard_03-{self.RUN_ID}-{self.RUN_ATTEMPT}-daily",
            )
            self.assertEqual(spec03["downloads"][0]["directory"], "shard_03")

            # shard_02 + shard_05 has count=2 but must download shard_02/shard_05.
            proc, out, _frozen_0205 = specs_for("0205", "batch_002,batch_005")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            spec0205 = json.loads(out.read_text("utf-8"))
            self.assertEqual(spec0205["shard_ids"], ["shard_02", "shard_05"])
            self.assertEqual(
                [item["artifact_name"] for item in spec0205["downloads"]],
                [
                    f"legado-full-shard-shard_02-{self.RUN_ID}-{self.RUN_ATTEMPT}-daily",
                    f"legado-full-shard-shard_05-{self.RUN_ID}-{self.RUN_ATTEMPT}-daily",
                ],
            )

            proc, out, frozen_full = specs_for("full", "")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            spec_full = json.loads(out.read_text("utf-8"))
            self.assertEqual(
                spec_full["shard_ids"],
                ["shard_01", "shard_02", "shard_03", "shard_04", "shard_05"],
            )

            # Missing-only resume: four verified batches leave batch_003 and
            # batch_005 missing; shard matrix selects only shard_03/shard_05.
            prior = tmp / "prior"
            prior_batches = prior / "full-batches"
            prior_batches.mkdir(parents=True)
            (prior / "full-plan.json").write_bytes(legado_full._json_bytes(plan))
            prior_context = legado_full.freeze_full_context(
                plan, sha, self.UPSTREAM, self.GIT,
                run_id="123", run_attempt="1", collection="base",
                frozen_at="2026-12-24T00:00:00Z",
            )
            (prior / "full-freeze-context.json").write_bytes(
                legado_full._json_bytes(prior_context)
            )
            batch_map = {batch["batch_id"]: batch for batch in plan["batches"]}
            missing_expected = ["batch_003", "batch_005"]
            for bid, batch in batch_map.items():
                if bid in missing_expected:
                    continue
                summary, gate = self._batch_pair(plan, batch)
                (prior_batches / f"full-batch-{bid}.json").write_text(
                    json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8", newline="\n",
                )
                (prior_batches / f"full-batch-{bid}.gate.json").write_text(
                    json.dumps(gate, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8", newline="\n",
                )
            current_context = legado_full.freeze_full_context(
                plan, sha, self.UPSTREAM, self.GIT,
                run_id=self.RUN_ID, run_attempt=self.RUN_ATTEMPT,
                collection="base", frozen_at="2026-12-25T00:00:00Z",
            )
            resume_report = legado_full.prepare_sharded_resume(
                plan, snapshot, sha, self.UPSTREAM, current_context,
                prior, tmp / "resume-norm", tmp / "resume-check",
                expected_git_commit=self.GIT,
            )
            self.assertEqual(resume_report["missing_batches"], missing_expected)
            proc, out, _frozen_missing = specs_for(
                "missing", ",".join(resume_report["missing_batches"])
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            spec_missing = json.loads(out.read_text("utf-8"))
            self.assertEqual(spec_missing["shard_ids"], ["shard_03", "shard_05"])

            # Missing-only shard artifacts carry missing batches; prior verified
            # batches are staged from the resume directory without overwrite so
            # aggregation still sees every plan batch exactly once.
            frozen_missing_doc = json.loads(_frozen_missing.read_text("utf-8"))
            art_root = tmp / "shard-artifacts-missing"
            self._write_shard_artifacts(
                art_root, plan, current_context, frozen_missing_doc,
                selected_ids={"shard_03", "shard_05"},
            )
            ctx_sha = hashlib.sha256(legado_full._json_bytes(current_context)).hexdigest()
            stage_report = legado_full.stage_shard_artifacts(
                plan, snapshot, sha, self.UPSTREAM, current_context,
                frozen_missing_doc, art_root, tmp / "resume-docs",
                tmp / "resume-staged-batches",
                expected_apk_manifest_sha256=self.APK_SHA,
                context_sha256=ctx_sha,
                resume_batch_dir=prior / "full-batches",
            )
            self.assertEqual(stage_report["staged_shards"], ["shard_03", "shard_05"])
            self.assertEqual(
                sorted(stage_report["staged_resume_batches"]),
                sorted(["batch_001", "batch_002", "batch_004", "batch_006"]),
            )
            self.assertEqual(
                sorted(stage_report["staged_batches"]),
                sorted(batch["batch_id"] for batch in plan["batches"]),
            )
            docs = [
                json.loads(path.read_text("utf-8"))
                for path in sorted((tmp / "resume-docs").glob("full-shard-*.json"))
            ]
            full_doc, full_gate = legado_full.aggregate_full_results(
                plan, snapshot, sha, self.UPSTREAM,
                legado_full._load_batch_summaries(plan, tmp / "resume-staged-batches"),
                shard_documents=docs, context=current_context,
                expected_shards=legado_full._expected_frozen_shards(plan, frozen_missing_doc),
                expected_apk_manifest_sha256=self.APK_SHA,
                context_sha256=ctx_sha,
            )
            self.assertTrue(full_gate["ok"], full_gate)
            self.assertIsNotNone(full_doc)
            empty_resume_dir = tmp / "empty-resume-batches"
            empty_resume_dir.mkdir()
            with self.assertRaisesRegex(ValueError, "SHARD_RESUME_BATCH_MISSING"):
                legado_full.stage_shard_artifacts(
                    plan, snapshot, sha, self.UPSTREAM, current_context,
                    frozen_missing_doc, art_root, tmp / "bad-resume-docs",
                    tmp / "bad-resume-staged",
                    expected_apk_manifest_sha256=self.APK_SHA,
                    context_sha256=ctx_sha,
                    resume_batch_dir=empty_resume_dir,
                )

            # Positive download via injected command runner records exact names.
            calls = []
            download_root = tmp / "downloads"

            def fake_runner(command, **kwargs):
                calls.append(command)
                target = Path(command[command.index("--dir") + 1])
                target.mkdir(parents=True, exist_ok=True)
                (target / "full-shard.json").write_text("{}\n", encoding="utf-8")
                return subprocess.CompletedProcess(command, 0, "", "")

            download_report = legado_full.download_shard_artifacts(
                plan, snapshot, sha, self.UPSTREAM,
                json.loads(frozen_03.read_text("utf-8")),
                run_id=self.RUN_ID, run_attempt=self.RUN_ATTEMPT,
                artifact_suffix="-daily", repository="RookieRoll/legado-free-sources",
                destination=download_root, command_runner=fake_runner,
            )
            self.assertEqual(download_report["downloaded"], ["shard_03"])
            self.assertEqual(len(calls), 1)
            self.assertEqual(
                calls[0][:6],
                [
                    "gh", "run", "download", self.RUN_ID,
                    "--repo", "RookieRoll/legado-free-sources",
                ],
            )
            self.assertEqual(calls[0][6], "--name")
            self.assertEqual(
                calls[0][7],
                f"legado-full-shard-shard_03-{self.RUN_ID}-{self.RUN_ATTEMPT}-daily",
            )
            self.assertEqual(calls[0][8], "--dir")
            staging_dir = Path(calls[0][9])
            self.assertEqual(staging_dir.parent, download_root.parent)
            self.assertNotEqual(staging_dir, download_root / "shard_03")
            self.assertFalse(staging_dir.exists())
            self.assertTrue((download_root / "shard_03" / "full-shard.json").is_file())

            # Negative: failed command, empty artifact, invalid suffix/run id and
            # tampered frozen matrix are all rejected (never silent full run).
            def failing_runner(command, **kwargs):
                return subprocess.CompletedProcess(command, 1, "", "")

            # Failed or empty artifact downloads are recorded per shard, the
            # rest are collected, and partial files are removed before staging.
            failing_report = legado_full.download_shard_artifacts(
                plan, snapshot, sha, self.UPSTREAM,
                json.loads(frozen_03.read_text("utf-8")),
                run_id=self.RUN_ID, run_attempt=self.RUN_ATTEMPT,
                artifact_suffix="-daily", repository="RookieRoll/legado-free-sources",
                destination=tmp / "downloads-fail", command_runner=failing_runner,
            )
            self.assertFalse(failing_report["ok"])
            self.assertEqual(failing_report["downloaded"], [])
            self.assertEqual(failing_report["failed_shards"], ["shard_03"])
            self.assertEqual(
                failing_report["failures"],
                [{"shard_id": "shard_03", "error": "SHARD_DOWNLOAD_FAILED"}],
            )
            self.assertFalse((tmp / "downloads-fail" / "shard_03").exists())

            def empty_runner(command, **kwargs):
                Path(command[command.index("--dir") + 1]).mkdir(parents=True, exist_ok=True)
                return subprocess.CompletedProcess(command, 0, "", "")

            empty_report = legado_full.download_shard_artifacts(
                plan, snapshot, sha, self.UPSTREAM,
                json.loads(frozen_03.read_text("utf-8")),
                run_id=self.RUN_ID, run_attempt=self.RUN_ATTEMPT,
                artifact_suffix="-daily", repository="RookieRoll/legado-free-sources",
                destination=tmp / "downloads-empty", command_runner=empty_runner,
            )
            self.assertFalse(empty_report["ok"])
            self.assertEqual(
                empty_report["failures"],
                [{"shard_id": "shard_03", "error": "SHARD_DOWNLOAD_EMPTY_ARTIFACT"}],
            )
            self.assertFalse((tmp / "downloads-empty" / "shard_03").exists())
            for bad_name, bad_kwargs in (
                ("bad-run", {"run_id": "0", "attempt": self.RUN_ATTEMPT, "suffix": "-daily"}),
                ("bad-attempt", {"run_id": self.RUN_ID, "attempt": "0", "suffix": "-daily"}),
                ("bad-suffix", {"run_id": self.RUN_ID, "attempt": self.RUN_ATTEMPT, "suffix": "-weekly"}),
            ):
                proc, _out, _frozen = specs_for(
                    bad_name, "batch_003", run_id=bad_kwargs["run_id"],
                    attempt=bad_kwargs["attempt"], suffix=bad_kwargs["suffix"],
                )
                self.assertNotEqual(proc.returncode, 0, bad_name)
            tampered_frozen = json.loads(frozen_full.read_text("utf-8"))
            tampered_frozen["shards"] = tampered_frozen["shards"][:-1]
            tampered_path = tmp / "frozen-tampered.json"
            tampered_path.write_bytes(legado_full._json_bytes(tampered_frozen))
            proc = self._cli(
                "shard-downloads", "--plan", plan_path, "--snapshot", snap_path,
                "--frozen-shards", tampered_path, "--run-id", self.RUN_ID,
                "--run-attempt", self.RUN_ATTEMPT, "--artifact-suffix=-daily",
                "--output", tmp / "tampered-specs.json",
            )
            self.assertNotEqual(proc.returncode, 0)

    def test_legacy_fixed_plan_resume_adopts_compatible_and_rejects_mismatch(self):
        snapshot = tf.synthetic_snapshot()
        sha = hashlib.sha256(legado_full._json_bytes(snapshot)).hexdigest()
        fixed = legado_full.build_full_plan(snapshot, sha, "20261224", 2)
        self.assertNotIn("batch_mode", fixed)
        current_context = legado_full.freeze_full_context(
            fixed, sha, self.UPSTREAM, self.GIT,
            run_id=self.RUN_ID, run_attempt=self.RUN_ATTEMPT,
            collection="base", frozen_at="2026-12-25T00:00:00Z",
        )
        legacy_context = {
            "schema_version": 1, "kind": "legado-full-context",
            "git_commit": self.GIT, "upstream_commit": self.UPSTREAM,
            "snapshot_sha256": sha, "seed": fixed["seed"],
            "batch_size": fixed["batch_size"],
            "batch_ids": [batch["batch_id"] for batch in fixed["batches"]],
        }
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            snap_path = tmp / "snapshot.json"
            snap_path.write_bytes(legado_full._json_bytes(snapshot))
            prior = tmp / "prior"
            batch_dir = prior / "full-batches"
            batch_dir.mkdir(parents=True)
            (prior / "full-plan.json").write_bytes(legado_full._json_bytes(fixed))
            (prior / "full-validation-context.json").write_bytes(
                legado_full._json_bytes(legacy_context)
            )
            first = fixed["batches"][0]
            summary, gate = self._batch_pair(fixed, first)
            (batch_dir / f"full-batch-{first['batch_id']}.json").write_text(
                json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8", newline="\n",
            )
            (batch_dir / f"full-batch-{first['batch_id']}.gate.json").write_text(
                json.dumps(gate, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8", newline="\n",
            )
            ctx_path = tmp / "current-context.json"
            ctx_path.write_bytes(legado_full._json_bytes(current_context))
            adopted_path = tmp / "adopted-plan.json"
            proc = self._cli(
                "adopt-legacy-plan", "--snapshot", snap_path,
                "--upstream-commit", self.UPSTREAM, "--resume-dir", prior,
                "--expected-git-commit", self.GIT, "--output", adopted_path,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(adopted_path.read_text("utf-8")), fixed)
            out_gh = tmp / "resume-gh.txt"
            proc = self._cli(
                "prepare-shard-resume", "--plan", adopted_path,
                "--snapshot", snap_path, "--upstream-commit", self.UPSTREAM,
                "--context", ctx_path, "--resume-dir", prior,
                "--normalized-dir", tmp / "norm", "--check-batch-dir", tmp / "check",
                "--expected-git-commit", self.GIT,
                "--output", tmp / "resume-report.json", "--github-output", out_gh,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads((tmp / "resume-report.json").read_text("utf-8"))
            self.assertEqual(report["plan_mode"], "fixed")
            self.assertEqual(report["prior_context_kind"], "legacy")
            self.assertEqual(report["resumed_batches"], [first["batch_id"]])
            self.assertEqual(
                report["missing_batches"],
                [batch["batch_id"] for batch in fixed["batches"][1:]],
            )
            self.assertFalse(report["complete"])
            self.assertIn("missing_batches=", out_gh.read_text("utf-8"))
            adapted = json.loads((tmp / "norm" / "full-validation-context.json").read_text("utf-8"))
            self.assertEqual(adapted["kind"], "legado-full-context")

            # Tampered legacy context and mismatched fixed plan are rejected.
            bad_context = copy.deepcopy(legacy_context)
            bad_context["batch_ids"] = ["batch_999"]
            bad = tmp / "bad-context"
            shutil.copytree(prior, bad)
            (bad / "full-validation-context.json").write_bytes(
                legado_full._json_bytes(bad_context)
            )
            with self.assertRaisesRegex(ValueError, "RESUME_SHARD_CONTEXT_MISMATCH"):
                legado_full.adopt_legacy_fixed_resume_plan(
                    snapshot, sha, self.UPSTREAM, bad, self.GIT, tmp / "bad-plan.json"
                )
            other_fixed = legado_full.build_full_plan(snapshot, sha, "20261224", 3)
            other_prior = tmp / "other-fixed"
            shutil.copytree(prior, other_prior)
            (other_prior / "full-plan.json").write_bytes(
                legado_full._json_bytes(other_fixed)
            )
            other_ctx = legado_full.freeze_full_context(
                other_fixed, sha, self.UPSTREAM, self.GIT,
                run_id=self.RUN_ID, run_attempt=self.RUN_ATTEMPT,
                collection="base", frozen_at="2026-12-25T00:00:00Z",
            )
            with self.assertRaisesRegex(ValueError, "RESUME_SHARD_PLAN_MISMATCH"):
                legado_full.prepare_sharded_resume(
                    fixed, snapshot, sha, self.UPSTREAM, current_context,
                    other_prior, tmp / "other-norm", tmp / "other-check",
                    expected_git_commit=self.GIT,
                )

            # Balanced plan cannot use legacy context-only resume; missing-all
            # artifacts are rejected instead of silently running everything.
            balanced = legado_full.build_full_plan(
                snapshot, sha, "20261224", 2, batch_mode="balanced",
            )
            bal_prior = tmp / "balanced-legacy"
            (bal_prior / "full-batches").mkdir(parents=True)
            (bal_prior / "full-plan.json").write_bytes(legado_full._json_bytes(balanced))
            bal_context = copy.deepcopy(legacy_context)
            bal_context["batch_ids"] = [batch["batch_id"] for batch in balanced["batches"]]
            (bal_prior / "full-validation-context.json").write_bytes(
                legado_full._json_bytes(bal_context)
            )
            bal_current = legado_full.freeze_full_context(
                balanced, sha, self.UPSTREAM, self.GIT,
                run_id=self.RUN_ID, run_attempt=self.RUN_ATTEMPT,
                collection="base", frozen_at="2026-12-25T00:00:00Z",
            )
            with self.assertRaisesRegex(ValueError, "RESUME_SHARD_LEGACY_PLAN_NOT_FIXED"):
                legado_full.adopt_legacy_fixed_resume_plan(
                    snapshot, sha, self.UPSTREAM, bal_prior, self.GIT, tmp / "nope.json"
                )
            with self.assertRaisesRegex(ValueError, "RESUME_SHARD_LEGACY_PLAN_NOT_FIXED"):
                legado_full.prepare_sharded_resume(
                    balanced, snapshot, sha, self.UPSTREAM, bal_current,
                    bal_prior, tmp / "bal-norm", tmp / "bal-check",
                    expected_git_commit=self.GIT,
                )
            # A fresh balanced current plan also adopts a compatible fixed prior
            # through the legacy path; wrong plan/context still fails closed.
            adopted_report = legado_full.prepare_sharded_resume(
                balanced, snapshot, sha, self.UPSTREAM, bal_current,
                prior, tmp / "balanced-to-fixed-norm", tmp / "balanced-to-fixed-check",
                expected_git_commit=self.GIT,
            )
            self.assertEqual(adopted_report["plan_mode"], "fixed")
            self.assertEqual(adopted_report["resumed_batches"], [first["batch_id"]])
            self.assertFalse(adopted_report["complete"])
            empty_batches = tmp / "empty-batches"
            shutil.copytree(prior, empty_batches)
            for child in (empty_batches / "full-batches").iterdir():
                child.unlink()
            with self.assertRaisesRegex(ValueError, "RESUME_SHARD_BATCHES_MISSING"):
                legado_full.prepare_sharded_resume(
                    fixed, snapshot, sha, self.UPSTREAM, current_context,
                    empty_batches, tmp / "empty-norm", tmp / "empty-check",
                    expected_git_commit=self.GIT,
                )

    def test_fixed_plan_with_freeze_first_resume_then_second_resume_only_missing_batches(self):
        snapshot = tf.synthetic_snapshot()
        sha = hashlib.sha256(legado_full._json_bytes(snapshot)).hexdigest()
        fixed = legado_full.build_full_plan(snapshot, sha, "20261224", 2)
        self.assertNotIn("batch_mode", fixed)
        legacy_context = {
            "schema_version": 1, "kind": "legado-full-context",
            "git_commit": self.GIT, "upstream_commit": self.UPSTREAM,
            "snapshot_sha256": sha, "seed": fixed["seed"],
            "batch_size": fixed["batch_size"],
            "batch_ids": [batch["batch_id"] for batch in fixed["batches"]],
        }
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            snap_path = tmp / "snapshot.json"
            snap_path.write_bytes(legado_full._json_bytes(snapshot))
            prior = tmp / "old-fixed-prior"
            (prior / "full-batches").mkdir(parents=True)
            (prior / "full-plan.json").write_bytes(legado_full._json_bytes(fixed))
            (prior / "full-validation-context.json").write_bytes(
                legado_full._json_bytes(legacy_context)
            )
            first, second = fixed["batches"][:2]
            summary, gate = self._batch_pair(fixed, first)
            (prior / "full-batches" / f"full-batch-{first['batch_id']}.json").write_bytes(
                legado_full._json_bytes(summary)
            )
            (prior / "full-batches" / f"full-batch-{first['batch_id']}.gate.json").write_bytes(
                legado_full._json_bytes(gate)
            )
            # First resume uses the old legacy context and writes a fixed
            # freeze context after adopting the same original fixed plan.
            proc = self._cli("resume-plan-mode", "--resume-dir", prior)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "fixed")
            plan1 = tmp / "plan1.json"
            proc = self._cli(
                "adopt-legacy-plan", "--snapshot", snap_path,
                "--upstream-commit", self.UPSTREAM, "--resume-dir", prior,
                "--expected-git-commit", self.GIT, "--output", plan1,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(plan1.read_text("utf-8")), fixed)
            proc = self._cli(
                "verify-plan", "--plan", plan1, "--snapshot", snap_path,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            freeze1 = tmp / "freeze1.json"
            proc = self._cli(
                "freeze-context", "--plan", plan1, "--snapshot", snap_path,
                "--upstream-commit", self.UPSTREAM, "--git-commit", self.GIT,
                "--run-id", self.RUN_ID, "--run-attempt", "2",
                "--collection", "base", "--output", freeze1,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            first_freeze = json.loads(freeze1.read_text("utf-8"))
            self.assertEqual(first_freeze["batch_mode"], "fixed")
            # Artifact after the first resume was interrupted: it contains the
            # fixed plan, the new freeze context and two completed batches.
            artifact = tmp / "artifact-after-first-resume"
            (artifact / "full-batches").mkdir(parents=True)
            (artifact / "full-plan.json").write_bytes(plan1.read_bytes())
            (artifact / "full-freeze-context.json").write_bytes(freeze1.read_bytes())
            (artifact / "full-validation-context.json").write_bytes(
                legado_full._json_bytes(legacy_context)
            )
            shutil.copyfile(
                prior / "full-batches" / f"full-batch-{first['batch_id']}.json",
                artifact / "full-batches" / f"full-batch-{first['batch_id']}.json",
            )
            shutil.copyfile(
                prior / "full-batches" / f"full-batch-{first['batch_id']}.gate.json",
                artifact / "full-batches" / f"full-batch-{first['batch_id']}.gate.json",
            )
            summary2, gate2 = self._batch_pair(fixed, second)
            (artifact / "full-batches" / f"full-batch-{second['batch_id']}.json").write_bytes(
                legado_full._json_bytes(summary2)
            )
            (artifact / "full-batches" / f"full-batch-{second['batch_id']}.gate.json").write_bytes(
                legado_full._json_bytes(gate2)
            )
            # Second resume must route by the prior plan's actual batch_mode,
            # not by the presence of the fixed freeze context.
            proc = self._cli("resume-plan-mode", "--resume-dir", artifact)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "fixed")
            plan2 = tmp / "plan2.json"
            proc = self._cli(
                "adopt-legacy-plan", "--snapshot", snap_path,
                "--upstream-commit", self.UPSTREAM, "--resume-dir", artifact,
                "--expected-git-commit", self.GIT, "--output", plan2,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(plan2.read_text("utf-8")), fixed)
            freeze2 = tmp / "freeze2.json"
            proc = self._cli(
                "freeze-context", "--plan", plan2, "--snapshot", snap_path,
                "--upstream-commit", self.UPSTREAM, "--git-commit", self.GIT,
                "--run-id", self.RUN_ID, "--run-attempt", "3",
                "--collection", "base", "--output", freeze2,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            gh_out = tmp / "resume-gh.txt"
            proc = self._cli(
                "prepare-shard-resume", "--plan", plan2, "--snapshot", snap_path,
                "--upstream-commit", self.UPSTREAM, "--context", freeze2,
                "--resume-dir", artifact,
                "--normalized-dir", tmp / "norm", "--check-batch-dir", tmp / "check",
                "--expected-git-commit", self.GIT,
                "--output", tmp / "resume-report.json", "--github-output", gh_out,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads((tmp / "resume-report.json").read_text("utf-8"))
            self.assertEqual(report["plan_mode"], "fixed")
            self.assertEqual(report["prior_context_kind"], "freeze")
            self.assertEqual(report["resumed_batches"], [first["batch_id"], second["batch_id"]])
            expected_missing = [b["batch_id"] for b in fixed["batches"][2:]]
            self.assertEqual(report["missing_batches"], expected_missing)
            self.assertFalse(report["complete"])
            shards_path = tmp / "shards.json"
            proc = self._cli(
                "shards", "--plan", plan2, "--snapshot", snap_path,
                "--max-shards", "5", "--select", ",".join(expected_missing),
                "--output", shards_path,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            shards = json.loads(shards_path.read_text("utf-8"))["shards"]
            selected = [bid for shard in shards for bid in shard["batches"]]
            self.assertEqual(selected, expected_missing)

    def test_balanced_plan_with_freeze_resume_routes_balanced_and_only_missing_batches(self):
        snapshot = tf.synthetic_snapshot()
        sha = hashlib.sha256(legado_full._json_bytes(snapshot)).hexdigest()
        balanced = legado_full.build_full_plan(
            snapshot, sha, "20261224", 2, batch_mode="balanced",
        )
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            snap_path = tmp / "snapshot.json"
            snap_path.write_bytes(legado_full._json_bytes(snapshot))
            prior = tmp / "balanced-prior"
            (prior / "full-batches").mkdir(parents=True)
            (prior / "full-plan.json").write_bytes(legado_full._json_bytes(balanced))
            freeze1 = tmp / "balanced-freeze1.json"
            proc = self._cli(
                "freeze-context", "--plan", prior / "full-plan.json",
                "--snapshot", snap_path, "--upstream-commit", self.UPSTREAM,
                "--git-commit", self.GIT, "--run-id", self.RUN_ID,
                "--run-attempt", "1", "--collection", "base", "--output", freeze1,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            (prior / "full-freeze-context.json").write_bytes(freeze1.read_bytes())
            first = balanced["batches"][0]
            summary, gate = self._batch_pair(balanced, first)
            (prior / "full-batches" / f"full-batch-{first['batch_id']}.json").write_bytes(
                legado_full._json_bytes(summary)
            )
            (prior / "full-batches" / f"full-batch-{first['batch_id']}.gate.json").write_bytes(
                legado_full._json_bytes(gate)
            )
            proc = self._cli("resume-plan-mode", "--resume-dir", prior)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "balanced")
            with self.assertRaisesRegex(ValueError, "RESUME_SHARD_LEGACY_PLAN_NOT_FIXED"):
                legado_full.adopt_legacy_fixed_resume_plan(
                    snapshot, sha, self.UPSTREAM, prior, self.GIT, tmp / "unused.json"
                )
            current_plan = tmp / "balanced-current-plan.json"
            proc = self._cli(
                "plan", "--snapshot", snap_path, "--seed", "20261224",
                "--batch-size", "2", "--balanced", "--output", current_plan,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            freeze2 = tmp / "balanced-freeze2.json"
            proc = self._cli(
                "freeze-context", "--plan", current_plan, "--snapshot", snap_path,
                "--upstream-commit", self.UPSTREAM, "--git-commit", self.GIT,
                "--run-id", self.RUN_ID, "--run-attempt", "2",
                "--collection", "base", "--output", freeze2,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            proc = self._cli(
                "prepare-shard-resume", "--plan", current_plan, "--snapshot", snap_path,
                "--upstream-commit", self.UPSTREAM, "--context", freeze2,
                "--resume-dir", prior,
                "--normalized-dir", tmp / "norm", "--check-batch-dir", tmp / "check",
                "--expected-git-commit", self.GIT, "--output", tmp / "report.json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads((tmp / "report.json").read_text("utf-8"))
            self.assertEqual(report["plan_mode"], "balanced")
            self.assertEqual(report["prior_context_kind"], "freeze")
            self.assertEqual(report["resumed_batches"], [first["batch_id"]])
            self.assertEqual(
                report["missing_batches"],
                [b["batch_id"] for b in balanced["batches"][1:]],
            )

    def test_fixed_freeze_context_tampering_is_rejected(self):
        snapshot = tf.synthetic_snapshot()
        sha = hashlib.sha256(legado_full._json_bytes(snapshot)).hexdigest()
        fixed = legado_full.build_full_plan(snapshot, sha, "20261224", 2)
        context = legado_full.freeze_full_context(
            fixed, sha, self.UPSTREAM, self.GIT,
            run_id=self.RUN_ID, run_attempt=self.RUN_ATTEMPT,
            collection="base", frozen_at="2026-12-25T00:00:00Z",
        )
        explicit = copy.deepcopy(fixed)
        explicit["batch_mode"] = "fixed"
        legado_full.verify_plan_against_snapshot(explicit, snapshot, sha)
        explicit_context = legado_full.freeze_full_context(
            explicit, sha, self.UPSTREAM, self.GIT,
            run_id=self.RUN_ID, run_attempt=self.RUN_ATTEMPT,
            collection="base", frozen_at="2026-12-25T00:00:00Z",
        )
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            base = tmp / "base"
            base.mkdir()
            (base / "full-plan.json").write_bytes(legado_full._json_bytes(fixed))
            (base / "full-freeze-context.json").write_bytes(legado_full._json_bytes(context))
            # Explicit batch_mode=fixed is accepted only with a matching freeze context.
            exp = tmp / "explicit"
            exp.mkdir()
            (exp / "full-plan.json").write_bytes(legado_full._json_bytes(explicit))
            (exp / "full-freeze-context.json").write_bytes(
                legado_full._json_bytes(explicit_context)
            )
            self.assertEqual(legado_full.resume_plan_mode(exp), "fixed")
            adopted = legado_full.adopt_legacy_fixed_resume_plan(
                snapshot, sha, self.UPSTREAM, exp, self.GIT, tmp / "explicit-plan.json"
            )
            self.assertEqual(adopted["batch_mode"], "fixed")
            mutations = [
                ("plan_sha256", "0" * 64, "FREEZE_CONTEXT_PLAN_MISMATCH"),
                ("snapshot_sha256", "0" * 64, "FREEZE_CONTEXT_SNAPSHOT_MISMATCH"),
                ("upstream_commit", "c" * 40, "FREEZE_CONTEXT_UPSTREAM_MISMATCH"),
                ("git_commit", "c" * 40, "RESUME_SHARD_CONTEXT_MISMATCH: git_commit"),
                ("batch_ids", ["batch_999"], "FREEZE_CONTEXT_BATCH_IDS_MISMATCH"),
                ("seed", "999", "FREEZE_CONTEXT_PLAN_PARAMS_MISMATCH"),
                ("batch_size", 3, "FREEZE_CONTEXT_PLAN_PARAMS_MISMATCH"),
                ("batch_mode", "balanced", "RESUME_SHARD_CONTEXT_MISMATCH: batch_mode"),
                ("collection", "candidates", "RESUME_SHARD_CONTEXT_MISMATCH: collection"),
            ]
            for index, (key, value, error) in enumerate(mutations):
                case = tmp / f"tamper-{index}"
                shutil.copytree(base, case)
                bad = json.loads((case / "full-freeze-context.json").read_text("utf-8"))
                bad[key] = value
                (case / "full-freeze-context.json").write_bytes(legado_full._json_bytes(bad))
                with self.assertRaisesRegex(ValueError, error):
                    legado_full.adopt_legacy_fixed_resume_plan(
                        snapshot, sha, self.UPSTREAM, case, self.GIT, tmp / f"bad-{index}.json"
                    )

    def test_middle_shard_download_failure_collects_other_batches_then_resume_only_missing(self):
        snapshot = tf.synthetic_snapshot()
        sha = hashlib.sha256(legado_full._json_bytes(snapshot)).hexdigest()
        plan = legado_full.build_full_plan(
            snapshot, sha, "20261224", 1, batch_mode="balanced",
        )
        batch_ids = [batch["batch_id"] for batch in plan["batches"]]
        self.assertEqual(len(batch_ids), 6)
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            snap_path = tmp / "snapshot.json"
            snap_path.write_bytes(legado_full._json_bytes(snapshot))
            plan_path = tmp / "full-plan.json"
            plan_path.write_bytes(legado_full._json_bytes(plan))

            def freeze(run_attempt, out):
                proc = self._cli(
                    "freeze-context", "--plan", plan_path, "--snapshot", snap_path,
                    "--upstream-commit", self.UPSTREAM, "--git-commit", self.GIT,
                    "--run-id", self.RUN_ID, "--run-attempt", run_attempt,
                    "--collection", "base", "--output", out,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                return json.loads(out.read_text("utf-8"))

            # Prior interrupted run has batch_001 verified.
            prior = tmp / "prior-run1"
            (prior / "full-batches").mkdir(parents=True)
            (prior / "full-plan.json").write_bytes(plan_path.read_bytes())
            prior_context = freeze("1", tmp / "context1.json")
            (prior / "full-freeze-context.json").write_bytes(
                legado_full._json_bytes(prior_context)
            )
            first_batch = plan["batches"][0]
            summary, gate = self._batch_pair(plan, first_batch)
            (prior / "full-batches" / f"full-batch-{first_batch['batch_id']}.json").write_bytes(
                legado_full._json_bytes(summary)
            )
            (prior / "full-batches" / f"full-batch-{first_batch['batch_id']}.gate.json").write_bytes(
                legado_full._json_bytes(gate)
            )

            # Resume run 2: missing batches span all five shards.
            run2_context_path = tmp / "context2.json"
            run2_context = freeze("2", run2_context_path)
            self.assertEqual(run2_context["run_attempt"], "2")
            run2_norm = tmp / "run2-normalized"
            proc = self._cli(
                "prepare-shard-resume", "--plan", plan_path, "--snapshot", snap_path,
                "--upstream-commit", self.UPSTREAM, "--context", run2_context_path,
                "--resume-dir", prior, "--normalized-dir", run2_norm,
                "--check-batch-dir", tmp / "run2-check",
                "--expected-git-commit", self.GIT,
                "--output", tmp / "run2-resume.json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            run2_resume = json.loads((tmp / "run2-resume.json").read_text("utf-8"))
            self.assertEqual(run2_resume["resumed_batches"], [batch_ids[0]])
            self.assertEqual(run2_resume["missing_batches"], batch_ids[1:])
            frozen2 = tmp / "frozen2.json"
            proc = self._cli(
                "shards", "--plan", plan_path, "--snapshot", snap_path,
                "--max-shards", "5", "--select", ",".join(batch_ids[1:]),
                "--output", frozen2,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            frozen2_doc = json.loads(frozen2.read_text("utf-8"))
            self.assertIn("shard_03", [s["shard_id"] for s in frozen2_doc["shards"]])

            # Fixture remote artifacts for run 2; shard_03 download fails in
            # the middle after writing complete same-owner files, and cleanup
            # refuses removal. The failed shard must still never enter the
            # formal artifact directory and must never be verified/staged.
            remote2 = tmp / "remote2"
            self._write_shard_artifacts(remote2, plan, run2_context, frozen2_doc)
            run2_downloads = tmp / "run2-downloads"

            def partial_fail_runner(command, **kwargs):
                name = command[command.index("--name") + 1]
                shard_id = name[len("legado-full-shard-"):].split(f"-{self.RUN_ID}-", 1)[0]
                target = Path(command[command.index("--dir") + 1])
                if shard_id == "shard_03":
                    shutil.copytree(
                        remote2 / "shard_03", target, dirs_exist_ok=True,
                    )
                    return subprocess.CompletedProcess(command, 1, "", "")
                shutil.copytree(remote2 / shard_id, target, dirs_exist_ok=True)
                return subprocess.CompletedProcess(command, 0, "", "")

            original_rmtree = shutil.rmtree
            staging_prefix = f".{run2_downloads.name}-shard_03-"

            def refuse_staging_cleanup(path, *args, **kwargs):
                if Path(path).name.startswith(staging_prefix):
                    return
                return original_rmtree(path, *args, **kwargs)

            with mock.patch.object(shutil, "rmtree", refuse_staging_cleanup):
                download_report = legado_full.download_shard_artifacts(
                    plan, snapshot, sha, self.UPSTREAM, frozen2_doc,
                    run_id=self.RUN_ID, run_attempt=self.RUN_ATTEMPT,
                    artifact_suffix="-daily", repository="RookieRoll/legado-free-sources",
                    destination=run2_downloads, command_runner=partial_fail_runner,
                )
            self.assertFalse(download_report["ok"])
            self.assertEqual(download_report["failed_shards"], ["shard_03"])
            self.assertEqual(
                sorted(download_report["downloaded"]),
                ["shard_01", "shard_02", "shard_04", "shard_05"],
            )
            self.assertFalse((run2_downloads / "shard_03").exists())
            leftover_staging = sorted(tmp.glob(staging_prefix + "*"))
            self.assertEqual(len(leftover_staging), 1)
            self.assertTrue(any(leftover_staging[0].rglob("full-shard.json")))

            # Real aggregate-job stage/verify/aggregate commands on the partial
            # download: old resume batch and four complete new shard batches are
            # preserved, while missing batch_003 forces gate failure.
            run2_out = tmp / "run2-pilot-output"
            (run2_out / "resume-batches").mkdir(parents=True)
            shutil.copytree(run2_norm / "full-batches", run2_out / "resume-batches" / "full-batches")
            (run2_out / "full-plan.json").write_bytes(plan_path.read_bytes())
            (run2_out / "full-freeze-context.json").write_bytes(run2_context_path.read_bytes())
            (run2_out / "full-shards.json").write_bytes(frozen2.read_bytes())
            (run2_out / "full-validation-context.json").write_bytes(
                (run2_norm / "full-validation-context.json").read_bytes()
            )
            proc = self._cli(
                "stage-shards", "--plan", run2_out / "full-plan.json",
                "--snapshot", snap_path, "--upstream-commit", self.UPSTREAM,
                "--context", run2_out / "full-freeze-context.json",
                "--frozen-shards", run2_out / "full-shards.json",
                "--artifacts-dir", run2_downloads,
                "--shard-docs-dir", run2_out / "shard-docs",
                "--batch-dir", run2_out / "full-batches",
                "--apk-manifest-sha256", self.APK_SHA,
                "--resume-batch-dir", run2_out / "resume-batches" / "full-batches",
                "--output", run2_out / "shard-staging.json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            staging = json.loads((run2_out / "shard-staging.json").read_text("utf-8"))
            self.assertFalse(staging["ok"])
            self.assertFalse(staging["complete"])
            self.assertEqual(staging["missing_shards"], ["shard_03"])
            self.assertEqual(staging["missing_batches"], [batch_ids[2]])
            self.assertEqual(staging["staged_resume_batches"], [batch_ids[0]])
            self.assertEqual(
                sorted(staging["staged_batches"]),
                sorted([batch_ids[0], batch_ids[1], batch_ids[3], batch_ids[4], batch_ids[5]]),
            )
            staged_files = sorted(
                p.name for p in (run2_out / "full-batches").iterdir()
            )
            for bid in ("batch_001", "batch_002", "batch_004", "batch_005", "batch_006"):
                self.assertIn(f"full-batch-{bid}.json", staged_files)
                self.assertIn(f"full-batch-{bid}.gate.json", staged_files)
            self.assertFalse((run2_out / "full-batches" / "full-batch-batch_003.json").exists())
            proc = self._cli(
                "verify-shards", "--plan", run2_out / "full-plan.json",
                "--snapshot", snap_path,
                "--shards-dir", run2_out / "shard-docs",
                "--context", run2_out / "full-freeze-context.json",
                "--shards-manifest", run2_out / "full-shards.json",
                "--max-shards", "5", "--apk-manifest-sha256", self.APK_SHA,
                "--output", run2_out / "shard-verification.json",
            )
            self.assertNotEqual(proc.returncode, 0)
            proc = self._cli(
                "aggregate", "--plan", run2_out / "full-plan.json",
                "--snapshot", snap_path, "--upstream-commit", self.UPSTREAM,
                "--batch-dir", run2_out / "full-batches",
                "--shards-dir", run2_out / "shard-docs",
                "--context", run2_out / "full-freeze-context.json",
                "--shards-manifest", run2_out / "full-shards.json",
                "--max-shards", "5", "--apk-manifest-sha256", self.APK_SHA,
                "--output", run2_out / "full-results.json",
                "--gate-output", run2_out / "full-gate.json",
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse((run2_out / "full-results.json").exists())
            failed_gate = json.loads((run2_out / "full-gate.json").read_text("utf-8"))
            self.assertFalse(failed_gate["ok"])
            self.assertEqual(failed_gate["phase"], "full")
            self.assertTrue(any("SHARDS_MISSING" in err for err in failed_gate["errors"]))

            # Next resume consumes the actual failed run output (not a hand-made
            # final artifact) and selects only the missing batch_003 shard.
            run3_context_path = tmp / "context3.json"
            freeze("3", run3_context_path)
            run3_norm = tmp / "run3-normalized"
            proc = self._cli(
                "prepare-shard-resume", "--plan", run2_out / "full-plan.json",
                "--snapshot", snap_path, "--upstream-commit", self.UPSTREAM,
                "--context", run3_context_path,
                "--resume-dir", run2_out,
                "--normalized-dir", run3_norm,
                "--check-batch-dir", tmp / "run3-check",
                "--expected-git-commit", self.GIT,
                "--output", tmp / "run3-resume.json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            run3_resume = json.loads((tmp / "run3-resume.json").read_text("utf-8"))
            self.assertEqual(run3_resume["missing_batches"], [batch_ids[2]])
            self.assertEqual(
                sorted(run3_resume["resumed_batches"]),
                sorted([batch_ids[0], batch_ids[1], batch_ids[3], batch_ids[4], batch_ids[5]]),
            )
            frozen3 = tmp / "frozen3.json"
            proc = self._cli(
                "shards", "--plan", run2_out / "full-plan.json",
                "--snapshot", snap_path, "--max-shards", "5",
                "--select", ",".join(run3_resume["missing_batches"]),
                "--output", frozen3,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            frozen3_doc = json.loads(frozen3.read_text("utf-8"))
            self.assertEqual(
                [s["shard_id"] for s in frozen3_doc["shards"]], ["shard_03"]
            )
            remote3 = tmp / "remote3"
            run3_context = json.loads(run3_context_path.read_text("utf-8"))
            self._write_shard_artifacts(remote3, plan, run3_context, frozen3_doc)

            def success_copy_runner(command, **kwargs):
                name = command[command.index("--name") + 1]
                shard_id = name[len("legado-full-shard-"):].split(f"-{self.RUN_ID}-", 1)[0]
                shutil.copytree(
                    remote3 / shard_id,
                    Path(command[command.index("--dir") + 1]),
                    dirs_exist_ok=True,
                )
                return subprocess.CompletedProcess(command, 0, "", "")

            run3_downloads = tmp / "run3-downloads"
            run3_download = legado_full.download_shard_artifacts(
                plan, snapshot, sha, self.UPSTREAM, frozen3_doc,
                run_id=self.RUN_ID, run_attempt="3",
                artifact_suffix="-daily", repository="RookieRoll/legado-free-sources",
                destination=run3_downloads, command_runner=success_copy_runner,
            )
            self.assertTrue(run3_download["ok"])
            self.assertEqual(run3_download["downloaded"], ["shard_03"])
            self.assertEqual(run3_download["failed_shards"], [])
            self.assertEqual([p.name for p in run3_downloads.iterdir()], ["shard_03"])

            run3_out = tmp / "run3-pilot-output"
            proc = self._cli(
                "stage-shards", "--plan", run2_out / "full-plan.json",
                "--snapshot", snap_path, "--upstream-commit", self.UPSTREAM,
                "--context", run3_context_path,
                "--frozen-shards", frozen3,
                "--artifacts-dir", run3_downloads,
                "--shard-docs-dir", run3_out / "shard-docs",
                "--batch-dir", run3_out / "full-batches",
                "--apk-manifest-sha256", self.APK_SHA,
                "--resume-batch-dir", run3_norm / "full-batches",
                "--output", run3_out / "shard-staging.json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            run3_staging = json.loads((run3_out / "shard-staging.json").read_text("utf-8"))
            self.assertTrue(run3_staging["ok"], run3_staging)
            self.assertEqual(run3_staging["missing_batches"], [])
            self.assertEqual(run3_staging["staged_resume_batches"], run3_resume["resumed_batches"])
            proc = self._cli(
                "verify-shards", "--plan", run2_out / "full-plan.json",
                "--snapshot", snap_path,
                "--shards-dir", run3_out / "shard-docs",
                "--context", run3_context_path,
                "--shards-manifest", frozen3, "--max-shards", "5",
                "--apk-manifest-sha256", self.APK_SHA,
                "--output", run3_out / "shard-verification.json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            proc = self._cli(
                "aggregate", "--plan", run2_out / "full-plan.json",
                "--snapshot", snap_path, "--upstream-commit", self.UPSTREAM,
                "--batch-dir", run3_out / "full-batches",
                "--shards-dir", run3_out / "shard-docs",
                "--context", run3_context_path,
                "--shards-manifest", frozen3, "--max-shards", "5",
                "--apk-manifest-sha256", self.APK_SHA,
                "--output", run3_out / "full-results.json",
                "--gate-output", run3_out / "full-gate.json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            gate3 = json.loads((run3_out / "full-gate.json").read_text("utf-8"))
            self.assertTrue(gate3["ok"], gate3)
            results3 = json.loads((run3_out / "full-results.json").read_text("utf-8"))
            self.assertEqual(results3["batch_count"], 6)
            self.assertEqual(
                sorted(batch["batch_id"] for batch in results3["batches"]), batch_ids
            )
            joined = "\n".join(
                p.read_text("utf-8", errors="replace")
                for p in run3_out.rglob("*.json")
            )
            for forbidden in ("http://", "https://", "bookSourceUrl", "fixture"):
                self.assertNotIn(forbidden, joined)

    def test_download_isolation_handles_cleanup_refusal_wrong_owner_incomplete_and_success(self):
        snapshot, sha, plan, context = self._plan_context()
        frozen = self._frozen(plan)
        context_sha = hashlib.sha256(legado_full._json_bytes(context)).hexdigest()
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            remote = tmp / "remote"
            self._write_shard_artifacts(remote, plan, context, frozen)
            shard03 = remote / "shard_03"
            gate_file = next(shard03.rglob("full-batch-*.gate.json"))
            gate_rel = gate_file.relative_to(shard03)
            all_plan_batches = [b["batch_id"] for b in plan["batches"]]
            shard03_batches = next(
                item["batches"] for item in frozen["shards"] if item["shard_id"] == "shard_03"
            )

            def make_runner(mode):
                def runner(command, **kwargs):
                    name = command[command.index("--name") + 1]
                    shard_id = name[len("legado-full-shard-"):].split(f"-{self.RUN_ID}-", 1)[0]
                    target = Path(command[command.index("--dir") + 1])
                    source = remote / shard_id
                    if shard_id == "shard_03":
                        if mode in ("complete_fail", "incomplete_fail", "incomplete_ok"):
                            source = shard03
                        elif mode in ("wrong_owner_fail", "wrong_owner_ok"):
                            source = remote / "shard_02"
                    shutil.copytree(source, target, dirs_exist_ok=True)
                    if shard_id == "shard_03" and mode in ("incomplete_fail", "incomplete_ok"):
                        (target / gate_rel).unlink()
                    failed = shard_id == "shard_03" and mode.endswith("_fail")
                    return subprocess.CompletedProcess(command, 1 if failed else 0, "", "")
                return runner

            for mode in ("complete_fail", "wrong_owner_fail", "incomplete_fail"):
                with self.subTest(mode=mode):
                    dest = tmp / f"dest-{mode}"
                    prefix = f".{dest.name}-shard_03-"
                    original_rmtree = shutil.rmtree

                    def refuse(path, *args, **kwargs):
                        if Path(path).name.startswith(prefix):
                            return
                        return original_rmtree(path, *args, **kwargs)

                    with mock.patch.object(shutil, "rmtree", refuse):
                        report = legado_full.download_shard_artifacts(
                            plan, snapshot, sha, self.UPSTREAM, frozen,
                            run_id=self.RUN_ID, run_attempt=self.RUN_ATTEMPT,
                            artifact_suffix="-daily",
                            repository="RookieRoll/legado-free-sources",
                            destination=dest, command_runner=make_runner(mode),
                        )
                    self.assertFalse(report["ok"])
                    self.assertEqual(report["failed_shards"], ["shard_03"])
                    self.assertEqual(
                        sorted(report["downloaded"]), ["shard_01", "shard_02"]
                    )
                    self.assertFalse((dest / "shard_03").exists())
                    leftovers = sorted(tmp.glob(prefix + "*"))
                    self.assertEqual(len(leftovers), 1)
                    self.assertTrue(any(leftovers[0].rglob("full-batch-*.json")))
                    stage = legado_full.stage_shard_artifacts(
                        plan, snapshot, sha, self.UPSTREAM, context, frozen,
                        dest, tmp / f"docs-{mode}", tmp / f"batches-{mode}",
                        expected_apk_manifest_sha256=self.APK_SHA,
                        context_sha256=context_sha,
                    )
                    self.assertFalse(stage["ok"])
                    self.assertEqual(stage["missing_shards"], ["shard_03"])
                    self.assertEqual(stage["missing_batches"], shard03_batches)
                    self.assertNotIn("shard_03", stage["staged_shards"])
                    self.assertFalse(any(
                        (tmp / f"batches-{mode}" / f"full-batch-{bid}.json").exists()
                        for bid in shard03_batches
                    ))

            # If a nominally successful download contains wrong-owner or
            # incomplete proof, staging still rejects it strictly.
            wrong_dest = tmp / "dest-wrong-owner-ok"
            wrong_report = legado_full.download_shard_artifacts(
                plan, snapshot, sha, self.UPSTREAM, frozen,
                run_id=self.RUN_ID, run_attempt=self.RUN_ATTEMPT,
                artifact_suffix="-daily", repository="RookieRoll/legado-free-sources",
                destination=wrong_dest, command_runner=make_runner("wrong_owner_ok"),
            )
            self.assertTrue(wrong_report["ok"])
            with self.assertRaisesRegex(ValueError, "SHARD_ARTIFACT_OWNER_MISMATCH"):
                legado_full.stage_shard_artifacts(
                    plan, snapshot, sha, self.UPSTREAM, context, frozen,
                    wrong_dest, tmp / "docs-wrong-ok", tmp / "batches-wrong-ok",
                    expected_apk_manifest_sha256=self.APK_SHA,
                    context_sha256=context_sha,
                )
            bad_dest = tmp / "dest-incomplete-ok"
            bad_report = legado_full.download_shard_artifacts(
                plan, snapshot, sha, self.UPSTREAM, frozen,
                run_id=self.RUN_ID, run_attempt=self.RUN_ATTEMPT,
                artifact_suffix="-daily", repository="RookieRoll/legado-free-sources",
                destination=bad_dest, command_runner=make_runner("incomplete_ok"),
            )
            self.assertTrue(bad_report["ok"])
            with self.assertRaisesRegex(ValueError, "SHARD_BATCH_PROOF_INCOMPLETE"):
                legado_full.stage_shard_artifacts(
                    plan, snapshot, sha, self.UPSTREAM, context, frozen,
                    bad_dest, tmp / "docs-bad-ok", tmp / "batches-bad-ok",
                    expected_apk_manifest_sha256=self.APK_SHA,
                    context_sha256=context_sha,
                )

            ok_dest = tmp / "dest-ok"
            ok_report = legado_full.download_shard_artifacts(
                plan, snapshot, sha, self.UPSTREAM, frozen,
                run_id=self.RUN_ID, run_attempt=self.RUN_ATTEMPT,
                artifact_suffix="-daily", repository="RookieRoll/legado-free-sources",
                destination=ok_dest, command_runner=make_runner("complete_ok"),
            )
            self.assertTrue(ok_report["ok"])
            self.assertEqual(sorted(ok_report["downloaded"]), ["shard_01", "shard_02", "shard_03"])
            ok_stage = legado_full.stage_shard_artifacts(
                plan, snapshot, sha, self.UPSTREAM, context, frozen,
                ok_dest, tmp / "docs-ok", tmp / "batches-ok",
                expected_apk_manifest_sha256=self.APK_SHA,
                context_sha256=context_sha,
            )
            self.assertTrue(ok_stage["ok"])
            self.assertEqual(sorted(ok_stage["staged_batches"]), sorted(all_plan_batches))

    def test_publish_gate_proof_binds_expected_run_commit_plan_and_shared_apk(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws = fixture_workspace(tmp)
            base = json.loads((ws / auto.FULL_SNAPSHOT).read_text("utf-8"))
            base_sha = hashlib.sha256((ws / auto.FULL_SNAPSHOT).read_bytes()).hexdigest()
            base_results, base_gate = auto._synthetic_full_results(base, base_sha)
            split = SplitCandidateValidationTests()
            package, candidate_snapshot, manifest = split._package(ws, tmp)
            candidate_sha = hashlib.sha256(candidates._json_bytes(candidate_snapshot)).hexdigest()
            candidate_results = json.loads(Path(package["results"]).read_text("utf-8"))
            candidate_gate = json.loads(Path(package["gate"]).read_text("utf-8"))
            common = {
                "git_commit": self.GIT, "upstream_commit": self.UPSTREAM,
                "run_id": self.RUN_ID, "run_attempt": self.RUN_ATTEMPT,
                "frozen_at": "2026-12-25T00:00:00Z",
            }
            base_gate["context"] = dict(common, collection="base", snapshot_sha256=base_sha, plan_sha256="e" * 64)
            base_gate["shards"] = {
                "all_ok": True, "verified_batches": ["batch_001"], "missing_shards": [],
                "missing_batches": [], "duplicate_batches": [], "unexpected_shards": [],
                "apk_verified": True, "isolation_ok": True, "timed_out": False,
                "plan_sha256": "e" * 64, "context_sha256": "1" * 64,
                "apk_manifest_sha256": self.APK_SHA,
            }
            candidate_gate["context"] = dict(common, collection="candidates",
                                             snapshot_sha256=candidate_sha, plan_sha256="f" * 64)
            candidate_gate["shards"] = dict(base_gate["shards"], plan_sha256="f" * 64)
            base_dir = tmp / "base-run"
            write_json(base_dir / "results.json", base_results)
            write_json(base_dir / "gate.json", base_gate)
            write_json(Path(package["results"]), candidate_results)
            write_json(Path(package["gate"]), candidate_gate)

            out = tmp / "prepared-ok"
            pub = auto.prepare_publish_candidate(
                ws, base_dir / "results.json", base_dir / "gate.json", out,
                expected_base_sha=base_sha, candidate_packages=[package],
                expected_git_commit=self.GIT, expected_run_id=self.RUN_ID,
                expected_run_attempt=self.RUN_ATTEMPT,
            )
            self.assertEqual(pub["candidate_summary"]["mode"], "split_base_plus_candidates")

            def expect_publish(code, *, base_mut=None, cand_mut=None,
                               expected_git=self.GIT, expected_run=self.RUN_ID,
                               expected_attempt=self.RUN_ATTEMPT):
                case = tmp / f"gate-case-{abs(hash((code, str(base_mut), str(cand_mut)))) % 99999}"
                if case.exists():
                    shutil.rmtree(case)
                case.mkdir()
                bgate = copy.deepcopy(base_gate)
                cgate = copy.deepcopy(candidate_gate)
                if base_mut is not None:
                    base_mut(bgate)
                if cand_mut is not None:
                    cand_mut(cgate)
                write_json(case / "base-gate.json", bgate)
                write_json(case / "cand-gate.json", cgate)
                with self.assertRaisesRegex(ValueError, code):
                    auto.prepare_publish_candidate(
                        ws, base_dir / "results.json", case / "base-gate.json",
                        case / "out", expected_base_sha=base_sha,
                        candidate_packages=[dict(package, gate=case / "cand-gate.json")],
                        expected_git_commit=expected_git,
                        expected_run_id=expected_run,
                        expected_run_attempt=expected_attempt,
                    )

            expect_publish("CANDIDATE_GATE_CONTEXT_GIT_COMMIT_MISMATCH",
                           expected_git="c" * 40)
            expect_publish("CANDIDATE_GATE_CONTEXT_RUN_ID_MISMATCH",
                           expected_run="12")
            expect_publish("CANDIDATE_GATE_CONTEXT_RUN_ATTEMPT_MISMATCH",
                           expected_attempt="3")
            expect_publish("CANDIDATE_GATE_CONTEXT_MISSING",
                           cand_mut=lambda g: g.pop("context"))
            expect_publish("FULL_GATE_CONTEXT_MISSING",
                           base_mut=lambda g: g.pop("context"))
            expect_publish("FULL_GATE_CONTEXT_COLLECTION_MISMATCH",
                           base_mut=lambda g: g["context"].__setitem__("collection", "candidates"))
            expect_publish("CANDIDATE_GATE_CONTEXT_COLLECTION_MISMATCH",
                           cand_mut=lambda g: g["context"].__setitem__("collection", "base"))
            expect_publish("CANDIDATE_SHARD_APK_MANIFEST_MISMATCH",
                           cand_mut=lambda g: g["shards"].__setitem__("apk_manifest_sha256", "e" * 64))
            expect_publish("FULL_GATE_SHARD_PLAN_MISMATCH",
                           base_mut=lambda g: g["shards"].__setitem__("plan_sha256", "a" * 64))


if __name__ == "__main__":
    unittest.main()
