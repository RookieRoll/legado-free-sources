import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from legado_audit import rules as audit_rules
from legado_audit.dom import HtmlParseError
from legado_audit.verifier import FetchResult, Verifier, VerifyConfig

VALID = "青山隐隐水迢迢，少年负剑过石桥。" * 30


def make_source(**overrides):
    s = {
        "bookSourceName": "Fake Source",
        "bookSourceUrl": "https://example.test",
        "bookSourceType": 0,
        "searchUrl": "/search?q={{key}}",
        "ruleSearch": {
            "bookList": "class.results@li",
            "name": "tag.a@text",
            "author": "class.author@text",
            "bookUrl": "tag.a@href",
        },
        "ruleBookInfo": {
            "name": '[property="og:novel:name"]@content',
            "author": '[property="og:novel:author"]@content',
            "tocUrl": "class.toc-link@href",
        },
        "ruleToc": {
            "chapterList": "class.chapters@li",
            "chapterName": "tag.a@text",
            "chapterUrl": "tag.a@href",
        },
        "ruleContent": {"content": ".content@text"},
    }
    s.update(overrides)
    return s


def ok(url, text, content_type="text/html", redirects=None):
    return FetchResult(
        ok=True, url=url, final_url=url, status=200, headers={"content-type": content_type},
        body=text.encode("utf-8"), text=text, encoding="utf-8",
        content_type=content_type, elapsed=0.01, attempts=1, redirects=redirects or [],
        bytes_in=len(text.encode("utf-8")),
    )


class FakeHttp:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []
        self.request_count = 0
        self.error_count = 0

    def fetch(self, url, method="GET", body=None, headers=None, charset_hint=None,
              timeout=None, max_retries=None):
        self.calls.append((url, method, body))
        self.request_count += 1
        if url in self.pages:
            val = self.pages[url]
            if callable(val):
                return val(url)
            return ok(url, val)
        self.error_count += 1
        return FetchResult(ok=False, url=url, final_url=url, status=404,
                           error="HTTP 404", error_type="http_error", elapsed=0.01, attempts=1)


def build_pages(chapter_count=100, chapter_override=None):
    search = ('<ul class="results"><li><a href="/book/1">Test Book</a>'
              '<span class="author">Author A</span></li></ul>')
    detail = ('<html><head><meta property="og:novel:name" content="Test Book">'
              '<meta property="og:novel:author" content="Author A"></head>'
              '<body><a class="toc-link" href="/toc/1">目录</a></body></html>')
    lis = "".join(f'<li><a href="/chapter/{i+1}">Chapter {i+1}</a></li>' for i in range(chapter_count))
    toc = f'<ul class="chapters">{lis}</ul>'
    pages = {
        "https://example.test/search?q=%E5%89%91": search,
        "https://example.test/book/1": detail,
        "https://example.test/toc/1": toc,
    }
    for i in range(chapter_count):
        body = VALID + f" 第{i+1}章 秘密正文不应落盘"
        if chapter_override and i in chapter_override:
            pages[f"https://example.test/chapter/{i+1}"] = chapter_override[i]
        else:
            body = VALID if i not in (0, 79, 99) else VALID + f" 第{i+1}章 秘密正文不应落盘"
            pages[f"https://example.test/chapter/{i+1}"] = f'<div class="content"><p>{body}</p></div>'
    return pages


class VerifierTests(unittest.TestCase):
    def test_full_reading_pipeline_and_late_chapter(self):
        pages = build_pages(100)
        http = FakeHttp(pages)
        v = Verifier(VerifyConfig(timeout=1, max_retries=0, keywords=("剑",), max_search_keywords=1), http)
        res = v.verify(make_source(), "cid1", {"repo": "test/repo", "file": "x.json"})
        self.assertEqual(res["status"], "passed", res)
        self.assertEqual(res["category"], "ok")
        ev = res["evidence"]
        self.assertEqual(ev["chapter_count"], 100)
        self.assertEqual(ev["sampled_indices"], [0, 79])
        self.assertEqual(len(ev["samples"]), 2)
        self.assertTrue(all(s["ok"] for s in ev["samples"]))
        self.assertGreaterEqual(ev["samples"][0]["chars"], 300)
        urls = [c[0] for c in http.calls]
        self.assertIn("https://example.test/chapter/1", urls)
        self.assertIn("https://example.test/chapter/80", urls)  # index 79 late sample
        self.assertNotIn("https://example.test/chapter/100", urls)
        self.assertNotIn("秘密正文不应落盘", json.dumps(res, ensure_ascii=False))

    def test_explore_only_source_passes_with_explore_access_path(self):
        pages = build_pages(5)
        pages["https://example.test/list/1.html"] = (
            '<ul class="list"><li><a href="/book/1">Test Book</a>'
            '<span class="author">Author A</span></li></ul>')
        src = make_source(
            searchUrl="",
            exploreUrl="分类::/list/{{page}}.html",
            ruleExplore={"bookList": "class.list@li", "name": "tag.a@text",
                         "author": "class.author@text", "bookUrl": "tag.a@href"},
        )
        http = FakeHttp(pages)
        v = Verifier(VerifyConfig(timeout=1, max_retries=0, keywords=("剑",),
                                   max_search_keywords=1), http)
        res = v.verify(src, "cid-explore", {"repo": "test/repo", "file": "x.json"})
        self.assertEqual(res["status"], "passed", res)
        self.assertEqual(res["access_path"], "explore")

    def test_js_source_is_unsupported_without_http(self):
        http = FakeHttp({})
        v = Verifier(VerifyConfig(timeout=1, max_retries=0), http)
        src = make_source(ruleContent={"content": "@js:function(){return ''}"})
        res = v.verify(src, "cid2")
        self.assertEqual(res["status"], "unsupported")
        self.assertEqual(res["category"], "js_unsupported")
        self.assertEqual(http.request_count, 0)

    def test_init_rule_unsupported_without_http(self):
        http = FakeHttp({})
        v = Verifier(VerifyConfig(timeout=1, max_retries=0), http)
        src = make_source(ruleBookInfo={**make_source()["ruleBookInfo"], "init": "@put:{n:'x'}"})
        res = v.verify(src, "cid3")
        self.assertEqual(res["status"], "unsupported")
        self.assertEqual(res["reason_code"], "unsupported_rule")
        self.assertEqual(http.request_count, 0)

    def test_unsupported_selector_marks_unsupported(self):
        pages = build_pages(10)
        http = FakeHttp(pages)
        v = Verifier(VerifyConfig(timeout=1, max_retries=0, keywords=("剑",), max_search_keywords=1), http)
        src = make_source(ruleToc={"chapterList": "div:has(a)", "chapterName": "a@text", "chapterUrl": "a@href"})
        res = v.verify(src, "cid4")
        self.assertEqual(res["status"], "unsupported", res)
        self.assertEqual(res["category"], "unsupported")

    def test_paywall_trial_and_empty_shell_filter(self):
        base_pages = build_pages(100)
        cases = [
            (base_pages | {"https://example.test/chapter/80": '<div class="content">' + VALID + " 本章为付费章节，请购买后阅读。</div>"}, "paywall", "content_paywall"),
            (base_pages | {"https://example.test/chapter/80": '<div class="content">免费试读至此结束，后续请订阅。</div>'}, "trial", "content_trial"),
            (base_pages | {"https://example.test/chapter/80": '<div class="content"></div>'}, "empty_shell", "empty_shell"),
            (base_pages | {"https://example.test/chapter/80": '<div class="content">' + ("aGVsbG8=" * 100) + '</div>'}, "empty_shell", "content_non_text"),
        ]
        for pages, category, code in cases:
            http = FakeHttp(pages)
            v = Verifier(VerifyConfig(timeout=1, max_retries=0, keywords=("剑",), max_search_keywords=1), http)
            res = v.verify(make_source(), "cid")
            self.assertEqual(res["status"], "failed", res)
            self.assertEqual(res["category"], category, res)
            self.assertEqual(res["reason_code"], code, res)
            self.assertNotIn("青山隐隐", json.dumps(res["evidence"].get("samples", []), ensure_ascii=False))

    def test_late_chapter_failure_detected(self):
        pages = build_pages(100, {79: '<div class="content">站点公告：正在维护。</div>'})
        http = FakeHttp(pages)
        v = Verifier(VerifyConfig(timeout=1, max_retries=0, keywords=("剑",), max_search_keywords=1), http)
        res = v.verify(make_source(), "cid")
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["evidence"]["sampled_indices"], [0, 79])
        self.assertEqual(res["evidence"]["samples"][-1]["chapter_index"], 79)
        self.assertFalse(res["evidence"]["samples"][-1]["ok"])

    def test_stripped_sensitive_headers(self):
        pages = build_pages(10)
        http = FakeHttp(pages)
        v = Verifier(VerifyConfig(timeout=1, max_retries=0, keywords=("剑",), max_search_keywords=1), http)
        src = make_source(header=json.dumps({"User-Agent": "UA", "Cookie": "sid=1", "Authorization": "Bearer x"}))
        res = v.verify(src, "cid")
        self.assertEqual(res["status"], "passed", res)
        self.assertEqual(http.calls and True, True)
        # fetch strips headers internally; verify source meta evidence does not retain values
        self.assertNotIn("Bearer x", json.dumps(res, ensure_ascii=False))

    def test_deep_html_fixture_passes_without_recursion(self):
        depth = 2000
        pages = build_pages(2)
        search_url = "https://example.test/search?q=%E5%89%91"
        pages[search_url] = (
            "<div>" * depth + '<ul class="results"><li><a href="/book/1">Test Book</a>'
            '<span class="author">Author A</span></li></ul>' + "</div>" * depth)
        pages["https://example.test/book/1"] = (
            '<html><head><meta property="og:novel:name" content="Test Book">'
            '<meta property="og:novel:author" content="Author A"></head><body>'
            + "<div>" * depth + '<a class="toc-link" href="/toc/1">目录</a>'
            + "</div>" * depth + "</body></html>")
        lis = "".join(f'<li><a href="/chapter/{i+1}">Chapter {i+1}</a></li>' for i in range(2))
        pages["https://example.test/toc/1"] = (
            "<html><body>" + "<div>" * depth + f'<ul class="chapters">{lis}</ul>'
            + "</div>" * depth + "</body></html>")
        for i in range(2):
            pages[f"https://example.test/chapter/{i+1}"] = (
                '<div class="content"><p>' + "<span>" * depth + VALID
                + f" 第{i+1}章 秘密正文不应落盘" + "</span>" * depth + "</p></div>")
        v = Verifier(VerifyConfig(
            timeout=1, max_retries=0, keywords=("剑",), max_search_keywords=1,
            sampling_mode="random_one", sampling_seed="20261224",
        ), FakeHttp(pages))
        res = v.verify(make_source(), "deep-html")
        self.assertEqual(res["status"], "passed", res)
        self.assertIsNone(res.get("error_kind"))

    def test_true_html_parse_error_is_pending_not_internal(self):
        pages = build_pages(2)
        pages["https://example.test/book/1"] = '<html data-test="simulate-parse-error"></html>'
        real_parse_html = audit_rules.parse_html

        def parse_or_raise(text):
            if "simulate-parse-error" in text:
                raise HtmlParseError("malformed HTML markup")
            return real_parse_html(text)

        v = Verifier(VerifyConfig(
            timeout=1, max_retries=0, keywords=("剑",), max_search_keywords=1,
            sampling_mode="random_one", sampling_seed="20261224",
        ), FakeHttp(pages))
        with mock.patch.object(audit_rules, "parse_html", side_effect=parse_or_raise):
            res = v.verify(make_source(), "malformed-input")
        self.assertEqual(res["status"], "unsupported", res)
        self.assertEqual(res["category"], "unsupported", res)
        self.assertEqual(res["reason_code"], "input_parse_error", res)
        self.assertIsNone(res.get("error_kind"))

    def test_lenient_malformed_html_stays_normal_parse_failure(self):
        # Incomplete markup is tolerated by stdlib HTMLParser across Python
        # patch versions; it must take the normal failed-parse path rather
        # than being misclassified as input_parse_error or internal error.
        pages = build_pages(2)
        pages["https://example.test/book/1"] = "<div"
        v = Verifier(VerifyConfig(
            timeout=1, max_retries=0, keywords=("剑",), max_search_keywords=1,
            sampling_mode="random_one", sampling_seed="20261224",
        ), FakeHttp(pages))
        res = v.verify(make_source(), "lenient-malformed-input")
        self.assertEqual(res["status"], "failed", res)
        self.assertNotEqual(res["reason_code"], "input_parse_error", res)
        self.assertEqual(res["reason_code"], "toc_too_few_chapters", res)
        self.assertIsNone(res.get("error_kind"))

    def test_real_internal_exception_still_blocks_as_verifier_error(self):
        pages = build_pages(10)
        pages["https://example.test/book/1"] = lambda _url: (_ for _ in ()).throw(
            RuntimeError("injected verifier internal failure"))
        v = Verifier(VerifyConfig(
            timeout=1, max_retries=0, keywords=("剑",), max_search_keywords=1,
            sampling_mode="random_one", sampling_seed="20261224",
        ), FakeHttp(pages))
        res = v.verify(make_source(), "internal")
        self.assertEqual(res["status"], "failed", res)
        self.assertEqual(res["reason_code"], "verifier_error", res)
        self.assertEqual(res["error_kind"], "internal_exception", res)


if __name__ == "__main__":
    unittest.main()
