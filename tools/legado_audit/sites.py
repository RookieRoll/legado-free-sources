"""Site URL normalization and site-level deduplication."""
from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import urlsplit, urlunsplit

# Common multi-label public/private suffixes. Unknown multi-label suffixes are
# treated conservatively (not collapsed) so prefix stripping only happens when
# the remainder is a plain registrable domain.
MULTI_LABEL_SUFFIXES = {
    "com.cn", "net.cn", "org.cn", "gov.cn", "edu.cn", "ac.cn",
    "com.hk", "com.tw", "com.mo", "com.sg", "com.my", "com.au",
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "ltd.uk", "plc.uk",
    "co.jp", "ne.jp", "or.jp", "ac.jp", "go.jp", "ed.jp", "gr.jp",
    "co.kr", "or.kr", "go.kr", "ac.kr",
    "com.br", "com.tr", "com.vn", "co.in", "co.id", "co.nz", "co.za",
    "com.ru", "com.ua", "com.pl", "com.es", "com.pt", "com.mx",
    "com.ar", "com.co", "com.pe", "com.ph", "com.pk", "com.sa",
    "com.eg", "com.ng", "com.ke", "com.uy", "com.ve", "com.ec",
    "co.il", "co.th", "co.ae", "co.ve", "co.cr", "co.ke", "co.ug",
    "co.tz", "co.zw", "co.bw", "co.ma", "co.ls", "co.mz",
    # Independent hosting platforms behave like public suffixes.
    "github.io", "gitlab.io", "pages.dev", "netlify.app", "vercel.app",
    "blogspot.com", "wordpress.com", "appspot.com", "herokuapp.com",
    "firebaseapp.com", "web.app", "azurewebsites.net", "cloudfront.net",
    "onrender.com", "fly.dev", "readthedocs.io", "surge.sh",
}

_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
_COMMON_PREFIXES = {"www", "m", "wap"}


def identity_token(item: object) -> str:
    """Stable token for a source/meta identity (normalized URL + name)."""
    if not isinstance(item, dict):
        return ""
    url = str(item.get("bookSourceUrl") or "").strip().lower()
    name = str(item.get("bookSourceName") or "").strip()
    payload = json.dumps([url, name], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def split_url_list(value: str) -> list[str]:
    """Split a bookSourceUrl value into individual URL-ish items."""
    text = str(value or "").strip()
    if not text:
        return []
    # Commas separate multiple base URLs in some Legado sources. Do not split
    # commas inside a URL path/query unless followed by a scheme.
    parts = re.split(r",\s*(?=(?:https?://|[A-Za-z0-9-]+\.[A-Za-z]))", text)
    return [p.strip() for p in parts if p.strip()]


def is_registrable_domain(host: str) -> bool:
    """Return True when host is a registrable eTLD+1 domain (no single-label/public suffix)."""
    h = str(host or "").strip().lower().rstrip(".")
    if not h or ":" in h or _IPV4_RE.match(h):
        return False
    try:
        h = h.encode("idna").decode("ascii").lower()
    except (UnicodeError, ValueError):
        return False
    labels = h.split(".")
    if len(labels) < 2:
        return False
    if any(not _LABEL_RE.match(label) for label in labels):
        return False
    if len(labels) == 2:
        return h not in MULTI_LABEL_SUFFIXES
    if ".".join(labels[-2:]) in MULTI_LABEL_SUFFIXES:
        return len(labels) == 3
    return False


def _strip_common_prefix(host: str) -> str:
    labels = host.split(".")
    if len(labels) >= 3 and labels[0] in _COMMON_PREFIXES:
        rest = ".".join(labels[1:])
        if is_registrable_domain(rest):
            return rest
    return host


def host_port_from_url(url: str) -> str:
    """Return normalized lowercase host[:nondefault-port], or '' when unparseable."""
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text.lstrip("/")
    try:
        p = urlsplit(text)
    except ValueError:
        return ""
    host = (p.hostname or "").strip().lower().rstrip(".")
    if not host:
        return ""
    try:
        host = host.encode("idna").decode("ascii").lower()
    except (UnicodeError, ValueError):
        pass
    host = _strip_common_prefix(host)
    try:
        port = p.port
    except ValueError:
        return ""
    # Protocol is normalized away; both conventional web default ports are dropped.
    if port is not None and port not in (80, 443):
        return f"{host}:{port}"
    return host


def normalize_host(host_port: str) -> str:
    """Normalize a raw host[:port] string (lowercase, IDNA, default port, prefix)."""
    s = str(host_port or "").strip().lower().rstrip(".")
    if not s:
        return ""
    if "://" in s:
        return host_port_from_url(s)
    return host_port_from_url("http://" + s)


def _resolve_alias(host: str, aliases: dict[str, str]) -> str:
    seen = set()
    while host in aliases and host not in seen:
        seen.add(host)
        host = normalize_host(aliases[host]) or host
    return host


def _prune_alias_cycles(aliases: dict[str, str]) -> dict[str, str]:
    bad = set()
    for start in list(aliases):
        seen = set()
        path = []
        cur = start
        while cur in aliases and cur not in seen:
            seen.add(cur)
            path.append(cur)
            cur = aliases[cur]
        if cur in seen:
            bad.update(path)
    for x in bad:
        aliases.pop(x, None)
    return {k: v for k, v in aliases.items() if k != v}


def _normalize_alias_map(alias_map: dict[str, str] | None) -> dict[str, str]:
    aliases = {}
    for k, v in (alias_map or {}).items():
        nk = normalize_host(k)
        nv = normalize_host(v)
        if nk and nv and nk != nv and nk not in aliases:
            aliases[nk] = nv
    return _prune_alias_cycles(aliases)


def site_key(book_source_url: str, alias_map: dict[str, str] | None = None) -> str:
    """Normalize an upstream bookSourceUrl to a deduplication site key.

    Protocol and path are ignored; non-default ports are preserved. First-label
    www/m/wap is stripped when the remainder is a registrable domain, then
    provided permanent-redirect aliases are resolved and normalized again.
    """
    urls = split_url_list(book_source_url)
    if not urls:
        return ""
    # Legado's primary base URL is the first entry. Record extra hosts separately.
    hp = host_port_from_url(urls[0])
    if not hp:
        return ""
    if alias_map:
        hp = _resolve_alias(hp, _normalize_alias_map(alias_map))
    return hp


def registrable_domain(host_or_key: str) -> str:
    """Return an approximate registrable domain for display only."""
    host = host_or_key.split(":", 1)[0].strip(".").lower()
    if not host or host.replace(".", "").isdigit() or ":" in host:
        return host
    labels = host.split(".")
    if len(labels) <= 2:
        return host
    last2 = ".".join(labels[-2:])
    if last2 in MULTI_LABEL_SUFFIXES and len(labels) >= 3:
        return ".".join(labels[-3:])
    return last2


def origin_from_url(url: str) -> str:
    """Return scheme://host[:port] for a URL, or ''."""
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text
    try:
        p = urlsplit(text)
    except ValueError:
        return ""
    if not p.hostname:
        return ""
    return urlunsplit((p.scheme.lower(), p.netloc, "", "", ""))


def clean_url_for_request(url: str) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text.lstrip("/")
    return text


def apply_alias_map(keys, alias_map: dict[str, str]) -> dict[str, str]:
    """Normalize keys and resolve alias chains through the same host normalizer."""
    aliases = _normalize_alias_map(alias_map)
    out = {}
    for k in keys:
        cur = normalize_host(k)
        if aliases:
            cur = _resolve_alias(cur, aliases)
        out[k] = cur
    return out


def derive_aliases_from_redirects(records) -> dict[str, str]:
    """Build normalized aliases from recorded permanent redirects.

    Each record needs from_host, to_host and status. Only 301/308 redirects
    across different normalized hosts are accepted; temporary redirects and
    self-redirects after host normalization are ignored. Cycles are removed.
    """
    aliases = {}
    for rec in records or []:
        status = int(rec.get("status") or 0)
        if status not in (301, 308):
            continue
        a = normalize_host(rec.get("from_host", ""))
        b = normalize_host(rec.get("to_host", ""))
        if a and b and a != b:
            if a in aliases and aliases[a] != b:
                continue
            aliases[a] = b
    return _prune_alias_cycles(aliases)
