#!/usr/bin/env python3
"""Mocked tests for SOCIAL_PRO_V1 — social + loop-live professional fix
(no network, dummy tokens only): caption templates CRUD, post history
record/retry, duplicate-post warning + override, weekly bulk schedule,
scheduled caption edit + relative/day labels, token-health timestamp,
connect/post/scheduled/live page UI, live auto-reconnect + status JSON.
Run from app root in a scratch copy:
  ~/workspace/video-app/venv/bin/python -m unittest tests.test_social_pro -v
"""
import json
import os
import re
import shutil
import sys
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
JOB_ID = "c" * 32
VIDEO_NAME = "product_ad_" + JOB_ID + ".mp4"
VIDEO2 = "product_ad_" + "d" * 32 + ".mp4"
DHAKA = ZoneInfo("Asia/Dhaka")
STATE_FILES = (".api_quotas.json", ".api_usage.json", ".social_accounts.json",
               ".scheduled_posts.json", ".caption_templates.json",
               ".post_history.json", ".live_keys.json", ".live_sessions.json")


class FakeResponse:
    def __init__(self, status_code=200, json_data=None):
        self.status_code = status_code
        self._json = json_data or {}
        self.headers = {}
        self.text = json.dumps(self._json, ensure_ascii=False)

    def json(self):
        return self._json



def _fb_ready_get(url, params=None, **kw):
    """FB_PUBLISH_VERIFY_V1: default Graph status read for mocked
    Facebook uploads — ready + published + real permalink, and a
    preferred thumbnail. Tests that patch requests.get themselves
    override this for their own flow."""
    if str(url).endswith("/thumbnails"):
        return FakeResponse(200, {"data": [{"is_preferred": True}]})
    vid = str(url).rstrip("/").rsplit("/", 1)[-1]
    return FakeResponse(200, {"status": {"video_status": "ready"},
                              "published": True,
                              "permalink_url": "/" + vid})


class SocialProTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module
        cls.client = app_module.app.test_client()

    def setUp(self):
        self._fb_get_patcher = mock.patch.object(
            self.app.requests, "get", side_effect=_fb_ready_get)
        self._fb_get_patcher.start()
        for name in STATE_FILES:
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
        shutil.rmtree(ROOT / ".scheduled_thumbs", ignore_errors=True)
        (ROOT / "output").mkdir(exist_ok=True)
        for name in (VIDEO_NAME, VIDEO2):
            (ROOT / "output" / name).write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2000)
        self.app._AD_VIDEO_JOBS.clear()
        self.app._AD_VIDEO_JOBS[JOB_ID] = {
            "status": "done", "progress": 100, "stage": "done", "error": "",
            "created_at": time.time(), "updated_at": time.time(),
            "want_video": True, "video": VIDEO_NAME,
            "product": {"title": "Test Product"},
            "scenes": [("HOOK", "দারুণ"), ("PRODUCT", "ভালো"), ("DETAILS", "বিস্তারিত"),
                       ("PRICE", "দাম"), ("CTA", "অর্ডার করুন")]}
        self.app._live_reset_state()

    def tearDown(self):
        self._fb_get_patcher.stop()
        self.app._AD_VIDEO_JOBS.clear()
        self.app._live_reset_state()
        for name in STATE_FILES + (".env", ".api_keys.json", ".admin_auth.json",
                                   ".admin_settings.json"):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
        shutil.rmtree(ROOT / ".scheduled_thumbs", ignore_errors=True)
        for name in (VIDEO_NAME, VIDEO2):
            try:
                (ROOT / "output" / name).unlink()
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

    def _csrf(self, path="/admin/social/post"):
        page = self.client.get(path)
        return re.search(r'name="csrf_token" value="([^"]+)"',
                         page.get_data(as_text=True)).group(1)

    def _seed(self, accounts):
        path = ROOT / ".social_accounts.json"
        path.write_text(json.dumps({"clients": {}, "accounts": accounts},
                                   ensure_ascii=False), encoding="utf-8")
        os.chmod(path, 0o600)

    def _fb(self, **over):
        acct = {"id": "facebook:111", "platform": "facebook", "label": "Goince",
                "remote_id": "111", "access_token": "PAGE-TOKEN-DUMMY-1111",
                "expires_at": None, "extra": {}}
        acct.update(over)
        return acct

    # -- caption templates -------------------------------------------------
    def test_template_crud_and_text(self):
        tpl, err = self.app._caption_template_save(
            "COD", "ক্যাশ অন ডেলিভারি", "#goince #cod")
        self.assertIsNone(err)
        self.assertEqual(self.app._caption_template_text(tpl),
                         "ক্যাশ অন ডেলিভারি\n\n#goince #cod")
        tpl2, err = self.app._caption_template_save(
            "COD ২", "নতুন লেখা", "", tpl["id"])
        self.assertIsNone(err)
        self.assertEqual(len(self.app._caption_templates()), 1)
        self.assertEqual(self.app._caption_templates()[0]["name"], "COD ২")
        ok, _ = self.app._caption_template_delete(tpl["id"])
        self.assertTrue(ok)
        self.assertEqual(self.app._caption_templates(), [])
        _tpl, err = self.app._caption_template_save("", "x", "")
        self.assertIn("নাম", err)
        self.assertEqual(oct(os.stat(ROOT / ".caption_templates.json").st_mode & 0o777), "0o600")

    def test_template_route_fetch(self):
        self._login()
        csrf = self._csrf()
        resp = self.client.post("/admin/social/templates", data={
            "csrf_token": csrf, "action": "save", "name": "অফার",
            "body": "অর্ডার করুন", "hashtags": "#goince"},
            headers={"X-Requested-With": "fetch"})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["templates"]), 1)
        page = self.client.get("/admin/social/post").get_data(as_text=True)
        self.assertIn("টেমপ্লেট বসান", page)
        self.assertIn("অফার", page)

    # -- post history + duplicate ------------------------------------------
    def test_history_record_sanitised_and_duplicate(self):
        entry = self.app._post_history_record(VIDEO_NAME, "ক্যাপশন", [{
            "account_id": "facebook:111", "platform": "Facebook Page",
            "platform_key": "facebook", "label": "Goince", "ok": True,
            "url": "https://facebook.com/1", "error": None}])
        self.assertEqual(entry["ok_count"], 1)
        dups = self.app._social_duplicate_posts(VIDEO_NAME, ["facebook:111"])
        self.assertEqual(len(dups), 1)
        self.assertEqual(dups[0]["label"], "Goince")
        self.assertEqual(self.app._social_duplicate_posts(VIDEO_NAME, ["facebook:999"]), [])
        raw = (ROOT / ".post_history.json").read_text(encoding="utf-8")
        self.assertNotIn("PAGE-TOKEN", raw)

    def test_post_now_records_history_and_duplicate_warns(self):
        self._login()
        self._seed([self._fb()])
        calls = []

        def fake_post(url, data=None, files=None, **kw):
            calls.append(url)
            return FakeResponse(200, {"id": "FBVID9"})

        csrf = self._csrf()
        with mock.patch.object(self.app.requests, "post", fake_post):
            resp = self.client.post("/admin/social/post", data={
                "csrf_token": csrf, "video": VIDEO_NAME, "caption": "হ্যালো",
                "accounts": ["facebook:111"], "post_mode": "now"})
        self.assertIn("1/1টি প্ল্যাটফর্মে পোস্ট", resp.get_data(as_text=True))
        self.assertEqual(len(self.app._post_history()), 1)
        # Second attempt: warned, NOT posted again.
        csrf = self._csrf()
        with mock.patch.object(self.app.requests, "post", fake_post):
            resp = self.client.post("/admin/social/post", data={
                "csrf_token": csrf, "video": VIDEO_NAME, "caption": "হ্যালো",
                "accounts": ["facebook:111"], "post_mode": "now"})
        html = resp.get_data(as_text=True)
        self.assertIn("ডুপ্লিকেট পোস্টের সতর্কতা", html)
        self.assertIn("তবুও পোস্ট করুন", html)
        self.assertEqual(len(calls), 1)
        # Override posts again.
        csrf = self._csrf()
        with mock.patch.object(self.app.requests, "post", fake_post):
            resp = self.client.post("/admin/social/post", data={
                "csrf_token": csrf, "video": VIDEO_NAME, "caption": "হ্যালো",
                "accounts": ["facebook:111"], "post_mode": "now",
                "confirm_duplicate": "1"})
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(self.app._post_history()), 2)

    def test_history_page_and_retry_failed_only(self):
        self._login()
        self._seed([self._fb()])
        entry = self.app._post_history_record(VIDEO_NAME, "ক্যাপশন", [{
            "account_id": "facebook:111", "platform": "Facebook Page",
            "platform_key": "facebook", "label": "Goince", "ok": False,
            "url": None, "error": "boom"}],
            fields=self.app._social_prefill_fields("ক্যাপশন", "Test"))
        page = self.client.get("/admin/social/history").get_data(as_text=True)
        self.assertIn("পোস্ট হিস্ট্রি", page)
        self.assertIn("boom", page)
        self.assertIn("আবার পাঠান", page)

        def fake_post(url, data=None, files=None, **kw):
            return FakeResponse(200, {"id": "FBVID10"})

        with mock.patch.object(self.app.requests, "post", fake_post):
            ok, _msg = self.app._post_history_retry(entry["id"])
            self.assertTrue(ok)
            deadline = time.time() + 5
            while time.time() < deadline:
                posts = self.app._schedule_load()["posts"]
                if posts and posts[-1]["status"] in ("sent", "failed"):
                    break
                time.sleep(0.05)
        self.assertEqual(self.app._schedule_load()["posts"][-1]["status"], "sent")
        # RETRY_MERGE_V1: no second entry — the SAME entry that showed
        # failed now shows posted.
        hist = self.app._post_history()
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["id"], entry["id"])
        self.assertEqual(hist[0]["ok_count"], 1)
        self.assertEqual(hist[0]["fail_count"], 0)
        self.assertEqual(hist[0]["results"][0]["state"], "sent")

    def test_result_card_retry_failed_only(self):
        # RESULT_RETRY_V1: retry button on the post result card itself.
        self._login()
        tg = {"id": "telegram:999", "platform": "telegram", "label": "Goince TG",
              "remote_id": "999", "access_token": "BOT-DUMMY", "expires_at": None,
              "extra": {}}
        self._seed([self._fb(), tg])
        sent = []
        def fake_publish(acct, video_path, caption, data, meta):
            sent.append(acct["id"])
            if acct["platform"] == "telegram":
                return False, None, "boom", None, "failed"
            return True, "https://facebook.com/1", None, None, "sent"
        csrf = self._csrf()
        with mock.patch.object(self.app, "_social_publish_one", fake_publish):
            resp = self.client.post("/admin/social/post", data={
                "csrf_token": csrf, "video": VIDEO_NAME, "caption": "হ্যালো",
                "accounts": ["facebook:111", "telegram:999"], "post_mode": "now"})
        html = resp.get_data(as_text=True)
        self.assertIn("আবার পাঠান (শুধু ব্যর্থ", html)
        self.assertIn("Goince TG", html)
        self.assertIn('name="return_to" value="post"', html)
        entry_id = re.search(r'name="entry_id" value="([^"]+)"', html).group(1)
        # Retry from result card: only telegram resent, back to post page.
        sent.clear()
        def fake_publish2(acct, video_path, caption, data, meta):
            sent.append(acct["id"])
            return True, "https://t.me/1", None, None, "sent"
        csrf = self._csrf()
        with mock.patch.object(self.app, "_social_publish_one", fake_publish2):
            resp = self.client.post("/admin/social/history", data={
                "csrf_token": csrf, "action": "retry", "entry_id": entry_id,
                "return_to": "post"}, follow_redirects=True)
            deadline = time.time() + 5
            while time.time() < deadline and not sent:
                time.sleep(0.05)
        self.assertEqual(sent, ["telegram:999"])
        self.assertIn("শুধু ব্যর্থ অ্যাকাউন্টে আবার পাঠানো শুরু হয়েছে",
                      resp.get_data(as_text=True))
        # RETRY_MERGE_V1: result card entry updated in place — still
        # ONE entry, telegram failed -> sent, facebook untouched.
        deadline = time.time() + 5
        while time.time() < deadline:
            hist = self.app._post_history()
            if hist and hist[0]["fail_count"] == 0:
                break
            time.sleep(0.05)
        hist = self.app._post_history()
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["id"], entry_id)
        self.assertEqual(hist[0]["ok_count"], 2)
        by_id = {r["account_id"]: r for r in hist[0]["results"]}
        self.assertEqual(by_id["telegram:999"]["state"], "sent")
        self.assertEqual(by_id["telegram:999"]["url"], "https://t.me/1")
        self.assertEqual(by_id["facebook:111"]["url"], "https://facebook.com/1")
        # The same card on the post page now shows both posted.
        page = self.client.get(
            "/admin/social/post?retry_entry=" + entry_id).get_data(as_text=True)
        self.assertNotIn("আবার পাঠান (শুধু ব্যর্থ", page)

    def test_retry_merge_scheduled_and_refail_stays_one_entry(self):
        # RETRY_MERGE_V1: scheduled send -> entry; retry of the same
        # scheduled post merges into it; failing again still one entry.
        self._login()
        tg = {"id": "telegram:999", "platform": "telegram", "label": "Goince TG",
              "remote_id": "999", "access_token": "BOT-DUMMY", "expires_at": None,
              "extra": {}}
        self._seed([self._fb(), tg])
        fields = self.app._social_prefill_fields("ক্যাপশন", "Test")
        post = self.app._schedule_create(
            VIDEO_NAME, ["facebook:111", "telegram:999"], "ক্যাপশন", fields,
            "frame", 0, "", time.time(),
            account_labels={"facebook:111": "Goince", "telegram:999": "Goince TG"})
        def fail_tg(acct, video_path, caption, data, meta):
            if acct["platform"] == "telegram":
                return False, None, "boom", None, "failed"
            return True, "https://facebook.com/1", None, None, "sent"
        with mock.patch.object(self.app, "_social_publish_one", fail_tg):
            ok, _ = self.app._schedule_send_now(post["id"])
            self.assertTrue(ok)
            deadline = time.time() + 5
            while time.time() < deadline:
                if self.app._schedule_load()["posts"][-1]["status"] == "partial":
                    break
                time.sleep(0.05)
        hist = self.app._post_history()
        self.assertEqual(len(hist), 1)
        self.assertEqual((hist[0]["ok_count"], hist[0]["fail_count"]), (1, 1))
        entry_id = hist[0]["id"]
        # Retry fails again: still one entry, error refreshed.
        with mock.patch.object(self.app, "_social_publish_one", fail_tg):
            ok, _ = self.app._schedule_send_now(post["id"])
            self.assertTrue(ok)
            deadline = time.time() + 5
            while time.time() < deadline:
                e = self.app._post_history()[0]
                if e.get("attempts", 1) >= 2:
                    break
                time.sleep(0.05)
        hist = self.app._post_history()
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["id"], entry_id)
        self.assertEqual((hist[0]["ok_count"], hist[0]["fail_count"]), (1, 1))
        # Retry succeeds: same entry, failed -> posted, no new entry.
        def ok_all(acct, video_path, caption, data, meta):
            return True, "https://t.me/2", None, None, "sent"
        with mock.patch.object(self.app, "_social_publish_one", ok_all):
            ok, _ = self.app._schedule_send_now(post["id"])
            self.assertTrue(ok)
            deadline = time.time() + 5
            while time.time() < deadline:
                if self.app._post_history()[0]["fail_count"] == 0:
                    break
                time.sleep(0.05)
        hist = self.app._post_history()
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["id"], entry_id)
        self.assertEqual(hist[0]["ok_count"], 2)
        self.assertEqual(hist[0]["error"], "")

    # -- bulk schedule -------------------------------------------------------
    def test_bulk_schedule_creates_daily_posts_with_template(self):
        self._seed([self._fb()])
        tpl, _ = self.app._caption_template_save("COD", "ক্যাশ অন ডেলিভারি", "#goince")
        start = (datetime.now(DHAKA) + timedelta(days=2)).strftime("%Y-%m-%d")
        created, err = self.app._schedule_bulk_create(
            [VIDEO_NAME, VIDEO2], ["facebook:111"], "", tpl["id"], start, "21:00")
        self.assertIsNone(err)
        self.assertEqual(len(created), 2)
        self.assertTrue(created[0]["scheduled_at_text"].endswith("21:00"))
        gap = created[1]["scheduled_at"] - created[0]["scheduled_at"]
        self.assertAlmostEqual(gap, 86400, places=0)
        self.assertIn("ক্যাশ অন ডেলিভারি", created[0]["caption"])
        self.assertIn("#goince", created[0]["caption"])

    def test_bulk_schedule_validation(self):
        self._seed([self._fb()])
        start = (datetime.now(DHAKA) + timedelta(days=2)).strftime("%Y-%m-%d")
        _c, err = self.app._schedule_bulk_create(
            [VIDEO_NAME] * 8, ["facebook:111"], "", "", start, "21:00")
        self.assertIn("৭টি", err)
        _c, err = self.app._schedule_bulk_create(
            [VIDEO_NAME], [], "", "", start, "21:00")
        self.assertIn("অ্যাকাউন্ট", err)
        _c, err = self.app._schedule_bulk_create(
            [VIDEO_NAME], ["facebook:111"], "", "", "2020-01-01", "21:00")
        self.assertIn("অতীতে", err)

    def test_scheduled_edit_caption_syncs_unchanged_fields(self):
        self._seed([self._fb()])
        fields = self.app._social_prefill_fields("পুরনো", "Test")
        fields["ig_caption"] = "আলাদা লেখা"
        post = self.app._schedule_create(
            VIDEO_NAME, ["facebook:111"], "পুরনো", fields, "frame", 0, "",
            time.time() + 3600, account_labels={"facebook:111": "Goince"})
        ok, _ = self.app._schedule_edit_caption(post["id"], "নতুন ক্যাপশন")
        self.assertTrue(ok)
        stored = self.app._schedule_load()["posts"][-1]
        self.assertEqual(stored["caption"], "নতুন ক্যাপশন")
        self.assertEqual(stored["fields"]["fb_description"], "নতুন ক্যাপশন")
        self.assertEqual(stored["fields"]["ig_caption"], "আলাদা লেখা")

    def test_relative_and_day_labels(self):
        now = time.time()
        self.assertIn("ঘণ্টা", self.app._schedule_relative_text(now + 7200, now))
        self.assertIn("দিন", self.app._schedule_relative_text(now + 3 * 86400, now))
        self.assertEqual(self.app._schedule_day_label(now + 3600, now)
                         if datetime.fromtimestamp(now + 3600, DHAKA).date()
                         == datetime.fromtimestamp(now, DHAKA).date() else "আগামীকাল",
                         self.app._schedule_day_label(now + 3600, now))

    # -- token health ---------------------------------------------------------
    def test_test_account_stamps_health(self):
        self._seed([self._fb()])

        def fake_get(url, params=None, headers=None, timeout=None):
            return FakeResponse(200, {"id": "111", "name": "Goince"})

        with mock.patch.object(self.app.requests, "get", fake_get), \
                mock.patch.object(self.app, "_social_fb_page_picture", return_value=""):
            ok, _msg = self.app._social_test_account(
                self._fb(), self.app._social_load())
        self.assertTrue(ok)
        stored = self.app._social_accounts()[0]
        self.assertTrue(stored["last_test_at"])
        self.assertTrue(stored["last_test_ok"])
        pub = self.app._social_public_accounts()[0]
        self.assertIn("শেষ টেস্ট:", pub["health_text"])
        self.assertEqual(pub["expiry_warning"], "")

    def test_expiry_warning(self):
        soon = self._fb(expires_at=time.time() + 3 * 86400)
        self.assertIn("মেয়াদ শীঘ্রই", self.app._social_expiry_warning(soon))
        never = self._fb()
        self.assertIn("টেস্ট করা হয়নি", self.app._social_expiry_warning(never))

    # -- pages ------------------------------------------------------------------
    def test_connect_page_token_first_summary_health_manual(self):
        self._login()
        self._seed([self._fb(label="Goince"), self._fb(
            id="facebook:222", label="Moner Abeg", remote_id="222")])
        html = self.client.get("/admin/social").get_data(as_text=True)
        self.assertIn("যুক্ত অ্যাকাউন্ট (২টি)", html)
        # SOCIAL_LOGOS_V1: chips carry logo + name + platform + ✓.
        self.assertIn('data-account-chip="facebook"', html)
        self.assertIn("Goince", html)
        self.assertIn("Moner Abeg", html)
        self.assertIn("acct-chip-ok", html)
        self.assertIn("শেষ টেস্ট:", html)
        # Token path before the advanced Client ID/Secret details.
        self.assertLess(html.index("Token দিয়ে যুক্ত করুন"),
                        html.index("উন্নত অপশন"))
        self.assertIn("ভিডিও ডাউনলোড করুন", html)
        self.assertIn("পোস্ট হিস্ট্রি", html)

    def test_post_page_counter_select_all_thumb_box(self):
        self._login()
        self._seed([self._fb()])
        html = self.client.get("/admin/social/post").get_data(as_text=True)
        self.assertIn("captionCounter", html)
        self.assertIn("সবগুলো বেছে নিন", html)
        self.assertIn('id="thumbUploadBox" hidden', html)
        self.assertIn("রাত ৮–১০টা", html)
        self.assertIn("previewDetails", html)

    def test_post_page_no_accounts_prompt(self):
        self._login()
        html = self.client.get("/admin/social/post").get_data(as_text=True)
        self.assertIn("এখনো কোনো অ্যাকাউন্ট যুক্ত হয়নি", html)
        self.assertNotIn("সবগুলো বেছে নিন", html)

    def test_scheduled_page_bulk_week_relative(self):
        self._login()
        self._seed([self._fb()])
        self.app._schedule_create(
            VIDEO_NAME, ["facebook:111"], "ক্যাপশন",
            self.app._social_prefill_fields("ক্যাপশন", "Test"), "frame", 0, "",
            time.time() + 7200, account_labels={"facebook:111": "Goince"})
        html = self.client.get("/admin/social/scheduled").get_data(as_text=True)
        self.assertIn("সাপ্তাহিক বাল্ক শিডিউল", html)
        self.assertIn("আগামী ৭ দিন", html)
        self.assertIn("আর ১ ঘণ্টা", html)
        self.assertIn("ক্যাপশন বদলান", html)
        self.assertIn("রাত ৮–১০টা", html)

    # -- loop live ---------------------------------------------------------------
    def test_live_page_disabled_preview_dest_sync(self):
        self._login()
        html = self.client.get("/admin/social/live").get_data(as_text=True)
        self.assertIn("liveVideoPreview", html)
        self.assertIn("data-dest-panel", html)
        self.assertIn("auto_reconnect", html)
        self.assertIn("নিজে থেকে আবার যুক্ত", html)

    def test_live_status_json_no_key(self):
        self._login()
        resp = self.client.get("/admin/social/live/status.json")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn("elapsed_text", data)
        self.assertIn("connection_text", data)
        self.assertNotIn("key", json.dumps(data).lower().replace("key_masked", ""))

    def test_live_auto_reconnect_attempts_then_fails(self):
        app = self.app
        # Seed a saved custom destination + start with a fake proc that dies.
        keys = {"destinations": {"custom": {
            "rtmp_url": "rtmp://example.com/live/", "stream_key": "DUMMYKEY1234"}}}
        (ROOT / ".live_keys.json").write_text(json.dumps(keys), encoding="utf-8")

        class DeadProc:
            pid = 999999
            stderr = None
            stdout = None

            def poll(self):
                return 1

        class LiveProc:
            pid = 999998
            stderr = None
            stdout = None

            def poll(self):
                return None

        procs = [DeadProc(), LiveProc()]
        with mock.patch.object(app.subprocess, "Popen",
                               side_effect=lambda *a, **k: procs.pop(0)), \
                mock.patch.object(app, "_social_video_info",
                                  return_value={"duration": 15}):
            ok, _msg = app._live_start(VIDEO_NAME, "custom", 0, True, "",
                                       auto_reconnect=True)
            self.assertTrue(ok)
            # Crash -> reconnect scheduled (status starting, not failed).
            status = app._live_monitor_tick()
            self.assertEqual(status, "starting")
            # Advance past the 10s wait -> new proc spawned.
            with app._LIVE_LOCK:
                app._LIVE_STATE["reconnect_at"] = time.time() - 1
                # monitor needs a proc to poll; restore the dead one
                app._LIVE_STATE["proc"] = DeadProc()
            status = app._live_monitor_tick()
            self.assertEqual(status, "starting")
            self.assertEqual(app._live_status()["reconnect_attempts"], 1)
            # Key never leaks into status.
            self.assertNotIn("DUMMYKEY", json.dumps(app._live_status()))
            app._live_stop()


if __name__ == "__main__":
    unittest.main()
