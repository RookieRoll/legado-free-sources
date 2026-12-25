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


def write_source_dir(directory, sources, items):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "export.json").write_bytes(candidates._json_bytes(sources))
    (directory / "meta.json").write_bytes(candidates._json_bytes({
        "schema_version": 1,
        "count": len(items),
        "items": items,
    }))
    return directory / "export.json", directory / "meta.json"


def fixture_workspace(tmp):
    ws = Path(tmp) / "workspace"
    for rel, src in FIXTURE_FILES.items():
        target = ws / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)
    return ws


def build_daily_source(ws, tmp, tag="daily"):
    export = json.loads((ws / candidates.DEFAULT_EXPORT).read_text("utf-8"))
    meta = json.loads((ws / candidates.DEFAULT_META).read_text("utf-8"))
    history_sources, history_items, _, recovery = candidates.recover_tracked_history(
        ws, ws / auto.FULL_SNAPSHOT, ws / candidates.DEFAULT_EXPORT, ws / candidates.DEFAULT_META
    )
    combined_sources, combined_items, _, merge_manifest = candidates.merge_candidate_sources([
        {"kind": "weekly", "sources": export, "items": meta["items"]},
        {"kind": "history", "sources": history_sources, "items": history_items},
    ])
    source_dir = Path(tmp) / f"{tag}-source"
    export_path, meta_path = write_source_dir(source_dir, combined_sources, combined_items)
    return source_dir, export_path, meta_path, merge_manifest, recovery, combined_sources, combined_items


def make_single_run_package(ws, tmp, tag, source_dir, kind="daily", fail_candidate_indices=None):
    export_path = Path(source_dir) / "export.json"
    meta_path = Path(source_dir) / "meta.json"
    snapshot, manifest = candidates.prepare_candidate_extension(
        ws / auto.FULL_SNAPSHOT, export_path, meta_path, kind
    )
    sha = hashlib.sha256(candidates._json_bytes(snapshot)).hexdigest()
    results, gate = auto._synthetic_full_results(
        snapshot, sha, fail_candidate_indices=fail_candidate_indices
    )
    run_dir = Path(tmp) / f"{tag}-run"
    run_dir.mkdir(parents=True, exist_ok=True)
    package = {
        "kind": kind,
        "source_export": export_path,
        "source_meta": meta_path,
        "manifest": run_dir / "candidate-manifest.json",
        "results": run_dir / "full-results.json",
        "gate": run_dir / "full-gate.json",
    }
    write_json(package["manifest"], manifest)
    write_json(package["results"], results)
    write_json(package["gate"], gate)
    return package, snapshot, manifest, results, gate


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
        self.assertTrue(all(item.get("origins") for item in manifest["candidates"]))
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

    def test_same_day_weekly_and_history_sources_merge_dedupe_with_origins(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws = fixture_workspace(tmp)
            source_dir, _, _, merge_manifest, recovery, _, _ = build_daily_source(ws, tmp)
            self.assertEqual(merge_manifest["input_source_total"], 172)
            self.assertEqual(merge_manifest["combined_source_total"], 86)
            self.assertEqual(merge_manifest["exact_duplicates_merged"], 86)
            self.assertEqual(merge_manifest["origin_counts"], {"history": 86, "weekly": 86})
            self.assertEqual(merge_manifest["distinct_sites"], 86)
            self.assertEqual(recovery["historical_recovered_source_rows"], 0)
            self.assertEqual(recovery["repo_reproducible_source_rows_before_filter"], 86)
            snapshot, manifest = candidates.prepare_candidate_extension(
                ws / auto.FULL_SNAPSHOT,
                source_dir / "export.json",
                source_dir / "meta.json",
                "daily",
            )
            self.assertEqual(manifest["candidate_count"], 38)
            self.assertEqual(manifest["total_sources"], len(snapshot))
            self.assertEqual(len(snapshot), len(json.loads((ws / auto.FULL_SNAPSHOT).read_text("utf-8"))) + 38)
            for candidate in manifest["candidates"]:
                kinds = [origin["kind"] for origin in candidate["origins"]]
                self.assertEqual(kinds.count("weekly"), 1)
                self.assertEqual(kinds.count("history"), 1)
            # One daily manifest records the merged source kind, not duplicate candidates.
            self.assertEqual(manifest["kind"], "legado-candidate-daily")
            self.assertNotIn("bookSourceUrl", json.dumps(manifest, ensure_ascii=False))
            self.assertNotIn("https://", json.dumps(manifest, ensure_ascii=False))

    def test_same_site_best_selection_keeps_higher_ranked_origin(self):
        from legado_audit.sites import site_key
        base = json.loads(SNAPSHOT.read_text("utf-8"))
        export = json.loads(DEFAULT_EXPORT.read_text("utf-8"))
        meta = json.loads(DEFAULT_META.read_text("utf-8"))
        _, baseline = candidates.prepare_candidate_extension(
            SNAPSHOT, DEFAULT_EXPORT, DEFAULT_META, "daily"
        )
        chosen_ids = {item["candidate_id"] for item in baseline["candidates"]}
        base_keys = {site_key(str(s.get("bookSourceUrl") or "")) for s in base}
        chosen_index = next(
            idx for idx, item in enumerate(meta["items"])
            if item.get("candidate_id") in chosen_ids
            and site_key(str(export[idx].get("bookSourceUrl") or "")) not in base_keys
        )
        chosen_source = export[chosen_index]
        weaker_source = copy.deepcopy(chosen_source)
        weaker_source["bookSourceComment"] = "weaker same-site alternate"
        weaker_meta = copy.deepcopy(meta["items"][chosen_index])
        weaker_meta["stability_score"] = float(weaker_meta.get("stability_score") or 0) - 20
        weaker_meta["candidate_origins"] = [{"kind": "history", "origin": "git_history", "commit": "f" * 40, "path": candidates.DEFAULT_EXPORT}]
        sources, items, _, combined = candidates.merge_candidate_sources([
            {"kind": "weekly", "sources": export, "items": meta["items"]},
            {"kind": "history", "sources": [weaker_source], "items": [weaker_meta]},
        ])
        self.assertEqual(len(sources), 87)
        self.assertEqual(combined["exact_duplicates_merged"], 0)
        with tempfile.TemporaryDirectory() as td:
            export_path, meta_path = write_source_dir(Path(td) / "same-site", sources, items)
            _, manifest = candidates.prepare_candidate_extension(
                SNAPSHOT, export_path, meta_path, "daily"
            )
        self.assertEqual(manifest["candidate_count"], 38)
        selected = next(
            item for item in manifest["candidates"]
            if item["candidate_id"] == weaker_meta["candidate_id"]
        )
        self.assertEqual([o["kind"] for o in selected["origins"]], ["weekly"])
        self.assertGreater(manifest["rejected_reasons"].get("PUBLICATION_SELECT_FILTER_OR_SAME_SITE_BEST", 0), 0)
        self.assertNotIn("http", json.dumps(manifest, ensure_ascii=False))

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
        self.assertEqual(cov["actual_scope"]["complete_snapshot_rules"], 211)
        baseline = report["historical_metadata_baseline"]
        self.assertEqual(baseline["total"], 110624)
        self.assertFalse(baseline["raw_history_uploaded"])
        self.assertNotIn("legado-free-sources", json.dumps(report, ensure_ascii=False))
        self.assertNotIn("D:\\\\Study", json.dumps(report, ensure_ascii=False))
        self.assertNotIn("bookSourceUrl", json.dumps(report, ensure_ascii=False))
        # Actual local repo history scope is not assumed: a shallow checkout
        # with only the current tracked default version has zero earlier rules,
        # while a full-history checkout may recover non-current rules.  This
        # repository-level assertion only checks self-consistency so adding
        # history (or running in a shallow clone) never breaks it.
        recovery = candidates.recover_tracked_history(
            ROOT,
            ROOT / auto.FULL_SNAPSHOT,
            ROOT / candidates.DEFAULT_EXPORT,
            ROOT / candidates.DEFAULT_META,
        )[3]
        shallow_raw = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "--is-shallow-repository"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertTrue(recovery["repo_git_available"])
        self.assertEqual(recovery["local_history_is_shallow"], shallow_raw == "true")
        self.assertEqual(
            recovery["historical_recovered_source_rows"],
            recovery["historical_non_current_unique_rules"],
        )
        if recovery["historical_recovered_source_rows"] > 0:
            self.assertEqual(recovery["status"], "recovered")
            self.assertIsNone(recovery["missing_reason"])
        else:
            self.assertEqual(recovery["status"], "no_non_current_tracked_rules")
            expected_reason = (
                "LOCAL_SHALLOW_HISTORY_NO_EARLIER_TRACKED_RULE_VERSIONS"
                if recovery["local_history_is_shallow"]
                else "NO_NON_CURRENT_TRACKED_RULE_VERSIONS"
            )
            self.assertEqual(recovery["missing_reason"], expected_reason)
        self.assertNotIn("http", json.dumps(recovery, ensure_ascii=False))

    def test_tracked_git_history_recovers_non_current_rules_through_same_filter(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = tmp / "repo"
            repo.mkdir()
            (repo / "dist/refresh-20261220").mkdir(parents=True)
            shutil.copyfile(SNAPSHOT, repo / auto.FULL_SNAPSHOT)
            shutil.copyfile(CHECKSUM, repo / auto.FULL_CHECKSUM)
            export = json.loads(DEFAULT_EXPORT.read_text("utf-8"))
            meta = json.loads(DEFAULT_META.read_text("utf-8"))
            old_source = copy.deepcopy(export[0])
            old_meta = copy.deepcopy(meta["items"][0])
            old_host = "oldrecovered.example.org"
            old_source["bookSourceUrl"] = f"https://{old_host}"
            old_source["bookSourceName"] = "旧历史可恢复源"
            old_meta["bookSourceUrl"] = old_source["bookSourceUrl"]
            old_meta["bookSourceName"] = old_source["bookSourceName"]
            old_meta["candidate_id"] = "hist_old_recovered"
            old_meta["canonical_site_key"] = old_host
            old_meta["original_site_keys"] = [old_host]
            # Real older catalogues omit stability_score; recovery must keep
            # the strict gate and selection must rank missing scores last.
            old_meta.pop("stability_score", None)
            evidence = old_meta["evidence"]
            evidence["book_url"] = f"https://{old_host}/book/1"
            evidence["toc_url"] = f"https://{old_host}/book/1/all"
            for pos, sample in enumerate(evidence["samples"]):
                sample["final_url"] = f"https://{old_host}/chapter/{pos}.html"
                sample["chapter_url"] = sample["final_url"]
            historical_export = export + [old_source]
            historical_meta = {"count": len(meta["items"]) + 1, "items": meta["items"] + [old_meta]}
            (repo / candidates.DEFAULT_EXPORT).write_bytes(candidates._json_bytes(historical_export))
            (repo / candidates.DEFAULT_META).write_bytes(candidates._json_bytes(historical_meta))
            git = ["git", "-C", str(repo)]
            subprocess.run([*git, "init", "-q"], check=True)
            subprocess.run([*git, "config", "user.email", "test@example.org"], check=True)
            subprocess.run([*git, "config", "user.name", "test"], check=True)
            subprocess.run([*git, "add", "."], check=True)
            subprocess.run([*git, "commit", "-q", "-m", "old default includes historical rule"], check=True)
            old_commit = subprocess.run(
                [*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
            ).stdout.strip()
            (repo / candidates.DEFAULT_EXPORT).write_bytes(DEFAULT_EXPORT.read_bytes())
            (repo / candidates.DEFAULT_META).write_bytes(DEFAULT_META.read_bytes())
            subprocess.run([*git, "add", "dist/legado-free-text-sources.json", "dist/legado-free-text-sources.meta.json"], check=True)
            subprocess.run([*git, "commit", "-q", "-m", "current default removes historical rule"], check=True)

            sources, items, _, recovery = candidates.recover_tracked_history(
                repo,
                repo / auto.FULL_SNAPSHOT,
                repo / candidates.DEFAULT_EXPORT,
                repo / candidates.DEFAULT_META,
            )
            self.assertGreaterEqual(recovery["tracked_rule_versions_scanned"], 2)
            self.assertEqual(recovery["historical_non_current_unique_rules"], 1)
            self.assertEqual(recovery["historical_recovered_source_rows"], 1)
            self.assertEqual(recovery["status"], "recovered")
            self.assertFalse(recovery["local_history_is_shallow"])
            self.assertIsNone(recovery["missing_reason"])
            self.assertEqual(len(sources), 87)
            recovered_item = next(item for item in items if item.get("candidate_id") == "hist_old_recovered")
            self.assertIn(old_commit, {o.get("commit") for o in recovered_item["candidate_origins"]})
            self.assertNotIn("http", json.dumps(recovery, ensure_ascii=False))

            source_dir = tmp / "history-source"
            export_path, meta_path = write_source_dir(source_dir, sources, items)
            _, manifest = candidates.prepare_candidate_extension(
                repo / auto.FULL_SNAPSHOT, export_path, meta_path, "history",
                history_recovery=recovery,
            )
            self.assertEqual(manifest["candidate_count"], 39)
            recovered_candidate = next(
                item for item in manifest["candidates"]
                if item["candidate_id"] == "hist_old_recovered"
            )
            self.assertIn(old_commit, {
                origin.get("commit") for origin in recovered_candidate["origins"]
                if origin.get("origin") == "git_history"
            })
            coverage = candidates.history_coverage_report(repo, manifest)
            self.assertEqual(coverage["tracked_history_recovery"]["historical_recovered_source_rows"], 1)
            self.assertEqual(coverage["actual_scope"]["default_and_recovered_source_rows"], 87)
            self.assertEqual(coverage["actual_scope"]["source_rows_after_filter"], 39)
            self.assertNotIn("https://", json.dumps(coverage, ensure_ascii=False))

    def test_independent_shallow_clone_fixture_reports_shallow_without_earlier_versions(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            upstream = tmp / "upstream"
            (upstream / "dist/refresh-20261220").mkdir(parents=True)
            shutil.copyfile(SNAPSHOT, upstream / auto.FULL_SNAPSHOT)
            shutil.copyfile(CHECKSUM, upstream / auto.FULL_CHECKSUM)
            export = json.loads(DEFAULT_EXPORT.read_text("utf-8"))
            meta = json.loads(DEFAULT_META.read_text("utf-8"))
            old_source = copy.deepcopy(export[0])
            old_meta = copy.deepcopy(meta["items"][0])
            old_source["bookSourceUrl"] = "https://shallow-old.example.org"
            old_meta["bookSourceUrl"] = old_source["bookSourceUrl"]
            old_meta["candidate_id"] = "shallow_old"
            (upstream / candidates.DEFAULT_EXPORT).write_bytes(
                candidates._json_bytes(export + [old_source])
            )
            (upstream / candidates.DEFAULT_META).write_bytes(
                candidates._json_bytes({"count": len(meta["items"]) + 1, "items": meta["items"] + [old_meta]})
            )
            git = ["git", "-C", str(upstream)]
            subprocess.run([*git, "init", "-q"], check=True)
            subprocess.run([*git, "config", "user.email", "test@example.org"], check=True)
            subprocess.run([*git, "config", "user.name", "test"], check=True)
            subprocess.run([*git, "add", "."], check=True)
            subprocess.run([*git, "commit", "-q", "-m", "old default"], check=True)
            (upstream / candidates.DEFAULT_EXPORT).write_bytes(DEFAULT_EXPORT.read_bytes())
            (upstream / candidates.DEFAULT_META).write_bytes(DEFAULT_META.read_bytes())
            subprocess.run([*git, "add", str(candidates.DEFAULT_EXPORT), str(candidates.DEFAULT_META)], check=True)
            subprocess.run([*git, "commit", "-q", "-m", "current default"], check=True)

            shallow = tmp / "shallow"
            subprocess.run(
                ["git", "clone", "-q", "--depth", "1", upstream.as_uri(), str(shallow)],
                check=True,
            )
            shallow_flag = subprocess.run(
                ["git", "-C", str(shallow), "rev-parse", "--is-shallow-repository"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            self.assertEqual(shallow_flag, "true")

            sources, items, _, recovery = candidates.recover_tracked_history(
                shallow,
                shallow / auto.FULL_SNAPSHOT,
                shallow / candidates.DEFAULT_EXPORT,
                shallow / candidates.DEFAULT_META,
            )
            self.assertTrue(recovery["repo_git_available"])
            self.assertTrue(recovery["local_history_is_shallow"])
            self.assertEqual(recovery["tracked_rule_versions_scanned"], 1)
            self.assertEqual(recovery["historical_recovered_source_rows"], 0)
            self.assertEqual(recovery["status"], "no_non_current_tracked_rules")
            self.assertEqual(
                recovery["missing_reason"],
                "LOCAL_SHALLOW_HISTORY_NO_EARLIER_TRACKED_RULE_VERSIONS",
            )
            self.assertNotIn("http", json.dumps(recovery, ensure_ascii=False))
            self.assertEqual(len(sources), 86)
            source_dir = tmp / "shallow-source"
            export_path, meta_path = write_source_dir(source_dir, sources, items)
            _, manifest = candidates.prepare_candidate_extension(
                shallow / auto.FULL_SNAPSHOT, export_path, meta_path, "history",
                history_recovery=recovery,
            )
            self.assertEqual(manifest["candidate_count"], 38)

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
            self.assertEqual(len(validated["base_entries"]), validated["base_len"])
            self.assertEqual(validated["tested_candidate_count"], manifest["candidate_count"])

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

    def test_validate_candidate_package_normalizes_legacy_missing_snapshot_mode_in_memory(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws = fixture_workspace(tmp)
            source_dir, _, _, _, _, _, _ = build_daily_source(ws, tmp)
            package, snapshot, manifest, results, gate = make_single_run_package(
                ws, tmp, "legacy-mode", source_dir, kind="daily",
            )
            legacy_manifest = copy.deepcopy(manifest)
            legacy_manifest.pop("snapshot_mode")
            write_json(package["manifest"], legacy_manifest)
            original_bytes = Path(package["manifest"]).read_bytes()
            validated = candidates.validate_candidate_package(
                ws / auto.FULL_SNAPSHOT,
                package["source_export"],
                package["source_meta"],
                "daily",
                package["manifest"],
                package["results"],
                package["gate"],
            )
            self.assertEqual(validated["snapshot_mode"], "extended")
            self.assertEqual(validated["manifest"]["snapshot_mode"], "extended")
            self.assertEqual(Path(package["manifest"]).read_bytes(), original_bytes)
            bad = copy.deepcopy(legacy_manifest)
            bad["snapshot_mode"] = "tampered"
            write_json(package["manifest"], bad)
            with self.assertRaisesRegex(ValueError, "CANDIDATE_MANIFEST_UNKNOWN_SNAPSHOT_MODE"):
                candidates.validate_candidate_package(
                    ws / auto.FULL_SNAPSHOT,
                    package["source_export"],
                    package["source_meta"],
                    "daily",
                    package["manifest"],
                    package["results"],
                    package["gate"],
                )

    def test_only_reading_pass_candidates_are_accepted_and_failures_dropped_in_single_run(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws = fixture_workspace(tmp)
            source_dir, _, _, _, _, _, _ = build_daily_source(ws, tmp)
            base_snapshot = json.loads((ws / auto.FULL_SNAPSHOT).read_text("utf-8"))
            base_len = len(base_snapshot)
            fail_indices = {base_len, base_len + 1}
            package, snapshot, manifest, results, gate = make_single_run_package(
                ws, tmp, "drop", source_dir, kind="daily", fail_candidate_indices=fail_indices
            )
            self.assertEqual(manifest["candidate_count"], 38)
            self.assertEqual(len(snapshot), base_len + 38)
            validated = candidates.validate_candidate_package(
                ws / auto.FULL_SNAPSHOT,
                package["source_export"],
                package["source_meta"],
                "daily",
                package["manifest"],
                package["results"],
                package["gate"],
            )
            self.assertEqual(validated["tested_existing_count"], base_len)
            self.assertEqual(validated["tested_candidate_count"], 38)
            self.assertEqual(len(validated["accepted"]), 36)
            self.assertEqual(len(validated["dropped"]), 2)
            self.assertTrue(all(d["reason"] == "READING_NOT_PASS" for d in validated["dropped"]))
            extended, extended_results, summary = candidates.combine_tested_results(
                base_snapshot, validated
            )
            self.assertEqual(len(extended), base_len + 36)
            self.assertEqual(summary["mode"], "single_daily_run")
            self.assertEqual(summary["tested_existing_count"], base_len)
            self.assertEqual(summary["tested_candidate_count"], 38)
            self.assertEqual(summary["accepted_total"], 36)
            self.assertEqual(summary["dropped_total"], 2)
            self.assertEqual(extended[:base_len], base_snapshot)
            added = json.loads(candidates._json_bytes(extended))
            failed_keys = {
                candidates.site_key(snapshot[i].get("bookSourceUrl") or "")
                for i in fail_indices
            }
            present_keys = {
                candidates.site_key(s.get("bookSourceUrl") or "")
                for s in added[base_len:]
            }
            self.assertFalse(failed_keys & present_keys)
            self.assertTrue(all(item.get("origins") for item in summary["packages"][0]["accepted"]))
            merged, report = legado_full.merge_results(
                extended, extended_results["snapshot_sha256"], extended_results
            )
            self.assertEqual(len(merged), base_len + 36)
            self.assertEqual(report["rejected_verified"], 16)
            self.assertEqual(len(report["rejected"]), 16)
            self.assertEqual(report["reading_status_counts"].get("PASS"), 195 + 36)
            self.assertEqual(report["network_groups"]["网络可达"], 195 + 36)

    def test_missing_expected_results_or_artifacts_reject_publish(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws = fixture_workspace(tmp)
            base_sha = hashlib.sha256((ws / auto.FULL_SNAPSHOT).read_bytes()).hexdigest()
            source_dir, _, _, _, _, _, _ = build_daily_source(ws, tmp)
            package, snapshot, manifest, results, gate = make_single_run_package(
                ws, tmp, "missing", source_dir, kind="daily"
            )
            bad_results = copy.deepcopy(results)
            bad_results["results"].pop()
            write_json(package["results"], bad_results)
            out = tmp / "bad-out"
            with self.assertRaises(ValueError):
                auto.prepare_publish_candidate(
                    ws, None, None, out,
                    expected_base_sha=base_sha,
                    candidate_packages=[package],
                )
            self.assertFalse((out / auto.FULL_SNAPSHOT).exists())

            # Missing a base result entry is also rejected, not silently dropped.
            bad_base = copy.deepcopy(results)
            bad_base["results"] = [e for e in bad_base["results"] if e["snapshot_index"] != 0]
            write_json(package["results"], bad_base)
            with self.assertRaises(ValueError):
                auto.prepare_publish_candidate(
                    ws, None, None, out,
                    expected_base_sha=base_sha,
                    candidate_packages=[package],
                )
            write_json(package["results"], results)
            missing_gate = dict(package, gate=tmp / "missing-gate.json")
            with self.assertRaises(FileNotFoundError):
                auto.prepare_publish_candidate(
                    ws, None, None, out,
                    expected_base_sha=base_sha,
                    candidate_packages=[missing_gate],
                )

    def test_zero_candidates_runs_existing_snapshot_only_and_publishes_base_once(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws = fixture_workspace(tmp)
            base_sha = hashlib.sha256((ws / auto.FULL_SNAPSHOT).read_bytes()).hexdigest()
            base_snapshot = json.loads((ws / auto.FULL_SNAPSHOT).read_text("utf-8"))
            default_before = (ws / candidates.DEFAULT_EXPORT).read_bytes()
            sources, items, _, merge_manifest = candidates.merge_candidate_sources([])
            self.assertEqual(sources, [])
            self.assertEqual(items, [])
            self.assertEqual(merge_manifest["combined_source_total"], 0)
            source_dir = tmp / "empty-source"
            write_source_dir(source_dir, sources, items)
            package, snapshot, manifest, _, _ = make_single_run_package(
                ws, tmp, "empty", source_dir, kind="daily"
            )
            self.assertEqual(manifest["candidate_count"], 0)
            self.assertEqual(snapshot, base_snapshot)
            pub = auto.prepare_publish_candidate(
                ws, None, None, tmp / "empty-pub",
                expected_base_sha=base_sha,
                candidate_packages=[package],
            )
            self.assertEqual(pub["base_total_sources"], 211)
            self.assertEqual(pub["tested_existing_count"], 211)
            self.assertEqual(pub["tested_candidate_count"], 0)
            self.assertEqual(pub["candidate_accepted_total"], 0)
            self.assertEqual(pub["total_sources"], 211)
            self.assertIsNotNone(pub["candidate_summary"])
            self.assertEqual(pub["candidate_summary"]["accepted_total"], 0)
            self.assertEqual(pub["candidate_summary"]["dropped_total"], 0)
            self.assertEqual((ws / candidates.DEFAULT_EXPORT).read_bytes(), default_before)


class TrialAndGrowthTests(unittest.TestCase):
    def test_two_round_list_growth_keeps_single_run_publish_and_checks_dynamic(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws = fixture_workspace(tmp)
            base_path = ws / auto.FULL_SNAPSHOT
            base_sha = hashlib.sha256(base_path.read_bytes()).hexdigest()
            base_snapshot = json.loads(base_path.read_text("utf-8"))
            default_before = (ws / candidates.DEFAULT_EXPORT).read_bytes()
            source_dir, _, _, _, _, _, _ = build_daily_source(ws, tmp, tag="round1")
            package, cand_snapshot, manifest, _, _ = make_single_run_package(
                ws, tmp, "round1", source_dir, kind="daily"
            )
            self.assertEqual(manifest["candidate_count"], 38)
            out1 = tmp / "round1-pub"
            pub1 = auto.prepare_publish_candidate(
                ws, None, None, out1,
                expected_base_sha=base_sha,
                candidate_packages=[package],
            )
            self.assertEqual(pub1["base_total_sources"], 211)
            self.assertEqual(pub1["tested_existing_count"], 211)
            self.assertEqual(pub1["tested_candidate_count"], 38)
            self.assertEqual(pub1["total_sources"], 249)
            self.assertEqual(pub1["candidate_summary"]["accepted_total"], 38)
            auto.apply_prepared_candidate(out1, ws)
            round1_sha = hashlib.sha256(base_path.read_bytes()).hexdigest()
            self.assertEqual(round1_sha, pub1["snapshot_sha256_after"])
            self.assertEqual((ws / candidates.DEFAULT_EXPORT).read_bytes(), default_before)

            # Round 2: next full run on the grown 249-entry list; all default
            # sources are already existing sites, so zero new candidates still
            # runs and publishes the existing snapshot without 211/195 hardcode.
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
            source2, _, _, _, _, _, _ = build_daily_source(ws, tmp, tag="round2")
            pkg2, snap2, manifest2, _, _ = make_single_run_package(
                ws, tmp, "round2", source2, kind="daily"
            )
            self.assertEqual(manifest2["candidate_count"], 0)
            self.assertEqual(snap2, grown)
            out2 = tmp / "round2-pub"
            pub2 = auto.prepare_publish_candidate(
                ws, None, None, out2,
                expected_base_sha=round1_sha,
                candidate_packages=[pkg2],
            )
            self.assertEqual(pub2["base_total_sources"], 249)
            self.assertEqual(pub2["tested_existing_count"], 249)
            self.assertEqual(pub2["tested_candidate_count"], 0)
            self.assertEqual(pub2["total_sources"], 249)
            self.assertEqual(pub2["rejected_sources"], 16)
            self.assertEqual(pub2["candidate_summary"]["accepted_total"], 0)
            auto.apply_prepared_candidate(out2, ws)
            self.assertEqual((ws / candidates.DEFAULT_EXPORT).read_bytes(), default_before)
            # check_output snapshot validation also handles the grown list.
            sys.path.insert(0, str(ROOT / "tools"))
            from check_output import check_snapshot
            checked = check_snapshot(ws)
            self.assertEqual(checked["count"], 249)
            self.assertEqual(checked["errors"], [])

    def test_default_artifacts_must_be_complete_and_consistent(self):
        result = candidates.verify_default_artifacts(ROOT, ROOT)
        self.assertTrue(result["complete"])
        live_default = json.loads((ROOT / candidates.DEFAULT_EXPORT).read_text("utf-8"))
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
        with tempfile.TemporaryDirectory() as td:
            ws = fixture_workspace(td)
            meta_path = ws / "dist/legado-free-text-sources.meta.json"
            meta = json.loads(meta_path.read_text("utf-8"))
            meta["items"][0]["source_url"] = (
                "https://feed-user:feed-pass@feed.example/list.json"
                "?token=SOURCE_SENTINEL#FRAG_SENTINEL"
            )
            write_json(meta_path, meta)
            with self.assertRaisesRegex(ValueError, "DEFAULT_ARTIFACT_SENSITIVE_URL"):
                candidates.verify_default_artifacts(ws, ws)
        with tempfile.TemporaryDirectory() as td:
            ws = fixture_workspace(td)
            feeds_path = ws / "reports/public_feeds.json"
            feeds = json.loads(feeds_path.read_text("utf-8"))
            feeds["feeds"][0]["url"] = (
                "https://feed-user:feed-pass@feed.example/list.json"
                "?token=FEED_SENTINEL#FRAG_SENTINEL"
            )
            write_json(feeds_path, feeds)
            with self.assertRaisesRegex(ValueError, "DEFAULT_ARTIFACT_SENSITIVE_URL"):
                candidates.verify_default_artifacts(ws, ws)

    def test_publish_prepare_cli_with_single_daily_candidate_package(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws = fixture_workspace(tmp)
            base_sha = hashlib.sha256((ws / auto.FULL_SNAPSHOT).read_bytes()).hexdigest()
            source_dir, _, _, _, _, _, _ = build_daily_source(ws, tmp)
            base_len = len(json.loads((ws / auto.FULL_SNAPSHOT).read_text("utf-8")))
            package, _, _, _, _ = make_single_run_package(
                ws, tmp, "cli", source_dir, kind="daily",
                fail_candidate_indices={base_len},
            )
            out = tmp / "prepared"
            proc = subprocess.run(
                [
                    sys.executable, "-B", "-X", "utf8", "tools/legado_automation.py", "publish-prepare",
                    "--base-dir", str(ws),
                    "--out-dir", str(out),
                    "--expected-base-sha", base_sha,
                    "--candidate-results", str(package["results"]),
                    "--candidate-gate", str(package["gate"]),
                    "--candidate-manifest", str(package["manifest"]),
                    "--candidate-source-export", str(package["source_export"]),
                    "--candidate-source-meta", str(package["source_meta"]),
                    "--candidate-kind", "daily",
                ],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True,
            )
            data = json.loads((out / "publish-manifest.json").read_text("utf-8"))
            self.assertEqual(data["base_total_sources"], 211)
            self.assertEqual(data["tested_existing_count"], 211)
            self.assertEqual(data["tested_candidate_count"], 38)
            self.assertEqual(data["total_sources"], 211 + 37)
            self.assertEqual(data["candidate_summary"]["accepted_total"], 37)
            self.assertEqual(data["candidate_summary"]["dropped_total"], 1)
            self.assertEqual(
                data["candidate_summary"]["packages"][0]["dropped"][0]["reason"],
                "READING_NOT_PASS",
            )
            prepared = json.loads((out / auto.FULL_SNAPSHOT).read_text("utf-8"))
            self.assertEqual(len(prepared), 211 + 37)
            readme = (out / auto.FULL_README).read_text("utf-8")
            self.assertIn("本周/月度候选增入：37 条", readme)
            self.assertIn("当日单次实测存量 211 条、候选 38 条，丢弃 1 条", readme)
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

    def test_merge_sources_and_recover_history_cli_outputs_sanitized(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws = fixture_workspace(tmp)
            recovery_report = tmp / "recovery.json"
            history_dir = tmp / "history-source"
            proc = subprocess.run(
                [
                    sys.executable, "-B", "-X", "utf8", "tools/legado_candidates.py", "recover-history",
                    "--base-dir", str(ws),
                    "--base-snapshot", str(ws / auto.FULL_SNAPSHOT),
                    "--default-export", str(ws / candidates.DEFAULT_EXPORT),
                    "--default-meta", str(ws / candidates.DEFAULT_META),
                    "--output-dir", str(history_dir),
                    "--report", str(recovery_report),
                ],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True,
            )
            recovery = json.loads(recovery_report.read_text("utf-8"))
            self.assertFalse(recovery["repo_git_available"])
            self.assertEqual(recovery["historical_recovered_source_rows"], 0)
            self.assertNotIn("http", proc.stdout)
            out_dir = tmp / "merged"
            manifest = tmp / "merged.json"
            proc = subprocess.run(
                [
                    sys.executable, "-B", "-X", "utf8", "tools/legado_candidates.py", "merge-sources",
                    "--output-dir", str(out_dir), "--manifest", str(manifest),
                    "--source-kind", "weekly",
                    "--source-export", str(ws / candidates.DEFAULT_EXPORT),
                    "--source-meta", str(ws / candidates.DEFAULT_META),
                    "--source-kind", "history",
                    "--source-export", str(history_dir / "export.json"),
                    "--source-meta", str(history_dir / "meta.json"),
                ],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True,
            )
            data = json.loads(manifest.read_text("utf-8"))
            self.assertEqual(data["combined_source_total"], 86)
            self.assertEqual(data["exact_duplicates_merged"], 86)
            self.assertEqual(data["origin_counts"], {"history": 86, "weekly": 86})
            self.assertEqual(json.loads((out_dir / "export.json").read_text("utf-8")), json.loads((ws / candidates.DEFAULT_EXPORT).read_text("utf-8")))
            self.assertNotIn("http", proc.stdout)


if __name__ == "__main__":
    unittest.main()
