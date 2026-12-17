"""Upstream source catalog and metadata helpers."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone


RAW_UPSTREAM_FILES = [
    {
        "key": "luanmuc_books",
        "repo": "luanmuc/legado-book-sources",
        "file": "books.json",
        "url": "https://raw.githubusercontent.com/luanmuc/legado-book-sources/main/books.json",
        "cache": "cache/probe/luanmuc_books.bin",
        "kind": "book_sources",
        "license": "MIT (repository README)",
    },
    {
        "key": "speauty_active",
        "repo": "speauty/legado.sources",
        "file": "subscriptions/active.json",
        "url": "https://raw.githubusercontent.com/speauty/legado.sources/main/subscriptions/active.json",
        "cache": "cache/probe/speauty_active.bin",
        "kind": "book_sources",
        "license": "See repository README/license",
    },
    {
        "key": "orokapei_legado",
        "repo": "Orokapei/BookSource",
        "file": "Legado.json",
        "url": "https://raw.githubusercontent.com/Orokapei/BookSource/main/Legado.json",
        "cache": "cache/probe/orokapei_legado.bin",
        "kind": "book_sources",
        "license": "See repository README/license",
    },
    {
        "key": "suwa_all",
        "repo": "suwa-ko/legado-sources",
        "file": "all.json",
        "url": "https://raw.githubusercontent.com/suwa-ko/legado-sources/main/all.json",
        "cache": "cache/probe/suwa_all.bin",
        "kind": "book_sources",
        "license": "See repository README/license",
    },
    {
        "key": "suwa_bili",
        "repo": "suwa-ko/legado-sources",
        "file": "bilinovel.json",
        "url": "https://raw.githubusercontent.com/suwa-ko/legado-sources/main/bilinovel.json",
        "cache": "cache/probe/suwa_bili.bin",
        "kind": "book_sources",
        "license": "See repository README/license",
    },
    {
        "key": "suwa_fanqie",
        "repo": "suwa-ko/legado-sources",
        "file": "fanqie.json",
        "url": "https://raw.githubusercontent.com/suwa-ko/legado-sources/main/fanqie.json",
        "cache": "cache/probe/suwa_fanqie.bin",
        "kind": "book_sources",
        "license": "See repository README/license",
    },
    {
        "key": "entr0pia_bookSource",
        "repo": "entr0pia/MyLegadoSource",
        "file": "bookSource.json",
        "url": "https://raw.githubusercontent.com/entr0pia/MyLegadoSource/master/bookSource.json",
        "cache": "cache/probe/entr0pia.bin",
        "kind": "book_sources",
        "license": "See repository README/license",
    },
    {
        "key": "aoaostar_full",
        "repo": "aoaostar/legado",
        "file": "sources/b778fe6b.json",
        "url": "https://raw.githubusercontent.com/aoaostar/legado/release/sources/b778fe6b.json",
        "cache": "cache/discovery/aoaostar_full.bin",
        "kind": "book_sources",
        "license": "AGPL-3.0 (README badge); upstream data may retain original terms",
    },
]

REPO_PRIORITY = {
    "speauty/legado.sources": 1,
    "Orokapei/BookSource": 2,
    "suwa-ko/legado-sources": 3,
    "entr0pia/MyLegadoSource": 4,
    "aoaostar/legado": 6,
    "luanmuc/legado-book-sources": 7,
}


def file_mtime_iso(path: str) -> str:
    try:
        ts = os.path.getmtime(path)
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return ""


def load_upstream_manifest(base_dir: str = ".") -> dict:
    p = os.path.join(base_dir, "reports", "upstream_manifest.json")
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def license_for_repo(manifest: dict, repo: str) -> str | None:
    for r in (manifest.get("repositories") or []):
        if r.get("repo") == repo and r.get("license"):
            return r.get("license")
    for e in (manifest.get("entries") or []):
        if e.get("repo") == repo and e.get("license_note"):
            return e.get("license_note")
    return None


def priority_for_repo(repo: str | None) -> int:
    return int(REPO_PRIORITY.get(repo or "", 5))
