"""Legado declarative rule evaluation (no JavaScript execution)."""
from __future__ import annotations

import ast
import base64
import json
import re
from urllib.parse import quote_from_bytes, urljoin, urlsplit

from .dom import (
    Node, UnsupportedSelector, UnsupportedXPath, extract_from_node,
    legacy_query_nodes, parse_html, query_selector_all, xpath_eval,
    split_top_level,
)


class RuleError(Exception):
    category = "parse_error"


class UnsupportedRule(RuleError):
    category = "unsupported_rule"


class JsRuleError(UnsupportedRule):
    category = "js_unsupported"


_JS_MARKERS = re.compile(r"@js:|<js>|javascript:", re.I)
_TEMPLATE_RE = re.compile(r"\{\{(.*?)\}\}", re.S)
_CRITICAL_RULE_FIELDS = (
    "searchUrl", "exploreUrl", "ruleSearch", "ruleExplore", "ruleBookInfo",
    "ruleToc", "ruleContent", "webJs", "formatJs", "callBackJs", "preUpdateJs",
)


def _walk_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _walk_strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _walk_strings(v)


def detect_js_unsupported(source: dict) -> str | None:
    """Return a reason when a source contains JavaScript-bearing rules."""
    for key, v in source.items():
        if not v:
            continue
        kl = str(key).lower()
        if kl.endswith("js") and kl not in ("booksourceurl",):
            return f"JS field {key} is not executable"
    for field in ("searchUrl", "exploreUrl", "ruleSearch", "ruleExplore", "ruleBookInfo", "ruleToc", "ruleContent"):
        for s in _walk_strings(source.get(field)):
            if _JS_MARKERS.search(s):
                return f"JS syntax in {field}"
    # eventListener / login fields are not executed by this validator.
    for field in ("eventListener", "loginUrl"):
        for s in _walk_strings(source.get(field)):
            if _JS_MARKERS.search(s):
                return f"JS syntax in {field}"
    return None


def decode_bytes(body: bytes, content_type: str = "", charset_hint: str | None = None) -> tuple[str, str]:
    """Decode HTML/JSON bytes using hint, header, meta, then UTF-8/GB18030."""
    candidates = []
    if charset_hint:
        candidates.append(charset_hint)
    if content_type:
        m = re.search(r"charset=([\w\-]+)", content_type, re.I)
        if m:
            candidates.append(m.group(1))
    head = body[:4096].decode("ascii", "ignore")
    m = re.search(r'<meta[^>]+charset=["\\\']?([\w\-]+)', head, re.I)
    if m:
        candidates.append(m.group(1))
    for enc in candidates:
        e = enc.strip().lower()
        if e in ("gb2312", "gbk", "gb_2312", "gb-2312"):
            e = "gb18030"
        try:
            return body.decode(e), e
        except (LookupError, UnicodeDecodeError):
            continue
    for e in ("utf-8", "gb18030"):
        try:
            return body.decode(e), e
        except UnicodeDecodeError:
            continue
    return body.decode("utf-8", "replace"), "utf-8"


class Resource:
    def __init__(self, url: str, status: int, headers: dict, body: bytes = b"",
                 text: str | None = None, encoding: str = "utf-8",
                 content_type: str = "", charset_hint: str | None = None):
        self.url = url
        self.status = status
        self.headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        self.body = body or b""
        self.content_type = content_type or self.headers.get("content-type", "")
        if text is None:
            text, encoding = decode_bytes(self.body, self.content_type, charset_hint)
        self.text = text
        self.encoding = encoding
        self._html_root = None
        self._json_data = None
        self._json_loaded = False

    def html_root(self) -> Node:
        if self._html_root is None:
            self._html_root = parse_html(self.text)
        return self._html_root

    def json_data(self):
        if not self._json_loaded:
            self._json_loaded = True
            t = self.text.lstrip("\ufeff \t\r\n")
            try:
                self._json_data = json.loads(t)
            except Exception:
                # JSONP or BOM wrappers are not executed; only plain JSON accepted.
                raise RuleError("response is not valid JSON")
        return self._json_data

    def looks_json(self) -> bool:
        ct = self.content_type.lower()
        t = self.text.lstrip("\ufeff \t\r\n")
        return "json" in ct or t[:1] in ("{", "[")


def _split_js_guard(rule: str):
    if _JS_MARKERS.search(rule or ""):
        raise JsRuleError("rule contains JavaScript that is not executed")


def _safe_template_expr(expr: str, page: int) -> str:
    expr = expr.strip()
    if expr in ("page",):
        return str(page)
    # Restrict to integer arithmetic over the built-in variable page.
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        raise UnsupportedRule(f"unsupported template expression {{{{{expr}}}}}")
    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
            return node.value
        if isinstance(node, ast.Name) and node.id == "page":
            return page
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            v = ev(node.operand)
            return -v if isinstance(node.op, ast.USub) else v
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.FloorDiv, ast.Div, ast.Mod)):
            a, b = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Add): return a + b
            if isinstance(node.op, ast.Sub): return a - b
            if isinstance(node.op, ast.Mult): return a * b
            if b == 0: raise UnsupportedRule("division by zero in template")
            if isinstance(node.op, ast.FloorDiv): return a // b
            if isinstance(node.op, ast.Div): return int(a / b)
            return a % b
        raise UnsupportedRule(f"unsupported template expression {{{{{expr}}}}}")
    val = ev(tree)
    return str(int(val))


def render_template(text: str, key: str | None = None, page: int = 1,
                    base_url: str = "", key_encoding: str = "utf-8") -> str:
    if not isinstance(text, str):
        return text
    def repl(m):
        expr = m.group(1).strip()
        if expr in ("key", "searchKey"):
            if key is None:
                return ""
            enc = (key_encoding or "utf-8").lower()
            if enc in ("gbk", "gb2312", "gb_18030"):
                enc = "gb18030"
            try:
                raw = key.encode(enc)
            except (LookupError, UnicodeEncodeError):
                raw = key.encode("utf-8")
            return quote_from_bytes(raw, safe="")
        if expr == "page":
            return str(page)
        if expr == "baseUrl":
            return base_url or ""
        if expr.startswith("@@"):
            raise UnsupportedRule(f"unsupported placeholder {{{{{expr}}}}}")
        m = re.fullmatch(r"""(?:java\.)?encodeURI(?:Component)?\(\s*key\s*(?:,\s*["']([\w-]+)["']\s*)?\)""", expr)
        if m:
            if key is None:
                return ""
            enc = (m.group(1) or key_encoding or "utf-8").lower()
            if enc in ("gb2312", "gbk", "gb_2312"):
                enc = "gb18030"
            try:
                raw = key.encode(enc)
            except (LookupError, UnicodeEncodeError):
                raw = key.encode("utf-8")
            return quote_from_bytes(raw, safe="")
        return _safe_template_expr(expr, page)
    return _TEMPLATE_RE.sub(repl, text)


def split_rule_options(rule: str) -> tuple[str, dict]:
    """Split Legado 'url,{json options}' rules."""
    if not isinstance(rule, str):
        return "", {}
    text = rule.strip()
    # Find a top-level comma followed by a JSON object.
    for i, ch in enumerate(text):
        if ch == ",":
            tail = text[i + 1:].strip()
            if tail.startswith("{"):
                opts = None
                try:
                    opts = json.loads(tail)
                except Exception:
                    try:
                        # Legado accepts lenient object literals (single quotes).
                        opts = ast.literal_eval(tail)
                    except Exception:
                        opts = None
                if isinstance(opts, dict):
                    return text[:i].strip(), opts
    return text, {}


def build_url_request(rule: str, base_url: str, key: str | None = None,
                      page: int = 1, item=None, item_base_url: str | None = None) -> dict:
    _split_js_guard(rule)
    url_part, opts = split_rule_options(rule)
    if opts.get("webView"):
        raise UnsupportedRule("webView request is unsupported")
    if not url_part:
        raise RuleError("empty URL rule")
    charset = str(opts.get("charset") or "")
    # Resolve simple placeholders coming from current item (e.g. {{@@href}}).
    url_part = render_template(url_part, key=key, page=page, base_url=base_url,
                               key_encoding=charset or "utf-8")
    if url_part.startswith("http://") or url_part.startswith("https://"):
        url = url_part
    else:
        base = item_base_url or base_url
        url = urljoin(base, url_part)
    method = str(opts.get("method") or "GET").upper()
    body = opts.get("body")
    headers = opts.get("headers") if isinstance(opts.get("headers"), dict) else {}
    if isinstance(body, str):
        body = render_template(body, key=key, page=page, base_url=base_url,
                               key_encoding=charset or "utf-8")
    return {
        "url": url, "method": method, "body": body, "headers": headers,
        "charset": charset or None, "webView": False,
    }


def _split_alts(rule: str) -> list[str]:
    return [p.strip() for p in split_top_level(rule, "||") if p.strip()]


def _apply_replacements(values: list[str], rest: list[str]) -> list[str]:
    if not rest:
        return values
    # Format: main##regex##replacement##regex2##replacement2...
    pairs = []
    i = 0
    while i < len(rest):
        pattern = rest[i]
        repl = rest[i + 1] if i + 1 < len(rest) else ""
        pairs.append((pattern, repl))
        i += 2
    out = []
    for val in values:
        cur = val
        for pattern, repl in pairs:
            try:
                # Python re replacement uses \\1; Legado uses $1.
                pyrepl = re.sub(r"\$(\d+)", r"\\\1", repl)
                cur = re.sub(pattern, pyrepl, cur)
            except re.error as e:
                raise RuleError(f"bad replacement regex: {e}")
        out.append(cur)
    return out


def _regex_extract(pattern: str, text: str) -> list[str]:
    try:
        flags = re.S | re.M
        if pattern.startswith("(?i)"):
            pattern = pattern[4:]
            flags |= re.I
        matches = list(re.finditer(pattern, text, flags))
    except re.error as e:
        raise RuleError(f"bad regex rule: {e}")
    vals = []
    for m in matches:
        if m.groups():
            vals.append(next((g for g in m.groups() if g is not None), ""))
        else:
            vals.append(m.group(0))
    return vals


def _jsonpath_tokens(expr: str):
    s = expr.strip()
    if not s.startswith("$"):
        raise UnsupportedRule("JSONPath must start with $")
    i = 1
    tokens = []
    n = len(s)
    while i < n:
        if s[i] == ".":
            if i + 1 < n and s[i + 1] == ".":
                i += 2
                if i >= n:
                    raise UnsupportedRule("incomplete recursive descent")
                if s[i] == "*":
                    tokens.append(("recursive", "*")); i += 1; continue
                if s[i] == "[":
                    pass
                else:
                    m = re.match(r"[A-Za-z_0-9\-]+", s[i:])
                    if not m:
                        raise UnsupportedRule(f"unsupported JSONPath at {s[i:]!r}")
                    tokens.append(("recursive", m.group(0))); i += m.end(); continue
            else:
                i += 1
                if i < n and s[i] == "*":
                    tokens.append(("wildcard", None)); i += 1; continue
                m = re.match(r"[A-Za-z_0-9\-]+", s[i:])
                if not m:
                    raise UnsupportedRule(f"unsupported JSONPath at {s[i:]!r}")
                tokens.append(("field", m.group(0))); i += m.end(); continue
        if s[i] == "[":
            end = s.find("]", i + 1)
            if end < 0:
                raise UnsupportedRule("unclosed JSONPath bracket")
            inner = s[i + 1:end].strip()
            i = end + 1
            if inner == "*":
                tokens.append(("wildcard", None))
            elif re.fullmatch(r"-?\d+", inner):
                tokens.append(("index", int(inner)))
            elif (inner.startswith("'") and inner.endswith("'")) or (inner.startswith('"') and inner.endswith('"')):
                key = inner[1:-1]
                if "," in key:
                    raise UnsupportedRule("JSONPath union key is unsupported")
                tokens.append(("field", key))
            elif inner.startswith("?(") and inner.endswith(")"):
                cond = inner[2:-1].strip()
                m = re.fullmatch(r'''@\.([A-Za-z_0-9\-]+)\s*==\s*(?:'([^']*)'|"([^"]*)"|([^\s()]+))''', cond)
                if m:
                    expected = next((g for g in (m.group(2), m.group(3), m.group(4)) if g is not None), "")
                    tokens.append(("filter_eq", (m.group(1), expected)))
                else:
                    m2 = re.fullmatch(r"@\.([A-Za-z_0-9\-]+)", cond)
                    if m2:
                        tokens.append(("filter_exists", m2.group(1)))
                    else:
                        raise UnsupportedRule(f"unsupported JSONPath filter [{inner}]")
            else:
                raise UnsupportedRule(f"unsupported JSONPath bracket [{inner}]")
            continue
        if s[i:].startswith(".."):
            i += 2
            m = re.match(r"[A-Za-z_0-9\-]+|\*", s[i:])
            if not m:
                raise UnsupportedRule("bad recursive descent")
            tokens.append(("recursive", m.group(0))); i += m.end(); continue
        raise UnsupportedRule(f"unsupported JSONPath char {s[i]!r}")
    return tokens


def jsonpath_eval(data, expr: str) -> list:
    tokens = _jsonpath_tokens(expr)
    current = [data]

    def rec_find(obj, key):
        found = []
        if isinstance(obj, dict):
            if key == "*":
                found.extend(obj.values())
            elif key in obj:
                found.append(obj[key])
            for v in obj.values():
                found.extend(rec_find(v, key))
        elif isinstance(obj, list):
            for v in obj:
                found.extend(rec_find(v, key))
        return found

    for kind, arg in tokens:
        nxt = []
        for val in current:
            if kind == "field":
                if isinstance(val, dict) and arg in val:
                    nxt.append(val[arg])
                elif isinstance(val, list):
                    for it in val:
                        if isinstance(it, dict) and arg in it:
                            nxt.append(it[arg])
            elif kind == "index":
                if isinstance(val, list) and -len(val) <= arg < len(val):
                    nxt.append(val[arg])
            elif kind == "wildcard":
                if isinstance(val, list):
                    nxt.extend(val)
                elif isinstance(val, dict):
                    nxt.extend(val.values())
            elif kind == "recursive":
                nxt.extend(rec_find(val, arg))
            elif kind == "filter_eq":
                if isinstance(val, list):
                    key, expected = arg
                    for it in val:
                        if isinstance(it, dict) and str(it.get(key, "")) == expected:
                            nxt.append(it)
            elif kind == "filter_exists":
                if isinstance(val, list):
                    for it in val:
                        if isinstance(it, dict) and arg in it:
                            nxt.append(it)
        current = nxt
    return current


def _stringify(v):
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def _parse_extractor_suffix(rule: str):
    # For explicit CSS/JSON/XPath prefixes, allow a trailing @text/@href/@html.
    parts = split_top_level(rule, "@")
    if len(parts) >= 2:
        last = parts[-1].strip().lower()
        if last in ("text", "owntext", "html", "all", "textnodes", "href", "src", "content", "value", "title", "alt", "data-src") or last.startswith("abs:") or last.startswith("data-"):
            return "@".join(parts[:-1]).strip(), last
    return rule, "text"


def _extract_nodes_values(nodes: list[Node], extractor: str, base_url: str | None) -> list[str]:
    vals = []
    for n in nodes:
        v = extract_from_node(n, extractor, base_url=base_url)
        if v is None:
            v = ""
        vals.append(str(v))
    return vals


def _legacy_unsupported_to_rule(fn):
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (UnsupportedSelector, UnsupportedXPath) as e:
            raise UnsupportedRule(str(e))
    return wrapper


def _apply_rule_core(rule: str, resource: Resource, item=None,
                     list_mode: bool = False, base_url: str | None = None):
    """Return list of values/nodes for one alternative (no || or ##)."""
    rule = (rule or "").strip()
    if not rule:
        return []
    _split_js_guard(rule)
    low = rule.lower()
    ctx = item if item is not None else resource

    if low.startswith("@css:") or low.startswith("css:"):
        body = rule.split(":", 1)[1].strip()
        body, ext = _parse_extractor_suffix(body)
        root = ctx.html_root() if isinstance(ctx, Node) and ctx.tag == "#document" else (ctx if isinstance(ctx, Node) else resource.html_root())
        if isinstance(ctx, Node) and ctx.tag != "#document":
            # search descendants of item node
            nodes = query_selector_all(ctx, body)
        else:
            nodes = query_selector_all(resource.html_root(), body)
        vals = _extract_nodes_values(nodes, ext, base_url or resource.url)
        return vals if not list_mode else (nodes if ext == "text" else vals)

    if low.startswith("@json:") or low.startswith("json:"):
        expr = rule.split(":", 1)[1].strip()
        data = ctx if isinstance(ctx, (dict, list)) else resource.json_data()
        vals = jsonpath_eval(data, expr)
        return vals

    if low.startswith("@xpath:") or low.startswith("xpath:"):
        expr = rule.split(":", 1)[1].strip()
        root = ctx if isinstance(ctx, Node) and ctx.tag != "#document" else resource.html_root()
        res = _xpath_eval_ctx(root, expr)
        return res

    if low.startswith("regex:"):
        pattern = rule.split(":", 1)[1]
        target = ctx.raw_text() if isinstance(ctx, Node) else (ctx if isinstance(ctx, str) else resource.text)
        return _regex_extract(pattern, target)

    if rule.startswith("//") or rule.startswith("/"):
        expr = rule
        if isinstance(item, Node):
            res = _xpath_eval_ctx(item, expr)
        else:
            res = _xpath_eval_resource(resource, expr)
        if list_mode:
            return res
        if res and isinstance(res[0], Node):
            return [extract_from_node(n, "text", base_url or resource.url) for n in res]
        return [str(x) for x in res]

    if rule.startswith("$"):
        if isinstance(ctx, (dict, list)):
            data = ctx
        else:
            data = resource.json_data()
        vals = jsonpath_eval(data, rule)
        if list_mode:
            if len(vals) == 1 and isinstance(vals[0], list):
                return list(vals[0])
            out = []
            for v in vals:
                if isinstance(v, list):
                    out.extend(v)
                else:
                    out.append(v)
            return out
        return [_stringify(v) for v in vals if not isinstance(v, (dict, list))]

    # Legacy Jsoup-like selector
    if item is None:
        ctx = resource.html_root()
    if isinstance(ctx, Node):
        # Simple extractor on current item (e.g. chapterName = "text").
        if low in ("text", "owntext", "html", "all", "textnodes", "href", "src", "content", "value", "title", "alt") or low.startswith("data-") or low.startswith("abs:"):
            if list_mode:
                return [ctx]
            return [extract_from_node(ctx, low, base_url or resource.url)]
        nodes, ext = legacy_query_nodes(ctx, rule)
    elif isinstance(ctx, str):
        nodes = None
        ext = None
        vals = _regex_extract(rule, ctx) if low.startswith("regex") else []
        return vals
    else:
        raise RuleError("HTML selector cannot be evaluated on JSON item")
    if list_mode:
        if ext == "children":
            kids = []
            for n in nodes:
                kids.extend(n.elements)
            return kids
        return nodes
    vals = _extract_nodes_values(nodes, ext, base_url or resource.url)
    return vals


def _xpath_eval_ctx(root: Node, expr: str):
    res = xpath_eval(root, expr)
    return res


def _xpath_eval_resource(resource: Resource, expr: str):
    return xpath_eval(resource.html_root(), expr)


def _eval_rule(rule: str, resource: Resource, item=None, list_mode: bool = False,
               base_url: str | None = None):
    if not isinstance(rule, str):
        return []
    _split_js_guard(rule)
    # Multiple replacements and alternatives.
    alts = _split_alts(rule)
    all_results = []
    for alt in alts:
        parts = split_top_level(alt, "##")
        main = parts[0].strip()
        rest = [p for p in parts[1:]]
        if not main and rest:
            # Rule like ##regex##repl applies to item raw text / resource text
            if isinstance(item, Node):
                base_vals = [item.raw_text()]
            elif isinstance(item, str):
                base_vals = [item]
            else:
                base_vals = [resource.text]
            vals = _apply_replacements(base_vals, rest)
            all_results.extend(vals)
            continue
        parts = split_top_level(main, "&&")
        if any(not part.strip() for part in parts):
            raise UnsupportedRule("incomplete rule composition")
        try:
            res = []
            for part in parts:
                res.extend(_apply_rule_core(part, resource, item=item, list_mode=list_mode,
                                            base_url=base_url))
        except (UnsupportedSelector, UnsupportedXPath) as e:
            raise UnsupportedRule(str(e))
        if list_mode:
            all_results.extend(res)
        else:
            vals = [x if isinstance(x, str) else _stringify(x) for x in res]
            if rest:
                vals = _apply_replacements(vals, rest)
            all_results.extend(vals)
    return all_results


def eval_rule_list(rule: str, resource: Resource, item=None) -> list:
    """Evaluate a list rule (bookList/chapterList) to Nodes or JSON values."""
    return _eval_rule(rule, resource, item=item, list_mode=True)


def eval_rule_values(rule: str, resource: Resource, item=None,
                     base_url: str | None = None) -> list[str]:
    """Evaluate a field rule to a list of extracted string values."""
    if rule is None:
        return []
    res = _eval_rule(str(rule), resource, item=item, list_mode=False,
                     base_url=base_url)
    out = []
    for v in res:
        if isinstance(v, Node):
            out.append(extract_from_node(v, "text", base_url or resource.url))
        else:
            out.append(_stringify(v))
    return out


def eval_rule_text(rule: str, resource: Resource, item=None,
                   base_url: str | None = None, joiner: str = "\n",
                   first: bool = False) -> str:
    vals = eval_rule_values(rule, resource, item=item, base_url=base_url)
    vals = [v.strip() for v in vals if v is not None and str(v).strip() != ""]
    if not vals:
        return ""
    if first:
        return vals[0]
    return joiner.join(vals)


def eval_url_value(rule: str, resource: Resource, item=None,
                   absolute_base: str | None = None) -> str:
    """Extract a URL-valued rule and resolve relative references."""
    if not rule:
        return ""
    if "{{" in rule and rule.startswith(("https://", "http://", "/")):
        # A literal URL with simple item IDs. Never evaluate embedded expressions.
        def field(match):
            path = match[1].strip()
            if not re.fullmatch(r"\$(?:\.\w+)+|@@[\w.-]+(?:@[\w.-]+)*", path):
                raise UnsupportedRule("unsupported item URL field")
            values = eval_rule_values(path.removeprefix("@@"), resource, item=item)
            if len(values) != 1 or not re.fullmatch(r"[\w-]+", values[0]):
                raise UnsupportedRule("expected a single item identifier")
            return values[0]
        val = _TEMPLATE_RE.sub(field,rule)
    else:
        vals = eval_rule_values(rule, resource, item=item,
                                base_url=resource.url)
        val = next((v.strip() for v in vals if v and v.strip()), "")
    if not val:
        return ""
    _split_js_guard(val)
    url_part, opts = split_rule_options(val)
    if opts.get("webView"):
        # URL itself may still be used for fetching; webView option is UI-only.
        pass
    url_part = url_part.strip()
    if not url_part:
        return ""
    if "{{" in url_part:
        raise UnsupportedRule("unresolved placeholder in URL")
    if url_part.startswith("http://") or url_part.startswith("https://"):
        return url_part
    return urljoin(absolute_base or resource.url, url_part)


def parse_explore(rule: str) -> list[dict]:
    """Parse exploreUrl JSON array or 'title::url' lines."""
    if not rule:
        return []
    _split_js_guard(rule)
    s = rule.strip()
    if s.startswith("["):
        try:
            data = json.loads(s)
            if isinstance(data, list):
                return [x for x in data if isinstance(x, dict) and x.get("url")]
        except Exception:
            pass
    out = []
    for line in s.splitlines():
        line = line.strip()
        if not line or "::" not in line:
            continue
        title, url = line.split("::", 1)
        if url.strip():
            out.append({"title": title.strip(), "url": url.strip()})
    return out
