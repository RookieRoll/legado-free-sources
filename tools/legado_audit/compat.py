"""Build a script-free reading route without changing upstream inputs."""
import json
import re

from .rules import detect_js_unsupported, split_rule_options
from .pipeline import sanitize_source

SCRIPT = re.compile(r'@js:|<js>|javascript:|\bwebView\b["\x27]?\s*:\s*true|\bwebJs\b', re.I)
BASIC = ("bookSourceName", "bookSourceUrl", "bookSourceType", "bookSourceGroup",
         "bookUrlPattern", "header", "ruleSearch", "ruleExplore", "searchUrl", "exploreUrl",
         "ruleBookInfo", "ruleToc", "ruleContent", "enabled", "enabledExplore")
OPTIONAL = {
    "ruleSearch": ("kind", "intro", "coverUrl", "lastChapter", "wordCount", "checkKeyWord"),
    "ruleExplore": ("kind", "intro", "coverUrl", "lastChapter", "wordCount"),
    "ruleBookInfo": ("kind", "intro", "coverUrl", "lastChapter", "wordCount", "canReName", "updateTime"),
    "ruleToc": ("updateTime",),
}


def dynamic(obj):
    if isinstance(obj, dict):
        return any((str(k).lower().endswith("js") and bool(v)) or dynamic(v) for k,v in obj.items())
    if isinstance(obj, list):
        return any(dynamic(v) for v in obj)
    return isinstance(obj, str) and bool(SCRIPT.search(obj))



def basic_fields(data):
    """Translate only exact structural patterns. Unknown scripts stay unsupported."""
    info = data.get("ruleBookInfo")
    if isinstance(info, dict):
        init = str(info.get("init") or "").strip()
        if init.startswith("@put:") and init.endswith("}"):
            # Inline local string selectors only. Never interpret expressions or evaluate JS.
            literal = re.sub(r'([,{]\s*)(\w+)\s*:', r'\1"\2":', init[5:])
            try:
                local = json.loads(literal)
            except ValueError:
                local = None
            if isinstance(local, dict) and all(isinstance(x,str) and not dynamic(x) for x in local.values()):
                for key, value in info.items():
                    m = re.fullmatch(r"@get:\{(\w+)\}", str(value).strip())
                    if m and m[1] in local:
                        info[key] = local[m[1]]
                del info["init"]
    for name in ("ruleSearch","ruleExplore","ruleBookInfo","ruleToc","ruleContent"):
        group = data.get(name)
        if not isinstance(group, dict):
            continue
        for field, value in list(group.items()):
            if not isinstance(value, str):
                continue
            m = re.fullmatch(r"\{\{@@([^{}]+)\}\}", value.strip())
            if m:
                group[field] = value = m[1]
            if field in ("chapterName","name","author"):
                # Plain title before a result.replace formatter still provides a title.
                m = re.fullmatch(r"([^<\n]+?)\s*@js:\s*result\s*\.replace\(.+",value,re.S)
                if m and "@" not in m[1][:1]:
                    group[field] = m[1].strip()
            if field in ("chapterUrl","bookUrl","tocUrl","nextContentUrl","nextTocUrl"):
                group[field] = re.sub(r"##\$##,\s*\{\s*['\"]webView['\"]\s*:\s*true\s*\}\s*$", "", value)



RUNTIME = re.compile(r"@(?:put|get):|java\.|cookie\.|source\.get|<script|<webview|@webview:|\{\{[^}]*[;=]", re.I)


def plain_selector(value):
    """Recognise a single literal selector lookup. Do not evaluate expressions."""
    if not isinstance(value, str):
        return value
    text = value.strip()
    match = re.fullmatch(
        r"""(?:@js:\s*|<js>\s*)java\.getString\(\s*(['"])([^'"\\\n]+)\1\s*\)\s*;?\s*(?:</js>)?""",
        text, re.I)
    if match and not dynamic(match[2]) and not RUNTIME.search(match[2]):
        return match[2]
    match = re.fullmatch(r"(.+?)\s*@js:\s*result\.trim\(\)\s*;?", text, re.I)
    if match and not dynamic(match[1]):
        return match[1].strip()
    return value


def expand_static(data):
    search = data.get("searchUrl")
    if isinstance(search,str):
        # The normal URL builder already encodes the search term.
        data["searchUrl"] = re.sub(
            r"""\{\{\s*(?:java\.)?encodeURI(?:Component)?\(\s*key\s*\)\s*\}\}""",
            "{{key}}", search)
    for name in ("ruleSearch","ruleExplore","ruleBookInfo","ruleToc","ruleContent"):
        group = data.get(name)
        if not isinstance(group, dict):
            continue
        for field, value in list(group.items()):
            if not isinstance(value,str):
                continue
            value = plain_selector(value)
            if field in OPTIONAL.get(name,()) and RUNTIME.search(value):
                del group[field]
                continue

            if field == "nextContentUrl" and "@js:" in value:
                selector, script = value.split("@js:",1)
                compact = re.sub(r"\s+","",script).replace("'",'"')
                # These three common forms only keep a numbered continuation URL.
                test = re.fullmatch(
                    r'(?:varnext=)?/_(\\d(?:\+|\{1,2\}))\\?\.html/\.test\(result\)\?result:"";?(?:next;?)?',compact)
                if test and selector.strip() and not dynamic(selector):
                    value = selector.strip() + r"##^(?!.*_" + test[1] + r"\.html).*$"
                elif compact == 'if(result){result=result[0].includes("_")?result:"";}' and selector.strip():
                    value = selector.strip() + r"##^[^_]+$"
            if field in ("name","author","chapterName","bookUrl","chapterUrl"):
                # Unused local assignments are discarded. Remaining @get references reject the route.
                value = re.sub(r"(?i)(?<=\S)\s*@put:\s*\{[\w\s:,'\".$@#\[\]-]+\}\s*$", "", value)
            if field == "replaceRegex" and name == "ruleContent" and "{{" in value:
                # Optional decoration must not use the book or chapter context.
                if not dynamic(value) and not RUNTIME.search(value):
                    del group[field]
                    continue
            group[field] = value


def adapt(source):
    """Keep complete book/TOC/content steps. Remove only optional metadata and unused routes."""
    data, _ = sanitize_source({k: source[k] for k in BASIC if k in source})
    basic_fields(data)
    expand_static(data)
    # Try plain HTTP only when WebView is a request option with no scripted setup.
    if isinstance(data.get("searchUrl"), str):
        url, opts = split_rule_options(data["searchUrl"])
        if opts.get("webView") is True and not (set(opts) - {"webView","method","body","headers","charset"}):
            opts.pop("webView")
            data["searchUrl"] = url + (","+json.dumps(opts,ensure_ascii=False) if opts else "")
    for field, optional in OPTIONAL.items():
        group = data.get(field)
        if isinstance(group, dict):
            for key in optional:
                if key in group and dynamic(group[key]):
                    del group[key]
    for mode in ("Search", "Explore"):
        url, rules = mode.lower()+"Url", "rule"+mode
        group = data.get(rules)
        if (not data.get(url) or not isinstance(group, dict) or not group.get("bookList")
                or dynamic(group) or dynamic(data[url])
                or RUNTIME.search(json.dumps([group,data[url]],ensure_ascii=False))):
            data.pop(url, None)
            data.pop(rules, None)
    data["enabledExplore"] = bool(data.get("exploreUrl"))
    if not data.get("searchUrl") and not data.get("exploreUrl"):
        return None, "no_static_route"
    if RUNTIME.search(json.dumps(data,ensure_ascii=False)):
        return None, "variable_or_runtime"
    if dynamic(data) or detect_js_unsupported(data):
        return None, "dynamic_reading_path"
    return data, None
