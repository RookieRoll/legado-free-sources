import hashlib
import json
import shutil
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


if __name__ == "__main__":
    unittest.main()
