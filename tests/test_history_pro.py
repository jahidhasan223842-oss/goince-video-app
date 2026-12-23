#!/usr/bin/env python3
"""HISTORY_PRO_V1 tests: friendly titles, stats, filter/search hooks,
proper platform names, folded cover notes. Mocked, dummy data only.
Run: ~/workspace/video-app/venv/bin/python -m unittest tests.test_history_pro -v
"""
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
VIDEO = "product_ad_" + "e" * 32 + ".mp4"
STATE = (".post_history.json", ".social_accounts.json", ".admin_auth.json",
         ".scheduled_posts.json")


class HistoryProTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m
        cls.app = m
        cls.client = m.app.test_client()

    def setUp(self):
        for n in STATE:
            (ROOT / n).unlink(missing_ok=True)
        (ROOT / "output").mkdir(exist_ok=True)
        (ROOT / "output" / VIDEO).write_bytes(b"\x00" * 500)
        self.app._AD_VIDEO_JOBS.clear()
        page = self.client.get("/admin/login").get_data(as_text=True)
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        self.client.post("/admin/login", data={
            "csrf_token": csrf, "new_password": "DummyPass123456",
            "confirm_password": "DummyPass123456"})

    def tearDown(self):
        for n in STATE:
            (ROOT / n).unlink(missing_ok=True)
        (ROOT / "output" / VIDEO).unlink(missing_ok=True)

    def _page(self):
        return self.client.get("/admin/social/history").get_data(as_text=True)

    def test_empty_state(self):
        page = self._page()
        self.assertIn("এখনো কোনো পোস্টের হিস্ট্রি নেই", page)
        self.assertNotIn("মোট পোস্ট চেষ্টা", page)

    def test_friendly_title_stats_and_platform_names(self):
        self.app._post_history_record(
            VIDEO, "মিনি ব্যাগ সিলার মাত্র ৳৩৯৯\nদ্বিতীয় লাইন", [
                {"account_id": "facebook:1", "platform": "facebook",
                 "platform_key": "facebook", "label": "Goince", "ok": True,
                 "url": "https://facebook.com/reel/1", "remote_id": "1"},
                {"account_id": "telegram:2", "platform": "telegram",
                 "platform_key": "telegram", "label": "Goince", "ok": False,
                 "error": "boom"}])
        page = self._page()
        # Headline is the caption's first line, not the hash filename.
        self.assertIn("মিনি ব্যাগ সিলার মাত্র", page)
        self.assertNotIn(f'<p class="hist-title">{VIDEO}', page)
        # Proper platform names, status chip, stats, filter/search.
        self.assertIn(">Facebook<", page)
        self.assertIn(">Telegram<", page)
        self.assertIn("আংশিক ব্যর্থ", page)
        self.assertIn("মোট পোস্ট চেষ্টা", page)
        self.assertIn('data-hist-filter="failed"', page)
        self.assertIn('id="histSearch"', page)
        self.assertIn('data-status="partial"', page)
        # Retry still failed-only; cover notes folded.
        self.assertIn("আবার পাঠান (শুধু ব্যর্থ", page)
        self.assertIn("থাম্বনেইল বদলানো ও আরও তথ্য", page)
        self.assertIn("থাম্বনেইল বদলান (Goince)", page)

    def test_processing_error_is_bangla(self):
        rows = self.app._social_enrich_results([{
            "account_id": "instagram:3", "platform": "instagram",
            "platform_key": "instagram", "label": "goince", "ok": False,
            "state": "processing_unknown", "error": "processing"}])
        self.assertEqual(rows[0]["platform"], "Instagram")
        self.assertIn("প্রসেস হচ্ছে", rows[0]["error_bn"])


if __name__ == "__main__":
    unittest.main()
