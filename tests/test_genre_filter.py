"""Regression tests for the female/romance/danmei filter and the two catalogue policies."""
from __future__ import annotations

import hashlib
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from legado_audit.genre_filter import apply_female_filter, apply_filter, filter_catalogue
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
    def test_female_romance_danmei_sites_and_aliases_are_dropped(self):
        cases = [
            ("言情小说5", "https://m.bgnovel.com", "言情女频"),
            ("言情小说#3", "http://m.xianqihaotianmi.org#x", "小说源"),
            ("豆花文学", "https://www.douhuawenxue.com/", ""),
            ("四月天", "https://www.4yt.net/", "女频"),
            ("任意名称", "https://www.4yt.net/", ""),  # alias domain
            ("BL小说52", "https://m.52blxs.com", "女频"),
            ("耽美小说", "https://www.blxsw.cc", "小说 书源"),
            ("bl书阁", "https://www.blshuge.com/", ""),
            ("腐文小说", "https://m.fuwenh.com", "🍑 耽美"),
            ("腐文屋", "https://m.fuwenwu.me", ""),
            ("渣女小说", "https://zhanvxs.net/", ""),
            ("鲤鱼乡书2", "https://www.liyuxiangku.org/", "综合其他"),
            ("🔰 海棠书屋", "https://m.haitang4.com", ""),
            ("海棠小说网", "https://www.7shuwu.org", "女频"),
            ("🔰 新御书屋", "https://m.xyushuwu.me/", ""),
            ("御书屋②", "https://www.3322t.com/", ""),
            ("御宅屋", "https://m.ibbxs.com/", "👔 绅士"),
            ("🔞PO18文学", "https://wap.po18.in", "特殊书源 🔞"),
            ("❤️ PO脸红心跳⑥", "https://m.huanxiwu.com", ""),
            ("五二书库", "https://www.po5.net", "小说源"),
            ("任意名称", "https://po.net/", ""),  # alias domain
            ("52书库123", "https://www.52shuku123.org", ""),
            ("福书网🌟", "https://m.fushuw.org", ""),
            ("福书网吧", "https://m.fushutxt.cc", "未测试"),
            ("任意名称", "https://m.fushuw.org", ""),  # alias domain
            ("🔞吾爱耽美", "https://www.520danmei.com", "成人书源"),
        ]
        for name, url, group in cases:
            with self.subTest(name=name, url=url):
                res = apply_female_filter(make_source(name=name, url=url, group=group))
                self.assertEqual(res["action"], "drop", (name, url, res))


class FalsePositiveRegressionTests(unittest.TestCase):
    """Sites cited by the reviewer as over-deleted must survive the female-only policy."""

    def test_shengwu_shuwu_is_kept_and_only_female_menu_entries_removed(self):
        explore = json.dumps([
            {"title": "全部🏷分类", "url": ""},
            {"title": "奇幻·玄幻", "url": "/catalog/xuanhuan_{{page}}.html"},
            {"title": "科幻·游戏", "url": "/catalog/kehuan_{{page}}.html"},
            {"title": "武侠·仙侠", "url": "/catalog/wuxia_{{page}}.html"},
            {"title": "女生·言情", "url": "/catalog/nvsheng_{{page}}.html"},
            {"title": "都市·娱乐", "url": "/catalog/dushi_{{page}}.html"},
            {"title": "历史·军事", "url": "/catalog/lishi_{{page}}.html"},
            {"title": "悬疑·灵异", "url": "/catalog/xuanyi_{{page}}.html"},
            {"title": "耽美·纯爱", "url": "/catalog/danmei_{{page}}.html"},
            {"title": "轻小说", "url": "/catalog/qingxiaoshuo_{{page}}.html"},
        ], ensure_ascii=False)
        src = make_source(name="圣武书屋", url="https://www.sswsk.com/", group="优选书源", explore=explore)
        res = apply_female_filter(src)
        self.assertEqual(res["action"], "modify", res)
        self.assertEqual(res["removed_categories"], ["女生·言情", "耽美·纯爱"])
        kept = json.loads(res["source"]["exploreUrl"])
        self.assertEqual([x["title"] for x in kept], [
            "全部🏷分类", "奇幻·玄幻", "科幻·游戏", "武侠·仙侠",
            "都市·娱乐", "历史·军事", "悬疑·灵异", "轻小说",
        ])
        self.assertTrue(res["source"]["enabledExplore"])
        self.assertEqual(res["source"]["ruleToc"], src["ruleToc"])
        self.assertEqual(res["source"]["ruleContent"], src["ruleContent"])

    def test_xiguaks_ad_rule_marker_is_not_a_female_dedicated_evidence(self):
        content = {"content": "#chapter-content@html", "webJs": "<js>content=content.replace(/沉浸式成人有声体验/g,'');</js>"}
        src = make_source(name="西瓜看书", url="https://www.xiguaks.com", explore=json.dumps([
            {"title": "热门推荐", "url": "/"}, {"title": "玄幻", "url": "/tags/xuanhuan/"},
            {"title": "都市", "url": "/tags/dushi/"}, {"title": "言情", "url": "/tags/yanqing/"},
            {"title": "武侠", "url": "/tags/wuxia/"}]))
        src["ruleContent"] = content
        res = apply_female_filter(src)
        self.assertEqual(res["action"], "modify", res)
        self.assertEqual(res["removed_categories"], ["言情"])
        self.assertEqual(res["source"]["ruleContent"], content)
        self.assertEqual([x["title"] for x in json.loads(res["source"]["exploreUrl"])], ["热门推荐", "玄幻", "都市", "武侠"])

    def test_ciyuanji_group_and_domain_are_general_light_novel(self):
        explore = "玄幻::/xh\n都市::/ds\n仙侠::/xx\n游戏::/yx\n科幻::/kh\n历史::/ls\n轻说::/qs"
        for group in ("🌸 女频", "普通书源"):
            with self.subTest(group=group):
                res = apply_female_filter(make_source(name="次元姬", url="https://www.ciyuanji.com", group=group, explore=explore))
                self.assertEqual(res["action"], "modify" if "女频" in group else "keep", res)
                self.assertNotIn("女频", res["source"]["bookSourceGroup"])
                self.assertEqual(res["source"]["exploreUrl"], explore)

    def test_esj_zone_dingdian_25zw_and_general_sites_are_kept(self):
        for name, url, group, explore in [
            ("ESJ Zone@zone", "https://www.esjzone.cc/", "轻小说", "全部::/\n原創::/original/\n日輕::/jp/\n韓輕::/kr/\nR18::/r18/"),
            ("恩施轻语（优+）", "https://www.esjzone.one", "小说源", "全部::/"),
            ("顶点小说", "https://www.dingdian888.com/", "醉予", ""),
            ("25中文网", "http://m.25zw.org", "", "总收藏榜::/goodnum/{{page}}/"),
            ("肉文屋", "https://m.nprouwen.org", "特殊书源 🔞", "玄幻::/sort/1/\n仙侠::/sort/2/\n都市::/sort/3/"),
            ("书院书城", "https://m.19shuyuan.com", "综合其他", ""),
        ]:
            with self.subTest(name=name):
                res = apply_female_filter(make_source(name=name, url=url, group=group, explore=explore))
                self.assertEqual(res["action"], "keep", (name, res))

    def test_gegedang_brand_is_general_and_cleaned_not_dropped(self):
        src = make_source(name="格格党", url="https://www.rdqsdy.net/", explore="玄幻::/sort/1/\n武侠::/sort/2/\n都市::/sort/3/\n历史::/sort/4/")
        self.assertEqual(apply_female_filter(src)["action"], "keep")
        alias = make_source(name="格格党小说", url="https://www.alshuan.com/", explore="全本::/quanben/sort/\n全本都市言情::/quanben/sort/3/\n全本游戏::/quanben/sort/6/\n全本耽美::/quanben/sort/7/\n书库::/sort/\n玄幻::/sort/1/\n武侠修真::/sort/2/\n历史军事::/sort/4/\n科幻灵异::/sort/5/\n游戏::/sort/6/\n耽美::/sort/7/\n其它::/sort/8/")
        res = apply_female_filter(alias)
        self.assertEqual(res["action"], "modify", res)
        self.assertEqual(res["removed_categories"], ["全本都市言情", "全本耽美", "耽美"])
        self.assertTrue(all(x in res["source"]["exploreUrl"] for x in ("全本::", "全本游戏::", "书库::", "玄幻::", "武侠修真::", "历史军事::", "科幻灵异::", "其它::")))
        self.assertNotIn("言情", res["source"]["exploreUrl"])
        self.assertNotIn("耽美", res["source"]["exploreUrl"])

    def test_general_old_blocklisted_or_adult_sites_keep_their_non_female_categories(self):
        cases = [
            ("旧钢笔", "https://p.jiugangbi.com", "",
             "青春校园::/a\n古代言情::/b\n穿越快穿::/c\n百合耽美::/d\n现代言情::/e\n虐心甜宠::/f\n仙侠武侠::/g\n美文小说::/h",
             ["青春校园::/a", "穿越快穿::/c", "仙侠武侠::/g", "美文小说::/h"]),
            ("八块小说", "https://www.8kbook.com", "",
             "言情::/a\n都市::/b\n玄幻::/c\n武侠::/d\n历史::/e\n军事::/f\n科幻::/g\n耽美::/h\n同人::/i\n名著::/j\n激情::/k\n其他::/l",
             ["都市::/b", "玄幻::/c", "武侠::/d", "历史::/e", "军事::/f", "科幻::/g", "同人::/i", "名著::/j", "激情::/k", "其他::/l"]),
            ("全本小说", "https://www.bond-y.com", "tickmao精选",
             "玄幻魔法::/a\n武侠修真::/b\n都市言情::/c\n历史军事::/d\n网游竞技::/e\n科幻超能::/f\n恐怖灵异::/g\n女生耽美::/h\n其他类型::/i\n热门小说::/j",
             ["玄幻魔法::/a", "武侠修真::/b", "历史军事::/d", "网游竞技::/e", "科幻超能::/f", "恐怖灵异::/g", "其他类型::/i", "热门小说::/j"]),
            ("电子书图书", "https://www.bookshuku.org", "",
             "言情小说::/a\n穿越重生::/b\n玄幻奇幻::/c\n武侠修真::/d\n都市异能::/e\n侦探推理::/f\n恐怖悬疑::/g\n耽美同人::/h\n影视网游::/i\n科幻小说::/j\n文学名著::/k",
             ["穿越重生::/b", "玄幻奇幻::/c", "武侠修真::/d", "都市异能::/e", "侦探推理::/f", "恐怖悬疑::/g", "影视网游::/i", "科幻小说::/j", "文学名著::/k"]),
        ]
        for name, url, group, explore, must_keep in cases:
            with self.subTest(name=name):
                res = apply_female_filter(make_source(name=name, url=url, group=group, explore=explore))
                self.assertEqual(res["action"], "modify", (name, res))
                exp = res["source"]["exploreUrl"]
                for entry in must_keep:
                    self.assertIn(entry, exp, name)
                self.assertNotIn("言情", exp, name)
                self.assertNotIn("耽美", exp, name)

    def test_non_female_only_words_are_not_removed(self):
        explore = "种田::/zt\n年代::/nd\n民国::/mg\n反攻::/fg\nzhainan::/zn\n都市::/ds\n玄幻::/xh\n"
        src = make_source(explore=explore)
        res = apply_female_filter(src)
        self.assertEqual(res["action"], "keep", res)
        self.assertEqual(res["source"]["exploreUrl"], explore)
        self.assertEqual(apply_filter(src, legacy=True)["action"], "keep")
        json_explore = json.dumps([
            {"title": "种田", "url": "/zhainan/"}, {"title": "年代", "url": "/nd/"},
            {"title": "民国", "url": "/mg/"}, {"title": "反攻", "url": "/fg/"},
            {"title": "都市", "url": "/ds/"}], ensure_ascii=False)
        res2 = apply_female_filter(make_source(explore=json_explore))
        self.assertEqual(res2["action"], "keep", res2)
        self.assertEqual(res2["source"]["exploreUrl"], json_explore)

    def test_non_female_url_slugs_are_not_removed_but_romance_slugs_are(self):
        explore = (
            "豪门::/haomenzongcai?page={{page}}\n"
            "玄幻::/xianxiaxuanhuan?page={{page}}\n"
            "青春::/langmanqingchun?page={{page}}\n"
            "现代::/xianyan?page={{page}}\n"
            "古代::/guyan?page={{page}}\n"
            "都市::/dushiyanqing?page={{page}}"
        )
        res = apply_female_filter(make_source(explore=explore))
        self.assertEqual(res["action"], "modify", res)
        self.assertEqual(res["removed_categories"], ["现代", "古代", "都市"])
        exp = res["source"]["exploreUrl"]
        for kept in ("豪门::/haomenzongcai?page={{page}}", "玄幻::/xianxiaxuanhuan?page={{page}}", "青春::/langmanqingchun?page={{page}}"):
            self.assertIn(kept, exp)
        self.assertNotIn("现代::", exp)
        self.assertNotIn("古代::", exp)
        self.assertNotIn("都市::", exp)
        json_explore = json.dumps([
            {"title": "豪門", "url": "/haomenzongcai/{{page}}/"},
            {"title": "青春", "url": "/langmanqingchun/{{page}}/"},
            {"title": "玄幻", "url": "/xianxiaxuanhuan/{{page}}/"},
        ], ensure_ascii=False)
        res2 = apply_female_filter(make_source(explore=json_explore))
        self.assertEqual(res2["action"], "keep", res2)
        self.assertEqual(res2["source"]["exploreUrl"], json_explore)


class MixedMenuTests(unittest.TestCase):
    def test_general_male_site_is_kept_unchanged(self):
        src = make_source(explore="玄幻::/xh\n武侠::/wx\n历史::/ls")
        res = apply_female_filter(src)
        self.assertEqual(res["action"], "keep")
        self.assertEqual(res["source"]["exploreUrl"], "玄幻::/xh\n武侠::/wx\n历史::/ls")

    def test_mixed_text_menu_removes_only_explicit_female_categories(self):
        src = make_source(explore="玄幻::/xh\n都市言情::/yq\n历史::/ls\n女生小说::/ns\n总裁::/zc\n民国::/mg\n完本::/wb")
        snapshot = json.dumps({k: src[k] for k in ("searchUrl", "ruleSearch", "ruleToc", "ruleContent", "ruleBookInfo")}, ensure_ascii=False, sort_keys=True)
        res = apply_female_filter(src)
        self.assertEqual(res["action"], "modify")
        self.assertEqual(res["removed_categories"], ["都市言情", "女生小说"])
        self.assertEqual(res["source"]["exploreUrl"], "玄幻::/xh\n历史::/ls\n总裁::/zc\n民国::/mg\n完本::/wb")
        self.assertTrue(res["source"]["enabledExplore"])
        self.assertEqual(json.dumps({k: res["source"][k] for k in ("searchUrl", "ruleSearch", "ruleToc", "ruleContent", "ruleBookInfo")}, ensure_ascii=False, sort_keys=True), snapshot)

    def test_mixed_json_sections_keep_male_section_and_drop_female_section(self):
        explore = json.dumps([
            {"title": "男频", "url": ""}, {"title": "玄幻", "url": "/xh"},
            {"title": "都市", "url": "/ds"}, {"title": "奇幻", "url": "/qh"},
            {"title": "女频", "url": ""}, {"title": "总裁", "url": "/zc"},
            {"title": "现代言情", "url": "/yq"}, {"title": "耽美", "url": "/dm"},
        ], ensure_ascii=False)
        res = apply_female_filter(make_source(explore=explore))
        self.assertEqual(res["action"], "modify")
        kept = json.loads(res["source"]["exploreUrl"])
        self.assertEqual([x["title"] for x in kept], ["男频", "玄幻", "都市", "奇幻"])

    def test_static_js_literal_menu_with_unquoted_style_keys_is_split_safely(self):
        explore = '[{"title":"分类","url":"","style":{layout_flexGrow:1}},{"title":"玄幻","url":"/xh"},{"title":"都市言情","url":"/yq"},{"title":"历史","url":"/ls"}]'
        res = apply_female_filter(make_source(explore=explore))
        self.assertEqual(res["action"], "modify", res)
        self.assertTrue(res["source"]["enabledExplore"])
        self.assertEqual([x["title"] for x in json.loads(res["source"]["exploreUrl"])], ["分类", "玄幻", "历史"])

    def test_female_only_menu_on_generic_name_is_dropped(self):
        src = make_source(name="通用阅读", explore="首页::/\n言情::/yq\n耽美::/dm\n榜单::/rank")
        res = apply_female_filter(src)
        self.assertEqual(res["action"], "drop")
        self.assertIn("only_female_categories_in_menu", res["reasons"])

    def test_json_with_dynamic_urls_is_split_safely_without_disabling_explore(self):
        explore = json.dumps([
            {"title": "玄幻", "url": "<js>'/xh/' + page</js>"},
            {"title": "言情", "url": "<js>'/yq/' + page</js>"},
            {"title": "都市", "url": "<js>'/ds/' + page</js>"},
        ], ensure_ascii=False)
        res = apply_female_filter(make_source(explore=explore))
        self.assertEqual(res["action"], "modify")
        self.assertTrue(res["source"]["enabledExplore"])
        self.assertEqual([x["title"] for x in json.loads(res["source"]["exploreUrl"])], ["玄幻", "都市"])


class DynamicMenuTests(unittest.TestCase):
    def test_unsafe_dynamic_mixed_with_search_disables_discovery_only(self):
        explore = '@js: JSON.stringify([{title:"玄幻",url:"/xh"},{title:"女生频道",url:"/ns"}])'
        src = make_source(explore=explore, search=True)
        res = apply_female_filter(src, access_path="search")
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
        res = apply_female_filter(make_source(explore=explore, search=False), access_path="explore")
        self.assertEqual(res["action"], "drop")
        self.assertIn("dynamic_mixed_menu_unsafe_split_without_usable_search", res["reasons"])

    def test_pure_dynamic_discovery_without_female_markers_is_untouched(self):
        explore = '@js: JSON.stringify([{title:"玄幻",url:"/xh"},{title:"都市",url:"/ds"}])'
        res = apply_female_filter(make_source(explore=explore, search=False), access_path="explore")
        self.assertEqual(res["action"], "keep")
        self.assertEqual(res["source"]["exploreUrl"], explore)


class PolicyAndPublicationTests(unittest.TestCase):
    def test_snapshot_policy_does_not_apply_default_legacy_markers(self):
        content = {"content": "#chapter-content@html", "webJs": "<js>content=content.replace(/沉浸式成人有声体验/g,'');</js>"}
        src = make_source(name="西瓜看书", url="https://www.xiguaks.com", explore=json.dumps([
            {"title": "玄幻", "url": "/tags/xuanhuan/"}, {"title": "都市", "url": "/tags/dushi/"},
            {"title": "言情", "url": "/tags/yanqing/"}, {"title": "武侠", "url": "/tags/wuxia/"}], ensure_ascii=False))
        src["ruleContent"] = content
        female_only = apply_female_filter(src)
        self.assertEqual(female_only["action"], "modify")
        self.assertEqual(female_only["removed_categories"], ["言情"])
        # Default-list publication policy retains the legacy adult/BL marker gate.
        legacy = apply_filter(src, legacy=True, meta=meta_for(src))
        self.assertEqual(legacy["action"], "drop")
        self.assertIn("legacy_", legacy["reasons"][0])

    def test_default_publication_select_still_blocks_old_excluded_host(self):
        src = make_source(name="圣武书屋", url="https://www.sswsk.com/", explore=json.dumps([
            {"title": "奇幻·玄幻", "url": "/catalog/xuanhuan/"},
            {"title": "武侠·仙侠", "url": "/catalog/wuxia/"}], ensure_ascii=False))
        self.assertEqual(apply_female_filter(src)["action"], "keep")
        chosen, approved = select([(src, meta_for(src))], [])
        self.assertEqual(chosen, [])
        self.assertEqual(approved, 0)

    def test_filtered_alias_blocks_clean_same_endpoint_in_select(self):
        def row(host, name, explore=""):
            src = make_source(name=name, url="https://" + host, explore=explore, search=bool(explore) is False)
            return src, meta_for(src)
        clean = row("reader.example", "正常站", "玄幻::/xh\n都市::/ds")
        clean[1]["evidence"]["book_url"] = "https://reader.example"
        clean[1]["evidence"]["toc_url"] = "https://reader.example"
        clean[1]["evidence"]["samples"][0]["final_url"] = "https://reader.example"
        alias_src, alias_meta = row("4yt.net", "别名站", "玄幻::/xh")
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
        self.assertEqual(src["exploreUrl"], "玄幻::/xh\n都市言情::/yq\n历史::/ls")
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

    def test_both_full_lists_pass_their_own_policy_and_expected_counts(self):
        # Dynamic counts: default/snapshot may grow after verified weekly or
        # monthly publish rounds; fixed 211 regression lives in the baseline fixture.
        self.assertGreaterEqual(len(self.default), 86)
        self.assertEqual(self.default_meta["count"], len(self.default))
        self.assertEqual(len(self.default_meta["items"]), len(self.default))
        self.assertGreaterEqual(len(self.snapshot), 211)
        for i, item in enumerate(self.default):
            res = apply_filter(item, meta=self.default_meta["items"][i], legacy=True)
            self.assertEqual(res["action"], "keep", (i, item.get("bookSourceName"), res))
        for i, item in enumerate(self.snapshot):
            res = apply_female_filter(item)
            self.assertEqual(res["action"], "keep", (i, item.get("bookSourceName"), res))
        for label, items in (("default", self.default), ("snapshot", self.snapshot)):
            keys = [site_key(x["bookSourceUrl"]) for x in items]
            self.assertEqual(len(keys), len(set(keys)), label)

    def test_export_validator_accepts_both_lists_with_distinct_policies(self):
        from check_output import check
        res = check(ROOT)
        self.assertTrue(res["ok"], res["errors"])
        self.assertEqual(res["count"], len(self.default))
        self.assertEqual(res["snapshot"]["count"], len(self.snapshot))
        self.assertEqual(res["snapshot"]["unique_normalized_sites"], len({site_key(x["bookSourceUrl"]) for x in self.snapshot}))
        self.assertEqual(res["snapshot"]["errors"], [])

    def test_synced_metadata_sites_and_checksums(self):
        self.assertEqual((ROOT / "SITES.md").read_text(encoding="utf-8"), sites(self.default_meta["items"]))
        verified = json.loads((ROOT / "reports/verified_sources.json").read_text(encoding="utf-8"))
        self.assertEqual(verified["sha256"], hashlib.sha256((ROOT / "dist/legado-free-text-sources.json").read_bytes()).hexdigest())
        self.assertEqual(len(verified["results"]), len(self.default_meta["items"]))
        self.assertEqual({r["candidate_id"] for r in verified["results"]}, {m["candidate_id"] for m in self.default_meta["items"]})
        expected = f"{hashlib.sha256((ROOT / 'dist/refresh-20261220/legado-free-text-sources.json').read_bytes()).hexdigest()}  legado-free-text-sources.json\n"
        self.assertEqual((ROOT / "dist/refresh-20261220/SHA256SUMS.txt").read_text(encoding="utf-8"), expected)

    def test_snapshot_and_default_are_idempotent_on_rerun(self):
        d2 = filter_catalogue(self.default, self.default_meta["items"], "default", legacy=True)
        s2 = filter_catalogue(self.snapshot, None, "snapshot", legacy=False)
        self.assertEqual((d2["summary"]["modified_count"], d2["summary"]["dropped_count"], d2["summary"]["unchanged_count"]), (0, 0, len(self.default)))
        self.assertEqual((s2["summary"]["modified_count"], s2["summary"]["dropped_count"], s2["summary"]["unchanged_count"]), (0, 0, len(self.snapshot)))
        self.assertEqual(d2["sources"], self.default)
        self.assertEqual(s2["sources"], self.snapshot)

    @staticmethod
    def _load_fixture_catalogues():
        fixture = ROOT / "tests/fixtures"
        default = json.loads((fixture / "legado-86-export.json").read_text(encoding="utf-8"))
        default_meta = json.loads((fixture / "legado-86-meta.json").read_text(encoding="utf-8"))
        snapshot = json.loads((fixture / "legado-211-baseline.json").read_text(encoding="utf-8"))
        return default, default_meta, snapshot

    def _assert_dynamic_catalogue_invariants(self, default, default_meta, snapshot):
        """Validate refreshed dynamic catalogues by their actual rows/policy."""
        self.assertGreaterEqual(len(default), 1)
        self.assertEqual(default_meta["count"], len(default))
        self.assertEqual(len(default_meta["items"]), len(default))
        self.assertGreaterEqual(len(snapshot), 1)
        default_hosts = {site_key(x["bookSourceUrl"]) for x in default}
        snapshot_hosts = {site_key(x["bookSourceUrl"]) for x in snapshot}
        for host in ("bgnovel.com", "douhuawenxue.com", "xianqihaotianmi.org"):
            self.assertNotIn(host, default_hosts)
        for host in ("4yt.net", "fushuw.org", "fushutxt.cc", "po5.net", "po.net", "52shuku123.org", "52blxs.com",
                     "po18.in", "po18.work", "haitang4.com", "eyushuwu.com", "3322t.com", "ibbxs.com", "9n9h.com",
                     "520danmei.com", "liyuxiangku.org", "zhanvxs.net", "danmeis.com", "blxsw.cc", "fuwenh.com"):
            self.assertNotIn(host, snapshot_hosts)
        for i, item in enumerate(default):
            res = apply_filter(item, meta=default_meta["items"][i], legacy=True)
            self.assertEqual(res["action"], "keep", (i, item.get("bookSourceName"), res))
        for i, item in enumerate(snapshot):
            res = apply_female_filter(item)
            self.assertEqual(res["action"], "keep", (i, item.get("bookSourceName"), res))

    def _assert_named_boundaries(self, default, snapshot):
        default_hosts = {site_key(x["bookSourceUrl"]) for x in default}
        snapshot_hosts = {site_key(x["bookSourceUrl"]) for x in snapshot}
        default_names = {x.get("bookSourceName") for x in default}
        snapshot_names = {x.get("bookSourceName") for x in snapshot}
        # Dedicated female/romance/danmei sites and aliases stay excluded.
        for host in ("bgnovel.com", "douhuawenxue.com", "xianqihaotianmi.org"):
            self.assertNotIn(host, default_hosts)
        for host in ("4yt.net", "fushuw.org", "fushutxt.cc", "po5.net", "po.net", "52shuku123.org", "52blxs.com",
                     "po18.in", "po18.work", "haitang4.com", "eyushuwu.com", "3322t.com", "ibbxs.com", "9n9h.com",
                     "520danmei.com", "liyuxiangku.org", "zhanvxs.net", "danmeis.com", "blxsw.cc", "fuwenh.com"):
            self.assertNotIn(host, snapshot_hosts)
        # Reviewer-cited general/old-blocklisted sites survive in the frozen fixture.
        for host in ("ciyuanji.com", "rdqsdy.net", "alshuan.com", "haogushi8.cc", "sswsk.com", "xiguaks.com",
                     "esjzone.cc", "dingdian888.com", "25zw.org", "sto66.com", "liudatxt.com", "tmwk.cc", "aabook.cyou"):
            self.assertIn(host, snapshot_hosts)
        for host in ("ciyuanji.com", "rdqsdy.net", "sto66.com"):
            self.assertIn(host, default_hosts)
        self.assertIn("🌸 次元姬", default_names)
        self.assertIn("次元姬网", snapshot_names)
        self.assertIn("格格党", default_names)
        for name in ("圣武书屋", "西瓜看书", "ESJ Zone@zone", "顶点小说", "25中文网", "🍊 格格党", "格格党小说", "格格党书5"):
            self.assertIn(name, snapshot_names)
        sto = next(x for x in snapshot if site_key(x["bookSourceUrl"]) == "sto66.com")
        self.assertIn("玄幻", sto["exploreUrl"])
        self.assertNotIn("言情", sto["exploreUrl"])
        shengwu = next(x for x in snapshot if site_key(x["bookSourceUrl"]) == "sswsk.com")
        shengwu_titles = [x["title"] for x in json.loads(shengwu["exploreUrl"])]
        self.assertEqual(shengwu_titles, ["全部🏷分类", "奇幻·玄幻", "科幻·游戏", "武侠·仙侠",
                                          "都市·娱乐", "历史·军事", "悬疑·灵异", "轻小说"])
        xigua = next(x for x in snapshot if site_key(x["bookSourceUrl"]) == "xiguaks.com")
        self.assertIn("玄幻", xigua["exploreUrl"])
        self.assertNotIn("言情", xigua["exploreUrl"])
        self.assertIn("成人有声体验", json.dumps(xigua["ruleContent"], ensure_ascii=False))
        tadu = next(x for x in snapshot if site_key(x["bookSourceUrl"]) == "tadu.com")
        tadu_exp = tadu["exploreUrl"].replace(" ", "")
        self.assertIn("东方玄幻", tadu_exp)
        self.assertIn("出版频道", tadu_exp)
        self.assertIn("现代都市", tadu_exp)
        self.assertNotIn("女生频道", tadu_exp)
        self.assertNotIn("女推荐榜", tadu_exp)
        alshuan = next(x for x in snapshot if site_key(x["bookSourceUrl"]) == "alshuan.com")
        self.assertIn("全本游戏", alshuan["exploreUrl"])
        self.assertIn("玄幻", alshuan["exploreUrl"])
        self.assertNotIn("全本都市言情", alshuan["exploreUrl"])
        self.assertNotIn("耽美", alshuan["exploreUrl"])
        haogushi = next(x for x in snapshot if site_key(x["bookSourceUrl"]) == "haogushi8.cc")
        haogushi_titles = [x["title"] for x in json.loads(haogushi["exploreUrl"])]
        self.assertIn("玄幻魔法", haogushi_titles)
        self.assertNotIn("都市言情", haogushi_titles)
        self.assertNotIn("女生耽美", haogushi_titles)
        liudatxt = next(x for x in snapshot if site_key(x["bookSourceUrl"]) == "liudatxt.com")
        self.assertIn("玄幻奇幻", liudatxt["exploreUrl"])
        self.assertNotIn("都市言情", liudatxt["exploreUrl"])
        self.assertNotIn("女频频道", liudatxt["exploreUrl"])
        tmwk = next(x for x in snapshot if site_key(x["bookSourceUrl"]) == "tmwk.cc")
        self.assertIn("玄幻", tmwk["exploreUrl"])
        self.assertNotIn("玻璃", tmwk["exploreUrl"])
        self.assertNotIn("基佬", tmwk["exploreUrl"])
        aabook = next(x for x in snapshot if site_key(x["bookSourceUrl"]) == "aabook.cyou")
        self.assertIn("玄幻", aabook["exploreUrl"])
        self.assertIn("都市", aabook["exploreUrl"])
        self.assertNotIn("耽美", aabook["exploreUrl"])
        self.assertNotIn("女尊", aabook["exploreUrl"])

    def test_named_boundary_sites_in_final_lists(self):
        # Fixed name/host expectations are bound to an independent frozen
        # fixture: real publications may legitimately change after a weekly
        # refresh (e.g. "🌸 次元姬" leaving the dynamic list).
        fixture_default, fixture_meta, fixture_snapshot = self._load_fixture_catalogues()
        self._assert_named_boundaries(fixture_default, fixture_snapshot)
        # Live files are validated against their actual refreshed contents and
        # the same female/non-text policy, never fixed membership.
        self._assert_dynamic_catalogue_invariants(self.default, self.default_meta, self.snapshot)
        # Refreshed publication scenario: named boundary rows disappear, yet
        # dynamic checks still pass and adding a dedicated female site is still
        # rejected by the policy.
        changed_hosts = {"ciyuanji.com"}
        refreshed_default = [
            item for item in fixture_default
            if site_key(item["bookSourceUrl"]) not in changed_hosts
        ]
        refreshed_items = [
            meta for item, meta in zip(fixture_default, fixture_meta["items"])
            if site_key(item["bookSourceUrl"]) not in changed_hosts
        ]
        refreshed_meta = dict(
            fixture_meta, count=len(refreshed_default), items=refreshed_items
        )
        refreshed_snapshot = [
            item for item in fixture_snapshot
            if site_key(item["bookSourceUrl"]) != "sto66.com"
        ]
        self._assert_dynamic_catalogue_invariants(
            refreshed_default, refreshed_meta, refreshed_snapshot
        )
        self.assertNotIn(
            "ciyuanji.com",
            {site_key(x["bookSourceUrl"]) for x in refreshed_default},
        )
        self.assertNotIn(
            "sto66.com",
            {site_key(x["bookSourceUrl"]) for x in refreshed_snapshot},
        )
        bad = make_source(name="刷新后待过滤女频站", url="https://m.bgnovel.com", group="言情女频")
        self.assertEqual(apply_filter(bad, meta_for(bad), legacy=True)["action"], "drop")


if __name__ == "__main__":
    unittest.main()
