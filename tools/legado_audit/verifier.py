"""Rate-limited, anonymous book-source verifier (no JS execution, no content saved)."""
from __future__ import annotations

import hashlib
import http.client
import io
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .dom import HtmlParseError, parse_html
from .rules import (
    JsRuleError, Resource, RuleError, UnsupportedRule, build_url_request,
    detect_js_unsupported, eval_rule_list, eval_rule_text, eval_rule_values,
    eval_url_value, parse_explore,
)
from .sites import clean_url_for_request, split_url_list


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------- HTTP client ----------------

class _RecordingRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, tls):
        super().__init__()
        self.tls = tls

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            chain = getattr(self.tls, "redirects", None)
            if chain is not None:
                chain.append({
                    "status": int(code),
                    "from": req.full_url,
                    "to": urllib.parse.urljoin(req.full_url, newurl),
                    "from_host": urllib.parse.urlsplit(req.full_url).hostname or "",
                    "to_host": urllib.parse.urlsplit(urllib.parse.urljoin(req.full_url, newurl)).hostname or "",
                })
        except Exception:
            pass
        if not _is_public_url(urllib.parse.urljoin(req.full_url, newurl)):
            raise urllib.error.URLError("non-public redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def iri_to_uri(url: str) -> str:
    """Percent-encode non-ASCII URL characters (Chinese query/path) safely."""
    try:
        p = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    host = p.hostname or ""
    try:
        host_ascii = host.encode("idna").decode("ascii") if host else ""
    except Exception:
        host_ascii = host
    netloc = host_ascii
    if p.port is not None:
        netloc += f":{p.port}"
    if p.username or p.password:
        # Do not send credentials embedded in URLs.
        return ""
    path = urllib.parse.quote(p.path or "", safe="/:@!$&'()*+,;=-._~%")
    query = urllib.parse.quote(p.query or "", safe="=&?/:@!$'()*+,;%-._~")
    fragment = urllib.parse.quote(p.fragment or "", safe="=&?/:@!$'()*+,;%-._~")
    return urllib.parse.urlunsplit((p.scheme, netloc, path, query, fragment))


def _is_public_url(url: str) -> bool:
    try:
        p = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if p.scheme.lower() not in ("http", "https"):
        return False
    host = (p.hostname or "").strip().lower()
    if not host or p.username is not None or p.password is not None:
        return False
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return False
    except ValueError:
        pass
    return True


def _safe_headers(headers: dict | None) -> tuple[dict, list[str]]:
    out = {}
    stripped = []
    banned = {
        "cookie", "cookie2", "set-cookie", "authorization", "proxy-authorization",
        "token", "x-token", "x-auth-token", "x-access-token", "auth",
    }
    for k, v in (headers or {}).items():
        if v is None:
            continue
        lk = str(k).strip().lower()
        if lk in banned or "token" in lk or "cookie" in lk or "auth" in lk:
            stripped.append(str(k))
            continue
        out[str(k)] = str(v)
    return out, stripped


@dataclass
class FetchResult:
    ok: bool
    url: str
    final_url: str = ""
    status: int | None = None
    headers: dict = field(default_factory=dict)
    body: bytes = b""
    text: str = ""
    encoding: str = "utf-8"
    content_type: str = ""
    error: str = ""
    error_type: str = ""
    elapsed: float = 0.0
    attempts: int = 0
    redirects: list = field(default_factory=list)
    bytes_in: int = 0
    truncated: bool = False
    stripped_headers: list = field(default_factory=list)

    def resource(self, charset_hint: str | None = None) -> Resource:
        return Resource(
            self.final_url or self.url, self.status or 0, self.headers,
            body=self.body, text=self.text, encoding=self.encoding,
            content_type=self.content_type, charset_hint=charset_hint,
        )


class HostRateLimiter:
    """Per-host serial requests with a minimum spacing; global low concurrency."""
    def __init__(self, min_interval: float = 0.6):
        self.min_interval = max(0.0, float(min_interval))
        self._locks = {}
        self._next = {}
        self._guard = threading.Lock()

    def _get_lock(self, host: str):
        with self._guard:
            lock = self._locks.get(host)
            if lock is None:
                lock = threading.Lock()
                self._locks[host] = lock
                self._next[host] = 0.0
            return lock

    def acquire(self, url: str):
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        lock = self._get_lock(host)
        lock.acquire()
        try:
            now = time.monotonic()
            wait = self._next.get(host, 0.0) - now
            if wait > 0:
                time.sleep(min(wait, 30.0))
            self._next[host] = time.monotonic() + self.min_interval
        except Exception:
            lock.release()
            raise
        return lock


class HostCircuitBreaker:
    """Temporarily defer a host after consecutive network failures.

    The breaker is half-open after the cooldown: one probe is allowed; success
    resets the failure count, another network failure reopens the cooldown.
    """
    def __init__(self, failure_threshold: int = 3, cooldown_seconds: float = 60.0,
                 clock=None):
        self.failure_threshold = max(1, int(failure_threshold))
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._failures: dict[str, int] = {}
        self._deferred_until: dict[str, float] = {}

    @staticmethod
    def _host(url: str) -> str:
        return (urllib.parse.urlsplit(str(url or "")).hostname or "").lower()

    def allow(self, url: str) -> bool:
        host = self._host(url)
        if not host:
            return True
        with self._lock:
            until = self._deferred_until.get(host, 0.0)
            if until <= 0.0:
                return True
            return self._clock() >= until

    def record_success(self, url: str) -> None:
        host = self._host(url)
        if not host:
            return
        with self._lock:
            self._failures.pop(host, None)
            self._deferred_until.pop(host, None)

    def record_failure(self, url: str) -> None:
        host = self._host(url)
        if not host:
            return
        with self._lock:
            count = self._failures.get(host, 0) + 1
            self._failures[host] = count
            if count >= self.failure_threshold:
                self._deferred_until[host] = self._clock() + self.cooldown_seconds

    def deferred_remaining(self, url: str) -> float:
        host = self._host(url)
        if not host:
            return 0.0
        with self._lock:
            return max(0.0, self._deferred_until.get(host, 0.0) - self._clock())

    def failure_count(self, url: str) -> int:
        host = self._host(url)
        with self._lock:
            return int(self._failures.get(host, 0))


class HttpClient:
    def __init__(self, timeout: float = 8.0, max_retries: int = 1,
                 min_interval: float = 0.6, max_bytes: int = 4_000_000,
                 user_agent: str | None = None, limiter: HostRateLimiter | None = None,
                 circuit_breaker: HostCircuitBreaker | None = None,
                 failure_threshold: int = 3, failure_cooldown: float = 60.0):
        self.timeout = float(timeout)
        self.max_retries = int(max_retries)
        self.max_bytes = int(max_bytes)
        self.limiter = limiter if limiter is not None else HostRateLimiter(min_interval)
        self.circuit_breaker = (
            circuit_breaker if circuit_breaker is not None
            else HostCircuitBreaker(failure_threshold, failure_cooldown)
        )
        self.user_agent = user_agent or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        )
        try:
            import certifi  # optional; falls back to system store
            self.ssl_context = ssl.create_default_context(cafile=certifi.where())
        except Exception:
            self.ssl_context = ssl.create_default_context()
        self._tls = threading.local()
        self._opener = urllib.request.build_opener(
            _RecordingRedirectHandler(self._tls),
            urllib.request.HTTPSHandler(context=self.ssl_context),
        )
        self.request_count = 0
        self.error_count = 0
        self._stats_lock = threading.Lock()

    def fetch(self, url: str, method: str = "GET", body=None,
              headers: dict | None = None, charset_hint: str | None = None,
              timeout: float | None = None, max_retries: int | None = None) -> FetchResult:
        started = time.monotonic()
        url = clean_url_for_request(url)
        url = iri_to_uri(url)
        res = FetchResult(ok=False, url=url)
        if not url or not _is_public_url(url):
            res.error = "URL is not a public http(s) URL or is blocked"
            res.error_type = "invalid_url"
            return res
        safe, stripped = _safe_headers(headers)
        res.stripped_headers = stripped
        if "User-Agent" not in safe and "user-agent" not in street_lower(safe):
            safe["User-Agent"] = self.user_agent
        if isinstance(body, dict):
            body = urllib.parse.urlencode(body)
        if isinstance(body, str):
            enc = (charset_hint or "utf-8").lower()
            if enc in ("gb2312", "gbk"):
                enc = "gb18030"
            try:
                body_bytes = body.encode(enc)
            except Exception:
                body_bytes = body.encode("utf-8")
            if "Content-Type" not in safe and "content-type" not in street_lower(safe):
                safe["Content-Type"] = "application/x-www-form-urlencoded"
        elif isinstance(body, bytes):
            body_bytes = body
        else:
            body_bytes = None
        method = (method or "GET").upper()
        retries = self.max_retries if max_retries is None else int(max_retries)
        attempts = 0
        timeout = self.timeout if timeout is None else float(timeout)
        if not self.circuit_breaker.allow(url):
            res.elapsed = round(time.monotonic() - started, 3)
            res.error = "host temporarily deferred after consecutive network failures"
            res.error_type = "host_deferred"
            res.stripped_headers = stripped
            return res
        final_error = ""
        error_type = ""
        last_status = None
        last_headers = {}
        last_body = b""
        last_final = url
        last_redirects = []
        while attempts <= retries:
            attempts += 1
            if method == "GET":
                body_bytes = None
            req = urllib.request.Request(url, data=body_bytes, method=method,
                                         headers=safe)
            self._tls.redirects = []
            lock = self.limiter.acquire(url)
            try:
                # Re-check after serialization so only one probe passes a
                # just-closed half-open host while concurrent callers queue.
                if not self.circuit_breaker.allow(url):
                    res.elapsed = round(time.monotonic() - started, 3)
                    res.error = "host temporarily deferred after consecutive network failures"
                    res.error_type = "host_deferred"
                    res.stripped_headers = stripped
                    return res
                with self._stats_lock:
                    self.request_count += 1
                with self._opener.open(req, timeout=timeout) as resp:
                    raw = resp.read(self.max_bytes + 1)
                    truncated = len(raw) > self.max_bytes
                    if truncated:
                        raw = raw[:self.max_bytes]
                    hdrs = {k.lower(): v for k, v in resp.headers.items()}
                    ct = hdrs.get("content-type", "")
                    from .rules import decode_bytes
                    text, enc = decode_bytes(raw, ct, charset_hint)
                    res = FetchResult(
                        ok=True, url=url, final_url=resp.geturl(), status=resp.status,
                        headers=hdrs, body=raw, text=text, encoding=enc,
                        content_type=ct, elapsed=time.monotonic() - started,
                        attempts=attempts, redirects=list(getattr(self._tls, "redirects", [])),
                        bytes_in=len(raw), truncated=truncated, stripped_headers=stripped,
                    )
                    self.circuit_breaker.record_success(url)
                    return res
            except urllib.error.HTTPError as e:
                self.circuit_breaker.record_success(url)
                last_status = e.code
                last_headers = {k.lower(): v for k, v in (e.headers or {}).items()}
                last_final = getattr(e, "url", url) or url
                last_redirects = list(getattr(self._tls, "redirects", []))
                try:
                    raw = e.read(self.max_bytes + 1)
                except Exception:
                    raw = b""
                truncated = len(raw) > self.max_bytes
                last_body = raw[:self.max_bytes]
                ct = last_headers.get("content-type", "")
                from .rules import decode_bytes
                text, enc = decode_bytes(last_body, ct, charset_hint)
                res = FetchResult(
                    ok=False, url=url, final_url=last_final, status=e.code,
                    headers=last_headers, body=last_body, text=text, encoding=enc,
                    content_type=ct, error=f"HTTP {e.code}", error_type="http_error",
                    elapsed=time.monotonic() - started, attempts=attempts,
                    redirects=last_redirects, bytes_in=len(last_body),
                    truncated=truncated, stripped_headers=stripped,
                )
                # Retry only transient server/rate-limit statuses.
                if e.code in (429, 500, 502, 503, 504) and attempts <= retries:
                    retry_after = last_headers.get("retry-after", "")
                    wait = 1.0
                    try:
                        wait = min(5.0, max(0.5, float(retry_after)))
                    except Exception:
                        pass
                    time.sleep(wait)
                    continue
                last_error = f"HTTP {e.code}"
                error_type = "http_429" if e.code == 429 else "http_error"
                break
            except (urllib.error.URLError, socket.timeout, TimeoutError,
                    ConnectionError, http.client.HTTPException, OSError, ssl.SSLError) as e:
                last_error = str(getattr(e, "reason", e))
                error_type = "timeout" if ("timed out" in last_error.lower() or isinstance(e, (socket.timeout, TimeoutError))) else "network"
                last_final = url
                last_redirects = list(getattr(self._tls, "redirects", []))
                if attempts <= retries:
                    time.sleep(0.8 * attempts)
                    continue
                self.circuit_breaker.record_failure(url)
                break
            finally:
                try:
                    lock.release()
                except Exception:
                    pass
        with self._stats_lock:
            self.error_count += 1
        return FetchResult(
            ok=False, url=url, final_url=last_final, status=last_status,
            headers=last_headers, body=last_body, error=last_error,
            error_type=error_type or "network", elapsed=time.monotonic() - started,
            attempts=attempts, redirects=last_redirects, bytes_in=len(last_body),
            stripped_headers=stripped,
        )


def street_lower(d: dict) -> set:
    return {str(k).lower() for k in d}


# ---------------- content validation ----------------

PAYWALL_RE = re.compile(
    r"(?:本章|该章|此章|后续|完整|最新章节).{0,8}(?:付费|VIP|收费|订购|购买|解锁)"
    r"|(?:付费|VIP).{0,6}(?:章节|专享|内容|阅读|订阅)"
    r"|购买.{0,8}(?:本章|后续|完整|阅读|章节)"
    r"|订阅.{0,6}(?:本章|继续|阅读|章节)"
    r"|余额不足|充值.{0,4}(?:阅读|继续|订阅|章节)"
    r"|(?:请|需要).{0,8}(?:登录|注册|付费|购买).{0,8}(?:阅读|查看|继续|解锁)?"
    r"|登录.{0,4}(?:后|即可).{0,4}(?:阅读|查看)"
    r"|章节内容已隐藏|内容已隐藏|内容加载中|请开启.{0,8}(?:JavaScript|JS)"
    r"|防盗章|防盗内容",
    re.I,
)
TRIAL_RE = re.compile(
    r"试读.{0,8}(?:结束|完毕|到这里|止)|免费试读|试看.{0,4}(?:结束|完毕)"
    r"|本章.{0,4}试读|仅.{0,4}试读|试读章节",
    re.I,
)
ANNOUNCE_RE = re.compile(
    r"站点公告|本站公告|网站公告|公告[:：]|最新网址|发布页|请记住本站|收藏本站"
    r"|防止失联|域名变更|服务器维护|数据迁移|正在维护|暂停服务|内容正在加载"
    r"|加载失败|Error\s*404|Not Found",
    re.I,
)


def strip_markup(text: str) -> str:
    if not text:
        return ""
    if "<" in text and ">" in text:
        text = parse_html(text).raw_text()
    text = re.sub(r"<script\b.*?</script>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<style\b.*?</style>", " ", text, flags=re.I | re.S)
    return text


def normalize_content_text(text: str) -> str:
    t = strip_markup(text or "")
    t = t.replace("\u3000", " ").replace("\xa0", " ")
    t = re.sub(r"[ \t\r\f\v]+", " ", t)
    t = re.sub(r"\n\s*\n+", "\n", t)
    return t.strip()


def classify_content(text: str, min_chars: int = 300, min_cjk: int = 80) -> dict:
    """Classify extracted chapter text without retaining it."""
    norm = normalize_content_text(text)
    compact = re.sub(r"\s+", "", norm)
    chars = len(compact)
    cjk = len(re.findall(r"[\u4e00-\u9fff]", norm))
    alnum = len(re.findall(r"[A-Za-z0-9]", norm))
    ratio = round((cjk + alnum) / max(1, chars), 3)
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()
    base = {
        "chars": chars, "cjk": cjk, "alnum": alnum, "text_ratio": ratio,
        "sha256": digest,
    }
    compact_sample = compact[:20000]
    if not compact:
        return {**base, "ok": False, "reason": "empty_shell", "category": "empty_shell", "detail": "empty content"}
    if TRIAL_RE.search(compact_sample):
        return {**base, "ok": False, "reason": "content_trial", "category": "trial", "detail": "trial/preview marker in content"}
    if PAYWALL_RE.search(compact_sample):
        return {**base, "ok": False, "reason": "content_paywall", "category": "paywall", "detail": "paywall/login marker in content"}
    if chars < min_chars:
        if ANNOUNCE_RE.search(compact_sample):
            return {**base, "ok": False, "reason": "content_announcement", "category": "empty_shell", "detail": "short announcement/maintenance page"}
        return {**base, "ok": False, "reason": "content_too_short", "category": "empty_shell", "detail": f"chars {chars} < {min_chars}"}
    if cjk < min_cjk:
        return {**base, "ok": False, "reason": "content_non_text", "category": "empty_shell", "detail": f"cjk {cjk} < {min_cjk}"}
    if ratio < 0.35:
        return {**base, "ok": False, "reason": "content_non_text", "category": "empty_shell", "detail": f"text ratio {ratio} too low"}
    if ANNOUNCE_RE.search(compact_sample) and chars < max(min_chars * 2, 800):
        return {**base, "ok": False, "reason": "content_announcement", "category": "empty_shell", "detail": "announcement/maintenance wording dominates short content"}
    return {**base, "ok": True, "reason": "ok", "category": "ok", "detail": "valid text"}


def select_sample_indices(chapter_count: int) -> list[int]:
    """Legacy standard: choose an early chapter and a late chapter near the end."""
    if chapter_count <= 0:
        return []
    if chapter_count == 1:
        return [0]
    early = 0
    late = max(1, int((chapter_count - 1) * 0.8))
    if late >= chapter_count:
        late = chapter_count - 1
    if late <= early:
        late = chapter_count - 1
    return [early, late]


def select_random_chapter_index(chapter_count: int, seed: str, source_key: str) -> int:
    """New lightweight standard: one reproducible random chapter per source.

    The index depends only on the frozen seed, the source key and the TOC
    chapter count, so replays of the same snapshot select the same chapter.
    No untrusted source code is executed.
    """
    if chapter_count <= 0:
        return -1
    if chapter_count == 1:
        return 0
    key = hashlib.sha256(f"{seed}|{source_key}".encode("utf-8")).hexdigest()
    return int(key[:16], 16) % int(chapter_count)


def source_identity_digest(source: dict) -> str:
    """Stable digest of a source's identity and declarative rules (no JS run)."""
    raw = json.dumps(source, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# ---------------- source verifier ----------------

@dataclass
class VerifyConfig:
    timeout: float = 8.0
    max_retries: int = 1
    host_min_interval: float = 0.6
    max_bytes: int = 4_000_000
    min_content_chars: int = 300
    min_content_cjk: int = 80
    keywords: tuple = ("剑", "我")
    max_toc_pages: int = 3
    max_content_pages: int = 3
    max_search_keywords: int = 2
    failure_threshold: int = 3
    failure_cooldown: float = 60.0
    sampling_mode: str = "legacy_early_late"
    sampling_seed: str = "20261224"


def _extract_header_field(source: dict) -> dict:
    h = source.get("header")
    if isinstance(h, dict):
        return h
    if isinstance(h, str) and h.strip():
        try:
            d = json.loads(h)
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {}


def _extract_charset_from_rule(rule: str) -> str | None:
    try:
        from .rules import split_rule_options
        _, opts = split_rule_options(rule)
        if isinstance(opts, dict) and opts.get("charset"):
            return str(opts.get("charset"))
    except Exception:
        pass
    return None


def _attach_step(result: dict, step: str, data: dict | None = None, **kwargs):
    d = dict(data or {})
    d.update(kwargs)
    result.setdefault("steps", {})[step] = d


def pre_screen_source(source: dict) -> dict | None:
    """Static checks shared by pipeline and verifier; no network access."""
    if not isinstance(source, dict):
        return {"status": "failed", "category": "other", "reason_code": "invalid_source",
                "reason": "source is not a JSON object"}
    name = str(source.get("bookSourceName", "") or "").strip()
    base_url = str(source.get("bookSourceUrl", "") or "").strip()
    if not name or not base_url:
        return {"status": "failed", "category": "other", "reason_code": "missing_fields",
                "reason": "missing bookSourceName or bookSourceUrl"}
    btype = source.get("bookSourceType", 0)
    if btype not in (0, "0", None):
        return {"status": "failed", "category": "other", "reason_code": "non_text_type",
                "reason": f"bookSourceType={btype!r} is not text"}
    urls = split_url_list(base_url)
    check_url = clean_url_for_request(urls[0] if urls else base_url)
    if not _is_public_url(check_url):
        return {"status": "failed", "category": "other", "reason_code": "invalid_url",
                "reason": "bookSourceUrl is not a public http(s) URL"}
    js_reason = detect_js_unsupported(source)
    if js_reason:
        return {"status": "unsupported", "category": "js_unsupported",
                "reason_code": "js_unsupported", "reason": js_reason}
    if not isinstance(source.get("ruleToc"), dict) or not (source.get("ruleToc") or {}).get("chapterList"):
        return {"status": "failed", "category": "other", "reason_code": "missing_rule",
                "reason": "ruleToc.chapterList is missing"}
    if not isinstance(source.get("ruleContent"), dict) or not (source.get("ruleContent") or {}).get("content"):
        return {"status": "failed", "category": "other", "reason_code": "missing_rule",
                "reason": "ruleContent.content is missing"}
    rule_info = source.get("ruleBookInfo") if isinstance(source.get("ruleBookInfo"), dict) else {}
    init = rule_info.get("init")
    if init and (not isinstance(init, str) or not re.fullmatch(
            r"(?:@?(?:css|json|xpath):)?[\w$./#\-\[\] @]+", init, re.I)):
        return {"status": "unsupported", "category": "unsupported",
                "reason_code": "unsupported_rule", "reason": "ruleBookInfo.init is unsupported"}
    if not source.get("searchUrl") and not source.get("exploreUrl"):
        return {"status": "failed", "category": "other", "reason_code": "missing_rule",
                "reason": "no searchUrl/exploreUrl"}
    return None


class Verifier:
    def __init__(self, config: VerifyConfig | None = None, http_client: HttpClient | None = None):
        self.config = config or VerifyConfig()
        self.http = http_client or HttpClient(
            timeout=self.config.timeout,
            max_retries=self.config.max_retries,
            min_interval=self.config.host_min_interval,
            max_bytes=self.config.max_bytes,
            failure_threshold=self.config.failure_threshold,
            failure_cooldown=self.config.failure_cooldown,
        )

    def verify(self, source: dict, source_id: str = "", source_meta: dict | None = None) -> dict:
        started_at = utc_now()
        t0 = time.monotonic()
        meta = dict(source_meta or {})
        name = str(source.get("bookSourceName", "") or "")
        base_url = str(source.get("bookSourceUrl", "") or "").strip()
        result = {
            "candidate_id": source_id,
            "name": name,
            "bookSourceUrl": base_url,
            "source_repo": meta.get("repo"),
            "source_file": meta.get("file"),
            "source_url": meta.get("url"),
            "source_license": meta.get("license"),
            "started_at": started_at,
            "elapsed_sec": 0.0,
            "status": "failed",
            "category": "other",
            "reason_code": "",
            "reason": "",
            "access_path": None,
            "steps": {},
            "evidence": {},
            "http_stats": {},
        }
        req_before = getattr(self.http, "request_count", 0)
        err_before = getattr(self.http, "error_count", 0)
        state = {"unsupported_seen": None, "internal_error": None, "keywords_tried": [], "redirects": [], "stripped_headers": []}

        def finish(status: str, category: str, reason_code: str, reason: str = ""):
            if state.get("internal_error"):
                # A broad internal catch is never masked by later successful
                # steps or another search keyword; preserve the batch and let
                # the caller fail the source/batch as internal_exception.
                original_internal = reason_code == "verifier_error"
                status = "failed"
                category = "other"
                reason_code = "verifier_error"
                reason = reason if original_internal and reason else state["internal_error"]
                result["error_kind"] = "internal_exception"
            result["status"] = status
            result["category"] = category
            result["reason_code"] = reason_code
            result["reason"] = reason or reason_code
            result["elapsed_sec"] = round(time.monotonic() - t0, 3)
            result["http_stats"] = {
                "requests": getattr(self.http, "request_count", 0) - req_before,
                "errors": getattr(self.http, "error_count", 0) - err_before,
            }
            result["evidence"]["redirects"] = state["redirects"]
            if state["stripped_headers"]:
                result["evidence"]["stripped_sensitive_headers"] = sorted(set(state["stripped_headers"]))
            return result

        # Static validation: never execute source-supplied JS.
        screen = pre_screen_source(source)
        if screen is not None:
            return finish(screen["status"], screen["category"], screen["reason_code"], screen["reason"])

        base_header = _extract_header_field(source)

        def call_fetch(req, step_name: str):
            headers = dict(base_header)
            headers.update(req.get("headers") or {})
            fr = self.http.fetch(
                req["url"], method=req.get("method", "GET"), body=req.get("body"),
                headers=headers, charset_hint=req.get("charset"),
                timeout=self.config.timeout, max_retries=self.config.max_retries,
            )
            for rd in fr.redirects:
                state["redirects"].append({
                    "from_host": rd.get("from_host"), "to_host": rd.get("to_host"),
                    "status": rd.get("status"),
                })
            if fr.stripped_headers:
                state["stripped_headers"].extend(fr.stripped_headers)
            return fr

        def record_fetch_failure(step_name: str, fr):
            cat = "network"
            code = fr.error_type or "network"
            if fr.error_type == "http_error" or (fr.status and fr.status >= 400):
                if fr.status in (403, 429, 451, 503):
                    code = f"http_{fr.status}"
                else:
                    code = f"http_{fr.status}" if fr.status else "http_error"
            _attach_step(result, step_name, {
                "status": "error", "error_type": fr.error_type,
                "http_status": fr.status, "error": (fr.error or "")[:200],
                "final_url": fr.final_url, "elapsed": round(fr.elapsed, 3),
            })
            return cat, code

        # -------- Step 1: search or explore --------
        rule_search = source.get("ruleSearch") if isinstance(source.get("ruleSearch"), dict) else {}
        rule_explore = source.get("ruleExplore") if isinstance(source.get("ruleExplore"), dict) else {}
        search_url = source.get("searchUrl") or ""
        book = None
        access_path = None
        search_failures = []
        search_unsupported = None

        def parse_book_items(resource: Resource, rules: dict, path: str):
            list_rule = rules.get("bookList")
            if not list_rule:
                return None, ("parse", "bookList_missing", "bookList rule missing")
            items = eval_rule_list(list_rule, resource)
            if not items:
                return None, ("parse", "search_empty", "bookList returned no items")
            picked = []
            for item in items[:8]:
                name_rule = rules.get("name") or ""
                bookurl_rule = rules.get("bookUrl") or ""
                if not name_rule or not bookurl_rule:
                    return None, ("parse", "rule_missing", "name or bookUrl rule missing")
                title = eval_rule_text(name_rule, resource, item=item, first=True)
                bookurl = eval_url_value(bookurl_rule, resource, item=item,
                                         absolute_base=resource.url)
                author = eval_rule_text(rules.get("author") or "", resource, item=item,
                                        first=True) if rules.get("author") else ""
                if title and bookurl:
                    picked.append({"title": title[:200], "author": author[:200],
                                   "book_url": bookurl, "item": item})
                    break
            if not picked:
                return None, ("parse", "fields_empty", "bookList items did not yield name/bookUrl")
            return picked[0], None

        lightweight_mode = self.config.sampling_mode == "random_one"
        if lightweight_mode and (not search_url or not rule_search.get("bookList")):
            # Lightweight production standard requires a real search entry; an
            # explore/discovery list is not an accepted substitute.  Sources
            # without search capability remain explicitly pending review.
            return finish("unsupported", "unsupported", "search_capability_missing",
                          "searchUrl or ruleSearch.bookList is missing for lightweight validation")

        # Try search first when available.
        if search_url and rule_search.get("bookList"):
            keywords = []
            ck = rule_search.get("checkKeyWord")
            if isinstance(ck, str) and ck.strip() and "{{" not in ck and len(ck.strip()) <= 30:
                keywords.append(ck.strip())
            for kw in self.config.keywords:
                if kw not in keywords:
                    keywords.append(kw)
            keywords = keywords[: self.config.max_search_keywords]
            for kw in keywords:
                state["keywords_tried"].append(kw)
                try:
                    req = build_url_request(search_url, base_url, key=kw, page=1)
                    fr = call_fetch(req, "search")
                    if not fr.ok:
                        cat, code = record_fetch_failure("search", fr)
                        search_failures.append((cat, code, fr.error))
                        if code in ("network","timeout","http_403","http_429","http_503"):
                            break
                        continue
                    res = fr.resource(charset_hint=req.get("charset"))
                    item, err = parse_book_items(res, rule_search, "search")
                    if item:
                        _attach_step(result, "search", {
                            "status": "ok", "url": req["url"], "http_status": fr.status,
                            "final_url": fr.final_url, "keyword": kw,
                            "elapsed": round(fr.elapsed, 3),
                            "candidate_title": item["title"],
                        })
                        book = item
                        access_path = "search"
                        break
                    cat, code, detail = err
                    _attach_step(result, "search", {
                        "status": "failed", "url": req["url"], "keyword": kw,
                        "http_status": fr.status, "error": code,
                    })
                    search_failures.append((cat, code, detail))
                except HtmlParseError as e:
                    search_failures.append(("input", "input_parse_error", str(e)))
                    _attach_step(result, "search", {"status": "failed", "error": str(e)[:200], "keyword": kw})
                    break
                except JsRuleError as e:
                    search_unsupported = ("js_unsupported", str(e)); break
                except UnsupportedRule as e:
                    search_unsupported = ("unsupported_rule", str(e)); break
                except RuleError as e:
                    search_failures.append(("parse", "rule_error", str(e)))
                    _attach_step(result, "search", {"status": "failed", "error": str(e)[:200], "keyword": kw})
                except Exception as e:
                    state["internal_error"] = repr(e)[:200]
                    search_failures.append(("other", "verifier_error", repr(e)[:200]))
                    _attach_step(result, "search", {"status": "failed", "error": repr(e)[:200], "keyword": kw})
            if search_unsupported:
                state["unsupported_seen"] = search_unsupported

        # Legacy standard may fall back to explore; lightweight standard must
        # prove a valid search result and never substitutes a discovery page.
        if (not lightweight_mode and book is None and
                source.get("exploreUrl") and rule_explore.get("bookList")):
            entries = parse_explore(str(source.get("exploreUrl")))
            tried = 0
            for entry in entries:
                if tried >= 2:
                    break
                raw_url = entry.get("url") if isinstance(entry, dict) else None
                if not raw_url:
                    continue
                tried += 1
                try:
                    req = build_url_request(str(raw_url), base_url, key=None, page=1)
                    fr = call_fetch(req, "explore")
                    if not fr.ok:
                        cat, code = record_fetch_failure("explore", fr)
                        search_failures.append((cat, code, fr.error))
                        continue
                    res = fr.resource(charset_hint=req.get("charset"))
                    item, err = parse_book_items(res, rule_explore, "explore")
                    if item:
                        _attach_step(result, "explore", {
                            "status": "ok", "url": req["url"], "http_status": fr.status,
                            "final_url": fr.final_url, "title": entry.get("title"),
                            "elapsed": round(fr.elapsed, 3),
                            "candidate_title": item["title"],
                        })
                        book = item
                        access_path = "explore"
                        break
                    cat, code, detail = err
                    _attach_step(result, "explore", {
                        "status": "failed", "url": req["url"], "http_status": fr.status,
                        "error": code,
                    })
                    search_failures.append((cat, code, detail))
                except HtmlParseError as e:
                    search_failures.append(("input", "input_parse_error", str(e)))
                    _attach_step(result, "explore", {"status": "failed", "error": str(e)[:200]})
                    break
                except JsRuleError as e:
                    state["unsupported_seen"] = ("js_unsupported", str(e)); break
                except UnsupportedRule as e:
                    state["unsupported_seen"] = ("unsupported_rule", str(e)); break
                except RuleError as e:
                    search_failures.append(("parse", "rule_error", str(e)))
                    _attach_step(result, "explore", {"status": "failed", "error": str(e)[:200]})
                except Exception as e:
                    state["internal_error"] = repr(e)[:200]
                    search_failures.append(("other", "verifier_error", repr(e)[:200]))
                    _attach_step(result, "explore", {"status": "failed", "error": repr(e)[:200]})

        if book is None:
            if search_unsupported:
                cat, reason = search_unsupported
                return finish("unsupported", "unsupported" if cat == "unsupported_rule" else "js_unsupported",
                              cat, reason)
            if not search_url and not source.get("exploreUrl"):
                return finish("failed", "other", "missing_rule", "no searchUrl/exploreUrl")
            if search_failures:
                input_fail = [f for f in search_failures if f[1] == "input_parse_error"]
                if input_fail:
                    return finish("unsupported", "unsupported", "input_parse_error", input_fail[-1][2])
                # Prefer the most informative failure category.
                net = [f for f in search_failures if f[0] == "network"]
                parse = [f for f in search_failures if f[0] == "parse"]
                if parse and not net:
                    return finish("failed", "parse", parse[-1][1], parse[-1][2])
                if net:
                    return finish("failed", "network", net[-1][1], net[-1][2])
                return finish("failed", search_failures[-1][0], search_failures[-1][1], search_failures[-1][2])
            return finish("failed", "parse", "search_empty", "no book result from search/explore")

        if search_unsupported:
            # A critical path used an unsupported rule; do not present it as fully verified.
            cat, reason = search_unsupported
            return finish("unsupported", "unsupported" if cat == "unsupported_rule" else "js_unsupported",
                          cat, reason)

        result["access_path"] = access_path
        result["evidence"]["keyword"] = state["keywords_tried"][-1] if access_path == "search" and state["keywords_tried"] else None
        result["evidence"]["search_title"] = book.get("title")
        result["evidence"]["search_author"] = book.get("author")
        book_url = book["book_url"]

        # -------- Step 2: book detail --------
        rule_info = source.get("ruleBookInfo") if isinstance(source.get("ruleBookInfo"), dict) else {}
        try:
            fr = self.http.fetch(book_url, headers=base_header, timeout=self.config.timeout,
                                 max_retries=self.config.max_retries)
            for rd in fr.redirects:
                state["redirects"].append({"from_host": rd.get("from_host"), "to_host": rd.get("to_host"), "status": rd.get("status")})
            result["evidence"]["book_url"] = fr.final_url or book_url
            if not fr.ok:
                cat, code = record_fetch_failure("detail", fr)
                return finish("failed", cat, code, fr.error or "detail fetch failed")
            detail_res = fr.resource()
            detail_item = None
            if rule_info.get("init"):
                init = rule_info["init"].strip()
                if detail_res.looks_json() and re.fullmatch(r"[\w.]+", init):
                    init = "$." + init
                nodes = eval_rule_list(init, detail_res)
                if not nodes:
                    return finish("failed", "parse", "empty_init", "empty book detail selector")
                detail_item = nodes[0]
            detail_name = eval_rule_text(rule_info.get("name") or "", detail_res, item=detail_item, first=True) if rule_info.get("name") else ""
            detail_author = eval_rule_text(rule_info.get("author") or "", detail_res, item=detail_item, first=True) if rule_info.get("author") else ""
            if not detail_name:
                detail_name = book.get("title", "")
            if not detail_author:
                detail_author = book.get("author", "")
            if not detail_name:
                _attach_step(result, "detail", {"status": "failed", "url": fr.final_url, "http_status": fr.status})
                return finish("failed", "parse", "detail_missing_name", "book detail name is empty")
            if not detail_author:
                _attach_step(result, "detail", {"status": "failed", "url": fr.final_url, "http_status": fr.status})
                return finish("failed", "parse", "detail_missing_author", "book detail author is empty")
            toc_rule = rule_info.get("tocUrl") or ""
            toc_url = eval_url_value(toc_rule, detail_res, item=detail_item, absolute_base=detail_res.url) if toc_rule else ""
            if not toc_url:
                toc_url = book_url
            result["evidence"]["book_title"] = detail_name[:200]
            result["evidence"]["author"] = detail_author[:200]
            result["evidence"]["toc_url"] = toc_url
            _attach_step(result, "detail", {
                "status": "ok", "url": book_url, "http_status": fr.status,
                "final_url": fr.final_url, "title": detail_name[:120],
                "author": detail_author[:80], "elapsed": round(fr.elapsed, 3),
            })
        except HtmlParseError as e:
            _attach_step(result, "detail", {"status": "failed", "error": str(e)[:200]})
            return finish("unsupported", "unsupported", "input_parse_error", str(e))
        except JsRuleError as e:
            return finish("unsupported", "js_unsupported", "js_unsupported", str(e))
        except UnsupportedRule as e:
            return finish("unsupported", "unsupported", "unsupported_rule", str(e))
        except RuleError as e:
            _attach_step(result, "detail", {"status": "failed", "error": str(e)[:200]})
            return finish("failed", "parse", "detail_parse_error", str(e))
        except Exception as e:
            state["internal_error"] = repr(e)[:200]
            _attach_step(result, "detail", {"status": "failed", "error": repr(e)[:200]})
            return finish("failed", "other", "verifier_error", repr(e)[:200])

        # -------- Step 3: table of contents --------
        rule_toc = source.get("ruleToc") if isinstance(source.get("ruleToc"), dict) else {}
        try:
            fr = self.http.fetch(toc_url, headers=base_header, timeout=self.config.timeout,
                                 max_retries=self.config.max_retries)
            for rd in fr.redirects:
                state["redirects"].append({"from_host": rd.get("from_host"), "to_host": rd.get("to_host"), "status": rd.get("status")})
            if not fr.ok:
                cat, code = record_fetch_failure("toc", fr)
                return finish("failed", cat, code, fr.error or "toc fetch failed")
            toc_res = fr.resource()
            chapters = []
            seen_urls = set()

            def collect_chapters(res: Resource):
                items = eval_rule_list(rule_toc.get("chapterList") or "", res)
                for item in items:
                    cname = eval_rule_text(rule_toc.get("chapterName") or "", res, item=item, first=True) if rule_toc.get("chapterName") else ""
                    if rule_toc.get("chapterUrl"):
                        curl = eval_url_value(rule_toc.get("chapterUrl"), res, item=item, absolute_base=res.url)
                    else:
                        curl = ""
                    if not cname and not curl:
                        continue
                    if not curl:
                        # volume headings / separators without URL
                        continue
                    if not cname:
                        cname = "(untitled)"
                    if curl in seen_urls:
                        continue
                    seen_urls.add(curl)
                    chapters.append({"index": len(chapters), "name": cname[:200], "url": curl})

            collect_chapters(toc_res)
            extra_pages = 0
            next_rule = rule_toc.get("nextTocUrl") or ""
            visited_toc = {fr.final_url or toc_url}
            while next_rule and extra_pages < self.config.max_toc_pages - 1:
                try:
                    nxt = eval_url_value(str(next_rule), toc_res, absolute_base=toc_res.url)
                except UnsupportedRule as e:
                    return finish("unsupported", "unsupported", "unsupported_rule", f"nextTocUrl: {e}")
                if not nxt or nxt in visited_toc:
                    break
                visited_toc.add(nxt)
                fr2 = self.http.fetch(nxt, headers=base_header, timeout=self.config.timeout,
                                      max_retries=self.config.max_retries)
                for rd in fr2.redirects:
                    state["redirects"].append({"from_host": rd.get("from_host"), "to_host": rd.get("to_host"), "status": rd.get("status")})
                if not fr2.ok:
                    break
                toc_res = fr2.resource()
                collect_chapters(toc_res)
                extra_pages += 1
            if len(chapters) < 2:
                _attach_step(result, "toc", {
                    "status": "failed", "url": toc_url, "http_status": fr.status,
                    "chapter_count": len(chapters), "error": "too_few_chapters",
                })
                return finish("failed", "parse", "toc_too_few_chapters",
                              f"only {len(chapters)} usable chapters found")
            result["evidence"]["chapter_count"] = len(chapters)
            result["evidence"]["toc_extra_pages"] = extra_pages
            _attach_step(result, "toc", {
                "status": "ok", "url": toc_url, "http_status": fr.status,
                "final_url": fr.final_url, "chapter_count": len(chapters),
                "sample_chapter_names": [c["name"][:80] for c in chapters[:2] + chapters[-1:]],
                "elapsed": round(fr.elapsed, 3),
            })
        except HtmlParseError as e:
            _attach_step(result, "toc", {"status": "failed", "error": str(e)[:200]})
            return finish("unsupported", "unsupported", "input_parse_error", str(e))
        except JsRuleError as e:
            return finish("unsupported", "js_unsupported", "js_unsupported", str(e))
        except UnsupportedRule as e:
            return finish("unsupported", "unsupported", "unsupported_rule", str(e))
        except RuleError as e:
            _attach_step(result, "toc", {"status": "failed", "error": str(e)[:200]})
            return finish("failed", "parse", "toc_parse_error", str(e))
        except Exception as e:
            state["internal_error"] = repr(e)[:200]
            _attach_step(result, "toc", {"status": "failed", "error": repr(e)[:200]})
            return finish("failed", "other", "verifier_error", repr(e)[:200])

        # -------- Step 4: content (early + late chapters) --------
        rule_content = source.get("ruleContent") if isinstance(source.get("ruleContent"), dict) else {}
        content_rule = rule_content.get("content") or ""
        next_content_rule = rule_content.get("nextContentUrl") or ""
        replace_regex = rule_content.get("replaceRegex") or ""
        samples = []

        def fetch_chapter(ch: dict) -> tuple[str, dict]:
            fr = self.http.fetch(ch["url"], headers=base_header, timeout=self.config.timeout,
                                 max_retries=self.config.max_retries)
            for rd in fr.redirects:
                state["redirects"].append({"from_host": rd.get("from_host"), "to_host": rd.get("to_host"), "status": rd.get("status")})
            if not fr.ok:
                return "", {"status": "error", "http_status": fr.status,
                            "error_type": fr.error_type, "error": (fr.error or "")[:160],
                            "url": ch["url"]}
            res = fr.resource()
            vals = eval_rule_values(content_rule, res)
            text = "\n".join(v for v in vals if v)
            pages = 1
            if next_content_rule:
                visited = {fr.final_url or ch["url"]}
                cur_res = res
                while pages < self.config.max_content_pages:
                    try:
                        nxt = eval_url_value(str(next_content_rule), cur_res,
                                             absolute_base=cur_res.url)
                    except UnsupportedRule:
                        raise
                    if not nxt or nxt in visited:
                        break
                    visited.add(nxt)
                    fr2 = self.http.fetch(nxt, headers=base_header,
                                          timeout=self.config.timeout,
                                          max_retries=self.config.max_retries)
                    for rd in fr2.redirects:
                        state["redirects"].append({"from_host": rd.get("from_host"), "to_host": rd.get("to_host"), "status": rd.get("status")})
                    if not fr2.ok:
                        break
                    cur_res = fr2.resource()
                    vals2 = eval_rule_values(content_rule, cur_res)
                    text += "\n" + "\n".join(v for v in vals2 if v)
                    pages += 1
            if replace_regex:
                try:
                    text = _apply_content_replace(text, str(replace_regex))
                except UnsupportedRule:
                    raise
                except re.error as ex:
                    raise UnsupportedRule("invalid replacement pattern") from ex
            verdict = classify_content(text, self.config.min_content_chars, self.config.min_content_cjk)
            verdict["pages"] = pages
            return text, {"status": "ok" if verdict["ok"] else "invalid",
                          "http_status": fr.status, "final_url": fr.final_url,
                          "pages": pages, **verdict}

        try:
            if self.config.sampling_mode == "random_one":
                source_key = source_identity_digest(source)
                sampled = select_random_chapter_index(
                    len(chapters), self.config.sampling_seed, source_key
                )
                indices = [sampled] if sampled >= 0 else []
                result["evidence"]["sampling"] = {
                    "mode": "random_one",
                    "seed": self.config.sampling_seed,
                    "source_key_sha256": source_key,
                    "chapter_count": len(chapters),
                    "index": sampled,
                    "algorithm": "sha256(seed|source_key_sha256) mod chapter_count",
                }
                result["evidence"]["checks"] = {
                    "network": "ok",
                    "search": result["steps"].get("search", {}).get("status")
                    or result["steps"].get("explore", {}).get("status") or "ok",
                    "detail": "ok",
                    "toc": "ok",
                }
            else:
                indices = select_sample_indices(len(chapters))
            for idx in indices:
                ch = chapters[idx]
                _text, sample_ev = fetch_chapter(ch)
                sample_ev.update({
                    "chapter_index": idx, "chapter_total": len(chapters),
                    "chapter_name": ch["name"][:120],
                    "chapter_url": ch["url"],
                })
                samples.append(sample_ev)
                if not sample_ev.get("ok"):
                    result["evidence"]["samples"] = samples
                    result["evidence"]["sampled_indices"] = indices[:len(samples)]
                    if self.config.sampling_mode == "random_one":
                        result["evidence"].setdefault("checks", {})["content"] = "failed"
                    _attach_step(result, "content", {
                        "status": "failed", "chapter_index": idx,
                        "http_status": sample_ev.get("http_status"),
                        "error": sample_ev.get("reason") or sample_ev.get("error_type"),
                    })
                    if sample_ev.get("category"):
                        return finish("failed", sample_ev["category"], sample_ev["reason"], sample_ev.get("detail", ""))
                    return finish("failed", "network", "content_fetch_error",
                                  sample_ev.get("error") or "chapter fetch failed")
            result["evidence"]["samples"] = samples
            result["evidence"]["sampled_indices"] = indices
            if self.config.sampling_mode == "random_one":
                result["evidence"].setdefault("checks", {})["content"] = "ok"
            _attach_step(result, "content", {
                "status": "ok", "sampled_indices": indices,
                "sample_count": len(samples),
            })
        except HtmlParseError as e:
            _attach_step(result, "content", {"status": "failed", "error": str(e)[:200]})
            return finish("unsupported", "unsupported", "input_parse_error", str(e))
        except JsRuleError as e:
            return finish("unsupported", "js_unsupported", "js_unsupported", str(e))
        except UnsupportedRule as e:
            return finish("unsupported", "unsupported", "unsupported_rule", str(e))
        except RuleError as e:
            _attach_step(result, "content", {"status": "failed", "error": str(e)[:200]})
            return finish("failed", "parse", "content_parse_error", str(e))
        except Exception as e:
            state["internal_error"] = repr(e)[:200]
            _attach_step(result, "content", {"status": "failed", "error": repr(e)[:200]})
            return finish("failed", "other", "verifier_error", repr(e)[:200])

        result["evidence"]["redirects"] = state["redirects"]
        if self.config.sampling_mode == "random_one":
            return finish("passed", "ok", "passed",
                          "network connectivity -> search -> detail -> toc -> one reproducible random chapter verified")
        return finish("passed", "ok", "passed", "search/explore -> detail -> toc -> content (early+late) verified")


def _apply_content_replace(text: str, rule: str) -> str:
    # Legado replaceRegex style: regex##replacement, or a plain regex removal.
    from .dom import split_top_level
    if rule.startswith("##"):
        rule = rule[2:]
        if not rule:
            return text
    if "##" in rule:
        parts = split_top_level(rule, "##")
        pattern = parts[0]
        repl = parts[1] if len(parts) > 1 else ""
        if len(parts) > 2:
            raise UnsupportedRule("complex replaceRegex unsupported")
        if "@js:" in pattern or "<js>" in rule:
            raise JsRuleError("JS in replaceRegex")
        return re.sub(pattern, repl, text)
    return re.sub(rule, "", text)
