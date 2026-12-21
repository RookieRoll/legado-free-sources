#!/usr/bin/env python3
"""Apply the female/romance/danmei filter to the default 89 list and 276 snapshot.

Writes filtered full catalogues, aligned default metadata, SITES.md and
verified_sources.json / snapshot SHA256SUMS. Also writes an untracked
reconciliation map in the repository root for the manager to sync local
metadata; the reconciliation file is intentionally not committed.
"""
from __future__ import annotations
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from legado_audit.genre_filter import filter_catalogue
from prepare_release import sites

DEFAULT_JSON = ROOT / "dist/legado-free-text-sources.json"
DEFAULT_META = ROOT / "dist/legado-free-text-sources.meta.json"
SNAPSHOT_JSON = ROOT / "dist/refresh-20261220/legado-free-text-sources.json"
SNAPSHOT_SHA = ROOT / "dist/refresh-20261220/SHA256SUMS.txt"
VERIFIED = ROOT / "reports/verified_sources.json"
SITES_MD = ROOT / "SITES.md"
RECON = ROOT / "filter_reconciliation.json"


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path: Path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--default-input", type=Path, default=DEFAULT_JSON,
                        help="pre-filter default JSON (defaults to dist/legado-free-text-sources.json)")
    parser.add_argument("--default-meta-input", type=Path, default=DEFAULT_META,
                        help="pre-filter default metadata (defaults to dist/legado-free-text-sources.meta.json)")
    parser.add_argument("--snapshot-input", type=Path, default=SNAPSHOT_JSON,
                        help="pre-filter snapshot JSON (defaults to dist/refresh-20261220/legado-free-text-sources.json)")
    args = parser.parse_args(argv)
    default = json.loads(args.default_input.read_text(encoding="utf-8"))
    default_meta = json.loads(args.default_meta_input.read_text(encoding="utf-8"))
    snapshot = json.loads(args.snapshot_input.read_text(encoding="utf-8"))
    before = {
        "default_json": sha(args.default_input), "default_meta": sha(args.default_meta_input),
        "snapshot_json": sha(args.snapshot_input),
        "default_count": len(default), "snapshot_count": len(snapshot),
    }
    rd = filter_catalogue(default, default_meta["items"], "default", legacy=True)
    rs = filter_catalogue(snapshot, None, "snapshot", legacy=False)

    # Default export + aligned metadata.
    DEFAULT_JSON.write_text(json.dumps(rd["sources"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    new_meta = dict(default_meta)
    new_meta["count"] = len(rd["metas"])
    new_meta["items"] = rd["metas"]
    write_json(DEFAULT_META, new_meta)
    SITES_MD.write_text(sites(rd["metas"]), encoding="utf-8", newline="\n")

    # The default evidence snapshot must match the filtered export hash and list.
    kept_ids = {m["candidate_id"] for m in rd["metas"]}
    verified = json.loads(VERIFIED.read_text(encoding="utf-8"))
    verified["results"] = [r for r in verified.get("results", []) if r.get("candidate_id") in kept_ids]
    verified["sha256"] = sha(DEFAULT_JSON)
    write_json(VERIFIED, verified)

    # Snapshot JSON and its checksum file.
    SNAPSHOT_JSON.write_text(json.dumps(rs["sources"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    SNAPSHOT_SHA.write_text(f"{sha(SNAPSHOT_JSON)}  legado-free-text-sources.json\n", encoding="utf-8", newline="\n")

    after = {
        "default_json": sha(DEFAULT_JSON), "default_meta": sha(DEFAULT_META), "snapshot_json": sha(SNAPSHOT_JSON),
        "default_count": len(rd["sources"]), "snapshot_count": len(rs["sources"]),
        "default_meta_count": len(rd["metas"]), "verified_results": len(verified["results"]),
    }
    recon = {
        "generated_at": now(),
        "note": "UNCOMMITTED reconciliation map for the manager. Original index refers to the pre-filter file order. Use action=drop/modify records to sync local metadata/backups; raw caches are not included.",
        "policies": {
            "default": "legacy default-list publication restrictions (legacy blocklist + flagged markers) plus female/romance/danmei filter",
            "snapshot": "female/romance/danmei dedicated-site and discovery-category filter only; no legacy blocklist or adult/BL flags applied",
        },
        "source_paths": {
            "default": "dist/legado-free-text-sources.json",
            "default_meta": "dist/legado-free-text-sources.meta.json",
            "snapshot": "dist/refresh-20261220/legado-free-text-sources.json",
        },
        "before": before, "after": after,
        "default": {"summary": rd["summary"], "records": rd["records"]},
        "snapshot": {"summary": rs["summary"], "records": rs["records"]},
    }
    RECON.write_text(json.dumps(recon, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({"before": before, "after": after,
                      "default_summary": rd["summary"], "snapshot_summary": rs["summary"]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
