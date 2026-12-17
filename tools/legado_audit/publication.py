"""Publish only sources that satisfy the reading list's genre and site criteria."""
from pathlib import Path
import re
import unicodedata
from urllib.parse import unquote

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
    ev = meta["evidence"]
    fields = [value for key, value in source.items() if not key.startswith("_")]
    fields.extend([ev.get("book_title"), ev.get("book_url"), ev.get("toc_url")])
    for sample in ev["samples"]:
        fields.extend([sample.get("chapter_name"), sample.get("final_url")])
    return any(flagged(v) for v in fields)


def select(rows, results):
    blocked = set((Path(__file__).resolve().parents[1] / 'excluded_sites.txt').read_text('utf8').splitlines())
    for record in results:
        if flagged(record.get("name")):
            blocked.update((record.get("canonical_site_key"), record.get("site_key")))
    blocked.discard(None)
    blocked.discard("")
    eligible = []
    for source, meta in rows:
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
        rank = (meta["stability_score"], site_key(source["bookSourceUrl"]) == host)
        if host not in best or rank > best[host][0]:
            best[host] = (rank, source, meta)
    return [(s, m) for _, s, m in best.values()], approved
