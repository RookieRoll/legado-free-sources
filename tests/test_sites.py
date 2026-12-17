import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from legado_audit.sites import (
    apply_alias_map, derive_aliases_from_redirects, is_registrable_domain,
    normalize_host, registrable_domain, site_key, split_url_list,
)


class SiteNormalizationTests(unittest.TestCase):
    def test_scheme_case_path_default_port_and_idna(self):
        self.assertEqual(normalize_host("WWW.Example.COM:443"), "example.com")
        self.assertEqual(normalize_host("M.Example.COM:80"), "example.com")
        self.assertEqual(site_key("HTTPS://WWW.Example.COM.:443/a/b?x=1"), "example.com")
        self.assertEqual(site_key("http://example.com:80/other"), "example.com")
        self.assertEqual(site_key("https://example.com/a"), site_key("http://example.com/b"))
        self.assertEqual(site_key("https://www.例子.测试.:443/a"), "xn--fsqu00a.xn--0zwm56d")
        self.assertEqual(normalize_host("example.com:8080"), "example.com:8080")

    def test_nondefault_port_preserved_with_prefix_normalization(self):
        self.assertEqual(site_key("http://example.com:8080/a"), "example.com:8080")
        self.assertEqual(site_key("http://m.example.com:8080/a"), "example.com:8080")
        self.assertEqual(site_key("https://www.example.com:8443/a"), "example.com:8443")
        self.assertNotEqual(site_key("http://example.com:8080/a"), site_key("http://example.com/a"))
        self.assertNotEqual(site_key("http://m.example.com:8080/a"), site_key("http://www.example.com:8443/a"))

    def test_www_m_wap_merged_by_normalization(self):
        keys = {site_key(u) for u in [
            "https://example.com", "https://www.example.com",
            "https://m.example.com", "https://wap.example.com",
        ]}
        self.assertEqual(keys, {"example.com"})
        self.assertEqual(site_key("https://www.example.com.cn/a"), "example.com.cn")
        self.assertEqual(site_key("https://m.example.co.uk/a"), "example.co.uk")
        self.assertEqual(site_key("http://m.2kk.la#"), "2kk.la")
        self.assertEqual(site_key("http://www.xyetianlian.com"), "xyetianlian.com")
        self.assertEqual(site_key("https://wap.example.com", {"wap.example.com": "m.example.com",
                                                             "m.example.com": "example.com"}), "example.com")

    def test_public_suffix_or_single_label_not_stripped(self):
        self.assertEqual(site_key("https://www.com"), "www.com")
        self.assertEqual(site_key("https://m.co.uk"), "m.co.uk")
        self.assertEqual(site_key("https://www.com.cn"), "www.com.cn")
        self.assertEqual(site_key("https://m.gov.cn"), "m.gov.cn")
        self.assertFalse(is_registrable_domain("com"))
        self.assertFalse(is_registrable_domain("co.uk"))
        self.assertFalse(is_registrable_domain("com.cn"))
        self.assertTrue(is_registrable_domain("example.com.cn"))
        self.assertTrue(is_registrable_domain("example.co.uk"))

    def test_other_subdomains_and_independent_hosting_not_merged(self):
        self.assertEqual(site_key("https://ncode.syosetu.com"), "ncode.syosetu.com")
        self.assertNotEqual(site_key("https://foo.github.io"), site_key("https://bar.github.io"))
        self.assertNotEqual(site_key("https://a.example.com"), site_key("https://b.example.com"))
        self.assertNotEqual(site_key("https://foo.github.io"), site_key("https://foo.gitlab.io"))
        self.assertEqual(site_key("https://foo.github.io/path"), "foo.github.io")

    def test_redirect_alias_evidence_only_permanent_and_normalized(self):
        recs = [
            {"from_host": "old-site.com", "to_host": "www.new-site.com", "status": 301},
            {"from_host": "m.temp-site.com", "to_host": "new-site.com", "status": 302},
            {"from_host": "www.same-site.com", "to_host": "same-site.com", "status": 301},
        ]
        aliases = derive_aliases_from_redirects(recs)
        self.assertEqual(aliases, {"old-site.com": "new-site.com"})
        self.assertEqual(apply_alias_map(["www.old-site.com", "m.new-site.com"], aliases),
                         {"www.old-site.com": "new-site.com", "m.new-site.com": "new-site.com"})
        self.assertEqual(apply_alias_map(["www.same-site.com", "same-site.com"], aliases),
                         {"www.same-site.com": "same-site.com", "same-site.com": "same-site.com"})

    def test_redirect_alias_chain_normalized_and_cycle_removed(self):
        chain = derive_aliases_from_redirects([
            {"from_host": "m.yetianlian.la", "to_host": "m.xyetianlian.com", "status": 301},
            {"from_host": "m.xyetianlian.com", "to_host": "xyetianlian.com", "status": 308},
        ])
        self.assertEqual(chain, {"yetianlian.la": "xyetianlian.com"})
        mapping = apply_alias_map(["m.yetianlian.la", "m.xyetianlian.com", "www.xyetianlian.com"], chain)
        self.assertEqual(set(mapping.values()), {"xyetianlian.com"})
        self.assertEqual(site_key("https://m.yetianlian.la/x", chain), "xyetianlian.com")
        cycle = derive_aliases_from_redirects([
            {"from_host": "a.example.com", "to_host": "b.example.com", "status": 301},
            {"from_host": "b.example.com", "to_host": "a.example.com", "status": 301},
        ])
        self.assertEqual(cycle, {})
        cycle_chain = derive_aliases_from_redirects([
            {"from_host": "a.example.com", "to_host": "b.example.com", "status": 301},
            {"from_host": "b.example.com", "to_host": "c.example.com", "status": 301},
            {"from_host": "c.example.com", "to_host": "b.example.com", "status": 301},
        ])
        self.assertEqual(cycle_chain, {})
        self.assertEqual(site_key("https://a.example.com", {
            "a.example.com": "b.example.com", "b.example.com": "a.example.com"}), "a.example.com")

    def test_public_suffix_and_independent_subdomains_not_merged(self):
        self.assertEqual(registrable_domain("books.example.com.cn"), "example.com.cn")
        self.assertEqual(registrable_domain("shop.example.co.uk"), "example.co.uk")
        self.assertEqual(registrable_domain("www.example.com"), "example.com")
        self.assertNotEqual(site_key("https://foo.github.io"), site_key("https://bar.github.io"))
        self.assertNotEqual(site_key("https://a.example.com.cn"), site_key("https://b.example.com.cn"))
        self.assertEqual(site_key("https://www.example.com.cn", {"www.example.com.cn": "example.com.cn"}), "example.com.cn")

    def test_split_url_list(self):
        self.assertEqual(split_url_list("https://a.com, https://b.com/x"), ["https://a.com", "https://b.com/x"])
        self.assertEqual(split_url_list("https://a.com/path?a=1,2"), ["https://a.com/path?a=1,2"])


if __name__ == "__main__":
    unittest.main()
