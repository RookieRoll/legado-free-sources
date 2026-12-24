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
             expected_chapter_count=7, expected_marker_count=3,
             chapter_count=7, chapter_positions=["early", "mid", "late"],
             content_markers_matched=3),
        case("js_search_chain", "positive", "JS", "search",
             expected_chapter_count=5, expected_marker_count=3,
             chapter_count=5, chapter_positions=["early", "mid", "late"],
             content_markers_matched=3),
        case("webview_explore_chain", "positive", "WEBVIEW", "explore",
             expected_chapter_count=5, expected_marker_count=3,
             chapter_count=5, chapter_positions=["early", "mid", "late"],
             content_markers_matched=3),
        case("negative_empty_content", "negative", "STATIC", "search",
             classification="CONTENT_EMPTY", expected_classification="CONTENT_EMPTY",
             expected_stage="content", observed_stage="content",
             required_request_hits_matched=True),
        case("negative_empty_search", "negative", "STATIC", "search",
             classification="SEARCH_EMPTY", expected_classification="SEARCH_EMPTY",
             expected_stage="search", observed_stage="search",
             required_request_hits_matched=True),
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

    def test_positive_requires_exact_chapters_and_all_three_markers(self):
        for index, chapters in ((0, 7), (1, 5), (2, 5)):
            for mutate in (
                lambda item, n=chapters: item.update(chapter_count=n - 1),
                lambda item, n=chapters: item.update(expected_chapter_count=n - 1),
                lambda item: item.update(content_markers_matched=2),
                lambda item: item.pop("expected_marker_count", None),
                lambda item: item.update(chapter_positions=["early", "late"]),
            ):
                broken = summary(())
                mutate(broken["cases"][index])
                self.assertFalse(md3_pilot.verify_summary(broken, 0, COMMIT)["ok"])

    def test_negative_requires_stage_and_request_hit_proof(self):
        for index in (3, 4):
            for mutate in (
                lambda item: item.update(observed_stage="setup"),
                lambda item: item.update(expected_stage="setup"),
                lambda item: item.update(required_request_hits_matched=False),
                lambda item: item.pop("required_request_hits_matched", None),
                lambda item: item.pop("observed_stage", None),
            ):
                broken = summary(())
                mutate(broken["cases"][index])
                self.assertFalse(md3_pilot.verify_summary(broken, 0, COMMIT)["ok"])

    def test_sample_count_commit_and_content_key_are_checked(self):
        self.assertFalse(md3_pilot.verify_summary(summary(("PASS",)), 0, COMMIT)["ok"])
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
        self.assertIn("SAMPLE_COUNT: '0'", text)
        self.assertNotIn("sample_count", text)
        self.assertNotIn("inputs:", text)
        self.assertIn('--count "$SAMPLE_COUNT"', text)
        self.assertIn("script: bash ci/md3-pilot/run-emulator-pilot.sh", text)
        self.assertIn("pilot-summary.json", text)
        self.assertIn("raw instrumentation and build logs were not copied into artifacts", text)
        upload_block = text.split("uses: actions/upload-artifact", 1)[1]
        self.assertNotIn("instrumentation.txt", upload_block)
        self.assertNotIn("pilot-samples.json", upload_block)
        script = EMU_SCRIPT.read_text("utf-8")
        self.assertIn("verify-summary", script)
        self.assertIn("adb pull", script)
        self.assertIn("pm list packages -U io.legato.kazusa.debug", script)
        self.assertIn('--uid-owner $APP_UID', script)
        self.assertIn("iptables -N MD3_PILOT_OUT", script)
        self.assertIn("iptables -A MD3_PILOT_OUT -o lo -d 127.0.0.1/32 -j ACCEPT", script)
        self.assertIn("iptables -A MD3_PILOT_OUT -j REJECT", script)
        self.assertIn("ip6tables -N MD3_PILOT_OUT6", script)
        self.assertIn("ip6tables -A MD3_PILOT_OUT6 -j REJECT", script)
        self.assertNotIn("iptables -F OUTPUT", script)
        self.assertNotIn("iptables -P OUTPUT", script)
        self.assertNotIn("ip6tables -F OUTPUT", script)
        self.assertNotIn("ip6tables -P OUTPUT", script)
        self.assertNotIn("iptables -F INPUT", script)
        self.assertNotIn("10.0.2.3", script)
        self.assertNotIn("instrumentation.txt", script)
        self.assertNotIn("tee ", script)
        self.assertIn('RAW_LOG="$RUNNER_TEMP/md3-instrumentation.raw"', script)
        self.assertIn('> "$RAW_LOG" 2>&1', script)
        self.assertIn('rm -f "$RAW_LOG"', script)
        self.assertIn("raw output was not retained or uploaded", script)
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
        self.assertIn("InstrumentationRegistry.getArguments()", text)
        self.assertNotIn("instrumentation.arguments", text)
        self.assertIn("import androidx.test.ext.junit.runners.AndroidJUnit4", text)
        self.assertIn("@RunWith(AndroidJUnit4::class)", text)
        self.assertIn("TOC_COUNT_MISMATCH", text)
        self.assertIn("requireMarkers = true", text)
        self.assertIn("expectedMarkers.size == 3", text)
        self.assertIn("CONTENT_MARKER_MISSING_", text)
        self.assertIn("requirePilot(content.contains(expected!!), markerCategory)", text)
        self.assertNotIn("val valid = if (expected != null)", text)
        self.assertIn("expected_stage", text)
        self.assertIn("observed_stage", text)
        self.assertIn("required_request_hits_matched", text)
        self.assertIn('expectedStage = "content"', text)
        self.assertIn('expectedStage = "search"', text)
        self.assertIn("requiredHits.all { (path, count) -> server.hitCount(path) >= count }", text)
        self.assertIn("category == expectedCategory && observedStage == expectedStage && hitsMatched", text)

        def block_after(marker):
            return text.split(marker, 1)[1].split("@Test", 1)[0]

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


if __name__ == "__main__":
    unittest.main()
