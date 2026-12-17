import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from legado_audit.verifier import (
    classify_content, normalize_content_text, select_sample_indices, strip_markup,
)

VALID = "山雨欲来风满楼，少年握紧长剑望向远方。" * 30


class ContentValidationTests(unittest.TestCase):
    def test_valid_free_text_passes(self):
        v = classify_content("<p>" + VALID + "</p>", 300, 80)
        self.assertTrue(v["ok"])
        self.assertEqual(v["reason"], "ok")
        self.assertGreaterEqual(v["chars"], 300)
        self.assertGreaterEqual(v["cjk"], 80)
        self.assertEqual(len(v["sha256"]), 64)
        self.assertNotIn("山雨", str(v))

    def test_paywall_and_trial_rejected(self):
        pay = VALID + " 本章为付费章节，请购买后阅读。"
        v = classify_content(pay)
        self.assertFalse(v["ok"])
        self.assertEqual(v["category"], "paywall")
        trial = "免费试读到这里结束，后续内容请订阅。" * 20
        v2 = classify_content(trial)
        self.assertFalse(v2["ok"])
        self.assertEqual(v2["category"], "trial")

    def test_empty_shell_announcement_and_non_text(self):
        v = classify_content("")
        self.assertEqual(v["reason"], "empty_shell")
        v = classify_content("站点公告：本站服务器正在维护，请稍后访问。")
        self.assertFalse(v["ok"])
        self.assertEqual(v["category"], "empty_shell")
        v = classify_content("aGVsbG8gd29ybGQg" * 80)
        self.assertFalse(v["ok"])
        self.assertEqual(v["reason"], "content_non_text")
        v = classify_content("短文本")
        self.assertFalse(v["ok"])
        self.assertEqual(v["reason"], "content_too_short")

    def test_late_chapter_sampling(self):
        self.assertEqual(select_sample_indices(1), [0])
        idx = select_sample_indices(100)
        self.assertEqual(len(idx), 2)
        self.assertEqual(idx[0], 0)
        self.assertGreater(idx[1], 50)
        self.assertGreaterEqual(idx[1], 79)
        self.assertLess(idx[1], 100)
        idx2 = select_sample_indices(2)
        self.assertEqual(idx2, [0, 1])

    def test_strip_markup_and_normalize(self):
        t = strip_markup("<html><body><div>Hello</div><script>x=1</script></body></html>")
        self.assertIn("Hello", t)
        self.assertNotIn("x=1", t)
        self.assertEqual(normalize_content_text("a\u3000 b\n\n\nc"), "a b\nc")


if __name__ == "__main__":
    unittest.main()
