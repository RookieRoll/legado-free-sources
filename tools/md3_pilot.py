#!/usr/bin/env python3
"""Controlled snapshot sampling and summary gate for the isolated MD3 Android pilot.

This module never calls a source or stores chapter text. It only selects existing
snapshot entries, writes the selected plan, and validates the sanitized summary
produced by the on-device instrumentation test.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

MODES = ("static", "js", "webview")
RULE_KEYS = ("ruleSearch", "ruleExplore", "ruleBookInfo", "ruleToc", "ruleContent")
MAX_SAMPLES = 3
DEFAULT_KEYWORD = "诡秘之主"
SELF_CASES: dict[str, dict[str, Any]] = {
    "static_search_chain": {
        "kind": "positive", "engine": "STATIC", "entry": "search",
        "classification": "OK", "chapter_count": 7, "marker_count": 3,
    },
    "js_search_chain": {
        "kind": "positive", "engine": "JS", "entry": "search",
        "classification": "OK", "chapter_count": 5, "marker_count": 3,
    },
    "webview_explore_chain": {
        "kind": "positive", "engine": "WEBVIEW", "entry": "explore",
        "classification": "OK", "chapter_count": 5, "marker_count": 3,
    },
    "negative_empty_content": {
        "kind": "negative", "engine": "STATIC", "entry": "search",
        "classification": "CONTENT_EMPTY", "stage": "content",
    },
    "negative_empty_search": {
        "kind": "negative", "engine": "STATIC", "entry": "search",
        "classification": "SEARCH_EMPTY", "stage": "search",
    },
}
FORBIDDEN_SUMMARY_KEYS = {
    "content", "body", "html", "text", "raw_content", "raw_body",
    "chapter_text", "book_text", "chapter_content", "book_content",
}
_WEBVIEW_OPTION = re.compile(r'"webView"\s*:\s*(?:true|"true"|1)\b', re.IGNORECASE)
_URL_OPTION_START = re.compile(r",\s*\{")


def classify_mode(source: dict[str, Any]) -> str:
    """Classify a source by the first execution feature it needs."""
    for key in ("searchUrl", "exploreUrl"):
        value = source.get(key)
        if isinstance(value, str) and _WEBVIEW_OPTION.search(value):
            return "webview"
    for key in ("searchUrl", "exploreUrl"):
        value = source.get(key)
        if isinstance(value, str) and ("@js:" in value or "<js>" in value):
            return "js"
    for key in RULE_KEYS:
        rule = source.get(key)
        if not isinstance(rule, dict):
            continue
        for key2, value in rule.items():
            if key2 in {"webJs", "formatJs", "preUpdateJs"} and value:
                return "js"
            if isinstance(value, str) and ("@js:" in value or "<js>" in value):
                return "js"
    return "static"


def is_public_source_url(value: Any) -> bool:
    """Reject non-HTTP, local, private, link-local and other non-public literals."""
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        parsed = urlparse(value.strip())
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return False
        host = parsed.hostname.rstrip(".").lower()
    except ValueError:
        return False
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        # DNS names are still bounded at runtime by the emulator network policy.
        return True


def first_explore_entry(raw: Any) -> str:
    """Take the first explore menu URL, keeping a multiline JSON URL option."""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    first, _, rest = raw.strip().partition("\n")
    entry = first.split("::", 1)[1] if "::" in first else first
    entry = entry.strip()
    if _URL_OPTION_START.search(entry):
        depth = entry.count("{") - entry.count("}")
        while depth > 0 and rest:
            line, _, rest = rest.partition("\n")
            entry += "\n" + line
            depth += line.count("{") - line.count("}")
    return entry.strip()


def _eligible(source: dict[str, Any]) -> bool:
    if not isinstance(source, dict):
        return False
    if source.get("bookSourceType") != 0 or source.get("enabled") is not True:
        return False
    if not is_public_source_url(source.get("bookSourceUrl")):
        return False
    toc = source.get("ruleToc")
    content = source.get("ruleContent")
    if not isinstance(toc, dict) or not str(toc.get("chapterList") or "").strip():
        return False
    if not isinstance(content, dict) or not str(content.get("content") or "").strip():
        return False
    search_url = str(source.get("searchUrl") or "").strip()
    explore_url = first_explore_entry(source.get("exploreUrl"))
    return bool(search_url or explore_url)


def _sample_keyword(source: dict[str, Any]) -> str:
    rule = source.get("ruleSearch")
    if isinstance(rule, dict):
        keyword = str(rule.get("checkKeyWord") or "").strip()
        if keyword:
            return keyword
    return DEFAULT_KEYWORD


def select_samples(
    snapshot: list[dict[str, Any]], count: int, seed: str = "20261224"
) -> list[dict[str, Any]]:
    """Deterministically pick up to three eligible sources, one per mode first."""
    if not isinstance(count, int) or not 0 <= count <= MAX_SAMPLES:
        raise ValueError(f"count must be between 0 and {MAX_SAMPLES}")
    groups: dict[str, list[dict[str, Any]]] = {mode: [] for mode in MODES}
    for source in snapshot:
        if _eligible(source):
            groups[classify_mode(source)].append(source)
    for mode in MODES:
        groups[mode].sort(key=lambda item: (
            hashlib.sha256(f"{seed}:{item.get('bookSourceUrl', '')}".encode("utf-8")).hexdigest(),
            str(item.get("bookSourceUrl", "")),
        ))
    selected: list[dict[str, Any]] = []
    cursor = {mode: 0 for mode in MODES}
    while len(selected) < count:
        progressed = False
        for mode in MODES:
            if len(selected) >= count:
                break
            if cursor[mode] >= len(groups[mode]):
                continue
            source = groups[mode][cursor[mode]]
            cursor[mode] += 1
            search_url = str(source.get("searchUrl") or "").strip()
            explore_url = first_explore_entry(source.get("exploreUrl"))
            entry = "search" if search_url else "explore"
            selected.append({
                "id": f"sample_{len(selected) + 1}",
                "mode": mode,
                "entry": entry,
                "keyword": _sample_keyword(source) if entry == "search" else "",
                "exploreUrl": explore_url if entry == "explore" else "",
                "source": source,
            })
            progressed = True
        if not progressed:
            break
    return selected


def _find_forbidden_keys(value: Any, path: str = "$") -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in FORBIDDEN_SUMMARY_KEYS:
                found.append(f"{path}.{key}")
            found.extend(_find_forbidden_keys(item, f"{path}.{key}"))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(_find_forbidden_keys(item, f"{path}[{index}]"))
    return found


def verify_summary(
    summary: dict[str, Any], expected_samples: int, upstream_commit: str
) -> dict[str, Any]:
    """Gate self-test results and account for expected sample outcomes."""
    errors: list[str] = []
    if not isinstance(expected_samples, int) or not 0 <= expected_samples <= MAX_SAMPLES:
        errors.append("expected_samples out of range")
    if not isinstance(summary, dict):
        return {"ok": False, "errors": ["summary is not an object"]}
    if summary.get("schema_version") != 1:
        errors.append("schema_version must be 1")
    if summary.get("upstream_commit") != upstream_commit:
        errors.append("upstream_commit mismatch")
    forbidden = _find_forbidden_keys(summary)
    if forbidden:
        errors.append("forbidden body/content fields: " + ", ".join(forbidden[:5]))
    cases = summary.get("cases")
    if not isinstance(cases, list):
        return {"ok": False, "errors": errors + ["cases must be a list"]}
    by_id: dict[str, dict[str, Any]] = {}
    for case in cases:
        if not isinstance(case, dict) or not isinstance(case.get("id"), str):
            errors.append("malformed case entry")
            continue
        case_id = case["id"]
        if case_id in by_id:
            errors.append(f"duplicate case id: {case_id}")
        by_id[case_id] = case

    self_passed = 0
    negative_total = 0
    negative_passed = 0
    for case_id, spec in SELF_CASES.items():
        case = by_id.get(case_id)
        if case is None:
            errors.append(f"missing self case: {case_id}")
            continue
        if case.get("kind") != spec["kind"]:
            errors.append(f"{case_id}: kind mismatch")
        if case.get("engine") != spec["engine"] or case.get("entry") != spec["entry"]:
            errors.append(f"{case_id}: engine or entry mismatch")
        if spec["kind"] == "negative":
            negative_total += 1
        if case.get("status") != "PASS":
            errors.append(f"{case_id}: status is not PASS")
            if case.get("status") == "FAIL" and case.get("classification"):
                errors.append(f"{case_id}: classified {case.get('classification')}")
            continue
        if case.get("classification") != spec["classification"]:
            errors.append(f"{case_id}: classification mismatch")
            continue
        if spec["kind"] == "positive":
            if case.get("chapter_positions") != ["early", "mid", "late"]:
                errors.append(f"{case_id}: early/mid/late positions incomplete")
            if case.get("expected_marker_count") != spec["marker_count"]:
                errors.append(f"{case_id}: expected marker count mismatch")
            if case.get("content_markers_matched") != spec["marker_count"]:
                errors.append(f"{case_id}: content marker count mismatch")
            if case.get("expected_chapter_count") != spec["chapter_count"]:
                errors.append(f"{case_id}: expected chapter count mismatch")
            if case.get("chapter_count") != spec["chapter_count"]:
                errors.append(f"{case_id}: exact chapter count mismatch")
        else:
            if case.get("expected_classification") != spec["classification"]:
                errors.append(f"{case_id}: expected classification mismatch")
            if case.get("expected_stage") != spec["stage"]:
                errors.append(f"{case_id}: expected stage mismatch")
            if case.get("observed_stage") != spec["stage"]:
                errors.append(f"{case_id}: observed stage mismatch")
            if case.get("required_request_hits_matched") is not True:
                errors.append(f"{case_id}: required request hits not proven")
            negative_passed += 1
        self_passed += 1

    sample_cases = [case for case in cases if isinstance(case, dict) and case.get("kind") == "sample"]
    expected_ids = [f"sample_{index}" for index in range(1, (expected_samples or 0) + 1)]
    sample_ids = [str(case.get("id")) for case in sample_cases]
    if isinstance(expected_samples, int) and expected_samples >= 0:
        if sorted(sample_ids) != sorted(expected_ids):
            errors.append(
                f"sample case ids mismatch: expected {expected_ids}, got {sample_ids}"
            )
    sample_passed = 0
    sample_failed = 0
    for case in sample_cases:
        if case.get("status") == "PASS":
            if case.get("classification") != "OK":
                errors.append(f"{case.get('id')}: PASS sample must be class OK")
            elif case.get("chapter_positions") != ["early", "mid", "late"]:
                errors.append(f"{case.get('id')}: sample positions incomplete")
            else:
                sample_passed += 1
        elif case.get("status") == "FAIL":
            if not case.get("classification") or case.get("classification") == "OK":
                errors.append(f"{case.get('id')}: failed sample lacks a classification")
            else:
                sample_failed += 1
        else:
            errors.append(f"{case.get('id')}: unknown sample status")

    self_total = len(SELF_CASES)
    result = {
        "ok": not errors,
        "errors": errors,
        "upstream_commit": upstream_commit,
        "self_total": self_total,
        "self_passed": self_passed,
        "self_failed": self_total - self_passed,
        "negative_total": negative_total,
        "negative_passed": negative_passed,
        "sample_total": len(sample_cases),
        "sample_passed": sample_passed,
        "sample_failed": sample_failed,
        "classifications": dict(sorted(Counter(
            str(case.get("classification", "UNKNOWN")) for case in cases
        ).items())),
        "only_summary_checked": True,
    }
    return result


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    select = sub.add_parser("select", help="select a controlled snapshot sample")
    select.add_argument("--snapshot", type=Path, required=True)
    select.add_argument("--count", type=int, required=True)
    select.add_argument("--seed", default="20261224")
    select.add_argument("--output", type=Path, required=True)
    verify = sub.add_parser("verify-summary", help="gate the sanitized device summary")
    verify.add_argument("--summary", type=Path, required=True)
    verify.add_argument("--expected-samples", type=int, required=True)
    verify.add_argument("--upstream-commit", required=True)
    verify.add_argument("--output", type=Path)
    args = parser.parse_args(argv)

    if args.command == "select":
        snapshot = _load_json(args.snapshot)
        if not isinstance(snapshot, list):
            raise SystemExit("snapshot root must be an array")
        selected = select_samples(snapshot, args.count, args.seed)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(selected, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        plan = {
            "selected": len(selected),
            "ids": [item["id"] for item in selected],
            "modes": [item["mode"] for item in selected],
            "entries": [item["entry"] for item in selected],
        }
        print(json.dumps(plan, ensure_ascii=False))
        return 0

    summary = _load_json(args.summary)
    result = verify_summary(summary, args.expected_samples, args.upstream_commit)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
