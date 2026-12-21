"""Female-oriented / romance / danmei catalogue filtering.

The project already filters adult/BL markers and a domain blocklist in
``publication.py`` / ``excluded_sites.txt``.  This module adds the owner's
follow-up rule:

* drop dedicated female/romance/danmei sites, their domain aliases and
  dedicated entrances;
* keep male-oriented and general sites;
* for general sites, remove female categories (and their discovery links)
  from ``exploreUrl`` while keeping search/detail/toc/content and unrelated
  categories;
* if a purely dynamic discovery menu contains female categories and cannot
  be split safely, disable discovery only when search is usable; otherwise
  drop the site instead of breaking its only discovery route.

The filter is deterministic and idempotent: filtering an already filtered
source returns it unchanged with no changes recorded.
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

# Brand/domain aliases of dedicated female/romance/BL catalogues, including
# aliases that were already in the legacy blocklist or that expose a
# female-only channel under another domain.
DEDICATED_BRANDS = (
    "四月天", "次元姬", "豆花文学", "豆花", "福书网", "福书", "52书库", "五二书库", "52shuku",
    "格格党", "溜达小说", "甜梦文库", "疯情书库", "萝莉文学", "渣女小说",
)
DEDICATED_HOSTS = {
    "4yt.net", "bgnovel.com", "ciyuanji.com", "douhuawenxue.com", "fushuw.org", "fushutxt.cc",
    "xianqihaotianmi.org", "52shuku123.org", "po5.net", "po.net",
    "rdqsdy.net", "alshuan.com", "haogushi8.cc", "liudatxt.com",
}

# Legacy publication.flagged pattern (kept here only to avoid an import cycle;
# callers still use publication.flagged as the source of truth).
EXPLICIT_DEDICATED_NAME_RE = re.compile(
    r"女频|女生(?:小说|频道|专区|分类|推荐)?|女性|言情|现言|古言|纯爱|耽美|耽女|百合|腐女|腐文|腐书|"
    r"(?<![A-Za-z])(?:BL|GL|BG)(?![A-Za-z])|ＢＬ|ＧＬ|ＢＧ|po[-_ ]?18|高辣|辣文|肉文|肉屋|成人|禁书|"
    r"海棠|御书屋|御宅屋|御书文|欲望社|萝莉文学|渣女小说|疯情书库|甜梦文库|"
    + "|".join(re.escape(x) for x in DEDICATED_BRANDS if x not in ("豆花", "福书")),
    re.I,
)

EXPLICIT_DEDICATED_GROUP_RE = re.compile(
    r"女频|女頻|女生|言情|耽美|耽女|纯爱|純愛|百合|腐|涩文|涩涩|成人书源|特殊书源|禁书|禁書|PO18|海棠|御宅|御书|御書|欲望社|"
    r"高辣|肉文|(?<![A-Za-z])(?:BL|GL)(?![A-Za-z])|🔞|🈲",
    re.I,
)

# Category titles / URL slugs that are female, romance, danmei, BL/GL or adult.
FEMALE_CATEGORY_RE = re.compile(
    r"女频|女頻|女生|女性|女强|女強|女尊|女配|女向|女推荐|女推薦|女总字数|女總字數|女点击|女點擊|万人迷|萬人迷|娇妻|嬌妻|萌宝|萌寶|团宠|團寵|王妃|嫡女|"
    r"神医.{0,4}妃|神醫.{0,4}妃|冷宫|冷宮|宫斗|宮鬥|宅斗|宅鬥|宫闱|宮闈|闺阁|閨閣|言情|现言|現言|古言|婚恋|婚戀|恋爱|戀愛|罗曼史|羅曼史|罗曼|羅曼|浪漫青春|青春言情|"
    r"青春甜宠|青春甜寵|甜宠|甜寵|虐心|虐恋|虐戀|宠文|寵文|总裁|總裁|豪门|豪門|星光璀璨|民国|民國|纯爱|純愛|耽美|百合|"
    r"(?<![A-Za-z])(?:BL|GL|BG|NPH)(?![A-Za-z])|ＢＬ|ＧＬ|ＢＧ|ＮＰ|腐|玻璃|基佬|乙女|美攻|年下|年上|"
    r"双性|雙性|强受|強受|反攻|诱受|誘受|男男|男同|同志|高辣|辣文|浓情|濃情|情欲|情慾|情色|色情|成人|禁书|禁書|海棠|御宅|御书|御書|"
    r"欲望社|脸红|臉紅|涩涩|澀澀|肉文|肉肉|肉书屋|肉書屋|肉色|肉欲|肉慾|彩虹|两性伦理|兩性倫理|古风世情|古風世情|女频衍生|女頻衍生|玄幻言情|女频悬疑|女頻懸疑|"
    r"职场婚恋|職場婚戀|快穿|种田文|種田文|种田|種田|年代",
    re.I,
)

FEMALE_URL_RE = re.compile(
    r"(?:^|[/_.?=&-])(?:nv(?:sheng|pin|fang)?|yanqing|yanqin|danmei|baihe|bl|gl|zongcai|haomen(?:zongcai)?|"
    r"gongdou|zhainan|langmanqingchun|dushiyanqing|xianyan|guyan|female|romance)(?:[/_.?=&-]|$)",
    re.I,
)

# Titles that are only layout/chrome, not a content genre.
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
    # Lazy import avoids publication <-> genre_filter import cycle.
    from .publication import flagged
    return flagged(value)


def _blocked_hosts() -> set[str]:
    if not BLOCKLIST_PATH.exists():
        return set()
    return {line.strip().lower() for line in BLOCKLIST_PATH.read_text(encoding="utf-8").splitlines() if line.strip()}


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


def all_blocked_hosts() -> set[str]:
    """Legacy blocklist plus female/adult alias domains used by publication gate."""
    return _blocked_hosts() | set(DEDICATED_HOSTS)


def label_is_dedicated(name) -> bool:
    return bool(EXPLICIT_DEDICATED_NAME_RE.search(_norm(name)))


def meta_with_filter_notes(meta: dict, res: dict) -> dict:
    m = copy.deepcopy(meta)
    if res.get("action") == "modify":
        notes = list(m.get("sanitization") or [])
        for ch in res.get("changes") or []:
            note = ("Removed female/romance/BL categories from explore menu: " + ", ".join(res.get("removed_categories") or [])) if ch == "removed_female_explore_categories" else "Disabled discovery: dynamic mixed menu cannot be split safely; search path retained"
            if note not in notes:
                notes.append(note)
        m["sanitization"] = notes
    return m


def dedicated_reason(source: dict) -> str | None:
    """Return why a source is a dedicated female/romance/danmei/adult site."""
    hosts = _source_hosts(source)
    blocked = _blocked_hosts()
    for h in sorted(hosts):
        if h in blocked:
            return f"legacy_excluded_domain:{h}"
        if h in DEDICATED_HOSTS:
            return f"female_alias_domain:{h}"
    name = str(source.get("bookSourceName") or "")
    group = str(source.get("bookSourceGroup") or "")
    if EXPLICIT_DEDICATED_NAME_RE.search(_norm(name)):
        return "dedicated_name_marker"
    if EXPLICIT_DEDICATED_GROUP_RE.search(_norm(group)):
        return "dedicated_group_marker"
    return None


def _legacy_non_menu_flag(source: dict) -> str | None:
    """Legacy flagged markers outside exploreUrl (reused old filter)."""
    for key, value in source.items():
        if key.startswith("_") or key in ("exploreUrl",):
            continue
        if isinstance(value, str):
            text = value
        elif isinstance(value, (dict, list)):
            text = json.dumps(value, ensure_ascii=False)
        else:
            continue
        if _legacy_flagged(text):
            return key
    return None


def _legacy_any_flag(source: dict) -> str | None:
    for key, value in source.items():
        if key.startswith("_"):
            continue
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if _legacy_flagged(text):
            return key
    return None


def _heading_kind(title: str, url: str) -> str | None:
    """Identify a section heading (not a normal genre item)."""
    s = _norm(title)
    if not s:
        return None
    # Normalise common decorative wrappers/dashes before matching headings.
    bare = re.sub(r"^[^\w\u4e00-\u9fff]+|[^\w\u4e00-\u9fff]+$", "", s)
    bare = bare.replace("—", "").replace("-", "").replace("_", "").replace("=", "")
    if not bare:
        return None
    is_female = any(w in bare for w in ("女频", "女頻", "女生", "女性"))
    is_male = ("男频" in bare or "男生" in bare)
    heading_words = ("频道", "专区", "分类推荐", "分类浏览", "作品分类", "子榜单", "排行榜", "榜单")
    has_url = bool(str(url or "").strip())
    if is_female:
        if any(w in bare for w in ("频道", "专区", "分类推荐")):
            return "female"
        if bare in ("女频", "女生", "女性") and not has_url:
            return "female"
        return None
    if is_male:
        if any(w in bare for w in ("频道", "专区", "分类推荐")):
            return "male"
        if bare in ("男频", "男生") and not has_url:
            return "male"
        return None
    if any(w in bare for w in ("频道", "专区")):
        return "neutral"
    if not str(url or "").strip() and any(w in bare for w in heading_words):
        return "neutral"
    return None


def _is_female_entry(title: str, url: str) -> bool:
    s = _norm(title)
    if s and FEMALE_CATEGORY_RE.search(s):
        return True
    u = str(url or "")
    if u and FEMALE_URL_RE.search(u):
        return True
    return False


def _meaningful_count(items: list) -> int:
    n = 0
    for item in items:
        if isinstance(item, dict):
            title = _norm(item.get("title", ""))
            url = str(item.get("url") or "").strip()
        else:
            raw = str(item or "")
            if "::" in raw:
                title, url = _norm(raw.split("::", 1)[0]), raw.split("::", 1)[1].strip()
            else:
                title, url = _norm(raw), ""
        if url and title and not GENERIC_MENU_RE.match(title):
            n += 1
    return n


def _clean_json_menu(exp: str):
    try:
        data = json.loads(exp)
    except Exception:
        return None
    is_obj = isinstance(data, dict)
    items = [data] if is_obj else data if isinstance(data, list) else None
    if items is None:
        return None
    kept = []
    removed = []
    in_female = False
    for item in items:
        if not isinstance(item, dict):
            kept.append(item)
            continue
        title = str(item.get("title") or "")
        url = str(item.get("url") or "")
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


def _split_line_segments(line: str):
    if "&&" in line:
        return line.split("&&"), "&&"
    return [line], "\n"


def _clean_text_menu(exp: str):
    lines = exp.splitlines()
    kept_lines = []
    removed = []
    in_female = False
    for line in lines:
        if not line.strip():
            kept_lines.append(line)
            continue
        segments, sep = _split_line_segments(line)
        kept_segs = []
        for seg in segments:
            stripped = seg.strip()
            if not stripped:
                if sep == "&&":
                    kept_segs.append(seg)
                continue
            if "::" in stripped:
                title, url = stripped.split("::", 1)
                title = title.strip()
                url = url.strip()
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
        if sep == "&&":
            kept_lines.append("&&".join(kept_segs))
        else:
            kept_lines.append(kept_segs[0] if len(kept_segs) == 1 else "&&".join(kept_segs))
    if not removed:
        return exp, []
    # Count meaningful remaining entries.
    remaining = []
    for line in kept_lines:
        if not line.strip():
            continue
        for seg in _split_line_segments(line)[0]:
            remaining.append({"title": seg.split("::", 1)[0] if "::" in seg else seg,
                              "url": seg.split("::", 1)[1] if "::" in seg else ""})
    if _meaningful_count(remaining) == 0:
        return None, removed
    return "\n".join(kept_lines).strip("\n"), removed


def _is_dynamic_js(exp: str) -> bool:
    st = exp.strip()
    if not st:
        return False
    if st.startswith("@js:") or st.startswith("<js>"):
        return True
    # Top-level JS array generator without a title::url line format.
    if "::" not in st and ("JSON.stringify" in st or "java.ajax" in st or "var sort" in st or "function(" in st):
        return True
    return False


def _search_usable(source: dict, access_path: str | None = None) -> bool:
    if access_path == "explore":
        return False
    search_url = str(source.get("searchUrl") or "").strip()
    rs = source.get("ruleSearch")
    return bool(search_url) and isinstance(rs, dict) and bool(rs.get("bookList"))


def _clean_explore(source: dict, access_path: str | None = None):
    exp = str(source.get("exploreUrl") or "")
    if not exp.strip():
        return "keep", source, [], []
    st = exp.strip()
    changes = []
    if st.startswith("[") or st.startswith("{"):
        cleaned, removed = _clean_json_menu(exp)
        if cleaned is None:
            if removed:  # all remaining entries are female/chrome-only
                return "drop", None, removed, ["only_female_categories_in_menu"]
            # JSON-like but unparseable: treat as unsafe dynamic if female markers exist.
            if FEMALE_CATEGORY_RE.search(exp):
                if _search_usable(source, access_path):
                    out = copy.deepcopy(source)
                    out["enabledExplore"] = False
                    out["exploreUrl"] = ""
                    out["ruleExplore"] = {}
                    return "modify", out, [], ["disabled_explore_dynamic_mixed_unsafe_split"]
                return "drop", None, [], ["dynamic_mixed_menu_unsafe_split_without_usable_search"]
            return "keep", source, [], []
        if removed:
            out = copy.deepcopy(source)
            out["exploreUrl"] = cleaned
            if not str(cleaned or "").strip():
                out["enabledExplore"] = False
            changes.append("removed_female_explore_categories")
            return "modify", out, removed, changes
        return "keep", source, [], []
    if _is_dynamic_js(exp):
        if not (FEMALE_CATEGORY_RE.search(exp) or EXPLICIT_DEDICATED_GROUP_RE.search(exp) or _legacy_flagged(exp)):
            return "keep", source, [], []
        if _search_usable(source, access_path):
            out = copy.deepcopy(source)
            out["enabledExplore"] = False
            out["exploreUrl"] = ""
            out["ruleExplore"] = {}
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
        changes.append("removed_female_explore_categories")
        return "modify", out, removed, changes
    return "keep", source, [], []


def apply_filter(source: dict, meta: dict | None = None, access_path: str | None = None) -> dict:
    """Classify and (if needed) sanitize one source.

    Returns dict: action keep|modify|drop, source (new or original), reasons,
    removed_categories, changes.
    """
    if access_path is None and meta:
        access_path = (meta.get("evidence") or {}).get("access_path")
    reason = dedicated_reason(source)
    if reason:
        return {"action": "drop", "source": None, "reasons": [reason], "removed_categories": [], "changes": []}
    legacy = _legacy_non_menu_flag(source)
    if legacy:
        return {"action": "drop", "source": None, "reasons": [f"legacy_flagged:{legacy}"], "removed_categories": [], "changes": []}
    action, new_source, removed, changes = _clean_explore(source, access_path)
    if action == "drop":
        return {"action": "drop", "source": None, "reasons": changes or ["female_dedicated_menu"], "removed_categories": removed, "changes": []}
    if action == "modify":
        # Re-run legacy checks on the sanitized source; leftover explicit markers
        # in other fields mean it is not a clean general source.
        leftover = _legacy_any_flag(new_source)
        if leftover:
            return {"action": "drop", "source": None, "reasons": [f"legacy_flagged_after_clean:{leftover}"], "removed_categories": removed, "changes": []}
        if new_source.get("exploreUrl", None):
            # Ensure at least one non-female genre remains after cleaning.
            exp = new_source.get("exploreUrl") or ""
            if exp.strip().startswith("["):
                try:
                    arr = json.loads(exp)
                    if _meaningful_count(arr) == 0:
                        return {"action": "drop", "source": None, "reasons": ["only_female_categories_in_menu"], "removed_categories": removed, "changes": []}
                except Exception:
                    pass
        return {"action": "modify", "source": new_source, "reasons": ["female_categories_removed_from_explore"], "removed_categories": removed, "changes": changes}
    leftover = _legacy_any_flag(source)
    if leftover:
        return {"action": "drop", "source": None, "reasons": [f"legacy_flagged:{leftover}"], "removed_categories": [], "changes": []}
    return {"action": "keep", "source": source, "reasons": [], "removed_categories": [], "changes": []}


def filter_catalogue(sources: list, metas: list | None = None, label: str = "") -> dict:
    """Filter a catalogue list and optionally aligned metadata items.

    Returns kept sources, kept metadata (if provided), per-index reconciliation
    records, and summary counts.
    """
    if metas is not None and len(metas) != len(sources):
        raise ValueError("sources/metas length mismatch")
    kept_sources = []
    kept_metas = [] if metas is not None else None
    records = []
    for idx, src in enumerate(sources):
        meta = metas[idx] if metas is not None else None
        access = (meta.get("evidence") or {}).get("access_path") if meta else None
        res = apply_filter(src, meta, access)
        rec = {
            "label": label,
            "original_index": idx,
            "bookSourceName": src.get("bookSourceName"),
            "bookSourceUrl": src.get("bookSourceUrl"),
            "host": site_key(str(src.get("bookSourceUrl") or "")),
            "bookSourceGroup": src.get("bookSourceGroup"),
            "action": res["action"],
            "reasons": res["reasons"],
            "removed_categories": res["removed_categories"],
            "changes": res["changes"],
        }
        records.append(rec)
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
        "label": label,
        "input_count": len(sources),
        "kept_count": len(kept_sources),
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
