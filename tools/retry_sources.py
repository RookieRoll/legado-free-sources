"""Re-evaluate rejected rules against a fixed original report, without running source JS."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import re

from legado_audit.pipeline import load_raw_candidates
from legado_audit.publication import endpoints, excluded, flagged
from legado_audit.sites import site_key
from legado_audit.verifier import pre_screen_source, Verifier, VerifyConfig
from legado_audit.compat import adapt

CACHE = Path("cache")
META = Path("dist/legado-free-text-sources.meta.json")
JOBS = CACHE / "retry-jobs-v3.json"
LOG = CACHE / "retry-results-v3.jsonl"


def read_json(p):
    return json.loads(p.read_bytes())


def prepare(root):
    if LOG.exists():
        raise ValueError("use a fresh copy for a new batch, or --verify to resume")
    before = read_json(root / "reports/verification_results.json")["results"]
    selected = {r["candidate_id"]:r["reason_code"] for r in before if r.get("status")=="unsupported"}
    del before
    raw = load_raw_candidates(root)["raw"]
    batch = {r["candidate_id"]:r for r in raw if r["candidate_id"] in selected}
    del raw
    if set(batch) != set(selected):
        raise ValueError("original report and source snapshot disagree")
    current = read_json(META)["items"]
    known = {host for m in current for host in endpoints(m) | {site_key(m["bookSourceUrl"])}}
    blocked = set(Path("tools/excluded_sites.txt").read_text("utf8").splitlines())
    stats, jobs = Counter(), defaultdict(list)
    selected_ids = []
    old_log = CACHE / "retry-results-v2.jsonl"
    prior = {row["id"]:row["code"] for row in map(json.loads,old_log.read_bytes().splitlines())} if old_log.exists() else {}
    previous = CACHE / "retry-jobs-v2.json"
    old = dict(read_json(previous)["decisions"]) if previous.exists() else {}
    routes = Counter()
    for cid, rec in batch.items():
        original = rec["source"]
        src, reason = adapt(original)
        host = site_key(original["bookSourceUrl"])
        if not reason:
            screen = pre_screen_source(src)
            if screen:
                reason = screen["reason_code"]
        if not reason:
            if host in blocked or any(flagged(v) for v in original.values()):
                reason = "excluded"
            elif host in known:
                reason = "already_listed"
            elif re.search(r'(?i)authorization|cookie:|access_token|api[_-]?key=|password=|bearer\s', json.dumps(src)):
                reason = "non_anonymous"
            else:
                path = ("expanded" if old.get(cid) not in (None, "queue") else
                        "retest" if cid in prior else "alternate" if old else "fresh")
                routes[path] += 1
                jobs[host].append(dict(rec,source=src,round_group=path))
        selected_ids.append((cid, reason or "queue"))
        stats[reason or "queue"] += 1
    plan = dict(before=dict(Counter(selected.values())), decisions=dict(stats), sites=len(jobs), routes=dict(routes))
    for group in jobs.values():
        group.sort(key=lambda r: (r["round_group"]=="retest", r["round_group"]=="alternate"))
    print(plan,flush=True)
    CACHE.mkdir(exist_ok=True)
    JOBS.write_text(json.dumps(dict(plan=plan,jobs=jobs,decisions=selected_ids),ensure_ascii=False),"utf8")


def route_key(rec):
    fields = ("bookSourceUrl", "searchUrl", "exploreUrl", "header")
    return json.dumps([rec["source"].get(k) for k in fields], sort_keys=True)


def verify(workers, timeout, only_sites=None):
    import threading
    import time
    from legado_audit.verifier import HttpClient
    from urllib.parse import urlsplit
    from legado_audit.rules import UnsupportedRule

    class Reader(HttpClient):
        def fetch(self, url, method="GET", **kwargs):
            if method.upper() not in ("GET","POST") or urlsplit(url).port not in (None,80,443):
                raise UnsupportedRule("nonstandard request")
            return super().fetch(url,method=method,**kwargs)

    plan = read_json(JOBS)
    jobs = {k:v for k,v in plan["jobs"].items() if only_sites is None or k in only_sites}
    outcomes = {}
    if LOG.exists():
        for line in LOG.read_text("utf8").splitlines():
            v = json.loads(line)
            outcomes[v["id"]] = v
    cfg = VerifyConfig(timeout=timeout,max_retries=0,host_min_interval=0.8,
                       keywords=("斗破苍穹","三国演义","凡人修仙传"), max_search_keywords=3)
    engine = Verifier(cfg,Reader(timeout=timeout,max_retries=0,min_interval=0.8))
    lock = threading.Lock()
    blocked = set(Path("tools/excluded_sites.txt").read_text("utf8").splitlines())
    def run(group):
        unreachable = set()
        for rec in group:
            cid = rec["candidate_id"]
            route = route_key(rec)
            if cid in outcomes:
                prior = outcomes[cid]
                if prior["status"] == "passed":
                    break
                if prior["code"] in ("network", "timeout", "http_403", "http_404", "http_429", "http_503"):
                    unreachable.add(route)
                continue
            if route in unreachable:
                continue
            row = {"id":cid,"round_group":rec["round_group"]}
            try:
                v = engine.verify(rec["source"], cid)
                row.update(status=v["status"], code=v["reason_code"])
                if not v["access_path"] and v["category"] == "network":
                    unreachable.add(route)
                if v["status"] == "passed":
                    ev = dict(v["evidence"], access_path=v["access_path"])
                    hosts = endpoints(dict(evidence=ev))
                    if len(hosts)!=1 or hosts & blocked or excluded(rec["source"],dict(evidence=ev)):
                        row.update(status="excluded",code="endpoint_or_content")
                    else:
                        row.update(evidence=ev,verified_at=v["started_at"])
            except Exception as error:
                row.update(status="error",code=type(error).__name__)
            with lock:
                out.write(json.dumps(row, ensure_ascii=False)+"\n")
                out.flush()
                outcomes[cid] = row
                if len(outcomes)%250==0:
                    print(len(outcomes),time.strftime("%H:%M:%S"),flush=True)
            if row["status"]=="passed":
                break
    with LOG.open("a",encoding="utf8") as out, ThreadPoolExecutor(workers) as pool:
        list(pool.map(run,sorted(jobs.values(),key=len,reverse=True)))
    print(Counter(r["status"] for r in outcomes.values()))


if __name__ == "__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--prepare",type=Path,help="read a frozen project snapshot")
    p.add_argument("--verify",action="store_true")
    p.add_argument("--workers",type=int,default=12)
    p.add_argument("--timeout",type=float,default=6)
    args=p.parse_args()
    if args.prepare:
        prepare(args.prepare)
    if args.verify:
        verify(args.workers,args.timeout)
