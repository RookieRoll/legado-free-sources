"""Minimal HTML DOM, CSS selector, legacy Jsoup-like rule and XPath subset."""
from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import urljoin

VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}
BLOCK_TAGS = {
    "p", "div", "br", "li", "ul", "ol", "tr", "td", "th", "table", "h1",
    "h2", "h3", "h4", "h5", "h6", "section", "article", "header", "footer",
    "blockquote", "pre", "hr", "dd", "dt", "dl",
}


class UnsupportedSelector(ValueError):
    pass


class UnsupportedXPath(ValueError):
    pass


class HtmlParseError(ValueError):
    """Input HTML that the stdlib parser cannot tokenize."""


_TEXT_BREAK = object()


class Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: dict | None = None, parent=None):
        self.tag = (tag or "").lower()
        self.attrs = {str(k).lower(): ("" if v is None else str(v)) for k, v in (attrs or {}).items()}
        self.children = []
        self.parent = parent

    def __repr__(self):
        return f"<Node {self.tag} attrs={list(self.attrs)[:3]} children={len(self.children)}>"

    @property
    def elements(self):
        return [c for c in self.children if isinstance(c, Node)]

    def iter_elements(self):
        stack = [c for c in reversed(self.children) if isinstance(c, Node)]
        while stack:
            node = stack.pop()
            yield node
            for c in reversed(node.children):
                if isinstance(c, Node):
                    stack.append(c)

    def iter_text(self, out: list[str] | None = None, skip_script=True):
        if out is None:
            out = []
        stack = list(reversed(self.children))
        while stack:
            c = stack.pop()
            if c is _TEXT_BREAK:
                out.append("\n")
            elif isinstance(c, str):
                out.append(c)
            elif isinstance(c, Node):
                if skip_script and c.tag in ("script", "style", "noscript"):
                    continue
                if c.tag in BLOCK_TAGS:
                    out.append("\n")
                    stack.append(_TEXT_BREAK)
                for ch in reversed(c.children):
                    stack.append(ch)
        return out

    def raw_text(self, skip_script=True) -> str:
        return "".join(self.iter_text(skip_script=skip_script))

    def own_text(self, skip_script=True) -> str:
        parts = []
        for c in self.children:
            if isinstance(c, str):
                parts.append(c)
        return "".join(parts)

    def inner_html(self) -> str:
        return _serialize_children(self)

    def outer_html(self) -> str:
        return _serialize_nodes([self])

    def get(self, name, default=""):
        return self.attrs.get(str(name).lower(), default)


def _serialize_children(node: Node) -> str:
    stack = [escape_html_text(c) if isinstance(c, str) else c
             for c in reversed(node.children)]
    return _serialize_nodes(stack)


def _serialize_nodes(stack: list) -> str:
    parts: list[str] = []
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            parts.append(item)
            continue
        attrs = "".join(f' {k}="{escape_html_attr(v)}"' for k, v in item.attrs.items())
        if item.tag in VOID_TAGS:
            parts.append(f"<{item.tag}{attrs}>")
            continue
        parts.append(f"<{item.tag}{attrs}>")
        stack.append(f"</{item.tag}>")
        for c in reversed(item.children):
            stack.append(escape_html_text(c) if isinstance(c, str) else c)
    return "".join(parts)


def escape_html_text(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def escape_html_attr(s: str) -> str:
    return escape_html_text(str(s)).replace('"', "&quot;")


class _TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#document")
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        node = Node(tag, dict(attrs), self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        tag = tag.lower()
        node = Node(tag, dict(attrs), self.stack[-1])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in VOID_TAGS:
            return
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return
        # unmatched closing tag ignored

    def handle_data(self, data):
        if data:
            self.stack[-1].children.append(data)

    def handle_entityref(self, name):
        self.stack[-1].children.append(f"&{name};")

    def handle_charref(self, name):
        self.stack[-1].children.append(f"&#{name};")

    def handle_comment(self, data):
        pass

    def handle_decl(self, decl):
        pass

    def handle_pi(self, data):
        pass


def parse_html(text: str) -> Node:
    b = _TreeBuilder()
    try:
        b.feed(text or "")
        b.close()
    except AssertionError as e:
        # stdlib HTMLParser raises AssertionError on certain malformed markup
        # (for example unclosed declaration names). Attribute it to the input
        # so callers can keep it pending instead of treating it as internal.
        raise HtmlParseError("malformed HTML markup") from e
    return b.root


# ---------------- CSS selector subset ----------------

_IDENT = r"[A-Za-z0-9_\-\\]+"


def split_top_level(text: str, sep: str) -> list[str]:
    """Split on sep outside [] () quotes. sep can be multi-char."""
    parts = []
    buf = []
    depth_b = depth_p = 0
    quote = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(text[i + 1]); i += 2; continue
            if ch == quote:
                quote = None
            i += 1; continue
        if ch in ("'", '"'):
            quote = ch; buf.append(ch); i += 1; continue
        if ch == "[": depth_b += 1
        elif ch == "]": depth_b = max(0, depth_b - 1)
        elif ch == "(": depth_p += 1
        elif ch == ")": depth_p = max(0, depth_p - 1)
        if depth_b == 0 and depth_p == 0 and text.startswith(sep, i):
            parts.append("".join(buf))
            buf = []
            i += len(sep)
            continue
        buf.append(ch); i += 1
    parts.append("".join(buf))
    return parts


class Compound:
    __slots__ = ("tag", "id", "classes", "attrs", "pseudos")

    def __init__(self):
        self.tag = None
        self.id = None
        self.classes = []
        self.attrs = []  # (name, op, value)
        self.pseudos = []  # (name, arg)

    def matches(self, node: Node, siblings_info=None) -> bool:
        if not isinstance(node, Node) or node.tag == "#document":
            return False
        if self.tag and self.tag != "*" and node.tag != self.tag:
            return False
        if self.id and node.attrs.get("id") != self.id:
            return False
        for cls in self.classes:
            classes = node.attrs.get("class", "").split()
            if cls not in classes:
                return False
        for name, op, val in self.attrs:
            if name not in node.attrs:
                return False
            actual = node.attrs.get(name, "")
            if op == "=" and actual != val:
                return False
            if op == "~=" and val not in actual.split():
                return False
            if op == "^=" and not actual.startswith(val):
                return False
            if op == "$=" and not actual.endswith(val):
                return False
            if op == "*=" and val not in actual:
                return False
            if op == "|=" and not (actual == val or actual.startswith(val + "-")):
                return False
        for name, arg in self.pseudos:
            if not self._match_pseudo(node, name, arg):
                return False
        return True

    def _match_pseudo(self, node, name, arg) -> bool:
        parent = node.parent
        sibs = parent.elements if parent else [node]
        if name == "first-child":
            return bool(sibs) and sibs[0] is node
        if name == "last-child":
            return bool(sibs) and sibs[-1] is node
        if name == "only-child":
            return bool(sibs) and len(sibs) == 1 and sibs[0] is node
        if name == "first-of-type":
            same = [s for s in sibs if s.tag == node.tag]
            return bool(same) and same[0] is node
        if name == "last-of-type":
            same = [s for s in sibs if s.tag == node.tag]
            return bool(same) and same[-1] is node
        if name == "nth-child":
            return _match_nth(sibs.index(node) + 1, arg)
        if name == "nth-of-type":
            same = [s for s in sibs if s.tag == node.tag]
            return _match_nth(same.index(node) + 1, arg)
        if name == "not":
            sub = parse_compound(arg.strip())
            return not sub.matches(node)
        if name == "contains":
            return arg in node.raw_text()
        if name == "containsown":
            return arg in node.own_text()
        if name == "matches":
            try:
                return re.search(arg, node.raw_text(), re.S) is not None
            except re.error:
                raise UnsupportedSelector(f"bad :matches regex {arg!r}")
        if name in ("eq", "lt", "gt", "first", "last"):
            return True
        if name == "empty":
            return not node.elements and not node.raw_text().strip()
        if name == "root":
            return node.parent is not None and node.parent.tag == "#document"
        if name == "contains-own":
            return arg in node.own_text()
        raise UnsupportedSelector(f"unsupported pseudo :{name}")


def _match_nth(pos: int, arg: str) -> bool:
    a = arg.strip().lower().replace(" ", "")
    if a == "odd":
        return pos % 2 == 1
    if a == "even":
        return pos % 2 == 0
    if re.fullmatch(r"\d+", a):
        return pos == int(a)
    m = re.fullmatch(r"([+-]?\d*)n([+-]\d+)?", a)
    if not m:
        raise UnsupportedSelector(f"unsupported nth expression {arg!r}")
    coef = m.group(1)
    n = int(m.group(2) or 0)
    aa = 1 if coef in ("", "+") else (-1 if coef == "-" else int(coef))
    if aa == 0:
        return pos == n
    diff = pos - n
    return diff % aa == 0 and diff // aa >= 0


def parse_compound(text: str) -> Compound:
    s = text.strip()
    if not s:
        raise UnsupportedSelector("empty compound selector")
    c = Compound()
    i = 0
    n = len(s)
    first = True
    while i < n:
        ch = s[i]
        if ch == "*":
            if not first:
                raise UnsupportedSelector(f"misplaced * in {s!r}")
            c.tag = "*"; i += 1
        elif ch == ".":
            m = re.match(r"\.((?:[\w\-]|\\.)+)", s[i:])
            if not m:
                raise UnsupportedSelector(f"bad class in {s!r}")
            c.classes.append(m.group(1).replace("\\", ""))
            i += m.end()
        elif ch == "#":
            m = re.match(r"#((?:[\w\-]|\\.)+)", s[i:])
            if not m:
                raise UnsupportedSelector(f"bad id in {s!r}")
            c.id = m.group(1).replace("\\", "")
            i += m.end()
        elif ch == "[":
            end = _find_matching(s, i, "[", "]")
            if end < 0:
                raise UnsupportedSelector(f"unclosed [ in {s!r}")
            inner = s[i + 1:end].strip()
            m = re.match(r'^([\w:\-]+)\s*(?:([~|^$*]?=)\s*(?:"([^"]*)"|\'([^\']*)\'|([^\]]*?)))?\s*$', inner)
            if not m:
                raise UnsupportedSelector(f"unsupported attribute selector [{inner}]")
            name = m.group(1).lower()
            op = m.group(2)
            val = m.group(3) if m.group(3) is not None else (m.group(4) if m.group(4) is not None else (m.group(5) if m.group(5) is not None else ""))
            c.attrs.append((name, op or "exists", val.strip() if op else ""))
            i = end + 1
        elif ch == ":":
            m = re.match(r":([A-Za-z\-]+)", s[i:])
            if not m:
                raise UnsupportedSelector(f"bad pseudo in {s!r}")
            name = m.group(1).lower()
            i += m.end()
            arg = ""
            if i < n and s[i] == "(":
                end = _find_matching(s, i, "(", ")")
                if end < 0:
                    raise UnsupportedSelector(f"unclosed ( in {s!r}")
                arg = s[i + 1:end].strip()
                if len(arg) >= 2 and arg[0] == arg[-1] and arg[0] in ("'", '"'):
                    arg = arg[1:-1]
                i = end + 1
            if name not in ("first-child", "last-child", "only-child", "first-of-type", "last-of-type", "nth-child", "nth-of-type", "not", "contains", "containsown", "matches", "eq", "lt", "gt", "first", "last", "empty", "root"):
                raise UnsupportedSelector(f"unsupported pseudo :{name}")
            if name in ("eq", "lt", "gt"):
                try:
                    int(arg)
                except Exception:
                    raise UnsupportedSelector(f":{name} requires integer argument")
            if name in ("nth-child", "nth-of-type") and not arg:
                raise UnsupportedSelector(f":{name} needs argument")
            if name == "contains" and not arg:
                raise UnsupportedSelector(":contains needs argument")
            c.pseudos.append((name, arg))
        elif re.match(r"[A-Za-z]", ch):
            if not first and c.tag is None and c.id is None and not c.classes and not c.attrs and not c.pseudos:
                pass
            m = re.match(r"([A-Za-z][\w\-]*)", s[i:])
            if not m:
                raise UnsupportedSelector(f"bad tag in {s!r}")
            if c.tag or c.id or c.classes or c.attrs or c.pseudos:
                raise UnsupportedSelector(f"unexpected tag in {s!r}")
            c.tag = m.group(1).lower()
            i += m.end()
            first = False
            continue
        else:
            raise UnsupportedSelector(f"unsupported selector char {ch!r} in {s!r}")
        first = False
    if not (c.tag or c.id or c.classes or c.attrs or c.pseudos):
        raise UnsupportedSelector(f"empty selector {s!r}")
    return c


def _find_matching(s: str, start: int, open_ch: str, close_ch: str) -> int:
    depth = 0
    quote = None
    i = start
    while i < len(s):
        ch = s[i]
        if quote:
            if ch == "\\":
                i += 2; continue
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


class ComplexSelector:
    __slots__ = ("parts",)

    def __init__(self, parts):
        # list of (combinator_before, Compound); first combinator is None
        self.parts = parts

    def matches(self, node: Node) -> bool:
        return self._match(node, len(self.parts) - 1)

    def _match(self, node, idx) -> bool:
        comb, compound = self.parts[idx]
        if not compound.matches(node):
            return False
        if idx == 0:
            return True
        if comb == ">":
            parent = node.parent
            return isinstance(parent, Node) and self._match(parent, idx - 1)
        if comb == " ":
            p = node.parent
            while isinstance(p, Node) and p.tag != "#document":
                if self._match(p, idx - 1):
                    return True
                p = p.parent
            return False
        if comb == "+":
            prev = _prev_element(node)
            return prev is not None and self._match(prev, idx - 1)
        if comb == "~":
            prev = _prev_element(node)
            while prev is not None:
                if self._match(prev, idx - 1):
                    return True
                prev = _prev_element(prev)
            return False
        raise UnsupportedSelector(f"unsupported combinator {comb!r}")


def _prev_element(node):
    p = node.parent
    if not p:
        return None
    sibs = p.elements
    i = sibs.index(node)
    return sibs[i - 1] if i > 0 else None


def parse_selector_list(selector: str) -> list[ComplexSelector]:
    out = []
    for raw in split_top_level(selector, ","):
        raw = raw.strip()
        if not raw:
            continue
        out.append(_parse_complex(raw))
    if not out:
        raise UnsupportedSelector("empty selector")
    return out


def _parse_complex(sel: str) -> ComplexSelector:
    parts = []
    buf = []
    depth_b = depth_p = 0
    quote = None
    pending_comb = None
    i = 0
    n = len(sel)

    def flush():
        nonlocal pending_comb
        s = "".join(buf).strip()
        buf.clear()
        if not s:
            return
        parts.append((pending_comb, parse_compound(s)))
        pending_comb = None

    while i < n:
        ch = sel[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(sel[i + 1]); i += 2; continue
            if ch == quote:
                quote = None
            i += 1; continue
        if ch in ("'", '"'):
            quote = ch; buf.append(ch); i += 1; continue
        if ch == "[": depth_b += 1; buf.append(ch); i += 1; continue
        if ch == "]": depth_b = max(0, depth_b - 1); buf.append(ch); i += 1; continue
        if ch == "(": depth_p += 1; buf.append(ch); i += 1; continue
        if ch == ")": depth_p = max(0, depth_p - 1); buf.append(ch); i += 1; continue
        if depth_b == 0 and depth_p == 0 and ch in (">", "+", "~"):
            flush()
            if pending_comb is not None:
                raise UnsupportedSelector(f"double combinator in {sel!r}")
            pending_comb = ch
            i += 1
            while i < n and sel[i].isspace():
                i += 1
            continue
        if depth_b == 0 and depth_p == 0 and ch.isspace():
            while i < n and sel[i].isspace():
                i += 1
            # whitespace is descendant combinator only if there is a next token
            if i < n and sel[i] not in (">", "+", "~"):
                flush()
                if pending_comb is None:
                    pending_comb = " "
            continue
        buf.append(ch); i += 1
    flush()
    if pending_comb is not None:
        raise UnsupportedSelector(f"trailing combinator in {sel!r}")
    if not parts:
        raise UnsupportedSelector("empty selector")
    if parts[0][0] is not None:
        raise UnsupportedSelector("leading combinator")
    return ComplexSelector(parts)


_selector_cache = {}


def _apply_positional(nodes: list[Node], pseudos) -> list[Node]:
    cur = list(nodes)
    for name, arg in pseudos:
        if name not in ("eq", "lt", "gt", "first", "last"):
            continue
        n = len(cur)
        if name == "first":
            cur = cur[:1]
        elif name == "last":
            cur = cur[-1:]
        else:
            k = int(arg)
            if k < 0:
                k = n + k
            if name == "eq":
                cur = [cur[k]] if 0 <= k < len(cur) else []
            elif name == "lt":
                cur = cur[:max(0, k)]
            elif name == "gt":
                cur = cur[max(0, k + 1):]
    return cur


def query_selector_all(root: Node, selector: str) -> list[Node]:
    sels = _selector_cache.get(selector)
    if sels is None:
        sels = parse_selector_list(selector)
        if len(_selector_cache) < 512:
            _selector_cache[selector] = sels
    all_nodes = list(root.iter_elements())
    out = []
    seen = set()
    for sel in sels:
        matched = [node for node in all_nodes if sel.matches(node)]
        pseudos = sel.parts[-1][1].pseudos if sel.parts else []
        matched = _apply_positional(matched, pseudos)
        for n in matched:
            if id(n) not in seen:
                seen.add(id(n)); out.append(n)
    return out


def query_selector(root: Node, selector: str) -> Node | None:
    res = query_selector_all(root, selector)
    return res[0] if res else None


# ---------------- legacy Jsoup-like rule selectors ----------------

KNOWN_ATTR_EXTRACTORS = {
    "text", "owntext", "html", "all", "textnodes", "href", "src", "content",
    "value", "title", "alt", "rel", "datetime", "id", "class", "style",
    "data-src", "data-original", "data-url", "data-id", "data-bookid",
    "data-chapterid", "data-name", "children",
}


def split_at_segments(rule: str) -> list[str]:
    """Split a legacy rule on top-level @, preserving attribute brackets/quotes."""
    parts = []
    buf = []
    depth_b = depth_p = 0
    quote = None
    i = 0
    while i < len(rule):
        ch = rule[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and i + 1 < len(rule):
                buf.append(rule[i + 1]); i += 2; continue
            if ch == quote:
                quote = None
            i += 1; continue
        if ch in ("'", '"'):
            quote = ch; buf.append(ch); i += 1; continue
        if ch == "[": depth_b += 1
        elif ch == "]": depth_b = max(0, depth_b - 1)
        elif ch == "(": depth_p += 1
        elif ch == ")": depth_p = max(0, depth_p - 1)
        if ch == "@" and depth_b == 0 and depth_p == 0:
            parts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch); i += 1
    parts.append("".join(buf))
    return parts


def parse_legacy_rule(rule: str):
    """Parse legacy selector chain into (steps, extractor).

    steps: list of dict {selector, css, index, exclude, text_contains}
    extractor: one of text/owntext/html/all/textnodes/attr name/abs:attr
    """
    segs = [s.strip() for s in split_at_segments(rule) if s.strip() != ""]
    if not segs:
        raise UnsupportedSelector("empty legacy rule")
    extractor = "text"
    if len(segs) >= 2:
        last = segs[-1].strip()
        low = last.lower()
        if low in KNOWN_ATTR_EXTRACTORS or low.startswith("abs:") or low.startswith("data-"):
            extractor = low
            segs = segs[:-1]
        elif not any(x in last for x in (".", "#", "[", ":", " ", ">", "+", "~", "*")) and last.lower() not in ("a", "p", "div", "span", "li", "ul", "ol", "img", "em", "strong", "h1", "h2", "h3", "h4", "h5", "h6", "td", "tr", "table", "dl", "dt", "dd", "font", "b", "i", "u", "label"):
            # unknown bare token after @ is treated as an attribute name
            extractor = low
            segs = segs[:-1]
    if not segs:
        segs = ["*"]
    steps = []
    for seg in segs:
        steps.append(_parse_legacy_step(seg))
    return steps, extractor


def _parse_legacy_step(seg: str):
    s = seg.strip()
    index = None
    exclude = []
    range_spec = None
    # trailing !0,!2 or !0:1:2 exclusion list (negative allowed)
    m = re.search(r"!(-?[0-9]+(?:[:,]-?[0-9]+)*)$", s)
    if m:
        exclude = []
        for tok in re.split(r"[:,]", m.group(1)):
            tok = tok.strip()
            if re.fullmatch(r"-?[0-9]+", tok):
                exclude.append(int(tok))
        s = s[:m.start()].strip()
    # trailing .-1 index
    m = re.search(r"\.(-?\d+)$", s)
    if m and not s.lower().startswith("text."):
        # Do not treat a tag name with digits (e.g. h1) as an index; pattern
        # requires a dot before the digits. 'tag.h1' does not match .\d+$.
        index = int(m.group(1))
        s = s[:m.start()].strip()
    # trailing :0:2 range rare
    m = re.search(r"\.(\d+):(\d+)$", s)
    if m and index is None:
        range_spec = (int(m.group(1)), int(m.group(2)))
        s = s[:m.start()].strip()
    text_contains = None
    if s.lower().startswith("text."):
        text_contains = s[5:]
        css = "*:contains(" + _css_escape_arg(text_contains) + ")"
    elif s.lower().startswith("class."):
        css = "." + s[6:]
    elif s.lower().startswith("id."):
        css = "#" + s[3:]
    elif s.lower().startswith("tag."):
        css = s[4:]
    else:
        css = s
    if css.strip() == "":
        raise UnsupportedSelector(f"empty legacy step {seg!r}")
    # Validate selector now (raises UnsupportedSelector early)
    parse_selector_list(css)
    return {"raw": seg, "css": css, "index": index, "exclude": exclude, "range": range_spec}


def _css_escape_arg(s: str) -> str:
    # selector :contains argument is sent through parse_compound which strips quotes
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def legacy_query_nodes(root: Node, rule: str) -> tuple[list[Node], str]:
    steps, extractor = parse_legacy_rule(rule)
    current = [root]
    for step in steps:
        found = []
        seen = set()
        for parent in current:
            try:
                matches = query_selector_all(parent, step["css"])
            except UnsupportedSelector:
                raise
            for node in matches:
                if id(node) not in seen:
                    seen.add(id(node)); found.append(node)
        if step["exclude"]:
            nf = len(found)
            excl = {i if i >= 0 else nf + i for i in step["exclude"]}
            found = [n for i, n in enumerate(found) if i not in excl]
        if step["index"] is not None:
            idx = step["index"]
            found = [found[idx]] if -len(found) <= idx < len(found) else []
        elif step["range"] is not None:
            a, b = step["range"]
            found = found[a:b]
        current = found
        if not current:
            break
    return current, extractor


def extract_from_node(node: Node, extractor: str, base_url: str | None = None) -> str:
    ex = (extractor or "text").lower()
    if ex in ("text", "all"):
        return re.sub(r"[ \t\r\f\v]+", " ", node.raw_text()).strip()
    if ex == "owntext":
        return re.sub(r"\s+", " ", node.own_text()).strip()
    if ex == "html":
        return node.inner_html()
    if ex == "textnodes":
        return "\n".join((c if isinstance(c, str) else c.raw_text()) for c in node.children if not (isinstance(c, Node) and c.tag in ("script", "style")))
    abs_flag = False
    if ex.startswith("abs:"):
        abs_flag = True; ex = ex[4:]
    if ex.startswith("data-"):
        pass
    val = node.attrs.get(ex, "")
    if abs_flag and base_url:
        val = urljoin(base_url, val)
    return val


# ---------------- XPath subset ----------------

_XPATH_STEP = re.compile(r"^([A-Za-z_][\w\-]*|\*)((?:\[[^\]]*\])*)$")


def xpath_eval(root: Node, expr: str):
    """Evaluate a useful XPath subset. Returns list[Node] or list[str]."""
    s = expr.strip()
    if not s:
        raise UnsupportedXPath("empty xpath")
    if s.startswith("//"):
        desc = True; s = s[2:]
    elif s.startswith("/"):
        desc = False; s = s[1:]
    else:
        desc = False
    raw_steps = []
    buf = []
    depth = 0
    quote = None
    i = 0
    axis_desc = desc
    while i < len(s):
        ch = s[i]
        if quote:
            buf.append(ch)
            if ch == quote: quote = None
            i += 1; continue
        if ch in ("'", '"'):
            quote = ch; buf.append(ch); i += 1; continue
        if ch == "[": depth += 1
        elif ch == "]": depth = max(0, depth - 1)
        if ch == "/" and depth == 0:
            raw_steps.append((axis_desc, "".join(buf).strip()))
            buf = []
            axis_desc = False
            if i + 1 < len(s) and s[i + 1] == "/":
                axis_desc = True; i += 2
            else:
                i += 1
            continue
        buf.append(ch); i += 1
    raw_steps.append((axis_desc, "".join(buf).strip()))
    current = [root]
    string_result = None
    for axis_desc, step in raw_steps:
        if not step:
            continue
        if step == ".":
            continue
        if step == "..":
            current = [n.parent for n in current if isinstance(n, Node) and n.parent is not None]
            continue
        if step in ("text()", "node()"):
            vals = []
            for n in current:
                vals.append(n.raw_text())
            string_result = vals
            current = []
            break
        m = re.match(r"^@([\w:\-]+)$", step)
        if m:
            vals = [n.attrs.get(m.group(1).lower(), "") for n in current]
            string_result = [v for v in vals if v != ""]
            current = []
            break
        # predicates at end
        preds = re.findall(r"\[([^\]]*)\]", step)
        base = re.sub(r"\[[^\]]*\]", "", step).strip()
        if base in ("", "."):
            candidates = current
        elif base == "*":
            candidates = []
            for n in current:
                candidates.extend(_xpath_axis(n, axis_desc, None))
        else:
            if not re.fullmatch(r"[A-Za-z_][\w\-]*", base):
                raise UnsupportedXPath(f"unsupported step {step!r}")
            candidates = []
            for n in current:
                candidates.extend(_xpath_axis(n, axis_desc, base.lower()))
        # apply predicates
        for pred in preds:
            candidates = _xpath_filter(candidates, pred.strip())
        current = candidates
        if not current:
            break
    if string_result is not None:
        return string_result
    return current


def _xpath_axis(node: Node, descendant: bool, tag: str | None):
    if descendant:
        pool = list(node.iter_elements())
    else:
        pool = node.elements
    if tag is None:
        return pool
    return [n for n in pool if n.tag == tag]


def _xpath_filter(nodes, pred):
    m = re.fullmatch(r"not\(\s*@([\w:-]+)\s*\)", pred)
    if m:
        return [n for n in nodes if m[1].lower() not in n.attrs]
    m = re.fullmatch(r"position\(\)\s*(>=|<=|>|<)\s*(\d+)", pred)
    if m:
        import operator
        compare = {">": operator.gt, "<": operator.lt, ">=": operator.ge, "<=": operator.le}[m[1]]
        return [n for i, n in enumerate(nodes, 1) if compare(i, int(m[2]))]
    if re.fullmatch(r"\d+", pred):
        pos = int(pred)
        return [nodes[pos - 1]] if 1 <= pos <= len(nodes) else []
    if pred == "last()":
        return [nodes[-1]] if nodes else []
    m = re.match(r'''^@([\w:\-]+)\s*=\s*(['"])(.*?)\2$''', pred)
    if m:
        return [n for n in nodes if n.attrs.get(m.group(1).lower()) == m.group(3)]
    m = re.match(r"^@([\w:\-]+)$", pred)
    if m:
        return [n for n in nodes if m.group(1).lower() in n.attrs]
    m = re.match(r'''^contains\(\s*@([\w:\-]+)\s*,\s*(['"])(.*?)\2\s*\)$''', pred)
    if m:
        return [n for n in nodes if m.group(3) in n.attrs.get(m.group(1).lower(), "")]
    m = re.match(r'''^contains\(\s*text\(\)\s*,\s*(['"])(.*?)\1\s*\)$''', pred)
    if m:
        return [n for n in nodes if m.group(2) in n.raw_text()]
    m = re.match(r'''^text\(\)\s*=\s*(['"])(.*?)\1$''', pred)
    if m:
        return [n for n in nodes if n.raw_text().strip() == m.group(2)]
    m = re.match(r"^position\(\)\s*=\s*(\d+)$", pred)
    if m:
        pos = int(m.group(1)); return [nodes[pos - 1]] if 1 <= pos <= len(nodes) else []
    m = re.match(r'''^@class\s*=\s*(['"])(.*?)\1$''', pred)
    if m:
        return [n for n in nodes if n.attrs.get("class") == m.group(2)]
    raise UnsupportedXPath(f"unsupported predicate [{pred}]")
