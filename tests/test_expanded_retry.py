"""Offline checks for converting previously unsupported Legado rules."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from legado_audit.compat import adapt, plain_selector
from legado_audit.rules import Resource, UnsupportedRule, eval_url_value


def source():
    return dict(bookSourceName="test",bookSourceType=0,bookSourceUrl="https://example.org",
                searchUrl="/search?q={{key}}",ruleSearch={"bookList":"li","bookUrl":"a@href"},
                ruleToc={"chapterList":"a","chapterUrl":"href"},
                ruleContent={"content":"#article@text"})


class RetryConversion(unittest.TestCase):
    def test_only_literal_lookup(self):
        self.assertEqual(plain_selector('<js>java.getString("a@text")</js>'),"a@text")
        self.assertEqual(plain_selector('h1@text@js:result.trim()'),"h1@text")
        for value in ["@js:java.getString(key)",'@js:java.getString("a"); other()']:
            self.assertEqual(plain_selector(value),value)

    def test_optional_metadata(self):
        s = source()
        s["ruleSearch"].update(intro="@get:{desc}",name='h1@text@put:{id: $.id}')
        data,err = adapt(s)
        self.assertIsNone(err)
        self.assertNotIn("intro",data["ruleSearch"])
        self.assertEqual(data["ruleSearch"]["name"],"h1@text")

    def test_required_variable(self):
        s = source()
        s["ruleContent"]["content"] = "@get:{secret}"
        self.assertIsNone(adapt(s)[0])

    def test_explore_fallback(self):
        s = source()
        s["searchUrl"] = "{{source.getKey()}}"
        s.update(exploreUrl="推荐::/books",ruleExplore={"bookList":"li","bookUrl":"a@href"})
        data,err = adapt(s)
        self.assertIsNone(err)
        self.assertNotIn("searchUrl",data)
        self.assertTrue(data["enabledExplore"])

    def test_key_encoding(self):
        s = source()
        s["searchUrl"] = "/?search={{java.encodeURI(key)}}"
        self.assertEqual(adapt(s)[0]["searchUrl"],"/?search={{key}}")

    def test_item_template(self):
        res = Resource("https://example.org/",200,{},text="{}")
        rule = "/book/{{$.book.id}}.html"
        self.assertEqual(eval_url_value(rule,res,item={"book":{"id":23}}),
                         "https://example.org/book/23.html")
        for value in ["../foo","a?b", "abc&k=123", ""]:
            with self.assertRaises(UnsupportedRule):
                eval_url_value(rule,res,item={"book":{"id":value}})
        with self.assertRaises(UnsupportedRule):
            eval_url_value("/{{foo()}}",res)

    def test_next_page_only(self):
        s = source()
        s["ruleContent"]["nextContentUrl"] = r'text.下一@href @js: var next=/_\d+\.html/.test(result) ? result : ""; next;'
        data,err = adapt(s)
        self.assertIsNone(err)
        rule = data["ruleContent"]["nextContentUrl"]
        self.assertNotIn("@js:",rule)
        for suffix,expected in [("9_2","https://example.org/9_2.html"),("10","")]:
            html = f'<a href="/{suffix}.html">下一页</a>'
            res = Resource("https://example.org/9.html",200,{},text=html)
            self.assertEqual(eval_url_value(rule,res),expected)

    def test_unknown_pagination(self):
        s = source()
        s["ruleContent"]["nextContentUrl"] = 'text.下一@href@js:fetchNext(result)'
        self.assertIsNone(adapt(s)[0])

class Coverage(unittest.TestCase):
    def test_skipped_alternatives(self):
        from review_retry import coverage
        batch = {"jobs":{"demo":[
            dict(source=source(), candidate_id=cid, round_group="alternate") for cid in "abc"]}}
        records = {"a":{"code":"timeout","status":"failed"}}
        self.assertEqual(coverage(batch, records)[1], {"same_unreachable_route":2})
        batch["jobs"]["demo"][1]["source"]["searchUrl"] = "/another/{{key}}"
        with self.assertRaises(ValueError):
            coverage(batch, records)
        records["b"] = {"code":"passed","status":"passed"}
        self.assertEqual(coverage(batch, records)[1], {"prior_pass":1})

    def test_parse_failure_does_not_skip(self):
        from review_retry import coverage
        batch = {"jobs":{"demo":[
            dict(source=source(), candidate_id=cid, round_group="alternate") for cid in "ab"]}}
        with self.assertRaises(ValueError):
            coverage(batch, {"a":{"code":"search_empty","status":"failed"}})
