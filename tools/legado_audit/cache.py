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
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

CACHE_SCHEMA_VERSION = 3
DEFAULT_CACHE_MAX_AGE_HOURS = 192.0
EXCLUSION_FLAG_KEY = "legacy_exclusion_flagged"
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
            netloc = parsed.netloc.rsplit("@", 1)[-1]
            return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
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


def redact_url(raw: Any) -> Any:
    """Public URL redactor shared by cache and public artifact metadata."""
    if not isinstance(raw, str):
        return raw
    return _strip_url(raw)


def redact_text_urls(text: Any) -> Any:
    if not isinstance(text, str):
        return text
    return _scrub_urls(text)


def sanitize_source_metadata(value: Any) -> Any:
    """Strip credentials/query/fragment from provenance metadata only.

    Rule-bearing fields such as bookSourceUrl/searchUrl/exploreUrl/evidence are
    intentionally preserved: actual subscription rules may legitimately use
    query templates and fragments and must not be rewritten here.
    """
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if key == "source_url" and isinstance(item, str):
                out[key] = _strip_url(item)
            elif key == "file" and isinstance(item, str):
                if "://" in item or item.startswith("//"):
                    out[key] = _strip_url(item)
                elif "?" in item or "#" in item:
                    out[key] = item.split("?", 1)[0].split("#", 1)[0]
                else:
                    out[key] = item
            else:
                out[key] = sanitize_source_metadata(item)
        return out
    if isinstance(value, list):
        return [sanitize_source_metadata(item) for item in value]
    return value


def sanitize_feed(value: Any) -> Any:
    """Sanitize one public-feed audit/report row without touching rule data."""
    if not isinstance(value, dict):
        return value
    out = dict(value)
    if isinstance(out.get("url"), str):
        out["url"] = _strip_url(out["url"])
    if isinstance(out.get("title"), str):
        out["title"] = _scrub_urls(out["title"])
    return out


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


def _evidence_was_excluded(evidence: Any) -> bool:
    """Evaluate the non-relaxable legacy exclusion verdict before URL redaction.

    publication.excluded() checks these exact evidence fields with flagged().
    Redaction removes query/fragment/options where a marker may live, so the
    verdict must be captured before sanitization and retained in the cache.
    """
    if not isinstance(evidence, dict):
        return False
    if evidence.get(EXCLUSION_FLAG_KEY) is True:
        return True
    try:
        from .publication import flagged
    except Exception:
        return False
    fields = [evidence.get("book_title"), evidence.get("book_url"),
              evidence.get("toc_url")]
    samples = evidence.get("samples")
    if isinstance(samples, list):
        for sample in samples:
            if isinstance(sample, dict):
                fields.extend([sample.get("chapter_name"), sample.get("final_url")])
    return any(flagged(value) for value in fields)


def sanitize_cached_result(result: Any) -> dict[str, Any]:
    """Keep only allowlisted, sanitized verification outcome and evidence.

    Raw rules/URL credentials/query strings are never retained.  A digest of
    each sample's original final URL preserves distinct-chapter checks without
    persisting the private query/token itself.  The pre-redaction exclusion
    verdict is persisted as a boolean so cold and cache-reused selection apply
    the exact same publication gate.
    """
    if not isinstance(result, dict):
        return {}
    out = {}
    for key in _RESULT_KEYS:
        if key in result:
            if key == "evidence" and isinstance(result[key], dict):
                was_excluded = _evidence_was_excluded(result[key])
                cleaned = _sanitize_nested(result[key])
                if was_excluded:
                    cleaned[EXCLUSION_FLAG_KEY] = True
                else:
                    cleaned.pop(EXCLUSION_FLAG_KEY, None)
                out[key] = cleaned
            else:
                out[key] = _sanitize_nested(result[key])
    for key in ("source_url", "source_file"):
        if isinstance(out.get(key), str):
            out[key] = _strip_url(out[key])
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


ARTIFACT_SAFETY_FILES = (
    "dist/legado-free-text-sources.json",
    "dist/legado-free-text-sources.meta.json",
    "SITES.md",
    "reports/verified_sources.json",
    "reports/verification_report.md",
    "reports/export_validation.json",
    "reports/public_feeds.json",
    "dist/refresh-20261220/legado-free-text-sources.json",
    "dist/refresh-20261220/README.md",
    "reports/legado-full-report.json",
    "reports/legado-full-report.md",
    "automation-output/web-candidates.json",
    "automation-output/candidate-source/meta.json",
)
_STRICT_REPORT_FILES = frozenset({
    "SITES.md",
    "reports/verified_sources.json",
    "reports/verification_report.md",
    "reports/export_validation.json",
    "reports/public_feeds.json",
    "dist/refresh-20261220/README.md",
    "reports/legado-full-report.json",
    "reports/legado-full-report.md",
    "automation-output/web-candidates.json",
})
_RULE_EXPORT_FILES = frozenset({
    "dist/legado-free-text-sources.json",
    "dist/refresh-20261220/legado-free-text-sources.json",
})
_METADATA_FILES = frozenset({
    "dist/legado-free-text-sources.meta.json",
    "automation-output/candidate-source/meta.json",
})
_URL_SCAN_RE = re.compile(r"https?://[^\s\"'<>]+", re.I)


def _url_token(raw: str) -> str:
    return raw.rstrip(".,;:)]}`。；，")


def _strict_url_issues(raw: str) -> list[str]:
    token = _url_token(raw)
    issues: list[str] = []
    try:
        parsed = urlsplit(token)
    except ValueError:
        return ["malformed"]
    if (parsed.username is not None or parsed.password is not None
            or "@" in parsed.netloc):
        issues.append("credentials")
    if parsed.query or "?" in token.split("#", 1)[0]:
        issues.append("query")
    if parsed.fragment or "#" in token:
        issues.append("fragment")
    if ",{" in token:
        issues.append("options")
    return issues


def _url_has_credentials(raw: str) -> bool:
    token = _url_token(raw)
    try:
        parsed = urlsplit(token)
    except ValueError:
        return "@" in token.split("/", 3)[-1]
    return (parsed.username is not None or parsed.password is not None
            or "@" in parsed.netloc)


def _iter_strings(value: Any, path: str = "$"):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _iter_strings(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _iter_strings(item, f"{path}[{index}]")
    elif isinstance(value, str):
        yield path, value


def _meta_safety_errors(name: str, doc: Any) -> list[str]:
    errors: list[str] = []

    def walk(value: Any, path: str) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                sub = f"{path}.{key}"
                if key == "source_url" and isinstance(item, str):
                    issues = _strict_url_issues(item)
                    if issues:
                        errors.append(
                            f"{name}: {sub} contains URL {','.join(issues)}"
                        )
                elif key == "file" and isinstance(item, str):
                    issues: list[str] = []
                    if "?" in item:
                        issues.append("query")
                    if "#" in item:
                        issues.append("fragment")
                    if "://" in item or item.startswith("//"):
                        for issue in _strict_url_issues(item):
                            if issue not in issues:
                                issues.append(issue)
                    if issues:
                        errors.append(
                            f"{name}: {sub} contains URL {','.join(issues)}"
                        )
                if isinstance(item, (dict, list)):
                    walk(item, sub)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                walk(item, f"{path}[{index}]")

    walk(doc, "$")
    for path, text in _iter_strings(doc):
        for url in _URL_SCAN_RE.findall(text):
            if _url_has_credentials(url):
                errors.append(f"{name}: {path} contains URL credentials")
    return errors


def artifact_safety_errors(base_dir: Any,
                           relpaths: tuple[str, ...] | list[str] | None = None) -> list[str]:
    """Check publish/workflow artifacts for leaked dynamic URL material.

    Messages intentionally omit the offending URL/value so validation reports
    cannot themselves leak credentials.  Actual subscription rule exports are
    allowed to keep legitimate query templates/fragments; only embedded URL
    credentials are rejected there.  Provenance metadata and reports must not
    retain credentials, query strings or fragments.
    """
    base = Path(base_dir)
    paths = tuple(relpaths) if relpaths is not None else ARTIFACT_SAFETY_FILES
    errors: list[str] = []
    for rel in paths:
        name = str(rel).replace("\\", "/")
        path = base / name
        if not path.is_file():
            continue
        try:
            text = path.read_text("utf-8")
        except (OSError, UnicodeError):
            continue
        if name in _METADATA_FILES:
            try:
                doc = json.loads(text)
            except (ValueError, TypeError):
                continue
            errors.extend(_meta_safety_errors(name, doc))
        elif name in _RULE_EXPORT_FILES:
            try:
                doc = json.loads(text)
            except (ValueError, TypeError):
                continue
            for str_path, value in _iter_strings(doc):
                for url in _URL_SCAN_RE.findall(value):
                    if _url_has_credentials(url):
                        errors.append(f"{name}: {str_path} contains URL credentials")
        elif name in _STRICT_REPORT_FILES:
            for url in _URL_SCAN_RE.findall(text):
                issues = _strict_url_issues(url)
                if issues:
                    errors.append(f"{name}: contains URL {','.join(issues)}")
    return list(dict.fromkeys(errors))
