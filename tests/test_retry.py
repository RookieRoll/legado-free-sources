import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from legado_audit.compat import adapt
from legado_audit.rules import Resource, eval_rule_text, eval_rule_list
from legado_audit.verifier import Verifier
from test_verifier import FakeHttp, build_pages, make_source


class RetryTests(unittest.TestCase):
    def test_remove_unused_js_and_check_real_route(self):
        src = make_source(loginUrl="@js:unused", exploreUrl="@js:dynamic",
                          ruleExplore={"bookList":"li"}, loginCheckJs="unused()")
        src["ruleSearch"]["coverUrl"] = "<js>unused()</js>"
        candidate, reason = adapt(src)
        self.assertIsNone(reason)
        self.assertNotIn("loginUrl", candidate)
        self.assertNotIn("exploreUrl", candidate)
        self.assertNotIn("coverUrl", candidate["ruleSearch"])
        self.assertIn("coverUrl", src["ruleSearch"])
        result = Verifier(http_client=FakeHttp(build_pages())).verify(candidate)
        self.assertEqual(result["status"], "passed", result)
        self.assertNotIn("秘密正文", json.dumps(result, ensure_ascii=False))

    def test_dynamic_book_and_chapter_are_not_stripped(self):
        for field, key in [("ruleContent","content"), ("ruleToc","chapterList"),
                           ("ruleBookInfo","tocUrl"), ("ruleSearch","bookUrl")]:
            src = make_source()
            src[field][key] = "@js:required()"
            self.assertIsNone(adapt(src)[0], field)

    def test_discovery_without_dynamic_search(self):
        src = make_source(searchUrl="@js:query", exploreUrl="分类::/list")
        src["ruleExplore"] = src["ruleSearch"]
        candidate, _ = adapt(src)
        self.assertNotIn("searchUrl", candidate)
        self.assertTrue(candidate["enabledExplore"])

    def test_static_request_alternative(self):
        src = make_source(searchUrl='/q?k={{key}},{"method":"GET","webView":true}')
        self.assertNotIn("webView", adapt(src)[0]["searchUrl"])
        src["searchUrl"] = '/q,{"webView":true,"webJs":"x()"}'
        self.assertIsNone(adapt(src)[0])

    def test_detail_scope(self):
        for init, page, name in [
            ("class.info", '<h1>wrong</h1><div class="info"><h1>inside</h1><a href="/toc/1">toc</a></div>', "h1@text"),
            ("$.data", '{"name":"wrong","data":{"name":"inside","url":"/toc/1"}}', "$.name"),
        ]:
            pages = build_pages()
            pages["https://example.test/book/1"] = page
            src = make_source(ruleBookInfo={"init":init, "name":name,
                                             "tocUrl":"$.url" if name.startswith("$") else "a@href"})
            r = Verifier(http_client=FakeHttp(pages)).verify(src)
            self.assertEqual(r["status"], "passed", r)
            self.assertEqual(r["evidence"]["book_title"], "inside")

    def test_empty_init_must_fail(self):
        src = make_source(ruleBookInfo={"init":"class.absent"})
        r = Verifier(http_client=FakeHttp(build_pages())).verify(src)
        self.assertEqual(r["status"], "failed")
        self.assertEqual(r["reason_code"], "empty_init")

    def test_combination_and_xpath(self):
        page = Resource("https://example.test",200,{},text="<a selected='yes'>A</a><a>B</a><b>C</b>")
        self.assertEqual(eval_rule_text("//a[not(@selected)]&&//b",page),"B\nC")
        self.assertEqual(len(eval_rule_list("//a[position()>1]",page)),1)

    def test_prefix_replacement_removes_instead_of_inserting(self):
        from legado_audit.verifier import _apply_content_replace
        self.assertEqual(_apply_content_replace("正文广告","##广告"),"正文")
        self.assertEqual(_apply_content_replace("正文广告","##广告##"),"正文")
        self.assertEqual(_apply_content_replace("正文广告","广告##结束"),"正文结束")

    def test_rewrite_only_known_selectors(self):
        s = make_source(ruleBookInfo={"init":'@put:{n:"h1@text"}', "name":"@get:{n}",
                                      "author":"{{@@.author@text}}"})
        s["ruleContent"]["webJs"] = ""
        s["ruleToc"]["chapterName"] = 'text\n@js:result.replace("★", "")'
        s["ruleToc"]["chapterUrl"] = 'a@href##$##,{"webView":true}'
        result, why = adapt(s)
        self.assertIsNone(why)
        self.assertEqual(result["ruleBookInfo"],{"name":"h1@text","author":".author@text"})
        self.assertEqual(result["ruleToc"]["chapterName"],"text")
        self.assertEqual(result["ruleToc"]["chapterUrl"],"a@href")
        s["ruleContent"]["webJs"] = "required()"
        self.assertIsNone(adapt(s)[0])
        s["ruleContent"]["webJs"] = ""
        s["ruleBookInfo"]["name"] = "@get:{missing}"
        self.assertIsNone(adapt(s)[0])

    def test_homepage_metadata_and_alias(self):
        from review_retry import flagged_home, signature
        from legado_audit.dom import parse_html
        self.assertTrue(flagged_home(parse_html('<title>耽美小说</title><a>首页</a>')))
        self.assertTrue(flagged_home(parse_html('<meta name="description" content="18禁">')))
        self.assertFalse(flagged_home(parse_html('<title>免费书库</title><a>科幻</a>')))
        def identity(host, title):
            return signature({"bookSourceName": title},
                             {"book_url": host+"/book/12", "toc_url": host+"/toc/12"})
        self.assertEqual(identity("https://a.example","📚 小书库"),
                         identity("https://b.example","小书库"))
