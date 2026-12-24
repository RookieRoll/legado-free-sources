import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import md3_pilot

SNAPSHOT = ROOT / "dist" / "refresh-20261220" / "legado-free-text-sources.json"
CHECKSUM = ROOT / "dist" / "refresh-20261220" / "SHA256SUMS.txt"
WORKFLOW = ROOT / ".github" / "workflows" / "legado-pilot.yml"
EMU_SCRIPT = ROOT / "ci" / "md3-pilot" / "run-emulator-pilot.sh"
CANARY = ROOT / "ci" / "md3-pilot" / "isolation-canary.py"
SOURCES_WORKFLOW = ROOT / ".github" / "workflows" / "sources.yml"
KOTLIN = ROOT / "ci" / "md3-pilot" / "LegadoPilotInstrumentedTest.kt"
UPSTREAM_PATCH = ROOT / "ci" / "md3-pilot" / "upstream-observation.patch"
COMMIT = "8cd66ced42bb8452ae811859b49bcd8c62be4049"
DIAGNOSTIC_STAGES = {
    "PRE_SCRIPT", "SCRIPT_BOOTSTRAP", "PREPARE_OUTPUT", "CONFIG_VALIDATE",
    "ADB_ROOT", "ADB_WAIT_DEVICE", "ADB_BOOT_CHECK", "ADB_ROOT_UID",
    "APK_FIND", "APK_INSTALL_APP", "APK_INSTALL_TEST", "APP_UID_RESOLVE",
    "RUNNER_RESOLVE", "PROXY_CLEAR", "DEBUG_LOG_SET_RUNTIME",
    "DEBUG_LOG_SET_PERSIST", "LOGCAT_LIMIT", "LOGCAT_CLEAR",
    "DEBUG_LOG_VERIFY", "PROXY_VERIFY", "SELF_POLICY_APPLY",
    "SELF_POLICY_VERIFY", "DEVICE_FILES_CLEAN", "SELF_RUN", "SELF_PULL",
    "SELF_VERIFY", "SELF_INSTALL", "EXTERNAL_PREPARE",
    "SELF_POLICY_REMOVE", "EXTERNAL_POLICY_APPLY",
    "EXTERNAL_POLICY_VERIFY", "CANARY_START", "CANARY_POSITIVE_CONTROL",
    "PLAN_PUSH", "EXTERNAL_RUN", "EXTERNAL_PULL", "CANARY_VERIFY",
    "EXTERNAL_RESULT_CHECK", "EXTERNAL_VERIFY", "EXTERNAL_INSTALL",
    "FULL_PREPARE", "FULL_BATCH_PREPARE", "FULL_BATCH_POLICY_VERIFY",
    "FULL_BATCH_PUSH", "FULL_BATCH_RUN", "FULL_BATCH_PULL",
    "FULL_BATCH_CANARY_VERIFY", "FULL_BATCH_RESULT_CHECK", "FULL_BATCH_VERIFY",
    "FULL_BATCH_INSTALL", "FULL_AGGREGATE", "FULL_MERGE", "FULL_INSTALL",
    "COMPLETE",
}
PRE_SCRIPT_DIAGNOSTIC = (
    '{"schema_version":1,"kind":"md3-pilot-diagnostic","stage":"PRE_SCRIPT",'
    '"result":"running","exit_code":null}'
)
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


FAKE_ADB = """#!/usr/bin/env python3
import os, pathlib, shutil, socket, sys, time

args = sys.argv[1:]
def env(name, default="0"):
    return os.environ.get(name, default)
def emit(value):
    sys.stdout.write(str(value) + "\\n")
def connect(port):
    sock = socket.create_connection(("127.0.0.1", int(port)), 2)
    sock.close()

if not args:
    raise SystemExit(0)
cmd = args[0]
if cmd == "root":
    raise SystemExit(1 if env("FAKE_ADB_ROOT_FAIL", "0") == "1" else 0)
if cmd == "install":
    raise SystemExit(1 if env("FAKE_ADB_INSTALL_FAIL", "0") == "1" else 0)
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
        if env("FAKE_ADB_PERSIST_GET_FAIL", "0") == "1":
            raise SystemExit(1)
        emit(env("FAKE_ADB_PERSIST_PROP", "ERROR")); raise SystemExit(0)
    if "getprop log.tag.sourceDebug" in text:
        emit(env("FAKE_ADB_LOG_PROP", "ERROR")); raise SystemExit(0)
    if "pm list packages -U com.legado.app.debug" in text:
        emit("package:com.legado.app.debug uid:10123"); raise SystemExit(0)
    if "pm list instrumentation" in text:
        if env("FAKE_ADB_RUNNER_MISSING", "0") == "1":
            raise SystemExit(0)
        emit("instrumentation:com.legado.app.debug.test/androidx.test.runner.AndroidJUnitRunner (target=com.legado.app.debug)")
        raise SystemExit(0)
    if "settings get global http_proxy" in text:
        emit("http://127.0.0.1:8080" if env("FAKE_ADB_PROXY_ACTIVE", "0") == "1" else ":0")
        raise SystemExit(0)
    if "settings get global " in text:
        emit("127.0.0.1" if env("FAKE_ADB_PROXY_ACTIVE", "0") == "1" else "null")
        raise SystemExit(0)
    if "setprop log.tag.sourceDebug" in text:
        raise SystemExit(1 if env("FAKE_ADB_SETPROP_FAIL", "0") == "1" else 0)
    if "setprop persist.log.tag.sourceDebug" in text:
        raise SystemExit(1 if env("FAKE_ADB_PERSIST_FAIL", "0") == "1" else 0)
    if "logcat -b default -G 256K" in text:
        flag = env("FAKE_ADB_LOGCAT_G_FAIL", env("FAKE_ADB_LOGCAT_FAIL", "0"))
        raise SystemExit(1 if flag == "1" else 0)
    if "logcat -b default -c" in text:
        flag = env("FAKE_ADB_LOGCAT_C_FAIL", env("FAKE_ADB_LOGCAT_FAIL", "0"))
        raise SystemExit(1 if flag == "1" else 0)
    if "toybox nc" in text:
        if env("FAKE_ADB_CONTROL", "ok") != "ok":
            raise SystemExit(1)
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
        if "LegadoPilotSampleInstrumentedTest" in text:
            if env("FAKE_ADB_SAMPLE_FAIL", "0") == "1":
                raise SystemExit(1)
            shutil.copyfile(
                env("FAKE_SAMPLE_SUMMARY"),
                pathlib.Path(env("FAKE_DEVICE_DIR")) / "md3-pilot-sample-summary.json",
            )
            stop = os.environ.get("FAKE_CANARY_STOP_FILE", "")
            if stop:
                pathlib.Path(stop).write_text("", encoding="utf-8")
                time.sleep(0.2)
            if env("FAKE_ADB_SAMPLE_HIT", "0") == "1":
                parts = text.split("md3CanaryPort ", 1)
                if len(parts) != 2:
                    raise SystemExit(1)
                port = parts[1].split(" ", 1)[0]
                if not port.isdigit():
                    raise SystemExit(1)
                try:
                    connect(port)
                except OSError:
                    raise SystemExit(1)
        else:
            shutil.copyfile(
                env("FAKE_SELF_SUMMARY"),
                pathlib.Path(env("FAKE_DEVICE_DIR")) / "md3-pilot-summary.json",
            )
        raise SystemExit(0)
    raise SystemExit(0)
raise SystemExit(0)
"""


def source(url="https://example.org", search="/s?q=key", explore="", **extra):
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


def self_case(case_id, kind, engine, entry, status="PASS", classification="OK", **extra):
    result = {
        "id": case_id, "kind": kind, "engine": engine, "entry": entry,
        "status": status, "classification": classification,
    }
    result.update(extra)
    return result


def self_summary():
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
            self_case("static_search_chain", "positive", "STATIC", "search",
                      expected_chapter_count=7, expected_marker_count=3,
                      chapter_count=7, chapter_positions=["early", "mid", "late"],
                      content_markers_matched=3),
            self_case("js_search_chain", "positive", "JS", "search",
                      expected_chapter_count=5, expected_marker_count=3,
                      chapter_count=5, chapter_positions=["early", "mid", "late"],
                      content_markers_matched=3),
            self_case("webview_explore_chain", "positive", "WEBVIEW", "explore",
                      expected_chapter_count=5, expected_marker_count=3,
                      chapter_count=5, chapter_positions=["early", "mid", "late"],
                      content_markers_matched=3),
            self_case("negative_empty_content", "negative", "STATIC", "search",
                      classification="CONTENT_EMPTY", expected_classification="CONTENT_EMPTY",
                      expected_stage="content", observed_stage="content",
                      required_request_hits_matched=True),
            self_case("negative_empty_search", "negative", "STATIC", "search",
                      classification="SEARCH_EMPTY", expected_classification="SEARCH_EMPTY",
                      expected_stage="search", observed_stage="search",
                      required_request_hits_matched=True),
        ],
    }


def plan_fixture():
    return {
        "schema_version": 2,
        "selected": 3,
        "seed": "20261224",
        "snapshot_sha256": "0" * 64,
        "samples": [
            {"id": "sample_1", "mode": "static", "entry": "search"},
            {"id": "sample_2", "mode": "js", "entry": "search"},
            {"id": "sample_3", "mode": "webview", "entry": "explore"},
        ],
    }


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


def search_diagnostics(*attempts, retry="NOT_ATTEMPTED"):
    return {"attempts": list(attempts), "retry": retry}


def sample_case(item, status="PASS", classification="OK", **extra):
    case = {
        "id": item["id"], "kind": "sample",
        "planned_entry": item["entry"], "planned_mode": item["mode"],
        "entry": item["entry"], "mode": item["mode"],
        "observed_modes": [item["mode"]] if item["mode"] == "static" else [item["mode"]],
        "verification": "VERIFIED", "path_verified": True,
        "status": status, "classification": classification,
        "stage": "content", "duration_ms": 10,
    }
    if status == "PASS":
        case.update({
            "chapter_count": 20, "chapter_positions": ["early", "mid", "late"],
            "content_quality": {"early": "GOOD", "mid": "GOOD", "late": "GOOD"},
        })
    elif status == "FAIL" and classification == "CONTENT_QUALITY_LOW":
        case.update({
            "chapter_count": 20, "chapter_positions": ["early", "mid", "late"],
            "content_quality": {"early": "GOOD", "mid": "GOOD", "late": "SHORT"},
        })
    case.update(extra)
    if item["entry"] == "search" and "search_diagnostics" not in case:
        if case["status"] == "FAIL" and case["classification"] == "TIMEOUT":
            case["search_diagnostics"] = search_diagnostics(
                search_attempt(outcome="NO_RESPONSE", response_obtained=False)
            )
        else:
            case["search_diagnostics"] = search_diagnostics(search_attempt())
    return case


def sample_summary(statuses=("PASS", "FAIL", "PASS"), plan=None):
    plan = plan or plan_fixture()
    cases = []
    for item, status in zip(plan["samples"], statuses):
        if status == "PASS":
            cases.append(sample_case(item))
        elif status == "UNVERIFIED":
            actual_mode = "js" if item["mode"] == "static" else "static"
            cases.append(sample_case(
                item, status="UNVERIFIED", classification="PATH_UNVERIFIED",
                verification="UNVERIFIED", path_verified=False,
                mode=actual_mode, observed_modes=[actual_mode],
            ))
        elif status == "QUALITY":
            cases.append(sample_case(item, status="FAIL", classification="CONTENT_QUALITY_LOW"))
        else:
            cases.append(sample_case(item, status="FAIL", classification="TIMEOUT", stage="search"))
    return {
        "schema_version": 2,
        "phase": "external",
        "generated_at": "2026-12-24T00:00:00Z",
        "upstream_commit": COMMIT,
        "device": {"sdk_int": 35, "webview_package": "com.google.android.webview", "webview_version": "1"},
        "isolation": {
            "external_mode": True, "system_proxy_direct": True,
            "host_canary_blocked": True, "network_policy_verified": True,
        },
        "summary": {
            "sample_total": len(cases),
            "sample_passed": sum(1 for c in cases if c["status"] == "PASS"),
            "sample_failed": sum(1 for c in cases if c["status"] == "FAIL"),
            "sample_verified": sum(1 for c in cases if c["path_verified"]),
            "sample_unverified": sum(1 for c in cases if not c["path_verified"]),
        },
        "only_summary_no_content": True,
        "cases": cases,
    }


class SampleSelectionTests(unittest.TestCase):
    def test_snapshot_is_pinned_and_not_modified(self):
        expected = CHECKSUM.read_text("utf-8").split()[0]
        before = hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest()
        self.assertEqual(expected, before)
        snapshot = json.loads(SNAPSHOT.read_text("utf-8"))
        md3_pilot.select_samples(snapshot, 3)
        after = hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest()
        self.assertEqual(expected, after)

    def test_controlled_sample_is_deterministic_stratified_and_credential_free(self):
        snapshot = json.loads(SNAPSHOT.read_text("utf-8"))
        first = md3_pilot.select_samples(snapshot, 3, "20261224")
        second = md3_pilot.select_samples(snapshot, 3, "20261224")
        self.assertEqual(first, second)
        self.assertEqual([item["id"] for item in first], ["sample_1", "sample_2", "sample_3"])
        self.assertEqual([item["mode"] for item in first], ["static", "js", "webview"])
        self.assertTrue(all(item["entry"] in {"search", "explore"} for item in first))
        self.assertTrue(all(not md3_pilot._has_credentials(item["source"]) for item in first))
        self.assertTrue(all(item["source"]["bookSourceType"] == 0 for item in first))
        self.assertEqual(md3_pilot.select_samples(snapshot, 0), [])

    def test_minimum_positive_sample_is_single_static_search_with_sanitized_plan(self):
        snapshot = json.loads(SNAPSHOT.read_text("utf-8"))
        self.assertEqual(md3_pilot.MAX_SAMPLES, 3)
        first = md3_pilot.select_samples(snapshot, 1, "20261224")
        second = md3_pilot.select_samples(snapshot, 1, "20261224")
        self.assertEqual(first, second)
        self.assertEqual(len(first), 1)
        self.assertEqual(
            (first[0]["id"], first[0]["mode"], first[0]["entry"]),
            ("sample_1", "static", "search"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "samples.json"
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = md3_pilot.main([
                    "select", "--snapshot", str(SNAPSHOT), "--count", "1",
                    "--seed", "20261224", "--strict", "--output", str(output),
                ])
            self.assertEqual(code, 0)
            plan = json.loads(stdout.getvalue())
            self.assertEqual(plan["selected"], 1)
            self.assertEqual(
                plan["samples"],
                [{"id": "sample_1", "mode": "static", "entry": "search"}],
            )
            self.assertNotIn("http", stdout.getvalue())
            self.assertNotIn("@js:", stdout.getvalue())
            self.assertNotIn("bookSourceUrl", stdout.getvalue())
            selected = json.loads(output.read_text("utf-8"))
            self.assertEqual(len(selected), 1)
            self.assertIn("source", selected[0])

    def test_cli_plan_is_sanitized_and_strict_allows_exact_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "samples.json"
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = md3_pilot.main([
                    "select", "--snapshot", str(SNAPSHOT), "--count", "3",
                    "--seed", "20261224", "--strict", "--output", str(output),
                ])
            self.assertEqual(code, 0)
            plan = json.loads(stdout.getvalue())
            self.assertEqual(plan["schema_version"], 2)
            self.assertEqual(plan["selected"], 3)
            self.assertEqual(plan["seed"], "20261224")
            self.assertEqual(len(plan["snapshot_sha256"]), 64)
            self.assertEqual([s["id"] for s in plan["samples"]],
                             ["sample_1", "sample_2", "sample_3"])
            self.assertEqual([s["mode"] for s in plan["samples"]],
                             ["static", "js", "webview"])
            self.assertEqual([s["entry"] for s in plan["samples"]],
                             ["search", "search", "search"])
            self.assertNotIn("http", stdout.getvalue())
            self.assertNotIn("@js:", stdout.getvalue())
            self.assertNotIn("source", plan["samples"][0])
            self.assertNotIn("bookSourceUrl", stdout.getvalue())
            selected = json.loads(output.read_text("utf-8"))
            self.assertEqual(len(selected), 3)
            self.assertIn("source", selected[0])
            # Strict mode refuses a short plan (only one eligible fixture).
            tiny = Path(tmp) / "tiny.json"
            tiny.write_text(json.dumps([source()]), encoding="utf-8")
            with self.assertRaises(SystemExit):
                md3_pilot.main([
                    "select", "--snapshot", str(tiny), "--count", "2",
                    "--strict", "--output", str(Path(tmp) / "unused.json"),
                ])

    def test_private_local_metadata_and_host_literals_are_not_eligible(self):
        blocked = [
            "http://127.0.0.1", "http://10.0.0.5", "http://10.0.2.2",
            "http://192.168.1.10", "http://169.254.169.254", "http://localhost",
            "http://[fe80::1]", "http://100.64.0.1", "http://100.100.100.200",
            "http://intranet/", "ftp://example.org", "not a url",
        ]
        for url in blocked:
            self.assertFalse(md3_pilot.is_public_source_url(url), url)
        self.assertTrue(md3_pilot.is_public_source_url("https://example.org/path"))
        public = source("https://example.org")
        snap = [public] + [source(url) for url in blocked]
        # Search/explore/rules with private literals are rejected too.
        snap.append(source("https://example.org", search="http://10.0.2.2/s"))
        snap.append(source("https://example.org", explore='[{"title":"x","url":"http://127.0.0.1/x"}]'))
        snap.append(source("https://example.org", ruleSearch={
            "bookList": "li", "name": "a", "bookUrl": "http://169.254.169.254/x"}))
        selected = md3_pilot.select_samples(snap, 3)
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]["source"]["bookSourceUrl"], "https://example.org")
        relative = source("https://example.org", search="/search?q=key")
        self.assertEqual(len(md3_pilot.select_samples([relative], 1)), 1)

    def test_credentials_are_excluded(self):
        bad = [
            source(loginUrl="https://example.org/login"),
            source(loginJs="login()"),
            source(loginUi="login ui"),
            source(loginCheckJs="check()"),
            source(enabledCookieJar=True),
            source(header='{"Authorization":"Bearer x"}'),
            source(header='{"Cookie":"sid=1"}'),
            source(header='{"proxy":"http://example.org:8080"}'),
            source(header="not-json"),
        ]
        self.assertEqual(md3_pilot.select_samples(bad, 3), [])
        safe = source(header='{"User-Agent":"Mozilla/5.0"}')
        self.assertEqual(len(md3_pilot.select_samples([safe], 1)), 1)

    def test_entry_and_mode_classification_matches_source_features(self):
        static = source("https://static.example.org", search="/s?q=key")
        static_placeholder = source("https://static2.example.org", search="/s?q={{key}}&page={{page}}")
        js_expr = source("https://jsexpr.example.org", search="/s?q={{String(3+4)}}")
        js_rule = source("https://js2.example.org", search="/s?q=key")
        js_rule["ruleContent"]["content"] = "@js:result.split('>')[1]"
        web = source("https://web.example.org",
                     search='https://web.example.org/s,{\n  "webView": true\n}')
        snap = [static, static_placeholder, js_expr, js_rule, web]
        selected = md3_pilot.select_samples(snap, 3)
        self.assertEqual([item["mode"] for item in selected],
                         ["static", "js", "webview"])
        self.assertEqual([item["mode"] for item in selected],
                         [md3_pilot._mode_for_entry(item["source"], item["entry"], item["exploreUrl"])[0]
                          for item in selected])
        self.assertEqual(md3_pilot.classify_mode(web), "webview")
        self.assertEqual(md3_pilot.classify_mode(static_placeholder), "static")
        self.assertEqual(md3_pilot.classify_mode(js_expr), "js")
        self.assertEqual(md3_pilot.classify_mode(js_rule), "js")
        self.assertEqual(md3_pilot.classify_mode(static), "static")
        # Malformed webView option is ambiguous and excluded.
        malformed = source("https://bad.example.org",
                           search='https://bad.example.org/s, {"webView": true')
        self.assertEqual(md3_pilot.select_samples([malformed], 1), [])
        with self.assertRaises(ValueError):
            md3_pilot.select_samples(snap, 4)
        with self.assertRaises(ValueError):
            md3_pilot.select_samples(snap, -1)

    def test_explore_only_entry_and_multiline_option(self):
        raw = '玄幻::https://example.org/list, {\n  "webView": true\n}\n历史::https://example.org/old'
        self.assertEqual(
            md3_pilot.first_explore_entry(raw),
            'https://example.org/list, {\n  "webView": true\n}',
        )
        explore_json = json.dumps([
            {"title": "header", "url": ""},
            {"title": "list", "url": "/list?page={{page}}"},
        ])
        explore_only = source("https://example.org", search="", explore=explore_json)
        selected = md3_pilot.select_samples([explore_only], 1)
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]["entry"], "explore")
        self.assertEqual(selected[0]["mode"], "static")
        self.assertEqual(selected[0]["exploreUrl"], "/list?page={{page}}")
        legacy = source("https://example.org", search="", explore=raw,
                        ruleExplore={"bookList": "li", "name": "a", "bookUrl": "a@href"})
        legacy_selected = md3_pilot.select_samples([legacy], 1)
        self.assertEqual(legacy_selected[0]["mode"], "webview")
        self.assertEqual(
            legacy_selected[0]["exploreUrl"],
            'https://example.org/list, {\n  "webView": true\n}',
        )


    def test_three_sample_trial_keeps_original_sample_and_sanitized_plan(self):
        snapshot = json.loads(SNAPSHOT.read_text("utf-8"))
        one = md3_pilot.select_samples(snapshot, 1, "20261224")
        three = md3_pilot.select_samples(snapshot, 3, "20261224")
        self.assertEqual(len(three), 3)
        self.assertEqual(three[0], one[0])
        self.assertEqual([s["id"] for s in three], ["sample_1", "sample_2", "sample_3"])
        self.assertEqual([s["mode"] for s in three], ["static", "js", "webview"])
        self.assertEqual([s["entry"] for s in three], ["search", "search", "search"])
        plan = md3_pilot.plan_summary(three, "20261224", "0" * 64)
        self.assertEqual(plan["selected"], 3)
        self.assertEqual(plan["samples"][0], {
            "id": "sample_1", "mode": "static", "entry": "search",
        })
        text = json.dumps(plan, ensure_ascii=False)
        for forbidden in ("keyword", "source", "http", "诡秘之主", "斗破苍穹"):
            self.assertNotIn(forbidden, text)


class SelfGateTests(unittest.TestCase):
    def test_valid_self_gate(self):
        result = md3_pilot.verify_self(self_summary(), COMMIT)
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual((result["self_total"], result["self_passed"], result["self_failed"]), (5, 5, 0))
        self.assertEqual((result["negative_total"], result["negative_passed"]), (2, 2))
        self.assertEqual(result["phase"], "self")
        self.assertEqual(len(self_summary()["cases"]), 5)

    def test_observation_guard_must_execute_and_pass(self):
        for mutate in (
            lambda raw: raw.pop("observation_guard", None),
            lambda raw: raw.update(observation_guard=None),
            lambda raw: raw.update(observation_guard="SYNTHETIC_PRIVATE_TEXT"),
            lambda raw: raw["observation_guard"].update(executed=False),
            lambda raw: raw["observation_guard"].update(passed=False),
            lambda raw: raw["observation_guard"].update(executed="true"),
            lambda raw: raw["observation_guard"].update(passed=1),
            lambda raw: raw["observation_guard"].pop("executed", None),
            lambda raw: raw["observation_guard"].pop("passed", None),
            lambda raw: raw["observation_guard"].update(extra="SYNTHETIC_PRIVATE_TEXT"),
        ):
            broken = self_summary()
            mutate(broken)
            result = md3_pilot.verify_self(broken, COMMIT)
            self.assertFalse(result["ok"])
            self.assertTrue(
                any("observation_guard" in error for error in result["errors"]),
                result["errors"],
            )
            with self.assertRaises(ValueError):
                md3_pilot.sanitize_self(broken, COMMIT)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            summary_path = tmp_path / "self.raw.json"
            summary_path.write_text(json.dumps(self_summary()), encoding="utf-8")
            out_path = tmp_path / "upload" / "pilot-summary.json"
            out_path.parent.mkdir()
            out_path.write_text("stale", encoding="utf-8")
            broken = self_summary()
            broken["observation_guard"]["passed"] = False
            summary_path.write_text(json.dumps(broken), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                code = md3_pilot.main([
                    "verify-self", "--summary", str(summary_path),
                    "--upstream-commit", COMMIT,
                    "--output", str(tmp_path / "gate.json"),
                    "--sanitized-summary", str(out_path),
                ])
            self.assertNotEqual(code, 0)
            self.assertFalse(out_path.exists())
            self.assertFalse(json.loads((tmp_path / "gate.json").read_text("utf-8"))["ok"])

    def test_self_summary_counts_and_duration_are_whitelisted(self):
        for mutate in (
            lambda raw: raw["summary"].update(self_total=4),
            lambda raw: raw["summary"].update(positive_passed=2),
            lambda raw: raw["summary"].update(negative_passed=False),
            lambda raw: raw["summary"].update(sample_total=3),
            lambda raw: raw["summary"].update(positive_passed="SYNTHETIC_PRIVATE_TEXT"),
            lambda raw: raw["cases"][0].update(duration_ms=-1),
            lambda raw: raw["cases"][0].update(duration_ms=True),
            lambda raw: raw["cases"][0].update(duration_ms="SYNTHETIC_PRIVATE_TEXT"),
            lambda raw: raw["device"].update(sdk_int=-1),
            lambda raw: raw["device"].update(sdk_int=0),
            lambda raw: raw["device"].update(sdk_int=True),
            lambda raw: raw["device"].update(sdk_int="35"),
            lambda raw: raw.update(generated_at="2026-99-99T99:99:99Z"),
        ):
            broken = self_summary()
            mutate(broken)
            self.assertFalse(md3_pilot.verify_self(broken, COMMIT)["ok"])
            with self.assertRaises(ValueError):
                md3_pilot.sanitize_self(broken, COMMIT)

    def test_missing_or_failed_positive_breaks_gate(self):
        broken = self_summary()
        broken["cases"] = [item for item in broken["cases"] if item["id"] != "js_search_chain"]
        self.assertFalse(md3_pilot.verify_self(broken, COMMIT)["ok"])
        broken = self_summary()
        broken["cases"][0]["status"] = "FAIL"
        broken["cases"][0]["classification"] = "TIMEOUT"
        result = md3_pilot.verify_self(broken, COMMIT)
        self.assertFalse(result["ok"])
        self.assertTrue(any("static_search_chain" in error for error in result["errors"]))

    def test_wrong_negative_classification_stage_hits_break_gate(self):
        for mutate in (
            lambda item: item.update(classification="RULE_ERROR"),
            lambda item: item.update(observed_stage="search"),
            lambda item: item.update(expected_stage="setup"),
            lambda item: item.update(required_request_hits_matched=False),
            lambda item: item.pop("observed_stage", None),
        ):
            broken = self_summary()
            mutate(broken["cases"][3])
            self.assertFalse(md3_pilot.verify_self(broken, COMMIT)["ok"])

    def test_positive_requires_exact_chapters_and_all_three_markers(self):
        for index, chapters in ((0, 7), (1, 5), (2, 5)):
            for mutate in (
                lambda item, n=chapters: item.update(chapter_count=n - 1),
                lambda item, n=chapters: item.update(expected_chapter_count=n - 1),
                lambda item: item.update(content_markers_matched=2),
                lambda item: item.pop("expected_marker_count", None),
                lambda item: item.update(chapter_positions=["early", "late"]),
            ):
                broken = self_summary()
                mutate(broken["cases"][index])
                self.assertFalse(md3_pilot.verify_self(broken, COMMIT)["ok"])

    def test_summary_sanitization_and_phase_are_enforced(self):
        leaked = self_summary()
        leaked["cases"][0]["content"] = "do not store chapter text"
        self.assertFalse(md3_pilot.verify_self(leaked, COMMIT)["ok"])
        leaked = self_summary()
        leaked["cases"][0]["status"] = "https://example.org/private"
        self.assertFalse(md3_pilot.verify_self(leaked, COMMIT)["ok"])
        leaked = self_summary()
        leaked["cases"][0]["rules"] = "x"
        self.assertFalse(md3_pilot.verify_self(leaked, COMMIT)["ok"])
        wrong_phase = self_summary()
        wrong_phase["phase"] = "external"
        self.assertFalse(md3_pilot.verify_self(wrong_phase, COMMIT)["ok"])
        wrong_schema = self_summary()
        wrong_schema["schema_version"] = 1
        self.assertFalse(md3_pilot.verify_self(wrong_schema, COMMIT)["ok"])
        unexpected = self_summary()
        unexpected["cases"].append(sample_case(plan_fixture()["samples"][0]))
        self.assertFalse(md3_pilot.verify_self(unexpected, COMMIT)["ok"])


class SampleGateTests(unittest.TestCase):
    def test_valid_external_gate_and_counts(self):
        plan = plan_fixture()
        summary = sample_summary(("PASS", "FAIL", "PASS"), plan)
        result = md3_pilot.verify_samples(summary, plan, COMMIT, 3)
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(result["sample_total"], 3)
        self.assertEqual(result["sample_passed"], 2)
        self.assertEqual(result["sample_failed"], 1)
        self.assertEqual(result["sample_verified"], 3)
        self.assertEqual(result["sample_unverified"], 0)
        self.assertEqual(result["classifications"], {"OK": 2, "TIMEOUT": 1})

    def test_book_source_failure_is_verified_but_isolation_failure_blocks_gate(self):
        plan = plan_fixture()
        plan["selected"] = 1
        plan["samples"] = plan["samples"][:1]
        source_failure = sample_summary(("FAIL",), plan)
        result = md3_pilot.verify_samples(source_failure, plan, COMMIT, 1)
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(
            (
                result["sample_passed"], result["sample_failed"],
                result["sample_verified"], result["sample_unverified"],
            ),
            (0, 1, 1, 0),
        )
        self.assertEqual(result["classifications"], {"TIMEOUT": 1})
        clean = md3_pilot.sanitize_samples(source_failure, plan, COMMIT, 1)
        self.assertEqual(clean["cases"][0]["status"], "FAIL")
        self.assertEqual(clean["cases"][0]["classification"], "TIMEOUT")
        self.assertEqual(clean["summary"]["sample_failed"], 1)
        self.assertEqual(clean["summary"]["sample_passed"], 0)
        for key in sorted(md3_pilot._ISOLATION_KEYS):
            environment_failure = sample_summary(("FAIL",), plan)
            environment_failure["isolation"][key] = False
            env_result = md3_pilot.verify_samples(
                environment_failure, plan, COMMIT, 1
            )
            self.assertFalse(env_result["ok"])
            self.assertTrue(
                any("isolation" in error for error in env_result["errors"]),
                env_result["errors"],
            )
            with self.assertRaises(ValueError):
                md3_pilot.sanitize_samples(environment_failure, plan, COMMIT, 1)

    def test_isolation_flags_are_mandatory(self):
        plan = plan_fixture()
        for key in ("external_mode", "system_proxy_direct", "host_canary_blocked", "network_policy_verified"):
            summary = sample_summary(("PASS", "PASS", "PASS"), plan)
            summary["isolation"][key] = False
            result = md3_pilot.verify_samples(summary, plan, COMMIT, 3)
            self.assertFalse(result["ok"])
            self.assertTrue(any("isolation" in error for error in result["errors"]))
            summary = sample_summary(("PASS", "PASS", "PASS"), plan)
            summary["isolation"].pop(key)
            self.assertFalse(md3_pilot.verify_samples(summary, plan, COMMIT, 3)["ok"])

    def test_plan_binding_mismatch_marks_unverified_and_pass_requires_binding(self):
        plan = plan_fixture()
        summary = sample_summary(("PASS", "FAIL", "PASS"), plan)
        summary["cases"][0]["mode"] = "js"  # actual differs from static plan
        result = md3_pilot.verify_samples(summary, plan, COMMIT, 3)
        self.assertFalse(result["ok"])
        self.assertIn("sample_1", result["unverified_ids"])
        self.assertTrue(any("PASS without verified plan binding" in e for e in result["errors"]))
        # A failed sample with an unverified path is reported as unverified, not as a forged pass.
        summary = sample_summary(("FAIL", "FAIL", "PASS"), plan)
        summary["cases"][0]["mode"] = "js"
        summary["cases"][0]["observed_modes"] = ["js"]
        summary["cases"][0]["verification"] = "UNVERIFIED"
        summary["cases"][0]["path_verified"] = False
        summary["summary"]["sample_verified"] = 2
        summary["summary"]["sample_unverified"] = 1
        result = md3_pilot.verify_samples(summary, plan, COMMIT, 3)
        self.assertTrue(result["ok"], result["errors"])
        self.assertIn("sample_1", result["unverified_ids"])
        self.assertEqual(result["sample_unverified"], 1)
        self.assertEqual(result["sample_verified"], 2)

    def test_unverified_status_and_verified_consistency(self):
        plan = plan_fixture()
        summary = sample_summary(("UNVERIFIED", "PASS", "PASS"), plan)
        result = md3_pilot.verify_samples(summary, plan, COMMIT, 3)
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(result["sample_unverified"], 1)
        self.assertEqual(result["sample_passed"], 2)
        bad = sample_summary(("PASS", "PASS", "PASS"), plan)
        bad["cases"][0]["path_verified"] = False
        self.assertFalse(md3_pilot.verify_samples(bad, plan, COMMIT, 3)["ok"])
        bad = sample_summary(("UNVERIFIED", "PASS", "PASS"), plan)
        bad["cases"][0]["classification"] = "TIMEOUT"
        self.assertFalse(md3_pilot.verify_samples(bad, plan, COMMIT, 3)["ok"])

    def test_pass_requires_good_quality_all_positions_and_observed_mode(self):
        plan = plan_fixture()
        for mutate in (
            lambda item: item["content_quality"].update(late="SHORT"),
            lambda item: item["content_quality"].update(mid="LOW_VARIETY"),
            lambda item: item["content_quality"].pop("late"),
            lambda item: item.pop("content_quality", None),
            lambda item: item.update(chapter_count=2),
            lambda item: item.update(chapter_positions=["early", "late"]),
            lambda item: item.update(observed_modes=["js"]),
        ):
            summary = sample_summary(("PASS", "PASS", "PASS"), plan)
            mutate(summary["cases"][0])
            self.assertFalse(md3_pilot.verify_samples(summary, plan, COMMIT, 3)["ok"])
        quality = sample_summary(("QUALITY", "PASS", "PASS"), plan)
        result = md3_pilot.verify_samples(quality, plan, COMMIT, 3)
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(result["sample_failed"], 1)
        broken = sample_summary(("QUALITY", "PASS", "PASS"), plan)
        broken["cases"][0].pop("content_quality")
        self.assertFalse(md3_pilot.verify_samples(broken, plan, COMMIT, 3)["ok"])

    def test_plan_count_ids_and_extra_fields_are_checked(self):
        plan = plan_fixture()
        self.assertFalse(md3_pilot.verify_samples(sample_summary(("PASS", "PASS", "PASS"), plan), plan, COMMIT, 2)["ok"])
        bad_plan = plan_fixture()
        bad_plan["samples"][0]["mode"] = "unknown"
        self.assertFalse(md3_pilot.verify_samples(sample_summary(("PASS", "PASS", "PASS"), plan), bad_plan, COMMIT, 3)["ok"])
        summary = sample_summary(("PASS", "PASS", "PASS"), plan)
        summary["cases"].pop()
        self.assertFalse(md3_pilot.verify_samples(summary, plan, COMMIT, 3)["ok"])
        summary = sample_summary(("PASS", "PASS", "PASS"), plan)
        summary["cases"][0]["rules"] = "secret"
        self.assertFalse(md3_pilot.verify_samples(summary, plan, COMMIT, 3)["ok"])
        summary = sample_summary(("PASS", "PASS", "PASS"), plan)
        summary["cases"][0]["unexpected"] = 1
        self.assertFalse(md3_pilot.verify_samples(summary, plan, COMMIT, 3)["ok"])
        summary = sample_summary(("PASS", "PASS", "PASS"), plan)
        summary["cases"][0]["stage"] = "https://example.org/"
        self.assertFalse(md3_pilot.verify_samples(summary, plan, COMMIT, 3)["ok"])
        wrong_phase = sample_summary(("PASS", "PASS", "PASS"), plan)
        wrong_phase["phase"] = "self"
        self.assertFalse(md3_pilot.verify_samples(wrong_phase, plan, COMMIT, 3)["ok"])

    def test_cli_verify_commands_write_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            self_path = tmp_path / "self.json"
            self_out = tmp_path / "self-gate.json"
            self_path.write_text(json.dumps(self_summary()), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                code = md3_pilot.main([
                    "verify-self", "--summary", str(self_path),
                    "--upstream-commit", COMMIT, "--output", str(self_out),
                ])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(self_out.read_text("utf-8"))["ok"])
            plan_path = tmp_path / "plan.json"
            sample_path = tmp_path / "sample.json"
            sample_out = tmp_path / "sample-gate.json"
            plan_path.write_text(json.dumps(plan_fixture()), encoding="utf-8")
            sample_path.write_text(json.dumps(sample_summary()), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                code = md3_pilot.main([
                    "verify-samples", "--summary", str(sample_path),
                    "--plan", str(plan_path), "--upstream-commit", COMMIT,
                    "--expected-samples", "3", "--output", str(sample_out),
                ])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(sample_out.read_text("utf-8"))["ok"])


    def test_observed_modes_must_match_actual_mode_and_be_unique(self):
        plan = plan_fixture()
        for mutate in (
            lambda item: item.update(observed_modes=[]),
            lambda item: item.update(observed_modes=["js"]),
            lambda item: item.update(observed_modes=["static", "js"]),
            lambda item: item.update(observed_modes=["static", "static"]),
            lambda item: item.update(mode="js", observed_modes=["static"]),
        ):
            summary = sample_summary(("PASS", "PASS", "PASS"), plan)
            mutate(summary["cases"][0])
            self.assertFalse(md3_pilot.verify_samples(summary, plan, COMMIT, 3)["ok"])
        # A successful sample may report both real paths; webview keeps precedence.
        summary = sample_summary(("PASS", "PASS", "PASS"), plan)
        summary["cases"][2]["observed_modes"] = ["webview", "js"]
        self.assertTrue(md3_pilot.verify_samples(summary, plan, COMMIT, 3)["ok"])
        for observed, mode, index in (
            (["static", "js"], "js", 1),
            (["js", "static"], "js", 1),
            (["js", "webview"], "webview", 2),
            (["static", "webview"], "webview", 2),
        ):
            summary = sample_summary(("PASS", "PASS", "PASS"), plan)
            summary["cases"][index].update(observed_modes=observed, mode=mode)
            self.assertFalse(md3_pilot.verify_samples(summary, plan, COMMIT, 3)["ok"])

    def test_all_statuses_reject_plan_and_path_field_spoofing(self):
        plan = plan_fixture()
        for statuses in (
            ("PASS", "UNVERIFIED", "PASS"),
            ("PASS", "FAIL", "PASS"),
            ("UNVERIFIED", "UNVERIFIED", "UNVERIFIED"),
            ("FAIL", "FAIL", "FAIL"),
        ):
            for index in range(3):
                for mutate in (
                    lambda item: item.update(entry="SYNTHETIC_PRIVATE_TEXT"),
                    lambda item: item.update(
                        entry="explore" if item["planned_entry"] == "search" else "search"
                    ),
                    lambda item: item.update(planned_entry="SYNTHETIC_PRIVATE_TEXT"),
                    lambda item: item.update(mode="SYNTHETIC_PRIVATE_TEXT"),
                    lambda item: item.update(planned_mode="SYNTHETIC_PRIVATE_TEXT"),
                    lambda item: item.update(stage="SYNTHETIC_PRIVATE_TEXT"),
                    lambda item: item.pop("stage", None),
                    lambda item: item.update(classification="SYNTHETIC_PRIVATE_TEXT"),
                ):
                    summary = sample_summary(statuses, plan)
                    mutate(summary["cases"][index])
                    result = md3_pilot.verify_samples(summary, plan, COMMIT, 3)
                    self.assertFalse(
                        result["ok"], (statuses, index, result["errors"])
                    )
                    with self.assertRaises(ValueError):
                        md3_pilot.sanitize_samples(summary, plan, COMMIT, 3)

    def test_pass_requires_content_stage_and_all_copied_fields_are_validated(self):
        plan = plan_fixture()
        for mutate in (
            lambda item: item.update(stage="search"),
            lambda item: item.update(stage="explore"),
            lambda item: item.update(stage="not_started"),
            lambda item: item.update(chapter_count=-1),
            lambda item: item.update(chapter_count=True),
            lambda item: item.update(chapter_count="SYNTHETIC_PRIVATE_TEXT"),
            lambda item: item.update(chapter_positions=["early", "mid"]),
            lambda item: item.update(chapter_positions=["early", "early", "late"]),
            lambda item: item.update(duration_ms=-1),
            lambda item: item.update(duration_ms=True),
            lambda item: item.update(duration_ms="SYNTHETIC_PRIVATE_TEXT"),
            lambda item: item.update(classification="SYNTHETIC_PRIVATE_TEXT"),
            lambda item: item.update(content_quality="SYNTHETIC_PRIVATE_TEXT"),
        ):
            summary = sample_summary(("PASS", "PASS", "PASS"), plan)
            mutate(summary["cases"][0])
            result = md3_pilot.verify_samples(summary, plan, COMMIT, 3)
            self.assertFalse(result["ok"], result["errors"])
            with self.assertRaises(ValueError):
                md3_pilot.sanitize_samples(summary, plan, COMMIT, 3)

        # Non-PASS statuses must also reject malformed copied fields rather than
        # dropping them silently in the sanitized output.
        for statuses, index in ((("PASS", "UNVERIFIED", "PASS"), 1), (("PASS", "FAIL", "PASS"), 1)):
            for mutate in (
                lambda item: item.update(chapter_count=-1),
                lambda item: item.update(chapter_count=False),
                lambda item: item.update(chapter_positions=["early", "late"]),
                lambda item: item.update(chapter_positions=["early", "early", "late"]),
                lambda item: item.update(duration_ms=-5),
                lambda item: item.update(duration_ms="SYNTHETIC_PRIVATE_TEXT"),
            ):
                summary = sample_summary(statuses, plan)
                mutate(summary["cases"][index])
                result = md3_pilot.verify_samples(summary, plan, COMMIT, 3)
                self.assertFalse(result["ok"], (statuses, result["errors"]))
                with self.assertRaises(ValueError):
                    md3_pilot.sanitize_samples(summary, plan, COMMIT, 3)

    def test_external_summary_counts_are_checked(self):
        plan = plan_fixture()
        for mutate in (
            lambda raw: raw["summary"].update(sample_total=2),
            lambda raw: raw["summary"].update(sample_passed=1),
            lambda raw: raw["summary"].update(sample_failed=0),
            lambda raw: raw["summary"].update(sample_verified=2),
            lambda raw: raw["summary"].update(sample_unverified=1),
            lambda raw: raw["summary"].update(self_total=5),
            lambda raw: raw["summary"].update(sample_total="SYNTHETIC_PRIVATE_TEXT"),
        ):
            summary = sample_summary(("PASS", "FAIL", "PASS"), plan)
            mutate(summary)
            result = md3_pilot.verify_samples(summary, plan, COMMIT, 3)
            self.assertFalse(result["ok"], result["errors"])
            with self.assertRaises(ValueError):
                md3_pilot.sanitize_samples(summary, plan, COMMIT, 3)


class SearchDiagnosticGateTests(unittest.TestCase):
    def one_plan(self):
        plan = plan_fixture()
        plan["selected"] = 1
        plan["samples"] = plan["samples"][:1]
        return plan

    def summary_for(self, plan, cases):
        summary = sample_summary(tuple("PASS" for _ in plan["samples"]), plan)
        summary["cases"] = cases
        summary["summary"] = {
            "sample_total": len(cases),
            "sample_passed": sum(1 for c in cases if c["status"] == "PASS"),
            "sample_failed": sum(1 for c in cases if c["status"] == "FAIL"),
            "sample_verified": sum(1 for c in cases if c["path_verified"]),
            "sample_unverified": sum(1 for c in cases if not c["path_verified"]),
        }
        return summary

    def assert_gate(self, summary, plan, ok):
        result = md3_pilot.verify_samples(summary, plan, COMMIT, len(plan["samples"]))
        self.assertEqual(result["ok"], ok, result["errors"])
        if ok:
            clean = md3_pilot.sanitize_samples(summary, plan, COMMIT, len(plan["samples"]))
            self.assertEqual(clean["cases"][0]["search_diagnostics"],
                             summary["cases"][0]["search_diagnostics"])
        else:
            with self.assertRaises(ValueError):
                md3_pilot.sanitize_samples(summary, plan, COMMIT, len(plan["samples"]))
        return result

    def test_empty_result_retries_once_with_a_different_keyword_and_keeps_both_attempts(self):
        plan = self.one_plan()
        item = plan["samples"][0]
        case = sample_case(item, search_diagnostics=search_diagnostics(
            search_attempt(1, outcome="EMPTY_RESULT"),
            search_attempt(2, outcome="RESULTS"),
            retry="DIFFERENT_KEYWORD",
        ))
        self.assert_gate(self.summary_for(plan, [case]), plan, True)
        case = sample_case(item, status="FAIL", classification="SEARCH_EMPTY_AFTER_RETRY",
                           stage="search", search_diagnostics=search_diagnostics(
            search_attempt(1, outcome="EMPTY_RESULT"),
            search_attempt(2, outcome="EMPTY_RESULT"),
            retry="DIFFERENT_KEYWORD",
        ))
        result = self.assert_gate(self.summary_for(plan, [case]), plan, True)
        self.assertEqual(result["classifications"], {"SEARCH_EMPTY_AFTER_RETRY": 1})

    def test_interception_and_rate_limit_do_not_retry_or_bypass(self):
        plan = self.one_plan()
        item = plan["samples"][0]
        for interception, status in (
            ("CAPTCHA_CHALLENGE", 200), ("WAF_CHALLENGE", 200),
            ("ACCESS_DENIED", 403), ("LOGIN_REQUIRED", 200),
        ):
            attempt = search_attempt(outcome="INTERCEPTED", http_status=status,
                                     interception=interception)
            case = sample_case(item, status="FAIL", classification="SEARCH_INTERCEPTED",
                               stage="search", search_diagnostics=search_diagnostics(attempt))
            self.assert_gate(self.summary_for(plan, [case]), plan, True)
            # Interception must never be followed by an alternate-title retry.
            retried = search_diagnostics(
                attempt, search_attempt(2, outcome="RESULTS"), retry="DIFFERENT_KEYWORD"
            )
            bad = sample_case(item, status="FAIL", classification="SEARCH_INTERCEPTED",
                              stage="search", search_diagnostics=retried)
            self.assert_gate(self.summary_for(plan, [bad]), plan, False)
        rate = search_attempt(outcome="RATE_LIMITED", http_status=429,
                              interception="RATE_LIMITED")
        case = sample_case(item, status="FAIL", classification="SEARCH_RATE_LIMITED",
                           stage="search", search_diagnostics=search_diagnostics(rate))
        self.assert_gate(self.summary_for(plan, [case]), plan, True)
        # A retry that hits rate limiting is preserved as two attempts and stops.
        first_empty = search_attempt(1, outcome="EMPTY_RESULT")
        case = sample_case(item, status="FAIL", classification="SEARCH_RATE_LIMITED",
                           stage="search", search_diagnostics=search_diagnostics(
            first_empty, search_attempt(2, outcome="RATE_LIMITED", http_status=429,
                                        interception="RATE_LIMITED"),
            retry="DIFFERENT_KEYWORD",
        ))
        self.assert_gate(self.summary_for(plan, [case]), plan, True)
        http_error = search_attempt(outcome="HTTP_ERROR", http_status=503)
        case = sample_case(item, status="FAIL", classification="SEARCH_HTTP_ERROR",
                           stage="search", search_diagnostics=search_diagnostics(http_error))
        self.assert_gate(self.summary_for(plan, [case]), plan, True)

    def test_no_response_network_error_is_distinct_from_empty_result(self):
        plan = self.one_plan()
        item = plan["samples"][0]
        for classification, error_kind in (
            ("TIMEOUT", "TIMEOUT"), ("DNS_ERROR", "DNS_ERROR"),
            ("TLS_ERROR", "TLS_ERROR"), ("CONNECT_ERROR", "CONNECT_ERROR"),
            ("NETWORK_ERROR", "IO_ERROR"),
        ):
            case = sample_case(item, status="FAIL", classification=classification,
                               stage="search", search_diagnostics=search_diagnostics(
                search_attempt(outcome="NO_RESPONSE", response_obtained=False,
                               error_kind=error_kind)
            ))
            self.assert_gate(self.summary_for(plan, [case]), plan, True)
        no_response = sample_case(item, status="FAIL", classification="SEARCH_EMPTY_AFTER_RETRY",
                                  stage="search", search_diagnostics=search_diagnostics(
            search_attempt(outcome="NO_RESPONSE", response_obtained=False)
        ))
        self.assert_gate(self.summary_for(plan, [no_response]), plan, False)
        empty_network = sample_case(item, status="FAIL", classification="TIMEOUT",
                                    stage="search", search_diagnostics=search_diagnostics(
            search_attempt(1, outcome="EMPTY_RESULT"),
            search_attempt(2, outcome="EMPTY_RESULT"),
            retry="DIFFERENT_KEYWORD",
        ))
        self.assert_gate(self.summary_for(plan, [empty_network]), plan, False)

    def test_missing_diagnostics_fail_closed_and_are_explicitly_classified(self):
        plan = self.one_plan()
        item = plan["samples"][0]
        valid = sample_case(item)
        missing_field = self.summary_for(plan, [sample_case(item)])
        missing_field["cases"][0].pop("search_diagnostics")
        self.assert_gate(missing_field, plan, False)
        missing_field["cases"][0]["classification"] = "SEARCH_DIAGNOSTIC_MISSING"
        missing_field["cases"][0]["status"] = "FAIL"
        missing_field["cases"][0]["stage"] = "search"
        missing_field["summary"]["sample_passed"] = 0
        missing_field["summary"]["sample_failed"] = 1
        missing_field["cases"][0].pop("content_quality", None)
        missing_field["cases"][0].pop("chapter_count", None)
        missing_field["cases"][0].pop("chapter_positions", None)
        self.assert_gate(missing_field, plan, False)
        empty_with_wrong_class = sample_case(item, status="FAIL",
                                             classification="SEARCH_EMPTY_AFTER_RETRY",
                                             stage="search",
                                             search_diagnostics=search_diagnostics())
        self.assert_gate(self.summary_for(plan, [empty_with_wrong_class]), plan, False)
        explicit = sample_case(item, status="FAIL", classification="SEARCH_DIAGNOSTIC_MISSING",
                               stage="search", search_diagnostics=search_diagnostics())
        self.assert_gate(self.summary_for(plan, [explicit]), plan, True)
        partial_missing = sample_case(item, status="FAIL",
                                      classification="SEARCH_DIAGNOSTIC_MISSING",
                                      stage="search", search_diagnostics=search_diagnostics(
            search_attempt(1, outcome="EMPTY_RESULT"), retry="DIFFERENT_KEYWORD"
        ))
        self.assert_gate(self.summary_for(plan, [partial_missing]), plan, False)
        incomplete = sample_case(item, status="FAIL",
                                 classification="SEARCH_DIAGNOSTIC_INCOMPLETE",
                                 stage="search", search_diagnostics=search_diagnostics(
            search_attempt(1, outcome="EMPTY_RESULT"), retry="DIFFERENT_KEYWORD"
        ))
        self.assert_gate(self.summary_for(plan, [incomplete]), plan, True)
        for bad_incomplete in (
            sample_case(item, status="FAIL", classification="SEARCH_DIAGNOSTIC_INCOMPLETE",
                        stage="search", search_diagnostics=search_diagnostics()),
            sample_case(item, status="FAIL", classification="SEARCH_DIAGNOSTIC_INCOMPLETE",
                        stage="search", search_diagnostics=search_diagnostics(
                search_attempt(1, outcome="EMPTY_RESULT")
            )),
            sample_case(item, status="FAIL", classification="SEARCH_DIAGNOSTIC_INCOMPLETE",
                        stage="search", search_diagnostics=search_diagnostics(
                search_attempt(1, outcome="RESULTS"), retry="DIFFERENT_KEYWORD"
            )),
            sample_case(item, status="FAIL", classification="SEARCH_DIAGNOSTIC_INCOMPLETE",
                        stage="search", search_diagnostics=search_diagnostics(
                search_attempt(1, outcome="EMPTY_RESULT"),
                search_attempt(2, outcome="RESULTS"), retry="DIFFERENT_KEYWORD"
            )),
        ):
            self.assert_gate(self.summary_for(plan, [bad_incomplete]), plan, False)
        bad_partial = sample_case(item, status="FAIL", classification="SEARCH_DIAGNOSTIC_MISSING",
                                  stage="search", search_diagnostics=search_diagnostics(
            search_attempt(1, outcome="EMPTY_RESULT")
        ))
        self.assert_gate(self.summary_for(plan, [bad_partial]), plan, False)
        # Explore samples have no search diagnostics and cannot carry one.
        three = plan_fixture()
        explore_case = sample_case(three["samples"][2])
        self.assertNotIn("search_diagnostics", explore_case)
        self.assert_gate(self.summary_for(three, [sample_case(three["samples"][0]),
                                                  sample_case(three["samples"][1]),
                                                  explore_case]), three, True)
        explore_case["search_diagnostics"] = search_diagnostics()
        self.assert_gate(self.summary_for(three, [sample_case(three["samples"][0]),
                                                  sample_case(three["samples"][1]),
                                                  explore_case]), three, False)

    def test_retry_attempt_count_and_outcome_consistency_are_enforced(self):
        plan = self.one_plan()
        item = plan["samples"][0]
        cases = [
            sample_case(item, status="FAIL", classification="SEARCH_EMPTY_AFTER_RETRY",
                        stage="search", search_diagnostics=search_diagnostics(
                search_attempt(1, outcome="EMPTY_RESULT"),
            )),
            sample_case(item, search_diagnostics=search_diagnostics(
                search_attempt(1, outcome="EMPTY_RESULT"),
                search_attempt(2, outcome="RESULTS"),
                retry="NOT_ATTEMPTED",
            )),
            sample_case(item, search_diagnostics=search_diagnostics(
                search_attempt(1, outcome="RESULTS"),
                search_attempt(2, outcome="RESULTS"), retry="DIFFERENT_KEYWORD",
            )),
            sample_case(item, search_diagnostics=search_diagnostics(
                search_attempt(1, outcome="EMPTY_RESULT"),
                search_attempt(2, outcome="EMPTY_RESULT"),
                search_attempt(3, outcome="RESULTS"), retry="DIFFERENT_KEYWORD",
            )),
            sample_case(item, status="FAIL", classification="SEARCH_EMPTY_AFTER_RETRY",
                        stage="search", search_diagnostics=search_diagnostics(
                search_attempt(1, outcome="EMPTY_RESULT"),
                search_attempt(2, outcome="RESULTS"), retry="DIFFERENT_KEYWORD",
            )),
        ]
        for case in cases:
            self.assert_gate(self.summary_for(plan, [case]), plan, False)

    def test_synthetic_unknown_status_is_not_treated_as_real_2xx_or_http_error(self):
        plan = self.one_plan()
        item = plan["samples"][0]
        unknown = search_attempt(
            outcome="STATUS_UNKNOWN", http_status=None, http_status_known=False,
            response_length_bytes=1536,
        )
        case = sample_case(item, status="FAIL", classification="SEARCH_STATUS_UNKNOWN",
                           stage="search", search_diagnostics=search_diagnostics(unknown))
        self.assert_gate(self.summary_for(plan, [case]), plan, True)
        sanitized = md3_pilot.sanitize_samples(self.summary_for(plan, [case]), plan, COMMIT, 1)
        attempt = sanitized["cases"][0]["search_diagnostics"]["attempts"][0]
        self.assertEqual(attempt["outcome"], "STATUS_UNKNOWN")
        self.assertFalse(attempt["http_status_known"])
        self.assertIsNone(attempt["http_status"])
        self.assertEqual(attempt["response_length_bytes"], 1536)
        # Normal parsed results continue even when the synthetic status is unknown.
        pass_case = sample_case(item, search_diagnostics=search_diagnostics(
            search_attempt(outcome="RESULTS", http_status=None, http_status_known=False)
        ))
        result = self.assert_gate(self.summary_for(plan, [pass_case]), plan, True)
        self.assertEqual((result["sample_passed"], result["sample_failed"]), (1, 0))
        # Unknown status still carries body-based interception classification.
        intercepted = sample_case(item, status="FAIL", classification="SEARCH_INTERCEPTED",
                                  stage="search", search_diagnostics=search_diagnostics(
            search_attempt(outcome="INTERCEPTED", http_status=None, http_status_known=False,
                           interception="CAPTCHA_CHALLENGE")
        ))
        self.assert_gate(self.summary_for(plan, [intercepted]), plan, True)
        # Unknown status can never be reported as HTTP_ERROR or trigger alternate-keyword retry.
        for bad in (
            sample_case(item, status="FAIL", classification="SEARCH_HTTP_ERROR",
                        stage="search", search_diagnostics=search_diagnostics(
                search_attempt(outcome="HTTP_ERROR", http_status=None, http_status_known=False)
            )),
            sample_case(item, status="FAIL", classification="SEARCH_EMPTY_AFTER_RETRY",
                        stage="search", search_diagnostics=search_diagnostics(
                search_attempt(1, outcome="EMPTY_RESULT", http_status=None,
                               http_status_known=False),
                search_attempt(2, outcome="EMPTY_RESULT", http_status=None,
                               http_status_known=False),
                retry="DIFFERENT_KEYWORD",
            )),
            sample_case(item, status="FAIL", classification="SEARCH_STATUS_UNKNOWN",
                        stage="search", search_diagnostics=search_diagnostics(
                search_attempt(outcome="STATUS_UNKNOWN", http_status=200,
                               http_status_known=True)
            )),
            sample_case(item, status="FAIL", classification="SEARCH_STATUS_UNKNOWN",
                        stage="search", search_diagnostics=search_diagnostics(
                search_attempt(outcome="STATUS_UNKNOWN", http_status=200,
                               http_status_known=False)
            )),
            sample_case(item, search_diagnostics=search_diagnostics(
                search_attempt(outcome="RESULTS", http_status=None, http_status_known=True)
            )),
            sample_case(item, search_diagnostics=search_diagnostics(
                search_attempt(outcome="RESULTS", http_status=200, http_status_known="true")
            )),
        ):
            self.assert_gate(self.summary_for(plan, [bad]), plan, False)

    def test_explicit_diagnosis_priority_and_incomplete_retry_keep_mixed_three_batch(self):
        plan = plan_fixture()
        plan["selected"] = 3
        plan["samples"] = [
            {"id": "sample_1", "mode": "static", "entry": "search"},
            {"id": "sample_2", "mode": "js", "entry": "search"},
            {"id": "sample_3", "mode": "webview", "entry": "search"},
        ]
        items = plan["samples"]
        # First sample passes; second has a real 2xx interception diagnostic while
        # parsing threw (classification must prefer the explicit interception);
        # third WebView/search has unknown synthetic status and is not an HTTP error.
        mixed = self.summary_for(plan, [
            sample_case(items[0]),
            sample_case(items[1], status="FAIL", classification="SEARCH_INTERCEPTED",
                        stage="search", search_diagnostics=search_diagnostics(
                search_attempt(outcome="INTERCEPTED", http_status=200,
                               interception="CAPTCHA_CHALLENGE")
            )),
            sample_case(items[2], status="FAIL", classification="SEARCH_STATUS_UNKNOWN",
                        stage="search", search_diagnostics=search_diagnostics(
                search_attempt(outcome="STATUS_UNKNOWN", http_status=None,
                               http_status_known=False)
            )),
        ])
        result = self.assert_gate(mixed, plan, True)
        self.assertEqual(
            (result["sample_total"], result["sample_passed"], result["sample_failed"],
             result["sample_verified"], result["sample_unverified"]),
            (3, 1, 2, 3, 0),
        )
        self.assertEqual(
            result["classifications"],
            {"OK": 1, "SEARCH_INTERCEPTED": 1, "SEARCH_STATUS_UNKNOWN": 1},
        )
        clean = md3_pilot.sanitize_samples(mixed, plan, COMMIT, 3)
        self.assertEqual([c["classification"] for c in clean["cases"]],
                         ["OK", "SEARCH_INTERCEPTED", "SEARCH_STATUS_UNKNOWN"])
        # Second request throwing before its observation keeps only the first
        # evidence and marks diagnostics incomplete instead of fabricating a response;
        # the other two samples still deliver the batch.
        incomplete = self.summary_for(plan, [
            sample_case(items[0]),
            sample_case(items[1], status="FAIL", classification="SEARCH_DIAGNOSTIC_INCOMPLETE",
                        stage="search", search_diagnostics=search_diagnostics(
                search_attempt(1, outcome="EMPTY_RESULT"), retry="DIFFERENT_KEYWORD"
            )),
            sample_case(items[2], search_diagnostics=search_diagnostics(
                search_attempt(outcome="RESULTS", http_status=None, http_status_known=False)
            )),
        ])
        result = self.assert_gate(incomplete, plan, True)
        self.assertEqual(
            (result["sample_total"], result["sample_passed"], result["sample_failed"],
             result["sample_verified"], result["sample_unverified"]),
            (3, 2, 1, 3, 0),
        )
        clean = md3_pilot.sanitize_samples(incomplete, plan, COMMIT, 3)
        diag = clean["cases"][1]["search_diagnostics"]
        self.assertEqual(diag["retry"], "DIFFERENT_KEYWORD")
        self.assertEqual(len(diag["attempts"]), 1)
        self.assertEqual(diag["attempts"][0]["outcome"], "EMPTY_RESULT")
        self.assertEqual(clean["cases"][1]["classification"], "SEARCH_DIAGNOSTIC_INCOMPLETE")

    def test_search_diagnostics_whitelist_rejects_leaks_and_spoofed_values(self):
        plan = self.one_plan()
        item = plan["samples"][0]
        base_diag = search_diagnostics(
            search_attempt(1, outcome="EMPTY_RESULT"),
            search_attempt(2, outcome="RESULTS"),
            retry="DIFFERENT_KEYWORD",
        )
        mutations = [
            lambda d: d["attempts"][1].update(keyword="SYNTHETIC_PRIVATE_TEXT"),
            lambda d: d["attempts"][1].update(query="SYNTHETIC_PRIVATE_TEXT"),
            lambda d: d["attempts"][1].update(url="SYNTHETIC_PRIVATE_TEXT"),
            lambda d: d["attempts"][1].update(headers="SYNTHETIC_PRIVATE_TEXT"),
            lambda d: d["attempts"][1].update(body="SYNTHETIC_PRIVATE_TEXT"),
            lambda d: d["attempts"][1].update(unexpected="SYNTHETIC_PRIVATE_TEXT"),
            lambda d: d["attempts"][1].update(response_length_unit="characters"),
            lambda d: d["attempts"][1].update(http_status=True),
            lambda d: d["attempts"][1].update(http_status=99),
            lambda d: d["attempts"][1].update(http_status=600),
            lambda d: d["attempts"][1].update(http_status="SYNTHETIC_PRIVATE_TEXT"),
            lambda d: d["attempts"][1].update(http_status_known="true"),
            lambda d: d["attempts"][1].update(http_status_known=False),
            lambda d: d["attempts"][1].update(response_length_bytes=-1),
            lambda d: d["attempts"][1].update(response_length_bytes=True),
            lambda d: d["attempts"][1].update(response_length_bytes="SYNTHETIC_PRIVATE_TEXT"),
            lambda d: d["attempts"][1].update(response_obtained="true"),
            lambda d: d["attempts"][1].update(outcome="SYNTHETIC_PRIVATE_TEXT"),
            lambda d: d["attempts"][1].update(interception="SYNTHETIC_PRIVATE_TEXT"),
            lambda d: d["attempts"][1].update(error_kind="SYNTHETIC_PRIVATE_TEXT"),
            lambda d: d["attempts"][1].update(
                outcome="INTERCEPTED", interception="RATE_LIMITED"),
            lambda d: d["attempts"][1].update(outcome="RESULTS", http_status=503),
            lambda d: d["attempts"][1].update(attempt=3),
            lambda d: d.update(retry="SYNTHETIC_PRIVATE_TEXT"),
            lambda d: d.update(unexpected="SYNTHETIC_PRIVATE_TEXT"),
        ]
        for mutate in mutations:
            diag = json.loads(json.dumps(base_diag))
            mutate(diag)
            case = sample_case(item, search_diagnostics=diag)
            result = self.assert_gate(self.summary_for(plan, [case]), plan, False)
            self.assertNotIn("SYNTHETIC_PRIVATE_TEXT", json.dumps(result))
        # A no-response record cannot spoof status/length/interception or error kind.
        for mutate in (
            lambda d: d["attempts"][0].update(http_status=200),
            lambda d: d["attempts"][0].update(http_status_known=True),
            lambda d: d["attempts"][0].update(response_length_bytes=10),
            lambda d: d["attempts"][0].update(interception="CAPTCHA_CHALLENGE"),
            lambda d: d["attempts"][0].update(error_kind="NONE"),
        ):
            diag = search_diagnostics(
                search_attempt(outcome="NO_RESPONSE", response_obtained=False)
            )
            mutate(diag)
            case = sample_case(item, status="FAIL", classification="TIMEOUT",
                               stage="search", search_diagnostics=diag)
            self.assert_gate(self.summary_for(plan, [case]), plan, False)
        clean = md3_pilot.sanitize_samples(
            self.summary_for(plan, [sample_case(item, search_diagnostics=base_diag)]),
            plan, COMMIT, 1,
        )
        text = json.dumps(clean, ensure_ascii=False)
        for forbidden in ("keyword", "query", "url", "headers", "body", "http://", "@js:"):
            self.assertNotIn(forbidden, text)


class ArtifactSanitizationTests(unittest.TestCase):
    def test_sanitize_self_rebuilds_only_whitelisted_fields(self):
        clean = md3_pilot.sanitize_self(self_summary(), COMMIT)
        self.assertEqual(clean, self_summary())
        self.assertEqual(set(clean), md3_pilot._SELF_TOP_KEYS)
        for case in clean["cases"]:
            self.assertTrue(set(case) <= md3_pilot._SELF_CASE_KEYS)
        for mutate in (
            lambda raw: raw["cases"][0].update(content="private chapter body"),
            lambda raw: raw["cases"][0].update(unexpected="x"),
            lambda raw: raw["cases"][0].update(status="https://example.org/private"),
            lambda raw: raw.update(phase="external"),
            lambda raw: raw["cases"][0].update(content_markers_matched=2),
            lambda raw: raw.update(generated_at="raw chapter body in timestamp"),
            lambda raw: raw["device"].update(webview_version="private chapter body"),
            lambda raw: raw["device"].update(webview_package="not a package"),
            lambda raw: raw["observation_guard"].update(executed=False),
            lambda raw: raw["observation_guard"].update(passed=False),
            lambda raw: raw.pop("observation_guard", None),
        ):
            raw = self_summary()
            mutate(raw)
            with self.assertRaises(ValueError):
                md3_pilot.sanitize_self(raw, COMMIT)

    def test_sanitize_samples_rebuilds_only_whitelisted_fields(self):
        plan = plan_fixture()
        raw = sample_summary(("PASS", "UNVERIFIED", "QUALITY"), plan)
        clean = md3_pilot.sanitize_samples(raw, plan, COMMIT, 3)
        self.assertEqual(set(clean), md3_pilot._EXTERNAL_TOP_KEYS)
        self.assertEqual(set(clean["isolation"]), md3_pilot._ISOLATION_KEYS)
        self.assertTrue(all(clean["isolation"].values()))
        self.assertEqual(clean["summary"], {
            "sample_total": 3, "sample_passed": 1, "sample_failed": 1,
            "sample_verified": 2, "sample_unverified": 1,
        })
        for case in clean["cases"]:
            self.assertTrue(set(case) <= md3_pilot._SAMPLE_CASE_KEYS)
        self.assertEqual([c["id"] for c in clean["cases"]],
                         ["sample_1", "sample_2", "sample_3"])
        for mutate in (
            lambda item: item.update(content="private chapter body"),
            lambda item: item.update(unexpected=1),
            lambda item: item.update(rules="secret rule"),
            lambda item: item.update(stage="https://example.org/private"),
            lambda item: item.update(verification="VERIFIED", path_verified=False),
            lambda item: item.update(stage="search"),
            lambda item: item.update(classification="SYNTHETIC_PRIVATE_TEXT"),
        ):
            broken = sample_summary(("PASS", "PASS", "PASS"), plan)
            mutate(broken["cases"][0])
            with self.assertRaises(ValueError):
                md3_pilot.sanitize_samples(broken, plan, COMMIT, 3)

        # Reported spoofing case: a non-PASS case cannot carry synthetic plan or
        # actual fields into the rebuilt upload summary.
        broken = sample_summary(("PASS", "UNVERIFIED", "PASS"), plan)
        broken["cases"][1]["entry"] = "SYNTHETIC_PRIVATE_TEXT"
        broken["cases"][1]["planned_mode"] = "SYNTHETIC_PRIVATE_TEXT"
        broken["cases"][0]["stage"] = "search"
        result = md3_pilot.verify_samples(broken, plan, COMMIT, 3)
        self.assertFalse(result["ok"])
        with self.assertRaises(ValueError):
            md3_pilot.sanitize_samples(broken, plan, COMMIT, 3)
        self.assertNotIn("SYNTHETIC_PRIVATE_TEXT", json.dumps(result))

    def test_cli_sanitized_summary_exists_only_after_full_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "raw"
            out_dir = tmp_path / "upload"
            raw_dir.mkdir()
            out_dir.mkdir()
            plan_path = tmp_path / "plan.json"
            plan_path.write_text(json.dumps(plan_fixture()), encoding="utf-8")

            self_path = raw_dir / "self.raw.json"
            self_path.write_text(json.dumps(self_summary()), encoding="utf-8")
            self_clean = out_dir / "pilot-summary.json"
            self_gate = raw_dir / "self-gate.json"
            with contextlib.redirect_stdout(io.StringIO()):
                code = md3_pilot.main([
                    "verify-self", "--summary", str(self_path),
                    "--upstream-commit", COMMIT, "--output", str(self_gate),
                    "--sanitized-summary", str(self_clean),
                ])
            self.assertEqual(code, 0)
            self.assertTrue(self_gate.exists())
            self.assertEqual(json.loads(self_clean.read_text("utf-8")), self_summary())

            sample_path = raw_dir / "sample.raw.json"
            sample_path.write_text(json.dumps(sample_summary()), encoding="utf-8")
            sample_clean = out_dir / "sample-summary.json"
            sample_gate = raw_dir / "sample-gate.json"
            with contextlib.redirect_stdout(io.StringIO()):
                code = md3_pilot.main([
                    "verify-samples", "--summary", str(sample_path),
                    "--plan", str(plan_path), "--upstream-commit", COMMIT,
                    "--expected-samples", "3", "--output", str(sample_gate),
                    "--sanitized-summary", str(sample_clean),
                ])
            self.assertEqual(code, 0)
            self.assertTrue(sample_gate.exists())
            self.assertEqual(
                json.loads(sample_clean.read_text("utf-8"))["summary"]["sample_total"], 3
            )

            # Even if an artifact path is pre-created, a leaky/invalid raw summary
            # must not replace it or create a fresh sanitized summary.
            leaky_self = self_summary()
            leaky_self["cases"][0]["content"] = "raw chapter text must not escape"
            self_path.write_text(json.dumps(leaky_self), encoding="utf-8")
            self_clean.write_text("stale", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                code = md3_pilot.main([
                    "verify-self", "--summary", str(self_path),
                    "--upstream-commit", COMMIT, "--output", str(self_gate),
                    "--sanitized-summary", str(self_clean),
                ])
            self.assertNotEqual(code, 0)
            self.assertFalse(self_clean.exists())
            self.assertFalse(json.loads(self_gate.read_text("utf-8"))["ok"])

            leaky_sample = sample_summary(("PASS", "PASS", "PASS"), plan_fixture())
            leaky_sample["cases"][0]["body"] = "raw chapter text must not escape"
            sample_path.write_text(json.dumps(leaky_sample), encoding="utf-8")
            sample_clean.write_text("stale", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                code = md3_pilot.main([
                    "verify-samples", "--summary", str(sample_path),
                    "--plan", str(plan_path), "--upstream-commit", COMMIT,
                    "--expected-samples", "3", "--output", str(sample_gate),
                    "--sanitized-summary", str(sample_clean),
                ])
            self.assertNotEqual(code, 0)
            self.assertFalse(sample_clean.exists())
            self.assertFalse(json.loads(sample_gate.read_text("utf-8"))["ok"])

            # The exact manager repro (synthetic fields in UNVERIFIED case,
            # PASS stage changed) must also be intercepted before upload.
            spoofed = sample_summary(("PASS", "UNVERIFIED", "PASS"), plan_fixture())
            spoofed["cases"][1]["entry"] = "SYNTHETIC_PRIVATE_TEXT"
            spoofed["cases"][1]["planned_mode"] = "SYNTHETIC_PRIVATE_TEXT"
            spoofed["cases"][0]["stage"] = "search"
            sample_path.write_text(json.dumps(spoofed), encoding="utf-8")
            sample_clean.write_text("stale", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                code = md3_pilot.main([
                    "verify-samples", "--summary", str(sample_path),
                    "--plan", str(plan_path), "--upstream-commit", COMMIT,
                    "--expected-samples", "3", "--output", str(sample_gate),
                    "--sanitized-summary", str(sample_clean),
                ])
            self.assertNotEqual(code, 0)
            self.assertFalse(sample_clean.exists())
            gate_text = sample_gate.read_text("utf-8")
            self.assertFalse(json.loads(gate_text)["ok"])
            self.assertNotIn("SYNTHETIC_PRIVATE_TEXT", gate_text)


class ArtifactShellInterceptionTests(unittest.TestCase):
    def assert_diagnostic(self, files, stage, result, exit_code):
        raw = files.get("pilot-diagnostic.json")
        self.assertIsNotNone(raw, "missing sanitized pilot diagnostic")
        doc = json.loads(raw)
        self.assertEqual(
            set(doc), {"schema_version", "kind", "stage", "result", "exit_code"}
        )
        self.assertEqual(doc["schema_version"], 1)
        self.assertEqual(doc["kind"], "md3-pilot-diagnostic")
        self.assertIn(doc["stage"], DIAGNOSTIC_STAGES)
        self.assertIn(doc["result"], {"running", "failed", "ok"})
        if result == "running":
            self.assertIsNone(doc["exit_code"])
        else:
            self.assertIsInstance(doc["exit_code"], int)
        self.assertEqual(
            (doc["stage"], doc["result"], doc["exit_code"]),
            (stage, result, exit_code),
        )

    @unittest.skipUnless(BASH, "bash is required for shell artifact interception test")
    def test_shell_keeps_raw_device_summaries_out_of_upload_directory(self):
        def execute(self_fixture, sample_fixture=None, sample_count="0",
                    env_overrides=None, canary_source=None, plan_data=None,
                    pilot_samples_data=None):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                workspace = root / "workspace"
                output = workspace / "pilot-output"
                output.mkdir(parents=True)
                tools_dir = workspace / "tools"
                tools_dir.mkdir()
                shutil.copyfile(ROOT / "tools" / "md3_pilot.py", tools_dir / "md3_pilot.py")
                canary_dir = workspace / "ci" / "md3-pilot"
                canary_dir.mkdir(parents=True)
                shutil.copyfile(CANARY, canary_dir / "isolation-canary.py")
                if canary_source is not None:
                    (canary_dir / "isolation-canary.py").write_text(
                        canary_source, encoding="utf-8", newline="\n"
                    )
                app_apk = workspace / "upstream" / "app" / "build" / "outputs" / "apk" / "app" / "debug"
                app_apk.mkdir(parents=True)
                (app_apk / "app.apk").write_bytes(b"apk")
                test_apk = workspace / "upstream" / "app" / "build" / "outputs" / "apk" / "androidTest" / "app" / "debug"
                test_apk.mkdir(parents=True)
                (test_apk / "test.apk").write_bytes(b"apk")
                (output / "sample-plan.json").write_text(
                    json.dumps(plan_data if plan_data is not None else plan_fixture()),
                    encoding="utf-8",
                )
                (output / "pilot-samples.json").write_text(
                    json.dumps(
                        pilot_samples_data if pilot_samples_data is not None
                        else [{"id": "sample_1"}, {"id": "sample_2"}, {"id": "sample_3"}]
                    ),
                    encoding="utf-8",
                )
                runner_temp = root / "runner-temp"
                runner_temp.mkdir()
                device_dir = root / "fake-device"
                device_dir.mkdir()
                fake_bin = root / "fake-bin"
                fake_bin.mkdir()
                fixtures = root / "fixtures"
                fixtures.mkdir()
                adb = fake_bin / "adb"
                adb.write_text(FAKE_ADB, encoding="utf-8", newline="\n")
                os.chmod(adb, 0o755)
                self_file = fixtures / "self.json"
                self_file.write_text(json.dumps(self_fixture), encoding="utf-8")
                sample_file = fixtures / "sample.json"
                sample_file.write_text(
                    json.dumps(sample_fixture if sample_fixture is not None else sample_summary()),
                    encoding="utf-8",
                )
                env = os.environ.copy()
                # CI's full-validation workflow exports FULL_VALIDATION=1 globally.
                # Normal/external fixtures must explicitly opt out and drop full-only
                # variables so they keep exercising the ordinary 0/3 script paths.
                for full_key in ("FULL_VALIDATION", "FULL_BATCHES", "FULL_SNAPSHOT"):
                    env.pop(full_key, None)
                env.update({
                    "GITHUB_WORKSPACE": _bash_path(workspace),
                    "RUNNER_TEMP": _bash_path(runner_temp),
                    "SAMPLE_COUNT": sample_count,
                    "FULL_VALIDATION": "0",
                    "FULL_BATCHES": "",
                    "FULL_SNAPSHOT": "",
                    "UPSTREAM_COMMIT": COMMIT,
                    "FAKE_DEVICE_DIR": device_dir.as_posix(),
                    "FAKE_SELF_SUMMARY": self_file.as_posix(),
                    "FAKE_SAMPLE_SUMMARY": sample_file.as_posix(),
                    "FAKE_CANARY_STOP_FILE": (runner_temp / "canary.stop").as_posix(),
                })
                if env_overrides:
                    env.update(env_overrides)
                command = (
                    f'export PATH="{_bash_path(fake_bin)}:$PATH"; '
                    f'bash "{_bash_path(EMU_SCRIPT)}"'
                )
                try:
                    proc = subprocess.run(
                        [BASH, "-lc", command], cwd=str(workspace), env=env,
                        capture_output=True, text=True, timeout=180,
                    )
                except subprocess.TimeoutExpired as exc:
                    raise AssertionError(
                        "pilot shell fixture timed out: "
                        f"sample_count={sample_count}, overrides={env_overrides}, "
                        f"custom_canary={canary_source is not None}"
                    ) from exc
                files = {
                    path.name: path.read_text("utf-8")
                    for path in output.iterdir() if path.is_file()
                }
                raw_root_left = (runner_temp / "md3-pilot-raw").exists()
                return proc, files, raw_root_left

        # Valid self summary is rebuilt into the upload directory; raw temp dir
        # is gone. A refused persisted write is tolerated only when the separate
        # persist readback succeeds and is empty (or ERROR) while the runtime tag
        # still reads back strictly as ERROR.
        proc, files, raw_left = execute(
            self_summary(),
            env_overrides={"FAKE_ADB_PERSIST_FAIL": "1", "FAKE_ADB_PERSIST_PROP": ""},
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        self.assertFalse(raw_left)
        self.assertIn("pilot-summary.json", files)
        self.assertIn("gate.json", files)
        self.assertTrue(json.loads(files["gate.json"])["ok"])
        self.assertNotIn("pilot-samples.json", files)
        self.assert_diagnostic(files, "COMPLETE", "ok", 0)

        # Failures before the first policy-file write must still leave a
        # sanitized artifact identifying the exact enum stage and exit code.
        for env_override, stage in (
            ({"FAKE_ADB_ROOT_FAIL": "1"}, "ADB_ROOT"),
            ({"FAKE_ADB_RUNNER_MISSING": "1"}, "RUNNER_RESOLVE"),
            ({"FAKE_ADB_PROXY_ACTIVE": "1"}, "PROXY_VERIFY"),
        ):
            proc, files, raw_left = execute(
                self_summary(), env_overrides=env_override
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(raw_left)
            self.assertNotIn("pilot-summary.json", files)
            self.assertNotIn("gate.json", files)
            self.assertNotIn("emulator-network-policy.txt", files)
            self.assert_diagnostic(files, stage, "failed", 1)

        # A self summary with unexpected content must never reach the upload dir.
        leaky_self = self_summary()
        leaky_self["cases"][0]["content"] = "raw chapter text must not escape"
        proc, files, raw_left = execute(leaky_self)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(raw_left)
        self.assertNotIn("pilot-summary.json", files)
        self.assertNotIn("gate.json", files)
        self.assertNotIn("raw chapter text must not escape", "\n".join(files.values()))
        self.assertIn("raw device summary was not copied", proc.stderr)
        self.assert_diagnostic(files, "SELF_VERIFY", "failed", 1)

        # Valid external summary is also rebuilt only after its gate passes.
        # Default fake persist readback is ERROR, covering the allowed ERROR case.
        proc, files, raw_left = execute(
            self_summary(), sample_summary(("PASS", "FAIL", "PASS")), sample_count="3"
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        self.assertFalse(raw_left)
        self.assertIn("sample-summary.json", files)
        self.assertTrue(json.loads(files["sample-gate.json"])["ok"])
        self.assertNotIn("pilot-samples.json", files)
        clean_three = json.loads(files["sample-summary.json"])
        self.assertEqual(clean_three["cases"][0]["search_diagnostics"]["attempts"][0]["outcome"],
                         "RESULTS")
        self.assertEqual(clean_three["cases"][1]["search_diagnostics"]["attempts"][0]["outcome"],
                         "NO_RESPONSE")
        self.assertEqual(
            clean_three["cases"][1]["search_diagnostics"]["attempts"][0]["response_length_unit"],
            "utf8_bytes",
        )
        self.assertNotIn("search_diagnostics", clean_three["cases"][2])
        self.assert_diagnostic(files, "COMPLETE", "ok", 0)

        # Retry evidence and interception classification survive the real shell
        # gate and whitelist rebuild without leaking keywords, URLs or bodies.
        diag_plan = plan_fixture()
        diag_plan["samples"][2] = {"id": "sample_3", "mode": "webview", "entry": "search"}
        diag_summary = sample_summary(("PASS", "FAIL", "PASS"), diag_plan)
        diag_summary["cases"][0]["search_diagnostics"] = search_diagnostics(
            search_attempt(1, outcome="EMPTY_RESULT"),
            search_attempt(2, outcome="RESULTS"),
            retry="DIFFERENT_KEYWORD",
        )
        diag_summary["cases"][1] = sample_case(
            diag_plan["samples"][1], status="FAIL", classification="SEARCH_INTERCEPTED",
            stage="search", search_diagnostics=search_diagnostics(
                search_attempt(outcome="INTERCEPTED", http_status=200,
                               interception="CAPTCHA_CHALLENGE")
            ),
        )
        diag_summary["cases"][2] = sample_case(
            diag_plan["samples"][2], status="FAIL", classification="SEARCH_STATUS_UNKNOWN",
            stage="search", search_diagnostics=search_diagnostics(
                search_attempt(outcome="STATUS_UNKNOWN", http_status=None,
                               http_status_known=False, response_length_bytes=777)
            ),
        )
        diag_summary["summary"].update(
            sample_total=3, sample_passed=1, sample_failed=2,
            sample_verified=3, sample_unverified=0,
        )
        proc, files, raw_left = execute(
            self_summary(), diag_summary, sample_count="3", plan_data=diag_plan
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        self.assertFalse(raw_left)
        self.assertTrue(json.loads(files["sample-gate.json"])["ok"])
        diag_clean = json.loads(files["sample-summary.json"])
        self.assertEqual(diag_clean["cases"][0]["search_diagnostics"]["retry"],
                         "DIFFERENT_KEYWORD")
        self.assertEqual(
            [a["outcome"] for a in diag_clean["cases"][0]["search_diagnostics"]["attempts"]],
            ["EMPTY_RESULT", "RESULTS"],
        )
        self.assertEqual(diag_clean["cases"][1]["classification"], "SEARCH_INTERCEPTED")
        self.assertEqual(
            diag_clean["cases"][1]["search_diagnostics"]["attempts"][0]["interception"],
            "CAPTCHA_CHALLENGE",
        )
        self.assertEqual(diag_clean["cases"][2]["classification"], "SEARCH_STATUS_UNKNOWN")
        synthetic = diag_clean["cases"][2]["search_diagnostics"]["attempts"][0]
        self.assertEqual(synthetic["outcome"], "STATUS_UNKNOWN")
        self.assertFalse(synthetic["http_status_known"])
        self.assertIsNone(synthetic["http_status"])
        self.assertEqual(synthetic["response_length_bytes"], 777)
        self.assertEqual(diag_clean["summary"]["sample_failed"], 2)
        self.assertEqual(diag_clean["summary"]["sample_passed"], 1)
        text = files["sample-summary.json"] + files["sample-gate.json"]
        for forbidden in ("keyword", "query", "url", "headers", "body", "http://"):
            self.assertNotIn(forbidden, text)
        self.assert_diagnostic(files, "COMPLETE", "ok", 0)

        # The minimum positive external-trial count (1) records a verified
        # book-source failure in sanitized artifacts without treating it as an
        # environment failure. Isolation/instrumentation failures stay fatal
        # and never install a sample summary for the same single-sample plan.
        plan_one = plan_fixture()
        plan_one["selected"] = 1
        plan_one["samples"] = plan_one["samples"][:1]
        source_fail = sample_summary(("FAIL",), plan_one)
        proc, files, raw_left = execute(
            self_summary(), source_fail, sample_count="1",
            plan_data=plan_one, pilot_samples_data=[{"id": "sample_1"}],
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        self.assertFalse(raw_left)
        self.assertIn("sample-summary.json", files)
        self.assertIn("sample-gate.json", files)
        self.assertNotIn("pilot-samples.json", files)
        gate_one = json.loads(files["sample-gate.json"])
        self.assertTrue(gate_one["ok"])
        self.assertEqual(
            (
                gate_one["plan_selected"], gate_one["sample_total"],
                gate_one["sample_passed"], gate_one["sample_failed"],
                gate_one["sample_verified"], gate_one["sample_unverified"],
            ),
            (1, 1, 0, 1, 1, 0),
        )
        self.assertEqual(gate_one["classifications"], {"TIMEOUT": 1})
        clean_one = json.loads(files["sample-summary.json"])
        self.assertEqual(clean_one["summary"]["sample_total"], 1)
        self.assertEqual(clean_one["summary"]["sample_failed"], 1)
        self.assertEqual(clean_one["summary"]["sample_passed"], 0)
        self.assertEqual(clean_one["cases"][0]["status"], "FAIL")
        self.assertEqual(clean_one["cases"][0]["classification"], "TIMEOUT")
        self.assertNotIn("http://", files["sample-summary.json"])
        self.assertNotIn("https://", files["sample-summary.json"])
        self.assertNotIn("http://", files["sample-gate.json"])
        self.assertNotIn("https://", files["sample-gate.json"])
        self.assert_diagnostic(files, "COMPLETE", "ok", 0)

        proc, files, raw_left = execute(
            self_summary(), sample_summary(("FAIL",), plan_one), sample_count="1",
            plan_data=plan_one, pilot_samples_data=[{"id": "sample_1"}],
            env_overrides={"FAKE_ADB_SAMPLE_HIT": "1"},
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(raw_left)
        self.assertIn("pilot-summary.json", files)
        self.assertIn("gate.json", files)
        self.assertNotIn("sample-summary.json", files)
        self.assertNotIn("sample-gate.json", files)
        self.assertIn("Host canary was reached", proc.stderr)
        self.assert_diagnostic(files, "CANARY_VERIFY", "failed", 1)

        proc, files, raw_left = execute(
            self_summary(), sample_summary(("PASS",), plan_one), sample_count="1",
            plan_data=plan_one, pilot_samples_data=[{"id": "sample_1"}],
            env_overrides={"FAKE_ADB_SAMPLE_FAIL": "1"},
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(raw_left)
        self.assertIn("pilot-summary.json", files)
        self.assertIn("gate.json", files)
        self.assertNotIn("sample-summary.json", files)
        self.assertNotIn("sample-gate.json", files)
        self.assertIn("External instrumentation failed with exit status 1", proc.stderr)
        self.assert_diagnostic(files, "EXTERNAL_RESULT_CHECK", "failed", 1)

        # A leaky external summary must not overwrite/produce upload artifacts;
        # the earlier verified self artifacts remain, and only its raw temp copy existed.
        leaky_sample = sample_summary(("PASS", "PASS", "PASS"))
        leaky_sample["cases"][0]["body"] = "raw external body must not escape"
        proc, files, raw_left = execute(self_summary(), leaky_sample, sample_count="3")
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(raw_left)
        self.assertIn("pilot-summary.json", files)
        self.assertIn("gate.json", files)
        self.assertNotIn("sample-summary.json", files)
        self.assertNotIn("sample-gate.json", files)
        self.assertNotIn("raw external body must not escape", "\n".join(files.values()))
        self.assertIn("raw device summary was not copied", proc.stderr)
        self.assert_diagnostic(files, "EXTERNAL_VERIFY", "failed", 1)

        # Debug log suppression must be verified by device property readback;
        # a failed/unapplied runtime setting must stop before instrumentation.
        proc, files, raw_left = execute(
            self_summary(), env_overrides={"FAKE_ADB_LOG_PROP": "WARN"}
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(raw_left)
        self.assertNotIn("pilot-summary.json", files)
        self.assertNotIn("gate.json", files)
        self.assertIn("Source debug log suppression is not active", proc.stderr)
        self.assert_diagnostic(files, "DEBUG_LOG_VERIFY", "failed", 1)

        # If runtime suppression cannot be applied or logcat limits/clear fail,
        # fail closed at the precise stage instead of continuing with noisy logs.
        for env_override, stage in (
            ({"FAKE_ADB_SETPROP_FAIL": "1"}, "DEBUG_LOG_SET_RUNTIME"),
            ({"FAKE_ADB_LOGCAT_G_FAIL": "1"}, "LOGCAT_LIMIT"),
            ({"FAKE_ADB_LOGCAT_C_FAIL": "1"}, "LOGCAT_CLEAR"),
        ):
            proc, files, raw_left = execute(
                self_summary(), env_overrides=env_override
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(raw_left)
            self.assertNotIn("pilot-summary.json", files)
            self.assertNotIn("gate.json", files)
            self.assert_diagnostic(files, stage, "failed", 1)

        # Persisted-property safety: a failed persisted write that leaves a
        # residual DEBUG, or a failed separate persist readback, must block even
        # though the runtime tag is ERROR. No actual property value is printed.
        proc, files, raw_left = execute(
            self_summary(),
            env_overrides={
                "FAKE_ADB_PERSIST_FAIL": "1",
                "FAKE_ADB_PERSIST_PROP": "DEBUG",
            },
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(raw_left)
        self.assertNotIn("pilot-summary.json", files)
        self.assertNotIn("gate.json", files)
        self.assertIn("Persisted source debug log suppression is unsafe", proc.stderr)
        self.assertNotIn("DEBUG", proc.stdout + proc.stderr)
        self.assert_diagnostic(files, "DEBUG_LOG_VERIFY", "failed", 1)

        proc, files, raw_left = execute(
            self_summary(),
            env_overrides={"FAKE_ADB_PERSIST_GET_FAIL": "1"},
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(raw_left)
        self.assertNotIn("pilot-summary.json", files)
        self.assertNotIn("gate.json", files)
        self.assertIn(
            "Persisted source debug log property readback failed", proc.stderr
        )
        self.assert_diagnostic(files, "DEBUG_LOG_VERIFY", "failed", 1)

        # The canary positive control must succeed before any sample runs.
        proc, files, raw_left = execute(
            self_summary(), sample_summary(("PASS", "FAIL", "PASS")), sample_count="3",
            env_overrides={"FAKE_ADB_CONTROL": "fail"},
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(raw_left)
        self.assertIn("pilot-summary.json", files)
        self.assertIn("gate.json", files)
        self.assertNotIn("sample-summary.json", files)
        self.assertNotIn("sample-gate.json", files)
        self.assertNotIn("pilot-samples.json", files)
        self.assertIn("Host canary positive control failed", proc.stderr)
        self.assert_diagnostic(files, "CANARY_POSITIVE_CONTROL", "failed", 1)

        # The expected positive-control hit is the baseline; any extra hit from
        # the app firewall is illegal and must reject the external evidence.
        proc, files, raw_left = execute(
            self_summary(), sample_summary(("PASS", "FAIL", "PASS")), sample_count="3",
            env_overrides={"FAKE_ADB_SAMPLE_HIT": "1"},
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(raw_left)
        self.assertIn("pilot-summary.json", files)
        self.assertIn("gate.json", files)
        self.assertNotIn("sample-summary.json", files)
        self.assertNotIn("sample-gate.json", files)
        self.assertIn("Host canary was reached", proc.stderr)
        self.assert_diagnostic(files, "CANARY_VERIFY", "failed", 1)

        # A spoofed non-PASS sample summary must not leak synthetic fields into
        # any uploaded artifact.
        spoofed = sample_summary(("PASS", "UNVERIFIED", "PASS"))
        spoofed["cases"][1]["entry"] = "SYNTHETIC_PRIVATE_TEXT"
        spoofed["cases"][1]["planned_mode"] = "SYNTHETIC_PRIVATE_TEXT"
        spoofed["cases"][0]["stage"] = "search"
        proc, files, raw_left = execute(self_summary(), spoofed, sample_count="3")
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(raw_left)
        self.assertIn("pilot-summary.json", files)
        self.assertIn("gate.json", files)
        self.assertNotIn("sample-summary.json", files)
        self.assertNotIn("sample-gate.json", files)
        self.assertNotIn("SYNTHETIC_PRIVATE_TEXT", "\n".join(files.values()))
        self.assertIn("raw device summary was not copied", proc.stderr)
        self.assert_diagnostic(files, "EXTERNAL_VERIFY", "failed", 1)

        # A listener that dies after the positive control cannot provide a
        # post-run liveness proof and must stop sampling evidence.
        canary_once = """#!/usr/bin/env python3
import argparse, os, pathlib, socket, time
p = argparse.ArgumentParser()
p.add_argument("--port-file", type=pathlib.Path, required=True)
p.add_argument("--hit-file", type=pathlib.Path, required=True)
a = p.parse_args()
a.port_file.parent.mkdir(parents=True, exist_ok=True)
a.hit_file.parent.mkdir(parents=True, exist_ok=True)
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", 0))
s.listen(4)
a.port_file.write_text(str(s.getsockname()[1]) + "\\n", encoding="utf-8")
a.hit_file.write_text("0\\n", encoding="utf-8")
conn, _ = s.accept()
a.hit_file.write_text("1\\n", encoding="utf-8")
conn.close()
stop = pathlib.Path(os.environ["FAKE_CANARY_STOP_FILE"])
while not stop.exists():
    time.sleep(0.05)
s.close()
"""
        proc, files, raw_left = execute(
            self_summary(), sample_summary(("PASS", "FAIL", "PASS")), sample_count="3",
            canary_source=canary_once,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(raw_left)
        self.assertIn("pilot-summary.json", files)
        self.assertIn("gate.json", files)
        self.assertNotIn("sample-summary.json", files)
        self.assertNotIn("sample-gate.json", files)
        self.assertIn("Host canary listener stopped", proc.stderr)
        self.assert_diagnostic(files, "CANARY_VERIFY", "failed", 1)

        # A listener that dies at startup must also fail closed.
        proc, files, raw_left = execute(
            self_summary(), sample_summary(("PASS", "FAIL", "PASS")), sample_count="3",
            canary_source="#!/usr/bin/env python3\nraise SystemExit(1)\n",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(raw_left)
        self.assertIn("pilot-summary.json", files)
        self.assertIn("gate.json", files)
        self.assertNotIn("sample-summary.json", files)
        self.assertNotIn("sample-gate.json", files)
        self.assertIn("Host canary did not publish a valid port", proc.stderr)
        self.assert_diagnostic(files, "CANARY_START", "failed", 1)


class CanaryTests(unittest.TestCase):
    def test_canary_counts_connections_without_reading_payloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            port_file = Path(tmp) / "port"
            hit_file = Path(tmp) / "hits"
            proc = subprocess.Popen([
                sys.executable, "-B", str(CANARY),
                "--port-file", str(port_file), "--hit-file", str(hit_file),
            ])
            try:
                deadline = time.time() + 5
                while time.time() < deadline and not port_file.exists():
                    time.sleep(0.05)
                port = int(port_file.read_text("utf-8").strip())
                with socket.create_connection(("127.0.0.1", port), timeout=2) as conn:
                    conn.sendall(b"GET / HTTP/1.1\r\nHost: canary\r\n\r\n")
                deadline = time.time() + 5
                while time.time() < deadline and hit_file.read_text("utf-8").strip() != "1":
                    time.sleep(0.05)
                self.assertEqual(hit_file.read_text("utf-8").strip(), "1")
            finally:
                proc.terminate()
                proc.wait(timeout=5)


class WorkflowAndPilotContractTests(unittest.TestCase):
    def test_workflow_is_read_only_branch_gated_with_minimum_external_trial(self):
        text = WORKFLOW.read_text("utf-8")
        self.assertIn(
            "branches:\n      - ci/md3-pilot\n      - ci/md3-pilot-external\n",
            text,
        )
        self.assertEqual(
            re.findall(r"^      - (ci/md3-pilot(?:-external)?)$", text, re.M),
            ["ci/md3-pilot", "ci/md3-pilot-external"],
        )
        sample_count_expr = (
            'SAMPLE_COUNT: "${{ github.ref == '
            "'refs/heads/ci/md3-pilot-external' && '3' || '0' }}\""
        )
        self.assertEqual(len(re.findall(r"^  SAMPLE_COUNT:", text, re.M)), 1)
        self.assertIn(sample_count_expr, text)
        self.assertNotIn("'1' || '0'", text)
        self.assertNotIn("'2' || '0'", text)
        self.assertEqual(md3_pilot.MAX_SAMPLES, 3)
        self.assertNotIn("workflow_dispatch", text)
        self.assertNotIn("pull_request", text)
        self.assertNotIn("schedule:", text)
        self.assertNotIn("contents: write", text)
        self.assertNotIn("secrets.", text)
        self.assertNotIn("${{ secrets", text)
        self.assertGreaterEqual(text.count("contents: read"), 2)
        self.assertRegex(text, r"runs-on:\s*ubuntu-latest")
        self.assertIn(COMMIT, text)
        self.assertRegex(text, r"android-emulator-runner@[0-9a-f]{40}")
        self.assertRegex(text, r"api-level:\s*36")
        self.assertIn("target: google_apis", text)
        self.assertIn("arch: x86_64", text)
        self.assertIn("/dev/kvm", text)
        self.assertIn(sample_count_expr, text)
        self.assertIn("repository: LegadoTeam/legado", text)
        self.assertIn(":app:assembleAppDebug", text)
        self.assertIn(":app:assembleAppDebugAndroidTest", text)
        self.assertIn("--init-script .github/scripts/source-browser-test.init.gradle", text)
        build_step = text.split("Build app debug and instrumentation APKs", 1)[1].split(
            "Enable KVM for the Android emulator", 1
        )[0]
        self.assertIn(":app:assembleAppDebug", build_step)
        self.assertIn(":app:assembleAppDebugAndroidTest", build_step)
        self.assertIn("--init-script .github/scripts/source-browser-test.init.gradle", build_step)
        self.assertIn("LegadoPilotInstrumentedTest.kt", text)
        self.assertNotIn("HapeLee/legado-with-MD3", text)
        self.assertNotIn("appCore", text)
        self.assertNotIn("prepare-ui-forks", text)
        self.assertNotIn("submodules: recursive", text)
        self.assertNotIn("upstream-submodules.txt", text)
        self.assertNotIn("inputs:", text)
        self.assertIn("--strict", text)
        self.assertIn("script: bash ci/md3-pilot/run-emulator-pilot.sh", text)
        self.assertIn("upstream-observation.patch", text)
        self.assertLess(
            text.index('test "$(git -C "$UPSTREAM" rev-parse HEAD)" = "$UPSTREAM_COMMIT"'),
            text.index('git -C "$UPSTREAM" apply --check'),
        )
        self.assertLess(
            text.index('git -C "$UPSTREAM" apply --check'),
            text.index(':app:assembleAppDebug'),
        )
        self.assertIn("sample-gate.json", text)
        self.assertIn("raw instrumentation and build logs were not copied into artifacts", text)
        self.assertIn("no verified external sample summary", text)
        upload_block = text.split("uses: actions/upload-artifact", 1)[1]
        for name in ("pilot-diagnostic.json", "pilot-summary.json", "gate.json",
                     "sample-plan.json", "sample-summary.json", "sample-gate.json",
                     "emulator-network-policy.txt"):
            self.assertIn(name, upload_block)
        self.assertNotIn("instrumentation.txt", upload_block)
        self.assertNotIn("pilot-samples.json", upload_block)
        self.assertNotIn("upstream-submodules.txt", upload_block)
        for line in text.splitlines():
            if "uses:" in line and "uses: ./" not in line:
                self.assertRegex(line, r"@[0-9a-f]{40}\b")

    def test_workflow_caches_exact_debug_apk_pair_without_broad_fallback(self):
        text = WORKFLOW.read_text("utf-8")
        self.assertEqual(
            text.count("uses: actions/cache/restore@0057852bfaa89a56745cba8c7296529d2fc39830"),
            1,
        )
        self.assertEqual(
            text.count("uses: actions/cache/save@0057852bfaa89a56745cba8c7296529d2fc39830"),
            1,
        )
        self.assertNotIn("restore-keys", text)
        self.assertNotIn("enableCrossOsArchive", text)
        key_step = text.split("Compute debug APK pair cache key", 1)[1].split(
            "Restore cached debug APK pair", 1
        )[0]
        self.assertNotIn("SAMPLE_COUNT", key_step)
        self.assertNotIn("github.ref", key_step)
        for arg in (
            '--repo "$GITHUB_WORKSPACE"',
            '--upstream "$GITHUB_WORKSPACE/upstream"',
            '--upstream-commit "$UPSTREAM_COMMIT"',
            "--jdk 21",
            "--android-platform android-36",
            "--android-build-tools 36.0.0",
            '--gradle-tasks ":app:assembleAppDebug :app:assembleAppDebugAndroidTest"',
            '--gradle-args "--init-script .github/scripts/source-browser-test.init.gradle '
            '--no-daemon --no-configuration-cache"',
        ):
            self.assertIn(arg, key_step)
        restore = text.split("Restore cached debug APK pair", 1)[1].split(
            "Validate cached debug APK pair", 1
        )[0]
        for line in (
            "continue-on-error: true",
            "pilot-apk-cache/app-debug.apk",
            "pilot-apk-cache/app-debug-androidTest.apk",
            "key: ${{ steps.apk-key.outputs.key }}",
        ):
            self.assertIn(line, restore)
        validate = text.split("Validate cached debug APK pair", 1)[1].split(
            "Build app debug and instrumentation APKs", 1
        )[0]
        self.assertIn("tools/md3_apk_cache.py resolve", validate)
        self.assertIn("--cache-hit \"$CACHE_HIT\"", validate)
        build = text.split("Build app debug and instrumentation APKs", 1)[1].split(
            "Stage and verify built debug APK pair", 1
        )[0]
        self.assertIn("if: steps.apk-cache.outputs.valid != 'true'", build)
        self.assertIn("--init-script .github/scripts/source-browser-test.init.gradle", build)
        stage = text.split("Stage and verify built debug APK pair", 1)[1].split(
            "Save debug APK pair cache", 1
        )[0]
        self.assertIn("if: steps.apk-cache.outputs.valid != 'true'", stage)
        self.assertIn("tools/md3_apk_cache.py stage", stage)
        save = text.split("Save debug APK pair cache", 1)[1].split(
            "Enable KVM for the Android emulator", 1
        )[0]
        for line in (
            "if: success() && steps.apk-cache.outputs.valid != 'true'",
            "continue-on-error: true",
            "pilot-apk-cache/app-debug.apk",
            "pilot-apk-cache/app-debug-androidTest.apk",
            "key: ${{ steps.apk-key.outputs.key }}",
        ):
            self.assertIn(line, save)
        self.assertIn("java-version: '21'", text)
        self.assertIn("platforms;android-36", text)
        self.assertIn("build-tools;36.0.0", text)
        self.assertIn(
            'SAMPLE_COUNT: "${{ github.ref == '
            "'refs/heads/ci/md3-pilot-external' && '3' || '0' }}\"",
            text,
        )
        upload_block = text.split("uses: actions/upload-artifact", 1)[1]
        self.assertNotIn("pilot-apk-cache", upload_block)
        self.assertNotIn("app-debug.apk", upload_block)

    def test_workflow_initializes_pre_script_diagnostic_before_emulator(self):
        text = WORKFLOW.read_text("utf-8")
        pre_step = text.index("Initialize sanitized pilot diagnostic")
        emulator = text.index("Run isolated pilot on standard ubuntu with KVM")
        self.assertLess(pre_step, emulator)
        self.assertIn(
            'printf \'%s\\n\' \'{"schema_version":1,"kind":"md3-pilot-diagnostic",'
            '"stage":"PRE_SCRIPT","result":"running","exit_code":null}\'',
            text,
        )
        self.assertIn(PRE_SCRIPT_DIAGNOSTIC, text)
        self.assertGreaterEqual(text.count(PRE_SCRIPT_DIAGNOSTIC), 2)
        fallback = text.split("Record sanitized gate fallback", 1)[1]
        self.assertIn("[ ! -f pilot-output/pilot-diagnostic.json ]", fallback)
        self.assertIn(PRE_SCRIPT_DIAGNOSTIC, fallback)
        parsed = json.loads(PRE_SCRIPT_DIAGNOSTIC)
        self.assertEqual(set(parsed), {"schema_version", "kind", "stage", "result", "exit_code"})
        self.assertEqual(parsed["stage"], "PRE_SCRIPT")
        self.assertIn(parsed["stage"], DIAGNOSTIC_STAGES)
        self.assertIsNone(parsed["exit_code"])
        upload_block = text.split("uses: actions/upload-artifact", 1)[1]
        self.assertIn("pilot-output/pilot-diagnostic.json", upload_block)

    def test_upstream_observation_patch_hooks_real_js_and_webview_paths(self):
        patch = UPSTREAM_PATCH.read_text("utf-8")
        for path in (
            "app/src/main/java/io/legado/app/model/analyzeRule/AnalyzeRule.kt",
            "app/src/main/java/io/legado/app/model/analyzeRule/AnalyzeUrl.kt",
            "app/src/main/java/io/legado/app/data/entities/BaseSource.kt",
            "app/src/main/java/io/legado/app/help/http/BackstageWebView.kt",
            "app/src/main/java/io/legado/app/help/http/OkHttpUtils.kt",
            "app/src/main/java/io/legado/app/help/http/StrResponse.kt",
            "app/src/main/java/io/legado/app/help/JsExtensions.kt",
            "app/src/main/java/io/legado/app/model/webBook/WebBook.kt",
            "app/src/main/java/io/legado/app/pilot/PilotProbe.kt",
        ):
            self.assertIn(f"diff --git a/{path} b/{path}", patch)
        self.assertIn("PilotProbe.recordJs(pilotToken)", patch)
        self.assertIn("PilotProbe.recordWebView(pilotToken)", patch)
        self.assertIn("PilotProbe.capture(bookSource)", patch)
        self.assertIn(
            "if (res.pilotStatusKnown) res.code() else null", patch
        )
        for marker in (
            "var pilotStatusKnown: Boolean = false",
            "response.pilotStatusKnown = true",
            "return StrResponse(url, content).apply { pilotStatusKnown = false }",
            "return StrResponse(response, content).apply { pilotStatusKnown = false }",
            "response.pilotStatusKnown = it.pilotStatusKnown",
        ):
            self.assertIn(marker, patch)
        self.assertEqual(patch.count("response.pilotStatusKnown = it.pilotStatusKnown"), 2)
        self.assertEqual(
            patch.count("PilotProbe.recordSearchFailure(pilotToken, throwable)"), 2
        )
        self.assertIn("handleResult(it, webView)", patch)
        self.assertIn('webView.loadUrl("javascript:${mJavaScript}")', patch)
        self.assertEqual(patch.count("PilotProbe.recordWebView(pilotToken)"), 3)
        self.assertIn("script.eval(scope, coroutineContext)", patch)
        self.assertIn("RhinoScriptEngine.eval(jsStr, scope, coroutineContext)", patch)
        self.assertIn("RhinoScriptEngine.eval(jsStr, scope)", patch)
        self.assertIn("PilotProbe.capture(", patch)
        self.assertIn("fun beginSample(source: Any): Long", patch)
        self.assertIn("fun finishSample(token: Long): List<String>", patch)
        self.assertIn("pilotSource = source", patch)
        self.assertIn("pilotSource = getSource()", patch)
        self.assertIn("run.source !== source", patch)
        self.assertIn("fromTemplate = true", patch)
        self.assertIn("simplePlaceholderPattern.matches(jsStr)", patch)
        self.assertIn("private val simplePlaceholderPattern", patch)
        self.assertNotIn("jsStr: String", patch.split("PilotProbe.kt", 1)[1])
        pilot_patch = patch.split("PilotProbe.kt", 1)[1]
        self.assertNotIn("content", pilot_patch.lower())
        for marker in (
            "fun recordSearchResponse(token: Long?, status: Int?, body: String?)",
            "val httpStatusKnown: Boolean,",
            "httpStatusKnown = status != null,",
            "httpStatusKnown = false,",
            "fun recordSearchFailure(token: Long?, error: Throwable)",
            "fun searchObservations(token: Long): List<SearchObservation>",
            "body?.toByteArray(Charsets.UTF_8)?.size",
            "interceptionKind(status, body)",
            "private fun interceptionKind(status: Int?, body: String?)",
            "CAPTCHA_CHALLENGE", "WAF_CHALLENGE", "RATE_LIMITED",
            "ACCESS_DENIED", "LOGIN_REQUIRED", "errorKind(error)",
        ):
            self.assertIn(marker, pilot_patch)

    def test_existing_scheduled_workflow_is_untouched(self):
        text = SOURCES_WORKFLOW.read_text("utf-8")
        self.assertIn("branches: [main]", text)
        self.assertIn("contents: write", text)
        self.assertIn("workflow_dispatch", text)
        # The single daily 03:17 Beijing scheduler lives in legado-automation.yml
        # to avoid duplicate Saturday discovery; sources.yml keeps manual/push
        # validation and independent default-86 refresh behavior.
        self.assertNotIn("cron:", text)
        automation = (ROOT / ".github/workflows/legado-automation.yml").read_text("utf-8")
        self.assertIn("cron: '17 19 * * *'", automation)
        self.assertNotIn("md3-pilot", text)

    def test_emulator_script_separates_phases_fails_closed_and_never_uploads_raw_logs(self):
        script = EMU_SCRIPT.read_text("utf-8")
        self.assertIn("verify-self", script)
        self.assertIn("verify-samples", script)
        self.assertIn("io.legado.app.LegadoPilotInstrumentedTest", script)
        self.assertIn("io.legado.app.LegadoPilotSampleInstrumentedTest", script)
        self.assertIn("md3Mode external", script)
        self.assertIn("md3NetworkPolicyVerified true", script)
        self.assertIn("md3CanaryHost 10.0.2.2", script)
        self.assertIn("isolation-canary.py", script)
        self.assertIn("sample-plan.json", script)
        self.assertIn("--plan \"$OUT/sample-plan.json\"", script)
        self.assertIn("pm list packages -U com.legado.app.debug", script)
        self.assertIn(
            "awk '$0 ~ /^package:com\\.legado\\.app\\.debug uid:[0-9]+$/", script
        )
        self.assertIn('awk \'index($0, "target=com.legado.app.debug)") {', script)
        self.assertNotIn("io.legato.kazusa.debug", script)
        self.assertNotIn("appCore", script)
        self.assertIn("app/build/outputs/apk/app/debug", script)
        self.assertNotIn("pm list packages -U com.legado.app.debug | grep", script)
        self.assertNotIn("pm list instrumentation | grep", script)
        self.assertNotIn("pm list instrumentation | head", script)
        self.assertIn("--uid-owner $APP_UID", script)
        self.assertIn("iptables -N MD3_PILOT_OUT", script)
        self.assertIn("iptables -A MD3_PILOT_OUT -o lo -d 127.0.0.1/32 -j ACCEPT", script)
        self.assertIn("iptables -A MD3_PILOT_OUT -j REJECT", script)
        self.assertIn("iptables -N MD3_EXT_GUARD", script)
        self.assertIn("iptables -A MD3_EXT_GUARD -d 10.0.2.3/32 -p udp --dport 53 -j ACCEPT", script)
        self.assertIn("iptables -A MD3_EXT_GUARD -d 10.0.2.3/32 -p tcp --dport 53 -j ACCEPT", script)
        self.assertIn("iptables -A MD3_EXT_GUARD -j ACCEPT", script)
        for net in ("0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
                    "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16",
                    "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4"):
            self.assertIn(net, script)
        self.assertIn("10000-19999", script)
        self.assertIn("90000-99999", script)
        self.assertIn("ip6tables -N MD3_EXT_GUARD6", script)
        self.assertIn("ip6tables -A MD3_EXT_GUARD6 -j REJECT", script)
        self.assertNotIn("iptables -F OUTPUT", script)
        self.assertNotIn("iptables -P OUTPUT", script)
        self.assertNotIn("ip6tables -F OUTPUT", script)
        self.assertNotIn("ip6tables -P OUTPUT", script)
        self.assertNotIn("iptables -F INPUT", script)
        self.assertNotIn("10.0.2.2/32", script)
        self.assertNotIn("tee ", script)
        self.assertNotIn("instrumentation.txt", script)
        self.assertIn('RAW_LOG="$RAW_DIR/md3-instrumentation.raw"', script)
        self.assertIn('> "$RAW_LOG" 2>&1', script)
        self.assertIn('rm -f "$RAW_LOG"', script)
        self.assertIn("raw output was not retained or uploaded", script)
        self.assertIn("clear_proxy_and_logs", script)
        self.assertIn("require_proxy_disabled", script)
        self.assertNotIn("Network policy verification failed: $1", script)
        self.assertNotIn("System proxy field is still active:", script)
        self.assertIn("apply_external_policy", script)
        self.assertIn("require_external_policy", script)
        self.assertIn("settings put global http_proxy :0", script)
        self.assertIn("settings delete global http_proxy", script)
        self.assertIn("adb shell setprop log.tag.sourceDebug ERROR >/dev/null", script)
        self.assertIn(
            "adb shell setprop persist.log.tag.sourceDebug ERROR >/dev/null 2>&1 || true",
            script,
        )
        self.assertIn("require_debug_logging_disabled", script)
        self.assertIn("adb shell getprop log.tag.sourceDebug", script)
        self.assertIn("adb shell getprop persist.log.tag.sourceDebug", script)
        self.assertIn("Source debug log suppression is not active", script)
        self.assertIn("Persisted source debug log property readback failed", script)
        self.assertIn("Persisted source debug log suppression is unsafe", script)
        self.assertIn("Runtime source debug log property readback failed", script)
        self.assertIn("''|ERROR)", script)
        self.assertNotIn("setprop log.tag.sourceDebug ERROR >/dev/null 2>&1 || true", script)
        self.assertNotIn("for prop in log.tag.sourceDebug persist.log.tag.sourceDebug; do", script)
        self.assertIn("logcat -b default -G 256K", script)
        self.assertIn("logcat -b default -c", script)
        self.assertNotIn("adb shell logcat -G", script)
        self.assertNotIn("adb shell logcat -c", script)
        self.assertNotIn("logcat -d", script)
        self.assertNotIn("adb logcat", script)
        enum_match = re.search(r'DIAGNOSTIC_STAGE_ENUM="([^"]+)"', script)
        self.assertIsNotNone(enum_match)
        stages = set(enum_match.group(1).split())
        self.assertEqual(stages, DIAGNOSTIC_STAGES)
        used_stages = set(re.findall(r'set_stage "([A-Z0-9_]+)"', script))
        self.assertTrue(used_stages <= stages)
        self.assertEqual(stages - used_stages, {"PRE_SCRIPT"})
        self.assertIn('DIAG_FILE="$OUT/pilot-diagnostic.json"', script)
        self.assertIn('"kind": "md3-pilot-diagnostic"', script)
        self.assertIn('"schema_version": 1', script)
        self.assertIn('"stage": "%s"', script)
        self.assertIn('"result": "%s"', script)
        self.assertIn('"exit_code": %s', script)
        self.assertIn('trap on_exit EXIT', script)
        self.assertIn("trap 'exit 143' TERM", script)
        self.assertIn("trap 'exit 130' INT", script)
        self.assertIn('write_diagnostic "$CURRENT_STAGE" failed "$rc"', script)
        self.assertIn('write_diagnostic "$CURRENT_STAGE" ok 0', script)
        self.assertIn("stage_valid \"$stage\"", script)
        self.assertIn("''|*[!0-9]*) code=\"1\" ;;", script)
        self.assertNotIn("stderr", script.split("write_diagnostic()", 1)[1].split("set_stage()", 1)[0])
        self.assertIn("$RAW_LOG", script)
        self.assertIn("toybox nc -w 2 10.0.2.2 $CANARY_PORT", script)
        self.assertIn("canary_alive", script)
        self.assertIn("wait_canary_hits 1", script)
        self.assertIn("CANARY_BASELINE", script)
        self.assertIn("Host canary positive control failed", script)
        self.assertIn("Host canary positive control was not observed", script)
        self.assertIn("Host canary listener stopped", script)
        self.assertIn("Host canary hit count missing or invalid", script)
        self.assertIn("Host canary was reached", script)
        self.assertIn("Host canary hit count regressed", script)
        self.assertIn('adb shell rm -f "$DEVICE_FILES/md3-pilot-summary.json"', script)
        self.assertLess(script.index("wait_canary_hits 1"), script.index('adb push "$OUT/pilot-samples.json"'))
        self.assertLess(script.index("wait_canary_hits 1"), script.index("io.legado.app.LegadoPilotSampleInstrumentedTest"))
        self.assertIn('rm -f "$OUT/pilot-samples.json"', script)
        self.assertIn("md3-pilot-samples.json", script)
        self.assertIn("Host canary was reached", script)
        self.assertIn("if [ \"$SAMPLE_COUNT\" = \"0\" ]", script)
        # External policy must be applied and verified before the plan is pushed/sampled.
        self.assertLess(script.index("apply_external_policy"), script.index("adb push \"$OUT/pilot-samples.json\""))
        self.assertLess(script.index("require_external_policy"), script.index("adb push \"$OUT/pilot-samples.json\""))
        self.assertLess(script.index("require_external_policy"), script.index("io.legado.app.LegadoPilotSampleInstrumentedTest"))
        # Device summaries are pulled only into the private temp dir, verified,
        # then a freshly rebuilt whitelist-only summary is installed in OUT.
        self.assertIn('adb pull "$DEVICE_FILES/md3-pilot-summary.json" "$RAW_SELF_SUMMARY"', script)
        self.assertIn('adb pull "$DEVICE_FILES/md3-pilot-sample-summary.json" "$RAW_SAMPLE_SUMMARY"', script)
        self.assertNotIn('"$OUT/pilot-summary.json" || true', script)
        self.assertNotIn('"$OUT/sample-summary.json" || true', script)
        self.assertIn('--sanitized-summary "$RAW_SELF_SANITIZED"', script)
        self.assertIn('--sanitized-summary "$RAW_SAMPLE_SANITIZED"', script)
        self.assertIn('install -m 600 "$RAW_SELF_SANITIZED" "$OUT/pilot-summary.json"', script)
        self.assertIn('install -m 600 "$RAW_SAMPLE_SANITIZED" "$OUT/sample-summary.json"', script)
        self.assertLess(
            script.index('verify-self'),
            script.index('install -m 600 "$RAW_SELF_SANITIZED" "$OUT/pilot-summary.json"'),
        )
        self.assertLess(
            script.index('verify-samples'),
            script.index('install -m 600 "$RAW_SAMPLE_SANITIZED" "$OUT/sample-summary.json"'),
        )
        self.assertIn('rm -f "$OUT/pilot-summary.json" "$OUT/gate.json"', script)
        self.assertIn('rm -f "$OUT/pilot-samples.json"', script)
        self.assertIn("trap on_exit EXIT", script)
        self.assertIn("trap - EXIT INT TERM", script)
        self.assertIn("cleanup_runtime", script)
        self.assertNotIn("cleanup_canary", script)

    def test_kotlin_separates_self_and_external_and_has_path_quality_guards(self):
        text = KOTLIN.read_text("utf-8")
        for symbol in (
            "WebBook.searchBookAwait", "WebBook.exploreBookAwait",
            "WebBook.getBookInfoAwait", "WebBook.getChapterListAwait",
            "WebBook.getContentAwait", "needSave = false",
        ):
            self.assertIn(symbol, text)
        for case_id in md3_pilot.SELF_CASES:
            self.assertIn(f'"{case_id}"', text)
        self.assertEqual(text.count("@Test"), 8)
        self.assertIn('"only_summary_no_content", true', text)
        self.assertIn("import io.legado.app.pilot.PilotProbe", text)
        self.assertIn("PilotProbe.beginSample(", text)
        self.assertIn("PilotProbe.capture(", text)
        self.assertIn("PilotProbe.recordJs(", text)
        self.assertIn("PilotProbe.recordWebView(", text)
        self.assertIn("PilotProbe.finishSample(", text)
        self.assertIn("PilotProbe.recordSearchResponse(", text)
        self.assertIn("PilotProbe.recordSearchFailure(", text)
        self.assertIn("PilotProbe.searchObservations(", text)
        for symbol in (
            "SEARCH_EMPTY_AFTER_RETRY", "SEARCH_INTERCEPTED", "SEARCH_RATE_LIMITED",
            "SEARCH_HTTP_ERROR", "SEARCH_DIAGNOSTIC_MISSING",
            "SEARCH_DIAGNOSTIC_INCOMPLETE", "SEARCH_STATUS_UNKNOWN", "NETWORK_ERROR",
            "RETRY_KEYWORD_PRIMARY", "RETRY_KEYWORD_SECONDARY", "SEARCH_LENGTH_UNIT",
            "DIFFERENT_KEYWORD", "utf8_bytes", "search_diagnostics", "searchDiagnostics",
            "response_length_unit", "response_obtained", "http_status_known",
            "httpStatusKnown", "http_status", "STATUS_UNKNOWN",
            "response_length_bytes", "error_kind", "private fun alternateKeyword(original: String): String",
            "explicitDiagnosis", "incompleteRetry", "latestOutcome",
        ):
            self.assertIn(symbol, text)
        self.assertIn("if (!observation.httpStatusKnown)", text)
        self.assertIn('when (firstAttempt.outcome) {', text)
        self.assertIn("PilotRejection(\"SEARCH_DIAGNOSTIC_INCOMPLETE\")", text)
        self.assertIn("PilotRejection(\"SEARCH_STATUS_UNKNOWN\")", text)
        self.assertIn('sample.entry == "search" && searchDiagnostics != null && searchDiagnostics.attempts.isEmpty()', text)
        self.assertIn("latestOutcome = searchDiagnostics?.attempts?.lastOrNull()?.outcome", text)
        self.assertIn("explicitDiagnosis != null -> PilotRejection(explicitDiagnosis)", text)
        self.assertIn("incompleteRetry -> PilotRejection(\"SEARCH_DIAGNOSTIC_INCOMPLETE\")", text)
        self.assertIn("observation.httpStatusKnown,", text)
        self.assertIn(".put(\"http_status_known\", attempt.httpStatusKnown)", text)
        self.assertIn('evidence.retry = "DIFFERENT_KEYWORD"', text)
        self.assertIn(
            "if (original != RETRY_KEYWORD_PRIMARY) RETRY_KEYWORD_PRIMARY else RETRY_KEYWORD_SECONDARY",
            text,
        )
        self.assertIn("private fun searchAttempt(", text)
        self.assertIn("private fun searchOutcome(", text)
        self.assertIn("is IOException -> \"NETWORK_ERROR\"", text)
        self.assertIn("attempt.httpStatus ?: JSONObject.NULL", text)
        self.assertIn("attempt.responseLengthBytes ?: JSONObject.NULL", text)
        self.assertIn("fun path_observation_guard_counterexamples()", text)
        self.assertIn('.put("observation_guard", JSONObject()', text)
        self.assertIn('.put("executed", observationGuardExecuted)', text)
        self.assertIn('.put("passed", observationGuardPassed)', text)
        self.assertIn("fun recordObservationGuard(passed: Boolean)", text)
        self.assertIn("PilotRuntime.recordObservationGuard(passed = true)", text)
        self.assertIn("PilotRuntime.recordObservationGuard(passed = false)", text)
        self.assertIn("requireHostCanaryBlocked(args)", text)
        self.assertIn("private fun requireHostCanaryBlocked(args: android.os.Bundle)", text)
        self.assertIn("catch (_: ConnectException)", text)
        self.assertIn("ISOLATION_CANARY_CONFIG_INVALID", text)
        self.assertIn("ISOLATION_CANARY_PROBE_TIMEOUT", text)
        self.assertIn("ISOLATION_CANARY_PROBE_ERROR", text)
        self.assertIn("SampleRuntime.setHostCanaryBlocked(true)", text)
        self.assertNotIn("isHostCanaryBlocked", text)
        self.assertNotIn("catch (_: Throwable) {\n        true", text)
        self.assertIn("import java.net.ConnectException", text)
        self.assertIn("import java.net.SocketTimeoutException", text)
        for marker in (
            "GUARD_UNTAKEN_JS_ACCEPTED", "GUARD_UNTAKEN_JS_MODE",
            "GUARD_EARLY_FAILURE_ACCEPTED", "GUARD_EARLY_FAILURE_MODE",
            "GUARD_EARLY_FAILURE_OUTCOME", "GUARD_CAPTURE_MISMATCH",
            "GUARD_LIVE_JS_REJECTED", "GUARD_PREVIOUS_EVENT_LOST",
            "GUARD_STALE_EVENT_ACCEPTED", "GUARD_STALE_EVENT_MODE",
            "GUARD_CAPTURE_OTHER_SOURCE", "GUARD_CAPTURE_OUTSIDE_SAMPLE",
            "GUARD_FINISH_REPLAYED_EVENT", "GUARD_SEARCH_OBSERVATION_LEAK",
            "GUARD_SEARCH_STATUS_MISSING", "GUARD_SEARCH_LENGTH_MISMATCH",
            "GUARD_SEARCH_INTERCEPTION", "GUARD_SEARCH_FAILURE_KIND_MISSING",
            "GUARD_SEARCH_FINISH_MODES", "GUARD_SEARCH_OBSERVATION_RETAINED",
            "GUARD_STALE_SEARCH_ACCEPTED", "GUARD_SYNTHETIC_STATUS_KNOWN",
            "GUARD_SYNTHETIC_STATUS_RETRY_RISK", "GUARD_SYNTHETIC_RESULTS_BLOCKED",
        ):
            self.assertIn(marker, text)
        self.assertIn("private fun sampleOutcome(pathVerified: Boolean, qualityGood: Boolean)", text)
        # Mode evidence must come only from upstream hooks, not configuration/URL inference.
        self.assertNotIn("sampleStageFeatures", text)
        self.assertNotIn("ruleFeatures", text)
        self.assertNotIn("UrlFeatures", text)
        self.assertIn("val path = tracker.snapshot(PilotProbe.finishSample(token))", text)
        self.assertNotIn("Log.d(", text)
        self.assertNotIn("print(", text)
        self.assertIn("InstrumentationRegistry.getArguments()", text)
        self.assertNotIn("instrumentation.arguments", text)
        self.assertIn("import androidx.test.ext.junit.runners.AndroidJUnit4", text)
        self.assertIn("@RunWith(AndroidJUnit4::class)", text)
        self.assertIn("class LegadoPilotInstrumentedTest", text)
        self.assertIn("class LegadoPilotSampleInstrumentedTest", text)
        self.assertIn('.put("schema_version", 2)', text)
        self.assertIn('.put("phase", "self")', text)
        self.assertIn('.put("phase", "external")', text)
        self.assertIn("md3-pilot-sample-summary.json", text)
        self.assertIn("md3Mode", text)
        self.assertIn("md3NetworkPolicyVerified", text)
        self.assertIn("md3CanaryHost", text)
        self.assertIn("hasCredentialConfig", text)
        self.assertIn("pilot sample credentials are not allowed", text)
        self.assertIn("file.delete()", text)
        self.assertIn("SYSTEM_PROXY_ACTIVE", text)
        self.assertIn("ISOLATION_HOST_REACHABLE", text)
        self.assertIn("NETWORK_POLICY_UNVERIFIED", text)
        self.assertIn("ProxySelector.getDefault()", text)
        self.assertIn("QUALITY_MIN_CHARS = 100", text)
        self.assertIn("QUALITY_MIN_UNIQUE = 20", text)
        self.assertIn("CONTENT_QUALITY_LOW", text)
        self.assertIn("PATH_UNVERIFIED", text)
        self.assertIn("content_quality", text)
        self.assertIn("planned_entry", text)
        self.assertIn("planned_mode", text)
        self.assertIn("observed_modes", text)
        self.assertIn("verification", text)
        self.assertIn("path_verified", text)
        self.assertIn("TOC_COUNT_MISMATCH", text)
        self.assertIn("requireMarkers = true", text)
        self.assertIn("expectedMarkers.size == 3", text)
        self.assertIn("CONTENT_MARKER_MISSING_", text)
        self.assertIn("requirePilot(content.contains(expected!!), markerCategory)", text)
        self.assertNotIn("val valid = if (expected != null)", text)
        self.assertIn("requiredHits.all { (path, count) -> server.hitCount(path) >= count }", text)
        self.assertIn("category == expectedCategory && observedStage == expectedStage && hitsMatched", text)

        def block_after(marker):
            return text.split(marker, 1)[1].split("@Test", 1)[0]

        guard_block = block_after("fun path_observation_guard_counterexamples()")
        self.assertIn("try {", guard_block)
        self.assertIn("catch (error: Throwable)", guard_block)
        self.assertIn("PilotRuntime.recordObservationGuard(passed = true)", guard_block)
        self.assertIn("PilotRuntime.recordObservationGuard(passed = false)", guard_block)
        self.assertIn("throw error", guard_block)
        content_negative = block_after("fun negative_empty_content_classified()")
        self.assertIn('expectedCategory = "CONTENT_EMPTY"', content_negative)
        self.assertIn('expectedStage = "content"', content_negative)
        self.assertIn('"/static/chapter/1" to 1', content_negative)
        self.assertIn('"/static/search" to 1', content_negative)
        self.assertIn("onStage = onStage", content_negative)
        search_negative = block_after("fun negative_empty_search_classified()")
        self.assertIn('expectedCategory = "SEARCH_EMPTY"', search_negative)
        self.assertIn('expectedStage = "search"', search_negative)
        self.assertIn('requiredHits = mapOf("/neg/search" to 1)', search_negative)
        self.assertIn('onStage("search")', search_negative)
        for name, chapters in (("static_search_chain", 7), ("js_search_chain", 5), ("webview_explore_chain", 5)):
            positive = block_after(f"fun {name}()")
            self.assertIn(f"expectedChapterCount = {chapters}", positive)
            self.assertIn("expectedMarkers = mapOf(", positive)
            self.assertIn("requireMarkers = true", positive)
        # The self class must not load or execute snapshot samples.
        self_start = text.index("class LegadoPilotInstrumentedTest")
        self_end = text.index("private fun requirePilot")
        self_section = text[self_start:self_end]
        self.assertNotIn("loadSamples", self_section)
        self.assertNotIn("md3Samples", self_section)
        self.assertNotIn("snapshot_samples", self_section)
        self.assertNotIn("PilotServer", block_after("class LegadoPilotSampleInstrumentedTest"))


if __name__ == "__main__":
    unittest.main()
