#!/usr/bin/env python3
"""Discover public anonymous Legado source repositories/files and build upstream manifest."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import ssl
import sys
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from legado_audit.cache import json_digest
from legado_audit.upstream import RAW_UPSTREAM_FILES, file_mtime_iso
from legado_audit.verifier import HostCircuitBreaker, HostRateLimiter

UA = "legado-free-sources-audit/1.0"
SEARCH_QUERIES = [
    "legado 书源",
    "legado book source",
    "legado booksource",
    "legado sources",
    "legado-sources",
    "legado.sources",
    "阅读 书源",
    "legado 源",
    "legado book-source",
    "legado json 书源",
    "shuyuan legado",
    "legado3 书源",
    "topic:legado",
    "topic:legado-book-source",
    "阅读3.0 书源",
    "repo:shidahuilang/shuyuan",
]
STARTING_REPOS = {
    "luanmuc/legado-book-sources",
    "speauty/legado.sources",
    "Orokapei/BookSource",
    "suwa-ko/legado-sources",
    "entr0pia/MyLegadoSource",
    "aoaostar/legado",
    "shidahuilang/shuyuan",
}
RELEVANT_RE = re.compile(r"legado|阅读|書源|书源|源|shuyuan|booksource|book-source|book_source|novel|小说", re.I)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ssl_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


# Per-thread scan runtime.  discover() creates one runtime and executes each
# repository scan in a worker with its own private extracted map; network
# requests share one per-host limiter/circuit breaker and the main thread is
# the only writer of tree/extracted/scan caches.
_SCAN_LOCAL = threading.local()
HOST_MIN_INTERVAL = 0.2
HOST_FAILURE_THRESHOLD = 3
HOST_FAILURE_COOLDOWN = 60.0


def _current_runtime() -> dict | None:
    return getattr(_SCAN_LOCAL, "runtime", None)


def _request_with_runtime(url: str, method: str = "GET", timeout: float = 20.0,
                          max_bytes: int = 25_000_000, headers: dict | None = None,
                          retries: int = 1) -> dict:
    """Call http_request with the shared host guard when inside discover()."""
    runtime = _current_runtime()
    if runtime is None:
        return http_request(url, method=method, timeout=timeout,
                            max_bytes=max_bytes, headers=headers, retries=retries)
    return http_request(
        url, method=method, timeout=timeout, max_bytes=max_bytes,
        headers=headers, retries=retries,
        limiter=runtime.get("limiter"), breaker=runtime.get("breaker"),
    )


def http_request(url: str, method: str = "GET", timeout: float = 20.0,
                 max_bytes: int = 25_000_000, headers: dict | None = None,
                 retries: int = 1, limiter=None, breaker=None) -> dict:
    """Small bounded anonymous HTTP helper; never sends credentials.

    Optional shared HostRateLimiter/HostCircuitBreaker instances serialise and
    defer requests per host across concurrent repository/feed workers.
    """
    hdrs = {"User-Agent": UA, "Accept": "*/*"}
    hdrs.update(headers or {})
    started = time.monotonic()
    last = None
    if breaker is not None and not breaker.allow(url):
        return {"ok": False, "status": None, "url": url, "final_url": url,
                "body": b"", "bytes": 0, "truncated": False,
                "elapsed": 0.0, "headers": {}, "attempts": 0,
                "error": "host temporarily deferred after consecutive network failures",
                "error_type": "host_deferred"}
    for attempt in range(retries + 1):
        lock = limiter.acquire(url) if limiter is not None else None
        req = urllib.request.Request(url, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ssl_context()) as resp:
                chunks = []
                total = 0
                truncated = False
                while True:
                    b = resp.read(65536)
                    if not b:
                        break
                    total += len(b)
                    if total > max_bytes:
                        chunks.append(b[: max(0, max_bytes - (total - len(b)))])
                        truncated = True
                        break
                    chunks.append(b)
                body = b"".join(chunks)
                if breaker is not None:
                    breaker.record_success(url)
                return {
                    "ok": True, "status": resp.status, "url": url,
                    "final_url": resp.geturl(), "body": body,
                    "bytes": len(body), "truncated": truncated,
                    "elapsed": round(time.monotonic() - started, 3),
                    "headers": {k.lower(): v for k, v in resp.headers.items()},
                    "attempts": attempt + 1, "error": "",
                }
        except urllib.error.HTTPError as e:
            body = b""
            try:
                body = e.read(4096)
            except Exception:
                pass
            last = {
                "ok": False, "status": e.code, "url": url, "final_url": url,
                "body": body, "bytes": len(body), "truncated": False,
                "elapsed": round(time.monotonic() - started, 3), "headers": {},
                "attempts": attempt + 1, "error": f"HTTP {e.code}",
            }
            if breaker is not None:
                if e.code in (429, 500, 502, 503, 504):
                    breaker.record_failure(url)
                else:
                    breaker.record_success(url)
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                wait = 2.0
                try:
                    wait = min(10.0, max(1.0, float(e.headers.get("Retry-After", 2))))
                except Exception:
                    pass
                time.sleep(wait)
                continue
            return last
        except Exception as e:
            last = {
                "ok": False, "status": None, "url": url, "final_url": url,
                "body": b"", "bytes": 0, "truncated": False,
                "elapsed": round(time.monotonic() - started, 3), "headers": {},
                "attempts": attempt + 1, "error": repr(e)[:300],
            }
            if breaker is not None:
                breaker.record_failure(url)
            if attempt < retries:
                time.sleep(1.0)
                continue
            return last
        finally:
            if lock is not None:
                lock.release()
    return last


def github_search(search_cache_path: Path, queries: list[str], refresh: bool = False,
                  sleep_sec: float = 7.0, max_bytes: int = 25_000_000) -> dict:
    cache = {}
    if search_cache_path.exists() and not refresh:
        try:
            cache = json.loads(search_cache_path.read_text(encoding="utf-8"))
        except Exception:
            cache = {}
    queries_out = cache.get("queries") if isinstance(cache.get("queries"), dict) else {}
    # Old format compatibility: list of query records
    if isinstance(cache.get("queries"), list):
        for rec in cache["queries"]:
            if isinstance(rec, dict) and rec.get("q"):
                queries_out[rec["q"]] = rec
    mode = cache.get("mode") or "repositories"
    if refresh:
        mode = "repositories"
    cache = {"mode": mode, "started_at": cache.get("started_at") or utc_now(),
             "updated_at": utc_now(), "queries": queries_out}
    live_calls = 0
    for q in queries:
        if q in queries_out and not refresh:
            continue
        if live_calls > 0:
            time.sleep(sleep_sec)
        url = ("https://api.github.com/search/repositories?q=" + urllib.parse.quote(q)
               + "&per_page=100&sort=stars&order=desc")
        r = http_request(url, timeout=25, max_bytes=max_bytes,
                         headers={"Accept": "application/vnd.github+json"}, retries=1)
        rec = {
            "q": q, "url": url, "time": utc_now(), "status": r.get("status"),
            "elapsed": r.get("elapsed"), "ok": r.get("ok"), "error": r.get("error", ""),
        }
        if r.get("ok") and r.get("body"):
            try:
                d = json.loads(r["body"].decode("utf-8"))
                items = d.get("items", []) or []
                rec.update({
                    "total_count": d.get("total_count"), "returned": len(items),
                    "items": [{
                        "full_name": it.get("full_name"),
                        "html_url": it.get("html_url"),
                        "description": it.get("description"),
                        "default_branch": it.get("default_branch"),
                        "size": it.get("size"),
                        "stargazers_count": it.get("stargazers_count"),
                        "forks_count": it.get("forks_count"),
                        "topics": it.get("topics") or [],
                        "license": (it.get("license") or {}).get("spdx_id"),
                        "license_name": (it.get("license") or {}).get("name"),
                        "pushed_at": it.get("pushed_at"),
                        "updated_at": it.get("updated_at"),
                        "archived": it.get("archived"),
                    } for it in items],
                })
            except Exception as e:
                rec["ok"] = False
                rec["error"] = f"json parse error: {e}"
        queries_out[q] = rec
        live_calls += 1
        cache["updated_at"] = utc_now()
        search_cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = search_cache_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, search_cache_path)
        print("search", q, rec.get("status"), rec.get("returned"), rec.get("error"), flush=True)
        if rec.get("status") == 403 and "rate limit" in str(rec.get("body", "")).lower():
            time.sleep(62)
    return cache


def _decode_json_text(raw: bytes) -> str:
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig")


def _strip_json_lenient(text: str) -> str:
    # Remove // and /* */ comments plus trailing commas outside strings for tsconfig/JSON5-style files.
    out = []
    i = 0
    n = len(text)
    in_str = False
    esc = False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in "\r\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(c)
        i += 1
    s = "".join(out)
    out = []
    i = 0
    n = len(s)
    in_str = False
    esc = False
    while i < n:
        c = s[i]
        if in_str:
            out.append(c)
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
            continue
        if c == ",":
            j = i + 1
            while j < n and s[j] in " \t\r\n":
                j += 1
            if j < n and s[j] in "}]":
                i += 1
                continue
        out.append(c)
        i += 1
    return "".join(out)


def _single_to_double_quotes(text: str) -> str:
    out = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == '"':
            out.append(c)
            i += 1
            while i < n:
                ch = text[i]
                out.append(ch)
                i += 1
                if ch == "\\" and i < n:
                    out.append(text[i])
                    i += 1
                    continue
                if ch == '"':
                    break
            continue
        if c == "'":
            out.append('"')
            i += 1
            while i < n:
                ch = text[i]
                if ch == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    out.append("'" if nxt == "'" else "\\" + nxt)
                    i += 2
                    continue
                if ch == "'":
                    out.append('"')
                    i += 1
                    break
                if ch == '"':
                    out.append('\\"')
                    i += 1
                    continue
                if ch == "\n":
                    out.append("\\n")
                    i += 1
                    continue
                if ch == "\r":
                    out.append("\\r")
                    i += 1
                    continue
                out.append(ch)
                i += 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _parse_json_bytes(raw: bytes, path: str = ""):
    if path.lower().endswith(".base16.json"):
        try:
            raw = bytes.fromhex(raw.decode("ascii").strip())
        except Exception:
            pass
    text = _decode_json_text(raw)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        cleaned = _strip_json_lenient(text)
        if cleaned != text:
            try:
                return json.loads(cleaned)
            except json.JSONDecodeError:
                pass
        quoted = _single_to_double_quotes(cleaned)
        if quoted != cleaned:
            return json.loads(quoted)
        if cleaned != text:
            return json.loads(cleaned)
        raise


def _extract_sources_from_json(obj) -> list[dict]:
    out = []

    def is_source(x):
        return isinstance(x, dict) and isinstance(x.get("bookSourceUrl"), str) and bool(x.get("bookSourceUrl").strip())

    def walk(x, depth=0):
        if depth > 5 or len(out) > MAX_EXTRACT_PER_FILE:
            return
        if isinstance(x, list):
            for it in x:
                if is_source(it):
                    out.append(it)
                elif isinstance(it, (list, dict)):
                    # inspect nested containers but avoid deep config explosion
                    walk(it, depth + 1)
        elif isinstance(x, dict):
            if is_source(x):
                out.append(x)
                return
            for k, v in x.items():
                if isinstance(v, (list, dict)):
                    walk(v, depth + 1)

    if is_source(obj):
        return [obj]
    if isinstance(obj, list):
        # Common array of book sources: keep direct items only unless nested wrappers
        direct = [it for it in obj if is_source(it)]
        if direct and len(direct) >= max(1, len(obj) // 2):
            return direct
        walk(obj)
        return out
    if isinstance(obj, dict):
        for key in ("bookSources", "sources", "bookSourceList", "data", "books"):
            if key in obj:
                v = obj[key]
                if isinstance(v, list):
                    direct = [it for it in v if is_source(it)]
                    if direct:
                        return direct
    walk(obj)
    return out


def fetch_repo_tarball(repo_meta: dict, max_archive_bytes: int = 60_000_000,
                       max_json_size: int = 64_000_000,
                       max_sources_per_repo: int = 100_000) -> dict:
    repo = repo_meta["full_name"]
    branch = repo_meta.get("default_branch") or "main"
    url = f"https://codeload.github.com/{repo}/tar.gz/refs/heads/{urllib.parse.quote(branch, safe='')}"
    t0 = time.monotonic()
    r = _request_with_runtime(url, timeout=30, max_bytes=max_archive_bytes, retries=1)
    if not r.get("ok"):
        return {"ok": False, "repo": repo, "url": url, "error": r.get("error"),
                "http_status": r.get("status"), "retrieved_at": utc_now()}
    if r.get("truncated"):
        return {"ok": False, "repo": repo, "url": url, "error": "archive_too_large_truncated",
                "http_status": r.get("status"), "retrieved_at": utc_now()}
    try:
        tf = tarfile.open(fileobj=io.BytesIO(r["body"]), mode="r:gz")
    except Exception as e:
        return {"ok": False, "repo": repo, "url": url, "error": f"tar error: {e}",
                "http_status": r.get("status"), "retrieved_at": utc_now()}
    files = []
    sources_total = 0
    scanned = 0
    skipped = []
    with tf:
        for member in tf:
            if not member.isfile():
                continue
            name = member.name
            parts = name.split("/", 1)
            rel = parts[1] if len(parts) > 1 else name
            if any(seg in (".git", "node_modules", "vendor", "dist", "build") for seg in rel.split("/")):
                continue
            low = rel.lower()
            if not low.endswith(".json"):
                continue
            scanned += 1
            if scanned > MAX_TARBALL_SCAN_FILES:
                skipped.append({"path": rel, "reason": "scan_file_limit"})
                break
            if member.size > max_json_size:
                skipped.append({"path": rel, "size": member.size, "reason": "json_too_large"})
                continue
            try:
                f = tf.extractfile(member)
                raw = f.read(max_json_size + 1) if f else b""
                if len(raw) > max_json_size:
                    skipped.append({"path": rel, "reason": "json_too_large"})
                    continue
                if not raw.strip():
                    skipped.append({"path": rel, "reason": "empty_json_file"})
                    continue
                obj = _parse_json_bytes(raw, rel)
            except Exception as e:
                stripped = raw.strip()
                if stripped[:1] not in (b"{", b"["):
                    skipped.append({"path": rel, "reason": "non_source_non_json"})
                else:
                    skipped.append({"path": rel, "reason": "json_parse_error", "error": str(e)[:120]})
                continue
            items = _extract_sources_from_json(obj)
            if not items:
                continue
            if sources_total + len(items) > max_sources_per_repo:
                keep = max(0, max_sources_per_repo - sources_total)
                skipped.append({"path": rel, "reason": "source_limit_reached",
                                "dropped": len(items) - keep, "size": len(raw)})
                items = items[:keep]
            if not items:
                break
            sources_total += len(items)
            files.append({
                "path": rel,
                "count": len(items),
                "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "source_url": f"https://raw.githubusercontent.com/{repo}/{branch}/{urllib.parse.quote(rel)}",
                "sources": items,
            })
            if sources_total >= max_sources_per_repo:
                skipped.append({"reason": "source_limit_reached"})
                break
    return {
        "ok": True, "repo": repo, "url": url, "branch": branch,
        "archive_bytes": r.get("bytes"), "retrieved_at": utc_now(),
        "elapsed": round(time.monotonic() - t0, 3), "scanned_json": scanned,
        "files": files, "sources_total": sources_total, "skipped": skipped,
        "license": repo_meta.get("license"),
    }


def write_extracted_cache(disc_dir: Path, extracted_files: list, refresh: bool = False):
    extracted_path = disc_dir / "extracted_sources.json"
    old_files = []
    if extracted_path.exists() and not refresh:
        try:
            old = json.loads(extracted_path.read_text(encoding="utf-8"))
            old_files = old.get("files") or []
        except Exception:
            old_files = []
    new_keys = {(f.get("repo"), f.get("file")) for f in extracted_files}
    merged = [f for f in old_files if (f.get("repo"), f.get("file")) not in new_keys] + list(extracted_files)
    if merged:
        tmp = extracted_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"generated_at": utc_now(), "files": merged},
                                  ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, extracted_path)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_starting_entries(base_dir: Path) -> tuple[list[dict], list[dict]]:
    entries = []
    repos = {}
    # Raw source cache files used by the build pipeline.
    for spec in RAW_UPSTREAM_FILES:
        p = base_dir / spec["cache"]
        if not p.exists():
            entries.append({
                "repo": spec["repo"], "file": spec["file"], "url": spec["url"],
                "retrieved_at": utc_now(), "status": "missing_cache",
                "cache_path": spec["cache"], "kind": spec["kind"],
                "candidate_count": 0, "license_note": spec.get("license"), "error": "cached file missing",
            })
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            count = len(data) if isinstance(data, list) else 0
            status = "success"
            error = ""
        except Exception as e:
            count = 0; status = "parse_error"; error = str(e)
        entries.append({
            "repo": spec["repo"], "file": spec["file"], "url": spec["url"],
            "retrieved_at": file_mtime_iso(str(p)), "status": status,
            "kind": spec["kind"], "candidate_count": count,
            "bytes": p.stat().st_size, "sha256": sha256_file(p),
            "cache_path": spec["cache"], "license_note": spec.get("license"),
            "method": "public anonymous HTTP GET (cached)", "error": error,
        })
        repos.setdefault(spec["repo"], {"repo": spec["repo"], "role": "starting",
                                        "license": spec.get("license"), "files_ok": 0, "candidates": 0})
        if status == "success":
            repos[spec["repo"]]["files_ok"] += 1
            repos[spec["repo"]]["candidates"] += count

    # Extra cached starting-point artifacts fetched during probe phase.
    extra = [
        ("luanmuc/legado-book-sources", "clean_rules.json",
         "https://raw.githubusercontent.com/luanmuc/legado-book-sources/main/clean_rules.json",
         "cache/probe/luanmuc_clean.bin", "non_source_metadata",
         "1176 cleaner rules, not book sources; excluded from candidates"),
        ("Orokapei/BookSource", "repository.json",
         "https://raw.githubusercontent.com/Orokapei/BookSource/main/repository.json",
         "cache/probe/orokapei_repo.bin", "metadata",
         "list of 2 strings; not book source objects"),
        ("speauty/legado.sources", "README.md",
         "https://raw.githubusercontent.com/speauty/legado.sources/main/README.md",
         "cache/discovery/speauty_readme.bin", "doc", ""),
        ("speauty/legado.sources", "subscriptions/README.md",
         "https://raw.githubusercontent.com/speauty/legado.sources/main/subscriptions/README.md",
         "cache/discovery/speauty_subs_readme.bin", "doc", ""),
        ("luanmuc/legado-book-sources", "README.md",
         "https://raw.githubusercontent.com/luanmuc/legado-book-sources/main/README.md",
         "cache/discovery/luanmuc_readme.bin", "doc", ""),
        ("aoaostar/legado", "README.md",
         "https://raw.githubusercontent.com/aoaostar/legado/release/README.md",
         "cache/probe/aoaostar_readme.bin", "doc",
         "AGPL-3.0 badge noted in README"),
        ("aoaostar/legado", "index.html",
         "https://raw.githubusercontent.com/aoaostar/legado/release/index.html",
         "cache/probe/aoaostar_index.bin", "doc", ""),
        ("speauty/legado.sources", "tree/sources",
         "https://raw.githubusercontent.com/speauty/legado.sources/main/README.md",
         "cache/probe/speauty_tree.bin", "directory_probe", ""),
        ("speauty/legado.sources", "tree/subscriptions",
         "https://raw.githubusercontent.com/speauty/legado.sources/main/README.md",
         "cache/probe/speauty_subtree.bin", "directory_probe", ""),
    ]
    for repo, fname, url, rel, kind, note in extra:
        p = base_dir / rel
        if not p.exists():
            continue
        count = 0
        if kind == "non_source_metadata":
            try:
                count = len(json.loads(p.read_text(encoding="utf-8")))
            except Exception:
                count = 0
        entries.append({
            "repo": repo, "file": fname, "url": url,
            "retrieved_at": file_mtime_iso(str(p)), "status": "success",
            "kind": kind, "candidate_count": count if kind in ("non_source_metadata", "metadata") else 0,
            "bytes": p.stat().st_size, "sha256": sha256_file(p),
            "cache_path": rel, "note": note, "method": "public anonymous HTTP GET (cached)",
        })
        repos.setdefault(repo, {"repo": repo, "role": "starting",
                                "license": None, "files_ok": 0, "candidates": 0})
        if repo == "luanmuc/legado-book-sources" and repos[repo].get("license") is None:
            repos[repo]["license"] = "MIT (repository README)"
    # Cached failed start point evidence for shidahuilang/shuyuan.
    shida_page = base_dir / "cache" / "probe" / "shida_page.bin"
    if shida_page.exists():
        entries.append({
            "repo": "shidahuilang/shuyuan", "file": "HTML repository page",
            "url": "https://github.com/shidahuilang/shuyuan",
            "retrieved_at": file_mtime_iso(str(shida_page)),
            "status": "failed", "http_status": 200, "kind": "repository_probe",
            "candidate_count": 0, "bytes": shida_page.stat().st_size,
            "sha256": sha256_file(shida_page),
            "cache_path": "cache/probe/shida_page.bin",
            "error": "HTML page contained only generic GitHub shell (title 'GitHub Where software is built', no repo tree/file entries)",
            "note": "raw README on main/master returned HTTP 404 and codeload main/master returned HTTP 404 during probe",
        })
        repos.setdefault("shidahuilang/shuyuan", {
            "repo": "shidahuilang/shuyuan", "role": "starting", "status": "failed",
            "license": None, "files_ok": 0, "candidates": 0,
            "note": "repository page/tree not accessible via public anonymous raw/archive URLs",
        })
    # Add live shida evidence if created by discovery (optional file)
    live = base_dir / "cache" / "discovery" / "shida_attempts.json"
    if live.exists():
        try:
            for e in json.loads(live.read_text(encoding="utf-8")):
                entries.append(e)
        except Exception:
            pass
    return entries, list(repos.values())


# ---- Incremental full-relevant-repo scanning (tar/tree+raw, anonymous/rate-limited) ----

TARBALL_MAX_ARCHIVE_BYTES = 60_000_000
TARBALL_MAX_JSON_BYTES = 64_000_000
TREE_MAX_JSON_BYTES = 64_000_000
MAX_SOURCES_PER_REPO = 100_000
MAX_EXTRACT_PER_FILE = 200_000
MAX_TARBALL_SCAN_FILES = 5000
TREE_MAX_FILES_PER_REPO = 500
TREE_MAX_BYTES_PER_REPO = 200_000_000
TREE_SKIP_SEGMENTS = {
    ".git", "node_modules", "vendor", ".gradle", ".idea", ".vscode", "pods",
    ".dart_tool", ".next", ".nuxt", "coverage", "__pycache__", "schemas", ".github",
}
TREE_SKIP_NAMES = {
    "package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
    "tsconfig.json", "jsconfig.json", "composer.json", "composer.lock",
    "contents.json", "google-services.json", "angular.json", "nx.json",
    "renovate.json", "babel.config.json", ".eslintrc.json", ".prettierrc.json",
    "asset-manifest.json", "fontmanifest.json", "assetmanifest.json",
    "manifest.json", "mix-manifest.json", ".babelrc.json",
}
RAW_SLEEP_SEC = 0.12
RAW_WORKERS = 4
RAW_MIN_INTERVAL = 0.2
TARBALL_SLEEP_SEC = 0.25
DEFAULT_SCAN_MAX_AGE_HOURS = 192.0
REPO_SCAN_WORKERS = 3


def repo_upstream_version(repo_meta: dict) -> str:
    """Stable upstream version from public repo metadata refreshed each search."""
    payload = {key: repo_meta.get(key) for key in
               ("pushed_at", "updated_at", "size", "default_branch")}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _parse_iso_epoch(value) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            return None
        return parsed.timestamp()
    except (TypeError, ValueError):
        return None


def _scan_cache_fresh(old_scan, repo_meta: dict, *,
                      now_epoch: float, max_age_hours: float,
                      extracted_by_key: dict) -> bool:
    """Incremental reuse needs same upstream version, fresh age and intact extraction."""
    if not isinstance(old_scan, dict):
        return False
    if old_scan.get("status") not in ("sources_found", "no_sources_found"):
        return False
    # A scan with failed files or partial reasons is not a clean reusable
    # result even when it found some sources or is still inside its TTL.
    if old_scan.get("failures") or old_scan.get("partial_reasons"):
        return False
    repo = repo_meta.get("full_name") or ""
    if old_scan.get("repo") != repo:
        return False
    if old_scan.get("upstream_version") != repo_upstream_version(repo_meta):
        return False
    scanned = _parse_iso_epoch(old_scan.get("scanned_at") or old_scan.get("retrieved_at"))
    if scanned is None or scanned > now_epoch + 300.0:
        return False
    if now_epoch - scanned > max(0.0, float(max_age_hours)) * 3600.0:
        return False
    if old_scan.get("status") == "sources_found":
        files = old_scan.get("files_with_sources") or []
        if not isinstance(files, list) or not files:
            return False
        for item in files:
            if not isinstance(item, dict):
                return False
            path = item.get("path")
            if not isinstance(path, str) or not path:
                return False
            extracted = extracted_by_key.get((repo, path))
            if not isinstance(extracted, dict):
                return False
            count = item.get("count")
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                return False
            sources = extracted.get("sources")
            if not isinstance(sources, list) or len(sources) != count:
                return False
            digests = old_scan.get("extracted_digests")
            if not isinstance(digests, dict) or digests.get(path) != json_digest(extracted):
                return False
    return True


def _atomic_write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _scan_cache_path(root: Path, repo: str) -> Path:
    slug = re.sub(r"[^A-Za-z0-9_.-]", "_", repo.replace("/", "__"))
    return root / "cache" / "discovery" / "repo_scans" / (slug + ".json")


def _tree_cache_path(root: Path) -> Path:
    return root / "cache" / "discovery" / "tree_cache.json"


def _load_tree_cache(root: Path) -> dict:
    p = _tree_cache_path(root)
    if p.exists():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}
    return {}


def _save_tree_cache(root: Path, cache: dict) -> None:
    _atomic_write_json(_tree_cache_path(root), cache)


def fetch_tree_cache(root: Path, repo_meta: dict, refresh: bool = False) -> dict:
    """Get public recursive tree metadata (cached) with anonymous API, never login."""
    root = Path(root)
    repo = repo_meta.get("full_name") or ""
    runtime = _current_runtime()
    cache = runtime["tree_cache"] if runtime is not None else _load_tree_cache(root)
    if not refresh and isinstance(cache.get(repo), dict) and cache[repo].get("ok"):
        return cache[repo]
    branch = repo_meta.get("default_branch") or "main"
    url = ("https://api.github.com/repos/" + repo + "/git/trees/"
           + urllib.parse.quote(str(branch), safe="") + "?recursive=1")
    r = _request_with_runtime(url, timeout=30, max_bytes=30_000_000,
                              headers={"Accept": "application/vnd.github+json"}, retries=1)
    err = r.get("error") or ""
    body_txt = ""
    if r.get("body"):
        try:
            body_txt = r["body"].decode("utf-8", "replace")[:240]
            if r.get("status") in (403, 429) and "rate limit" in body_txt.lower():
                err = "HTTP %s rate_limit: %s" % (r.get("status"), body_txt[:160])
        except Exception:
            pass
    entry = {
        "repo": repo, "url": url, "branch": branch, "time": utc_now(),
        "status": r.get("status"), "ok": False, "truncated": False,
        "files": [], "file_count": 0, "error": err,
        "rate_remaining": (r.get("headers") or {}).get("x-ratelimit-remaining"),
    }
    if r.get("ok") and r.get("body"):
        try:
            d = json.loads(r["body"].decode("utf-8"))
            files = []
            for e in (d.get("tree") or []):
                if e.get("type") == "blob":
                    files.append({"path": e.get("path"), "size": e.get("size"), "sha": e.get("sha")})
            entry.update({"ok": True, "truncated": bool(d.get("truncated")),
                          "sha": d.get("sha"), "files": files, "file_count": len(files)})
        except Exception as e:
            entry["error"] = "tree json parse error: " + str(e)[:150]
    if runtime is not None:
        # Worker only returns the entry; the coordinator commits the shared
        # tree cache in deterministic main-thread order.
        runtime.setdefault("tree_entries", {})[repo] = entry
    else:
        cache[repo] = entry
        _save_tree_cache(root, cache)
    return entry


def _tree_path_score(path: str) -> int:
    low = path.lower()
    score = 0
    if re.search(r"book.?sources?|booksource|book_source|book-source|书源|shuyuan|legado|yuedu|阅读", low):
        score += 100
    if re.search(r"(^|/)sources?/|source_repo|book(s)?\.json|all\.json|novel|小说|subscri|rss", low):
        score += 40
    if re.search(r"book|source|read|rule", low):
        score += 15
    if re.search(r"report|audit|baseline|history|test|fixture|sample|example|readme|config|theme|asset|icon|logo|locale|i18n|translation|snapshot|changelog", low):
        score -= 60
    if path.count("/") <= 1:
        score += 10
    return score


def _select_tree_candidates(files: list) -> tuple[list, dict]:
    skipped = {"json_too_large": [], "duplicate_content": [], "non_source_filename": [],
               "resource_budget": [], "source_limit": []}
    candidates = []
    noise_count = 0
    for f in files:
        p = f.get("path") or ""
        low = p.lower()
        segs = low.split("/")
        if not low.endswith((".json", ".json5")):
            continue
        if any(s in TREE_SKIP_SEGMENTS for s in segs) or segs[-1] in TREE_SKIP_NAMES \
                or "assets.xcassets" in low or low.endswith(".min.json"):
            noise_count += 1
            continue
        size = f.get("size") or 0
        if size > TREE_MAX_JSON_BYTES:
            skipped["json_too_large"].append({"path": p, "size": size})
            continue
        candidates.append((_tree_path_score(p), size, f))
    candidates.sort(key=lambda x: (-x[0], x[1], x[2].get("path") or ""))
    unique = []
    seen_sha = set()
    for score, size, f in candidates:
        sha = f.get("sha")
        if sha and sha in seen_sha:
            skipped["duplicate_content"].append({"path": f.get("path"), "size": size, "sha": sha})
            continue
        if sha:
            seen_sha.add(sha)
        unique.append((score, size, f))
    selected = []
    total = 0
    for score, size, f in unique:
        if len(selected) >= TREE_MAX_FILES_PER_REPO or (selected and total + size > TREE_MAX_BYTES_PER_REPO):
            skipped["resource_budget"].append({"path": f.get("path"), "size": size})
            continue
        if not selected and size > TREE_MAX_BYTES_PER_REPO:
            skipped["resource_budget"].append({"path": f.get("path"), "size": size})
            continue
        selected.append(f)
        total += size
    skipped["non_source_filename_count"] = noise_count
    return selected, skipped


def _summarize_skipped(skipped: dict) -> dict:
    out = {}
    for k, v in (skipped or {}).items():
        if isinstance(v, list):
            if v:
                out[k] = {"count": len(v), "bytes": sum(int(x.get("size") or 0) for x in v),
                          "sample": v[:5]}
        elif v:
            out[k] = v
    return out


def _raw_url(repo: str, branch: str, path: str) -> str:
    return ("https://raw.githubusercontent.com/" + repo + "/" + urllib.parse.quote(str(branch), safe="")
            + "/" + urllib.parse.quote(str(path), safe="/"))


def scan_repo_tree(root: Path, repo_meta: dict, extracted_by_key: dict | None = None,
                   refresh: bool = False, log=None) -> dict:
    """Scan a large repo through its public tree listing + selected raw JSON files (rate-limited)."""
    root = Path(root)
    repo = repo_meta.get("full_name") or ""
    tree = fetch_tree_cache(root, repo_meta, refresh=refresh)
    retrieved = utc_now()
    result = {
        "repo": repo, "status": "failed", "method": "github_tree_raw",
        "scanned_at": retrieved, "retrieved_at": retrieved,
        "tree_url": tree.get("url"), "tree_fetched_at": tree.get("time"),
        "tree_truncated": bool(tree.get("truncated")), "branch": tree.get("branch"),
        "license": repo_meta.get("license"),
        "files_with_sources": [], "sources_total": 0, "files_ok": 0,
        "inspected_files": [], "inspected_no_sources_count": 0,
        "failures": [], "raw_fetch_attempts": 0, "skipped": {}, "entries": [],
        "partial_reasons": [],
    }
    if not tree.get("ok"):
        result.update({"status": "failed", "error": tree.get("error") or "tree unavailable",
                       "http_status": tree.get("status"), "disposition_reason": "tree_fetch_failed"})
        result["entries"].append({
            "repo": repo, "file": "(tree probe)", "url": tree.get("url"),
            "retrieved_at": retrieved, "status": "failed", "kind": "book_sources",
            "candidate_count": 0, "http_status": tree.get("status"),
            "error": result["error"], "license_note": repo_meta.get("license"),
        })
        return result
    files = tree.get("files") or []
    selected, skipped = _select_tree_candidates(files)
    branch = tree.get("branch") or repo_meta.get("default_branch") or "main"
    runtime = _current_runtime()
    raw_workers = int(runtime.get("nested_workers", RAW_WORKERS)) if runtime is not None else RAW_WORKERS
    rate_lock = threading.Lock()
    stop_event = threading.Event()
    last_req = [0.0]

    def fetch_one(f):
        path = f.get("path") or ""
        url = _raw_url(repo, branch, path)
        with rate_lock:
            if stop_event.is_set():
                return {"path": path, "url": url, "ok": False, "skipped": "rate_limited_stop",
                        "retrieved_at": utc_now()}
            wait = RAW_MIN_INTERVAL - (time.monotonic() - last_req[0])
            if wait > 0:
                time.sleep(wait)
            last_req[0] = time.monotonic()
        r = _request_with_runtime(url, timeout=20, max_bytes=TREE_MAX_JSON_BYTES + 1, retries=1)
        now = utc_now()
        if not r.get("ok") or r.get("truncated"):
            err = r.get("error") or ("raw_too_large" if r.get("truncated") else "fetch_failed")
            if r.get("status") in (403, 429) or r.get("error_type") == "host_deferred":
                stop_event.set()
            return {"path": path, "url": url, "ok": False, "status": r.get("status"),
                    "error": err, "skipped": None, "retrieved_at": now}
        raw = r.get("body") or b""
        if not raw.strip():
            return {"path": path, "url": url, "ok": True, "status": r.get("status"),
                    "skipped": None, "retrieved_at": now, "bytes": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(), "items": []}
        try:
            obj = _parse_json_bytes(raw, path)
        except Exception as e:
            if raw.strip()[:1] not in (b"{", b"["):
                return {"path": path, "url": url, "ok": True, "status": r.get("status"),
                        "skipped": None, "retrieved_at": now, "bytes": len(raw),
                        "sha256": hashlib.sha256(raw).hexdigest(), "items": []}
            return {"path": path, "url": url, "ok": False, "status": r.get("status"),
                    "error": "json_parse_error: " + str(e)[:120], "skipped": None,
                    "retrieved_at": now}
        items = _extract_sources_from_json(obj)
        return {"path": path, "url": url, "ok": True, "status": r.get("status"),
                "skipped": None, "retrieved_at": now, "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(), "items": items}

    results = []
    if selected:
        with ThreadPoolExecutor(max_workers=max(1, raw_workers)) as pool:
            futs = [pool.submit(fetch_one, f) for f in selected]
            for fut in as_completed(futs):
                try:
                    results.append(fut.result())
                except Exception as e:
                    results.append({"path": None, "url": None, "ok": False, "status": None,
                                    "error": "worker_error: " + repr(e)[:120],
                                    "retrieved_at": utc_now()})
    order = {(f.get("path") or ""): i for i, f in enumerate(selected)}
    results.sort(key=lambda r: order.get(r.get("path"), 9999))
    new_files = []
    shas = []
    total_sources = 0
    for rr in results:
        path = rr.get("path") or ""
        url = rr.get("url")
        now = rr.get("retrieved_at") or utc_now()
        if rr.get("skipped") == "rate_limited_stop":
            skipped["resource_budget"].append({"path": path, "size": 0, "reason": "rate_limited_stop"})
            result["partial_reasons"].append("rate_limit")
            continue
        result["raw_fetch_attempts"] += 1
        if not rr.get("ok"):
            err = rr.get("error") or "fetch_failed"
            result["failures"].append({"path": path, "url": url, "retrieved_at": now,
                                       "status": rr.get("status"), "error": err})
            result["entries"].append({
                "repo": repo, "file": path, "url": url, "retrieved_at": now,
                "status": "failed", "kind": "book_sources", "candidate_count": 0,
                "http_status": rr.get("status"), "error": err,
                "license_note": repo_meta.get("license"),
            })
            continue
        items = rr.get("items") or []
        result["inspected_files"].append(path)
        if not items:
            result["inspected_no_sources_count"] += 1
            continue
        remaining_cap = MAX_SOURCES_PER_REPO - total_sources
        if remaining_cap <= 0:
            skipped["source_limit"].append({"path": path, "size": (rr.get("bytes") or 0)})
            result["partial_reasons"].append("source_limit_reached")
            break
        truncated_items = False
        if len(items) > remaining_cap:
            items = items[:remaining_cap]
            truncated_items = True
        total_sources += len(items)
        sha = rr.get("sha256")
        shas.append({"path": path, "url": url, "sha256": sha, "count": len(items),
                     "bytes": rr.get("bytes"), "retrieved_at": now})
        new_files.append({
            "repo": repo, "file": path, "url": url, "archive_url": tree.get("url"),
            "retrieved_at": now, "license": repo_meta.get("license"),
            "sources": items, "dedup_new": True, "scan_method": "github_tree_raw",
        })
        result["entries"].append({
            "repo": repo, "file": path, "url": url,
            "archive_url": tree.get("url"), "retrieved_at": now,
            "status": "success", "kind": "book_sources", "candidate_count": len(items),
            "bytes": rr.get("bytes"), "sha256": sha,
            "license_note": repo_meta.get("license"),
            "scan_method": "github_tree_raw",
        })
        if truncated_items:
            skipped["source_limit"].append({"path": path, "size": (rr.get("bytes") or 0),
                                            "reason": "source_limit_reached"})
            result["partial_reasons"].append("source_limit_reached")
            break
    result["files_with_sources"] = shas
    result["sources_total"] = total_sources
    result["files_ok"] = len(new_files)
    result["skipped"] = _summarize_skipped(skipped)
    result["tree_file_count"] = len(files)
    if tree.get("truncated"):
        result["partial_reasons"].append("tree_truncated")
    if skipped.get("json_too_large"):
        result["partial_reasons"].append("json_too_large_remaining")
    if skipped.get("resource_budget"):
        result["partial_reasons"].append("file_budget_remaining")
    if result["failures"]:
        result["partial_reasons"].append("file_fetch_or_parse_errors")
    if new_files:
        result["status"] = "sources_found"
        result["disposition_reason"] = "sources extracted via tree/raw probe"
        if extracted_by_key is not None:
            for fspec in new_files:
                extracted_by_key[(fspec["repo"], fspec["file"])] = fspec
    elif result["partial_reasons"] or any(skipped.get(k) for k in ("json_too_large", "resource_budget", "source_limit")):
        result["status"] = "partial_limited"
        result["disposition_reason"] = ",".join(sorted(set(result["partial_reasons"]))) or "files_skipped"
        result["entries"].append({
            "repo": repo, "file": "(tree/raw probe)", "url": tree.get("url"),
            "retrieved_at": retrieved, "status": "partial_limited",
            "kind": "book_sources", "candidate_count": 0,
            "inspected_files": len(result["inspected_files"]),
            "skipped": result["skipped"],
            "error": result["disposition_reason"],
            "note": "partial scan: remaining files were not counted as no_sources",
        })
    else:
        result["status"] = "no_sources_found"
        result["disposition_reason"] = "all candidate JSON files inspected; no bookSourceUrl found"
        result["entries"].append({
            "repo": repo, "file": "(tree/raw probe)", "url": tree.get("url"),
            "retrieved_at": retrieved, "status": "success_no_sources",
            "kind": "book_sources", "candidate_count": 0,
            "inspected_files": len(result["inspected_files"]),
            "tree_file_count": len(files), "skipped": result["skipped"],
            "note": "tree-probed all candidate JSON files; no bookSourceUrl found",
            "license_note": repo_meta.get("license"),
        })
    return result


def scan_repo_tarball(root: Path, repo_meta: dict, extracted_by_key: dict | None = None,
                      refresh: bool = False, log=None) -> dict:
    """Scan a small/medium repo via public codeload tarball, falling back to tree/raw if too large."""
    root = Path(root)
    repo = repo_meta.get("full_name") or ""
    res = fetch_repo_tarball(repo_meta, max_archive_bytes=TARBALL_MAX_ARCHIVE_BYTES,
                             max_json_size=TARBALL_MAX_JSON_BYTES,
                             max_sources_per_repo=MAX_SOURCES_PER_REPO)
    retrieved = res.get("retrieved_at") or utc_now()
    if not res.get("ok"):
        err = res.get("error") or "tarball_failed"
        if "too_large" in str(err) or "truncated" in str(err):
            tree_res = scan_repo_tree(root, repo_meta, extracted_by_key=extracted_by_key,
                                      refresh=refresh, log=log)
            tree_res["tarball_fallback_reason"] = err
            tree_res["tarball_url"] = res.get("url")
            tree_res["tarball_http_status"] = res.get("http_status")
            tree_res["method"] = "github_tree_raw_fallback"
            return tree_res
        return {
            "repo": repo, "status": "failed", "method": "codeload_tarball",
            "scanned_at": retrieved, "retrieved_at": retrieved,
            "archive_url": res.get("url"), "http_status": res.get("http_status"),
            "error": err, "disposition_reason": "tarball_fetch_failed",
            "files_with_sources": [], "sources_total": 0, "files_ok": 0,
            "skipped": {}, "entries": [{
                "repo": repo, "file": "(tarball)", "url": res.get("url"),
                "retrieved_at": retrieved, "status": "failed", "kind": "book_sources",
                "candidate_count": 0, "http_status": res.get("http_status"),
                "error": err, "license_note": repo_meta.get("license"),
            }],
        }
    files = res.get("files") or []
    skipped = res.get("skipped") or []
    file_summaries = []
    entries = []
    new_files = []
    total_sources = 0
    for f in files:
        items = f.get("sources") or []
        if not items:
            continue
        total_sources += len(items)
        fspec = {
            "repo": repo, "file": f["path"], "url": f["source_url"],
            "archive_url": res.get("url"), "retrieved_at": retrieved,
            "license": repo_meta.get("license"), "sources": items,
            "dedup_new": True, "scan_method": "codeload_tarball",
        }
        new_files.append(fspec)
        if extracted_by_key is not None:
            extracted_by_key[(repo, f["path"])] = fspec
        file_summaries.append({
            "path": f["path"], "url": f["source_url"], "count": f["count"],
            "bytes": f.get("bytes"), "sha256": f.get("sha256"),
            "retrieved_at": retrieved,
        })
        entries.append({
            "repo": repo, "file": f["path"], "url": f["source_url"],
            "archive_url": res.get("url"), "retrieved_at": retrieved,
            "status": "success", "kind": "book_sources",
            "candidate_count": f["count"], "bytes": f.get("bytes"),
            "sha256": f.get("sha256"), "license_note": repo_meta.get("license"),
            "scan_method": "codeload_tarball",
        })
    real_skipped = [s for s in skipped if isinstance(s, dict) and s.get("reason") in
                    ("json_too_large", "json_parse_error", "source_limit_reached", "scan_file_limit")]
    skipped_summary = _summarize_skipped({k: v for k, v in {
        "files": [s for s in skipped if isinstance(s, dict)],
    }.items() if v})
    if isinstance(skipped, list) and skipped:
        skipped_summary = {"items": {"count": len(skipped), "sample": skipped[:10]}}
    result = {
        "repo": repo, "method": "codeload_tarball",
        "scanned_at": retrieved, "retrieved_at": retrieved,
        "archive_url": res.get("url"), "archive_bytes": res.get("archive_bytes"),
        "scanned_json": res.get("scanned_json"),
        "license": repo_meta.get("license"),
        "files_with_sources": file_summaries, "sources_total": total_sources,
        "files_ok": len(file_summaries), "entries": entries,
        "skipped": skipped_summary, "inspected_files": [],
    }
    if file_summaries:
        result["status"] = "sources_found"
        result["disposition_reason"] = "sources extracted via tarball scan"
        if real_skipped:
            result["partial_reasons"] = ["skipped_files_or_size_limits"]
    elif real_skipped:
        result["status"] = "partial_limited"
        result["disposition_reason"] = "tarball scanned but candidate files were skipped/limited"
        result["entries"].append({
            "repo": repo, "file": "(tarball scan)", "url": res.get("url"),
            "retrieved_at": retrieved, "status": "partial_limited",
            "kind": "book_sources", "candidate_count": 0,
            "scanned_json": res.get("scanned_json"), "skipped": skipped_summary,
            "error": result["disposition_reason"],
            "note": "skipped files were not counted as no_sources",
        })
    else:
        result["status"] = "no_sources_found"
        result["disposition_reason"] = "tarball scan inspected all JSON; no bookSourceUrl found"
        result["entries"].append({
            "repo": repo, "file": "(tarball scan)", "url": res.get("url"),
            "retrieved_at": retrieved, "status": "success_no_sources",
            "kind": "book_sources", "candidate_count": 0,
            "scanned_json": res.get("scanned_json"), "skipped": {},
            "note": "tarball scan found no JSON array/object with bookSourceUrl",
            "license_note": repo_meta.get("license"),
        })
    return result


def _save_extracted(root: Path, extracted_by_key: dict) -> None:
    files = sorted(extracted_by_key.values(), key=lambda x: (x.get("repo") or "", x.get("file") or ""))
    p = root / "cache" / "discovery" / "extracted_sources.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps({"generated_at": utc_now(), "files": files},
                              ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, p)


def _seed_prior_scans(root: Path, manifest: dict, extracted_by_key: dict) -> int:
    seeded = 0
    entries = manifest.get("entries") or []
    for r in manifest.get("repositories") or []:
        repo = r.get("repo")
        if not repo or repo in STARTING_REPOS:
            continue
        p = _scan_cache_path(root, repo)
        if p.exists():
            continue
        status = r.get("status")
        if status == "sources_found" and any(k[0] == repo for k in extracted_by_key):
            ent = [e for e in entries if e.get("repo") == repo and e.get("status") == "success"
                   and e.get("kind") == "book_sources"]
            if not ent:
                continue
            result = {
                "repo": repo, "status": "sources_found", "method": "prior_manifest_cache",
                "from_prior_manifest": True, "scanned_at": r.get("retrieved_at") or utc_now(),
                "retrieved_at": r.get("retrieved_at"), "license": r.get("license"),
                "files_with_sources": [{
                    "path": e.get("file"), "url": e.get("url"),
                    "count": e.get("candidate_count"), "bytes": e.get("bytes"),
                    "sha256": e.get("sha256"), "retrieved_at": e.get("retrieved_at"),
                } for e in ent],
                "sources_total": r.get("candidates") or sum(int(e.get("candidate_count") or 0) for e in ent),
                "files_ok": r.get("files_ok") or len(ent),
                "entries": ent, "skipped": {},
                "disposition_reason": "reused prior manifest/extracted cache; no repeated request",
            }
            _atomic_write_json(p, result)
            seeded += 1
        elif status == "no_sources_found":
            ent = [e for e in entries if e.get("repo") == repo]
            result = {
                "repo": repo, "status": "no_sources_found", "method": "prior_manifest_cache",
                "from_prior_manifest": True, "scanned_at": utc_now(),
                "retrieved_at": r.get("retrieved_at"), "license": r.get("license"),
                "files_with_sources": [], "sources_total": 0, "files_ok": 0,
                "entries": ent or [{
                    "repo": repo, "file": "(prior scan)", "url": r.get("html_url"),
                    "retrieved_at": r.get("retrieved_at"), "status": "success_no_sources",
                    "kind": "book_sources", "candidate_count": 0,
                    "note": "reused prior no_sources_found manifest record",
                }],
                "skipped": {},
                "disposition_reason": "reused prior manifest no_sources_found; no repeated request",
            }
            _atomic_write_json(p, result)
            seeded += 1
    return seeded


def discover(base_dir: str = ".", refresh: bool = False, max_new_repos: int = 0,
             max_relevant: int = 0, search_sleep: float = 7.0,
             skip_live: bool = False, incremental: bool = False,
             scan_max_age_hours: float = DEFAULT_SCAN_MAX_AGE_HOURS,
             scan_workers: int = REPO_SCAN_WORKERS, limiter=None,
             breaker=None) -> dict:
    root = Path(base_dir)
    incremental = bool(incremental) and not refresh
    disc_dir = root / "cache" / "discovery"
    disc_dir.mkdir(parents=True, exist_ok=True)
    search_cache_path = disc_dir / "github_search.json"
    if skip_live and not search_cache_path.exists():
        cache = {"mode": "repositories", "queries": {}, "updated_at": utc_now()}
    else:
        cache = github_search(
            search_cache_path, SEARCH_QUERIES,
            refresh=refresh or (incremental and not skip_live),
            sleep_sec=search_sleep,
        )
    queries = cache.get("queries") or {}
    all_items = {}
    queries_ok = 0
    queries_failed = 0
    for q, rec in queries.items():
        if rec.get("ok"):
            queries_ok += 1
        else:
            queries_failed += 1
        for it in rec.get("items") or []:
            fn = it.get("full_name")
            if not fn:
                continue
            if fn not in all_items or (it.get("stargazers_count") or 0) > (all_items[fn].get("stargazers_count") or 0):
                all_items[fn] = it
    relevant_all = []
    for fn, it in all_items.items():
        text = " ".join([fn, str(it.get("description") or ""), " ".join(it.get("topics") or [])])
        if fn.lower() != "rookieroll/legado-free-sources" and RELEVANT_RE.search(text):
            relevant_all.append(it)
    relevant_all.sort(key=lambda x: (-(x.get("stargazers_count") or 0), x.get("full_name") or ""))
    relevant_considered = relevant_all if not max_relevant or max_relevant <= 0 else relevant_all[:max_relevant]
    relevant_truncated = [] if not max_relevant or max_relevant <= 0 else relevant_all[max_relevant:]

    # Load old manifest before overwriting (for prior cache seeding and starting entries).
    old_manifest = {}
    mp = root / "reports" / "upstream_manifest.json"
    if mp.exists():
        try:
            old_manifest = json.loads(mp.read_text(encoding="utf-8"))
        except Exception:
            old_manifest = {}
    entries_start, repo_summaries = build_starting_entries(root)
    repo_by_name = {r["repo"]: r for r in repo_summaries}

    # Load existing extracted sources (old + new.
    extracted_by_key = {}
    ep = disc_dir / "extracted_sources.json"
    if ep.exists():
        try:
            old_ex = json.loads(ep.read_text(encoding="utf-8"))
            for f in old_ex.get("files") or []:
                if f.get("repo") and f.get("file"):
                    extracted_by_key[(f["repo"], f["file"])] = f
        except Exception:
            extracted_by_key = {}
    seeded_prior = _seed_prior_scans(root, old_manifest, extracted_by_key)

    non_starting_considered = [it for it in relevant_considered
                               if (it.get("full_name") or "") not in STARTING_REPOS]
    # Stable scan order: smallest repos first for quick incremental progress.
    scan_order = sorted(non_starting_considered,
                        key=lambda x: ((x.get("size") or 0), x.get("full_name") or ""))
    if max_new_repos and max_new_repos > 0:
        scan_selected = scan_order[:max_new_repos]
        scan_skipped_limit = scan_order[max_new_repos:]
    else:
        scan_selected = scan_order
        scan_skipped_limit = []
    scan_results = {}
    new_this_run_repos = 0
    scanned_this_run_repos = 0
    reused_recent_repos = 0
    cached_tree = _load_tree_cache(root)
    now_epoch = time.time()
    scan_workers = max(1, int(scan_workers))
    runtime = {
        "limiter": limiter if limiter is not None else HostRateLimiter(HOST_MIN_INTERVAL),
        "breaker": breaker if breaker is not None else HostCircuitBreaker(
            HOST_FAILURE_THRESHOLD, HOST_FAILURE_COOLDOWN
        ),
        "tree_cache": cached_tree,
        "tree_entries": {},
        # Nested raw-file concurrency is disabled when repositories already run
        # concurrently, so total discover requests stay small and bounded.
        "nested_workers": 1 if scan_workers > 1 else RAW_WORKERS,
        "api_rate_limited": False,
    }

    def _not_processed_result(fn: str, it: dict, reason: str, note: str,
                              error: str, http_status=None) -> dict:
        return {
            "repo": fn, "status": "not_processed", "method": "none",
            "scanned_at": utc_now(), "retrieved_at": None,
            "disposition_reason": reason,
            "http_status": http_status,
            "files_with_sources": [], "sources_total": 0, "files_ok": 0,
            "entries": [{
                "repo": fn, "file": "(not processed)", "url": it.get("html_url"),
                "retrieved_at": None, "status": "not_processed",
                "kind": "book_sources", "candidate_count": 0,
                "note": note, "error": error,
            }],
        }

    def _scan_job(job):
        it, fn, version, old_scan, repo_refresh = job
        local_extracted = {}
        previous = getattr(_SCAN_LOCAL, "runtime", None)
        _SCAN_LOCAL.runtime = runtime
        try:
            use_tree = (it.get("size") or 0) > 15000 or fn in cached_tree
            if use_tree and runtime["api_rate_limited"] and fn not in cached_tree:
                result = _not_processed_result(
                    fn, it, "github_api_rate_limit_remaining",
                    "remaining because anonymous GitHub API rate/access limit; not checked; not counted as no_sources",
                    "github_api_rate_limit_remaining",
                )
            elif use_tree:
                result = scan_repo_tree(root, it, extracted_by_key=local_extracted,
                                        refresh=repo_refresh)
                if result.get("status") == "failed" and result.get("disposition_reason") == "tree_fetch_failed":
                    tb = scan_repo_tarball(root, it, extracted_by_key=local_extracted, refresh=repo_refresh)
                    tb["tarball_fallback_reason"] = "tree_fetch_failed: " + str(result.get("error") or result.get("http_status"))
                    tb["tree_url"] = result.get("tree_url")
                    result = tb
            else:
                result = scan_repo_tarball(root, it, extracted_by_key=local_extracted,
                                           refresh=repo_refresh)
                if result.get("status") == "failed" and result.get("http_status") == 404:
                    tr = scan_repo_tree(root, it, extracted_by_key=local_extracted, refresh=repo_refresh)
                    tr["tarball_fallback_reason"] = ("tarball_http_404; tree probe also failed"
                                                     if tr.get("status") == "failed" else "tarball_http_404")
                    tr["tarball_url"] = result.get("archive_url")
                    tr["tarball_http_status"] = 404
                    result = tr
            result["upstream_version"] = version
            result["incremental_refresh"] = bool(incremental)
        except Exception as exc:
            # Isolate one repository failure; explicit failed disposition keeps
            # coverage accounting honest without aborting other repositories.
            err_name = type(exc).__name__
            result = {
                "repo": fn, "status": "failed", "method": "none",
                "scanned_at": utc_now(), "retrieved_at": None,
                "error": "scan_worker_error: " + err_name,
                "disposition_reason": "scan_worker_exception",
                "files_with_sources": [], "sources_total": 0, "files_ok": 0,
                "skipped": {}, "entries": [{
                    "repo": fn, "file": "(scan worker)", "url": it.get("html_url"),
                    "retrieved_at": None, "status": "failed",
                    "kind": "book_sources", "candidate_count": 0,
                    "error": "scan_worker_error: " + err_name,
                }],
                "upstream_version": version, "incremental_refresh": bool(incremental),
            }
        finally:
            _SCAN_LOCAL.runtime = previous
        return fn, result, local_extracted

    # Phase 1: decide cache reuse and collect independent live scan jobs.
    sequence = []
    live_jobs = []
    for it in scan_selected:
        fn = it.get("full_name") or ""
        sp = _scan_cache_path(root, fn)
        version = repo_upstream_version(it)
        old_scan = None
        if sp.exists():
            try:
                old_scan = json.loads(sp.read_text(encoding="utf-8"))
            except Exception:
                old_scan = None
        if incremental and _scan_cache_fresh(
            old_scan, it, now_epoch=now_epoch,
            max_age_hours=scan_max_age_hours, extracted_by_key=extracted_by_key,
        ):
            sequence.append(("reuse", fn, it, sp, old_scan))
            continue
        if skip_live and old_scan is not None and sp.exists() and not refresh:
            sequence.append(("reuse", fn, it, sp, old_scan))
            continue
        if old_scan is not None and sp.exists() and not refresh and not incremental and (
                old_scan.get("status") in ("sources_found", "no_sources_found")):
            continue
        repo_refresh = refresh or (incremental and (old_scan is not None or fn in cached_tree))
        if skip_live:
            result = _not_processed_result(
                fn, it, "live GitHub scanning disabled (--skip-live/cache only)",
                "not checked; not counted as no_sources", "live scan disabled",
            )
            sequence.append(("ready", fn, it, sp, result))
            continue
        job = (it, fn, version, old_scan, repo_refresh)
        sequence.append(("job", fn, it, sp, job))
        live_jobs.append(job)

    # Phase 2: bounded per-repository concurrency; isolated workers only fetch
    # and parse into private maps, never touching shared caches.
    job_results = {}
    if live_jobs:
        if scan_workers > 1 and len(live_jobs) > 1:
            with ThreadPoolExecutor(max_workers=min(scan_workers, len(live_jobs))) as pool:
                futures = {pool.submit(_scan_job, job): job[1] for job in live_jobs}
                for fut, fn in futures.items():
                    try:
                        job_results[fn] = fut.result()
                    except Exception as exc:
                        job_results[fn] = (fn, {
                            "repo": fn, "status": "failed", "method": "none",
                            "scanned_at": utc_now(), "retrieved_at": None,
                            "error": "scan_worker_error: " + type(exc).__name__,
                            "disposition_reason": "scan_worker_exception",
                            "files_with_sources": [], "sources_total": 0, "files_ok": 0,
                            "skipped": {}, "entries": [],
                        }, {})
        else:
            for job in live_jobs:
                fn = job[1]
                job_results[fn] = _scan_job(job)

    # Phase 3: deterministic main-thread commit in original scan order.
    for kind, fn, it, sp, payload in sequence:
        if kind == "reuse":
            old_scan = payload
            scan_results[fn] = old_scan
            if incremental and _scan_cache_fresh(
                old_scan, it, now_epoch=now_epoch,
                max_age_hours=scan_max_age_hours, extracted_by_key=extracted_by_key,
            ):
                reused_recent_repos += 1
                print("scan-cache", fn, old_scan.get("status"), old_scan.get("sources_total", 0),
                      flush=True)
            continue
        if kind == "ready":
            result = payload
            _atomic_write_json(sp, result)
            scan_results[fn] = result
            continue
        _fn, result, local_extracted = job_results[fn]
        err_low = str(result.get("error") or result.get("disposition_reason") or "").lower()
        if result.get("status") != "sources_found" and (
                result.get("http_status") == 429 or
                (result.get("http_status") == 403 and "rate limit" in err_low)):
            runtime["api_rate_limited"] = True
        scanned_this_run_repos += 1
        if result.get("status") == "sources_found":
            new_this_run_repos += 1
        if result.get("status") in ("sources_found", "no_sources_found"):
            keep_paths = {
                item.get("path") for item in (result.get("files_with_sources") or [])
                if isinstance(item, dict)
            }
            for key in list(extracted_by_key):
                if key[0] == fn:
                    extracted_by_key.pop(key, None)
            for key, value in local_extracted.items():
                if key[0] == fn and key[1] in keep_paths:
                    extracted_by_key[key] = value
            if result.get("status") == "sources_found":
                result["extracted_digests"] = {
                    path: json_digest(extracted_by_key[(fn, path)])
                    for path in sorted(p for p in keep_paths if isinstance(p, str))
                    if (fn, path) in extracted_by_key
                }
            # Persist deletions from a completed rescan even when the new
            # result has files_ok=0 (for example a repo now empty): the
            # downstream build reads extracted_sources.json from disk.
            _save_extracted(root, extracted_by_key)
        _atomic_write_json(sp, result)
        scan_results[fn] = result
        print("scan", fn, (it.get("size") or 0), result.get("status"),
              result.get("sources_total", 0), result.get("disposition_reason", ""),
              flush=True)
    if runtime.get("tree_entries"):
        cached_tree.update(runtime["tree_entries"])
        try:
            _save_tree_cache(root, cached_tree)
        except OSError:
            pass

    # Load all scan cache files for final manifest (including repos not in current selected).
    for it in non_starting_considered:
        fn = it.get("full_name") or ""
        if fn in scan_results:
            continue
        sp = _scan_cache_path(root, fn)
        if sp.exists():
            try:
                scan_results[fn] = json.loads(sp.read_text(encoding="utf-8"))
            except Exception:
                scan_results[fn] = None

    # Build manifest entries/repositories for every relevant repo with explicit disposition.
    entries = list(entries_start)
    repositories = []
    disposition_counts = Counter()
    remaining_limit_reason_counts = Counter()
    disposition_by_repo = {}
    processed_new = relevant_considered
    truncated_repos = {it.get("full_name") for it in relevant_truncated}
    skipped_limit_repos = {it.get("full_name") for it in scan_skipped_limit}

    for it in relevant_all:
        fn = it.get("full_name") or ""
        if fn in STARTING_REPOS:
            continue
        base = {
            "repo": fn, "role": "discovered",
            "html_url": it.get("html_url"), "default_branch": it.get("default_branch"),
            "size_kb": it.get("size"), "stars": it.get("stargazers_count"),
            "license": it.get("license"), "license_name": it.get("license_name"),
            "description": it.get("description"),
            "candidates": 0, "files_ok": 0,
        }
        if fn in truncated_repos:
            disp, reason = "not_processed_limit", "explicit_max_relevant_limit"
            r = dict(base, status="not_processed", disposition=disp, disposition_reason=reason,
                     method="none", retrieved_at=None, remaining_files=None, remaining_bytes=None)
            repositories.append(r); disposition_by_repo[fn] = r
            disposition_counts[disp] += 1
            remaining_limit_reason_counts[reason] += 1
            entries.append({
                "repo": fn, "file": "(not processed)", "url": it.get("html_url"),
                "retrieved_at": None, "status": "not_processed", "kind": "book_sources",
                "candidate_count": 0, "note": reason + "; not checked; not counted as no_sources",
            })
            continue
        if fn in skipped_limit_repos:
            disp, reason = "not_processed_limit", "explicit_max_new_repos_limit"
            r = dict(base, status="not_processed", disposition=disp, disposition_reason=reason,
                     method="none", retrieved_at=None, remaining_files=None, remaining_bytes=None)
            repositories.append(r); disposition_by_repo[fn] = r
            disposition_counts[disp] += 1
            remaining_limit_reason_counts[reason] += 1
            entries.append({
                "repo": fn, "file": "(not processed)", "url": it.get("html_url"),
                "retrieved_at": None, "status": "not_processed", "kind": "book_sources",
                "candidate_count": 0, "note": reason + "; not checked; not counted as no_sources",
            })
            continue
        res = scan_results.get(fn)
        if not res:
            disp, reason = "not_processed_limit", "no_scan_result_cached_or_live"
            r = dict(base, status="not_processed", disposition=disp, disposition_reason=reason,
                     method="none", retrieved_at=None)
            repositories.append(r); disposition_by_repo[fn] = r
            disposition_counts[disp] += 1
            remaining_limit_reason_counts[reason] += 1
            entries.append({
                "repo": fn, "file": "(not processed)", "url": it.get("html_url"),
                "retrieved_at": None, "status": "not_processed", "kind": "book_sources",
                "candidate_count": 0, "note": reason + "; not checked; not counted as no_sources",
            })
            continue
        status = res.get("status")
        if status == "sources_found":
            disp = "sources_found"
            reason = res.get("disposition_reason") or ""
        elif status == "no_sources_found":
            disp = "no_sources_found"
            reason = res.get("disposition_reason") or ""
        elif status == "partial_limited":
            disp = "partial_limited"
            reason = res.get("disposition_reason") or "partial scan"
        elif status == "failed":
            disp = "failed"
            reason = res.get("disposition_reason") or res.get("error") or "failed"
        else:
            disp = status or "not_processed"
            reason = res.get("disposition_reason") or ""
        sk = _summarize_skipped(res.get("skipped") or {}) if isinstance(res.get("skipped"), dict) else res.get("skipped")
        remaining_files = 0
        remaining_bytes = 0
        if isinstance(res.get("skipped"), dict):
            for k, v in (res.get("skipped") or {}).items():
                if isinstance(v, dict) and k in ("json_too_large", "resource_budget", "source_limit", "items"):
                    remaining_files += int(v.get("count") or 0)
                    remaining_bytes += int(v.get("bytes") or 0)
        r = dict(base,
                 status=status, disposition=disp, disposition_reason=reason,
                 method=res.get("method"), retrieved_at=res.get("retrieved_at") or res.get("scanned_at"),
                 scanned_at=res.get("scanned_at"),
                 candidates=res.get("sources_total") or sum(int(x.get("count") or 0) for x in (res.get("files_with_sources") or [])),
                 files_ok=res.get("files_ok") or len(res.get("files_with_sources") or []),
                 from_prior_manifest=bool(res.get("from_prior_manifest")),
                 partial_reasons=res.get("partial_reasons") or [],
                 skipped=sk or {},
                 remaining_files=remaining_files or None,
                 remaining_bytes=remaining_bytes or None,
                 error=res.get("error") or "",
                 tree_url=res.get("tree_url"), archive_url=res.get("archive_url"),
                 tarball_fallback_reason=res.get("tarball_fallback_reason"))
        repositories.append(r); disposition_by_repo[fn] = r
        disposition_counts[disp] += 1
        if disp not in ("sources_found", "no_sources_found", "failed") and reason:
            remaining_limit_reason_counts[reason] += 1
        for e in res.get("entries") or []:
            entries.append(e)

    # Add starting repo summaries / merge search metadata.
    for r in repo_summaries:
        if r.get("role") == "starting" and not r.get("disposition"):
            r["disposition"] = ("starting_sources_found" if r.get("files_ok", 0) > 0
                                else "starting_failed_or_unavailable")
            r["disposition_reason"] = r.get("note") or r.get("error") or "handled as starting repository"
        repositories.append(r)
    for r in repositories:
        fn = r.get("repo")
        it = all_items.get(fn)
        if it:
            if r.get("role") == "starting":
                r.update({
                    "html_url": it.get("html_url"), "default_branch": it.get("default_branch"),
                    "size_kb": it.get("size"), "stars": it.get("stargazers_count"),
                    "license": r.get("license") or it.get("license"),
                    "description": it.get("description"),
                })
    repo_by_name = {r["repo"]: r for r in repositories}
    for r in repositories:
        fn = r.get("repo")
        r["entries_total"] = sum(1 for e in entries if e.get("repo") == fn)
        r["entries_ok"] = sum(1 for e in entries if e.get("repo") == fn and e.get("status") == "success")
        r["entries_failed"] = sum(1 for e in entries if e.get("repo") == fn and e.get("status") in ("failed", "parse_error", "missing_cache", "success_no_sources", "partial_limited"))

    # Counts for summary.
    non_starting_groups = [r for r in repositories if r.get("role") == "discovered"]
    disp_counts = Counter(r.get("disposition") or r.get("status") for r in non_starting_groups)
    sources_found_repos = [r for r in non_starting_groups if (r.get("disposition") or r.get("status")) == "sources_found"]
    files_with_sources = [e for e in entries if e.get("repo") in {r["repo"] for r in non_starting_groups}
                          and e.get("status") == "success" and e.get("kind") == "book_sources"]
    new_sources_total = sum(int(e.get("candidate_count") or 0) for e in files_with_sources)
    starting_repos_ok = sum(1 for r in repositories if r.get("role") == "starting" and r.get("files_ok", 0) > 0)
    starting_repos_failed = sum(1 for r in repositories if r.get("role") == "starting" and r.get("files_ok", 0) == 0)
    search_failed_queries = [
        {"q": q, "status": rec.get("status"), "error": rec.get("error")}
        for q, rec in queries.items() if not rec.get("ok")
    ]
    not_selected_sample = []
    for fn in list(truncated_repos) + list(skipped_limit_repos):
        it = all_items.get(fn) or {}
        not_selected_sample.append({
            "repo": fn, "reason": "explicit_max_relevant_limit" if fn in truncated_repos else "explicit_max_new_repos_limit",
            "size_kb": it.get("size"), "stars": it.get("stargazers_count"),
            "license": it.get("license"),
        })
    summary = {
        "search_queries_total": len(SEARCH_QUERIES),
        "search_queries_recorded": len(queries),
        "search_queries_ok": queries_ok,
        "search_queries_failed": queries_failed,
        "search_unique_repos": len(all_items),
        "search_relevant_repos": len(relevant_all),
        "search_relevant_repos_considered": len(relevant_considered),
        "search_relevant_repos_truncated_by_max_relevant": len(relevant_truncated),
        "max_relevant": max_relevant,
        "max_new_repos": max_new_repos,
        "new_repos_relevant_total": len([it for it in relevant_all if (it.get("full_name") or "") not in STARTING_REPOS]),
        "new_repos_selected": len(scan_selected),
        "new_repos_sources_found": len(sources_found_repos),
        "new_repos_no_sources": disp_counts.get("no_sources_found", 0),
        "new_repos_failed": disp_counts.get("failed", 0),
        "new_repos_partial_limited": disp_counts.get("partial_limited", 0),
        "new_repos_not_processed_limit": sum(v for k, v in disp_counts.items() if str(k).startswith("not_processed")),
        "new_repos_skipped": len(scan_skipped_limit),
        "new_repos_skipped_relevant": len(relevant_truncated) + len(scan_skipped_limit),
        "new_repos_from_prior_manifest_cache": seeded_prior,
        "new_repos_scanned_this_run": scanned_this_run_repos,
        "new_repos_reused_recent_cache": reused_recent_repos,
        "incremental_scan_enabled": incremental,
        "scan_max_age_hours": scan_max_age_hours,
        "new_files_with_sources": len(files_with_sources),
        "new_book_source_entries": new_sources_total,
        "disposition_counts": dict(disp_counts),
        "remaining_not_processed_reason_counts": dict(remaining_limit_reason_counts),
        "starting_repos_with_files": starting_repos_ok,
        "starting_repos_failed_or_unavailable": starting_repos_failed,
        "failed_search_queries": search_failed_queries,
        "not_selected_relevant_repos_sample": not_selected_sample[:50],
        "all_relevant_repos_have_disposition": len({r.get("repo") for r in non_starting_groups} | {r.get("repo") for r in repositories if r.get("role") == "starting"}) >= len({it.get("full_name") for it in relevant_all}),
        "search_relevant_repos_with_disposition": len({it.get("full_name") for it in relevant_all} & {r.get("repo") for r in repositories}),
        "relevant_repo_disposition_total": len(non_starting_groups),
        "relevant_repo_disposition_note": "every relevant non-starting repo has status/disposition; partial_limited/not_processed are NOT counted as no_sources",
    }
    manifest = {
        "generated_at": utc_now(),
        "workspace": str(root.resolve()),
        "method": "Public anonymous GitHub repository search API cache, raw.githubusercontent.com/codeload tarballs, GitHub public tree/raw probe for large repos; no login/token/cookie; serial rate-limited requests with cache reuse.",
        "discovery_summary": summary,
        "licenses_note": "Upstream repository licenses recorded when exposed by GitHub search metadata or README; each source remains subject to its upstream license and site terms. No ownership claimed.",
        "repositories": repositories,
        "entries": entries,
    }
    reports = root / "reports"
    reports.mkdir(exist_ok=True)
    _atomic_write_json(reports / "upstream_manifest.json", manifest)
    (reports / "upstream_manifest.md").write_text(render_manifest_md(manifest), encoding="utf-8")
    return manifest


def render_manifest_md(m: dict) -> str:
    s = m["discovery_summary"]
    lines = ["# 上游发现清单", "",
             f"- 生成时间 (UTC): {m['generated_at']}",
             f"- 方法: {m['method']}", "",
             "## 发现统计", ""]
    for k, v in s.items():
        if k in ("failed_search_queries", "not_selected_relevant_repos_sample", "disposition_counts",
                 "remaining_not_processed_reason_counts"):
            continue
        lines.append(f"- {k}: {v}")
    lines.append(f"- disposition_counts: {json.dumps(s.get('disposition_counts') or {}, ensure_ascii=False)}")
    lines.append(f"- remaining_not_processed_reason_counts: {json.dumps(s.get('remaining_not_processed_reason_counts') or {}, ensure_ascii=False)}")
    if s.get("not_selected_relevant_repos_sample"):
        lines += ["", "## 未处理/截断仓库样例", ""]
        for x in s["not_selected_relevant_repos_sample"]:
            lines.append(f"- {x.get('repo')}: {x.get('reason')} (size_kb={x.get('size_kb')}, stars={x.get('stars')})")
    lines += ["", "## 仓库处置", "", "| 仓库 | 角色 | 处置 | 原因/备注 | 成功文件 | 候选数 | 剩余文件/字节 | 许可 |", "|---|---|---|---|---|---|---|---|"]
    for r in m.get("repositories", []):
        reason = r.get("disposition_reason") or r.get("error") or r.get("note") or ""
        rem = ""
        if r.get("remaining_files") is not None:
            rem = f"{r.get('remaining_files')}/{r.get('remaining_bytes')}"
        lines.append("| {} | {} | {} | {} | {} | {} | {} | {} |".format(
            r.get("repo"), r.get("role"), r.get("disposition") or r.get("status") or "ok",
            str(reason).replace("|", "/")[:120], r.get("files_ok", 0),
            r.get("candidates", 0), rem, r.get("license") or "见备注"))
    lines += ["", "## 文件条目", "", "| 仓库 | 文件 | 状态 | 数量 | 时间 (UTC) | URL/原因 |", "|---|---|---|---|---|---|"]
    for e in m.get("entries", []):
        extra = e.get("error") or e.get("note") or e.get("url")
        lines.append("| {} | {} | {} | {} | {} | {} |".format(
            e.get("repo"), e.get("file"), e.get("status"), e.get("candidate_count", 0),
            e.get("retrieved_at"), str(extra or "").replace("|", "/")[:160]))
    lines.append("")
    return "\n".join(lines)


def fetch_seeds(root: Path, refresh: bool) -> None:
    """Populate starting repositories on a fresh checkout without replacing a good cache on failure."""
    for spec in RAW_UPSTREAM_FILES:
        target = root / spec["cache"]
        if target.exists() and not refresh:
            continue
        r = http_request(spec["url"], max_bytes=64_000_000)
        try:
            payload = json.loads(r["body"].decode("utf-8-sig")) if r["ok"] and not r["truncated"] else None
        except (ValueError, UnicodeError):
            payload = None
        if not isinstance(payload, list) or not payload:
            print("Unavailable seed:", spec["repo"], spec["file"])
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(r["body"].removeprefix(b"\xef\xbb\xbf"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base-dir", default=str(ROOT))
    ap.add_argument("--refresh", action="store_true",
                    help="refresh GitHub search and rescan selected repos (default reuses all caches)")
    ap.add_argument("--incremental", action="store_true",
                    help="refresh search but reuse recent repo scans with the same upstream version")
    ap.add_argument("--scan-max-age-hours", type=float,
                    default=DEFAULT_SCAN_MAX_AGE_HOURS,
                    help="incremental repo scan cache expiry in hours")
    ap.add_argument("--max-new-repos", type=int, default=0,
                    help="optional cap on non-starting relevant repos to scan; 0 = no cap (default)")
    ap.add_argument("--max-relevant", type=int, default=0,
                    help="optional cap on relevant searches; 0 = no cap (default)")
    ap.add_argument("--search-sleep", type=float, default=7.0)
    ap.add_argument("--scan-workers", type=int, default=REPO_SCAN_WORKERS,
                    help="bounded concurrent repository scans (default 3; 1 = serial)")
    ap.add_argument("--skip-live", action="store_true",
                    help="do not perform live GitHub requests; use existing cache only")
    args = ap.parse_args(argv)
    if not args.skip_live:
        fetch_seeds(Path(args.base_dir), args.refresh)
    m = discover(args.base_dir, refresh=args.refresh, max_new_repos=args.max_new_repos,
                 max_relevant=args.max_relevant, search_sleep=args.search_sleep,
                 skip_live=args.skip_live, incremental=args.incremental,
                 scan_max_age_hours=args.scan_max_age_hours,
                 scan_workers=args.scan_workers)
    print(json.dumps(m["discovery_summary"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
