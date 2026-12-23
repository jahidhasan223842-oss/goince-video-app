#!/usr/bin/env python3
"""Mocked tests for SOCIAL_LOGOS_V1 (no network, dummy tokens only):
real inline-SVG platform logos on every social page, account avatar
with platform-logo badge, same-name chip disambiguation, profile
picture fetch at Test for Instagram/TikTok/YouTube/Telegram (failure
never breaks Test/connect), Bangla dates/relative time, friendly
Bangla failure reasons.
Run from app root in a scratch copy:
  ~/workspace/video-app/venv/bin/python -m unittest tests.test_social_logos -v
"""
import json
import os
import re
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
JOB_ID = "e" * 32
VIDEO_NAME = "product_ad_" + JOB_ID + ".mp4"
STATE_FILES = (".social_accounts.json", ".scheduled_posts.json",
               ".post_history.json", ".live_keys.json",
               ".live_sessions.json", ".caption_templates.json")


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, content=b""):
        self.status_code = status_code
        self._json = json_data or {}
        self.headers = {"Content-Type": "image/jpeg"}
        self.text = json.dumps(self._json, ensure_ascii=False)
        self.content = content

    def json(self):
        return self._json


def acct(platform, label="Goince", **over):
    base = {"id": platform + ":1", "platform": platform, "label": label,
            "remote_id": "1", "access_token": "DUMMY-TOKEN-1234",
            "expires_at": None, "extra": {}}
    base.update(over)
    return base


class SocialLogosTests(unittest.TestCase):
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
        self.app._AD_VIDEO_JOBS.clear()
        self.app._AD_VIDEO_JOBS[JOB_ID] = {
            "status": "done", "progress": 100, "stage": "done", "error": "",
            "created_at": time.time(), "updated_at": time.time(),
            "want_video": True, "video": VIDEO_NAME,
            "product": {"title": "Mini Bag Sealer"},
            "scenes": [("HOOK", "দারুণ"), ("CTA", "অর্ডার করুন")]}
        self.app._live_reset_state()

    def tearDown(self):
        self.app._AD_VIDEO_JOBS.clear()
        self.app._live_reset_state()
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
        csrf = re.search(r'name="csrf_token" value="([^"]+)"',
                         page.get_data(as_text=True)).group(1)
        resp = self.client.post("/admin/login", data={
            "csrf_token": csrf, "new_password": "DummyPass123456",
            "confirm_password": "DummyPass123456"}, follow_redirects=False)
        if resp.status_code == 302:
            return
        page = self.client.get("/admin/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"',
                         page.get_data(as_text=True)).group(1)
        resp = self.client.post("/admin/login", data={
            "csrf_token": csrf, "password": "DummyPass123456"},
            follow_redirects=False)
        self.assertEqual(resp.status_code, 302)

    def _seed(self, accounts):
        path = ROOT / ".social_accounts.json"
        path.write_text(json.dumps({"clients": {}, "accounts": accounts},
                                   ensure_ascii=False), encoding="utf-8")
        os.chmod(path, 0o600)

    def _all(self):
        return [acct("facebook"), acct("instagram"), acct("tiktok"),
                acct("youtube"), acct("telegram", label="Telegram @goince")]

    # -- logos everywhere ---------------------------------------------
    def test_logos_on_every_social_page(self):
        self._login()
        self._seed(self._all())
        self.app._post_history_record(
            VIDEO_NAME, "ক্যাপশন",
            [{"account_id": "facebook:1", "platform": "Facebook Page",
              "platform_key": "facebook", "label": "Goince", "ok": True,
              "url": "https://example.com/p", "note": None, "error": None},
             {"account_id": "tiktok:1", "platform": "TikTok",
              "platform_key": "tiktok", "label": "Goince", "ok": False,
              "url": None, "note": None,
              "error": "Invalid OAuth access token. (code 190)"}])
        now = time.time()
        self.app._schedule_create(
            VIDEO_NAME, ["facebook:1", "instagram:1"], "ক্যাপশন",
            self.app._social_prefill_fields("ক্যাপশন", "Mini Bag Sealer"),
            "frame", 0, "", now + 4 * 3600 + 59 * 60,
            account_labels={"facebook:1": "Goince",
                            "instagram:1": "Goince"})
        self.app._live_record_session({
            "id": "s1", "video": VIDEO_NAME, "destination": "facebook",
            "destination_label": "Facebook Page", "started_at": now,
            "started_at_text": self.app._schedule_dhaka_text(now),
            "status": "stopped", "end_note": "আপনি বন্ধ করেছেন।",
            "error": ""})
        pages = {}
        for path in ("/admin/social", "/admin/social/post",
                     "/admin/social/history", "/admin/social/scheduled",
                     "/admin/social/live"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, path)
            pages[path] = resp.get_data(as_text=True)
            # No old text glyphs / abbreviations anywhere.
            for glyph in ("◎", "♪", "✈", ">YT<", ">IG<", ">TT<",
                          ">FB<", ">TG<", "⚠️", "💡"):
                self.assertNotIn(glyph, pages[path], path + " " + glyph)
        for key in ("facebook", "instagram", "tiktok", "youtube",
                    "telegram"):
            self.assertIn('data-platform-logo="%s"' % key,
                          pages["/admin/social"], key)
            self.assertIn('data-platform-logo="%s"' % key,
                          pages["/admin/social/post"], key)
        for key in ("whatsapp", "likee", "snackvideo", "imo"):
            self.assertIn('data-platform-logo="%s"' % key,
                          pages["/admin/social"], key)
        for key in ("facebook", "youtube", "tiktok", "instagram",
                    "custom"):
            self.assertIn('data-platform-logo="%s"' % key,
                          pages["/admin/social/live"], key)
        self.assertIn('data-platform-logo="facebook"',
                      pages["/admin/social/history"])
        self.assertIn('data-platform-logo="instagram"',
                      pages["/admin/social/scheduled"])
        # Preview tabs: logo + full name; phone shows real account.
        post = pages["/admin/social/post"]
        self.assertIn("YouTube</button>", post)
        self.assertIn('id="pv-yt-channel"', post)
        self.assertIn("Mini Bag Sealer", pages["/admin/social/history"])
        self.assertIn("Mini Bag Sealer", pages["/admin/social/scheduled"])
        # History: Bangla failure reason + raw error expandable.
        hist = pages["/admin/social/history"]
        self.assertIn("মেয়াদ শেষ", hist)
        self.assertIn("Invalid OAuth access token.", hist)
        self.assertIn("আসল error দেখুন", hist)
        self.assertIn("badge on", hist)
        self.assertIn("badge bad", hist)
        # Scheduled relative time in Bangla numerals.
        self.assertIn("আর ৪ ঘণ্টা", pages["/admin/social/scheduled"])

    def test_same_name_chips_disambiguated(self):
        self._login()
        self._seed([acct("facebook", label="Goince"),
                    acct("instagram", label="Goince")])
        html = self.client.get("/admin/social").get_data(as_text=True)
        self.assertIn('data-account-chip="facebook"', html)
        self.assertIn('data-account-chip="instagram"', html)
        self.assertIn('plat-chip-name">Facebook<', html)
        self.assertIn('plat-chip-name">Instagram<', html)
        # Avatar carries the platform-logo badge.
        self.assertIn("avatar-badge", html)

    def test_platform_identity_chip_history_and_results(self):
        """PLATFORM_IDENTITY_V1: where a post went is unmistakable —
        big logo + full platform name + account in a brand-colour
        chip on History (meta row + result rows) and Scheduled."""
        self._login()
        self._seed(self._all())
        self.app._post_history_record(
            VIDEO_NAME, "ক্যাপশন",
            [{"account_id": "facebook:1", "platform": "Facebook Page",
              "platform_key": "facebook", "label": "Goince", "ok": True,
              "url": "https://example.com/p", "note": None, "error": None},
             {"account_id": "tiktok:1", "platform": "TikTok",
              "platform_key": "tiktok", "label": "Goince", "ok": False,
              "url": None, "note": None, "error": "boom"}])
        hist = self.client.get("/admin/social/history").get_data(as_text=True)
        self.assertIn("কোথায় পোস্ট হয়েছে:", hist)
        for key, name in (("facebook", "Facebook"), ("tiktok", "TikTok")):
            self.assertIn('data-platform-chip="%s"' % key, hist)
            self.assertIn('plat-chip-name">%s<' % name, hist)
            self.assertIn("plat-row-%s" % key, hist)
        self.assertIn('plat-chip-acct">Goince<', hist)
        # Brand colour carried on the chip.
        self.assertIn("--brand:#1877F2", hist)
        self.assertIn("--brand:#FE2C55", hist)
        sched = self.client.get(
            "/admin/social/scheduled").get_data(as_text=True)
        self.assertIn('data-platform-chip="facebook"', sched)
        self.assertIn('plat-chip-name">Facebook<', sched)

    def test_connected_form_folded_quiet_reconnect(self):
        self._login()
        self._seed([acct("facebook")])
        html = self.client.get("/admin/social").get_data(as_text=True)
        self.assertIn("sp-connect-fold", html)
        self.assertIn("আবার যুক্ত করুন", html)
        self.assertNotIn("অথবা Token দিয়ে যুক্ত করুন", html)
        # Remove-note paragraph appears once, not per platform.
        self._seed(self._all())
        html = self.client.get("/admin/social").get_data(as_text=True)
        self.assertEqual(html.count("“মুছুন” চাপলে"), 1)

    # -- avatar fetch at Test ------------------------------------------
    def _test_account(self, account, get=None, post=None):
        self._seed([account])
        data = self.app._social_load()
        stored = data["accounts"][0]
        with mock.patch.object(self.app.requests, "get",
                               side_effect=get), \
                mock.patch.object(self.app.requests, "post",
                                  side_effect=post):
            ok, _msg = self.app._social_test_account(stored, data)
        fresh = self.app._social_load()["accounts"][0]
        return ok, (fresh.get("extra") or {}).get("picture_url", "")

    def test_instagram_picture_on_test(self):
        def fake_get(url, **kw):
            return FakeResponse(200, {
                "id": "1", "username": "goince",
                "profile_picture_url": "https://example.com/ig.jpg"})
        ok, pic = self._test_account(acct("instagram"), get=fake_get)
        self.assertTrue(ok)
        self.assertEqual(pic, "https://example.com/ig.jpg")

    def test_tiktok_picture_on_test_and_failure_fallback(self):
        def fake_get(url, **kw):  # SOCIAL_TEST_FIX_V1: user/info is GET
            return FakeResponse(200, {"data": {"user": {
                "display_name": "Goince",
                "avatar_url": "https://example.com/tt.jpg"}}})
        ok, pic = self._test_account(acct("tiktok"), get=fake_get)
        self.assertTrue(ok)
        self.assertEqual(pic, "https://example.com/tt.jpg")
        # No avatar in the payload: Test still passes, no picture.
        def fake_get2(url, **kw):
            return FakeResponse(200, {"data": {"user": {
                "display_name": "Goince"}}})
        ok, pic = self._test_account(acct("tiktok"), get=fake_get2)
        self.assertTrue(ok)
        self.assertEqual(pic, "")

    def test_youtube_picture_on_test(self):
        def fake_get(url, **kw):
            return FakeResponse(200, {"items": [{"snippet": {
                "title": "Goince",
                "thumbnails": {"medium": {
                    "url": "https://example.com/yt.jpg"}}}}]})
        ok, pic = self._test_account(acct("youtube"), get=fake_get)
        self.assertTrue(ok)
        self.assertEqual(pic, "https://example.com/yt.jpg")

    def test_telegram_picture_route_never_leaks_token(self):
        def fake_get(url, **kw):
            if url.endswith("/getMe"):
                return FakeResponse(200, {"result": {"username": "bot"}})
            if url.endswith("/getChat"):
                return FakeResponse(200, {"result": {"photo": {
                    "big_file_id": "FILE1"}}})
            raise AssertionError(url)
        ok, pic = self._test_account(
            acct("telegram", label="Telegram @goince",
                 access_token="123456:SECRET-BOT-TOKEN-DUMMY",
                 remote_id="@goince"), get=fake_get)
        self.assertTrue(ok)
        self.assertEqual(pic, "/admin/social/avatar/telegram:1")
        self.assertNotIn("SECRET-BOT-TOKEN", pic)
        # The proxy route streams the photo without the token in HTML.
        self._login()
        def fake_get2(url, **kw):
            if url.endswith("/getChat"):
                return FakeResponse(200, {"result": {"photo": {
                    "big_file_id": "FILE1"}}})
            if url.endswith("/getFile"):
                return FakeResponse(200, {"result": {
                    "file_path": "photos/file_1.jpg"}})
            return FakeResponse(200, {}, content=b"\xff\xd8jpeg")
        with mock.patch.object(self.app.requests, "get",
                               side_effect=fake_get2):
            resp = self.client.get("/admin/social/avatar/telegram:1")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_data(), b"\xff\xd8jpeg")

    def test_picture_fetch_failure_never_breaks_test(self):
        def boom(url, **kw):
            raise ConnectionError("down")
        # Instagram node fetch itself fails -> Test reports failure,
        # no crash, no picture stored.
        ok, pic = self._test_account(acct("instagram"), get=boom)
        self.assertFalse(ok)
        self.assertEqual(pic, "")

    # -- Bangla dates / relative / friendly errors ---------------------
    def test_bangla_dates_and_relative(self):
        self.assertEqual(self.app._bn_datetime_display("2026-12-19 21:05"),
                         "১৯ ডিসেম্বর ২০২৬, রাত ৯:০৫")
        now = 1_800_000_000.0
        self.assertEqual(
            self.app._schedule_relative_text(now + 4 * 3600 + 59 * 60, now),
            "আর ৪ ঘণ্টা ৫৯ মিনিট পরে")
        label = self.app._schedule_day_label(now + 5 * 86400, now)
        self.assertNotRegex(label, r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

    def test_friendly_error_bangla(self):
        # FB_TOKEN_GUARD_V1: code 190 gets the exact Bangla steps.
        self.assertIn("নতুন token বসান", self.app._social_friendly_error(
            "Invalid OAuth access token. (code 190)"))
        self.assertIn("অনুমতি", self.app._social_friendly_error(
            "permission denied"))
        self.assertEqual(self.app._social_friendly_error(""), "")


if __name__ == "__main__":
    unittest.main()
