#!/usr/bin/env python3
"""Build verified Legado free-text book source export and reports."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from legado_audit.cache import DEFAULT_CACHE_MAX_AGE_HOURS
from legado_audit.pipeline import build_outputs


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base-dir", default=str(ROOT))
    ap.add_argument("--max-sites", type=int, default=0,
                    help="optional site cap; 0 = no cap (verify all pending sites)")
    ap.add_argument("--max-candidates", type=int, default=0,
                    help="optional candidate cap; 0 = no cap")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--timeout", type=float, default=6.0)
    ap.add_argument("--max-retries", type=int, default=1)
    ap.add_argument("--host-min-interval", type=float, default=0.5)
    ap.add_argument("--min-content-chars", type=int, default=300)
    ap.add_argument("--min-content-cjk", type=int, default=80)
    ap.add_argument("--keywords", default="剑,我")
    ap.add_argument("--max-search-keywords", type=int, default=2)
    ap.add_argument("--refresh", action="store_true",
                    help="ignore cached verification results and re-fetch live pages")
    ap.add_argument("--cache-max-age-hours", type=float, default=DEFAULT_CACHE_MAX_AGE_HOURS,
                    help="reuse only rule/config-matching cached pre-screen results younger than this")
    ap.add_argument("--dry-run", action="store_true", help="do not write outputs")
    args = ap.parse_args(argv)
    res = build_outputs(
        base_dir=args.base_dir, max_sites=args.max_sites,
        max_candidates=args.max_candidates, workers=args.workers,
        refresh=args.refresh, timeout=args.timeout, max_retries=args.max_retries,
        host_min_interval=args.host_min_interval,
        min_content_chars=args.min_content_chars,
        min_content_cjk=args.min_content_cjk,
        keywords=tuple(k.strip() for k in args.keywords.split(",") if k.strip()),
        max_search_keywords=args.max_search_keywords,
        write_outputs=not args.dry_run,
        cache_max_age_hours=args.cache_max_age_hours,
    )
    r = res["report"]
    print(json.dumps({
        "generated_at": r["generated_at"],
        "summary": r["summary"],
        "exported": len(res["export"]),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
