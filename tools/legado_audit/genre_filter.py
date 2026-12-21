"""Female-oriented / romance / danmei filtering.

Two policies share the same female-category cleaning logic:

* ``apply_female_filter`` (used for the independent 2026-12-20 snapshot and
  its validator): only female/romance/danmei evidence is acted on.  The
  snapshot's original policy deliberately did not apply the default list's
  legacy adult/BL blocklist or markers, and this rework must not expand that
  blocklist to it.
* ``apply_filter(..., legacy=True)`` (used by the default list and the
  publication/auto-update gate): keeps the default list's existing legacy
  checks after cleaning female discovery categories.

Sites are dropped only for female/romance/danmei dedicated evidence (name,
brand/alias, or a menu containing only those categories).  General sites keep
search/detail/toc/content and all unrelated categories; only explicit
female/romance/danmei discovery entries and female sections are removed.
"""
from __future__ import annotations

import copy
import json
import re
import unicodedata
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from .sites import site_key

ROOT = Path(__file__).resolve().parents[1]
BLOCKLIST_PATH = ROOT / "excluded_sites.txt"

# Female / romance / danmei brands with dedicated evidence (name + known
# domain aliases / menus verified in the catalogue review).  General or
# mixed sites such as 次元姬, 格格党, 思兔, 甜梦文库, 疯情书库, 溜达小说 are
# intentionally not in this list.
DEDICATED_BRANDS = (
    "四月天", "豆花", "福书", "52书库", "五二书库", "52shuku", "po18", "po文学", "po文屋", "po脸红",
    "海棠", "御书屋", "御宅屋", "御书文", "腐文", "渣女", "鲤鱼乡",
)
DEDICATED_HOSTS = {
    "4yt.net", "bgnovel.com", "douhuawenxue.com", "fushuw.org", "fushutxt.cc",
    "xianqihaotianmi.org", "52blxs.com", "52shuku123.org", "po5.net", "po.net",
}

DEDICATED_NAME_RE = re.compile(
    r"女频|女頻|女生|女性|言情|现言|現言|古言|耽美|耽女|纯爱|純愛|百合|"
    r"(?<![A-Za-z])(?:BL|GL)(?![A-Za-z])|ＢＬ|ＧＬ|腐女|腐文|腐书|腐向|腐宅|乙女|渣女|"
    + "|".join(re.escape(x) for x in DEDICATED_BRANDS if x not in ("腐文", "渣女")),
    re.I,
)

# Explicit female-channel / romance / danmei category titles and URL slugs.
# Generic tropes such as 种田/年代/民国/反攻/zhainan are deliberately absent.
FEMALE_CATEGORY_RE = re.compile(
    r"女频|女頻|女生|女性|女强|女強|女尊|女配|女向|女推荐|女推薦|女总字数|女總字數|女点击|女點擊|"
    r"言情|现言|現言|古言|耽美|耽女|纯爱|純愛|百合|(?<![A-Za-z])(?:BL|GL)(?![A-Za-z])|ＢＬ|ＧＬ|"
    r"宫斗|宮鬥|宅斗|宅鬥|甜宠|甜寵|婚恋|婚戀|豪门总裁|總裁豪門|总裁豪门|豪門總裁|乙女|腐女|腐文|腐书|腐向|腐宅|罗曼史|羅曼史",
    re.I,
)
FEMALE_URL_RE = re.compile(
    r"(?:^|[/_.?=&-])(?:nv(?:sheng|pin|fang|zun|qiang|pei)?|yanqing|yanqin|danmei|baihe|bl|gl|"
    r"dushiyanqing|xianyan|guyan|female|romance)(?:[/_.?=&-]|$)",
    re.I,
)
URL_HOST_RE = re.compile(r"https?://[^/\s'\"<>]+", re.I)
GENERIC_MENU_RE = re.compile(
    r"^(?:首页|主页|完本|全本|完结|榜单|排行榜?|排行|最新|最近更新|最新更新|全部|全部分类|书库|分类|"
    r"分类浏览|小说|其他|其它|热门|推荐|精品|精选|新书|入库|字数|更新|总榜|月榜|周榜|日榜|"
    r"作品分类|子榜单|出版|次元|更多|全部小说|完结小说|全本小说)$"
)


def _norm(text) -> str:
    s = unicodedata.normalize("NFKC", str(text or ""))
    s = re.sub(r"[\u200b-\u200f\ufeff]", "", s)
    return re.sub(r"\s+", "", s)


def _legacy_flagged(value) -> bool:
    from .publication import flagged
    return flagged(value)


def _blocked_hosts() -> set[str]:
    if not BLOCKLIST_PATH.exists():
        return set()
    return {line.strip().lower() for line in BLOCKLIST_PATH.read_text(encoding="utf-8").splitlines() if line.strip()}


def all_blocked_hosts() -> set[str]:
    """Default-list legacy blocklist plus female/danmei alias domains."""
    return _blocked_hosts() | set(DEDICATED_HOSTS)


def _source_hosts(source: dict) -> set[str]:
    urls = re.split(r",\s*(?=(?:https?://|[A-Za-z0-9-]+\.[A-Za-z]))", str(source.get("bookSourceUrl") or ""))
    out = set()
    for u in urls:
        u = u.strip()
        if not u:
            continue
        out.add(site_key(u))
        try:
            h = urlsplit(u if "://" in u else "http://" + u).hostname or ""
        except ValueError:
            h = ""
        if h:
            out.add(h.lower().rstrip("."))
    out.discard("")
    return out


def dedicated_female_reason(source: dict) -> str | None:
    """Name/brand/alias evidence only; general groups and mixed menus are not enough."""
    for h in sorted(_source_hosts(source)):
        if h in DEDICATED_HOSTS:
            return f"female_alias_domain:{h}"
    if DEDICATED_NAME_RE.search(_norm(source.get("bookSourceName") or "")):
        return "dedicated_name_or_brand"
    return None


def label_is_dedicated(name) -> bool:
    return bool(DEDICATED_NAME_RE.search(_norm(name)))


def _legacy_flag(source: dict, skip_explore: bool = False) -> str | None:
    for key, value in source.items():
        if key.startswith("_") or (skip_explore and key == "exploreUrl"):
            continue
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if _legacy_flagged(text):
            return key
    return None


def _heading_kind(title: str, url: str) -> str | None:
    s = _norm(title)
    if not s:
        return None
    bare = re.sub(r"^[^\w\u4e00-\u9fff]+|[^\w\u4e00-\u9fff]+$", "", s)
    bare = bare.replace("—", "").replace("-", "").replace("_", "").replace("=", "")
    if not bare:
        return None
    has_url = bool(str(url or "").strip())
    female_word = any(w in bare for w in ("女频", "女頻", "女生", "女性"))
    male_word = any(w in bare for w in ("男频", "男頻", "男生"))
    section_word = any(w in bare for w in ("频道", "專區", "专区", "分类推荐", "分類推薦"))
    if female_word and not male_word:
        if section_word or (bare in ("女频", "女頻", "女生", "女性") and not has_url):
            return "female"
    if male_word and not female_word:
        if section_word or (bare in ("男频", "男頻", "男生") and not has_url):
            return "male"
    if any(w in bare for w in ("频道", "专区")):
        return "neutral"
    if not has_url and any(w in bare for w in ("分类推荐", "分类浏览", "作品分类", "子榜单", "排行榜", "榜单")):
        return "neutral"
    return None


def _has_female_url_text(text) -> bool:
    """Female slug in a URL path/query; ignore scheme+host so ``bl.`` hosts don't match."""
    return bool(FEMALE_URL_RE.search(URL_HOST_RE.sub("", str(text or ""))))


def _is_female_entry(title: str, url: str) -> bool:
    s = _norm(title)
    if s and FEMALE_CATEGORY_RE.search(s):
        return True
    u = str(url or "")
    return bool(u and _has_female_url_text(u))


def _meaningful_count(items: list) -> int:
    n = 0
    for item in items:
        if isinstance(item, dict):
            title = _norm(item.get("title", ""))
            url = str(item.get("url") or "").strip()
        else:
            raw = str(item or "")
            title, url = (_norm(raw.split("::", 1)[0]), raw.split("::", 1)[1].strip()) if "::" in raw else (_norm(raw), "")
        if url and title and not GENERIC_MENU_RE.match(title):
            n += 1
    return n


def _loads_static_menu(exp: str):
    """Parse JSON, or a static JS object literal with unquoted style keys.

    No script is executed: only bare identifier keys and trailing commas are
    normalised before json.loads, so mixed static menus can still be split.
    """
    try:
        return json.loads(exp)
    except Exception:
        pass
    t = re.sub(r"(?<=[{,])\s*([A-Za-z_][A-Za-z0-9_]*)\s*:", r'"\1":', exp)
    t = re.sub(r",\s*([}\]])", r"\1", t)
    try:
        return json.loads(t)
    except Exception:
        return None


def _clean_json_menu(exp: str):
    data = _loads_static_menu(exp)
    if data is None:
        return None, None
    is_obj = isinstance(data, dict)
    items = [data] if is_obj else data if isinstance(data, list) else None
    if items is None:
        return None, None
    kept, removed = [], []
    in_female = False
    for item in items:
        if not isinstance(item, dict):
            kept.append(item)
            continue
        title, url = str(item.get("title") or ""), str(item.get("url") or "")
        kind = _heading_kind(title, url)
        if kind == "female":
            in_female = True
            removed.append(title)
            continue
        if kind in ("male", "neutral"):
            in_female = False
            kept.append(item)
            continue
        if in_female or _is_female_entry(title, url):
            removed.append(title)
            continue
        kept.append(item)
    if not removed:
        return exp, []
    if _meaningful_count(kept) == 0:
        return None, removed
    out = kept[0] if is_obj and len(kept) == 1 else kept
    return json.dumps(out, ensure_ascii=False, separators=(",", ":")), removed


def _clean_text_menu(exp: str):
    kept_lines, removed = [], []
    in_female = False
    for line in exp.splitlines():
        if not line.strip():
            kept_lines.append(line)
            continue
        sep = "&&" if "&&" in line else "\n"
        segments = line.split("&&") if sep == "&&" else [line]
        kept_segs = []
        for seg in segments:
            stripped = seg.strip()
            if not stripped:
                if sep == "&&":
                    kept_segs.append(seg)
                continue
            if "::" in stripped:
                title, url = (x.strip() for x in stripped.split("::", 1))
            else:
                title, url = stripped, ""
            kind = _heading_kind(title, url)
            if kind == "female":
                in_female = True
                removed.append(title)
                continue
            if kind in ("male", "neutral"):
                in_female = False
                kept_segs.append(seg)
                continue
            if in_female or _is_female_entry(title, url):
                removed.append(title)
                continue
            kept_segs.append(seg)
        if not kept_segs:
            continue
        kept_lines.append("&&".join(kept_segs) if sep == "&&" else kept_segs[0])
    if not removed:
        return exp, []
    remaining = []
    for line in kept_lines:
        if not line.strip():
            continue
        for seg in (line.split("&&") if "&&" in line else [line]):
            title, url = (x.strip() for x in seg.split("::", 1)) if "::" in seg else (seg, "")
            remaining.append({"title": title, "url": url})
    if _meaningful_count(remaining) == 0:
        return None, removed
    return "\n".join(kept_lines).strip("\n"), removed


def _is_dynamic_js(exp: str) -> bool:
    st = exp.strip()
    if not st:
        return False
    if st.startswith("@js:") or st.startswith("<js>"):
        return True
    return "::" not in st and any(x in st for x in ("JSON.stringify", "java.ajax", "var sort", "function("))


def _search_usable(source: dict, access_path: str | None = None) -> bool:
    if access_path == "explore":
        return False
    return bool(str(source.get("searchUrl") or "").strip()) and isinstance(source.get("ruleSearch"), dict) and bool(source["ruleSearch"].get("bookList"))


def _clean_explore(source: dict, access_path: str | None = None):
    exp = str(source.get("exploreUrl") or "")
    if not exp.strip():
        return "keep", source, [], []
    st = exp.strip()
    if st.startswith("[") or st.startswith("{"):
        cleaned, removed = _clean_json_menu(exp)
        if cleaned is None and removed:
            return "drop", None, removed, ["only_female_categories_in_menu"]
        if cleaned is None and removed is None:
            if FEMALE_CATEGORY_RE.search(exp) or _has_female_url_text(exp):
                if _search_usable(source, access_path):
                    out = copy.deepcopy(source)
                    out.update(enabledExplore=False, exploreUrl="", ruleExplore={})
                    return "modify", out, [], ["disabled_explore_dynamic_mixed_unsafe_split"]
                return "drop", None, [], ["dynamic_mixed_menu_unsafe_split_without_usable_search"]
            return "keep", source, [], []
        if removed:
            out = copy.deepcopy(source)
            out["exploreUrl"] = cleaned
            if not str(cleaned or "").strip():
                out["enabledExplore"] = False
            return "modify", out, removed, ["removed_female_explore_categories"]
        return "keep", source, [], []
    if _is_dynamic_js(exp):
        if not (FEMALE_CATEGORY_RE.search(exp) or _has_female_url_text(exp)):
            return "keep", source, [], []
        if _search_usable(source, access_path):
            out = copy.deepcopy(source)
            out.update(enabledExplore=False, exploreUrl="", ruleExplore={})
            return "modify", out, [], ["disabled_explore_dynamic_mixed_unsafe_split"]
        return "drop", None, [], ["dynamic_mixed_menu_unsafe_split_without_usable_search"]
    cleaned, removed = _clean_text_menu(exp)
    if cleaned is None:
        return "drop", None, removed, ["only_female_categories_in_menu"]
    if removed:
        out = copy.deepcopy(source)
        out["exploreUrl"] = cleaned
        if not str(cleaned or "").strip():
            out["enabledExplore"] = False
        return "modify", out, removed, ["removed_female_explore_categories"]
    return "keep", source, [], []


def _apply(source: dict, meta: dict | None, access_path: str | None, legacy: bool) -> dict:
    if access_path is None and meta:
        access_path = (meta.get("evidence") or {}).get("access_path")
    reason = dedicated_female_reason(source)
    if reason:
        return {"action": "drop", "source": None, "reasons": [reason], "removed_categories": [], "changes": []}
    if legacy:
        legacy_flag = _legacy_flag(source, skip_explore=True)
        if legacy_flag:
            return {"action": "drop", "source": None, "reasons": [f"legacy_flagged:{legacy_flag}"], "removed_categories": [], "changes": []}
    action, new_source, removed, changes = _clean_explore(source, access_path)
    if action == "drop":
        return {"action": "drop", "source": None, "reasons": changes or ["female_dedicated_menu"], "removed_categories": removed, "changes": []}
    group = str(source.get("bookSourceGroup") or "")
    if re.fullmatch(r"[🌸 ]*(?:女频|女頻|女生)", group.strip()):
        new_source = dict(new_source, bookSourceGroup="综合")
        changes.append("relabel_general_source")
        action = "modify"
    if action == "modify":
        if legacy:
            leftover = _legacy_flag(new_source)
            if leftover:
                return {"action": "drop", "source": None, "reasons": [f"legacy_flagged_after_clean:{leftover}"], "removed_categories": removed, "changes": []}
        return {"action": "modify", "source": new_source, "reasons": ["female_categories_removed_from_explore"], "removed_categories": removed, "changes": changes}
    if legacy:
        leftover = _legacy_flag(source)
        if leftover:
            return {"action": "drop", "source": None, "reasons": [f"legacy_flagged:{leftover}"], "removed_categories": [], "changes": []}
    return {"action": "keep", "source": source, "reasons": [], "removed_categories": [], "changes": []}


def apply_female_filter(source: dict, meta: dict | None = None, access_path: str | None = None) -> dict:
    """Snapshot policy: female/romance/danmei filter only (no legacy adult/BL blocklist)."""
    return _apply(source, meta, access_path, legacy=False)


def apply_filter(source: dict, meta: dict | None = None, access_path: str | None = None, legacy: bool = True) -> dict:
    """Default-list / auto-update policy: legacy checks retained plus female filter."""
    return _apply(source, meta, access_path, legacy=legacy)


def meta_with_filter_notes(meta: dict, res: dict) -> dict:
    m = copy.deepcopy(meta)
    if res.get("action") == "modify":
        notes = list(m.get("sanitization") or [])
        for ch in res.get("changes") or []:
            if ch == "relabel_general_source":
                note = "Reclassified general source"
            else:
                note = ("Removed female/romance/danmei categories from explore menu: " + ", ".join(res.get("removed_categories") or [])) if ch == "removed_female_explore_categories" else "Disabled discovery: dynamic mixed menu cannot be split safely; search path retained"
            if note not in notes:
                notes.append(note)
        m["sanitization"] = notes
    return m


def filter_catalogue(sources: list, metas: list | None = None, label: str = "", legacy: bool = True) -> dict:
    if metas is not None and len(metas) != len(sources):
        raise ValueError("sources/metas length mismatch")
    kept_sources = []
    kept_metas = [] if metas is not None else None
    records = []
    for idx, src in enumerate(sources):
        meta = metas[idx] if metas is not None else None
        access = (meta.get("evidence") or {}).get("access_path") if meta else None
        res = apply_filter(src, meta, access, legacy=legacy)
        final_index = None if res["action"] == "drop" else len(kept_sources)
        records.append({
            "label": label, "original_index": idx, "final_index": final_index,
            "bookSourceName": src.get("bookSourceName"),
            "bookSourceUrl": src.get("bookSourceUrl"), "host": site_key(str(src.get("bookSourceUrl") or "")),
            "bookSourceGroup": src.get("bookSourceGroup"), "action": res["action"], "reasons": res["reasons"],
            "removed_categories": res["removed_categories"], "changes": res["changes"],
        })
        if res["action"] == "drop":
            continue
        kept_sources.append(res["source"])
        if kept_metas is not None:
            kept_metas.append(meta_with_filter_notes(meta, res))
    removed_counts = Counter()
    for rec in records:
        for title in rec["removed_categories"]:
            removed_counts[_norm(title) or "(blank)"] += 1
    summary = {
        "label": label, "legacy_policy": legacy, "input_count": len(sources), "kept_count": len(kept_sources),
        "dropped_count": sum(1 for r in records if r["action"] == "drop"),
        "modified_count": sum(1 for r in records if r["action"] == "modify"),
        "unchanged_count": sum(1 for r in records if r["action"] == "keep"),
        "removed_menu_entries_total": sum(len(r["removed_categories"]) for r in records),
        "removed_menu_distinct_titles": len(removed_counts),
        "removed_menu_top_titles": dict(removed_counts.most_common(50)),
        "drop_reason_counts": dict(Counter(r["reasons"][0].split(":")[0] for r in records if r["action"] == "drop")),
        "change_counts": dict(Counter(ch for r in records for ch in r["changes"])),
    }
    out = {"sources": kept_sources, "records": records, "summary": summary}
    if metas is not None:
        out["metas"] = kept_metas
    return out
