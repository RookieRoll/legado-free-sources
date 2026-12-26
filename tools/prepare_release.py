"""Prepare the public snapshot after build.py. No network requests."""
import argparse
import copy
import hashlib
import html
import json
from pathlib import Path
from urllib.parse import urlsplit

from legado_audit.publication import endpoints, select
from legado_audit.sites import identity_token, site_key

EXPORT = Path("dist/legado-free-text-sources.json")
META = EXPORT.with_suffix(".meta.json")
REPORT = Path("reports/verification_report.md")


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8", newline="\n")


def sites(items):
    lines = ["# 阅读书源网站清单", "",
             f"共 {len(items)} 条。入口取自阅读 App 配置，正文域名取自实际抽查章节。搜索和发现表示本次验证走通的路径。", "",
             "| 书源名 | 配置入口 | 正文域名 | 验证路径 | 上游仓库 |",
             "| --- | --- | --- | --- | --- |"]
    for m in sorted(items, key=lambda m: m["bookSourceName"]):
        ev = m["evidence"]
        route = "搜索" if ev["access_path"] == "search" else "发现"
        name = html.escape(" ".join(m["bookSourceName"].split())).replace("|", "&#124;")
        host = urlsplit(m["bookSourceUrl"]).hostname
        final = urlsplit(ev["samples"][0]["final_url"]).hostname
        lines.append(f"| {name} | {host} | {final} | {route} | {m['repo']} |")
    return "\n".join(lines) + "\n"


def fix_sudugu(source):
    host = urlsplit(source["bookSourceUrl"]).hostname
    if host == "www.sudugu.org":
        source.update(bookSourceName="速读谷520", bookSourceUrl="https://www.sudugu520.com/",
                      searchUrl="/i/sor.aspx?key={{key}}")
    if host in ("www.sudugu.org", "www.sudugu520.com", "www.suduguu.com"):
        source["ruleContent"]["nextContentUrl"] = "@css:.prenext a:contains(下一页)@href"
        source["ruleToc"]["nextTocUrl"] = "@css:#pages a.gr@href"
        source["ruleSearch"]["checkKeyWord"] = "没钱修什么仙" if host == "www.suduguu.com" else "剑来"
        return True
    return False

def direct(s, m, result):
    if result["status"] != "passed" or result["access_path"] != "search":
        raise ValueError("direct source failed verification")
    m["bookSourceName"] = s["bookSourceName"]
    m["bookSourceUrl"] = s["bookSourceUrl"]
    m["verified_at"] = result["started_at"]
    m["evidence"] = dict(result["evidence"], access_path="search")
    m["sanitization"] = list(m["sanitization"]) + ["Direct domain and chapter pagination verified"]

def prepare(results, previous_count, baseline=None):
    data = json.loads(EXPORT.read_bytes())
    meta = json.loads(META.read_bytes())
    rows = list(zip(data, meta["items"], strict=True))
    for source, item in rows:
        if any(source[k] != item[k] for k in ("bookSourceUrl", "bookSourceName")):
            raise ValueError("export and verification order mismatch")
    with results.open(encoding="utf-8") as f:
        results_doc = json.load(f)
    records = results_doc.get("results") if isinstance(results_doc, dict) else None
    if not isinstance(records, list):
        raise ValueError("verification results must be a list")
    seen_result_ids = set()
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("verification result must be an object")
        cid = record.get("candidate_id")
        if not isinstance(cid, str) or not cid:
            raise ValueError("verification result missing candidate_id")
        if cid in seen_result_ids:
            raise ValueError(f"DUPLICATE_VERIFICATION_RESULT_ID: {cid}")
        seen_result_ids.add(cid)
    records_by_id = {record["candidate_id"]: record for record in records}
    chosen, approved = select(rows, records)
    selected_build_count = len(chosen)
    retained_ids = set()
    retained_count = 0
    if baseline is not None:
        b_export = baseline.get("export") if isinstance(baseline, dict) else None
        b_meta = baseline.get("meta") if isinstance(baseline, dict) else None
        b_items = b_meta.get("items") if isinstance(b_meta, dict) else None
        if not isinstance(b_export, list) or not isinstance(b_items, list) or len(b_export) != len(b_items):
            raise ValueError("baseline export and meta not aligned")
        base_rows = list(zip(b_export, b_items, strict=True))

        def identity(source, item):
            return (str(source.get("bookSourceUrl") or "").strip().lower(),
                    str(source.get("bookSourceName") or "").strip())

        def site_keys(source, item):
            return endpoints(item) | {site_key(str(source.get("bookSourceUrl") or ""))}

        chosen_ids = {identity(source, item) for source, item in chosen}
        for b_source, b_item in base_rows:
            ident = identity(b_source, b_item)
            if ident in chosen_ids:
                continue
            cid = b_item.get("candidate_id")
            rec = records_by_id.get(cid)
            if rec is None:
                raise ValueError(f"missing verification result for retained existing {cid}")
            keys = site_keys(b_source, b_item)
            kept = []
            for source, item in chosen:
                if identity(source, item) == ident:
                    kept.append((source, item))
                    continue
                if keys & site_keys(source, item):
                    # Never replace an existing default entry with a same-site new row.
                    continue
                kept.append((source, item))
            chosen = kept
            chosen_ids.add(ident)
            chosen.append((copy.deepcopy(b_source), copy.deepcopy(b_item)))
            retained_ids.add(cid)
            retained_count += 1
        baseline_ids = {identity(source, item) for source, item in base_rows}
        missing_stock = sorted(baseline_ids - {identity(source, item) for source, item in chosen})
        if missing_stock:
            raise ValueError("WEEKLY_DEFAULT_STOCK_MISSING: " + str(len(missing_stock)))
    if not chosen or len(chosen) * 5 < previous_count * 4:
        raise ValueError("empty snapshot or over 20% loss, review before publishing")
    items, compact, counts = [], [], {"search": 0, "explore": 0}
    for source, m in chosen:
        cid = m.get("candidate_id")
        rec = records_by_id.get(cid)
        if rec is None:
            raise ValueError(f"missing verification result for {cid}")
        retained = cid in retained_ids
        if rec.get("status") != "passed":
            if not retained:
                raise ValueError(f"source did not pass verification: {cid}")
            path = (m.get("evidence") or {}).get("access_path")
            if path not in counts:
                raise ValueError("verification mismatch")
            counts[path] += 1
            compact.append({"candidate_id": cid, "access_path": path,
                            "status": str(rec.get("status") or "failed"),
                            "retained_existing": True})
            retained_item = {k: v for k, v in m.items() if k not in ("alternatives", "duplicate_sources")}
            retained_item["retained_existing"] = True
            retained_item["current_status"] = str(rec.get("status") or "failed")
            items.append(retained_item)
            continue
        if fix_sudugu(source):
            from legado_audit.verifier import Verifier
            direct(source, m, Verifier().verify(source))
        if rec["access_path"] != m["evidence"]["access_path"]:
            raise ValueError("verification mismatch")
        counts[rec["access_path"]] += 1
        compact.append({k: rec[k] for k in ("candidate_id", "access_path", "status")})
        items.append({k: v for k, v in m.items() if k not in ("alternatives", "duplicate_sources")})
    write(EXPORT, [source for source, _ in chosen])
    write(META, dict(generated_at=meta["generated_at"], count=len(items), items=items))
    verified_doc = {
        "sha256": hashlib.sha256(EXPORT.read_bytes()).hexdigest(),
        "results": compact,
    }
    if baseline is not None:
        verified_doc["baseline_identities"] = sorted({
            identity_token(source) for source in b_export if isinstance(source, dict)
        })
    write(Path("reports/verified_sources.json"), verified_doc)
    Path("SITES.md").write_text(sites(items), encoding="utf8", newline="\n")
    summary = REPORT.read_text("utf8").split("## 可用站点")[0].rstrip()
    summary = summary.replace("## 统计", "## 发布筛选前的验证统计")
    summary += (f"\n\n## 发布筛选\n\n规则初选 {len(rows)} 条，按题材标记和访问域名一致性排除 "
                f"{len(rows)-approved} 条，合并同站入口 {max(0, approved-selected_build_count)} 条。"
                f"最终 [网站清单](../SITES.md) 共 {len(items)} 条，"
                f"搜索 {counts['search']} 条，发现 {counts['explore']} 条。")
    if retained_count:
        summary += (f"保留既有存量 {retained_count} 条（本轮未通过/待复核/异常，"
                    f"状态未记为通过）。")
    summary += "\n"
    REPORT.write_text(summary, encoding="utf8", newline="\n")
    print(len(rows), approved, len(items), counts)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--results", type=Path, default=Path("reports/verification_results.json"))
    ap.add_argument("--previous-count", type=int, default=0)
    args = ap.parse_args()
    prepare(args.results, args.previous_count)
