#!/usr/bin/env python3
"""Mocked tests for SOCIAL_SAAS_UI_V1 — Variant 3 SaaS Dashboard layout
(stat strip, equal card grid, meta rows, button hierarchy, connect
steps) rendered in the current Midnight Neon UI on /admin/social.
Stat numbers must come from real local records only (accounts, post
history, scheduled posts); no data = honest ০ + sub-line, no fake
sparkline. Dummy tokens only, no network.
Run from app root in a scratch copy:
  ~/workspace/video-app/venv/bin/python -m unittest tests.test_social_saas_ui -v
"""
import json
import os
import re
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
VIDEO_NAME = "product_ad_" + "e" * 32 + ".mp4"
STATE_FILES = (".social_accounts.json", ".scheduled_posts.json",
               ".post_history.json", ".caption_templates.json",
               ".live_keys.json", ".live_sessions.json")


class SocialSaasUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module
        cls.client = app_module.app.test_client()

    def setUp(self):
        for name in STATE_FILES:
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
        (ROOT / "output").mkdir(exist_ok=True)
        (ROOT / "output" / VIDEO_NAME).write_bytes(
            b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2000)

    def tearDown(self):
        for name in STATE_FILES + (".admin_auth.json",):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
        try:
            (ROOT / "output" / VIDEO_NAME).unlink()
        except OSError:
            pass

    def _login(self):
        page = self.client.get("/admin/login")
        csrf = re.search(r'name="csrf_token" value="([^\"]+)"',
                         page.get_data(as_text=True)).group(1)
        resp = self.client.post("/admin/login", data={
            "csrf_token": csrf, "new_password": "DummyPass123456",
            "confirm_password": "DummyPass123456"}, follow_redirects=False)
        if resp.status_code == 302:
            return
        page = self.client.get("/admin/login")
        csrf = re.search(r'name="csrf_token" value="([^\"]+)"',
                         page.get_data(as_text=True)).group(1)
        resp = self.client.post("/admin/login", data={
            "csrf_token": csrf, "password": "DummyPass123456"},
            follow_redirects=False)
        self.assertEqual(resp.status_code, 302)

    def _csrf(self):
        page = self.client.get("/admin/social")
        return re.search(r'name="csrf_token" value="([^\"]+)"',
                         page.get_data(as_text=True)).group(1)

    def _write(self, name, data):
        path = ROOT / name
        path.write_text(json.dumps(data, ensure_ascii=False),
                        encoding="utf-8")
        os.chmod(path, 0o600)

    def _seed_full(self):
        now = time.time()
        day = 86400
        accounts = [
            {"id": "facebook:111", "platform": "facebook",
             "label": "Goince", "remote_id": "111",
             "access_token": "PAGE-TOKEN-DUMMY-1111",
             "expires_at": now + 58 * day, "added_at": now,
             "last_test_at": now, "last_test_ok": True,
             "extra": {"auth_method": "token"}},
            {"id": "facebook:222", "platform": "facebook",
             "label": "Moner Abeg", "remote_id": "222",
             "access_token": "PAGE-TOKEN-DUMMY-2222",
             "expires_at": now + 3 * day, "added_at": now - 40 * day,
             "last_test_at": now - 12 * day, "last_test_ok": True,
             "extra": {"auth_method": "token"}},
            {"id": "instagram:333", "platform": "instagram",
             "label": "goince.shop", "remote_id": "333",
             "access_token": "IG-TOKEN-DUMMY-3333",
             "expires_at": now + 41 * day, "added_at": now - 40 * day,
             "last_test_at": now - day, "last_test_ok": True,
             "extra": {}},
            {"id": "telegram:@goince", "platform": "telegram",
             "label": "Telegram @goince", "remote_id": "@goince",
             "access_token": "123456:TG-TOKEN-DUMMY-4444",
             "expires_at": None, "added_at": now - 40 * day,
             "last_test_at": now, "last_test_ok": True,
             "extra": {"chat_id": "@goince"}},
        ]
        self._write(".social_accounts.json", {
            "clients": {"facebook": {"client_id": "FB-CLIENT-DUMMY",
                                     "client_secret": "FB-SECRET-DUMMY"}},
            "accounts": accounts})
        self._write(".post_history.json", {"posts": [
            {"id": "h1", "created_at": now, "video": VIDEO_NAME,
             "results": [
                 {"account_id": "facebook:111", "platform_key": "facebook",
                  "label": "Goince", "ok": True, "state": "sent"},
                 {"account_id": "instagram:333",
                  "platform_key": "instagram", "label": "goince.shop",
                  "ok": True, "state": "sent"},
                 {"account_id": "telegram:@goince",
                  "platform_key": "telegram", "label": "Telegram",
                  "ok": False, "state": "failed"}]},
            {"id": "h0", "created_at": now - 7 * day, "video": VIDEO_NAME,
             "results": [
                 {"account_id": "facebook:111", "platform_key": "facebook",
                  "label": "Goince", "ok": True, "state": "sent"}]},
        ]})
        self._write(".scheduled_posts.json", {"posts": [
            {"id": "s1", "status": "scheduled",
             "scheduled_at": now + day, "video": VIDEO_NAME},
            {"id": "s2", "status": "scheduled",
             "scheduled_at": now + 2 * day, "video": VIDEO_NAME},
            {"id": "s0", "status": "sent", "scheduled_at": now - day,
             "sent_at": now - day, "video": VIDEO_NAME},
        ]})
        return now

    # -- stats helper: real numbers only --------------------------------
    def test_dashboard_stats_real_numbers(self):
        now = self._seed_full()
        stats = self.app._social_dashboard_stats(
            self.app._social_public_accounts(),
            self.app._schedule_load()["posts"], self.app._post_history(),
            now=now)
        self.assertEqual(stats["connected"], 4)
        self.assertEqual(stats["connected_bn"], "৪")
        self.assertIn("এই মাসে ১টি", stats["connected_sub"])
        self.assertEqual(stats["platforms_active"], 3)
        self.assertEqual(stats["posts_week"], 2)      # failed not counted
        self.assertIn("আগের সপ্তাহের চেয়ে ১টি বেশি", stats["posts_sub"])
        self.assertEqual(stats["scheduled"], 2)
        self.assertIn("পরেরটা আগামীকাল", stats["scheduled_sub"])
        self.assertEqual(stats["warnings"], 1)
        self.assertIn("Moner Abeg", stats["warning_sub"])
        self.assertIn("টোকেন ৩ দিন", stats["warning_sub"])
        self.assertEqual(stats["last_post_text"]["facebook:111"], "আজ")
        self.assertTrue(stats["posts_spark"])
        self.assertTrue(stats["scheduled_spark"])

    def test_dashboard_stats_empty_is_honest(self):
        stats = self.app._social_dashboard_stats([], [], [])
        self.assertEqual(
            (stats["connected"], stats["posts_week"],
             stats["scheduled"], stats["warnings"]), (0, 0, 0, 0))
        self.assertIn("প্রথম অ্যাকাউন্ট", stats["connected_sub"])
        self.assertIn("হিস্ট্রি নেই", stats["posts_sub"])
        self.assertIn("অপেক্ষায় নেই", stats["scheduled_sub"])
        self.assertEqual(stats["connected_spark"], "")
        self.assertEqual(stats["posts_spark"], "")
        self.assertEqual(stats["scheduled_spark"], "")
        self.assertFalse(stats["has_history"])

    def test_public_accounts_expiry_days_no_token(self):
        self._seed_full()
        pub = {a["id"]: a for a in self.app._social_public_accounts()}
        self.assertEqual(pub["facebook:222"]["expires_days"], 3)
        self.assertNotIn("PAGE-TOKEN-DUMMY", json.dumps(pub))

    # -- page -------------------------------------------------------------
    def test_page_layout_stats_cards_meta(self):
        self._login()
        self._seed_full()
        html = self.client.get("/admin/social").get_data(as_text=True)
        # Quick actions incl. live; schedule count badge.
        for marker in ('href="/admin/social/post"',
                       'href="/admin/social/scheduled"',
                       'href="/admin/social/live"',
                       'href="/admin/social/history"', "লুপ লাইভ"):
            self.assertIn(marker, html)
        # Stat strip with real Bangla numbers.
        for marker in ("sp3-stats", "যুক্ত অ্যাকাউন্ট (৪টি):",
                       "এই সপ্তাহে পোস্ট", "শিডিউল অপেক্ষায়", "সতর্কতা",
                       "Moner Abeg · টোকেন ৩ দিন"):
            self.assertIn(marker, html)
        # Midnight Neon kept (existing admin theme vars), no light theme.
        self.assertIn("--bg:#070b1e", html)
        self.assertNotIn("#f8f9fc", html)
        # Account cards: pills, meta rows, button hierarchy.
        for marker in ("sp3-pill ok", "sp3-pill warn", "ঠিক আছে",
                       "শেষ টেস্ট:", "টোকেনের মেয়াদ", "৫৮ দিন বাকি",
                       "৩ দিন বাকি", "শেষ পোস্ট", "টেস্ট করুন",
                       "sp3-soft", "sp3-ghost", "avatar-badge",
                       'data-platform-logo="facebook"'):
            self.assertIn(marker, html)
        # Not-connected cards: steps, folded client, honest notes.
        for marker in ("এখনো যুক্ত হয়নি", "sp3-steps",
                       'id="client-tiktok"', 'id="client-youtube"',
                       "data-open-fold", "উন্নত অপশন",
                       "অনুমোদন না পেলে ভিডিও private"):
            self.assertIn(marker, html)
        # Instagram shares the saved Meta client -> Connect offered.
        self.assertIn('href="/admin/social/connect/instagram"', html)
        # Manual platforms + download; token values never rendered.
        for marker in ("ম্যানুয়াল প্ল্যাটফর্ম", "WhatsApp", "Likee",
                       "SnackVideo", "IMO", "ভিডিও ডাউনলোড করুন",
                       'id="manualVideoSelect"'):
            self.assertIn(marker, html)
        for secret in ("PAGE-TOKEN-DUMMY", "IG-TOKEN-DUMMY",
                       "FB-SECRET-DUMMY", "TG-TOKEN-DUMMY"):
            self.assertNotIn(secret, html)
        # Every connect form field preserved.
        for field in ('name="fb_token"', 'name="client_id"',
                      'name="client_secret"', 'name="bot_token"',
                      'name="chat_id"', 'value="test_account"',
                      'value="remove_account"', 'value="remove_client"',
                      'value="save_client"', 'value="save_telegram"',
                      'value="paste_facebook_token"'):
            self.assertIn(field, html)
        # Token path before advanced options; remove note once.
        self.assertLess(html.index("Token দিয়ে যুক্ত করুন"),
                        html.index("উন্নত অপশন"))
        self.assertEqual(html.count("“মুছুন” চাপলে"), 1)

    def test_page_empty_state(self):
        self._login()
        html = self.client.get("/admin/social").get_data(as_text=True)
        self.assertIn("যুক্ত অ্যাকাউন্ট (০টি):", html)
        self.assertIn("এখনো পোস্ট হিস্ট্রি নেই", html)
        self.assertNotIn('<svg class="sp3-spark"', html)  # no fake line
        self.assertIn("অ্যাকাউন্ট যুক্ত করুন", html)
        self.assertIn("Token দিয়ে যুক্ত করুন", html)
        self.assertNotIn("অথবা Token দিয়ে যুক্ত করুন", html)

    def test_remove_message_shown_once_with_readd(self):
        self._login()
        self._seed_full()
        resp = self.client.post("/admin/social", data={
            "csrf_token": self._csrf(), "action": "remove_account",
            "account_id": "facebook:222"})
        html = resp.get_data(as_text=True)
        self.assertEqual(html.count("মুছে ফেলা হয়েছে"), 1)
        self.assertIn('href="#fb-token-paste"', html)
        self.assertIn("আবার যুক্ত করুন", html)


if __name__ == "__main__":
    unittest.main()
