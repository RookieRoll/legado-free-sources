"""Sanitized, expiring cache entries shared by weekly pre-screen channels.

A cached verification result is reusable only when the rule-bearing source
summary, verifier configuration summary and age all match.  Raw page bodies,
private payloads and source credentials are never part of cached results.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

CACHE_SCHEMA_VERSION = 2
DEFAULT_CACHE_MAX_AGE_HOURS = 192.0
_COSMETIC_SOURCE_KEYS = {
    "enabled", "enabledExplore", "enabledCookieJar", "customOrder", "weight",
    "lastUpdateTime", "respondTime", "bookSourceComment", "bookSourceGroup",
    "bookSourceName",
}
_RESULT_KEYS = {
    "candidate_id", "name", "source_repo", "source_file",
    "source_license", "started_at", "elapsed_sec", "status",
    "category", "reason_code", "reason", "access_path", "steps", "evidence",
    "http_stats", "source_sha256", "rule_sha256", "_verify_config_sha256",
    "verified_at_epoch", "cache_reused", "site_key",
}
_FORBIDDEN_PAYLOAD_KEYS = {
    "text", "body", "raw_body", "html", "raw_html", "snippet", "content",
    "chapter_text", "response_body", "response_text", "header", "headers",
    "request_headers", "response_headers", "cookie", "cookies",
    "authorization", "loginurl", "set-cookie", "token", "access_token",
    "refresh_token", "api_key", "apikey", "secret", "password", "passwd",
    "credential", "credentials", "session", "sessionid", "session_id",
}
_SENSITIVE_KEY_RE = re.compile(
    r"(?:^|[_-])(?:token|auth|cookie|password|passwd|secret|session|"
    r"credential|credentials|authorization|loginurl)(?:$|[_-])",
    re.I,
)
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.I)
_TRANSIENT_FAILURE_REASON_CODES = {
    "host_deferred", "network", "timeout", "http_429",
    "http_500", "http_502", "http_503", "http_504",
}


def json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def json_digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def source_digest(source: Any) -> str:
    try:
        return json_digest(source)
    except Exception:
        return ""


def rule_digest(source: Any) -> str:
    """Digest only rule-bearing fields; cosmetic metadata changes keep cache."""
    try:
        if not isinstance(source, dict):
            return ""
        core = {k: v for k, v in source.items() if k not in _COSMETIC_SOURCE_KEYS}
        return json_digest(core)
    except Exception:
        return ""


def _is_sensitive_key(key: str) -> bool:
    low = key.lower()
    return low in _FORBIDDEN_PAYLOAD_KEYS or bool(_SENSITIVE_KEY_RE.search(low))


def _strip_url(raw: str) -> str:
    """Drop URL credentials, query strings, fragments and rule option blobs."""
    candidate = raw
    if ",{" in candidate:
        candidate = candidate.split(",{", 1)[0]
    try:
        parsed = urlsplit(candidate)
        host = parsed.hostname
        if not parsed.scheme or not host:
            return candidate
        try:
            port = parsed.port
        except ValueError:
            port = None
        netloc = f"[{host}]" if ":" in host and not host.startswith("[") else host
        if port is not None:
            netloc += f":{port}"
        return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
    except (TypeError, ValueError):
        return candidate


def _scrub_urls(text: str) -> str:
    return _URL_RE.sub(lambda match: _strip_url(match.group(0)), text)


def _sanitize_nested(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        original_final_url = value.get("final_url")
        existing_final_hash = value.get("final_url_sha256")
        for key, item in value.items():
            if _is_sensitive_key(str(key)):
                continue
            out[key] = _sanitize_nested(item)
        if isinstance(original_final_url, str):
            if isinstance(existing_final_hash, str) and existing_final_hash:
                out["final_url_sha256"] = existing_final_hash
            else:
                out["final_url_sha256"] = hashlib.sha256(
                    original_final_url.encode("utf-8")
                ).hexdigest()
        return out
    if isinstance(value, list):
        return [_sanitize_nested(item) for item in value]
    if isinstance(value, str):
        return _scrub_urls(value)
    return value


def sanitize_cached_result(result: Any) -> dict[str, Any]:
    """Keep only allowlisted, sanitized verification outcome and evidence.

    Raw rules/URL credentials/query strings are never retained.  A digest of
    each sample's original final URL preserves distinct-chapter checks without
    persisting the private query/token itself.
    """
    if not isinstance(result, dict):
        return {}
    out = {}
    for key in _RESULT_KEYS:
        if key in result:
            out[key] = _sanitize_nested(result[key])
    return out


def is_transient_failure(result: Any) -> bool:
    """Network-layer failures and deferred probes must be retried, never reused."""
    if not isinstance(result, dict) or result.get("status") != "failed":
        return False
    if result.get("category") == "network":
        return True
    return str(result.get("reason_code") or "").lower() in _TRANSIENT_FAILURE_REASON_CODES


def cache_entry_fresh(entry: Any, *, rule_sha256: str, config_sha256: str,
                      max_age_seconds: float | None,
                      now_epoch: float | None = None) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get("status") not in ("passed", "failed", "unsupported"):
        return False
    if is_transient_failure(entry):
        return False
    if entry.get("_verify_config_sha256") != config_sha256:
        return False
    if not rule_sha256 or entry.get("rule_sha256") != rule_sha256:
        return False
    verified_at = entry.get("verified_at_epoch")
    if isinstance(verified_at, bool) or not isinstance(verified_at, (int, float)):
        return False
    if not math.isfinite(verified_at):
        return False
    now = time.time() if now_epoch is None else float(now_epoch)
    if verified_at > now + 300.0:
        return False
    if max_age_seconds is not None and now - float(verified_at) > float(max_age_seconds):
        return False
    return True
