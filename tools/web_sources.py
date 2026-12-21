"""Collect anonymous public reading lists. No credentials or imported scripts."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import gzip
import io
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from legado_audit.pipeline import analyze_candidates, select_best_per_site
from legado_audit.publication import flagged, select
from legado_audit.sites import site_key
from legado_audit.verifier import HttpClient, Verifier, VerifyConfig

FEEDS = [
    "https://bitbucket.org/xiu2/yuedu/raw/master/shuyuan",
    "https://shuyuan.nyasama.cc/shuyuan/665afdacc506a084c87c207f9d9ad4ec.json",
    "https://yuedu.xiu2.xyz/shuyuan",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1320.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1308.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1353.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1340.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1368.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1358.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1343.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1298.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1335.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1367.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/790.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/755.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1325.json",
    "https://www.yck2026.fun/yuedu/shuyuans/json/id/1366.json"
]
CACHE = Path("cache/web")
UNSAFE = re.compile(r"(?i)@js:|<js>|javascript:|bearer |authorization|access_token|api[_-]?key|cookie[\x22']?\s*:|<script|\b(?:eval|java|fetch)\s*[.(]")
SKIP = re.compile(r"(?i)漫画|有声|影视|广播剧|听书|视频|音乐|付费|试看|试读|音频|短剧|图源|图片|写真|\bVIP\b|福利|黄[色网]|H漫|禁书|黄站|色文|H书|小黄|黄网|肉屋|禁忌|乱伦|情色|成人|无码|番号")


def miao_links(client):
    import html
    url = "https://yuedu.miaogongzi.net/gx.html"
    response = client.fetch(url)
    pattern = r"""<h1[^>]*>([^<]+)</h1>|href=["']yuedu://booksource/importonline\?src=([^"']+)"""
    links = {}
    title = ""
    for heading, target in re.findall(pattern, response.text, re.I):
        if heading:
            title = html.unescape(heading.strip())
        elif target.startswith("https://"):
            links[html.unescape(target)] = title
    if not links:
        raise ValueError("No book-source import links found")
    return links


def unpack(data):
    if data.startswith(bytes.fromhex("1f8b")):
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as reader:
            data = reader.read(25_000_001)
    if len(data) > 25_000_000:
        return []
    return json.loads(data.decode("utf-8-sig"))


def collect(group):
    CACHE.mkdir(exist_ok=True, parents=True)
    client = HttpClient(timeout=9, max_retries=0, min_interval=1, max_bytes=22_000_000)
    records, audit = [], []
    links = miao_links(client) if group == "miao" else dict.fromkeys(FEEDS, "")
    for url, heading in links.items():
        if "漫画" in heading or flagged(heading):
            audit.append(dict(url=url, title=heading, status="excluded", count=0))
            continue
        res = client.fetch(url)
        try:
            rows = unpack(res.body) if res.ok and not res.truncated else []
        except (UnicodeError, ValueError, OSError, EOFError):
            rows = []
        if not isinstance(rows, list):
            rows = []
        ts = datetime.now(timezone.utc).isoformat()
        audit.append(dict(url=url, title=heading, status=res.status, count=len(rows), retrieved_at=ts,
                          truncated=res.truncated, size=len(res.body)))
        print(url, res.status, len(rows), flush=True)
        for idx, source in enumerate(rows):
            if not isinstance(source, dict):
                continue
            cid = "web_" + hashlib.sha256(f"{url}:{idx}".encode()).hexdigest()[:16]
            records.append(dict(candidate_id=cid, source=source, repo=urlsplit(url).hostname,
                                source_url=url, file=urlsplit(url).path, raw_index=idx,
                                retrieved_at=ts, dedup_new=True))
    (CACHE/f"{group}-feeds.json").write_text(json.dumps(audit), encoding="utf8")
    (CACHE/f"{group}-records.json").write_text(json.dumps(records, ensure_ascii=False), encoding="utf8")



def verify_new(reuse=False):
    import collections
    from legado_audit.publication import endpoints
    current = json.loads(Path("dist/legado-free-text-sources.meta.json").read_bytes())["items"]
    known = {key for m in current for key in endpoints(m) | {site_key(m["bookSourceUrl"])}}
    recs, feeds = [], []
    for prefix in ("miao-", "web-"):
        feeds.extend(json.loads((CACHE/(prefix+"feeds.json")).read_bytes()))
        recs.extend(json.loads((CACHE/(prefix+"records.json")).read_bytes()))
    blocked = set(Path("tools/excluded_sites.txt").read_text("utf8").split())
    for r in recs:
        s = r["source"]
        if flagged(s.get("bookSourceName")) or flagged(s.get("bookSourceGroup")):
            blocked.add(site_key(s.get("bookSourceUrl", "")))
    eligible = []
    for r in recs:
        s = r["source"]
        u = str(s.get("bookSourceUrl") or "")
        if not re.match(r"^https?://[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}(?:/|#|$)", u):
            continue
        if site_key(u) in known | blocked | {"sudugu.org"}:
            continue
        text = " ".join(str(s.get(k) or "") for k in ("bookSourceName", "bookSourceGroup", "bookSourceComment", "exploreUrl"))
        if SKIP.search(text) or flagged(text) or s.get("bookSourceType", 0) != 0:
            continue
        if s.get("loginUrl") or s.get("jsLib") or s.get("loginUi"):
            continue
        if UNSAFE.search(json.dumps(s, ensure_ascii=False)) or any(
                (s.get(k) or {}).get("webJs") for k in ("ruleContent", "ruleSearch") if isinstance(s.get(k), dict)):
            continue
        eligible.append(r)
    analysis = analyze_candidates(eligible)
    jobs = [d["pending"] for d in analysis["sites"].values() if d["pending"]]
    print("raw, screened, pending rules, sites", len(recs), len(eligible), len(analysis["pending"]), len(jobs), flush=True)
    config = VerifyConfig(timeout=5, max_retries=0, host_min_interval=0.7)
    client = HttpClient(timeout=5, max_retries=0, min_interval=0.7)
    audit = analysis["audit"]
    def run(group):
        for r in group:
            key = r["candidate_id"]
            if key in finished:
                if audit[key]["status"] == "passed":
                    break
                continue
            try:
                result = Verifier(config, client).verify(r["source"], key)
            except Exception as exc:
                result = dict(status="failed", reason_code=type(exc).__name__)
            entry = audit[key]
            for field in ("status","reason_code","access_path","evidence","started_at","elapsed_sec","http_stats"):
                if field in result:
                    entry[field] = result[field]
            if result["status"] == "passed":
                break
        return {r["candidate_id"]:audit[r["candidate_id"]] for r in group}
    saved = CACHE/"attempts.jsonl"
    finished = set()
    if saved.exists() and reuse:
        for line in saved.read_text("utf8").splitlines():
            rows = json.loads(line)
            for cid in rows:
                if cid in audit and rows[cid]["site_key"] == audit[cid]["site_key"]:
                    audit[cid].update(rows[cid])
                    finished.add(cid)
    from concurrent.futures import as_completed
    with ThreadPoolExecutor(16) as pool, saved.open("a" if reuse else "w", encoding="utf8") as log:
        futures = [pool.submit(run, g) for g in jobs if not all(r["candidate_id"] in finished for r in g)]
        for f in as_completed(futures):
            print(json.dumps(f.result(), ensure_ascii=False), file=log, flush=True)
    picked = select_best_per_site(audit, analysis["sources_by_id"], {})
    rows = list(zip(picked["export"], picked["export_meta"]))
    rows = [(s, m) for s, m in rows if not endpoints(m) & (known | blocked)]
    kept, _ = select(rows, audit.values())
    stats = dict(raw=len(recs), filtered=len(eligible), sites=len(jobs),
                 # Unverified entries are alternatives skipped after a working result on the same site.
                 status=dict(collections.Counter(audit[r["candidate_id"]]["status"] for r in analysis["pending"])),
                 retained=len(kept))
    print(stats)
    (CACHE/"review.json").write_text(json.dumps(dict(rows=kept, feeds=feeds, statistics=stats), ensure_ascii=False),encoding="utf8")


def merge(approved):
    """Merge explicitly reviewed candidate IDs, and never replace a prior site."""
    from prepare_release import EXPORT, META, REPORT, write, sites
    from legado_audit.publication import endpoints, excluded
    from legado_audit.genre_filter import apply_filter, meta_with_filter_notes
    review = json.loads((CACHE/"review.json").read_bytes())
    manifest = json.loads(META.read_bytes())
    data = json.loads(EXPORT.read_bytes())
    evidence = Path("reports/verified_sources.json")
    checked = json.loads(evidence.read_bytes())
    if checked["sha256"] != hashlib.sha256(EXPORT.read_bytes()).hexdigest():
        raise ValueError("old export checksum mismatch")
    seen = {key for m in manifest["items"] for key in endpoints(m) | {site_key(m["bookSourceUrl"])}}
    added = []
    for source, meta in review["rows"]:
        cid = meta["candidate_id"]
        if cid not in approved:
            continue
        keys = endpoints(meta) | {site_key(source["bookSourceUrl"])}
        blocked = set(Path("tools/excluded_sites.txt").read_text("utf8").splitlines())
        filtered = apply_filter(source, meta)
        if filtered["action"] == "drop":
            raise ValueError("conflict: female/genre filter: " + cid)
        source = filtered["source"]
        meta = meta_with_filter_notes(meta, filtered)
        if (seen | blocked) & keys or excluded(source, meta) or len(endpoints(meta)) != 1:
            raise ValueError("conflict: " + cid)
        seen.update(keys)
        data.append(source)
        added.append(cid)
        manifest["items"].append({k: v for k, v in meta.items()
                                  if k not in ("duplicate_sources", "alternatives")})
        checked["results"].append(dict(candidate_id=cid, status="passed",
                                       access_path=meta["evidence"]["access_path"]))
    if set(added) != set(approved):
        raise ValueError("missing evidence for requested ID")
    manifest.update(count=len(data), generated_at=datetime.now(timezone.utc).isoformat())
    write(EXPORT, data)
    write(META, manifest)
    checked["sha256"] = hashlib.sha256(EXPORT.read_bytes()).hexdigest()
    write(evidence, checked)
    Path("SITES.md").write_text(sites(manifest["items"]), encoding="utf8", newline="\n")
    write(Path("reports/public_feeds.json"), dict(feeds=review["feeds"],
          statistics=review["statistics"], added=added, published_count=len(data),
          generated_at=manifest["generated_at"]))
    report = REPORT.read_text("utf8").split("## 站外增量")[0].rstrip()
    report += (f"\n\n## 站外增量\n\n[公开合集记录](public_feeds.json) 本轮新增 {len(added)} 条，"
               f"合并后共 {len(data)} 条。见 [最新网站清单](../SITES.md)。\n")
    REPORT.write_text(report, encoding="utf8", newline="\n")

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reuse-cache", action="store_true")
    parser.add_argument("--merge", nargs="+", metavar="REVIEWED_ID")
    args = parser.parse_args()
    if args.merge:
        merge(args.merge)
    else:
        if not args.reuse_cache:
            collect("web")
            collect("miao")
        verify_new(args.reuse_cache)
