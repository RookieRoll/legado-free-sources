#!/usr/bin/env python3
"""Validate final Legado import JSON, uniqueness and evidence consistency (read-only by default; --write updates the report)."""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from legado_audit.cache import ARTIFACT_SAFETY_FILES, artifact_safety_errors
from legado_audit.rules import detect_js_unsupported
from legado_audit.genre_filter import apply_filter, apply_female_filter
from legado_audit.sites import identity_token, site_key

RETAINED_EXISTING_STATUSES = frozenset({
    "failed", "unsupported", "pending_review", "unverified", "duplicate", "rejected",
})


def _has_retained_markers(meta_item, record) -> bool:
    return (
        meta_item.get("retained_existing") is True
        or "current_status" in meta_item
        or (isinstance(record, dict) and record.get("retained_existing") is True)
    )


def _retained_existing_errors(meta_item, record, baseline_tokens) -> list[str]:
    cid = meta_item.get("candidate_id")
    errors = []
    if meta_item.get("retained_existing") is not True or not isinstance(record, dict) or record.get("retained_existing") is not True:
        errors.append(f"meta candidate {cid} retained_existing meta/record mismatch")
    meta_status = meta_item.get("current_status")
    if not isinstance(meta_status, str) or meta_status not in RETAINED_EXISTING_STATUSES:
        errors.append(f"meta candidate {cid} retained_existing has invalid status")
    if not isinstance(record, dict) or record.get("status") != meta_status:
        errors.append(f"meta candidate {cid} retained_existing status mismatch")
    if identity_token(meta_item) not in baseline_tokens:
        errors.append(f"meta candidate {cid} retained_existing is not in original baseline")
    return errors


def check_snapshot(base_dir: Path) -> dict | None:
    """Validate the independent 276-source snapshot in addition to the default list."""
    snap_path = base_dir / "dist" / "refresh-20261220" / "legado-free-text-sources.json"
    if not snap_path.exists():
        return None
    errors = []
    try:
        data = json.loads(snap_path.read_text(encoding="utf-8"))
    except Exception as e:
        return {"count": 0, "unique_normalized_sites": 0, "errors": [f"snapshot JSON parse error: {e}"]}
    if not isinstance(data, list):
        return {"count": 0, "unique_normalized_sites": 0, "errors": ["snapshot root is not an array"]}
    keys = Counter()
    for i, item in enumerate(data):
        if not isinstance(item, dict):
            errors.append(f"snapshot[{i}] is not an object"); continue
        name = item.get("bookSourceName"); url = item.get("bookSourceUrl")
        if not isinstance(name, str) or not name.strip():
            errors.append(f"snapshot[{i}] missing bookSourceName")
        if not isinstance(url, str) or not re.match(r"^https?://", url.strip(), re.I):
            errors.append(f"snapshot[{i}] invalid bookSourceUrl")
        if item.get("bookSourceType") != 0:
            errors.append(f"snapshot[{i}] bookSourceType must be integer 0")
        if item.get("enabled") is not True:
            errors.append(f"snapshot[{i}] enabled must be true")
        toc = item.get("ruleToc"); content = item.get("ruleContent")
        if not isinstance(toc, dict) or not toc.get("chapterList"):
            errors.append(f"snapshot[{i}] missing ruleToc.chapterList")
        if not isinstance(content, dict) or not content.get("content"):
            errors.append(f"snapshot[{i}] missing ruleContent.content")
        if "loginUrl" in item:
            errors.append(f"snapshot[{i}] still has loginUrl")
        result = apply_female_filter(item)
        if result["action"] != "keep":
            errors.append(f"snapshot[{i}] fails female-only filter: {result['action']} {result['reasons']} {result['removed_categories'][:5]}")
        sk = site_key(url or "")
        if not sk:
            errors.append(f"snapshot[{i}] cannot normalize site key")
        else:
            keys[sk] += 1
    dups = {k: v for k, v in keys.items() if v > 1}
    if dups:
        errors.append(f"snapshot duplicate normalized sites: {dups}")
    return {"path": snap_path.relative_to(base_dir).as_posix(), "count": len(data), "unique_normalized_sites": len(keys), "errors": errors}


def check(base_dir: Path) -> dict:
    errors = []
    warnings = []
    export_path = base_dir / "dist" / "legado-free-text-sources.json"
    meta_path = base_dir / "dist" / "legado-free-text-sources.meta.json"
    results_path = base_dir / "reports" / "verified_sources.json"
    if not results_path.exists():
        results_path = base_dir / "reports" / "verification_results.json"
    if not export_path.exists():
        return {"ok": False, "errors": ["missing export JSON"], "warnings": []}
    try:
        data = json.loads(export_path.read_text(encoding="utf-8"))
    except Exception as e:
        return {"ok": False, "errors": [f"export JSON parse error: {e}"], "warnings": []}
    if not isinstance(data, list):
        errors.append("export JSON root is not an array")
        data = []
    keys = Counter()
    by_id = {}
    baseline_tokens = set()
    if not results_path.exists():
        errors.append("missing verification results")
    else:
        try:
            rr = json.loads(results_path.read_text(encoding="utf-8"))
            if "sha256" in rr:
                import hashlib
                if hashlib.sha256(export_path.read_bytes()).hexdigest() != rr["sha256"]:
                    errors.append("export SHA-256 differs from verified snapshot")
            by_id = {}
            raw_results = rr.get("results", [])
            if not isinstance(raw_results, list):
                errors.append("verification results must be a list")
            else:
                for e in raw_results:
                    if not isinstance(e, dict) or not isinstance(e.get("candidate_id"), str):
                        errors.append("verification result missing candidate_id")
                        continue
                    cid = e["candidate_id"]
                    if cid in by_id:
                        errors.append(f"duplicate verification result candidate_id: {cid}")
                        continue
                    by_id[cid] = e
            raw_baseline = rr.get("baseline_identities")
            if isinstance(raw_baseline, list):
                baseline_tokens = {x for x in raw_baseline if isinstance(x, str)}
        except Exception as e:
            errors.append(f"verification results unreadable: {e}")
    meta = {}
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception as e:
            errors.append(f"meta JSON parse error: {e}")
    meta_items = meta.get("items") if isinstance(meta, dict) else None
    if not isinstance(meta_items, list):
        errors.append("meta items missing")
        meta_items = []
    if isinstance(meta, dict) and meta.get("count") != len(data):
        errors.append(f"meta count {meta.get('count')} != export count {len(data)}")
    if len(meta_items) != len(data):
        errors.append(f"meta items {len(meta_items)} != export count {len(data)}")
    meta_by_url = {}
    seen_meta_ids = set()
    for m in meta_items:
        if not isinstance(m, dict):
            errors.append("meta item is not an object")
            continue
        meta_by_url[(m.get("bookSourceUrl"), m.get("bookSourceName"))] = m
        cid = m.get("candidate_id")
        if not isinstance(cid, str) or not cid:
            errors.append("meta item missing candidate_id")
        elif cid in seen_meta_ids:
            errors.append(f"duplicate meta candidate_id: {cid}")
        else:
            seen_meta_ids.add(cid)
        rec = by_id.get(cid)
        if rec is None:
            errors.append(f"meta candidate {cid} is not a passed verification result")
        elif _has_retained_markers(m, rec):
            errors.extend(_retained_existing_errors(m, rec, baseline_tokens))
        elif rec.get("status") != "passed":
            errors.append(f"meta candidate {cid} is not a passed verification result")
        ev = m.get("evidence") or {}
        samples = ev.get("samples") or []
        idx = ev.get("sampled_indices") or []
        sampling = ev.get("sampling") if isinstance(ev.get("sampling"), dict) else {}
        if sampling.get("mode") == "random_one":
            si = sampling.get("index")
            cc = sampling.get("chapter_count")
            if not isinstance(sampling.get("seed"), str) or not sampling.get("seed"):
                errors.append(f"meta candidate {cid} lacks reproducible sampling seed")
            if len(samples) < 1:
                errors.append(f"meta candidate {cid} lacks random chapter sample evidence")
            if len(idx) < 1 or not isinstance(si, int) or isinstance(si, bool) or idx[0] != si:
                errors.append(f"meta candidate {cid} lacks reproducible random chapter index")
            elif not isinstance(cc, int) or isinstance(cc, bool) or cc < 1 or not 0 <= si < cc:
                errors.append(f"meta candidate {cid} random chapter index out of range")
        else:
            if len(samples) < 2:
                errors.append(f"meta candidate {cid} lacks early+late sample evidence")
            if len(idx) < 2 or idx[-1] <= idx[0]:
                errors.append(f"meta candidate {cid} lacks a later sampled chapter index")
        for s in samples:
            if not s.get("ok"):
                errors.append(f"meta candidate {cid} has an invalid content sample")
            for forbidden in ("text", "content", "body"):
                if forbidden in s:
                    errors.append(f"meta candidate {cid} evidence stores {forbidden} body")
    for i, item in enumerate(data):
        if not isinstance(item, dict):
            errors.append(f"export[{i}] is not an object")
            continue
        name = item.get("bookSourceName")
        url = item.get("bookSourceUrl")
        if not isinstance(name, str) or not name.strip():
            errors.append(f"export[{i}] missing bookSourceName")
        if not isinstance(url, str) or not re.match(r"^https?://", url.strip(), re.I):
            errors.append(f"export[{i}] invalid bookSourceUrl")
        if item.get("bookSourceType") != 0:
            errors.append(f"export[{i}] bookSourceType must be integer 0")
        if item.get("enabled") is not True:
            errors.append(f"export[{i}] enabled must be true")
        for field in ("ruleSearch", "ruleExplore", "ruleBookInfo", "ruleToc", "ruleContent"):
            if field in item and not isinstance(item[field], (dict, list)):
                errors.append(f"export[{i}] invalid {field} type")
        toc = item.get("ruleToc")
        if not isinstance(toc, dict) or not toc.get("chapterList"):
            errors.append(f"export[{i}] missing ruleToc.chapterList")
        content = item.get("ruleContent")
        if not isinstance(content, dict) or not content.get("content"):
            errors.append(f"export[{i}] missing ruleContent.content")
        js = detect_js_unsupported(item)
        if js:
            errors.append(f"export[{i}] contains JS/unverified field: {js}")
        if "loginUrl" in item:
            errors.append(f"export[{i}] still has loginUrl")
        header = item.get("header")
        if header:
            htxt = json.dumps(header, ensure_ascii=False) if not isinstance(header, str) else header
            if re.search(r"(?i)cookie|authorization|token", htxt):
                errors.append(f"export[{i}] header retains sensitive credential key")
        sk = site_key(url or "")
        if not sk:
            errors.append(f"export[{i}] cannot normalize site key")
        else:
            keys[sk] += 1
        genre_result = apply_filter(item)
        if genre_result["action"] != "keep":
            errors.append(f"export[{i}] fails female/genre filter: {genre_result['action']} {genre_result['reasons']}")
        if (url, name) not in meta_by_url:
            errors.append(f"export[{i}] missing matching meta item")
        else:
            mi = meta_by_url[(url, name)]
            ev = mi.get("evidence") or {}
            path = ev.get("access_path")
            if path not in ("search", "explore"):
                errors.append(f"export[{i}] meta lacks valid access_path evidence")
            elif path == "search":
                if not str(item.get("searchUrl") or "").strip():
                    errors.append(f"export[{i}] search-verified entry missing searchUrl")
                if not isinstance(item.get("ruleSearch"), dict) or not item["ruleSearch"].get("bookList"):
                    errors.append(f"export[{i}] search-verified entry missing ruleSearch.bookList")
            else:
                if not str(item.get("exploreUrl") or "").strip():
                    errors.append(f"export[{i}] explore-verified entry missing exploreUrl")
                if not isinstance(item.get("ruleExplore"), dict) or not item["ruleExplore"].get("bookList"):
                    errors.append(f"export[{i}] explore-verified entry missing ruleExplore.bookList")
                if item.get("enabledExplore") is not True:
                    errors.append(f"export[{i}] explore-verified entry must have enabledExplore=true")
            cid = mi.get("candidate_id")
            verified = by_id.get(cid)
            if verified is None:
                errors.append(f"export[{i}] missing verification result for {cid}")
            elif _has_retained_markers(mi, verified) and not _retained_existing_errors(mi, verified, baseline_tokens):
                pass
            elif verified.get("access_path") != path:
                errors.append(f"export[{i}] access_path differs from verification result")
    duplicates = {k: v for k, v in keys.items() if v > 1}
    if duplicates:
        errors.append(f"duplicate normalized site keys: {duplicates}")
    errors.extend(artifact_safety_errors(base_dir, ARTIFACT_SAFETY_FILES))
    snapshot = check_snapshot(base_dir)
    if snapshot:
        errors.extend(f"snapshot: {e}" for e in snapshot["errors"])
    if not data:
        warnings.append("export array is empty")
    return {
        "ok": not errors,
        "checked_at_utc": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "export_path": export_path.relative_to(base_dir).as_posix(),
        "count": len(data),
        "unique_normalized_sites": len(keys),
        "duplicates": duplicates,
        "snapshot": snapshot,
        "errors": errors,
        "warnings": warnings,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base-dir", default=str(ROOT))
    ap.add_argument("--write", action="store_true",
                    help="write validation report (default is read-only and never rewrites existing reports)")
    ap.add_argument("--out", default=None,
                    help="report path used with --write (default reports/export_validation.json)")
    args = ap.parse_args(argv)
    res = check(Path(args.base_dir))
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if args.write:
        out = Path(args.out) if args.out else Path(args.base_dir) / "reports" / "export_validation.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
