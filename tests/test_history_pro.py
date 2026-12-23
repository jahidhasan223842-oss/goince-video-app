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


class HistoryAllTests(HistoryProTests):
    """HISTORY_ALL_V1: insights stats, filters, bulk, delete, CSV."""

    def _seed(self):
        import json as _json
        fb = self.app._post_history_record(
            VIDEO, "সিলার ক্যাপশন", [
                {"account_id": "facebook:1", "platform": "facebook",
                 "platform_key": "facebook", "label": "Goince", "ok": True,
                 "url": "https://facebook.com/reel/9", "remote_id": "9"}])
        tt = self.app._post_history_record(
            VIDEO, "চপার ক্যাপশন", [
                {"account_id": "tiktok:2", "platform": "tiktok",
                 "platform_key": "tiktok", "label": "@goince4", "ok": True,
                 "url": "", "note": "TikTok inbox-এ draft গেছে"}],
            fields={"tt_mode": "draft", "tt_title": "চপার"})
        cache = {"entries": {
            "facebook:1|https://facebook.com/reel/9": {
                "stats": {"views": 3214, "likes": 218, "comments": 34},
                "error": "", "created_at": fb["created_at"]}},
            "updated_at": fb["created_at"]}
        (ROOT / ".post_insights_cache.json").write_text(
            _json.dumps(cache), encoding="utf-8")
        self.addCleanup(lambda: (ROOT / ".post_insights_cache.json")
                        .unlink(missing_ok=True))
        return fb, tt

    def test_stats_best_attention_and_controls(self):
        self._seed()
        page = self._page()
        self.assertIn("মনোযোগ দরকার", page)
        self.assertIn("TikTok draft ফোনে পোস্ট বাকি", page)
        self.assertIn("সেরা পোস্ট", page)
        self.assertIn("৩২১৪", page)  # real cached views, Bangla digits
        self.assertIn("TikTok draft-এর views API-তে পাওয়া যায় না", page)
        for hook in ('id="histPlatform"', 'id="histDate"', 'id="histSort"',
                     'id="histViewCard"', 'export=csv', 'id="histBulkForm"',
                     "ক্যাপশন কপি", "আবার পোস্ট করুন", "হিস্ট্রি মুছুন",
                     "৭ দিনের views", "Platform অনুযায়ী মোট",
                     "সেরা ৩ পোস্ট", "সফল হার"):
            self.assertIn(hook, page)

    def test_delete_bulk_delete_and_csv(self):
        fb, tt = self._seed()
        csv_body = self.client.get(
            "/admin/social/history?export=csv").get_data(as_text=True)
        self.assertIn("3214", csv_body)
        self.assertIn("facebook", csv_body.lower())
        page = self._page()
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        self.client.post("/admin/social/history", data={
            "csrf_token": csrf, "action": "delete", "entry_id": tt["id"]})
        self.assertEqual([e["id"] for e in self.app._post_history()],
                         [fb["id"]])
        page = self._page()
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        self.client.post("/admin/social/history", data={
            "csrf_token": csrf, "action": "bulk_delete",
            "entry_ids": [fb["id"]]})
        self.assertEqual(self.app._post_history(), [])
