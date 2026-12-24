#!/usr/bin/env python3
"""Controlled snapshot sampling and sanitized summary gates for the Legado pilot.

This module never runs a book source or stores chapter text.  It only reads the
pinned snapshot, writes a device-only execution plan plus a sanitized plan
summary, and verifies the sanitized self-test/external-sample summaries.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

MODES = ("static", "js", "webview")
ENTRIES = ("search", "explore")
RULE_KEYS = ("ruleSearch", "ruleExplore", "ruleBookInfo", "ruleToc", "ruleContent")
JS_FIELDS = {"webJs", "formatJs", "preUpdateJs", "bodyJs", "callBackJs"}
MAX_SAMPLES = 3
MAX_BATCH_SAMPLES = 50
MAX_BATCH_SUMMARY_CASES = MAX_BATCH_SAMPLES
BATCH_ID_RE = re.compile(r"^batch_[0-9]{3}$")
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
    "source", "sources", "rules", "rule", "ruleSearch", "ruleExplore",
    "ruleBookInfo", "ruleToc", "ruleContent", "bookSourceUrl", "searchUrl",
    "exploreUrl", "url", "urls", "header", "headers", "cookie", "cookies",
    "token", "authorization", "keyword", "keywords", "query", "response_body",
}
_FORBIDDEN_VALUE = re.compile(r"https?://|@js:|<js>|<html|<!doctype", re.IGNORECASE)
_CLASSIFICATION_RE = re.compile(r"^[A-Z][A-Za-z0-9_]{1,79}$")
_ENGINE_CLASSIFICATION_RE = re.compile(r"^ENGINE_ERROR_[A-Za-z_$][A-Za-z0-9_$]{0,63}$")
_SAMPLE_CLASSIFICATIONS = {
    "OK", "PATH_UNVERIFIED", "CONTENT_QUALITY_LOW",
    "TIMEOUT", "DNS_ERROR", "TLS_ERROR", "CONNECT_ERROR",
    "CONTENT_EMPTY", "TOC_EMPTY", "CANCELLED", "RULE_ERROR",
    "ASSERTION_MISMATCH", "EXPECTED_REJECTION_NOT_OBSERVED",
    "UNSUPPORTED_ENTRY", "SEARCH_EMPTY", "EXPLORE_EMPTY",
    "SEARCH_EMPTY_AFTER_RETRY", "SEARCH_INTERCEPTED",
    "SEARCH_RATE_LIMITED", "SEARCH_HTTP_ERROR",
    "SEARCH_DIAGNOSTIC_MISSING", "SEARCH_DIAGNOSTIC_INCOMPLETE",
    "SEARCH_STATUS_UNKNOWN", "NETWORK_ERROR",
    "BOOK_NAME_MISMATCH", "DETAIL_NAME_MISMATCH", "TOC_TOO_SHORT",
    "TOC_COUNT_MISMATCH", "CONTENT_MARKERS_INVALID",
    "CONTENT_MARKER_MISSING_EARLY", "CONTENT_MARKER_MISSING_MID",
    "CONTENT_MARKER_MISSING_LATE", "CONTENT_UNEXPECTEDLY_EMPTY",
    "REQUEST_PATH_MISMATCH", "SAMPLE_COUNT_INVALID",
    "SAMPLE_PLAN_COUNT_MISMATCH", "ISOLATION_MODE_MISMATCH",
    "SYSTEM_PROXY_ACTIVE", "ISOLATION_HOST_REACHABLE",
    "NETWORK_POLICY_UNVERIFIED", "ISOLATION_CANARY_CONFIG_INVALID",
    "ISOLATION_CANARY_PROBE_TIMEOUT", "ISOLATION_CANARY_PROBE_ERROR",
}
_ACTUAL_MODES = set(MODES) | {"unverified"}
_OBSERVED_MODE_SEQUENCES = {
    (), ("static",), ("js",), ("webview",), ("webview", "js"),
}
_GENERATED_AT_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})$"
)
_WEBVIEW_PACKAGE_RE = re.compile(
    r"^(?:unknown|[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+)$"
)
_WEBVIEW_VERSION_RE = re.compile(r"^(?:unknown|[0-9]+(?:\.[0-9A-Za-z_-]+)*)$")
_URL_OPTION = re.compile(r",\s*(\{.*\})\s*$", re.DOTALL)
_URL_LITERAL = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_SENSITIVE_HEADER_KEYS = {
    "authorization", "cookie", "proxy-authorization", "x-api-key", "token", "proxy",
}
_CREDENTIAL_FIELDS = ("loginUrl", "loginUi", "loginJs", "loginCheckJs")
_QUALITY_VALUES = {"GOOD", "SHORT", "LOW_VARIETY", "EMPTY"}
_STAGES = {"not_started", "search", "explore", "detail", "toc", "content"}
_TOP_KEYS = {
    "schema_version", "generated_at", "phase", "upstream_commit", "device",
    "isolation", "summary", "only_summary_no_content", "cases",
}
_SELF_TOP_KEYS = (_TOP_KEYS - {"isolation"}) | {"observation_guard"}
_EXTERNAL_TOP_KEYS = _TOP_KEYS
_OBSERVATION_GUARD_KEYS = {"executed", "passed"}
_DEVICE_KEYS = {"sdk_int", "webview_package", "webview_version"}
_ISOLATION_KEYS = {
    "external_mode", "system_proxy_direct", "host_canary_blocked",
    "network_policy_verified",
}
_SUMMARY_KEYS = {
    "self_total", "positive_passed", "negative_passed", "sample_total",
    "sample_passed", "sample_failed", "sample_verified", "sample_unverified",
}
_SELF_CASE_KEYS = {
    "id", "kind", "engine", "entry", "status", "classification",
    "expected_classification", "expected_stage", "observed_stage",
    "required_request_hits_matched", "expected_chapter_count",
    "expected_marker_count", "chapter_count", "chapter_positions",
    "content_markers_matched", "duration_ms",
}
_SAMPLE_CASE_KEYS = {
    "id", "kind", "planned_entry", "planned_mode", "entry", "mode",
    "observed_modes", "verification", "path_verified", "status",
    "classification", "stage", "chapter_count", "chapter_positions",
    "content_quality", "duration_ms", "search_diagnostics",
}
_SEARCH_OUTCOMES = {
    "RESULTS", "EMPTY_RESULT", "NO_RESPONSE", "HTTP_ERROR",
    "INTERCEPTED", "RATE_LIMITED", "STATUS_UNKNOWN", "RESULT_UNKNOWN",
}
_SEARCH_INTERCEPTIONS = {
    "NONE", "RATE_LIMITED", "CAPTCHA_CHALLENGE", "WAF_CHALLENGE",
    "ACCESS_DENIED", "LOGIN_REQUIRED",
}
_SEARCH_ERROR_KINDS = {
    "NONE", "TIMEOUT", "DNS_ERROR", "TLS_ERROR", "CONNECT_ERROR",
    "IO_ERROR", "OTHER",
}
_SEARCH_RETRY_STATES = {"NOT_ATTEMPTED", "DIFFERENT_KEYWORD"}
_SEARCH_ATTEMPT_KEYS = (
    "attempt", "outcome", "response_obtained", "http_status_known",
    "http_status", "response_length_bytes", "response_length_unit",
    "interception", "error_kind",
)
_SEARCH_DIAGNOSTIC_KEYS = {"attempts", "retry"}
_RESPONSE_LENGTH_UNIT = "utf8_bytes"


_TEMPLATE = re.compile(r"\{\{(.*?)\}\}", re.DOTALL)
_SIMPLE_TEMPLATE = re.compile(
    r"^\s*[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)*\s*$"
)


def _has_js_marker(value: str) -> bool:
    lower = value.lower()
    if "@js:" in lower or "<js>" in lower:
        return True
    # Ordinary Legado URL/rule placeholders (key, page, chapter.title, $.field)
    # are substitutions, not explicit JS rule expressions.
    for match in _TEMPLATE.finditer(value):
        if not _SIMPLE_TEMPLATE.match(match.group(1)):
            return True
    return False


def _split_url_option(raw: str) -> tuple[str, dict[str, Any] | None, bool]:
    text = raw.strip()
    match = _URL_OPTION.search(text)
    if not match:
        open_match = re.search(r",\s*\{", text)
        if open_match:
            return text[:open_match.start()].strip(), None, True
        return text, None, False
    base = text[:match.start()].strip()
    try:
        option = json.loads(match.group(1))
    except Exception:
        return base, None, True
    if not isinstance(option, dict):
        return base, None, True
    return base, option, False


def _url_modes(raw: Any) -> tuple[bool, bool, bool]:
    """Return (uses_webview, uses_js, ambiguous) for a URL or template string."""
    if not isinstance(raw, str) or not raw.strip():
        return False, False, False
    _, option, malformed = _split_url_option(raw)
    webview = False
    js = _has_js_marker(raw)
    ambiguous = malformed and (
        "webview" in raw.lower() or "bodyjs" in raw.lower() or '"js"' in raw.lower()
    )
    if option is not None:
        web_value = option.get("webView")
        if isinstance(web_value, bool):
            webview = web_value
        elif isinstance(web_value, (int, float)):
            webview = int(web_value) == 1
        elif isinstance(web_value, str):
            webview = web_value.strip().lower() in {"true", "1"}
        for key in ("js", "bodyJs"):
            value = option.get(key)
            if isinstance(value, str) and value.strip():
                js = True
    return webview, js, ambiguous


def _rule_modes(value: Any, key: str | None = None) -> tuple[bool, bool, bool]:
    webview = js = ambiguous = False
    if isinstance(value, str):
        if key in JS_FIELDS and value.strip():
            js = True
        w, j, a = _url_modes(value)
        return webview or w, js or j, ambiguous or a
    if isinstance(value, list):
        for item in value:
            w, j, a = _rule_modes(item)
            webview = webview or w
            js = js or j
            ambiguous = ambiguous or a
    elif isinstance(value, dict):
        for item_key, item in value.items():
            w, j, a = _rule_modes(item, str(item_key))
            webview = webview or w
            js = js or j
            ambiguous = ambiguous or a
    return webview, js, ambiguous


def _source_modes(source: dict[str, Any], explore_url: str | None = None) -> tuple[bool, bool, bool]:
    webview = js = ambiguous = False
    candidates: list[Any] = [source.get("searchUrl")]
    if explore_url is not None:
        candidates.append(explore_url)
    else:
        candidates.append(first_explore_entry(source.get("exploreUrl")))
    for raw in candidates:
        w, j, a = _url_modes(raw)
        webview = webview or w
        js = js or j
        ambiguous = ambiguous or a
    for key in RULE_KEYS:
        w, j, a = _rule_modes(source.get(key))
        webview = webview or w
        js = js or j
        ambiguous = ambiguous or a
    return webview, js, ambiguous


def _mode_for_entry(source: dict[str, Any], entry: str, explore_url: str) -> tuple[str, bool]:
    """Mode for the chosen entry plus the downstream chain stages only."""
    webview = js = ambiguous = False
    if entry == "search":
        pairs = [(source.get("searchUrl"), False), (source.get("ruleSearch"), True)]
    else:
        explore_rule = source.get("ruleExplore")
        if not isinstance(explore_rule, dict) or not str(explore_rule.get("bookList") or "").strip():
            explore_rule = source.get("ruleSearch")
        pairs = [(explore_url, False), (explore_rule, True)]
    for value, is_rule in pairs:
        if is_rule:
            w, j, a = _rule_modes(value)
        else:
            w, j, a = _url_modes(value)
        webview = webview or w
        js = js or j
        ambiguous = ambiguous or a
    for key in ("ruleBookInfo", "ruleToc", "ruleContent"):
        w, j, a = _rule_modes(source.get(key))
        webview = webview or w
        js = js or j
        ambiguous = ambiguous or a
    mode = "webview" if webview else "js" if js else "static"
    return mode, ambiguous


def classify_mode(source: dict[str, Any], explore_url: str | None = None) -> str:
    """Primary execution path using the same precedence as the device tracker."""
    webview, js, _ = _source_modes(source, explore_url)
    if webview:
        return "webview"
    if js:
        return "js"
    return "static"


def _resolved_url(base_url: str, raw: str) -> str | None:
    base, _, malformed = _split_url_option(raw)
    if malformed or not base:
        return None
    try:
        return urljoin(base_url, base)
    except ValueError:
        return None


def is_public_source_url(value: Any) -> bool:
    """Reject non-HTTP and local/private/link-local/metadata literal destinations."""
    if not isinstance(value, str) or not value.strip():
        return False
    raw = value.strip()
    base, _, malformed = _split_url_option(raw)
    if malformed:
        return False
    try:
        parsed = urlparse(base)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return False
        host = parsed.hostname.rstrip(".").lower()
    except ValueError:
        return False
    if host == "localhost" or host.endswith((
        ".localhost", ".local", ".internal", ".home.arpa", ".lan", ".corp",
        ".intranet", ".test", ".invalid", ".example", ".onion",
    )):
        return False
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_global
    except ValueError:
        # A public DNS name must at least be qualified; the runtime firewall is
        # still authoritative for resolved addresses and redirects.
        return "." in host


def first_explore_entry(raw: Any) -> str:
    """Take the first non-empty explore URL, including multiline URL options."""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    text = raw.strip()
    try:
        parsed = json.loads(text)
    except Exception:
        parsed = None
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, dict):
                url = item.get("url")
                if isinstance(url, str) and url.strip():
                    return url.strip()
    # Legacy line-oriented fallback for fixtures and older source formats.
    lines = text.splitlines()
    for index, line in enumerate(lines):
        candidate = line.split("::", 1)[1] if "::" in line else line
        candidate = candidate.strip()
        if not candidate or candidate.startswith("[") or candidate.startswith("{"):
            continue
        rest = "\n".join(lines[index + 1:])
        if re.search(r",\s*\{", candidate) or candidate.count("{") > candidate.count("}"):
            depth = candidate.count("{") - candidate.count("}")
            while depth > 0 and rest:
                next_line, _, rest = rest.partition("\n")
                candidate += "\n" + next_line
                depth += next_line.count("{") - next_line.count("}")
        return candidate.strip()
    return ""


def _public_url_literals(value: Any) -> bool:
    if isinstance(value, str):
        for match in _URL_LITERAL.findall(value):
            candidate = match.rstrip("),.;")
            base, _, _ = _split_url_option(candidate)
            if not is_public_source_url(base):
                return False
    elif isinstance(value, list):
        return all(_public_url_literals(item) for item in value)
    elif isinstance(value, dict):
        return all(_public_url_literals(item) for item in value.values())
    return True


def _has_credentials(source: dict[str, Any]) -> bool:
    for field in _CREDENTIAL_FIELDS:
        if str(source.get(field) or "").strip():
            return True
    if source.get("enabledCookieJar") is True:
        return True
    header = source.get("header")
    if isinstance(header, str) and header.strip():
        try:
            parsed = json.loads(header)
        except Exception:
            return True
        if not isinstance(parsed, dict):
            return True
        for key, value in parsed.items():
            if str(key).lower() in _SENSITIVE_HEADER_KEYS and str(value or "").strip():
                return True
    return False


def _choose_entry(source: dict[str, Any]) -> tuple[str, str]:
    search_url = str(source.get("searchUrl") or "").strip()
    search_rule = source.get("ruleSearch")
    if (
        search_url
        and isinstance(search_rule, dict)
        and str(search_rule.get("bookList") or "").strip()
    ):
        return "search", ""
    explore_url = first_explore_entry(source.get("exploreUrl"))
    explore_rule = source.get("ruleExplore")
    if not isinstance(explore_rule, dict) or not str(explore_rule.get("bookList") or "").strip():
        explore_rule = search_rule
    if (
        explore_url
        and isinstance(explore_rule, dict)
        and str(explore_rule.get("bookList") or "").strip()
    ):
        return "explore", explore_url
    return "", ""


def _eligible(source: dict[str, Any]) -> bool:
    if not isinstance(source, dict):
        return False
    if source.get("bookSourceType") != 0 or source.get("enabled") is not True:
        return False
    if _has_credentials(source):
        return False
    base = source.get("bookSourceUrl")
    if not is_public_source_url(base):
        return False
    toc = source.get("ruleToc")
    content = source.get("ruleContent")
    if not isinstance(toc, dict) or not str(toc.get("chapterList") or "").strip():
        return False
    if not isinstance(content, dict) or not str(content.get("content") or "").strip():
        return False
    entry, explore_url = _choose_entry(source)
    if entry == "search":
        entry_url = _resolved_url(str(base), str(source.get("searchUrl") or ""))
    else:
        entry_url = _resolved_url(str(base), explore_url)
    if not entry_url or not is_public_source_url(entry_url):
        return False
    # Every mode must be provable from explicit source syntax; ambiguous URL
    # options are excluded rather than guessed.
    for key in RULE_KEYS:
        _, _, ambiguous = _rule_modes(source.get(key))
        if ambiguous:
            return False
    _, _, ambiguous = _url_modes(source.get("searchUrl"))
    if ambiguous:
        return False
    _, _, ambiguous = _url_modes(explore_url)
    if ambiguous:
        return False
    # Reject rules/entry fields carrying explicit private/loopback/metadata URL
    # literals, including unused explore menu entries.
    for value in (source.get("searchUrl"), source.get("exploreUrl"), *(source.get(k) for k in RULE_KEYS)):
        if not _public_url_literals(value):
            return False
    return True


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
            entry, explore_url = _choose_entry(source)
            mode, _ = _mode_for_entry(source, entry, explore_url)
            groups[mode].append(source)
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
            entry, explore_url = _choose_entry(source)
            selected.append({
                "id": f"sample_{len(selected) + 1}",
                "mode": mode,
                "entry": entry,
                "keyword": _sample_keyword(source) if entry == "search" else "",
                "exploreUrl": explore_url,
                "source": source,
            })
            progressed = True
        if not progressed:
            break
    return selected


def plan_summary(
    selected: list[dict[str, Any]], seed: str, snapshot_sha256: str
) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "selected": len(selected),
        "seed": seed,
        "snapshot_sha256": snapshot_sha256,
        "samples": [
            {"id": item["id"], "mode": item["mode"], "entry": item["entry"]}
            for item in selected
        ],
    }


def _scan_summary(value: Any, path: str = "$") -> list[str]:
    errors: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            key_text = str(key)
            if key_text.lower() in {k.lower() for k in FORBIDDEN_SUMMARY_KEYS}:
                errors.append(f"{path}.{key_text}: forbidden key")
            errors.extend(_scan_summary(item, f"{path}.{key_text}"))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            errors.extend(_scan_summary(item, f"{path}[{index}]"))
    elif isinstance(value, str):
        if _FORBIDDEN_VALUE.search(value):
            errors.append(f"{path}: forbidden URL/script/body-like value")
    return errors


def _check_keys(value: Any, allowed: set[str], path: str, errors: list[str]) -> None:
    if not isinstance(value, dict):
        errors.append(f"{path}: expected object")
        return
    for key in value:
        if str(key) not in allowed:
            errors.append(f"{path}.{key}: unexpected field")


def _check_device(summary: dict[str, Any], errors: list[str]) -> None:
    device = summary.get("device")
    _check_keys(device, _DEVICE_KEYS, "$.device", errors)
    if isinstance(device, dict):
        sdk_int = device.get("sdk_int")
        if (
            not isinstance(sdk_int, int)
            or isinstance(sdk_int, bool)
            or not 1 <= sdk_int <= 1000
        ):
            errors.append("$.device.sdk_int must be a plausible integer SDK level")
        package = device.get("webview_package")
        if not isinstance(package, str) or not _WEBVIEW_PACKAGE_RE.fullmatch(package):
            errors.append("$.device.webview_package has an invalid value")
        version = device.get("webview_version")
        if not isinstance(version, str) or not _WEBVIEW_VERSION_RE.fullmatch(version):
            errors.append("$.device.webview_version has an invalid value")


def _base_summary_errors(
    summary: dict[str, Any], upstream_commit: str, *, phase: str, allowed_top: set[str]
) -> list[str]:
    errors: list[str] = []
    if not isinstance(summary, dict):
        return ["summary is not an object"]
    _check_keys(summary, allowed_top, "$", errors)
    if summary.get("schema_version") != 2:
        errors.append("schema_version must be 2")
    if summary.get("phase") != phase:
        errors.append(f"phase must be {phase}")
    generated_at = summary.get("generated_at")
    if not isinstance(generated_at, str) or not _GENERATED_AT_RE.fullmatch(generated_at):
        errors.append("generated_at must be an ISO-8601 UTC/offset timestamp")
    else:
        try:
            datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
        except ValueError:
            errors.append("generated_at must be an ISO-8601 UTC/offset timestamp")
    if summary.get("upstream_commit") != upstream_commit:
        errors.append("upstream_commit mismatch")
    if summary.get("only_summary_no_content") is not True:
        errors.append("only_summary_no_content must be true")
    _check_device(summary, errors)
    _check_keys(summary.get("summary"), _SUMMARY_KEYS, "$.summary", errors)
    errors.extend(_scan_summary(summary))
    return errors


def _check_summary_block(
    summary: dict[str, Any], expected: dict[str, int], errors: list[str]
) -> None:
    block = summary.get("summary")
    if not isinstance(block, dict):
        return
    if set(block) != set(expected):
        errors.append("$.summary fields do not match phase")
    for key, expected_value in expected.items():
        value = block.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            errors.append(f"$.summary.{key} must be a non-negative integer")
        elif value != expected_value:
            errors.append(f"$.summary.{key} does not match case results")


def _valid_sample_classification(value: Any) -> bool:
    if not isinstance(value, str) or not _CLASSIFICATION_RE.fullmatch(value):
        return False
    return value in _SAMPLE_CLASSIFICATIONS or bool(
        _ENGINE_CLASSIFICATION_RE.fullmatch(value)
    )


def verify_self(summary: dict[str, Any], upstream_commit: str) -> dict[str, Any]:
    errors = _base_summary_errors(
        summary, upstream_commit, phase="self", allowed_top=_SELF_TOP_KEYS
    )
    if not isinstance(summary, dict):
        return {"ok": False, "errors": errors}
    guard = summary.get("observation_guard")
    _check_keys(guard, _OBSERVATION_GUARD_KEYS, "$.observation_guard", errors)
    if not isinstance(guard, dict) or guard.get("executed") is not True or guard.get("passed") is not True:
        errors.append("observation_guard requires executed=true and passed=true")
    cases = summary.get("cases")
    if not isinstance(cases, list):
        return {"ok": False, "errors": errors + ["cases must be a list"], "phase": "self"}
    by_id: dict[str, dict[str, Any]] = {}
    for case in cases:
        if not isinstance(case, dict) or not isinstance(case.get("id"), str):
            errors.append("malformed case entry")
            continue
        case_id = case["id"]
        if case_id in by_id:
            errors.append(f"duplicate case id: {case_id}")
        by_id[case_id] = case
        _check_keys(case, _SELF_CASE_KEYS, f"$.cases[{case_id}]", errors)
    for case_id in by_id:
        if case_id not in SELF_CASES:
            errors.append(f"unexpected self case id: {case_id}")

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
        duration = case.get("duration_ms")
        if duration is not None and (
            not isinstance(duration, int) or isinstance(duration, bool) or duration < 0
        ):
            errors.append(f"{case_id}: duration_ms must be a non-negative integer")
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

    self_total = len(SELF_CASES)
    positive_passed = sum(
        1 for case_id, spec in SELF_CASES.items()
        if spec["kind"] == "positive" and by_id.get(case_id, {}).get("status") == "PASS"
    )
    _check_summary_block(summary, {
        "self_total": self_total,
        "positive_passed": positive_passed,
        "negative_passed": negative_passed,
    }, errors)
    return {
        "ok": not errors,
        "errors": errors,
        "phase": "self",
        "upstream_commit": upstream_commit,
        "self_total": self_total,
        "self_passed": self_passed,
        "self_failed": self_total - self_passed,
        "negative_total": negative_total,
        "negative_passed": negative_passed,
        "sample_total": 0,
        "classifications": dict(sorted(Counter(
            str(case.get("classification", "UNKNOWN"))
            for case in by_id.values()
        ).items())),
        "only_summary_checked": True,
    }


def _extract_plan_samples(plan: Any) -> list[dict[str, str]]:
    if isinstance(plan, dict):
        items = plan.get("samples")
    else:
        items = plan
    if not isinstance(items, list):
        raise ValueError("plan samples must be a list")
    cleaned: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("plan sample must be an object")
        case_id = item.get("id")
        mode = item.get("mode")
        entry = item.get("entry")
        if not isinstance(case_id, str) or not re.fullmatch(r"sample_[1-9][0-9]*", case_id):
            raise ValueError("invalid sample id")
        if mode not in MODES:
            raise ValueError(f"{case_id}: invalid mode")
        if entry not in ENTRIES:
            raise ValueError(f"{case_id}: invalid entry")
        if case_id in seen:
            raise ValueError(f"duplicate plan id: {case_id}")
        seen.add(case_id)
        cleaned.append({"id": case_id, "mode": mode, "entry": entry})
    return cleaned


def _check_quality(value: Any, case_id: str, errors: list[str]) -> bool:
    if not isinstance(value, dict):
        errors.append(f"{case_id}: content_quality must be an object")
        return False
    if set(value.keys()) != {"early", "mid", "late"}:
        errors.append(f"{case_id}: content_quality must have early/mid/late")
        return False
    valid = True
    for position in ("early", "mid", "late"):
        if value.get(position) not in _QUALITY_VALUES:
            errors.append(f"{case_id}: invalid content quality for {position}")
            valid = False
    return valid


def _check_search_attempt(
    value: Any, expected_attempt: int, path: str, errors: list[str]
) -> tuple[str | None, dict[str, Any] | None]:
    if not isinstance(value, dict):
        errors.append(f"{path}: expected object")
        return None, None
    for key in value:
        if str(key) not in _SEARCH_ATTEMPT_KEYS:
            errors.append(f"{path}.{key}: unexpected field")
    if value.get("attempt") != expected_attempt:
        errors.append(f"{path}.attempt must equal {expected_attempt}")
    outcome = value.get("outcome")
    if outcome not in _SEARCH_OUTCOMES:
        errors.append(f"{path}.outcome is invalid")
        outcome = None
    obtained = value.get("response_obtained")
    if not isinstance(obtained, bool):
        errors.append(f"{path}.response_obtained must be a boolean")
        obtained = None
    status_known = value.get("http_status_known")
    if not isinstance(status_known, bool):
        errors.append(f"{path}.http_status_known must be a boolean")
        status_known = None
    status = value.get("http_status")
    length = value.get("response_length_bytes")
    interception = value.get("interception")
    if interception not in _SEARCH_INTERCEPTIONS:
        errors.append(f"{path}.interception is invalid")
        interception = None
    error_kind = value.get("error_kind")
    if error_kind not in _SEARCH_ERROR_KINDS:
        errors.append(f"{path}.error_kind is invalid")
        error_kind = None
    if value.get("response_length_unit") != _RESPONSE_LENGTH_UNIT:
        errors.append(f"{path}.response_length_unit must be {_RESPONSE_LENGTH_UNIT}")
    if obtained is True:
        if (
            not isinstance(length, int) or isinstance(length, bool)
            or length < 0
        ):
            errors.append(f"{path}.response_length_bytes must be a non-negative integer")
            length = None
        if error_kind != "NONE":
            errors.append(f"{path}.error_kind must be NONE when a response was obtained")
        if status_known is True:
            if (
                not isinstance(status, int) or isinstance(status, bool)
                or not 100 <= status <= 599
            ):
                errors.append(f"{path}.http_status must be an integer HTTP status when known")
                status = None
            if outcome == "STATUS_UNKNOWN":
                errors.append(f"{path}.outcome cannot be STATUS_UNKNOWN when HTTP status is known")
        elif status_known is False:
            if status is not None:
                errors.append(f"{path}.http_status must be null when HTTP status is unknown")
            status = None
        if outcome == "NO_RESPONSE":
            errors.append(f"{path}.outcome is inconsistent with an obtained response")
        if interception is not None and outcome is not None:
            if interception == "RATE_LIMITED":
                if outcome != "RATE_LIMITED":
                    errors.append(f"{path}.outcome must be RATE_LIMITED for interception")
            elif interception != "NONE":
                if outcome != "INTERCEPTED":
                    errors.append(f"{path}.outcome must be INTERCEPTED for interception")
            elif status_known is True and status is not None:
                if not 200 <= status <= 299:
                    if outcome != "HTTP_ERROR":
                        errors.append(f"{path}.outcome must be HTTP_ERROR for non-2xx status")
                elif outcome not in {"RESULTS", "EMPTY_RESULT", "RESULT_UNKNOWN"}:
                    errors.append(
                        f"{path}.outcome must be RESULTS, EMPTY_RESULT or "
                        "RESULT_UNKNOWN for a normal response"
                    )
            elif status_known is False and outcome not in {
                "RESULTS", "STATUS_UNKNOWN", "RESULT_UNKNOWN"
            }:
                errors.append(
                    f"{path}.outcome must be RESULTS, STATUS_UNKNOWN or "
                    "RESULT_UNKNOWN when HTTP status is unknown"
                )
    elif obtained is False:
        if status_known is True:
            errors.append(f"{path}.http_status_known must be false without a response")
        if status is not None or length is not None:
            errors.append(f"{path}: no response must not carry status or length")
        if interception != "NONE":
            errors.append(f"{path}: no response must not carry an interception guess")
        if error_kind in {None, "NONE"}:
            errors.append(
                f"{path}.error_kind must describe the failure when no response was obtained"
            )
        if outcome != "NO_RESPONSE":
            errors.append(f"{path}.outcome must be NO_RESPONSE without a response")
    clean = {key: value.get(key) for key in _SEARCH_ATTEMPT_KEYS} if obtained is not None else None
    return outcome, clean


def _check_search_diagnostics(
    case: dict[str, Any], case_id: str, planned_entry: str, errors: list[str]
) -> dict[str, Any] | None:
    if planned_entry != "search":
        if "search_diagnostics" in case:
            errors.append(f"{case_id}: non-search sample must not carry search_diagnostics")
        return None
    raw = case.get("search_diagnostics")
    path = f"$.cases[{case_id}].search_diagnostics"
    if not isinstance(raw, dict):
        errors.append(f"{case_id}: search_diagnostics is required for search samples")
        return None
    for key in raw:
        if str(key) not in _SEARCH_DIAGNOSTIC_KEYS:
            errors.append(f"{path}.{key}: unexpected field")
    retry = raw.get("retry")
    if retry not in _SEARCH_RETRY_STATES:
        errors.append(f"{path}.retry is invalid")
        retry = None
    attempts_raw = raw.get("attempts")
    if not isinstance(attempts_raw, list):
        errors.append(f"{path}.attempts must be a list")
        return None
    if len(attempts_raw) > 2:
        errors.append(f"{path}.attempts must contain at most two attempts")
    outcomes: list[str | None] = []
    clean_attempts: list[dict[str, Any]] = []
    for index, attempt in enumerate(attempts_raw[:2]):
        outcome, clean = _check_search_attempt(
            attempt, index + 1, f"{path}.attempts[{index}]", errors
        )
        outcomes.append(outcome)
        if clean is not None:
            clean_attempts.append(clean)
    classification = case.get("classification")
    status = case.get("status")
    stage = case.get("stage")
    count = len(outcomes)
    if classification == "SEARCH_DIAGNOSTIC_MISSING":
        if status != "FAIL" or stage != "search":
            errors.append(f"{case_id}: SEARCH_DIAGNOSTIC_MISSING requires FAIL at search stage")
        if count != 0:
            errors.append(f"{case_id}: SEARCH_DIAGNOSTIC_MISSING must not carry recorded attempts")
        if retry != "NOT_ATTEMPTED":
            errors.append(f"{case_id}: missing search diagnostics must not claim a retry")
        return {"attempts": clean_attempts, "retry": retry} if retry is not None else None
    if classification == "SEARCH_DIAGNOSTIC_INCOMPLETE":
        if status != "FAIL" or stage != "search":
            errors.append(f"{case_id}: SEARCH_DIAGNOSTIC_INCOMPLETE requires FAIL at search stage")
        if count != 1 or outcomes[0] != "EMPTY_RESULT":
            errors.append(
                f"{case_id}: incomplete search diagnostics must preserve exactly the first "
                "EMPTY_RESULT attempt"
            )
        if retry != "DIFFERENT_KEYWORD":
            errors.append(
                f"{case_id}: incomplete search diagnostics require retry=DIFFERENT_KEYWORD"
            )
        return {"attempts": clean_attempts, "retry": retry} if retry is not None else None
    if count == 0:
        errors.append(f"{case_id}: search diagnostics are missing for this classification")
        return None
    if count == 2:
        if retry != "DIFFERENT_KEYWORD":
            errors.append(f"{case_id}: retry attempt requires retry=DIFFERENT_KEYWORD")
        if outcomes[0] != "EMPTY_RESULT":
            errors.append(f"{case_id}: retry is allowed only after a normal empty first response")
    else:
        if retry != "NOT_ATTEMPTED":
            errors.append(f"{case_id}: single attempt must have retry=NOT_ATTEMPTED")
        if outcomes[0] == "EMPTY_RESULT":
            errors.append(
                f"{case_id}: normal empty first response requires one retry with a different keyword"
            )
    final = outcomes[-1]
    if classification == "SEARCH_EMPTY_AFTER_RETRY":
        if status != "FAIL" or stage != "search":
            errors.append(f"{case_id}: SEARCH_EMPTY_AFTER_RETRY requires FAIL at search stage")
        if not (
            count == 2 and outcomes[0] == "EMPTY_RESULT" and outcomes[1] == "EMPTY_RESULT"
        ):
            errors.append(f"{case_id}: SEARCH_EMPTY_AFTER_RETRY requires two EMPTY_RESULT attempts")
    elif classification == "SEARCH_INTERCEPTED":
        if status != "FAIL" or stage != "search" or final != "INTERCEPTED":
            errors.append(
                f"{case_id}: SEARCH_INTERCEPTED requires INTERCEPTED diagnostic at search stage"
            )
    elif classification == "SEARCH_RATE_LIMITED":
        if status != "FAIL" or stage != "search" or final != "RATE_LIMITED":
            errors.append(
                f"{case_id}: SEARCH_RATE_LIMITED requires RATE_LIMITED diagnostic at search stage"
            )
    elif classification == "SEARCH_HTTP_ERROR":
        if status != "FAIL" or stage != "search" or final != "HTTP_ERROR":
            errors.append(
                f"{case_id}: SEARCH_HTTP_ERROR requires HTTP_ERROR diagnostic at search stage"
            )
    elif classification == "SEARCH_STATUS_UNKNOWN":
        if status != "FAIL" or stage != "search" or final != "STATUS_UNKNOWN":
            errors.append(
                f"{case_id}: SEARCH_STATUS_UNKNOWN requires STATUS_UNKNOWN diagnostic at search stage"
            )
    else:
        if final in {
            "EMPTY_RESULT", "INTERCEPTED", "RATE_LIMITED", "HTTP_ERROR", "STATUS_UNKNOWN"
        }:
            errors.append(f"{case_id}: search diagnostic outcome {final} does not match classification")
        if final == "RESULT_UNKNOWN" and classification in {"OK", "PATH_UNVERIFIED"}:
            errors.append(f"{case_id}: RESULT_UNKNOWN cannot be a successful classification")
    if final == "NO_RESPONSE" and classification in {
        "OK", "SEARCH_EMPTY", "SEARCH_EMPTY_AFTER_RETRY", "SEARCH_INTERCEPTED",
        "SEARCH_RATE_LIMITED", "SEARCH_HTTP_ERROR", "SEARCH_STATUS_UNKNOWN",
        "CONTENT_QUALITY_LOW", "PATH_UNVERIFIED",
    }:
        errors.append(f"{case_id}: NO_RESPONSE diagnostic is inconsistent with classification")
    if status == "PASS" and final != "RESULTS":
        errors.append(f"{case_id}: PASS requires final RESULTS diagnostic")
    return {"attempts": clean_attempts, "retry": retry} if retry is not None else None


def verify_samples(
    summary: dict[str, Any],
    plan: Any,
    upstream_commit: str,
    expected_samples: int | None = None,
    *,
    max_samples: int = MAX_SAMPLES,
    batch_id: str | None = None,
) -> dict[str, Any]:
    if (
        not isinstance(max_samples, int)
        or isinstance(max_samples, bool)
        or not 1 <= max_samples <= MAX_BATCH_SAMPLES
    ):
        return {
            "ok": False,
            "errors": [f"max_samples must be between 1 and {MAX_BATCH_SAMPLES}"],
            "phase": "external",
        }
    if batch_id is not None and (
        not isinstance(batch_id, str) or not BATCH_ID_RE.fullmatch(batch_id)
    ):
        return {
            "ok": False,
            "errors": ["batch_id is invalid"],
            "phase": "external",
        }
    allowed_top = _EXTERNAL_TOP_KEYS | ({"batch_id"} if batch_id is not None else set())
    errors = _base_summary_errors(
        summary, upstream_commit, phase="external", allowed_top=allowed_top
    )
    if batch_id is not None and isinstance(summary, dict):
        if summary.get("batch_id") != batch_id:
            errors.append("batch_id mismatch")
    try:
        plan_items = _extract_plan_samples(plan)
    except ValueError as exc:
        return {"ok": False, "errors": errors + [f"invalid plan: {exc}"], "phase": "external"}
    if not 1 <= len(plan_items) <= max_samples:
        errors.append(f"plan must select between 1 and {max_samples} samples")
    if expected_samples is not None and len(plan_items) != expected_samples:
        errors.append(
            f"plan sample count mismatch: expected {expected_samples}, got {len(plan_items)}"
        )
    expected_ids = [item["id"] for item in plan_items]
    if expected_ids != [f"sample_{index}" for index in range(1, len(plan_items) + 1)]:
        errors.append("plan sample ids must be sequential sample_1..sample_n")
    if not isinstance(summary, dict):
        return {"ok": False, "errors": errors, "phase": "external"}

    isolation = summary.get("isolation")
    _check_keys(isolation, _ISOLATION_KEYS, "$.isolation", errors)
    if isinstance(isolation, dict):
        for key in sorted(_ISOLATION_KEYS):
            if isolation.get(key) is not True:
                errors.append(f"isolation requires {key}=true")

    cases = summary.get("cases")
    if not isinstance(cases, list):
        return {"ok": False, "errors": errors + ["cases must be a list"], "phase": "external"}
    by_id: dict[str, dict[str, Any]] = {}
    for case in cases:
        if not isinstance(case, dict) or not isinstance(case.get("id"), str):
            errors.append("malformed sample case entry")
            continue
        case_id = case["id"]
        if case_id in by_id:
            errors.append(f"duplicate case id: {case_id}")
        by_id[case_id] = case
        if case.get("kind") != "sample":
            errors.append(f"{case_id}: external summary contains non-sample case")
        _check_keys(case, _SAMPLE_CASE_KEYS, f"$.cases[{case_id}]", errors)
    for case_id in by_id:
        if case_id not in expected_ids:
            errors.append(f"unexpected sample case id: {case_id}")

    sample_passed = 0
    sample_failed = 0
    unverified_ids: list[str] = []
    for item in plan_items:
        case_id = item["id"]
        case = by_id.get(case_id)
        if case is None:
            errors.append(f"missing sample case: {case_id}")
            continue
        planned_entry = case.get("planned_entry")
        planned_mode = case.get("planned_mode")
        entry = case.get("entry")
        mode = case.get("mode")
        verification = case.get("verification")
        path_verified = case.get("path_verified")
        if verification == "VERIFIED" and path_verified is True:
            verification_consistent = True
        elif verification == "UNVERIFIED" and path_verified is False:
            verification_consistent = False
        else:
            errors.append(f"{case_id}: inconsistent verification/path_verified fields")
            verification_consistent = False
        planned_binding = (
            planned_entry == item["entry"] and planned_mode == item["mode"]
        )
        if not planned_binding:
            errors.append(f"{case_id}: planned entry/mode does not match trusted plan")
        entry_valid = isinstance(entry, str) and entry in {
            item["entry"], "unverified",
        }
        if not entry_valid:
            errors.append(f"{case_id}: entry must equal the planned entry or unverified")
        mode_valid = isinstance(mode, str) and mode in _ACTUAL_MODES
        if not mode_valid:
            errors.append(f"{case_id}: mode must be a known mode or unverified")
        observed_modes = case.get("observed_modes")
        observed_valid = (
            isinstance(observed_modes, list)
            and all(isinstance(m, str) and m in MODES for m in observed_modes)
            and tuple(observed_modes) in _OBSERVED_MODE_SEQUENCES
        )
        if not observed_valid:
            errors.append(f"{case_id}: observed_modes must be a canonical unique list of known modes")
        mode_consistent = False
        if observed_valid:
            expected_mode = (
                "webview" if "webview" in observed_modes
                else "js" if "js" in observed_modes
                else "static" if "static" in observed_modes
                else "unverified"
            )
            if mode != expected_mode:
                errors.append(f"{case_id}: mode does not match observed_modes")
            else:
                mode_consistent = True
        actual_matches_plan = (
            entry_valid
            and mode_valid
            and entry == item["entry"]
            and mode == item["mode"]
        )
        effective_verified = (
            verification_consistent
            and planned_binding
            and actual_matches_plan
            and mode_consistent
            and observed_valid
            and bool(observed_modes)
        )
        if not effective_verified:
            unverified_ids.append(case_id)
        stage = case.get("stage")
        if not isinstance(stage, str) or stage not in _STAGES:
            errors.append(f"{case_id}: stage must be a known stage")
        quality = case.get("content_quality")
        quality_valid = True
        if quality is not None:
            quality_valid = _check_quality(quality, case_id, errors)
        chapter_count = case.get("chapter_count")
        if chapter_count is not None and (
            not isinstance(chapter_count, int)
            or isinstance(chapter_count, bool)
            or chapter_count < 0
        ):
            errors.append(f"{case_id}: chapter_count must be a non-negative integer")
        positions = case.get("chapter_positions")
        if positions is not None and positions != ["early", "mid", "late"]:
            errors.append(f"{case_id}: chapter_positions must be early/mid/late")
        duration = case.get("duration_ms")
        if duration is not None and (
            not isinstance(duration, int) or isinstance(duration, bool) or duration < 0
        ):
            errors.append(f"{case_id}: duration_ms must be a non-negative integer")
        _check_search_diagnostics(case, case_id, item["entry"], errors)
        status = case.get("status")
        classification = case.get("classification")
        if not _valid_sample_classification(classification):
            errors.append(f"{case_id}: invalid classification")
        elif status == "PASS":
            if classification != "OK":
                errors.append(f"{case_id}: PASS must be classification OK")
        elif status == "FAIL":
            if classification == "OK":
                errors.append(f"{case_id}: FAIL must not be classification OK")
        elif status == "UNVERIFIED":
            if classification != "PATH_UNVERIFIED":
                errors.append(f"{case_id}: UNVERIFIED must be classification PATH_UNVERIFIED")
        else:
            errors.append(f"{case_id}: unknown status")

        if status == "PASS":
            sample_passed += 1
            if not effective_verified:
                errors.append(f"{case_id}: PASS without verified plan binding")
            if stage != "content":
                errors.append(f"{case_id}: PASS requires content stage")
            if not quality_valid or quality is None:
                errors.append(f"{case_id}: PASS requires full content_quality")
            elif any(quality.get(pos) != "GOOD" for pos in ("early", "mid", "late")):
                errors.append(f"{case_id}: PASS requires GOOD content at early/mid/late")
            if positions != ["early", "mid", "late"]:
                errors.append(f"{case_id}: early/mid/late positions incomplete")
            if not isinstance(chapter_count, int) or isinstance(chapter_count, bool) or chapter_count < 3:
                errors.append(f"{case_id}: PASS requires at least three chapters")
            if not observed_valid or item["mode"] not in observed_modes:
                errors.append(f"{case_id}: PASS requires observed mode proof")
        elif status == "FAIL":
            sample_failed += 1
            if classification == "CONTENT_QUALITY_LOW" and (quality is None or not quality_valid):
                errors.append(f"{case_id}: content quality failure lacks valid quality record")
        elif status == "UNVERIFIED":
            if effective_verified:
                errors.append(f"{case_id}: UNVERIFIED result has a verified plan binding")

    sample_verified = len(plan_items) - len(unverified_ids)
    _check_summary_block(summary, {
        "sample_total": len(plan_items),
        "sample_passed": sample_passed,
        "sample_failed": sample_failed,
        "sample_verified": sample_verified,
        "sample_unverified": len(unverified_ids),
    }, errors)
    return {
        "ok": not errors,
        "errors": errors,
        "phase": "external",
        "upstream_commit": upstream_commit,
        "plan_selected": len(plan_items),
        "sample_total": len(by_id),
        "sample_passed": sample_passed,
        "sample_failed": sample_failed,
        "sample_verified": sample_verified,
        "sample_unverified": len(unverified_ids),
        "unverified_ids": sorted(unverified_ids),
        "classifications": dict(sorted(Counter(
            str(case.get("classification", "UNKNOWN"))
            for case in by_id.values()
        ).items())),
        "only_summary_checked": True,
    }


def _copy_device(summary: dict[str, Any]) -> dict[str, Any]:
    device = summary["device"]
    return {
        "sdk_int": device["sdk_int"],
        "webview_package": device["webview_package"],
        "webview_version": device["webview_version"],
    }


def _copy_generated_at(summary: dict[str, Any]) -> str:
    value = summary.get("generated_at")
    if not isinstance(value, str):
        raise ValueError("generated_at must be a string")
    return value


def sanitize_self(summary: dict[str, Any], upstream_commit: str) -> dict[str, Any]:
    """Return a freshly rebuilt self summary after the original gate passes."""
    result = verify_self(summary, upstream_commit)
    if not result["ok"]:
        raise ValueError("self summary failed verification: " + "; ".join(result["errors"]))
    cases_by_id = {case["id"]: case for case in summary["cases"]}
    cases: list[dict[str, Any]] = []
    for case_id, spec in SELF_CASES.items():
        case = cases_by_id[case_id]
        item: dict[str, Any] = {
            "id": case_id,
            "kind": spec["kind"],
            "engine": spec["engine"],
            "entry": spec["entry"],
            "status": "PASS",
            "classification": spec["classification"],
        }
        if spec["kind"] == "positive":
            item.update({
                "expected_chapter_count": spec["chapter_count"],
                "expected_marker_count": spec["marker_count"],
                "chapter_count": spec["chapter_count"],
                "chapter_positions": ["early", "mid", "late"],
                "content_markers_matched": spec["marker_count"],
            })
        else:
            item.update({
                "expected_classification": spec["classification"],
                "expected_stage": spec["stage"],
                "observed_stage": spec["stage"],
                "required_request_hits_matched": True,
            })
        duration = case.get("duration_ms")
        if isinstance(duration, int) and not isinstance(duration, bool) and duration >= 0:
            item["duration_ms"] = duration
        cases.append(item)
    positive = [case for case in cases if case["kind"] == "positive"]
    negative = [case for case in cases if case["kind"] == "negative"]
    return {
        "schema_version": 2,
        "phase": "self",
        "generated_at": _copy_generated_at(summary),
        "upstream_commit": upstream_commit,
        "device": _copy_device(summary),
        "summary": {
            "self_total": len(cases),
            "positive_passed": len(positive),
            "negative_passed": len(negative),
        },
        "observation_guard": {"executed": True, "passed": True},
        "only_summary_no_content": True,
        "cases": cases,
    }


def sanitize_samples(
    summary: dict[str, Any],
    plan: Any,
    upstream_commit: str,
    expected_samples: int | None = None,
    *,
    max_samples: int = MAX_SAMPLES,
    batch_id: str | None = None,
) -> dict[str, Any]:
    """Return a freshly rebuilt external summary only after its gate passes."""
    result = verify_samples(
        summary,
        plan,
        upstream_commit,
        expected_samples,
        max_samples=max_samples,
        batch_id=batch_id,
    )
    if not result["ok"]:
        raise ValueError("sample summary failed verification: " + "; ".join(result["errors"]))
    plan_items = _extract_plan_samples(plan)
    cases_by_id = {case["id"]: case for case in summary["cases"]}
    clean_cases: list[dict[str, Any]] = []
    for planned in plan_items:
        case = cases_by_id[planned["id"]]
        item: dict[str, Any] = {
            "id": planned["id"],
            "kind": "sample",
            "planned_entry": planned["entry"],
            "planned_mode": planned["mode"],
            "entry": case["entry"],
            "mode": case["mode"],
            "observed_modes": list(case["observed_modes"]),
            "verification": case["verification"],
            "path_verified": case["path_verified"],
            "status": case["status"],
            "classification": case["classification"],
            "stage": case["stage"],
        }
        chapter_count = case.get("chapter_count")
        if chapter_count is not None:
            item["chapter_count"] = chapter_count
        positions = case.get("chapter_positions")
        if positions is not None:
            item["chapter_positions"] = list(positions)
        quality = case.get("content_quality")
        if quality is not None:
            item["content_quality"] = {p: quality[p] for p in ("early", "mid", "late")}
        duration = case.get("duration_ms")
        if duration is not None:
            item["duration_ms"] = duration
        if planned["entry"] == "search":
            diagnostics = case["search_diagnostics"]
            item["search_diagnostics"] = {
                "attempts": [
                    {key: attempt.get(key) for key in _SEARCH_ATTEMPT_KEYS}
                    for attempt in diagnostics["attempts"]
                ],
                "retry": diagnostics["retry"],
            }
        clean_cases.append(item)
    sanitized = {
        "schema_version": 2,
        "phase": "external",
        "generated_at": _copy_generated_at(summary),
        "upstream_commit": upstream_commit,
        "device": _copy_device(summary),
        "isolation": {
            "external_mode": True,
            "system_proxy_direct": True,
            "host_canary_blocked": True,
            "network_policy_verified": True,
        },
        "summary": {
            "sample_total": len(clean_cases),
            "sample_passed": sum(1 for c in clean_cases if c["status"] == "PASS"),
            "sample_failed": sum(1 for c in clean_cases if c["status"] == "FAIL"),
            "sample_verified": sum(1 for c in clean_cases if c["path_verified"] is True),
            "sample_unverified": sum(1 for c in clean_cases if c["path_verified"] is False),
        },
        "only_summary_no_content": True,
        "cases": clean_cases,
    }
    if batch_id is not None:
        sanitized["batch_id"] = batch_id
    return sanitized


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json_atomic(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    select = sub.add_parser("select", help="select a controlled snapshot sample")
    select.add_argument("--snapshot", type=Path, required=True)
    select.add_argument("--count", type=int, required=True)
    select.add_argument("--seed", default="20261224")
    select.add_argument("--output", type=Path, required=True)
    select.add_argument("--strict", action="store_true",
                        help="fail unless exactly count samples were selected")
    verify_self_parser = sub.add_parser("verify-self", help="gate the self-test summary")
    verify_self_parser.add_argument("--summary", type=Path, required=True)
    verify_self_parser.add_argument("--upstream-commit", required=True)
    verify_self_parser.add_argument("--output", type=Path)
    verify_self_parser.add_argument(
        "--sanitized-summary",
        type=Path,
        help="write a freshly rebuilt whitelist-only summary only when the gate passes",
    )
    verify_samples_parser = sub.add_parser("verify-samples", help="gate the external sample summary")
    verify_samples_parser.add_argument("--summary", type=Path, required=True)
    verify_samples_parser.add_argument("--plan", type=Path, required=True)
    verify_samples_parser.add_argument("--upstream-commit", required=True)
    verify_samples_parser.add_argument("--expected-samples", type=int)
    verify_samples_parser.add_argument("--output", type=Path)
    verify_samples_parser.add_argument(
        "--sanitized-summary",
        type=Path,
        help="write a freshly rebuilt whitelist-only summary only when the gate passes",
    )
    args = parser.parse_args(argv)

    if args.command == "select":
        raw = args.snapshot.read_bytes()
        snapshot = json.loads(raw.decode("utf-8"))
        if not isinstance(snapshot, list):
            raise SystemExit("snapshot root must be an array")
        selected = select_samples(snapshot, args.count, args.seed)
        if args.strict and len(selected) != args.count:
            raise SystemExit(
                f"selected {len(selected)} samples, requested {args.count}; refusing plan"
            )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(selected, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        plan = plan_summary(selected, args.seed, hashlib.sha256(raw).hexdigest())
        print(json.dumps(plan, ensure_ascii=False))
        return 0

    summary = _load_json(args.summary)
    sanitized: dict[str, Any] | None = None
    if args.command == "verify-self":
        result = verify_self(summary, args.upstream_commit)
        if args.sanitized_summary and result["ok"]:
            try:
                sanitized = sanitize_self(summary, args.upstream_commit)
            except ValueError as exc:
                result = {**result, "ok": False, "errors": list(result["errors"]) + [str(exc)]}
    else:
        plan = _load_json(args.plan)
        result = verify_samples(
            summary, plan, args.upstream_commit, args.expected_samples
        )
        if args.sanitized_summary and result["ok"]:
            try:
                sanitized = sanitize_samples(
                    summary, plan, args.upstream_commit, args.expected_samples
                )
            except ValueError as exc:
                result = {**result, "ok": False, "errors": list(result["errors"]) + [str(exc)]}

    if args.sanitized_summary:
        if result["ok"] and sanitized is not None:
            _write_json_atomic(args.sanitized_summary, sanitized)
        else:
            args.sanitized_summary.unlink(missing_ok=True)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        _write_json_atomic(args.output, result)
    print(text)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
