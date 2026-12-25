import contextlib
import copy
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import md3_pilot  # noqa: E402
import legado_candidates  # noqa: E402
import legado_full  # noqa: E402

CURRENT_SNAPSHOT = ROOT / "dist" / "refresh-20261220" / "legado-free-text-sources.json"
CURRENT_CHECKSUM = ROOT / "dist" / "refresh-20261220" / "SHA256SUMS.txt"
# Fixed regression uses an immutable copy of the originally delivered 211-entry
# catalogue.  The in-repo snapshot may grow after future verified additions;
# dynamic tests below use CURRENT_SNAPSHOT and derive counts from the file.
SNAPSHOT = ROOT / "tests" / "fixtures" / "legado-211-baseline.json"
CHECKSUM = ROOT / "tests" / "fixtures" / "legado-211-baseline.SHA256SUMS.txt"
FULL_WORKFLOW = ROOT / ".github" / "workflows" / "legado-full.yml"
WORKFLOW = ROOT / ".github" / "workflows" / "legado-pilot.yml"
EMU_SCRIPT = ROOT / "ci" / "md3-pilot" / "run-emulator-pilot.sh"
KOTLIN = ROOT / "ci" / "md3-pilot" / "LegadoPilotInstrumentedTest.kt"
COMMIT = "8cd66ced42bb8452ae811859b49bcd8c62be4049"


def source(url="https://alpha.book.org", search="/s?q={{key}}", explore="", **extra):
    result = {
        "bookSourceName": "fixture",
        "bookSourceUrl": url,
        "bookSourceType": 0,
        "enabled": True,
        "searchUrl": search,
        "exploreUrl": explore,
        "ruleSearch": {"bookList": "li", "name": "a@text", "bookUrl": "a@href"},
        "ruleToc": {"chapterList": "li", "chapterName": "a@text", "chapterUrl": "a@href"},
        "ruleContent": {"content": "div@text"},
    }
    result.update(extra)
    return result


def eligible_static(index):
    item = source(f"https://static{index}.book.org")
    item["bookSourceGroup"] = [
        "", "小说,书源", "已有，分组", "已有网络可达,保持", "",
    ][index % 5]
    return item


def eligible_js(index):
    item = source(
        f"https://js{index}.book.org",
        search="/search?q={{key}}&token={{String(3+4)}}",
    )
    item["bookSourceGroup"] = "JS分组" if index % 2 else ""
    return item


def eligible_webview_explore(index, path_json="/e"):
    item = source(
        f"https://web{index}.book.org",
        search="",
        explore=json.dumps([{"title": "all", "url": f"{path_json},{{\"webView\":true}}"}]),
        ruleExplore={"bookList": "li", "name": "h2@text", "bookUrl": "a@href"},
    )
    item["bookSourceGroup"] = "WEB分组"
    return item


def rejected_credentials():
    return source(
        "https://cred.book.org",
        header='{"Authorization":"Bearer SYNTHETIC_CREDENTIAL_VALUE"}',
        bookSourceGroup="原分组",
    )


def rejected_entry():
    return source("https://entry.book.org", search="/search,{'body':'x'}")


def rejected_ambiguous():
    item = source("https://amb.book.org")
    item["ruleToc"] = {
        "chapterList": "li", "chapterName": "a@text",
        "chapterUrl": "href##$##,{'webView': true}",
    }
    return item


def search_attempt(number=1, outcome="RESULTS", response_obtained=None, http_status=200,
                   http_status_known=None, response_length_bytes=2048,
                   interception="NONE", error_kind="NONE"):
    if response_obtained is None:
        response_obtained = outcome != "NO_RESPONSE"
    if not response_obtained:
        http_status = None
        http_status_known = False
        response_length_bytes = None
        interception = "NONE"
        if error_kind == "NONE":
            error_kind = "TIMEOUT"
    elif http_status_known is None:
        http_status_known = http_status is not None
    return {
        "attempt": number,
        "outcome": outcome,
        "response_obtained": response_obtained,
        "http_status_known": http_status_known,
        "http_status": http_status,
        "response_length_bytes": response_length_bytes,
        "response_length_unit": "utf8_bytes",
        "interception": interception,
        "error_kind": error_kind,
    }


def search_diag(*attempts, retry="NOT_ATTEMPTED"):
    return {"attempts": list(attempts), "retry": retry}


def make_case(item, kind="PASS"):
    planned_entry = item["entry"]
    planned_mode = item["mode"]
    actual_mode = planned_mode
    observed = [planned_mode]
    verification = "VERIFIED"
    path_verified = True
    status = "PASS"
    classification = "OK"
    stage = "content"
    extra = {}
    diagnostics = None
    if planned_entry == "search":
        diagnostics = search_diag(search_attempt())
    if kind == "PASS":
        extra.update({
            "chapter_count": 20,
            "chapter_positions": ["early", "mid", "late"],
            "content_quality": {"early": "GOOD", "mid": "GOOD", "late": "GOOD"},
        })
    elif kind == "TIMEOUT":
        status, classification, stage = "FAIL", "TIMEOUT", planned_entry
        if planned_entry == "search":
            diagnostics = search_diag(
                search_attempt(outcome="NO_RESPONSE", response_obtained=False)
            )
    elif kind == "DNS_ERROR":
        status, classification, stage = "FAIL", "DNS_ERROR", planned_entry
        if planned_entry == "search":
            diagnostics = search_diag(search_attempt(
                outcome="NO_RESPONSE", response_obtained=False, error_kind="DNS_ERROR"
            ))
    elif kind == "NETWORK_ERROR":
        status, classification, stage = "FAIL", "NETWORK_ERROR", planned_entry
        if planned_entry == "search":
            diagnostics = search_diag(search_attempt(
                outcome="NO_RESPONSE", response_obtained=False, error_kind="IO_ERROR"
            ))
    elif kind == "EMPTY_AFTER_RETRY":
        status, classification, stage = "FAIL", "SEARCH_EMPTY_AFTER_RETRY", "search"
        diagnostics = search_diag(
            search_attempt(1, outcome="EMPTY_RESULT"),
            search_attempt(2, outcome="EMPTY_RESULT"),
            retry="DIFFERENT_KEYWORD",
        )
    elif kind == "HTTP_403":
        status, classification, stage = "FAIL", "SEARCH_HTTP_ERROR", "search"
        diagnostics = search_diag(search_attempt(outcome="HTTP_ERROR", http_status=403))
    elif kind == "INTERCEPTED":
        status, classification, stage = "FAIL", "SEARCH_INTERCEPTED", "search"
        diagnostics = search_diag(search_attempt(
            outcome="INTERCEPTED", http_status=403, interception="ACCESS_DENIED"
        ))
    elif kind == "RATE_LIMITED":
        status, classification, stage = "FAIL", "SEARCH_RATE_LIMITED", "search"
        diagnostics = search_diag(search_attempt(
            outcome="RATE_LIMITED", http_status=429, interception="RATE_LIMITED"
        ))
    elif kind == "STATUS_UNKNOWN":
        status, classification, stage = "FAIL", "SEARCH_STATUS_UNKNOWN", "search"
        diagnostics = search_diag(search_attempt(
            outcome="STATUS_UNKNOWN", http_status=None, http_status_known=False,
            response_length_bytes=777,
        ))
    elif kind == "DIAGNOSTIC_MISSING":
        status, classification, stage = "FAIL", "SEARCH_DIAGNOSTIC_MISSING", "search"
        diagnostics = search_diag()
    elif kind == "DIAGNOSTIC_INCOMPLETE":
        status, classification, stage = "FAIL", "SEARCH_DIAGNOSTIC_INCOMPLETE", "search"
        diagnostics = search_diag(
            search_attempt(1, outcome="EMPTY_RESULT"), retry="DIFFERENT_KEYWORD"
        )
    elif kind == "QUALITY_LOW":
        status, classification, stage = "FAIL", "CONTENT_QUALITY_LOW", "content"
        extra.update({
            "chapter_count": 20,
            "chapter_positions": ["early", "mid", "late"],
            "content_quality": {"early": "GOOD", "mid": "GOOD", "late": "SHORT"},
        })
    elif kind == "CONTENT_EMPTY":
        status, classification, stage = "FAIL", "CONTENT_EMPTY", "content"
    elif kind == "TOC_TOO_SHORT":
        status, classification, stage = "FAIL", "TOC_TOO_SHORT", "toc"
    elif kind == "RESULTS_UNKNOWN_STATUS":
        status, classification, stage = "FAIL", "RULE_ERROR", "detail"
        diagnostics = search_diag(search_attempt(
            outcome="RESULTS", http_status=None, http_status_known=False,
            response_length_bytes=500,
        ))
    elif kind == "EXPLORE_EMPTY":
        status, classification, stage = "FAIL", "EXPLORE_EMPTY", "explore"
    elif kind == "UNVERIFIED":
        status, classification, stage = "UNVERIFIED", "PATH_UNVERIFIED", planned_entry
        verification, path_verified = "UNVERIFIED", False
        actual_mode = "js" if planned_mode == "static" else "static"
        observed = [actual_mode]
    elif kind == "CANCELLED":
        status, classification, stage = "FAIL", "CANCELLED", planned_entry
        if planned_entry == "search":
            diagnostics = search_diag(search_attempt(
                outcome="RESULT_UNKNOWN", http_status=200
            ))
    elif kind == "ENGINE_ERROR":
        status, classification, stage = "FAIL", "ENGINE_ERROR_IllegalStateException", planned_entry
        if planned_entry == "search":
            diagnostics = search_diag(search_attempt(
                outcome="RESULT_UNKNOWN", http_status=200
            ))
    else:
        raise AssertionError(f"unknown fixture kind: {kind}")
    case = {
        "id": item["id"],
        "kind": "sample",
        "planned_entry": planned_entry,
        "planned_mode": planned_mode,
        "entry": planned_entry,
        "mode": actual_mode,
        "observed_modes": observed,
        "verification": verification,
        "path_verified": path_verified,
        "status": status,
        "classification": classification,
        "stage": stage,
        "duration_ms": 100,
    }
    if diagnostics is not None and planned_entry == "search":
        case["search_diagnostics"] = diagnostics
    case.update(extra)
    return case


def batch_summary(plan, batch_id, kinds=None):
    batch_plan = legado_full.batch_plan_for(plan, batch_id)
    items = batch_plan["samples"]
    if kinds is None:
        kinds = ["PASS"] * len(items)
    if isinstance(kinds, str):
        kinds = [kinds] * len(items)
    assert len(kinds) == len(items)
    cases = [make_case(item, kind) for item, kind in zip(items, kinds)]
    return {
        "schema_version": 2,
        "phase": "external",
        "generated_at": "2026-12-24T00:00:00Z",
        "upstream_commit": COMMIT,
        "device": {
            "sdk_int": 35,
            "webview_package": "com.google.android.webview",
            "webview_version": "1",
        },
        "isolation": {
            "external_mode": True,
            "system_proxy_direct": True,
            "host_canary_blocked": True,
            "network_policy_verified": True,
        },
        "batch_id": batch_id,
        "summary": {
            "sample_total": len(cases),
            "sample_passed": sum(1 for c in cases if c["status"] == "PASS"),
            "sample_failed": sum(1 for c in cases if c["status"] == "FAIL"),
            "sample_verified": sum(1 for c in cases if c["path_verified"] is True),
            "sample_unverified": sum(1 for c in cases if c["path_verified"] is False),
        },
        "only_summary_no_content": True,
        "cases": cases,
    }


def synthetic_snapshot():
    return [
        eligible_static(0),
        eligible_static(1),
        eligible_js(0),
        eligible_webview_explore(0),
        rejected_credentials(),
        eligible_static(2),
        eligible_static(3),
        rejected_entry(),
        rejected_ambiguous(),
    ]


def plan_and_summaries_for(snapshot, batch_size=2, kinds_by_batch=None):
    sha = hashlib.sha256(legado_full._json_bytes(snapshot)).hexdigest()
    plan = legado_full.build_full_plan(snapshot, sha, batch_size=batch_size)
    summaries = {}
    for batch in plan["batches"]:
        batch_id = batch["batch_id"]
        kinds = (kinds_by_batch or {}).get(batch_id)
        summaries[batch_id] = batch_summary(plan, batch_id, kinds)
    return snapshot, sha, plan, summaries


def synthetic_plan_and_summaries(batch_size=2, kinds_by_batch=None):
    return plan_and_summaries_for(
        synthetic_snapshot(), batch_size=batch_size, kinds_by_batch=kinds_by_batch
    )


class FullPlanTests(unittest.TestCase):
    def test_dynamic_current_snapshot_plan_uses_file_length_and_invariants(self):
        # This test intentionally has no 211/195/16 constants: it must remain
        # valid after the real complete snapshot grows in a publish round.
        raw = CURRENT_SNAPSHOT.read_bytes()
        expected_sha = hashlib.sha256(raw).hexdigest()
        self.assertEqual(expected_sha, CURRENT_CHECKSUM.read_text("utf-8").split()[0])
        snapshot = json.loads(raw.decode("utf-8"))
        plan = legado_full.build_full_plan(snapshot, expected_sha)
        self.assertGreaterEqual(plan["total_sources"], 211)
        self.assertEqual(plan["total_sources"], len(snapshot))
        self.assertEqual(plan["eligible_sources"] + plan["rejected_sources"], len(snapshot))
        self.assertEqual(len(plan["batches"]), plan["batch_count"])
        self.assertEqual(len(plan["batches"]), (plan["eligible_sources"] + 19) // 20)
        counts = [batch["sample_count"] for batch in plan["batches"]]
        if counts:
            self.assertTrue(all(count == 20 for count in counts[:-1]))
            self.assertTrue(1 <= counts[-1] <= 20)
        indices = []
        for batch in plan["batches"]:
            self.assertEqual(batch["timeout_seconds"], batch["sample_count"] * 90 + 120)
            for sample in batch["samples"]:
                indices.append(sample["snapshot_index"])
        rejected = [item["snapshot_index"] for item in plan["rejected"]]
        self.assertEqual(sorted(indices + rejected), list(range(len(snapshot))))
        self.assertEqual(len(set(indices + rejected)), len(snapshot))
        self.assertEqual(plan["rejected_sources"], len(rejected))

    def test_real_snapshot_plan_counts_batches_eligibility_and_rejections(self):
        expected_sha = CHECKSUM.read_text("utf-8").split()[0]
        raw = SNAPSHOT.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), expected_sha)
        snapshot = json.loads(raw.decode("utf-8"))
        plan = legado_full.build_full_plan(snapshot, expected_sha)
        self.assertEqual(plan["total_sources"], 211)
        self.assertEqual(plan["eligible_sources"], 195)
        self.assertEqual(plan["rejected_sources"], 16)
        self.assertEqual(plan["batch_count"], 10)
        self.assertEqual(
            [batch["sample_count"] for batch in plan["batches"]],
            [20, 20, 20, 20, 20, 20, 20, 20, 20, 15],
        )
        self.assertEqual(plan["batches"][0]["timeout_seconds"], 20 * 90 + 120)
        self.assertEqual(plan["batches"][-1]["timeout_seconds"], 15 * 90 + 120)
        indices = []
        modes = []
        entries = []
        for batch in plan["batches"]:
            for sample in batch["samples"]:
                indices.append(sample["snapshot_index"])
                modes.append(sample["mode"])
                entries.append(sample["entry"])
        rejected_indices = [item["snapshot_index"] for item in plan["rejected"]]
        all_indices = indices + rejected_indices
        self.assertEqual(len(all_indices), 211)
        self.assertEqual(len(set(all_indices)), 211)
        self.assertEqual(set(all_indices), set(range(211)))
        self.assertEqual(
            (modes.count("static"), modes.count("js"), modes.count("webview")),
            (138, 54, 3),
        )
        self.assertEqual(
            (entries.count("search"), entries.count("explore")), (191, 4)
        )
        self.assertEqual(
            set(rejected_indices),
            {6, 15, 21, 26, 36, 63, 112, 118, 140, 141, 149, 155, 156, 162, 164, 178},
        )
        by_index = {item["snapshot_index"]: item["reason_codes"] for item in plan["rejected"]}
        credential_indices = [
            index for index, codes in by_index.items()
            if any(code.startswith("CREDENTIALS_") for code in codes)
        ]
        self.assertEqual(len(credential_indices), 14)
        self.assertEqual(by_index[15], ["ENTRY_URL_OPTIONS_MALFORMED"])
        self.assertEqual(by_index[118], ["AMBIGUOUS_RULE_TOC"])
        serialized = json.dumps(plan, ensure_ascii=False)
        self.assertNotIn("http://", serialized)
        self.assertNotIn("https://", serialized)
        self.assertNotIn("bookSourceName", serialized)
        self.assertNotIn("bookSourceUrl", serialized)
        self.assertNotIn("ruleSearch", serialized)
        self.assertNotIn("Bearer", serialized)
        self.assertEqual(
            legado_full.verify_plan_against_snapshot(plan, snapshot, expected_sha),
            plan,
        )
        tampered = copy.deepcopy(plan)
        tampered["batches"][0]["timeout_seconds"] = 1
        with self.assertRaises(ValueError):
            legado_full.verify_plan_against_snapshot(tampered, snapshot, expected_sha)
        with self.assertRaises(ValueError):
            legado_full.verify_plan_against_snapshot(plan, snapshot, "0" * 64)

    def test_device_plan_sets_missing_cookie_jar_false_without_mutating_snapshot(self):
        raw = SNAPSHOT.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        snapshot = json.loads(raw.decode("utf-8"))
        original = copy.deepcopy(snapshot)
        plan = legado_full.build_full_plan(snapshot, sha)
        eligible_indices = [
            sample["snapshot_index"]
            for batch in plan["batches"]
            for sample in batch["samples"]
        ]
        missing_cookie_jar = [
            index for index in eligible_indices
            if "enabledCookieJar" not in snapshot[index]
        ]
        self.assertEqual(
            missing_cookie_jar,
            [2, 23, 30, 46, 47, 49, 94, 121, 134, 154, 169, 197, 207],
        )
        device_sources = []
        for batch in plan["batches"]:
            samples = legado_full.batch_samples_for(
                plan, snapshot, sha, batch["batch_id"]
            )
            self.assertEqual(len(samples), batch["sample_count"])
            device_sources.extend(samples)
        self.assertEqual(len(device_sources), 195)
        # Every device-plan copy explicitly disables the cookie jar, including
        # the 13 sources whose snapshot field is absent and would otherwise take
        # the official BookSource.kt default true.
        for sample in device_sources:
            source_copy = sample["source"]
            self.assertIs(source_copy["enabledCookieJar"], False)
        self.assertEqual(snapshot, original)
        self.assertEqual(
            [index for index, item in enumerate(snapshot) if "enabledCookieJar" not in item],
            missing_cookie_jar,
        )
        self.assertEqual(hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest(), sha)
        # Explicit true is still rejected and never receives a device copy.
        explicit_true = source(
            "https://cookie-true.book.org", enabledCookieJar=True
        )
        self.assertFalse(md3_pilot._eligible(explicit_true))
        self.assertIn(
            "CREDENTIALS_COOKIE_JAR",
            legado_full.rejection_reasons(explicit_true),
        )
        explicit_false = source(
            "https://cookie-false.book.org", enabledCookieJar=False
        )
        explicit_missing = source("https://cookie-missing.book.org")
        self.assertTrue(md3_pilot._eligible(explicit_false))
        self.assertTrue(md3_pilot._eligible(explicit_missing))
        mini_snapshot = [explicit_false, explicit_missing]
        mini_sha = hashlib.sha256(legado_full._json_bytes(mini_snapshot)).hexdigest()
        mini_plan = legado_full.build_full_plan(
            mini_snapshot, mini_sha, batch_size=2
        )
        mini_samples = legado_full.batch_samples_for(
            mini_plan, mini_snapshot, mini_sha, mini_plan["batches"][0]["batch_id"]
        )
        self.assertIs(mini_samples[0]["source"]["enabledCookieJar"], False)
        self.assertIs(mini_samples[1]["source"]["enabledCookieJar"], False)
        self.assertNotIn("enabledCookieJar", mini_snapshot[1])
        self.assertIs(mini_snapshot[0]["enabledCookieJar"], False)

    def test_plan_cli_is_sanitized_and_batch_views_bind_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan_path = root / "full-plan.json"
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = legado_full.main([
                    "plan", "--snapshot", str(SNAPSHOT), "--seed", "20261224",
                    "--batch-size", "10", "--expect-total", "211",
                    "--expect-eligible", "195", "--expect-rejected", "16",
                    "--output", str(plan_path),
                ])
            self.assertEqual(code, 0)
            summary = json.loads(stdout.getvalue())
            self.assertEqual(summary["batch_count"], 20)
            self.assertEqual(summary["eligible_sources"], 195)
            plan_text = plan_path.read_text("utf-8")
            self.assertNotIn("http://", plan_text)
            self.assertNotIn("https://", plan_text)
            self.assertNotIn("bookSourceUrl", plan_text)

            select = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(ROOT / "tools" / "legado_full.py"),
                 "batch-list", "--plan", str(plan_path), "--snapshot", str(SNAPSHOT)],
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(select.returncode, 0, select.stderr)
            ids = select.stdout.strip().splitlines()
            self.assertEqual(ids[0], "batch_001")
            self.assertEqual(ids[-1], "batch_020")
            self.assertEqual(len(ids), 20)

            subset = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(ROOT / "tools" / "legado_full.py"),
                 "batch-list", "--plan", str(plan_path), "--snapshot", str(SNAPSHOT),
                 "--select", "batch_020,batch_003"],
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(subset.returncode, 0, subset.stderr)
            self.assertEqual(subset.stdout.strip().splitlines(), ["batch_003", "batch_020"])
            for bad in ("batch_999", "batch_003,batch_003", "../batch_001", "batch_1"):
                bad_run = subprocess.run(
                    [sys.executable, "-X", "utf8", "-B", str(ROOT / "tools" / "legado_full.py"),
                     "batch-list", "--plan", str(plan_path), "--snapshot", str(SNAPSHOT),
                     "--select", bad],
                    capture_output=True, text=True, encoding="utf-8", check=False,
                )
                self.assertEqual(bad_run.returncode, 1)

            batch_plan_path = root / "batch-plan.json"
            batch_samples_path = root / "batch-samples.json"
            for command, output in (
                ("batch-plan", batch_plan_path),
                ("batch-samples", batch_samples_path),
            ):
                cli = subprocess.run(
                    [sys.executable, "-X", "utf8", "-B", str(ROOT / "tools" / "legado_full.py"),
                     command, "--plan", str(plan_path), "--snapshot", str(SNAPSHOT),
                     "--batch-id", "batch_020", "--output", str(output)],
                    capture_output=True, text=True, encoding="utf-8", check=False,
                )
                self.assertEqual(cli.returncode, 0, cli.stderr)
            batch_plan = json.loads(batch_plan_path.read_text("utf-8"))
            self.assertEqual(batch_plan["selected"], 5)
            self.assertEqual(
                batch_plan["samples"],
                [
                    {"id": f"sample_{i}", "mode": sample["mode"], "entry": sample["entry"]}
                    for i, sample in enumerate(
                        legado_full.build_full_plan(
                            json.loads(SNAPSHOT.read_text("utf-8")),
                            legado_full._read_snapshot(SNAPSHOT)[1],
                            batch_size=10,
                        )["batches"][-1]["samples"],
                        1,
                    )
                ],
            )
            self.assertNotIn("http", batch_plan_path.read_text("utf-8"))
            batch_samples = json.loads(batch_samples_path.read_text("utf-8"))
            self.assertEqual(len(batch_samples), 5)
            self.assertTrue(all("source" in item for item in batch_samples))
            self.assertTrue(batch_samples[0]["source"]["bookSourceUrl"].startswith("http"))

            meta = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(ROOT / "tools" / "legado_full.py"),
                 "batch-meta", "--plan", str(plan_path), "--snapshot", str(SNAPSHOT),
                 "--batch-id", "batch_001"],
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(meta.returncode, 0, meta.stderr)
            self.assertEqual(meta.stdout.strip(), "10 1020")

            mismatch = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(ROOT / "tools" / "legado_full.py"),
                 "plan", "--snapshot", str(SNAPSHOT), "--expect-total", "210",
                 "--output", str(root / "bad.json")],
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(mismatch.returncode, 1)
            self.assertFalse((root / "bad.json").exists())


class FullAggregateAndMappingTests(unittest.TestCase):
    def test_network_verdict_mapping_is_evidence_based_and_separates_reading(self):
        base = {"kind": "sample", "planned_entry": "search", "planned_mode": "static",
                "entry": "search", "mode": "static", "observed_modes": ["static"],
                "verification": "VERIFIED", "path_verified": True, "stage": "search"}
        pass_case = {**base, "status": "PASS", "classification": "OK",
                     "search_diagnostics": search_diag(search_attempt())}
        self.assertEqual(legado_full.network_verdict(pass_case), ("网络可达", "READING_OK"))
        empty = {**base, "status": "FAIL", "classification": "SEARCH_EMPTY_AFTER_RETRY",
                 "search_diagnostics": search_diag(
                     search_attempt(1, outcome="EMPTY_RESULT"),
                     search_attempt(2, outcome="EMPTY_RESULT"),
                     retry="DIFFERENT_KEYWORD",
                 )}
        self.assertEqual(
            legado_full.network_verdict(empty),
            ("网络可达", "HTTP_2XX_SEARCH_EMPTY_READING_FAILED"),
        )
        for attempt in (
            search_attempt(outcome="HTTP_ERROR", http_status=403),
            search_attempt(outcome="HTTP_ERROR", http_status=503),
            search_attempt(outcome="INTERCEPTED", http_status=403,
                            interception="ACCESS_DENIED"),
            search_attempt(outcome="RATE_LIMITED", http_status=429,
                            interception="RATE_LIMITED"),
            search_attempt(outcome="NO_RESPONSE", response_obtained=False,
                            error_kind="TIMEOUT"),
        ):
            case = {**base, "status": "FAIL", "classification": "RULE_ERROR",
                    "search_diagnostics": search_diag(attempt)}
            verdict, reason = legado_full.network_verdict(case)
            if attempt["outcome"] == "HTTP_ERROR":
                self.assertEqual(verdict, "网络异常")
                self.assertEqual(reason, f"HTTP_STATUS_{attempt['http_status']}")
            elif attempt["outcome"] == "NO_RESPONSE":
                self.assertEqual((verdict, reason), ("网络异常", "NETWORK_ERROR_TIMEOUT"))
            elif attempt["outcome"] == "RATE_LIMITED":
                self.assertEqual((verdict, reason), ("网络异常", "RATE_LIMITED"))
            else:
                self.assertEqual((verdict, reason), ("网络异常", "INTERCEPTED_ACCESS_DENIED"))
        for classification, expected_reason in (
            ("TIMEOUT", "NETWORK_ERROR_TIMEOUT"),
            ("DNS_ERROR", "NETWORK_ERROR_DNS_ERROR"),
            ("TLS_ERROR", "NETWORK_ERROR_TLS_ERROR"),
            ("CONNECT_ERROR", "NETWORK_ERROR_CONNECT_ERROR"),
            ("NETWORK_ERROR", "NETWORK_ERROR_NETWORK_ERROR"),
        ):
            case = {**base, "status": "FAIL", "classification": classification,
                    "search_diagnostics": search_diag(search_attempt(
                        outcome="NO_RESPONSE", response_obtained=False,
                        error_kind="OTHER",
                    ))}
            self.assertEqual(
                legado_full.network_verdict(case),
                ("网络异常", expected_reason),
            )
        self.assertEqual(
            legado_full.network_verdict({
                **base, "status": "FAIL", "classification": "CONTENT_QUALITY_LOW",
                "stage": "content", "search_diagnostics": search_diag(search_attempt()),
            }),
            ("网络可达", "READING_QUALITY_LOW"),
        )
        self.assertEqual(
            legado_full.network_verdict({
                **base, "status": "FAIL", "classification": "CONTENT_EMPTY",
                "stage": "content", "search_diagnostics": search_diag(search_attempt()),
            }),
            ("网络可达", "HTTP_2XX_RESULTS_READING_FAILED"),
        )
        for classification in (
            "PATH_UNVERIFIED", "SEARCH_DIAGNOSTIC_MISSING",
            "SEARCH_DIAGNOSTIC_INCOMPLETE", "SEARCH_STATUS_UNKNOWN",
            "CANCELLED", "ASSERTION_MISMATCH", "ENGINE_ERROR_X",
        ):
            status = "UNVERIFIED" if classification == "PATH_UNVERIFIED" else "FAIL"
            case = {**base, "status": status, "classification": classification,
                    "search_diagnostics": search_diag(search_attempt(
                        outcome="RESULT_UNKNOWN", http_status=200
                    ))}
            verdict, reason = legado_full.network_verdict(case)
            self.assertIsNone(verdict)
            self.assertTrue(reason)
        unknown_results = {
            **base, "status": "FAIL", "classification": "RULE_ERROR", "stage": "detail",
            "search_diagnostics": search_diag(search_attempt(
                outcome="RESULTS", http_status=None, http_status_known=False,
                response_length_bytes=10,
            )),
        }
        self.assertEqual(
            legado_full.network_verdict(unknown_results),
            (None, "RESULTS_STATUS_UNKNOWN"),
        )
        explore_empty = {
            **base, "planned_entry": "explore", "planned_mode": "webview",
            "entry": "explore", "mode": "webview", "observed_modes": ["webview"],
            "stage": "explore", "status": "FAIL", "classification": "EXPLORE_EMPTY",
        }
        self.assertEqual(
            legado_full.network_verdict(explore_empty),
            (None, "NO_NETWORK_DIAGNOSTIC_EXPLORE"),
        )
        self.assertNotIn("search_diagnostics", explore_empty)

    def test_all_batches_mixed_results_aggregate_and_last_batch(self):
        snapshot, sha, plan, summaries = synthetic_plan_and_summaries(batch_size=2)
        self.assertEqual(plan["total_sources"], 9)
        self.assertEqual(plan["eligible_sources"], 6)
        self.assertEqual(plan["rejected_sources"], 3)
        self.assertEqual([b["sample_count"] for b in plan["batches"]], [2, 2, 2])
        self.assertEqual(
            [s["snapshot_index"] for b in plan["batches"] for s in b["samples"]],
            [0, 1, 2, 3, 5, 6],
        )
        # Mix PASS, reachable-but-reading-failed, explicit network abnormal and
        # unverified/unknown outcomes inside the same batches.
        batch1 = plan["batches"][0]["batch_id"]
        batch2 = plan["batches"][1]["batch_id"]
        batch3 = plan["batches"][2]["batch_id"]
        summaries[batch1] = batch_summary(plan, batch1, ["PASS", "HTTP_403"])
        summaries[batch2] = batch_summary(plan, batch2, ["EMPTY_AFTER_RETRY", "UNVERIFIED"])
        summaries[batch3] = batch_summary(plan, batch3, ["QUALITY_LOW", "TIMEOUT"])
        document, gate = legado_full.aggregate_full_results(
            plan, snapshot, sha, COMMIT, summaries
        )
        self.assertIsNotNone(document)
        self.assertTrue(gate["ok"], gate)
        self.assertEqual(len(document["results"]), 9)
        self.assertEqual(document["batch_count"], 3)
        self.assertEqual(gate["network_groups"], {
            "网络可达": 3, "网络异常": 2, "未判定": 1,
        })
        states = {entry["snapshot_index"]: entry for entry in document["results"]}
        self.assertEqual(states[0]["state"], "RAN")
        self.assertEqual(states[0]["network_verdict"], "网络可达")
        self.assertEqual(states[0]["network_reason"], "READING_OK")
        self.assertEqual(states[1]["network_verdict"], "网络异常")
        self.assertEqual(states[1]["network_reason"], "HTTP_STATUS_403")
        self.assertEqual(states[2]["network_verdict"], "网络可达")
        self.assertEqual(states[2]["network_reason"], "HTTP_2XX_SEARCH_EMPTY_READING_FAILED")
        self.assertEqual(states[3]["network_verdict"], None)
        self.assertEqual(states[3]["network_reason"], "PATH_UNVERIFIED")
        self.assertEqual(states[5]["network_verdict"], "网络可达")
        self.assertEqual(states[5]["network_reason"], "READING_QUALITY_LOW")
        self.assertEqual(states[6]["network_verdict"], "网络异常")
        self.assertEqual(states[6]["network_reason"], "NETWORK_ERROR_TIMEOUT")
        for rejected_index, expected_code in (
            (4, "CREDENTIALS_SENSITIVE_HEADER"), (7, "ENTRY_URL_OPTIONS_MALFORMED"),
            (8, "AMBIGUOUS_RULE_TOC"),
        ):
            self.assertEqual(states[rejected_index]["state"], "REJECTED")
            self.assertEqual(states[rejected_index]["reason_codes"], [expected_code])
            self.assertIsNone(states[rejected_index]["network_verdict"])
        self.assertTrue(all(b["status"] == "VERIFIED" for b in document["batches"]))
        self.assertEqual(len(document["batches"][-1]["snapshot_indices"]), 2)

    def test_aggregate_blocks_missing_swapped_tampered_and_keeps_mixed_batch(self):
        snapshot, sha, plan, summaries = synthetic_plan_and_summaries(batch_size=2)
        b1, b2, b3 = [b["batch_id"] for b in plan["batches"]]
        summaries[b1] = batch_summary(plan, b1, ["PASS", "TIMEOUT"])
        # Missing batch_002.
        partial = {b1: summaries[b1], b3: summaries[b3]}
        document, gate = legado_full.aggregate_full_results(
            plan, snapshot, sha, COMMIT, partial
        )
        self.assertIsNone(document)
        self.assertFalse(gate["ok"])
        self.assertEqual(gate["missing_batches"], [b2])
        self.assertTrue(any("missing verified batch summary" in e or b2 in e
                            for e in gate["errors"]) or gate["missing_batches"] == [b2])

        # Swapped/copied summary from batch_001 cannot stand in for batch_002.
        swapped = {b1: summaries[b1], b2: copy.deepcopy(summaries[b1]), b3: summaries[b3]}
        document, gate = legado_full.aggregate_full_results(
            plan, snapshot, sha, COMMIT, swapped
        )
        self.assertIsNone(document)
        self.assertIn(b2, gate["invalid_batches"])

        # A raw content leak in a mixed batch fails closed and never appears in gate.
        leaky = batch_summary(plan, b2, ["PASS", "TIMEOUT"])
        leaky["cases"][1]["body"] = "RAW_CONTENT_MUST_NOT_ESCAPE"
        leaky2 = {b1: summaries[b1], b2: leaky, b3: summaries[b3]}
        document, gate = legado_full.aggregate_full_results(
            plan, snapshot, sha, COMMIT, leaky2
        )
        self.assertIsNone(document)
        self.assertFalse(gate["ok"])
        self.assertIn(b2, gate["invalid_batches"])
        self.assertNotIn("RAW_CONTENT_MUST_NOT_ESCAPE", json.dumps(gate))

        # A mixed batch with PASS/FAIL/UNVERIFIED is verified and kept whole.
        mixed = batch_summary(plan, b2, ["PASS", "TIMEOUT"])
        self.assertEqual(len(mixed["cases"]), 2)
        mixed_summaries = {b1: summaries[b1], b2: mixed, b3: summaries[b3]}
        document, gate = legado_full.aggregate_full_results(
            plan, snapshot, sha, COMMIT, mixed_summaries
        )
        self.assertTrue(gate["ok"], gate)
        self.assertEqual(len(document["results"]), 9)
        self.assertEqual(len(next(b for b in document["batches"] if b["batch_id"] == b2)["snapshot_indices"]), 2)

    def test_progress_locates_interrupted_batch_and_targeted_rerun_plan(self):
        snapshot, sha, plan, summaries = synthetic_plan_and_summaries(batch_size=2)
        b1, b2, b3 = [b["batch_id"] for b in plan["batches"]]
        summaries[b1] = batch_summary(plan, b1, ["PASS", "PASS"])
        summaries[b3] = batch_summary(plan, b3, ["PASS", "PASS"])
        progress = legado_full.build_progress(
            plan, snapshot, sha, COMMIT, {b1: summaries[b1]},
            current_batch=b2, failed_batch=b2,
        )
        self.assertFalse(progress["complete"])
        self.assertEqual(progress["completed_batches"], [b1])
        self.assertEqual(progress["missing_batches"], [b2, b3])
        self.assertEqual(progress["failed_batch_id"], b2)
        self.assertEqual(progress["current_batch_id"], b2)
        self.assertEqual(progress["next_batch_id"], b2)
        self.assertEqual(progress["completed_sources"], 2)
        self.assertEqual(progress["remaining_sources"], 4)
        self.assertEqual(
            progress["missing_snapshot_indices"],
            [2, 3, 5, 6],
        )
        completed = legado_full.build_progress(
            plan, snapshot, sha, COMMIT, summaries
        )
        self.assertTrue(completed["complete"])
        self.assertEqual(completed["completed_batches"], [b1, b2, b3])
        self.assertEqual(completed["remaining_sources"], 0)
        self.assertIsNone(completed["next_batch_id"])
        # Targeted batch rerun input is deterministic and validated.
        self.assertEqual(legado_full.batch_list(plan, b2), [b2])
        samples = legado_full.batch_samples_for(plan, snapshot, sha, b2)
        self.assertEqual(len(samples), 2)
        self.assertEqual(
            [item["source"]["bookSourceUrl"] for item in samples],
            [snapshot[2]["bookSourceUrl"], snapshot[3]["bookSourceUrl"]],
        )
        self.assertEqual(
            legado_full.batch_plan_for(plan, b2)["samples"],
            [
                {"id": "sample_1", "mode": plan["batches"][1]["samples"][0]["mode"],
                 "entry": plan["batches"][1]["samples"][0]["entry"]},
                {"id": "sample_2", "mode": plan["batches"][1]["samples"][1]["mode"],
                 "entry": plan["batches"][1]["samples"][1]["entry"]},
            ],
        )

    def test_standard_external_gate_keeps_three_sample_cap_and_rejects_batch_field(self):
        snapshot = synthetic_snapshot()
        sha = hashlib.sha256(legado_full._json_bytes(snapshot)).hexdigest()
        plan = legado_full.build_full_plan(snapshot, sha, batch_size=4)
        batch_id = plan["batches"][0]["batch_id"]
        self.assertEqual(plan["batches"][0]["sample_count"], 4)
        batch_plan = legado_full.batch_plan_for(plan, batch_id)
        summary = batch_summary(plan, batch_id)
        # The ordinary 3-sample CLI/path still caps plans at 3 by default.
        default_gate = md3_pilot.verify_samples(summary, batch_plan, COMMIT)
        self.assertFalse(default_gate["ok"])
        self.assertTrue(any("between 1 and 3" in error for error in default_gate["errors"]))
        # Explicit full-batch verification requires the matching batch_id.
        no_batch_gate = md3_pilot.verify_samples(
            summary, batch_plan, COMMIT, expected_samples=4, max_samples=50
        )
        self.assertFalse(no_batch_gate["ok"])
        self.assertTrue(any("unexpected field" in error for error in no_batch_gate["errors"]))
        full_gate = md3_pilot.verify_samples(
            summary, batch_plan, COMMIT, expected_samples=4, max_samples=50,
            batch_id=batch_id,
        )
        self.assertTrue(full_gate["ok"], full_gate)
        wrong_batch = md3_pilot.verify_samples(
            summary, batch_plan, COMMIT, expected_samples=4, max_samples=50,
            batch_id="batch_999",
        )
        self.assertFalse(wrong_batch["ok"])
        self.assertIn("batch_id mismatch", wrong_batch["errors"])

    def test_cli_aggregate_status_and_batch_verify_roundtrip(self):
        snapshot, sha, plan, summaries = synthetic_plan_and_summaries(batch_size=2)
        b1, b2, b3 = [b["batch_id"] for b in plan["batches"]]
        snapshot_path = ROOT / "dist" / "refresh-20261220" / "legado-free-text-sources.json"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap = root / "snapshot.json"
            snap.write_bytes(legado_full._json_bytes(snapshot))
            # Hash must match the exact snapshot file bytes.
            sha = hashlib.sha256(snap.read_bytes()).hexdigest()
            plan = legado_full.build_full_plan(snapshot, sha, batch_size=2)
            summaries = {
                batch["batch_id"]: batch_summary(
                    plan, batch["batch_id"],
                    ["PASS", "HTTP_403"] if batch["batch_id"] == b1 else None,
                )
                for batch in plan["batches"]
            }
            plan_path = root / "full-plan.json"
            plan_path.write_bytes(legado_full._json_bytes(plan))
            batch_dir = root / "full-batches"
            batch_dir.mkdir()
            fixture_dir = root / "fixtures"
            fixture_dir.mkdir()
            for batch_id in (b1, b3):
                raw_path = fixture_dir / f"{batch_id}.json"
                raw_path.write_bytes(legado_full._json_bytes(summaries[batch_id]))
                batch_plan_path = root / f"{batch_id}.plan.json"
                batch_plan_path.write_bytes(legado_full._json_bytes(
                    legado_full.batch_plan_for(plan, batch_id)
                ))
                sanitized_path = root / f"{batch_id}.sanitized.json"
                gate_path = root / f"{batch_id}.gate.json"
                proc = subprocess.run(
                    [sys.executable, "-X", "utf8", "-B", str(ROOT / "tools" / "legado_full.py"),
                     "verify-batch", "--summary", str(raw_path),
                     "--plan", str(batch_plan_path), "--batch-id", batch_id,
                     "--upstream-commit", COMMIT,
                     "--expected-samples", str(len(plan["batches"][[b["batch_id"] for b in plan["batches"]].index(batch_id)]["samples"])),
                     "--max-samples", "50", "--output", str(gate_path),
                     "--sanitized-summary", str(sanitized_path)],
                    capture_output=True, text=True, encoding="utf-8", check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertTrue(json.loads(gate_path.read_text("utf-8"))["ok"])
                clean = json.loads(sanitized_path.read_text("utf-8"))
                self.assertEqual(clean["batch_id"], batch_id)
                (batch_dir / f"full-batch-{batch_id}.json").write_bytes(
                    sanitized_path.read_bytes()
                )
            # Progress locates the interrupted batch.
            progress_path = root / "progress.json"
            status = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(ROOT / "tools" / "legado_full.py"),
                 "status", "--plan", str(plan_path), "--snapshot", str(snap),
                 "--upstream-commit", COMMIT, "--batch-dir", str(batch_dir),
                 "--current-batch", b2, "--failed-batch", b2,
                 "--output", str(progress_path)],
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(status.returncode, 0, status.stderr)
            progress = json.loads(progress_path.read_text("utf-8"))
            self.assertEqual(progress["completed_batches"], [b1, b3])
            self.assertEqual(progress["missing_batches"], [b2])
            self.assertEqual(progress["failed_batch_id"], b2)
            self.assertEqual(progress["next_batch_id"], b2)
            # Aggregate refuses incomplete batches and writes safe failing gate.
            results_path = root / "full-results.json"
            gate_path = root / "full-gate.json"
            agg = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(ROOT / "tools" / "legado_full.py"),
                 "aggregate", "--plan", str(plan_path), "--snapshot", str(snap),
                 "--upstream-commit", COMMIT, "--batch-dir", str(batch_dir),
                 "--output", str(results_path), "--gate-output", str(gate_path)],
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(agg.returncode, 1)
            self.assertFalse(results_path.exists())
            failing_gate = json.loads(gate_path.read_text("utf-8"))
            self.assertFalse(failing_gate["ok"])
            self.assertEqual(failing_gate["missing_batches"], [b2])

            # Add the sanitized rerun batch and aggregate succeeds.
            raw2 = fixture_dir / f"{b2}.json"
            raw2.write_bytes(legado_full._json_bytes(summaries[b2]))
            clean2 = md3_pilot.sanitize_samples(
                summaries[b2], legado_full.batch_plan_for(plan, b2), COMMIT,
                expected_samples=2, max_samples=50, batch_id=b2,
            )
            (batch_dir / f"full-batch-{b2}.json").write_bytes(
                legado_full._json_bytes(clean2)
            )
            agg = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(ROOT / "tools" / "legado_full.py"),
                 "aggregate", "--plan", str(plan_path), "--snapshot", str(snap),
                 "--upstream-commit", COMMIT, "--batch-dir", str(batch_dir),
                 "--output", str(results_path), "--gate-output", str(gate_path)],
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(agg.returncode, 0, agg.stderr)
            self.assertTrue(json.loads(gate_path.read_text("utf-8"))["ok"])
            self.assertEqual(len(json.loads(results_path.read_text("utf-8"))["results"]), 9)

    def test_resume_batches_requires_same_plan_snapshot_commit_and_verified_ownership(self):
        snapshot, sha, plan, summaries = synthetic_plan_and_summaries(batch_size=2)
        b1, b2, b3 = [b["batch_id"] for b in plan["batches"]]
        git_commit = "c" * 40
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            resume = root / "resume"
            batch_dir = resume / "full-batches"
            batch_dir.mkdir(parents=True)
            (resume / "full-plan.json").write_bytes(legado_full._json_bytes(plan))
            (resume / "full-validation-context.json").write_bytes(
                legado_full._json_bytes({
                    "schema_version": 1,
                    "kind": "legado-full-context",
                    "git_commit": git_commit,
                    "upstream_commit": COMMIT,
                    "snapshot_sha256": sha,
                    "seed": plan["seed"],
                    "batch_size": plan["batch_size"],
                    "batch_ids": [b["batch_id"] for b in plan["batches"]],
                })
            )
            clean = {}
            for batch in plan["batches"]:
                bid = batch["batch_id"]
                clean[bid] = md3_pilot.sanitize_samples(
                    summaries[bid], legado_full.batch_plan_for(plan, bid), COMMIT,
                    expected_samples=len(batch["samples"]), max_samples=50, batch_id=bid,
                )
                verification = md3_pilot.verify_samples(
                    summaries[bid], legado_full.batch_plan_for(plan, bid), COMMIT,
                    expected_samples=len(batch["samples"]), max_samples=50, batch_id=bid,
                )
                (batch_dir / f"full-batch-{bid}.json").write_bytes(
                    legado_full._json_bytes(clean[bid])
                )
                (batch_dir / f"full-batch-{bid}.gate.json").write_bytes(
                    legado_full._json_bytes(verification)
                )

            target = root / "target"
            report = legado_full.resume_verified_batches(
                plan, snapshot, sha, COMMIT, resume, target,
                expected_git_commit=git_commit,
            )
            self.assertEqual(report["resumed_batches"], [b1, b2, b3])
            self.assertEqual(report["missing_batches"], [])
            self.assertTrue(report["complete"])
            self.assertEqual((target / f"full-batch-{b1}.json").read_bytes(),
                             (batch_dir / f"full-batch-{b1}.json").read_bytes())
            self.assertNotIn("http", json.dumps(report))

            # Partial prior artifact: only verified batches are imported and
            # missing batches remain explicitly missing.
            partial = root / "partial"
            (partial / "full-batches").mkdir(parents=True)
            (partial / "full-plan.json").write_bytes((resume / "full-plan.json").read_bytes())
            (partial / "full-validation-context.json").write_bytes(
                (resume / "full-validation-context.json").read_bytes()
            )
            (partial / "full-batches" / f"full-batch-{b1}.json").write_bytes(
                (batch_dir / f"full-batch-{b1}.json").read_bytes()
            )
            (partial / "full-batches" / f"full-batch-{b1}.gate.json").write_bytes(
                (batch_dir / f"full-batch-{b1}.gate.json").read_bytes()
            )
            partial_report = legado_full.resume_verified_batches(
                plan, snapshot, sha, COMMIT, partial, root / "partial-target",
                expected_git_commit=git_commit,
            )
            self.assertEqual(partial_report["resumed_batches"], [b1])
            self.assertEqual(partial_report["missing_batches"], [b2, b3])
            self.assertFalse(partial_report["complete"])

            # Another Git commit cannot consume these batches.
            with self.assertRaisesRegex(ValueError, "RESUME_GIT_COMMIT_MISMATCH"):
                legado_full.resume_verified_batches(
                    plan, snapshot, sha, COMMIT, resume, root / "wrong-commit",
                    expected_git_commit="d" * 40,
                )
            # Another snapshot digest cannot consume them.
            other_context = resume / "bad-context"
            (other_context / "full-batches").mkdir(parents=True)
            (other_context / "full-plan.json").write_bytes((resume / "full-plan.json").read_bytes())
            context = json.loads((resume / "full-validation-context.json").read_text("utf-8"))
            context["snapshot_sha256"] = "f" * 64
            (other_context / "full-validation-context.json").write_bytes(
                legado_full._json_bytes(context)
            )
            with self.assertRaisesRegex(ValueError, "RESUME_SNAPSHOT_MISMATCH"):
                legado_full.resume_verified_batches(
                    plan, snapshot, sha, COMMIT, other_context, root / "wrong-snapshot",
                    expected_git_commit=git_commit,
                )
            # A different plan (seed) is rejected even for the same snapshot.
            other_plan = root / "other-plan"
            (other_plan / "full-batches").mkdir(parents=True)
            (other_plan / "full-plan.json").write_bytes(
                legado_full._json_bytes(legado_full.build_full_plan(snapshot, sha, seed="other", batch_size=2))
            )
            (other_plan / "full-validation-context.json").write_bytes(
                (resume / "full-validation-context.json").read_bytes()
            )
            with self.assertRaisesRegex(ValueError, "RESUME_PLAN_MISMATCH"):
                legado_full.resume_verified_batches(
                    plan, snapshot, sha, COMMIT, other_plan, root / "wrong-plan",
                    expected_git_commit=git_commit,
                )
            # A summary owned by another batch id cannot be imported as b2.
            swapped = root / "swapped"
            (swapped / "full-batches").mkdir(parents=True)
            (swapped / "full-plan.json").write_bytes((resume / "full-plan.json").read_bytes())
            (swapped / "full-validation-context.json").write_bytes(
                (resume / "full-validation-context.json").read_bytes()
            )
            (swapped / "full-batches" / f"full-batch-{b1}.json").write_bytes(
                (batch_dir / f"full-batch-{b1}.json").read_bytes()
            )
            (swapped / "full-batches" / f"full-batch-{b1}.gate.json").write_bytes(
                (batch_dir / f"full-batch-{b1}.gate.json").read_bytes()
            )
            (swapped / "full-batches" / f"full-batch-{b2}.json").write_bytes(
                (batch_dir / f"full-batch-{b1}.json").read_bytes()
            )
            (swapped / "full-batches" / f"full-batch-{b2}.gate.json").write_bytes(
                (batch_dir / f"full-batch-{b1}.gate.json").read_bytes()
            )
            with self.assertRaisesRegex(ValueError, "RESUME_BATCH_INVALID"):
                legado_full.resume_verified_batches(
                    plan, snapshot, sha, COMMIT, swapped, root / "wrong-owner",
                    expected_git_commit=git_commit,
                )

            # Extra fields in context/summary/gate and unexpected batch files
            # are rejected instead of being ignored.
            context_extra = root / "context-extra"
            shutil.copytree(resume, context_extra)
            ctx = json.loads((context_extra / "full-validation-context.json").read_text("utf-8"))
            ctx["extra_field"] = True
            (context_extra / "full-validation-context.json").write_bytes(
                legado_full._json_bytes(ctx)
            )
            with self.assertRaisesRegex(ValueError, "RESUME_CONTEXT_EXTRA_FIELD"):
                legado_full.resume_verified_batches(
                    plan, snapshot, sha, COMMIT, context_extra, root / "context-extra-target",
                    expected_git_commit=git_commit,
                )
            gate_extra = root / "gate-extra"
            shutil.copytree(resume, gate_extra)
            gate_file = gate_extra / "full-batches" / f"full-batch-{b1}.gate.json"
            gate_doc = json.loads(gate_file.read_text("utf-8"))
            gate_doc["archive_download_url"] = "must-not-copy"
            gate_file.write_bytes(legado_full._json_bytes(gate_doc))
            with self.assertRaisesRegex(ValueError, "RESUME_BATCH_GATE_EXTRA_FIELD"):
                legado_full.resume_verified_batches(
                    plan, snapshot, sha, COMMIT, gate_extra, root / "gate-extra-target",
                    expected_git_commit=git_commit,
                )
            gate_tampered = root / "gate-tampered"
            shutil.copytree(resume, gate_tampered)
            gate_file = gate_tampered / "full-batches" / f"full-batch-{b1}.gate.json"
            gate_doc = json.loads(gate_file.read_text("utf-8"))
            gate_doc["sample_total"] = int(gate_doc["sample_total"]) + 1
            gate_file.write_bytes(legado_full._json_bytes(gate_doc))
            with self.assertRaisesRegex(ValueError, "RESUME_BATCH_GATE_MISMATCH"):
                legado_full.resume_verified_batches(
                    plan, snapshot, sha, COMMIT, gate_tampered,
                    root / "gate-tampered-target", expected_git_commit=git_commit,
                )
            summary_extra = root / "summary-extra"
            shutil.copytree(resume, summary_extra)
            summary_file = summary_extra / "full-batches" / f"full-batch-{b1}.json"
            summary_doc = json.loads(summary_file.read_text("utf-8"))
            summary_doc["extra_field"] = True
            summary_file.write_bytes(legado_full._json_bytes(summary_doc))
            with self.assertRaisesRegex(ValueError, "RESUME_BATCH_INVALID"):
                legado_full.resume_verified_batches(
                    plan, snapshot, sha, COMMIT, summary_extra,
                    root / "summary-extra-target", expected_git_commit=git_commit,
                )
            unexpected = root / "unexpected"
            shutil.copytree(resume, unexpected)
            (unexpected / "full-batches/full-batch-batch_999.json").write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "RESUME_UNEXPECTED_BATCH_FILE"):
                legado_full.resume_verified_batches(
                    plan, snapshot, sha, COMMIT, unexpected, root / "unexpected-target",
                    expected_git_commit=git_commit,
                )
            with self.assertRaisesRegex(ValueError, "RESUME_EXPECTED_GIT_COMMIT_MISSING"):
                legado_full.resume_verified_batches(
                    plan, snapshot, sha, COMMIT, resume, root / "missing-commit-target"
                )
            # Gates are rebuilt from the fresh verification result, not copied
            # byte-for-byte from the prior artifact (even if valid but reformatted).
            reformatted = root / "gate-reformatted"
            shutil.copytree(resume, reformatted)
            gate_file = reformatted / "full-batches" / f"full-batch-{b1}.gate.json"
            gate_doc = json.loads(gate_file.read_text("utf-8"))
            old_bytes = (json.dumps(dict(reversed(list(gate_doc.items()))), ensure_ascii=False, indent=4) + "\n").encode("utf-8")
            gate_file.write_bytes(old_bytes)
            rebuilt_target = root / "rebuilt-target"
            rebuilt_report = legado_full.resume_verified_batches(
                plan, snapshot, sha, COMMIT, reformatted, rebuilt_target,
                expected_git_commit=git_commit,
            )
            self.assertIn(b1, rebuilt_report["resumed_batches"])
            rebuilt_gate = rebuilt_target / f"full-batch-{b1}.gate.json"
            self.assertNotEqual(rebuilt_gate.read_bytes(), old_bytes)
            self.assertEqual(
                set(json.loads(rebuilt_gate.read_text("utf-8"))),
                set(legado_full.RESUME_GATE_KEYS),
            )
            # Missing context is rejected even without an explicit expected commit.
            no_context = root / "no-context"
            (no_context / "full-batches").mkdir(parents=True)
            (no_context / "full-plan.json").write_bytes((resume / "full-plan.json").read_bytes())
            with self.assertRaisesRegex(ValueError, "RESUME_CONTEXT_MISSING"):
                legado_full.resume_verified_batches(
                    plan, snapshot, sha, COMMIT, no_context, root / "no-context-target"
                )


class FullMergeTests(unittest.TestCase):
    def test_network_group_rewrite_two_way_dedupe_idempotent_and_strip_without_conclusion(self):
        append = legado_full._append_group
        rewrite = legado_full._rewrite_network_group
        # Reported defect: opposite automatic tags must not accumulate.
        self.assertEqual(append("网络异常", "网络可达"), "网络可达")
        self.assertEqual(append("网络可达", "网络异常"), "网络异常")
        self.assertEqual(append("网络异常,原组", "网络可达"), "网络可达,原组")
        self.assertEqual(append("原组,网络异常,书源", "网络可达"), "原组,网络可达,书源")
        self.assertEqual(append("网络异常,网络可达,原组", "网络可达"), "网络可达,原组")
        self.assertEqual(append("网络可达,网络异常,原组", "网络异常"), "网络异常,原组")
        # Duplicate automatic tags collapse to one while other original
        # groups (including intentional repeats) are preserved verbatim.
        self.assertEqual(
            append("网络异常,原组,网络异常,原组,书源", "网络可达"),
            "网络可达,原组,原组,书源",
        )
        # Same-verdict repeat is idempotent and preserves original separators/spacing.
        once = append("原组,网络异常", "网络可达")
        self.assertEqual(once, "原组,网络可达")
        self.assertEqual(append(once, "网络可达"), once)
        self.assertEqual(append("已有，分组，网络异常", "网络可达"), "已有，分组，网络可达")
        self.assertEqual(
            append("快速书源 ,通常书源,网络异常", "网络可达"),
            "快速书源 ,通常书源,网络可达",
        )
        self.assertEqual(append("", "网络可达"), "网络可达")
        self.assertEqual(append(None, "网络异常"), "网络异常")
        with self.assertRaises(ValueError):
            append("原组", "自定义标签")

        # No current conclusion (unmeasured/environment failure) strips stale
        # automatic tags while preserving other groups and missing fields.
        self.assertEqual(rewrite("网络异常,原组", None), "原组")
        self.assertEqual(
            rewrite("原组,网络可达,网络异常,原组,书源", None),
            "原组,原组,书源",
        )
        self.assertEqual(rewrite("网络异常", None), "")
        self.assertEqual(rewrite("原组", None), "原组")
        self.assertIsNone(rewrite(None, None))

    def test_merge_replaces_existing_auto_tags_strip_on_unjudged_and_is_idempotent(self):
        snapshot = copy.deepcopy(synthetic_snapshot())
        snapshot[0]["bookSourceGroup"] = "网络异常,原组A"
        snapshot[1]["bookSourceGroup"] = "原组B,网络可达"
        snapshot[2]["bookSourceGroup"] = "网络异常,网络可达,原组C"
        snapshot[3]["bookSourceGroup"] = "原组D,网络异常,网络异常"
        snapshot[5]["bookSourceGroup"] = "原组E,网络可达"
        snapshot[6]["bookSourceGroup"] = "原组F,网络异常"
        original = copy.deepcopy(snapshot)
        sha = hashlib.sha256(legado_full._json_bytes(snapshot)).hexdigest()
        plan = legado_full.build_full_plan(snapshot, sha, batch_size=2)
        b1, b2, b3 = [batch["batch_id"] for batch in plan["batches"]]
        kinds = {
            b1: ["PASS", "TIMEOUT"],
            b2: ["EMPTY_AFTER_RETRY", "UNVERIFIED"],
            b3: ["QUALITY_LOW", "CANCELLED"],
        }
        summaries = {
            batch_id: batch_summary(plan, batch_id, kinds[batch_id])
            for batch_id in (b1, b2, b3)
        }
        document, gate = legado_full.aggregate_full_results(
            plan, snapshot, sha, COMMIT, summaries
        )
        self.assertTrue(gate["ok"], gate)
        imported, report = legado_full.merge_results(snapshot, sha, document)
        self.assertEqual(snapshot, original)
        self.assertEqual(report["network_groups"], {"网络可达": 3, "网络异常": 1, "未判定": 2})
        expected_groups = {
            0: "网络可达,原组A",
            1: "原组B,网络异常",
            2: "网络可达,原组C",
            3: "原组D",
            5: "原组E,网络可达",
            6: "原组F",
            4: "原分组",
        }
        for index, expected in expected_groups.items():
            self.assertEqual(imported[index]["bookSourceGroup"], expected, index)
            self.assertEqual(
                {k: v for k, v in imported[index].items() if k != "bookSourceGroup"},
                {k: v for k, v in original[index].items() if k != "bookSourceGroup"},
            )
        self.assertEqual(imported[7], original[7])
        self.assertEqual(imported[8], original[8])
        for item in imported:
            tokens = [
                token.strip()
                for token in re.split(r"[,，]", item.get("bookSourceGroup") or "")
                if token.strip()
            ]
            self.assertFalse("网络可达" in tokens and "网络异常" in tokens)
            self.assertLessEqual(tokens.count("网络可达"), 1)
            self.assertLessEqual(tokens.count("网络异常"), 1)
        # Re-merging the same explicit conclusions is byte-for-byte idempotent.
        again, report_again = legado_full.merge_results(imported, sha, document)
        self.assertEqual(again, imported)
        self.assertEqual(report_again["import_sha256"], report["import_sha256"])
        self.assertEqual(report_again["network_groups"], report["network_groups"])

        # Opposite current conclusions switch both ways in-place while retaining
        # original groups and all non-group fields.
        switched_kinds = {
            b1: ["TIMEOUT", "PASS"],
            b2: ["PASS", "TIMEOUT"],
            b3: ["TIMEOUT", "PASS"],
        }
        switched_summaries = {
            batch_id: batch_summary(plan, batch_id, switched_kinds[batch_id])
            for batch_id in (b1, b2, b3)
        }
        switched_doc, switched_gate = legado_full.aggregate_full_results(
            plan, snapshot, sha, COMMIT, switched_summaries
        )
        self.assertTrue(switched_gate["ok"], switched_gate)
        switched, switched_report = legado_full.merge_results(
            imported, sha, switched_doc
        )
        self.assertEqual(
            switched_report["network_groups"],
            {"网络可达": 3, "网络异常": 3, "未判定": 0},
        )
        self.assertEqual(switched[0]["bookSourceGroup"], "网络异常,原组A")
        self.assertEqual(switched[1]["bookSourceGroup"], "原组B,网络可达")
        self.assertEqual(switched[2]["bookSourceGroup"], "网络可达,原组C")
        self.assertEqual(switched[3]["bookSourceGroup"], "原组D,网络异常")
        self.assertEqual(switched[5]["bookSourceGroup"], "原组E,网络异常")
        self.assertEqual(switched[6]["bookSourceGroup"], "原组F,网络可达")
        for index in (0, 1, 2, 3, 5, 6):
            self.assertEqual(
                {k: v for k, v in switched[index].items() if k != "bookSourceGroup"},
                {k: v for k, v in original[index].items() if k != "bookSourceGroup"},
            )
        self.assertEqual(switched[4], original[4])

    def test_real_211_mapping_regression_and_repeated_merge_idempotent(self):
        raw = SNAPSHOT.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        snapshot = json.loads(raw.decode("utf-8"))
        original = copy.deepcopy(snapshot)
        plan = legado_full.build_full_plan(snapshot, sha)
        search_cycle = [
            "PASS", "HTTP_403", "EMPTY_AFTER_RETRY", "UNVERIFIED", "TIMEOUT",
            "QUALITY_LOW", "STATUS_UNKNOWN", "INTERCEPTED",
            "DIAGNOSTIC_MISSING", "CONTENT_EMPTY",
        ]
        explore_cycle = ["PASS", "UNVERIFIED", "TIMEOUT", "CANCELLED"]
        summaries = {}
        for batch in plan["batches"]:
            batch_id = batch["batch_id"]
            batch_items = legado_full.batch_plan_for(plan, batch_id)["samples"]
            kinds = []
            for item in batch_items:
                planned = next(
                    sample for sample in batch["samples"] if sample["id"] == item["id"]
                )
                index = planned["snapshot_index"]
                cycle = explore_cycle if item["entry"] == "explore" else search_cycle
                kinds.append(cycle[index % len(cycle)])
            summaries[batch_id] = batch_summary(plan, batch_id, kinds)
        document, gate = legado_full.aggregate_full_results(
            plan, snapshot, sha, COMMIT, summaries
        )
        self.assertTrue(gate["ok"], gate)
        imported, report = legado_full.merge_results(snapshot, sha, document)
        self.assertEqual(snapshot, original)
        self.assertEqual(len(imported), 211)
        verdicts = {entry["snapshot_index"]: entry for entry in document["results"]}
        expected_counts = {"网络可达": 0, "网络异常": 0, "未判定": 0}
        for index, source in enumerate(snapshot):
            entry = verdicts[index]
            if entry["state"] == "REJECTED":
                self.assertEqual(imported[index], source)
                continue
            verdict = entry["network_verdict"]
            expected_counts[verdict or "未判定"] += 1
            if verdict is None:
                self.assertEqual(imported[index], source)
            else:
                self.assertEqual(
                    imported[index]["bookSourceGroup"],
                    legado_full._append_group(source.get("bookSourceGroup"), verdict),
                )
                self.assertEqual(
                    {k: v for k, v in imported[index].items() if k != "bookSourceGroup"},
                    {k: v for k, v in source.items() if k != "bookSourceGroup"},
                )
            tokens = [
                token.strip()
                for token in re.split(r"[,，]", imported[index].get("bookSourceGroup") or "")
                if token.strip()
            ]
            self.assertFalse("网络可达" in tokens and "网络异常" in tokens)
        self.assertEqual(report["network_groups"], expected_counts)
        self.assertEqual(sum(expected_counts.values()), 195)
        self.assertTrue(all(count > 0 for count in expected_counts.values()))
        # Re-merging the 211-entry result over its own output is idempotent.
        again, report_again = legado_full.merge_results(imported, sha, document)
        self.assertEqual(again, imported)
        self.assertEqual(report_again["import_sha256"], report["import_sha256"])
        self.assertEqual(hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest(), sha)

    def test_merge_preserves_fields_and_existing_groups_and_only_appends_evidence(self):
        snapshot, sha, plan, summaries = synthetic_plan_and_summaries(batch_size=2)
        b1, b2, b3 = [b["batch_id"] for b in plan["batches"]]
        summaries[b1] = batch_summary(plan, b1, ["PASS", "HTTP_403"])
        summaries[b2] = batch_summary(plan, b2, ["EMPTY_AFTER_RETRY", "UNVERIFIED"])
        summaries[b3] = batch_summary(plan, b3, ["QUALITY_LOW", "TIMEOUT"])
        document, gate = legado_full.aggregate_full_results(
            plan, snapshot, sha, COMMIT, summaries
        )
        self.assertTrue(gate["ok"], gate)
        imported, report = legado_full.merge_results(snapshot, sha, document)
        self.assertEqual(len(imported), len(snapshot))
        # Only bookSourceGroup may change, and only where a verdict exists.
        verdicts = {entry["snapshot_index"]: entry for entry in document["results"]}
        for index, original in enumerate(snapshot):
            entry = verdicts[index]
            if entry["state"] == "REJECTED" or entry["network_verdict"] is None:
                self.assertEqual(imported[index], original)
            else:
                original_group = original.get("bookSourceGroup")
                merged_group = imported[index]["bookSourceGroup"]
                self.assertTrue(merged_group.endswith(entry["network_verdict"]))
                if isinstance(original_group, str) and original_group:
                    self.assertTrue(merged_group.startswith(original_group))
                for key in original:
                    if key != "bookSourceGroup":
                        self.assertEqual(imported[index][key], original[key], (index, key))
                self.assertEqual(
                    set(imported[index]) - set(original),
                    {"bookSourceGroup"} if "bookSourceGroup" not in original else set(),
                )
        groups = {index: imported[index].get("bookSourceGroup", "") for index in range(len(snapshot))}
        self.assertEqual(groups[0], "网络可达")
        self.assertEqual(groups[1], "小说,书源,网络异常")
        self.assertEqual(groups[2], "网络可达")
        self.assertEqual(groups[3], "WEB分组")
        self.assertEqual(groups[4], "原分组")
        self.assertEqual(groups[5], "已有，分组，网络可达")
        self.assertEqual(groups[6], "已有网络可达,保持,网络异常")
        self.assertEqual(report["network_groups"], {"网络可达": 3, "网络异常": 2, "未判定": 1})
        self.assertEqual(report["reading_failed_reachable"], 2)
        self.assertEqual(report["ran_sources"], 6)
        self.assertEqual(report["rejected_verified"], 3)
        self.assertEqual(report["duplicate_or_missing_indices"], 0)
        self.assertEqual(len(report["entries"]), 9)
        self.assertEqual(len(report["rejected"]), 3)
        self.assertEqual(
            {item["snapshot_index"]: item["rejection_reason_codes"] for item in report["rejected"]},
            {
                4: ["CREDENTIALS_SENSITIVE_HEADER"],
                7: ["ENTRY_URL_OPTIONS_MALFORMED"],
                8: ["AMBIGUOUS_RULE_TOC"],
            },
        )
        self.assertEqual(
            [item["snapshot_index"] for item in report["unclassified"]],
            [3],
        )
        self.assertEqual(report["unclassified"][0]["network_reason"], "PATH_UNVERIFIED")
        self.assertEqual(
            report["import_sha256"],
            hashlib.sha256(legado_full._json_bytes(imported)).hexdigest(),
        )
        markdown = legado_full._report_markdown(report)
        for forbidden in (
            "https://", "http://", "SYNTHETIC_CREDENTIAL_VALUE", "bookSourceUrl",
            "ruleSearch", "ruleContent", "fixture",
        ):
            self.assertNotIn(forbidden, markdown)

    def test_merge_rejects_tampered_duplicate_or_leaky_results(self):
        snapshot, sha, plan, summaries = synthetic_plan_and_summaries(batch_size=2)
        document, gate = legado_full.aggregate_full_results(
            plan, snapshot, sha, COMMIT, summaries
        )
        self.assertTrue(gate["ok"], gate)
        self.assertEqual(len(legado_full.merge_results(snapshot, sha, document)[0]), 9)

        duplicate = copy.deepcopy(document)
        duplicate["results"].append(copy.deepcopy(duplicate["results"][0]))
        with self.assertRaises(ValueError):
            legado_full.merge_results(snapshot, sha, duplicate)

        missing = copy.deepcopy(document)
        missing["results"] = missing["results"][:-1]
        with self.assertRaises(ValueError):
            legado_full.merge_results(snapshot, sha, missing)

        wrong_hash = copy.deepcopy(document)
        wrong_hash["snapshot_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            legado_full.merge_results(snapshot, sha, wrong_hash)

        wrong_verdict = copy.deepcopy(document)
        wrong_verdict["results"][0]["network_verdict"] = "网络异常"
        with self.assertRaises(ValueError):
            legado_full.merge_results(snapshot, sha, wrong_verdict)

        wrong_reasons = copy.deepcopy(document)
        rejected = next(e for e in wrong_reasons["results"] if e["state"] == "REJECTED")
        rejected["reason_codes"] = ["FAKE_REASON"]
        with self.assertRaises(ValueError):
            legado_full.merge_results(snapshot, sha, wrong_reasons)

        rejected_token = copy.deepcopy(document)
        rejected_entry = next(e for e in rejected_token["results"] if e["state"] == "REJECTED")
        rejected_entry["network_verdict"] = "网络可达"
        with self.assertRaises(ValueError):
            legado_full.merge_results(snapshot, sha, rejected_token)

        leaky = copy.deepcopy(document)
        leaky["results"][0]["case"]["body"] = "RAW_BODY_MUST_NOT_MERGE"
        with self.assertRaises(ValueError):
            legado_full.merge_results(snapshot, sha, leaky)

        source_changed = copy.deepcopy(snapshot)
        source_changed[0]["enabled"] = False
        with self.assertRaises(ValueError):
            legado_full.merge_results(source_changed, sha, document)

    def test_real_snapshot_full_merge_builds_local_import_and_reports_all_entries(self):
        raw = SNAPSHOT.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        snapshot = json.loads(raw.decode("utf-8"))
        plan = legado_full.build_full_plan(snapshot, sha)
        summaries = {
            batch["batch_id"]: batch_summary(plan, batch["batch_id"])
            for batch in plan["batches"]
        }
        document, gate = legado_full.aggregate_full_results(
            plan, snapshot, sha, COMMIT, summaries
        )
        self.assertTrue(gate["ok"], gate)
        self.assertEqual(gate["network_groups"], {"网络可达": 195, "网络异常": 0, "未判定": 0})
        imported, report = legado_full.merge_results(snapshot, sha, document)
        self.assertEqual(len(imported), 211)
        self.assertEqual(report["network_groups"], {"网络可达": 195, "网络异常": 0, "未判定": 0})
        self.assertEqual(len(report["entries"]), 211)
        self.assertEqual(report["ran_sources"], 195)
        self.assertEqual(report["rejected_verified"], 16)
        self.assertEqual(len(report["rejected"]), 16)
        self.assertEqual(sum(report["rejection_reason_counts"].values()) >= 16, True)
        # Every rejected source is untouched; every eligible source only gets the token.
        rejected_indices = {item["snapshot_index"] for item in plan["rejected"]}
        for index, original in enumerate(snapshot):
            if index in rejected_indices:
                self.assertEqual(imported[index], original)
            else:
                self.assertTrue(imported[index]["bookSourceGroup"].endswith("网络可达"))
                self.assertEqual(
                    {k: v for k, v in imported[index].items() if k != "bookSourceGroup"},
                    {k: v for k, v in original.items() if k != "bookSourceGroup"},
                )
        self.assertEqual(sum(report["rejection_reason_counts"].values()), 16)
        # Device-plan cookie-jar defaults must not leak into the local merge/import JSON.
        for index in (2, 23, 30, 46, 47, 49, 94, 121, 134, 154, 169, 197, 207):
            self.assertNotIn("enabledCookieJar", imported[index])
            self.assertNotIn("enabledCookieJar", snapshot[index])
        # Local CLI entry point writes import + report without leaking rules in report.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            results_path = root / "full-results.json"
            results_path.write_bytes(legado_full._json_bytes(document))
            import_path = root / "legado-free-text-sources.merged.json"
            report_json = root / "full-report.json"
            report_md = root / "full-report.md"
            cli = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(ROOT / "tools" / "legado_full.py"),
                 "merge", "--snapshot", str(SNAPSHOT), "--results", str(results_path),
                 "--import-output", str(import_path), "--report-json", str(report_json),
                 "--report-md", str(report_md)],
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(cli.returncode, 0, cli.stderr)
            merged = json.loads(import_path.read_text("utf-8"))
            self.assertEqual(len(merged), 211)
            report_text = report_json.read_text("utf-8") + report_md.read_text("utf-8")
            self.assertEqual(
                json.loads(report_json.read_text("utf-8"))["import_sha256"],
                hashlib.sha256(import_path.read_bytes()).hexdigest(),
            )
            for forbidden in ("http://", "https://", '"ruleSearch"', '"ruleContent"',
                              '"bookSourceUrl"', '"bookSourceName"'):
                self.assertNotIn(forbidden, report_text)
            # Tampered results fail generically without echoing values.
            bad_results = root / "bad-results.json"
            bad_doc = copy.deepcopy(document)
            bad_doc["results"][0]["case"]["body"] = "PRIVATE_BODY_VALUE"
            bad_results.write_bytes(legado_full._json_bytes(bad_doc))
            bad = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(ROOT / "tools" / "legado_full.py"),
                 "merge", "--snapshot", str(SNAPSHOT), "--results", str(bad_results),
                 "--import-output", str(root / "bad-import.json"),
                 "--report-json", str(root / "bad-report.json"),
                 "--report-md", str(root / "bad-report.md")],
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(bad.returncode, 1)
            self.assertNotIn("PRIVATE_BODY_VALUE", bad.stdout + bad.stderr)
            self.assertFalse((root / "bad-import.json").exists())


class FullWorkflowAndKotlinContractTests(unittest.TestCase):
    def test_full_workflow_is_dedicated_read_only_pinned_and_sanitized(self):
        text = FULL_WORKFLOW.read_text("utf-8")
        # Historical official-engine flow: manual/reusable history reference
        # only; automatic push trigger was removed from the production path.
        self.assertIn("历史对照", text)
        self.assertNotIn("\n  push:\n", text)
        self.assertNotIn("branches:\n      - ci/md3-pilot-full\n", text)
        self.assertIn("workflow_call:", text)
        self.assertIn('SAMPLE_COUNT: "0"', text)
        self.assertIn('FULL_VALIDATION: "1"', text)
        self.assertIn("timeout-minutes: 360", text)
        self.assertIn("workflow_dispatch", text)
        self.assertIn("inputs.batch_ids", text)
        self.assertNotIn("pull_request", text)
        self.assertNotIn("schedule:", text)
        self.assertNotIn("contents: write", text)
        self.assertNotIn("secrets.", text)
        self.assertNotIn("${{ secrets", text)
        self.assertGreaterEqual(text.count("contents: read"), 2)
        self.assertRegex(text, r"runs-on:\s*ubuntu-latest")
        self.assertIn(COMMIT, text)
        self.assertIn("--init-script .github/scripts/source-browser-test.init.gradle", text)
        self.assertIn(":app:assembleAppDebug", text)
        self.assertIn(":app:assembleAppDebugAndroidTest", text)
        self.assertIn("LegadoPilotInstrumentedTest.kt", text)
        self.assertNotIn("--expect-total 211", text)
        self.assertNotIn("--expect-eligible 195", text)
        self.assertNotIn("--expect-rejected 16", text)
        self.assertIn("legado_candidates.py prepare-snapshot", text)
        self.assertIn("inputs.candidate_artifact", text)
        self.assertIn("inputs.artifact_suffix", text)
        # Full offline suite and export check run once in the reusable full
        # workflow, never in the short trial scheduler.
        # Once in the sharded plan job and once inside the legacy single-job
        # rollback path; shard/aggregate jobs never repeat the repository suite.
        self.assertEqual(text.count("python -B -m unittest discover -s tests -v"), 2)
        self.assertEqual(text.count("python -B tools/check_output.py"), 2)
        shard_block = text.split("\n  android-shard:\n", 1)[1].split("\n  aggregate:\n", 1)[0]
        self.assertNotIn("unittest discover", shard_block)
        self.assertNotIn("check_output.py", shard_block)
        self.assertIn("--batch-size 20", text)
        self.assertIn("verify-plan", text)
        self.assertIn("FULL_JOB_TIMEOUT_SECONDS: \"21600\"", text)
        self.assertIn("FULL_JOB_WRAPUP_RESERVE_SECONDS: \"900\"", text)
        self.assertIn("FULL_JOB_STARTED_EPOCH=$(date +%s)", text)
        self.assertIn("FULL_JOB_STARTED_EPOCH=", text)
        self.assertIn("resume_run_id", text)
        self.assertIn("resume_artifact", text)
        self.assertIn("full-validation-context.json", text)
        self.assertIn("full-resume.json", text)
        script = EMU_SCRIPT.read_text("utf-8")
        self.assertIn("resume-batches", script)
        self.assertIn("--expected-git-commit", script)
        self.assertIn("script: bash ci/md3-pilot/run-emulator-pilot.sh", text)
        self.assertIn("upstream-observation.patch", text)
        self.assertLess(
            text.index('test "$(git -C "$UPSTREAM" rev-parse HEAD)" = "$UPSTREAM_COMMIT"'),
            text.index("git -C \"$UPSTREAM\" apply --check"),
        )
        self.assertLess(
            text.index("git -C \"$UPSTREAM\" apply --check"),
            text.index(":app:assembleAppDebug"),
        )
        self.assertNotIn("restore-keys", text)
        # One APK pair prepare job in sharded mode plus the legacy rollback job.
        self.assertEqual(
            text.count("uses: actions/cache/restore@0057852bfaa89a56745cba8c7296529d2fc39830"),
            2,
        )
        self.assertEqual(
            text.count("uses: actions/cache/save@0057852bfaa89a56745cba8c7296529d2fc39830"),
            2,
        )
        self.assertIn("Initialize sanitized pilot diagnostic", text)
        self.assertIn("pilot-output/pilot-diagnostic.json", text)
        self.assertIn("no verified full validation result", text)
        import re as _re
        legacy_match = _re.search(r"(?m)^  android-full:\n", text)
        legacy_end = _re.search(r"(?m)^  [A-Za-z0-9_-]+:\s*$", text[legacy_match.end():])
        legacy_job = text[legacy_match.start():legacy_match.end() + legacy_end.start()] if legacy_end else text[legacy_match.start():]
        upload = legacy_job.split("Upload sanitized full validation evidence", 1)[1]
        for name in (
            "pilot-diagnostic.json", "pilot-summary.json", "gate.json",
            "full-plan.json", "full-progress.json", "full-batches/",
            "full-validation-context.json", "full-resume.json",
            "full-results.json", "full-gate.json", "full-report.json",
            "full-report.md", "emulator-network-policy.txt",
        ):
            self.assertIn(name, upload)
        for forbidden in (
            "pilot-samples.json", "full-batch-samples.json", "full-local-import.json",
            "pilot-apk-cache", "app-debug.apk", "instrumentation.txt", "raw",
            "full-samples.json",
        ):
            self.assertNotIn(forbidden, upload)
        for line in text.splitlines():
            if "uses:" in line and "uses: ./" not in line:
                self.assertRegex(line, r"@[0-9a-f]{40}\b")
        # Existing regular/external workflow remains untouched in its entry wiring.
        regular = WORKFLOW.read_text("utf-8")
        self.assertIn(
            "branches:\n      - ci/md3-pilot\n      - ci/md3-pilot-external\n",
            regular,
        )
        self.assertIn('SAMPLE_COUNT: "${{ github.ref == '
                      "'refs/heads/ci/md3-pilot-external' && '3' || '0' }}\"", regular)
        self.assertNotIn("ci/md3-pilot-full", regular)

    def test_kotlin_full_batch_class_and_script_full_path_contract(self):
        kotlin = KOTLIN.read_text("utf-8")
        self.assertIn("class LegadoPilotFullBatchInstrumentedTest", kotlin)
        self.assertIn("fun controlled_full_snapshot_batch()", kotlin)
        self.assertIn("FULL_BATCH_MAX_SAMPLES = 50", kotlin)
        self.assertIn('args.getString("md3Mode") == "full"', kotlin)
        self.assertIn('args.getString("md3BatchId")', kotlin)
        self.assertIn("FULL_BATCH_ID_PATTERN.matches(batchId)", kotlin)
        self.assertIn('summary.put("batch_id", it)', kotlin)
        self.assertIn("expected in 1..FULL_BATCH_MAX_SAMPLES", kotlin)
        self.assertEqual(kotlin.count("@Test"), 8)
        full_class = kotlin.split("class LegadoPilotFullBatchInstrumentedTest", 1)[1]
        self.assertNotIn("PilotServer", full_class)
        self.assertNotIn("Log.d(", full_class)
        self.assertNotIn("print(", full_class)

        script = EMU_SCRIPT.read_text("utf-8")
        self.assertIn('FULL_VALIDATION="${FULL_VALIDATION:-0}"', script)
        self.assertIn('FULL_BATCHES="${FULL_BATCHES:-}"', script)
        self.assertIn("run_full_validation()", script)
        self.assertIn("local -a full_batch_ids=()", script)
        self.assertIn('for batch_id in "${full_batch_ids[@]}"', script)
        self.assertEqual(script.count('<<< "$selected_batches"'), 1)
        pre_read = script.split("local -a full_batch_ids=()", 1)[1].split(
            'for batch_id in "${full_batch_ids[@]}"', 1
        )[0]
        self.assertIn('done <<< "$selected_batches"', pre_read)
        self.assertNotIn("adb ", pre_read)
        batch_loop = script.split('for batch_id in "${full_batch_ids[@]}"', 1)[1].split(
            "\n  done\n", 1
        )[0]
        self.assertIn("adb ", batch_loop)
        self.assertNotIn("while IFS= read -r batch_id", batch_loop)
        self.assertIn("FULL_BATCH_POLICY_VERIFY", script)
        self.assertIn("io.legado.app.LegadoPilotFullBatchInstrumentedTest", script)
        self.assertIn("md3Mode full", script)
        self.assertIn("md3BatchId", script)
        self.assertIn("verify-batch", script)
        self.assertIn("--max-samples 50", script)
        self.assertIn("full-batch-samples.json", script)
        self.assertIn("full-batches/full-batch-$batch_id.json", script)
        self.assertIn("full-progress.json", script)
        self.assertIn("legado_full.py", script)
        self.assertIn("aggregate", script)
        self.assertIn("full-local-import.json", script)
        self.assertIn('rm -f "$RAW_DIR/full-local-import.json"', script)
        self.assertIn("Host canary was reached; full batch evidence rejected.", script)
        self.assertIn("Host canary state changed before full batch", script)
        self.assertIn("Full batch instrumentation failed with exit status", script)
        self.assertIn("Full batch summary failed verification", script)
        self.assertNotIn("restore-keys", script)
        self.assertNotIn('"$OUT/full-local-import.json"', script)


GIT_BASH = Path(r"D:\Program Files\Git\bin\bash.exe")
GIT_CYGPATH = Path(r"D:\Program Files\Git\usr\bin\cygpath.exe")
BASH = shutil.which("bash") or (str(GIT_BASH) if GIT_BASH.exists() else None)


def _bash_path(path: Path) -> str:
    if os.name != "nt":
        return str(path)
    if GIT_CYGPATH.exists():
        result = subprocess.run(
            [str(GIT_CYGPATH), "-u", str(path)], capture_output=True, text=True, check=True
        )
        return result.stdout.strip()
    return path.as_posix()


FAKE_ADB_FULL = """#!/usr/bin/env python3
import os, pathlib, shutil, socket, sys, time

args = sys.argv[1:]
def env(name, default="0"):
    return os.environ.get(name, default)
def emit(value):
    sys.stdout.write(str(value) + "\\n")
def connect(port):
    sock = socket.create_connection(("127.0.0.1", int(port)), 2)
    sock.close()
def log_event(line):
    log_path = env("FAKE_FULL_LOG_FILE", "")
    if log_path:
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(str(line) + "\\n")

if not args:
    raise SystemExit(0)
cmd = args[0]
if cmd == "shell" and env("FAKE_FULL_DRAIN_STDIN", "0") == "1":
    try:
        sys.stdin.buffer.read()
    except Exception:
        pass
if cmd == "root":
    raise SystemExit(0)
if cmd == "install":
    raise SystemExit(0)
if cmd == "push":
    raise SystemExit(0)
if cmd == "pull":
    try:
        src = pathlib.Path(env("FAKE_DEVICE_DIR")) / pathlib.Path(args[1]).name
        shutil.copyfile(src, args[2])
    except OSError:
        raise SystemExit(1)
    raise SystemExit(0)
if cmd == "shell":
    text = " ".join(args[1:])
    if "getprop sys.boot_completed" in text:
        emit("1"); raise SystemExit(0)
    if "id -u" in text:
        emit("0"); raise SystemExit(0)
    if "getprop persist.log.tag.sourceDebug" in text:
        emit("ERROR"); raise SystemExit(0)
    if "getprop log.tag.sourceDebug" in text:
        emit("ERROR"); raise SystemExit(0)
    if "pm list packages -U com.legado.app.debug" in text:
        emit("package:com.legado.app.debug uid:10123"); raise SystemExit(0)
    if "pm list instrumentation" in text:
        emit("instrumentation:com.legado.app.debug.test/androidx.test.runner.AndroidJUnitRunner (target=com.legado.app.debug)")
        raise SystemExit(0)
    if "settings get global http_proxy" in text:
        emit(":0"); raise SystemExit(0)
    if "settings get global " in text:
        emit("null"); raise SystemExit(0)
    if "setprop " in text:
        raise SystemExit(0)
    if "logcat -b default" in text:
        raise SystemExit(0)
    if "toybox nc" in text:
        parts = text.split("toybox nc", 1)[1].split("10.0.2.2 ", 1)
        if len(parts) != 2:
            raise SystemExit(1)
        port = parts[1].split(" ", 1)[0]
        if not port.isdigit():
            raise SystemExit(1)
        try:
            connect(port)
        except OSError:
            raise SystemExit(1)
        raise SystemExit(0)
    if "am instrument" in text:
        if "LegadoPilotFullBatchInstrumentedTest" in text:
            parts = text.split("md3BatchId ", 1)
            if len(parts) != 2:
                raise SystemExit(1)
            batch_id = parts[1].split(" ", 1)[0]
            expected_parts = text.split("md3ExpectedSamples ", 1)
            expected_count = expected_parts[1].split(" ", 1)[0] if len(expected_parts) == 2 else "?"
            log_event(batch_id + " " + expected_count)
            clock_path = env("FAKE_FULL_CLOCK_FILE", "")
            advance = env("FAKE_FULL_ADVANCE_SECONDS", "")
            if clock_path and advance.isdigit():
                try:
                    current = int(pathlib.Path(clock_path).read_text(encoding="utf-8").strip())
                except Exception:
                    current = int(time.time())
                pathlib.Path(clock_path).write_text(
                    str(current + int(advance)), encoding="utf-8"
                )
            if env("FAKE_FULL_FAIL_BATCH", "") == batch_id:
                raise SystemExit(1)
            if env("FAKE_FULL_HIT_BATCH", "") == batch_id:
                port_parts = text.split("md3CanaryPort ", 1)
                if len(port_parts) != 2:
                    raise SystemExit(1)
                port = port_parts[1].split(" ", 1)[0]
                try:
                    connect(port)
                except OSError:
                    raise SystemExit(1)
            fixture = pathlib.Path(env("FAKE_FULL_FIXTURE_DIR")) / (batch_id + ".json")
            shutil.copyfile(
                fixture,
                pathlib.Path(env("FAKE_DEVICE_DIR")) / "md3-pilot-sample-summary.json",
            )
        else:
            shutil.copyfile(
                env("FAKE_SELF_SUMMARY"),
                pathlib.Path(env("FAKE_DEVICE_DIR")) / "md3-pilot-summary.json",
            )
        raise SystemExit(0)
    raise SystemExit(0)
raise SystemExit(0)
"""


def self_summary_fixture():
    def case(case_id, kind, engine, entry, status="PASS", classification="OK", **extra):
        item = {
            "id": case_id, "kind": kind, "engine": engine, "entry": entry,
            "status": status, "classification": classification,
        }
        item.update(extra)
        return item
    return {
        "schema_version": 2,
        "phase": "self",
        "generated_at": "2026-12-24T00:00:00Z",
        "upstream_commit": COMMIT,
        "device": {"sdk_int": 35, "webview_package": "com.google.android.webview", "webview_version": "1"},
        "summary": {"self_total": 5, "positive_passed": 3, "negative_passed": 2},
        "observation_guard": {"executed": True, "passed": True},
        "only_summary_no_content": True,
        "cases": [
            case("static_search_chain", "positive", "STATIC", "search",
                 expected_chapter_count=7, expected_marker_count=3, chapter_count=7,
                 chapter_positions=["early", "mid", "late"], content_markers_matched=3),
            case("js_search_chain", "positive", "JS", "search",
                 expected_chapter_count=5, expected_marker_count=3, chapter_count=5,
                 chapter_positions=["early", "mid", "late"], content_markers_matched=3),
            case("webview_explore_chain", "positive", "WEBVIEW", "explore",
                 expected_chapter_count=5, expected_marker_count=3, chapter_count=5,
                 chapter_positions=["early", "mid", "late"], content_markers_matched=3),
            case("negative_empty_content", "negative", "STATIC", "search",
                 classification="CONTENT_EMPTY", expected_classification="CONTENT_EMPTY",
                 expected_stage="content", observed_stage="content",
                 required_request_hits_matched=True),
            case("negative_empty_search", "negative", "STATIC", "search",
                 classification="SEARCH_EMPTY", expected_classification="SEARCH_EMPTY",
                 expected_stage="search", observed_stage="search",
                 required_request_hits_matched=True),
        ],
    }


def small_snapshot():
    return [
        eligible_static(0),
        eligible_static(1),
        eligible_webview_explore(0),
        rejected_credentials(),
    ]


@unittest.skipUnless(BASH, "bash is required for full shell integration test")
class FullShellIntegrationTests(unittest.TestCase):
    def execute_full(self, leaky_batch2=False, env_overrides=None, snapshot_data=None,
                     batch_size=2, fixture_kinds=None, resume_files=None):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "workspace"
            output = workspace / "pilot-output"
            output.mkdir(parents=True)
            prior_resume = None
            if resume_files is not None:
                prior_resume = workspace / "resume-prior"
                for rel, content in resume_files.items():
                    destination = prior_resume / rel
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_text(content, encoding="utf-8")
            tools_dir = workspace / "tools"
            tools_dir.mkdir()
            for name in ("md3_pilot.py", "legado_full.py"):
                shutil.copyfile(ROOT / "tools" / name, tools_dir / name)
            canary_dir = workspace / "ci" / "md3-pilot"
            canary_dir.mkdir(parents=True)
            shutil.copyfile(ROOT / "ci" / "md3-pilot" / "isolation-canary.py",
                            canary_dir / "isolation-canary.py")
            app_apk = workspace / "upstream" / "app" / "build" / "outputs" / "apk" / "app" / "debug"
            app_apk.mkdir(parents=True)
            (app_apk / "app.apk").write_bytes(b"apk")
            test_apk = workspace / "upstream" / "app" / "build" / "outputs" / "apk" / "androidTest" / "app" / "debug"
            test_apk.mkdir(parents=True)
            (test_apk / "test.apk").write_bytes(b"apk")
            snapshot = snapshot_data if snapshot_data is not None else small_snapshot()
            snap_dir = workspace / "dist" / "refresh-20261220"
            snap_dir.mkdir(parents=True)
            snap_path = snap_dir / "legado-free-text-sources.json"
            snap_path.write_bytes(legado_full._json_bytes(snapshot))
            sha = hashlib.sha256(snap_path.read_bytes()).hexdigest()
            plan = legado_full.build_full_plan(snapshot, sha, batch_size=batch_size)
            (output / "full-plan.json").write_bytes(legado_full._json_bytes(plan))
            fixture_dir = root / "fixtures"
            fixture_dir.mkdir()
            batch_ids = [batch["batch_id"] for batch in plan["batches"]]
            if fixture_kinds is None:
                if snapshot_data is None:
                    fixture_kinds = {
                        batch_ids[0]: ["PASS", "HTTP_403"],
                        batch_ids[1]: ["PASS"],
                    }
                else:
                    fixture_kinds = {}
            for batch_id in batch_ids:
                fixture = batch_summary(plan, batch_id, fixture_kinds.get(batch_id))
                if leaky_batch2 and len(batch_ids) > 1 and batch_id == batch_ids[1]:
                    fixture["cases"][0]["body"] = "RAW_FULL_SECRET_BODY"
                (fixture_dir / f"{batch_id}.json").write_bytes(
                    legado_full._json_bytes(fixture)
                )
            self_file = root / "self.json"
            self_file.write_text(json.dumps(self_summary_fixture()), encoding="utf-8")
            runner_temp = root / "runner-temp"
            runner_temp.mkdir()
            device_dir = root / "fake-device"
            device_dir.mkdir()
            fake_bin = root / "fake-bin"
            fake_bin.mkdir()
            adb = fake_bin / "adb"
            adb.write_text(FAKE_ADB_FULL, encoding="utf-8", newline="\n")
            os.chmod(adb, 0o755)
            log_file = root / "full-batch-log.txt"
            env = os.environ.copy()
            # Full fixtures own the full-mode variables explicitly so ambient
            # normal/0/3 environment values cannot leak in either direction.
            for full_key in (
                "FULL_VALIDATION", "FULL_BATCHES", "FULL_SNAPSHOT",
                "FULL_RESUME_DIR", "FULL_JOB_STARTED_EPOCH",
                "FULL_JOB_TIMEOUT_SECONDS", "FULL_JOB_WRAPUP_RESERVE_SECONDS",
                "FULL_NOW_EPOCH", "FULL_CLOCK_FILE", "GITHUB_SHA",
            ):
                env.pop(full_key, None)
            if prior_resume is not None:
                env["FULL_RESUME_DIR"] = _bash_path(prior_resume)
            env.update({
                "GITHUB_WORKSPACE": _bash_path(workspace),
                "RUNNER_TEMP": _bash_path(runner_temp),
                "SAMPLE_COUNT": "0",
                "FULL_VALIDATION": "1",
                "FULL_BATCHES": "",
                "FULL_SNAPSHOT": "dist/refresh-20261220/legado-free-text-sources.json",
                "UPSTREAM_COMMIT": COMMIT,
                "FAKE_DEVICE_DIR": device_dir.as_posix(),
                "FAKE_SELF_SUMMARY": self_file.as_posix(),
                "FAKE_FULL_FIXTURE_DIR": fixture_dir.as_posix(),
                "FAKE_FULL_DRAIN_STDIN": "1",
                "FAKE_FULL_LOG_FILE": log_file.as_posix(),
            })
            if env_overrides:
                env.update(env_overrides)
            command = (
                f'export PATH="{_bash_path(fake_bin)}:$PATH"; '
                f'bash "{_bash_path(EMU_SCRIPT)}"'
            )
            proc = subprocess.run(
                [BASH, "-lc", command], cwd=str(workspace), env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                # Measured 301.5s for the ten-batch real-snapshot run on the
                # Windows Git-Bash fake-adb host; keep a hang guard with margin.
                timeout=600,
            )
            files = {}
            for path in output.rglob("*"):
                if path.is_file():
                    files[str(path.relative_to(output)).replace("\\", "/")] = path.read_text(
                        "utf-8", errors="replace"
                    )
            raw_root_left = (runner_temp / "md3-pilot-raw").exists()
            log_text = log_file.read_text("utf-8") if log_file.is_file() else ""
            return proc, files, raw_root_left, tuple(batch_ids), log_text

    def test_full_shell_success_batches_progress_report_and_no_raw_artifacts(self):
        proc, files, raw_left, batches, log_text = self.execute_full()
        b1, b2 = batches
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr, files.get("pilot-diagnostic.json")))
        self.assertEqual(
            log_text.strip().splitlines(),
            [f"{b1} 2", f"{b2} 1"],
        )
        self.assertFalse(raw_left)
        self.assertFalse((Path("pilot-samples.json")).exists())
        self.assertIn("pilot-diagnostic.json", files)
        self.assertIn("gate.json", files)
        self.assertIn("full-plan.json", files)
        self.assertIn("full-progress.json", files)
        self.assertIn("full-results.json", files)
        self.assertIn("full-gate.json", files)
        self.assertIn("full-report.json", files)
        self.assertIn("full-report.md", files)
        self.assertIn(f"full-batches/full-batch-{b1}.json", files)
        self.assertIn(f"full-batches/full-batch-{b2}.json", files)
        self.assertIn(f"full-batches/full-batch-{b1}.gate.json", files)
        self.assertIn(f"full-batches/full-batch-{b2}.gate.json", files)
        for forbidden_name in (
            "pilot-samples.json", "sample-summary.json", "sample-gate.json",
            "full-batch-samples.json", "full-local-import.json", "full-samples.json",
        ):
            self.assertNotIn(forbidden_name, files)
        diagnostic = json.loads(files["pilot-diagnostic.json"])
        self.assertEqual(
            (diagnostic["stage"], diagnostic["result"], diagnostic["exit_code"]),
            ("COMPLETE", "ok", 0),
        )
        self.assertTrue(json.loads(files["gate.json"])["ok"])
        progress = json.loads(files["full-progress.json"])
        self.assertTrue(progress["complete"])
        self.assertEqual(progress["completed_batches"], [b1, b2])
        self.assertEqual(progress["remaining_sources"], 0)
        self.assertIsNone(progress["failed_batch_id"])
        gate = json.loads(files["full-gate.json"])
        self.assertTrue(gate["ok"], gate)
        self.assertEqual(gate["network_groups"], {"网络可达": 2, "网络异常": 1, "未判定": 0})
        results = json.loads(files["full-results.json"])
        self.assertEqual(len(results["results"]), 4)
        self.assertEqual(
            [entry["snapshot_index"] for entry in results["results"]],
            [0, 1, 2, 3],
        )
        self.assertEqual(results["results"][3]["state"], "REJECTED")
        self.assertEqual(results["results"][3]["reason_codes"], ["CREDENTIALS_SENSITIVE_HEADER"])
        report = json.loads(files["full-report.json"])
        self.assertEqual(report["network_groups"], {"网络可达": 2, "网络异常": 1, "未判定": 0})
        self.assertEqual(len(report["entries"]), 4)
        batch1 = json.loads(files[f"full-batches/full-batch-{b1}.json"])
        batch2 = json.loads(files[f"full-batches/full-batch-{b2}.json"])
        self.assertEqual(batch1["batch_id"], b1)
        self.assertEqual(batch2["batch_id"], b2)
        joined = "\n".join(files.values())
        for forbidden in (
            "SYNTHETIC_CREDENTIAL_VALUE", "RAW_FULL_SECRET_BODY", "https://",
            "http://", "bookSourceUrl", "bookSourceName", "ruleSearch", "fixture",
        ):
            self.assertNotIn(forbidden, joined)

    def test_full_shell_fails_closed_on_leaky_batch_and_locates_failed_batch(self):
        proc, files, raw_left, batches, _log_text = self.execute_full(leaky_batch2=True)
        b1, b2 = batches
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(raw_left)
        self.assertIn("Full batch summary failed verification", proc.stderr)
        self.assertNotIn("RAW_FULL_SECRET_BODY", proc.stdout + proc.stderr)
        self.assertNotIn("RAW_FULL_SECRET_BODY", "\n".join(files.values()))
        diagnostic = json.loads(files["pilot-diagnostic.json"])
        self.assertEqual(
            (diagnostic["stage"], diagnostic["result"], diagnostic["exit_code"]),
            ("FULL_BATCH_VERIFY", "failed", 1),
        )
        self.assertIn(f"full-batches/full-batch-{b1}.json", files)
        self.assertNotIn(f"full-batches/full-batch-{b2}.json", files)
        self.assertNotIn("full-results.json", files)
        self.assertNotIn("full-gate.json", files)
        progress = json.loads(files["full-progress.json"])
        self.assertFalse(progress["complete"])
        self.assertEqual(progress["completed_batches"], [b1])
        self.assertEqual(progress["failed_batch_id"], b2)
        self.assertIn(b2, progress["missing_batches"])

    def test_full_shell_canary_hit_stops_batch_before_install(self):
        proc, files, raw_left, _batches, _log_text = self.execute_full(
            env_overrides={"FAKE_FULL_HIT_BATCH": "batch_001"}
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(raw_left)
        self.assertIn("Host canary was reached; full batch evidence rejected.", proc.stderr)
        diagnostic = json.loads(files["pilot-diagnostic.json"])
        self.assertEqual(diagnostic["stage"], "FULL_BATCH_CANARY_VERIFY")
        self.assertEqual(diagnostic["result"], "failed")
        self.assertNotIn("full-results.json", files)
        self.assertNotIn("full-gate.json", files)
        self.assertFalse(any(name.startswith("full-batches/") for name in files))

    def test_full_shell_real_snapshot_ten_batches_drains_stdin_order_and_last_batch(self):
        snapshot_data = json.loads(SNAPSHOT.read_text("utf-8"))
        proc, files, raw_left, batches, log_text = self.execute_full(
            snapshot_data=snapshot_data, batch_size=20
        )
        self.assertEqual(
            proc.returncode, 0,
            (proc.stdout, proc.stderr, files.get("pilot-diagnostic.json")),
        )
        self.assertFalse(raw_left)
        expected_batches = [f"batch_{number:03d}" for number in range(1, 11)]
        self.assertEqual(list(batches), expected_batches)
        expected_log = [
            f"{batch_id} {20 if index < 9 else 15}"
            for index, batch_id in enumerate(expected_batches)
        ]
        self.assertEqual(log_text.strip().splitlines(), expected_log)
        diagnostic = json.loads(files["pilot-diagnostic.json"])
        self.assertEqual(
            (diagnostic["stage"], diagnostic["result"], diagnostic["exit_code"]),
            ("COMPLETE", "ok", 0),
        )
        progress = json.loads(files["full-progress.json"])
        self.assertTrue(progress["complete"])
        self.assertEqual(progress["completed_batches"], expected_batches)
        self.assertEqual(progress["completed_sources"], 195)
        self.assertEqual(progress["remaining_sources"], 0)
        self.assertEqual(progress["missing_batches"], [])
        self.assertEqual(progress["invalid_batches"], [])
        gate = json.loads(files["full-gate.json"])
        self.assertTrue(gate["ok"], gate)
        self.assertEqual(gate["network_groups"], {"网络可达": 195, "网络异常": 0, "未判定": 0})
        results = json.loads(files["full-results.json"])
        self.assertEqual(len(results["results"]), 211)
        self.assertEqual(
            [entry["snapshot_index"] for entry in results["results"]],
            list(range(211)),
        )
        last_batch = json.loads(files["full-batches/full-batch-batch_010.json"])
        self.assertEqual(last_batch["batch_id"], "batch_010")
        self.assertEqual(last_batch["summary"]["sample_total"], 15)
        first_batch = json.loads(files["full-batches/full-batch-batch_001.json"])
        self.assertEqual(first_batch["summary"]["sample_total"], 20)
        for batch_id in expected_batches:
            clean = json.loads(
                files[f"full-batches/full-batch-{batch_id}.json"]
            )
            self.assertEqual(clean["batch_id"], batch_id)
            self.assertEqual(
                clean["summary"]["sample_total"],
                20 if batch_id != "batch_010" else 15,
            )

    def test_full_shell_targeted_batches_and_failure_stop_with_stdin_drain(self):
        snapshot_data = json.loads(SNAPSHOT.read_text("utf-8"))
        proc, files, raw_left, _batches, log_text = self.execute_full(
            snapshot_data=snapshot_data,
            batch_size=20,
            env_overrides={"FULL_BATCHES": "batch_007,batch_003"},
        )
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(raw_left)
        self.assertEqual(
            log_text.strip().splitlines(),
            ["batch_003 20", "batch_007 20"],
        )
        progress = json.loads(files["full-progress.json"])
        self.assertFalse(progress["complete"])
        self.assertEqual(progress["completed_batches"], ["batch_003", "batch_007"])
        self.assertEqual(progress["completed_sources"], 40)
        self.assertIn("batch_001", progress["missing_batches"])
        self.assertIn("full-batches/full-batch-batch_003.json", files)
        self.assertIn("full-batches/full-batch-batch_007.json", files)
        self.assertNotIn("full-batches/full-batch-batch_001.json", files)
        self.assertNotIn("full-results.json", files)
        failing_gate = json.loads(files["full-gate.json"])
        self.assertFalse(failing_gate["ok"])
        self.assertIn("batch_001", failing_gate["missing_batches"])
        diagnostic = json.loads(files["pilot-diagnostic.json"])
        self.assertEqual(
            (diagnostic["stage"], diagnostic["result"], diagnostic["exit_code"]),
            ("FULL_AGGREGATE", "failed", 1),
        )

        proc2, files2, raw_left2, _batches2, log_text2 = self.execute_full(
            snapshot_data=snapshot_data,
            batch_size=20,
            env_overrides={"FAKE_FULL_FAIL_BATCH": "batch_004"},
        )
        self.assertNotEqual(proc2.returncode, 0)
        self.assertFalse(raw_left2)
        self.assertEqual(
            log_text2.strip().splitlines(),
            [
                "batch_001 20", "batch_002 20", "batch_003 20", "batch_004 20",
            ],
        )
        progress2 = json.loads(files2["full-progress.json"])
        self.assertFalse(progress2["complete"])
        self.assertEqual(
            progress2["completed_batches"],
            ["batch_001", "batch_002", "batch_003"],
        )
        self.assertEqual(progress2["failed_batch_id"], "batch_004")
        self.assertEqual(progress2["next_batch_id"], "batch_004")
        self.assertNotIn("full-batches/full-batch-batch_004.json", files2)
        self.assertNotIn("full-batches/full-batch-batch_005.json", files2)
        self.assertNotIn("full-results.json", files2)
        diagnostic2 = json.loads(files2["pilot-diagnostic.json"])
        self.assertEqual(
            (diagnostic2["stage"], diagnostic2["result"], diagnostic2["exit_code"]),
            ("FULL_BATCH_RESULT_CHECK", "failed", 1),
        )

    def test_full_shell_budget_reserves_wrapup_and_stops_before_next_batch(self):
        snapshot_data = json.loads(SNAPSHOT.read_text("utf-8"))
        with tempfile.TemporaryDirectory() as td:
            clock = Path(td) / "clock.txt"
            clock.write_text("1000", encoding="utf-8")
            proc, files, raw_left, batches, log_text = self.execute_full(
                snapshot_data=snapshot_data,
                batch_size=20,
                env_overrides={
                    "FULL_CLOCK_FILE": _bash_path(clock),
                    "FAKE_FULL_CLOCK_FILE": clock.as_posix(),
                    "FAKE_FULL_ADVANCE_SECONDS": "1000",
                    "FULL_JOB_STARTED_EPOCH": "1000",
                    "FULL_JOB_TIMEOUT_SECONDS": "3000",
                    "FULL_JOB_WRAPUP_RESERVE_SECONDS": "100",
                },
            )
        b1, b2 = batches[0], batches[1]
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(raw_left)
        self.assertEqual(log_text.strip().splitlines(), [f"{b1} 20"])
        self.assertIn(f"job budget insufficient for next batch {b2}", proc.stderr)
        self.assertIn("elapsed 1000s", proc.stderr)
        self.assertIn("remaining 1900s", proc.stderr)
        self.assertIn("reserve 100s", proc.stderr)
        self.assertIn(f"full-batches/full-batch-{b1}.json", files)
        self.assertIn(f"full-batches/full-batch-{b1}.gate.json", files)
        self.assertNotIn(f"full-batches/full-batch-{b2}.json", files)
        self.assertNotIn("full-results.json", files)
        progress = json.loads(files["full-progress.json"])
        self.assertFalse(progress["complete"])
        self.assertEqual(progress["completed_batches"], [b1])
        self.assertEqual(progress["completed_sources"], 20)
        self.assertEqual(progress["missing_batches"], list(batches[1:]))
        self.assertEqual(progress["next_batch_id"], b2)
        failing_gate = json.loads(files["full-gate.json"])
        self.assertFalse(failing_gate["ok"])
        self.assertEqual(failing_gate["missing_batches"], list(batches[1:]))
        diagnostic = json.loads(files["pilot-diagnostic.json"])
        self.assertEqual(
            (diagnostic["stage"], diagnostic["result"], diagnostic["exit_code"]),
            ("FULL_AGGREGATE", "failed", 1),
        )
        # Prior verified sanitized evidence is preserved for same-commit resume.
        self.assertIn("full-validation-context.json", files)
        self.assertEqual(json.loads(files["full-validation-context.json"])["batch_ids"], list(batches))
        joined = "\n".join(files.values())
        for forbidden in ("https://", "http://", "bookSourceUrl", "fixture"):
            self.assertNotIn(forbidden, joined)

    def test_full_shell_resume_reuses_verified_batches_only_for_same_commit(self):
        snapshot_data = json.loads(SNAPSHOT.read_text("utf-8"))
        git_sha = "c" * 40
        first = self.execute_full(
            snapshot_data=snapshot_data,
            batch_size=50,
            env_overrides={"FULL_BATCHES": "batch_001", "GITHUB_SHA": git_sha},
        )
        proc1, files1, raw_left1, batches, log_text1 = first
        self.assertEqual(len(batches), 4)
        expected_counts = [50, 50, 50, 45]
        self.assertEqual(proc1.returncode, 1)
        self.assertFalse(raw_left1)
        self.assertEqual(log_text1.strip().splitlines(), ["batch_001 50"])
        self.assertIn("full-batches/full-batch-batch_001.json", files1)
        self.assertNotIn("full-results.json", files1)

        proc, files, raw_left, _batches, log_text = self.execute_full(
            snapshot_data=snapshot_data,
            batch_size=50,
            resume_files=files1,
            env_overrides={"GITHUB_SHA": git_sha},
        )
        self.assertEqual(
            proc.returncode, 0,
            (proc.stdout, proc.stderr, files.get("pilot-diagnostic.json")),
        )
        self.assertFalse(raw_left)
        expected_log = [
            f"{batch_id} {count}"
            for batch_id, count in zip(batches[1:], expected_counts[1:])
        ]
        self.assertEqual(log_text.strip().splitlines(), expected_log)
        resume_report = json.loads(files["full-resume.json"])
        self.assertEqual(resume_report["resumed_batches"], ["batch_001"])
        self.assertEqual(resume_report["resumed_count"], 1)
        self.assertEqual(resume_report["missing_batches"], list(batches[1:]))
        self.assertEqual(resume_report["git_commit"], git_sha)
        progress = json.loads(files["full-progress.json"])
        self.assertTrue(progress["complete"], progress)
        self.assertEqual(progress["completed_batches"], list(batches))
        gate = json.loads(files["full-gate.json"])
        self.assertTrue(gate["ok"], gate)
        results = json.loads(files["full-results.json"])
        self.assertEqual(len(results["results"]), 211)
        self.assertEqual(len(results["batches"]), 4)
        diagnostic = json.loads(files["pilot-diagnostic.json"])
        self.assertEqual(
            (diagnostic["stage"], diagnostic["result"], diagnostic["exit_code"]),
            ("COMPLETE", "ok", 0),
        )

        # Same snapshot/plan but another Git commit cannot reuse batches.
        bad_proc, bad_files, bad_raw, _bad_batches, bad_log = self.execute_full(
            snapshot_data=snapshot_data,
            batch_size=50,
            resume_files=files1,
            env_overrides={"GITHUB_SHA": "d" * 40},
        )
        self.assertNotEqual(bad_proc.returncode, 0)
        self.assertFalse(bad_raw)
        self.assertEqual(bad_log.strip(), "")
        self.assertIn("Resume artifact verification failed", bad_proc.stderr)
        self.assertNotIn("full-results.json", bad_files)
        self.assertFalse(any(name.startswith("full-batches/") for name in bad_files))

    def test_full_shell_extended_snapshot_interrupted_resume_tamper_reject_and_first_call(self):
        extended_snapshot, manifest = legado_candidates.prepare_candidate_extension(
            SNAPSHOT,
            ROOT / "tests/fixtures/legado-86-export.json",
            ROOT / "tests/fixtures/legado-86-meta.json",
            "weekly",
        )
        self.assertEqual(len(extended_snapshot), 249)
        self.assertEqual(manifest["candidate_count"], 38)
        git_sha = "e" * 40
        first = self.execute_full(
            snapshot_data=extended_snapshot,
            batch_size=50,
            env_overrides={"FULL_BATCHES": "batch_001", "GITHUB_SHA": git_sha},
        )
        proc1, files1, raw_left1, batches, log_text1 = first
        self.assertEqual(len(batches), 5)
        expected_counts = [50, 50, 50, 50, 33]
        self.assertEqual(proc1.returncode, 1)
        self.assertFalse(raw_left1)
        self.assertEqual(log_text1.strip().splitlines(), ["batch_001 50"])
        self.assertIn("full-batches/full-batch-batch_001.json", files1)
        self.assertIn("full-batches/full-batch-batch_001.gate.json", files1)
        self.assertNotIn("full-results.json", files1)
        context = json.loads(files1["full-validation-context.json"])
        self.assertEqual(context["snapshot_sha256"], manifest["snapshot_sha256"])
        self.assertEqual(context["batch_ids"], list(batches))
        self.assertEqual(context["git_commit"], git_sha)

        # Tampered prior gate (extra field) is rejected before any new sampling.
        tampered_files = dict(files1)
        gate_key = "full-batches/full-batch-batch_001.gate.json"
        tampered_gate = json.loads(tampered_files[gate_key])
        tampered_gate["archive_download_url"] = "https://not-allowed.example"
        tampered_files[gate_key] = json.dumps(tampered_gate, ensure_ascii=False, indent=2) + "\n"
        bad_proc, bad_files, bad_raw, _bad_batches, bad_log = self.execute_full(
            snapshot_data=extended_snapshot,
            batch_size=50,
            resume_files=tampered_files,
            env_overrides={"GITHUB_SHA": git_sha},
        )
        self.assertNotEqual(bad_proc.returncode, 0)
        self.assertFalse(bad_raw)
        self.assertEqual(bad_log.strip(), "")
        self.assertIn("Resume artifact verification failed", bad_proc.stderr)
        self.assertNotIn("full-results.json", bad_files)
        self.assertFalse(any(name.startswith("full-batches/") for name in bad_files))

        # Same extended snapshot/plan/commit resumes only the four missing
        # batches; the verified batch_001 is not executed again and the final
        # results cover all 249 sources with a freshly rebuilt gate.
        proc, files, raw_left, _batches, log_text = self.execute_full(
            snapshot_data=extended_snapshot,
            batch_size=50,
            resume_files=files1,
            env_overrides={"GITHUB_SHA": git_sha},
        )
        self.assertEqual(
            proc.returncode, 0,
            (proc.stdout, proc.stderr, files.get("pilot-diagnostic.json")),
        )
        self.assertFalse(raw_left)
        expected_log = [
            f"{batch_id} {count}"
            for batch_id, count in zip(batches[1:], expected_counts[1:])
        ]
        self.assertEqual(log_text.strip().splitlines(), expected_log)
        resume_report = json.loads(files["full-resume.json"])
        self.assertEqual(resume_report["resumed_batches"], ["batch_001"])
        self.assertEqual(resume_report["missing_batches"], list(batches[1:]))
        self.assertEqual(resume_report["git_commit"], git_sha)
        progress = json.loads(files["full-progress.json"])
        self.assertTrue(progress["complete"], progress)
        self.assertEqual(progress["completed_batches"], list(batches))
        gate = json.loads(files["full-gate.json"])
        self.assertTrue(gate["ok"], gate)
        self.assertEqual(gate["batch_count"], 5)
        results = json.loads(files["full-results.json"])
        self.assertEqual(len(results["results"]), 249)
        self.assertEqual(len(results["batches"]), 5)
        rebuilt_batch_gate = json.loads(
            files["full-batches/full-batch-batch_001.gate.json"]
        )
        self.assertEqual(set(rebuilt_batch_gate), set(legado_full.RESUME_GATE_KEYS))
        self.assertNotIn("archive_download_url", rebuilt_batch_gate)
        diagnostic = json.loads(files["pilot-diagnostic.json"])
        self.assertEqual(
            (diagnostic["stage"], diagnostic["result"], diagnostic["exit_code"]),
            ("COMPLETE", "ok", 0),
        )

if __name__ == "__main__":
    unittest.main()
