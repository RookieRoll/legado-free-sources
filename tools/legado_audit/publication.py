"""Publish only sources that satisfy the reading list's genre and site criteria."""
from pathlib import Path
import re
import unicodedata
from urllib.parse import unquote

from .cache import EXCLUSION_FLAG_KEY
from .sites import site_key

EXCLUDED = re.compile(
    r"耽[美腐]|纯爱|男男|男同(?:性|志|小说)|腐女|腐文|腐书|腐宅|腐小说|同志小说|双男主|断袖|主[攻受]|"
    r"耽[文書书]|丹美|danmei|yaoi|(?<![a-z])bl(?![a-z])|boys.?love|blnovel|blxsw|blshuge|blxs|po18bl|鲤鱼乡|"
    r"🔞|🈲|18\s*(?:禁|[+＋]|岁|限|成年|以下|以上|未满)|R[- ]?18(?!\d)|成人|情色|色情|限制[級级]|黃文|黄文|小黄书|"
    r"肉[文书色肉欲]|辣文|高[HＨ]|[HＨ](?:文|小说|漫画)|NPH|(?<![a-z])NSFW|sex(?:book|novel)|erotic|porn|"
    r"御[书書宅]|海棠|PO[-_ ]?18|PO文|版主|欲望社|脸红心跳|涩涩|狼人小说|琼明神女录|御女天下|被清冷剑尊灌满|"
    r"haitang|yushuwu|yuzhaiwu|rouwen|roushu|banzhu|yuwangshe|blbook|腐向|耽\s*美",
    re.I,
)

def flagged(value):
    text = unicodedata.normalize("NFKC", unquote(str(value or "")))
    return "🈲" in str(value) or bool(EXCLUDED.search(re.sub(r"[\u200b-\u200f\ufeff]", "", text)))


def endpoints(meta):
    ev = meta["evidence"]
    return {site_key(x["final_url"]) for x in ev["samples"]} | {
        site_key(ev[k]) for k in ("book_url", "toc_url")
    }


def excluded(source, meta):
    # New female/genre filter handles dedicated sites and mixed discovery menus;
    # keep checking evidence fields with the legacy adult/BL marker list.
    from .genre_filter import apply_filter
    if apply_filter(source, meta).get("action") == "drop":
        return True
    ev = meta["evidence"]
    if ev.get(EXCLUSION_FLAG_KEY) is True:
        return True
    fields = [ev.get("book_title"), ev.get("book_url"), ev.get("toc_url")]
    for sample in ev["samples"]:
        fields.extend([sample.get("chapter_name"), sample.get("final_url")])
    return any(flagged(v) for v in fields)


def select(rows, results):
    from .genre_filter import filter_catalogue, all_blocked_hosts, label_is_dedicated
    blocked = all_blocked_hosts()
    for record in results:
        if flagged(record.get("name")) or label_is_dedicated(record.get("name")):
            blocked.update((record.get("canonical_site_key"), record.get("site_key")))
    blocked.discard(None)
    blocked.discard("")
    # Apply the female/romance/danmei and mixed-menu rules first so that a
    # general site with female categories is sanitised instead of discarded by
    # the legacy whole-source marker check.
    catalogue = filter_catalogue([source for source, _ in rows], [meta for _, meta in rows], "publication_select", legacy=True)
    # A filtered-out site/alias still taints the whole endpoint/site group (same
    # rule as the legacy excluded() branch below).
    for rec in catalogue["records"]:
        if rec["action"] == "drop":
            source, meta = rows[rec["original_index"]]
            blocked.update(endpoints(meta))
            blocked.update({meta.get("canonical_site_key"), site_key(source.get("bookSourceUrl"))})
    blocked.discard(None)
    blocked.discard("")
    rows_after_filter = list(zip(catalogue["sources"], catalogue["metas"]))
    eligible = []
    for source, meta in rows_after_filter:
        hosts = endpoints(meta)
        keys = hosts | {meta["canonical_site_key"], site_key(source["bookSourceUrl"])}
        if excluded(source, meta):
            blocked.update(keys)
        elif len(hosts) == 1 and "" not in hosts:
            eligible.append((source, meta, keys, next(iter(hosts))))
    best = {}
    approved = 0
    for source, meta, keys, host in eligible:
        if keys & blocked:
            continue
        approved += 1
        try:
            stability = float(meta.get("stability_score"))
        except (TypeError, ValueError):
            stability = float("-inf")
        rank = (stability, site_key(source["bookSourceUrl"]) == host)
        if host not in best or rank > best[host][0]:
            best[host] = (rank, source, meta)
    return [(s, m) for _, s, m in best.values()], approved
