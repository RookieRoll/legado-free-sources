"""Tests for the female/romance/danmei catalogue filter and synced snapshots."""
from __future__ import annotations

import hashlib
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from legado_audit.genre_filter import apply_filter, filter_catalogue
from legado_audit.publication import select
from legado_audit.sites import site_key
from prepare_release import sites


def make_source(name="通用小说", url="https://reader.example", group="", explore="", search=True):
    src = {
        "bookSourceName": name, "bookSourceUrl": url, "bookSourceType": 0,
        "enabled": True, "enabledExplore": bool(explore), "bookSourceGroup": group,
        "ruleBookInfo": {"name": "h1@text"},
        "ruleToc": {"chapterList": "li", "chapterName": "a@text", "chapterUrl": "a@href"},
        "ruleContent": {"content": ".content@text"},
    }
    if search:
        src.update(searchUrl="/search?q={{key}}", ruleSearch={"bookList": "li", "name": "a@text", "bookUrl": "a@href"})
    if explore:
        src.update(exploreUrl=explore, ruleExplore={"bookList": "li", "name": "a@text", "bookUrl": "a@href"})
    return src


def meta_for(source):
    return {
        "candidate_id": "c_test", "canonical_site_key": site_key(source["bookSourceUrl"]),
        "bookSourceName": source["bookSourceName"], "bookSourceUrl": source["bookSourceUrl"],
        "stability_score": 1, "sanitization": [],
        "evidence": {"access_path": "search" if str(source.get("searchUrl") or "").strip() else "explore",
                     "book_url": source["bookSourceUrl"], "toc_url": source["bookSourceUrl"],
                     "samples": [{"final_url": source["bookSourceUrl"]}]},
    }


class DedicatedSiteTests(unittest.TestCase):
    def test_dedicated_sites_names_groups_and_domains_are_dropped(self):
        cases = [
            ("言情小说5", "https://m.bgnovel.com", "言情女频"),
            ("言情小说#3", "http://m.xianqihaotianmi.org#x", "小说源"),
            ("🌸 次元姬", "https://www.ciyuanji.com", "🌸 女频"),
            ("次元姬网", "https://www.ciyuanji.com#x", "普通书源"),  # alias domain, group generic in snapshot
            ("四月天", "https://www.4yt.net/", "女频"),
            ("豆花文学", "https://www.douhuawenxue.com/", ""),
            ("格格党", "https://www.rdqsdy.net/", "⭐️ 收藏"),
            ("🍊 格格党", "https://www.rdqsdy.net/##@遇知", None),
            ("格格党书5", "https://www.haogushi8.cc", "综合其他"),
            ("五二书库", "https://www.po5.net", "小说源"),
            ("52书库123", "https://www.52shuku123.org", ""),
            ("福书网🌟", "https://m.fushuw.org", ""),
            ("福书网吧", "https://m.fushutxt.cc", "未测试"),
            ("🔰 po18文学", "https://wap.po18.work/", "666"),
            ("🔞PO18文学", "https://wap.po18.in", "特殊书源 🔞"),
            ("溜达小说", "https://www.liudatxt.com", "小说 书源"),
            ("BL小说52", "https://m.52blxs.com", "女频"),
            ("海棠书屋", "https://m.haitang4.com", ""),
        ]
        for name, url, group in cases:
            with self.subTest(name=name):
                res = apply_filter(make_source(name=name, url=url, group=group or ""))
                self.assertEqual(res["action"], "drop", (name, res))


class MixedMenuTests(unittest.TestCase):
    def test_general_male_site_is_kept_unchanged(self):
        src = make_source(explore="玄幻::/xh\n武侠::/wx\n历史::/ls")
        res = apply_filter(src)
        self.assertEqual(res["action"], "keep")
        self.assertEqual(res["source"]["exploreUrl"], "玄幻::/xh\n武侠::/wx\n历史::/ls")
        self.assertEqual(res["removed_categories"], [])

    def test_mixed_text_menu_removes_only_female_categories(self):
        src = make_source(explore="玄幻::/xh\n都市言情::/yq\n历史::/ls\n女生小说::/ns\n完本::/wb")
        snapshot = json.dumps({k: src[k] for k in ("searchUrl", "ruleSearch", "ruleToc", "ruleContent", "ruleBookInfo")}, ensure_ascii=False, sort_keys=True)
        res = apply_filter(src)
        self.assertEqual(res["action"], "modify")
        self.assertEqual(res["removed_categories"], ["都市言情", "女生小说"])
        self.assertEqual(res["source"]["exploreUrl"], "玄幻::/xh\n历史::/ls\n完本::/wb")
        self.assertTrue(res["source"]["enabledExplore"])
        self.assertEqual(json.dumps({k: res["source"][k] for k in ("searchUrl", "ruleSearch", "ruleToc", "ruleContent", "ruleBookInfo")}, ensure_ascii=False, sort_keys=True), snapshot)

    def test_mixed_json_sections_keep_male_section_and_drop_female_section(self):
        explore = json.dumps([
            {"title": "男频", "url": ""}, {"title": "玄幻", "url": "/xh"},
            {"title": "都市", "url": "/ds"}, {"title": "奇幻", "url": "/qh"},
            {"title": "女频", "url": ""}, {"title": "总裁", "url": "/zc"},
            {"title": "现代言情", "url": "/yq"}, {"title": "耽美", "url": "/dm"},
        ], ensure_ascii=False)
        res = apply_filter(make_source(explore=explore))
        self.assertEqual(res["action"], "modify")
        kept = json.loads(res["source"]["exploreUrl"])
        self.assertEqual([x["title"] for x in kept], ["男频", "玄幻", "都市", "奇幻"])
        self.assertTrue(res["source"]["enabledExplore"])

    def test_female_only_menu_on_generic_name_is_dropped(self):
        src = make_source(name="通用阅读", explore="首页::/\n言情::/yq\n彩虹::/ch\n榜单::/rank")
        res = apply_filter(src)
        self.assertEqual(res["action"], "drop")
        self.assertIn("only_female_categories_in_menu", res["reasons"])

    def test_json_with_dynamic_urls_is_split_safely_without_disabling_explore(self):
        explore = json.dumps([
            {"title": "玄幻", "url": "<js>'/xh/' + page</js>"},
            {"title": "言情", "url": "<js>'/yq/' + page</js>"},
            {"title": "都市", "url": "<js>'/ds/' + page</js>"},
        ], ensure_ascii=False)
        res = apply_filter(make_source(explore=explore))
        self.assertEqual(res["action"], "modify")
        self.assertTrue(res["source"]["enabledExplore"])
        self.assertEqual([x["title"] for x in json.loads(res["source"]["exploreUrl"])], ["玄幻", "都市"])


class DynamicMenuTests(unittest.TestCase):
    def test_unsafe_dynamic_mixed_with_search_disables_discovery_only(self):
        explore = '@js: JSON.stringify([{title:"玄幻",url:"/xh"},{title:"女生频道",url:"/ns"}])'
        src = make_source(explore=explore, search=True)
        res = apply_filter(src, access_path="search")
        self.assertEqual(res["action"], "modify")
        self.assertFalse(res["source"]["enabledExplore"])
        self.assertEqual(res["source"]["exploreUrl"], "")
        self.assertEqual(res["source"]["ruleExplore"], {})
        self.assertEqual(res["source"]["searchUrl"], src["searchUrl"])
        self.assertEqual(res["source"]["ruleSearch"], src["ruleSearch"])
        self.assertEqual(res["source"]["ruleToc"], src["ruleToc"])
        self.assertEqual(res["source"]["ruleContent"], src["ruleContent"])

    def test_unsafe_dynamic_mixed_without_search_is_dropped_not_broken(self):
        explore = '@js: JSON.stringify([{title:"玄幻",url:"/xh"},{title:"女生频道",url:"/ns"}])'
        res = apply_filter(make_source(explore=explore, search=False), access_path="explore")
        self.assertEqual(res["action"], "drop")
        self.assertIn("dynamic_mixed_menu_unsafe_split_without_usable_search", res["reasons"])

    def test_pure_dynamic_discovery_without_female_markers_is_untouched(self):
        explore = '@js: JSON.stringify([{title:"玄幻",url:"/xh"},{title:"都市",url:"/ds"}])'
        res = apply_filter(make_source(explore=explore, search=False), access_path="explore")
        self.assertEqual(res["action"], "keep")
        self.assertEqual(res["source"]["exploreUrl"], explore)


class AliasAndPublicationTests(unittest.TestCase):
    def test_filtered_alias_blocks_clean_same_endpoint_in_select(self):
        def row(host, name, explore=""):
            src = make_source(name=name, url="https://" + host, explore=explore, search=bool(explore) is False)
            return src, meta_for(src)
        clean = row("reader.example", "正常站", "玄幻::/xh\n都市::/ds")
        clean[1]["evidence"]["book_url"] = "https://reader.example"
        clean[1]["evidence"]["toc_url"] = "https://reader.example"
        clean[1]["evidence"]["samples"][0]["final_url"] = "https://reader.example"
        alias_src, alias_meta = row("4yt.net", "别名站", "玄幻::/xh")
        # Both rows share the same reader endpoint through metadata alias.
        alias_meta["canonical_site_key"] = "4yt.net"
        alias_meta["evidence"]["book_url"] = "https://reader.example"
        alias_meta["evidence"]["toc_url"] = "https://reader.example"
        alias_meta["evidence"]["samples"][0]["final_url"] = "https://reader.example"
        chosen, approved = select([clean, (alias_src, alias_meta)], [])
        self.assertEqual(chosen, [])
        self.assertEqual(approved, 0)

    def test_select_sanitizes_general_mixed_site_and_records_metadata(self):
        src = make_source(explore="玄幻::/xh\n都市言情::/yq\n历史::/ls")
        meta = meta_for(src)
        chosen, approved = select([(src, meta)], [])
        self.assertEqual(len(chosen), 1)
        self.assertEqual(approved, 1)
        out_src, out_meta = chosen[0]
        self.assertEqual(out_src["exploreUrl"], "玄幻::/xh\n历史::/ls")
        self.assertTrue(any("Removed female" in x for x in out_meta["sanitization"]))
        self.assertEqual(src["exploreUrl"], "玄幻::/xh\n都市言情::/yq\n历史::/ls")  # original row not mutated
        self.assertEqual(meta["sanitization"], [])

    def test_filter_is_idempotent_and_metadata_stays_aligned(self):
        rows = [
            make_source(name="综合A", explore="玄幻::/xh\n都市言情::/yq\n女生小说::/ns"),
            make_source(name="言情小说5", url="https://m.bgnovel.com", group="言情女频"),
            make_source(name="正常B", explore="玄幻::/xh\n历史::/ls"),
        ]
        metas = [meta_for(s) for s in rows]
        first = filter_catalogue(rows, metas, "idempotence")
        self.assertEqual((first["summary"]["kept_count"], first["summary"]["dropped_count"], first["summary"]["modified_count"]), (2, 1, 1))
        self.assertEqual(len(first["metas"]), 2)
        second = filter_catalogue(first["sources"], first["metas"], "idempotence")
        self.assertEqual(second["sources"], first["sources"])
        self.assertEqual(second["metas"], first["metas"])
        self.assertEqual(second["summary"]["modified_count"], 0)
        self.assertEqual(second["summary"]["dropped_count"], 0)
        self.assertEqual(second["summary"]["unchanged_count"], 2)


class PublishedCataloguesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.default = json.loads((ROOT / "dist/legado-free-text-sources.json").read_text(encoding="utf-8"))
        cls.default_meta = json.loads((ROOT / "dist/legado-free-text-sources.meta.json").read_text(encoding="utf-8"))
        cls.snapshot = json.loads((ROOT / "dist/refresh-20261220/legado-free-text-sources.json").read_text(encoding="utf-8"))

    def test_both_full_lists_pass_filter_and_expected_counts(self):
        self.assertEqual(len(self.default), 84)
        self.assertEqual(self.default_meta["count"], 84)
        self.assertEqual(len(self.default_meta["items"]), 84)
        self.assertEqual(len(self.snapshot), 134)
        for label, items in (("default", self.default), ("snapshot", self.snapshot)):
            with self.subTest(label=label):
                for i, item in enumerate(items):
                    res = apply_filter(item)
                    self.assertEqual(res["action"], "keep", (i, item.get("bookSourceName"), res))
                keys = [site_key(x["bookSourceUrl"]) for x in items]
                self.assertEqual(len(keys), len(set(keys)))

    def test_synced_metadata_sites_and_checksums(self):
        self.assertEqual((ROOT / "SITES.md").read_text(encoding="utf-8"), sites(self.default_meta["items"]))
        verified = json.loads((ROOT / "reports/verified_sources.json").read_text(encoding="utf-8"))
        self.assertEqual(verified["sha256"], hashlib.sha256((ROOT / "dist/legado-free-text-sources.json").read_bytes()).hexdigest())
        self.assertEqual(len(verified["results"]), 84)
        self.assertEqual({r["candidate_id"] for r in verified["results"]}, {m["candidate_id"] for m in self.default_meta["items"]})
        expected = f"{hashlib.sha256((ROOT / 'dist/refresh-20261220/legado-free-text-sources.json').read_bytes()).hexdigest()}  legado-free-text-sources.json\n"
        self.assertEqual((ROOT / "dist/refresh-20261220/SHA256SUMS.txt").read_text(encoding="utf-8"), expected)

    def test_snapshot_and_default_are_idempotent_on_rerun(self):
        d2 = filter_catalogue(self.default, self.default_meta["items"], "default")
        s2 = filter_catalogue(self.snapshot, None, "snapshot")
        self.assertEqual((d2["summary"]["modified_count"], d2["summary"]["dropped_count"], d2["summary"]["unchanged_count"]), (0, 0, 84))
        self.assertEqual((s2["summary"]["modified_count"], s2["summary"]["dropped_count"], s2["summary"]["unchanged_count"]), (0, 0, 134))
        self.assertEqual(d2["sources"], self.default)
        self.assertEqual(s2["sources"], self.snapshot)

    def test_export_validator_accepts_both_lists(self):
        from check_output import check
        res = check(ROOT)
        self.assertTrue(res["ok"], res["errors"])
        self.assertEqual(res["count"], 84)
        self.assertEqual(res["snapshot"]["count"], 134)
        self.assertEqual(res["snapshot"]["unique_normalized_sites"], 134)
        self.assertEqual(res["snapshot"]["errors"], [])

    def test_named_sites_are_resolved_in_final_lists(self):
        default_hosts = {site_key(x["bookSourceUrl"]) for x in self.default}
        snapshot_hosts = {site_key(x["bookSourceUrl"]) for x in self.snapshot}
        # Dropped dedicated/alias sites.
        for host in ("bgnovel.com", "ciyuanji.com", "douhuawenxue.com", "rdqsdy.net", "xianqihaotianmi.org"):
            self.assertNotIn(host, default_hosts)
        for host in ("4yt.net", "ciyuanji.com", "fushuw.org", "fushutxt.cc", "po5.net", "po.net", "52shuku123.org", "rdqsdy.net", "haogushi8.cc", "alshuan.com", "po18.in", "po18.work"):
            self.assertNotIn(host, snapshot_hosts)
        # General site kept, with the one female category removed.
        sto = next(x for x in self.snapshot if site_key(x["bookSourceUrl"]) == "sto66.com")
        self.assertIn("玄幻", sto["exploreUrl"])
        self.assertNotIn("言情", sto["exploreUrl"])
        # Mixed male/general site kept with male section and unrelated categories.
        tadu = next(x for x in self.snapshot if site_key(x["bookSourceUrl"]) == "tadu.com")
        self.assertIn("东方玄幻", tadu["exploreUrl"])
        self.assertIn("出版频道", tadu["exploreUrl"].replace(" ", ""))
        self.assertNotIn("女生频道", tadu["exploreUrl"].replace(" ", ""))
        self.assertNotIn("古代言情", tadu["exploreUrl"])


if __name__ == "__main__":
    unittest.main()
