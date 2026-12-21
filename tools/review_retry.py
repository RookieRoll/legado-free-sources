"""Recheck public homepages and merge reviewed retry candidates only."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
import argparse
import hashlib
import json
import re

from legado_audit.compat import adapt, dynamic
from legado_audit.dom import parse_html
from legado_audit.publication import endpoints, excluded, flagged
from legado_audit.sites import site_key
from legado_audit.verifier import HttpClient
from retry_sources import JOBS, LOG, read_json, route_key
from prepare_release import EXPORT, META, REPORT, write, sites

HOME = Path("cache/retry-home-v3.json")


def origin(e):
    url = urlsplit(e["book_url"])
    return f"{url.scheme}://{url.netloc}/"


def flagged_home(doc):
    # Some sites use an unrelated display name and only label the genre in metadata.
    return any(flagged(text) for tag in doc.iter_elements()
               if tag.tag in ("a", "title", "meta")
               for text in (tag.raw_text(), tag.attrs.get("href",""), tag.attrs.get("content","")))


def screen_home(passed, refresh=False):
    cache = read_json(HOME) if HOME.exists() else {}
    client = HttpClient(timeout=8, max_retries=1, min_interval=1)

    def inspect(url):
        r = client.fetch(url)
        if not r.ok or site_key(r.final_url) != site_key(url):
            return url, "unavailable"
        doc = parse_html(r.text)
        links = [tag.raw_text() for tag in doc.iter_elements() if tag.tag == "a"]
        if flagged_home(doc):
            return url, "flagged"
        if len(links)<3:
            return url, "unavailable"
        return url, "ok"

    pending = sorted({origin(v["evidence"]) for v in passed if refresh and cache.get(origin(v["evidence"])) != "flagged"})
    with ThreadPoolExecutor(8) as pool:
        cache.update(pool.map(inspect, pending))
    if pending:
        write(HOME,cache)
    return cache


def signature(src, ev):
    # The same named provider may serve identical book and TOC paths on two domains.
    brand = re.sub(r"[^一-鿿a-zA-Z]", "", src["bookSourceName"])
    return brand, urlsplit(ev["book_url"]).path, urlsplit(ev["toc_url"]).path


def classify(src, ev, home, seen, blocked, aliases):
    keys = endpoints(dict(evidence=ev))
    if len(keys)!=1 or "" in keys:
        return "inconsistent"
    keys.add(site_key(src["bookSourceUrl"]))
    if keys & seen or signature(src,ev) in aliases:
        return "duplicate"
    if keys & blocked or excluded(src, dict(evidence=ev)):
        return "excluded"
    if dynamic(src) or adapt(src)[0]!=src:
        return "dynamic"
    samples = ev["samples"]
    if (len({s["sha256"] for s in samples})<2 or
            len({s["final_url"] for s in samples})<2 or
            not all(s["ok"] for s in samples) or
            ev["sampled_indices"][-1]<=ev["sampled_indices"][0]):
        return "sample"
    if re.search(r"(?i)(?:[?&](?:key|sign|token|auth|secret|pass|code)=|bearer\s|access.token|password=)",json.dumps([src,ev]).replace("key={{key}}", "query={{key}}")):
        return "review"
    status = home.get(origin(ev))
    if status!="ok":
        return "homepage_"+str(status)
    aliases.add(signature(src,ev))
    seen.update(keys)
    return "eligible"


def coverage(batch, records):
    """Every untested candidate needs a prior success or an identical failed route."""
    groups = Counter()
    skips = Counter()
    for group in batch["jobs"].values():
        winner = False
        unreachable = set()
        for rec in group:
            cid = rec["candidate_id"]
            if cid in records:
                groups[rec["round_group"]] += 1
                if records[cid]["status"] == "passed":
                    winner = True
                elif records[cid]["code"] in ("network","timeout","invalid_url") or records[cid]["code"].startswith("http_"):
                    unreachable.add(route_key(rec))
            elif winner:
                skips["prior_pass"] += 1
            elif route_key(rec) in unreachable:
                skips["same_unreachable_route"] += 1
            else:
                raise ValueError("untested route " + cid)
    return groups, skips


def review(merge=False):
    data = read_json(EXPORT)
    meta = read_json(META)
    snapshot = Path("reports/verified_sources.json")
    verified = read_json(snapshot)
    if hashlib.sha256(EXPORT.read_bytes()).hexdigest()!=verified["sha256"]:
        raise ValueError("previous snapshot differs from verified data")
    before = len(data)
    seen = {key for m in meta["items"] for key in endpoints(m) | {site_key(m["bookSourceUrl"])}}
    aliases = {signature(m,m["evidence"]) for m in meta["items"]}
    blocked = set(Path("tools/excluded_sites.txt").read_text("utf8").splitlines())
    batch = read_json(JOBS)
    by_id = {r["candidate_id"]:r for group in batch["jobs"].values() for r in group}
    records = {row["id"]:row for row in map(json.loads,LOG.read_text("utf8").splitlines())}
    passed = [v for k,v in records.items() if k in by_id and v["status"]=="passed"]
    home = screen_home(passed, refresh=not merge)
    added = []
    verdicts = {}
    for result in sorted(passed,key=lambda x:x["id"]):
        rec = by_id[result["id"]]
        src,ev = rec["source"],result["evidence"]
        decision = classify(src,ev,home,seen,blocked,aliases)
        verdicts[result["id"]] = decision
        print(result["id"],decision,src["bookSourceName"][:24],origin(ev),ev["access_path"],
              [x["chars"] for x in ev["samples"]])
        if decision != "eligible":
            continue
        from legado_audit.genre_filter import apply_filter
        filtered = apply_filter(src, {"evidence": ev})
        if filtered["action"] == "drop":
            verdicts[result["id"]] = "female_filtered"
            continue
        src = filtered["source"]
        host = next(iter(endpoints(dict(evidence=ev))))
        key = site_key(src["bookSourceUrl"])
        cid = "retry_"+result["id"]
        item = {k:rec.get(k) for k in ("repo","file","source_url","license","retrieved_at")}
        ev = {k:ev.get(k) for k in ("access_path","book_title","author","book_url","toc_url",
                                   "chapter_count","toc_extra_pages","sampled_indices","samples","redirects")}
        item.update(candidate_id=cid, canonical_site_key=host, original_site_keys=[key],
                    site_aliased=key!=host, bookSourceName=src["bookSourceName"],
                    bookSourceUrl=src["bookSourceUrl"], verified_at=result["verified_at"],
                    sanitization=["Script-free retry of "+result["id"],"Checked public homepage and distinct samples"],
                    evidence=ev)
        data.append(src)
        meta["items"].append(item)
        verified["results"].append(dict(candidate_id=cid, status="passed", access_path=ev["access_path"]))
        added.append(cid)
    counts = Counter(row["status"] for cid,row in records.items() if cid in by_id)
    print("review",dict(Counter(verdicts.values())),len(added),"out of",counts)
    if not merge:
        return
    if any(origin(v["evidence"]) not in home for v in passed):
        raise ValueError("run homepage checks before merging")

    if not all(any(rec["candidate_id"] in records for rec in group) for group in batch["jobs"].values()):
        raise ValueError("unfinished site queue")
    groups, skips = coverage(batch, records)
    now = datetime.now(timezone.utc).isoformat()
    if added:
        meta.update(generated_at=now,count=len(data))
        write(EXPORT,data)
        write(META,meta)
        verified["sha256"] = hashlib.sha256(EXPORT.read_bytes()).hexdigest()
        write(snapshot,verified)
        Path("SITES.md").write_text(sites(meta["items"]),"utf8",newline="\n")
    stats = dict(batch["plan"],generated_at=now, assessed=sum(batch["plan"]["before"].values()),
                 verification=dict(counts), tested=sum(counts.values()),
                 tested_groups=dict(groups), skipped_groups=dict(skips),
                 added_groups=dict(Counter(by_id[k]["round_group"] for k,v in verdicts.items() if v=="eligible")),
                 alternate_not_run=len(by_id)-sum(counts.values()),
                 reasons=dict(Counter(v["code"] for k,v in records.items() if k in by_id)),
                 review=dict(Counter(verdicts.values())),added=added,previous=before,total=len(data))
    write(Path("reports/retry_expanded.json"),stats)
    summary = REPORT.read_text("utf8").split("## 扩展解析与二次复验")[0].rstrip()
    summary += (f"\n\n## 扩展解析与二次复验\n\n原批 {stats['assessed']:,} 条逐条复评，其中 {len(by_id):,} 条进入联网队列，"
                f"覆盖 {stats['sites']:,} 个候选站点。按站验证 {stats['tested']:,} 条，"
                f"同站已通过或同一入口无法访问的 {stats['alternate_not_run']:,} 条备选未重复请求。"
                f"通过阅读路径并经筛选、首页复核和去重后新增 {len(added)} 站，由 {before} 站增至 {len(data)} 站。"
                "详见[复验统计](retry_expanded.json)。未支持的动态脚本没有执行，网络失败不代表永久失效。"
                "仅匿名 HTTP 抽样，未在安卓真机导入。\n")
    REPORT.write_text(summary,"utf8",newline="\n")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--merge",action="store_true")
    review(parser.parse_args().merge)
