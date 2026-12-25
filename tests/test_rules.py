import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from legado_audit.dom import UnsupportedSelector, legacy_query_nodes, parse_html, query_selector_all, xpath_eval
from legado_audit.rules import (
    JsRuleError, Resource, UnsupportedRule, build_url_request,
    detect_js_unsupported, eval_rule_list, eval_rule_text, eval_rule_values,
    eval_url_value, jsonpath_eval, parse_explore, render_template,
    split_rule_options,
)


class RuleEngineTests(unittest.TestCase):
    def setUp(self):
        self.html = (
            '<div class="book-img-text"><ul>'
            '<li><a href="/b/1">Book One</a><span class="author">Auth A</span></li>'
            '<li><a href="/b/2">Book Two</a><span class="author">Auth B</span></li>'
            '</ul></div><p class="cat">分类：玄幻</p><div class="intro">Hello &amp; world</div>'
        )
        self.res = Resource("https://example.com/list", 200, {"content-type": "text/html"}, text=self.html)

    def test_legacy_selector_and_attr(self):
        items = eval_rule_list("class.book-img-text@ul@li", self.res)
        self.assertEqual(len(items), 2)
        self.assertEqual(eval_rule_text("tag.a@text", self.res, item=items[0]), "Book One")
        self.assertEqual(eval_rule_text("tag.a.1@text", self.res), "Book Two")
        self.assertEqual(eval_url_value("tag.a.0@href", self.res, absolute_base=self.res.url), "https://example.com/b/1")
        self.assertEqual(eval_rule_text("text.分类：@text", self.res), "分类：玄幻")

    def test_css_explicit_and_replacement(self):
        vals = eval_rule_values("@css:.book-img-text > ul > li a@href", self.res)
        self.assertEqual(vals, ["/b/1", "/b/2"])
        self.assertEqual(eval_rule_text("text.分类：@text##分类：|玄幻.*", self.res), "")
        self.assertEqual(eval_rule_text("p.cat@text##[：:]", self.res), "分类玄幻")
        self.assertEqual(eval_rule_text(".intro@text", self.res), "Hello & world")

    def test_jsonpath_and_filters(self):
        data = {"data": {"list": [
            {"name": "A", "id": 1, "tags": ["x", "y"]},
            {"name": "B", "id": 2, "tags": ["z"]},
        ]}}
        res = Resource("https://example.com/api", 200, {"content-type": "application/json"},
                       text=json.dumps(data))
        items = eval_rule_list("$.data.list[*]", res)
        self.assertEqual(len(items), 2)
        self.assertEqual(eval_rule_text("$.name", res, item=items[0]), "A")
        self.assertEqual(eval_rule_text("$.tags[1]", res, item=items[0]), "y")
        self.assertEqual(len(jsonpath_eval(data, "$..list[?(@.id==2)]")), 1)
        self.assertEqual(len(jsonpath_eval(data, "$.data.list[?(@.name=='A')]")), 1)
        with self.assertRaises(UnsupportedRule):
            jsonpath_eval(data, "$.data.list[?(@.id>1)]")

    def test_xpath_subset(self):
        res = Resource("https://example.com/x", 200, {"content-type": "text/html"},
                       text='<ul><li><a href="/1">One</a></li><li><a href="/2">Two</a></li></ul>')
        self.assertEqual(eval_rule_values("//li/a/@href", res), ["/1", "/2"])
        self.assertEqual(eval_rule_values("//li[1]/a/text()", res), ["One"])
        self.assertEqual(eval_rule_values("//li[last()]/a/@href", res), ["/2"])
        self.assertEqual(len(eval_rule_list("//li", res)), 2)
        self.assertEqual(eval_rule_values("//li[not(@x)]/a/@href", res), ["/1", "/2"])
        with self.assertRaises(UnsupportedRule):
            eval_rule_values("//li[unknown(@x)]", res)

    def test_unsupported_selector_converted(self):
        with self.assertRaises(UnsupportedRule):
            eval_rule_text("div:has(a)@text", self.res)

    def test_css_positional_and_matches(self):
        res = Resource("https://example.com/x", 200, {"content-type": "text/html"},
                       text='<ul><li>Apple</li><li>Banana</li><li>Cherry</li></ul>')
        self.assertEqual(eval_rule_values("li:gt(0)", res), ["Banana", "Cherry"])
        self.assertEqual(eval_rule_values("li:lt(2)", res), ["Apple", "Banana"])
        self.assertEqual(eval_rule_values("li:eq(-1)", res), ["Cherry"])
        self.assertEqual(eval_rule_values("li:matches('an')", res), ["Banana"])

    def test_templates_and_url_options(self):
        self.assertEqual(render_template("q={{key}}&p={{page}}&o={{(page-1)*10}}", key="剑 道", page=2),
                         "q=%E5%89%91%20%E9%81%93&p=2&o=10")
        self.assertEqual(render_template('q={{java.encodeURI(key, "gbk")}}', key="剑"), "q=%BD%A3")
        url, opts = split_rule_options("""/search.html,{
          "method": "post", 'headers': {'Referer': 'https://x.test'}
        }""")
        self.assertEqual(url, "/search.html")
        self.assertEqual(opts["method"], "post")
        self.assertEqual(opts["headers"]["Referer"], "https://x.test")
        req = build_url_request('/s?q={{key}},{"method":"POST","body":"q={{key}}&p={{page}}","charset":"gbk"}',
                                "http://a.test", key="剑", page=1)
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["url"], "http://a.test/s?q=%BD%A3")
        self.assertEqual(req["body"], "q=%BD%A3&p=1")
        with self.assertRaises(UnsupportedRule):
            render_template("{{java.lang.Runtime.getRuntime()}}")
        with self.assertRaises(UnsupportedRule):
            render_template("{{@@href}}")

    def test_js_detection_and_explore_parse(self):
        self.assertIsNotNone(detect_js_unsupported({"ruleContent": {"content": "@js:1"}}))
        self.assertIsNotNone(detect_js_unsupported({"ruleToc": {"chapterList": "<js>1</js>"}}))
        self.assertIsNotNone(detect_js_unsupported({"webJs": "x"}))
        self.assertIsNone(detect_js_unsupported({"ruleContent": {"content": ".content@text"}}))
        with self.assertRaises(JsRuleError):
            eval_rule_text("@js:1", self.res)
        entries = parse_explore('[{"title":"A","url":"/a?p={{page}}"}]')
        self.assertEqual(entries[0]["title"], "A")
        lines = parse_explore("分类一::https://x.test/1?p={{page}}\n分类二::https://x.test/2")
        self.assertEqual(len(lines), 2)

    def test_legacy_exclusion_index(self):
        root = parse_html('<dl class="dd"><dd>0</dd><dd>1</dd><dd>2</dd><dd>3</dd></dl>')
        nodes, ex = legacy_query_nodes(root, "tag.dd!0:1@text")
        self.assertEqual([n.raw_text() for n in nodes], ["2", "3"])
        nodes2, _ = legacy_query_nodes(root, "tag.dd!-1@text")
        self.assertEqual([n.raw_text() for n in nodes2], ["0", "1", "2"])

    def test_deep_dom_traversal_and_serialization_are_iterative(self):
        depth = 2000
        html = '<div>' * depth + '<span class="target">正文</span>' + '</div>' * depth
        root = parse_html(html)
        self.assertEqual(len(list(root.iter_elements())), depth + 1)
        nodes = query_selector_all(root, ".target")
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].raw_text(), "正文")
        self.assertEqual(root.raw_text().strip(), "正文")
        self.assertEqual(root.inner_html().count("<div>"), depth)
        serialized = root.outer_html()
        self.assertEqual(serialized.count("<div>"), depth)
        self.assertEqual(serialized.count("</div>"), depth)
        self.assertIn("<span class=\"target\">正文</span>", serialized)

    def test_parse_html_wraps_parser_assertion_as_input_error(self):
        from legado_audit.dom import HtmlParseError
        with mock.patch(
                "legado_audit.dom._TreeBuilder.feed",
                side_effect=AssertionError("expected name token at '<![['")):
            with self.assertRaises(HtmlParseError):
                parse_html("<![[")


if __name__ == "__main__":
    unittest.main()
