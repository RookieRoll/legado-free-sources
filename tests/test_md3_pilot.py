import contextlib
import hashlib
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import md3_pilot

SNAPSHOT = ROOT / "dist" / "refresh-20261220" / "legado-free-text-sources.json"
CHECKSUM = ROOT / "dist" / "refresh-20261220" / "SHA256SUMS.txt"
WORKFLOW = ROOT / ".github" / "workflows" / "md3-pilot.yml"
EMU_SCRIPT = ROOT / "ci" / "md3-pilot" / "run-emulator-pilot.sh"
SOURCES_WORKFLOW = ROOT / ".github" / "workflows" / "sources.yml"
KOTLIN = ROOT / "ci" / "md3-pilot" / "Md3PilotInstrumentedTest.kt"
COMMIT = "b63553c9c59436c1eb95900814c019776f830f12"


def source(url, search="https://example.org/s?q={{key}}", explore=""):
    return {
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


def case(case_id, kind, engine, entry, status="PASS", classification="OK", **extra):
    result = {
        "id": case_id, "kind": kind, "engine": engine, "entry": entry,
        "status": status, "classification": classification,
    }
    result.update(extra)
    return result


def summary(sample_statuses=("PASS",)):
    cases = [
        case("static_search_chain", "positive", "STATIC", "search",
             chapter_count=7, chapter_positions=["early", "mid", "late"],
             content_markers_matched=3),
        case("js_search_chain", "positive", "JS", "search",
             chapter_count=5, chapter_positions=["early", "mid", "late"],
             content_markers_matched=3),
        case("webview_explore_chain", "positive", "WEBVIEW", "explore",
             chapter_count=5, chapter_positions=["early", "mid", "late"],
             content_markers_matched=3),
        case("negative_empty_content", "negative", "STATIC", "search",
             classification="CONTENT_EMPTY", expected_classification="CONTENT_EMPTY"),
        case("negative_empty_search", "negative", "STATIC", "search",
             classification="SEARCH_EMPTY", expected_classification="SEARCH_EMPTY"),
    ]
    for index, status in enumerate(sample_statuses, 1):
        if status == "PASS":
            cases.append(case(
                f"sample_{index}", "sample", "STATIC", "search",
                chapter_count=4, chapter_positions=["early", "mid", "late"],
                content_markers_matched=3,
            ))
        else:
            cases.append(case(
                f"sample_{index}", "sample", "STATIC", "search",
                status="FAIL", classification="TIMEOUT",
            ))
    return {"schema_version": 1, "upstream_commit": COMMIT, "cases": cases}


class SampleSelectionTests(unittest.TestCase):
    def test_snapshot_is_pinned_and_not_modified(self):
        expected = CHECKSUM.read_text("utf-8").split()[0]
        before = hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest()
        self.assertEqual(expected, before)
        snapshot = json.loads(SNAPSHOT.read_text("utf-8"))
        md3_pilot.select_samples(snapshot, 3)
        after = hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest()
        self.assertEqual(expected, after)

    def test_controlled_sample_is_deterministic_and_stratified(self):
        snapshot = json.loads(SNAPSHOT.read_text("utf-8"))
        first = md3_pilot.select_samples(snapshot, 3, "20261224")
        second = md3_pilot.select_samples(snapshot, 3, "20261224")
        self.assertEqual(first, second)
        self.assertEqual([item["id"] for item in first], ["sample_1", "sample_2", "sample_3"])
        self.assertEqual([item["mode"] for item in first], ["static", "js", "webview"])
        self.assertTrue(all(item["source"]["bookSourceType"] == 0 for item in first))
        self.assertTrue(all(item["entry"] in {"search", "explore"} for item in first))
        self.assertEqual(md3_pilot.select_samples(snapshot, 0), [])

    def test_cli_plan_contains_only_summary_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "samples.json"
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = md3_pilot.main([
                    "select", "--snapshot", str(SNAPSHOT), "--count", "2",
                    "--seed", "20261224", "--output", str(output),
                ])
            self.assertEqual(code, 0)
            plan = json.loads(stdout.getvalue())
            self.assertEqual(plan, {
                "selected": 2, "ids": ["sample_1", "sample_2"],
                "modes": ["static", "js"], "entries": ["search", "search"],
            })
            selected = json.loads(output.read_text("utf-8"))
            self.assertEqual(len(selected), 2)
            self.assertNotIn("http", stdout.getvalue())
            self.assertIn("source", selected[0])

    def test_private_and_local_literals_are_not_eligible(self):
        blocked = [
            "http://127.0.0.1", "http://10.0.0.5", "http://192.168.1.10",
            "http://169.254.169.254", "http://localhost", "http://[fe80::1]",
            "http://100.64.0.1", "ftp://example.org", "not a url",
        ]
        for url in blocked:
            self.assertFalse(md3_pilot.is_public_source_url(url), url)
        self.assertTrue(md3_pilot.is_public_source_url("https://example.org"))
        snap = [source("https://example.org")] + [source(url) for url in blocked]
        selected = md3_pilot.select_samples(snap, 3)
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]["source"]["bookSourceUrl"], "https://example.org")

    def test_mode_classification_and_count_limit(self):
        web = source("https://web.example.org", search='https://web.example.org/s,{\n  "webView": true\n}')
        js = source("https://js.example.org")
        js["ruleContent"]["content"] = "@js:result.split('>')[1]"
        static = source("https://static.example.org")
        snap = [static, js, web]
        selected = md3_pilot.select_samples(snap, 3)
        self.assertEqual([item["mode"] for item in selected], ["static", "js", "webview"])
        self.assertEqual(md3_pilot.classify_mode(web), "webview")
        self.assertEqual(md3_pilot.classify_mode(js), "js")
        self.assertEqual(md3_pilot.classify_mode(static), "static")
        with self.assertRaises(ValueError):
            md3_pilot.select_samples(snap, 4)
        with self.assertRaises(ValueError):
            md3_pilot.select_samples(snap, -1)

    def test_multiline_webview_option_is_kept_for_explore(self):
        raw = '玄幻::https://example.org/list, {\n  "webView": true\n}\n历史::https://example.org/old'
        self.assertEqual(
            md3_pilot.first_explore_entry(raw),
            'https://example.org/list, {\n  "webView": true\n}',
        )


class SummaryGateTests(unittest.TestCase):
    def test_self_gate_and_sample_accounting(self):
        result = md3_pilot.verify_summary(summary(("PASS", "FAIL")), 2, COMMIT)
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual((result["self_passed"], result["self_failed"]), (5, 0))
        self.assertEqual((result["negative_passed"], result["negative_total"]), (2, 2))
        self.assertEqual((result["sample_passed"], result["sample_failed"]), (1, 1))

    def test_zero_samples_and_sample_failure_do_not_hide_self_gate(self):
        result = md3_pilot.verify_summary(summary(()), 0, COMMIT)
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(result["sample_total"], 0)

    def test_missing_or_failed_positive_breaks_gate(self):
        broken = summary(())
        broken["cases"] = [item for item in broken["cases"] if item["id"] != "js_search_chain"]
        self.assertFalse(md3_pilot.verify_summary(broken, 0, COMMIT)["ok"])
        broken = summary(())
        broken["cases"][0]["status"] = "FAIL"
        broken["cases"][0]["classification"] = "TIMEOUT"
        result = md3_pilot.verify_summary(broken, 0, COMMIT)
        self.assertFalse(result["ok"])
        self.assertTrue(any("static_search_chain" in error for error in result["errors"]))

    def test_wrong_negative_classification_breaks_gate(self):
        broken = summary(())
        for item in broken["cases"]:
            if item["id"] == "negative_empty_content":
                item["classification"] = "RULE_ERROR"
        self.assertFalse(md3_pilot.verify_summary(broken, 0, COMMIT)["ok"])

    def test_sample_count_commit_and_content_key_are_checked(self):
        self.assertFalse(md3_pilot.verify_summary(summary(("PASS",)), 2, COMMIT)["ok"])
        self.assertFalse(md3_pilot.verify_summary(summary(("PASS",)), 1, "0" * 40)["ok"])
        leaked = summary(("PASS",))
        leaked["cases"][0]["content"] = "do not store chapter text"
        result = md3_pilot.verify_summary(leaked, 1, COMMIT)
        self.assertFalse(result["ok"])
        self.assertTrue(any("forbidden" in error for error in result["errors"]))
        extra = summary(("PASS",))
        extra["cases"].append(case("sample_2", "sample", "STATIC", "search", status="FAIL", classification="TIMEOUT"))
        self.assertFalse(md3_pilot.verify_summary(extra, 1, COMMIT)["ok"])


class WorkflowAndPilotContractTests(unittest.TestCase):
    def test_workflow_is_read_only_bounded_and_branch_scoped(self):
        text = WORKFLOW.read_text("utf-8")
        self.assertIn("branches:\n      - ci/md3-pilot", text)
        self.assertIn("workflow_dispatch:", text)
        self.assertNotIn("pull_request", text)
        self.assertNotIn("schedule:", text)
        self.assertNotIn("contents: write", text)
        self.assertNotIn("secrets.", text)
        self.assertNotIn("${{ secrets", text)
        self.assertGreaterEqual(text.count("contents: read"), 2)
        self.assertRegex(text, r"runs-on:\s*ubuntu-latest")
        self.assertIn(COMMIT, text)
        self.assertRegex(text, r"android-emulator-runner@[0-9a-f]{40}")
        self.assertRegex(text, r"api-level:\s*35")
        self.assertIn("target: google_apis", text)
        self.assertIn("arch: x86_64", text)
        self.assertIn("/dev/kvm", text)
        self.assertIn("script: bash ci/md3-pilot/run-emulator-pilot.sh", text)
        self.assertIn("pilot-summary.json", text)
        script = EMU_SCRIPT.read_text("utf-8")
        self.assertIn("iptables", script)
        self.assertIn("ip6tables", script)
        self.assertIn("verify-summary", script)
        self.assertIn("adb pull", script)
        for line in text.splitlines():
            if "uses:" in line and "uses: ./" not in line:
                self.assertRegex(line, r"@[0-9a-f]{40}\b")

    def test_existing_scheduled_workflow_is_untouched(self):
        text = SOURCES_WORKFLOW.read_text("utf-8")
        self.assertIn("branches: [main]", text)
        self.assertIn("contents: write", text)
        self.assertIn("cron: '17 19 * * 5'", text)
        self.assertNotIn("md3-pilot", text)

    def test_kotlin_pilot_calls_native_chain_and_keeps_only_summary(self):
        text = KOTLIN.read_text("utf-8")
        for symbol in (
            "WebBook.searchBookAwait", "WebBook.exploreBookAwait",
            "WebBook.getBookInfoAwait", "WebBook.getChapterListAwait",
            "WebBook.getContentAwait", "needSave = false",
        ):
            self.assertIn(symbol, text)
        for case_id in md3_pilot.SELF_CASES:
            self.assertIn(f'"{case_id}"', text)
        self.assertEqual(text.count("@Test"), 6)
        self.assertIn('\\"webView\\":true', text)
        self.assertIn("webViewDelayTime", text)
        self.assertIn("@js:", text)
        self.assertIn('"only_summary_no_content", true', text)
        self.assertNotIn("Log.d(", text)
        self.assertNotIn("print(", text)


if __name__ == "__main__":
    unittest.main()
