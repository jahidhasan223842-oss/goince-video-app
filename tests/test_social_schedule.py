#!/usr/bin/env python3
"""Mocked tests for SOCIAL_SCHEDULE_V1 — in-app scheduled posting
(no network, dummy tokens only).

Proves, with mocked HTTP:
- the post page offers "এখনই পোস্ট করুন" vs "সময় ঠিক করে রাখুন"
  (works with zero accounts connected, like the preview),
- scheduling stores the post with the right UTC time for a Dhaka
  date+time, and a past time is refused in Bengali,
- the scheduler thread's tick sends only due posts, through the same
  _social_publish_one() path as "post now",
- a missed time (app was off) still goes out, marked late — never
  silently dropped,
- a sent post is never sent twice (claim-before-send); a crash
  mid-send ("sending" left stuck) becomes failed, never auto-retried,
- cancel / edit-time / send-now work from the list page,
- a removed account fails with a clear Bengali message naming it,
  and the post stays failed (not deleted),
- validation re-runs at send time (limits, video still there),
- an uploaded thumbnail survives until send time.
Run:  ~/workspace/video-app/venv/bin/python -m unittest
tests.test_social_schedule -v  from the app root, in a scratch copy
(never the live repo copy). No real account or key is used anywhere.
"""
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

JOB_ID = "b" * 32
VIDEO_NAME = "product_ad_" + JOB_ID + ".mp4"
DHAKA = ZoneInfo("Asia/Dhaka")


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, headers=None):
        self.status_code = status_code
        self._json = json_data if json_data is not None else {}
        self.headers = headers or {}
        self.text = json.dumps(self._json, ensure_ascii=False)

    def json(self):
        return self._json


def _dummy_job():
    return {
        "status": "done", "progress": 100, "stage": "done", "error": "",
        "created_at": time.time(), "updated_at": time.time(),
        "want_video": True, "script_provider": "manual",
        "voice_provider": "auto", "video": VIDEO_NAME,
        "product": {"title": "Test Product"},
        "scenes": [("HOOK", "দারুণ প্রোডাক্ট"), ("PRODUCT", "ভালো জিনিস"),
                   ("DETAILS", "বিস্তারিত"), ("PRICE", "দাম ৫০০ টাকা"),
                   ("CTA", "এখনই অর্ডার করুন")],
    }


def _tiny_jpeg():
    """A minimal valid JPEG (1x1) for the thumbnail upload test."""
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (1, 1), (255, 0, 0)).save(buf, "JPEG")
    return buf.getvalue()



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


class SocialScheduleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module
        cls.client = app_module.app.test_client()

    def setUp(self):
        self._fb_get_patcher = mock.patch.object(
            self.app.requests, "get", side_effect=_fb_ready_get)
        self._fb_get_patcher.start()
        for name in (".api_quotas.json", ".api_usage.json", ".social_accounts.json",
                     ".scheduled_posts.json",
                     ".post_history.json", ".caption_templates.json"):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
        shutil.rmtree(ROOT / ".scheduled_thumbs", ignore_errors=True)
        (ROOT / "output").mkdir(exist_ok=True)
        self.video_path = ROOT / "output" / VIDEO_NAME
        self.video_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2000)
        self.app._AD_VIDEO_JOBS.clear()
        self.app._AD_VIDEO_JOBS[JOB_ID] = _dummy_job()

    def tearDown(self):
        self._fb_get_patcher.stop()
        self.app._AD_VIDEO_JOBS.clear()
        for name in (".api_quotas.json", ".api_usage.json", ".env",
                     ".api_keys.json", ".admin_auth.json",
                     ".admin_settings.json", ".social_accounts.json",
                     ".scheduled_posts.json",
                     ".post_history.json", ".caption_templates.json"):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
        shutil.rmtree(ROOT / ".scheduled_thumbs", ignore_errors=True)
        try:
            self.video_path.unlink()
        except OSError:
            pass

    # -- helpers ---------------------------------------------------------
    def _login(self):
        page = self.client.get("/admin/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)).group(1)
        resp = self.client.post("/admin/login", data={
            "csrf_token": csrf,
            "new_password": "DummyPass123456",
            "confirm_password": "DummyPass123456",
        }, follow_redirects=False)
        if resp.status_code == 302:
            return
        page = self.client.get("/admin/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)).group(1)
        resp = self.client.post("/admin/login", data={
            "csrf_token": csrf, "password": "DummyPass123456",
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302, "admin login should redirect")

    def _admin_csrf(self, path="/admin/social/post"):
        page = self.client.get(path)
        m = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True))
        self.assertIsNotNone(m, "csrf token not found on " + path)
        return m.group(1)

    def _seed(self, accounts, clients=None):
        data = {"clients": clients or {}, "accounts": accounts}
        path = ROOT / ".social_accounts.json"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.chmod(path, 0o600)
        return data

    def _fb_account(self):
        return {"id": "facebook:111", "platform": "facebook", "label": "Goince",
                "remote_id": "111", "access_token": "PAGE-TOKEN-DUMMY-1111",
                "expires_at": None, "extra": {}}


    def _future_dhaka(self, days=10, hour=10, minute=30):
        """A Dhaka date+time `days` ahead, as (form_value, epoch)."""
        from datetime import timedelta
        dt = datetime.now(DHAKA) + timedelta(days=days)
        dt = dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return dt.strftime("%Y-%m-%dT%H:%M"), dt.timestamp()

    def _fields(self, caption="Test Product\n\nএখনই অর্ডার করুন"):
        return self.app._social_prefill_fields(caption, "Test Product")

    def _make_post(self, scheduled_at=None, account_ids=("facebook:111",), **over):
        """Store a scheduled post directly (bypasses the future check,
        so tests can make due / late posts)."""
        post = self.app._schedule_create(
            VIDEO_NAME, list(account_ids), "Test Product\n\nএখনই অর্ডার করুন",
            self._fields(), "frame", 0, "",
            scheduled_at if scheduled_at is not None else time.time() + 3600,
            account_labels={"facebook:111": "Goince"})
        for key, value in over.items():
            self.app._schedule_update(post["id"], {key: value})
        return self.app._schedule_load()["posts"][-1]

    def _stored_posts(self):
        return self.app._schedule_load().get("posts", [])

    def _fake_fb_post(self, calls, status=200, payload=None):
        def fake_post(url, data=None, files=None, **kw):
            calls.append({"url": url, "data": data, "files": list((files or {}).keys())})
            return FakeResponse(status, payload if payload is not None else {"id": "FBVID1"})
        return fake_post

    def _wait_for_status(self, post_id, statuses, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            for post in self._stored_posts():
                if post.get("id") == post_id and post.get("status") in statuses:
                    return post
            time.sleep(0.05)
        self.fail(f"post {post_id} never reached {statuses}: " +
                  str([p.get("status") for p in self._stored_posts()]))

    # -- post page: schedule picker ---------------------------------------
    def test_post_page_shows_schedule_picker_no_accounts(self):
        self._login()
        page = self.client.get("/admin/social/post")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("সময় ঠিক করে রাখুন", html)
        self.assertIn("এখনই পোস্ট করুন", html)
        self.assertIn("/admin/social/scheduled", html)
        self.assertIn("এই অ্যাপের নিজের সময়সূচি", html)

    def test_scheduled_page_loads_and_anon_redirects(self):
        # A fresh client (no login cookie — the shared class client may
        # already be logged in from an earlier test in this run).
        anon_client = self.app.app.test_client()
        anon = anon_client.get("/admin/social/scheduled")
        self.assertEqual(anon.status_code, 302)
        self._login()
        page = self.client.get("/admin/social/scheduled")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("অপেক্ষায়", html)
        self.assertIn("অ্যাপটি চালু থাকতে হবে", html)

    # -- scheduling via the post page --------------------------------------
    def test_schedule_stores_post_with_right_utc_time(self):
        self._login()
        self._seed([self._fb_account()])
        csrf = self._admin_csrf("/admin/social/post")
        # Dhaka time is UTC+6 with no daylight saving: the stored UTC
        # epoch must be exactly 6 hours before the picked Dhaka time.
        form_value, expected = self._future_dhaka(days=10)
        resp = self.client.post("/admin/social/post", data={
            "csrf_token": csrf, "video": VIDEO_NAME,
            "caption": "Test Product\n\nএখনই অর্ডার করুন",
            "accounts": ["facebook:111"],
            "post_mode": "schedule", "schedule_at": form_value,
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("সময়সূচি করা হয়েছে", html)
        self.assertIn(form_value.replace("T", " "), html)
        posts = self._stored_posts()
        self.assertEqual(len(posts), 1)
        post = posts[0]
        self.assertEqual(post["status"], "scheduled")
        self.assertAlmostEqual(post["scheduled_at"], expected, places=0)
        self.assertEqual(post["scheduled_at_text"], form_value.replace("T", " "))
        self.assertEqual(post["account_ids"], ["facebook:111"])
        self.assertEqual(post["video"], VIDEO_NAME)
        self.assertFalse(post["late"])
        # No token anywhere in the stored post.
        self.assertNotIn("PAGE-TOKEN-DUMMY", json.dumps(post, ensure_ascii=False))
        # The file is chmod 600, like .social_accounts.json.
        self.assertEqual(oct(os.stat(ROOT / ".scheduled_posts.json").st_mode & 0o777), "0o600")

    def test_schedule_past_time_rejected(self):
        self._login()
        self._seed([self._fb_account()])
        csrf = self._admin_csrf("/admin/social/post")
        resp = self.client.post("/admin/social/post", data={
            "csrf_token": csrf, "video": VIDEO_NAME,
            "caption": "Test Product\n\nএখনই অর্ডার করুন",
            "accounts": ["facebook:111"],
            "post_mode": "schedule", "schedule_at": "2020-01-02T10:30",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("অতীতের সময়ে", resp.get_data(as_text=True))
        self.assertEqual(self._stored_posts(), [])

    def test_schedule_requires_accounts_and_valid_fields(self):
        self._login()
        self._seed([self._fb_account()])
        csrf = self._admin_csrf("/admin/social/post")
        resp = self.client.post("/admin/social/post", data={
            "csrf_token": csrf, "video": VIDEO_NAME,
            "caption": "Test Product\n\nএখনই অর্ডার করুন",
            "post_mode": "schedule", "schedule_at": self._future_dhaka(days=10)[0],
        }, follow_redirects=True)
        self.assertIn("কমপক্ষে একটি connected অ্যাকাউন্ট", resp.get_data(as_text=True))
        self.assertEqual(self._stored_posts(), [])
        # Over-long YouTube title is refused at schedule time too.
        resp = self.client.post("/admin/social/post", data={
            "csrf_token": csrf, "video": VIDEO_NAME,
            "caption": "Test Product\n\nএখনই অর্ডার করুন",
            "accounts": ["facebook:111"],
            "post_mode": "schedule", "schedule_at": self._future_dhaka(days=10)[0],
            "yt_title": "x" * 101,
        }, follow_redirects=True)
        self.assertIn("১০০ অক্ষরের বেশি", resp.get_data(as_text=True))
        self.assertEqual(self._stored_posts(), [])

    def test_post_now_unchanged_by_schedule_code(self):
        self._login()
        self._seed([self._fb_account()])
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fake_fb_post(calls)):
            csrf = self._admin_csrf("/admin/social/post")
            resp = self.client.post("/admin/social/post", data={
                "csrf_token": csrf, "video": VIDEO_NAME,
                "caption": "Test Product\n\nএখনই অর্ডার করুন",
                "accounts": ["facebook:111"],
            }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self._stored_posts(), [])

    # -- scheduler tick -----------------------------------------------------
    def test_tick_sends_due_post(self):
        self._login()
        self._seed([self._fb_account()])
        post = self._make_post(scheduled_at=time.time() - 60)
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fake_fb_post(calls)):
            sent = self.app._schedule_tick()
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["status"], "sent")
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["url"].startswith(
            "https://graph-video.facebook.com/v21.0/111/videos"))
        stored = self._stored_posts()[0]
        self.assertEqual(stored["status"], "sent")
        self.assertEqual(len(stored["results"]), 1)
        self.assertTrue(stored["results"][0]["ok"])
        self.assertIn("facebook.com/FBVID1", stored["results"][0]["url"])
        self.assertFalse(stored["late"])

    def test_tick_ignores_future_and_cancelled(self):
        self._login()
        self._seed([self._fb_account()])
        future = self._make_post(scheduled_at=time.time() + 3600)
        cancelled = self._make_post(scheduled_at=time.time() - 60)
        self.app._schedule_cancel(cancelled["id"])
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fake_fb_post(calls)):
            sent = self.app._schedule_tick()
        self.assertEqual(sent, [])
        self.assertEqual(calls, [])
        by_id = {p["id"]: p for p in self._stored_posts()}
        self.assertEqual(by_id[future["id"]]["status"], "scheduled")
        self.assertEqual(by_id[cancelled["id"]]["status"], "cancelled")

    def test_late_flag_after_missed_time(self):
        self._login()
        self._seed([self._fb_account()])
        # The app was off for 2 hours past the scheduled time.
        post = self._make_post(scheduled_at=time.time() - 2 * 3600)
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fake_fb_post(calls)):
            sent = self.app._schedule_tick()
        self.assertEqual(sent[0]["status"], "sent")
        self.assertTrue(sent[0]["late"])
        self.assertEqual(self._stored_posts()[0]["late"], True)

    def test_no_double_send_on_repeated_ticks(self):
        self._login()
        self._seed([self._fb_account()])
        self._make_post(scheduled_at=time.time() - 60)
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fake_fb_post(calls)):
            first = self.app._schedule_tick()
            second = self.app._schedule_tick()
            third = self.app._schedule_tick()
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        self.assertEqual(third, [])
        self.assertEqual(len(calls), 1)

    def test_stuck_sending_marked_failed_never_auto_retried(self):
        self._login()
        self._seed([self._fb_account()])
        post = self._make_post(scheduled_at=time.time() - 3600)
        # Simulate a crash mid-send: claimed an hour ago, never finished.
        self.app._schedule_update(post["id"], {
            "status": "sending", "claimed_at": time.time() - 3600})
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fake_fb_post(calls)):
            sent = self.app._schedule_tick()
        self.assertEqual(sent, [])
        self.assertEqual(calls, [])
        stored = self._stored_posts()[0]
        self.assertEqual(stored["status"], "failed")
        self.assertIn("অ্যাপ বন্ধ হয়ে গিয়েছিল", stored["error"])
        self.assertIn("Retry", stored["error"])

    # -- list page actions ---------------------------------------------------
    def test_cancel_via_route(self):
        self._login()
        self._seed([self._fb_account()])
        post = self._make_post(scheduled_at=time.time() + 3600)
        csrf = self._admin_csrf("/admin/social/scheduled")
        resp = self.client.post("/admin/social/scheduled", data={
            "csrf_token": csrf, "action": "cancel", "post_id": post["id"],
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("বাতিল হয়েছে", resp.get_data(as_text=True))
        self.assertEqual(self._stored_posts()[0]["status"], "cancelled")

    def test_edit_time_via_route(self):
        self._login()
        self._seed([self._fb_account()])
        post = self._make_post(scheduled_at=time.time() + 3600)
        csrf = self._admin_csrf("/admin/social/scheduled")
        new_value, _epoch = self._future_dhaka(days=20, hour=7, minute=8)
        resp = self.client.post("/admin/social/scheduled", data={
            "csrf_token": csrf, "action": "edit_time", "post_id": post["id"],
            "schedule_at": new_value,
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("সময় বদলানো হয়েছে", resp.get_data(as_text=True))
        stored = self._stored_posts()[0]
        self.assertEqual(stored["scheduled_at_text"], new_value.replace("T", " "))
        # A past time is refused and the old time stays.
        resp = self.client.post("/admin/social/scheduled", data={
            "csrf_token": csrf, "action": "edit_time", "post_id": post["id"],
            "schedule_at": "2020-05-06T07:08",
        }, follow_redirects=True)
        self.assertIn("অতীতের সময়ে", resp.get_data(as_text=True))
        self.assertEqual(self._stored_posts()[0]["scheduled_at_text"], new_value.replace("T", " "))

    def test_send_now_via_route(self):
        self._login()
        self._seed([self._fb_account()])
        post = self._make_post(scheduled_at=time.time() + 3600)
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fake_fb_post(calls)):
            csrf = self._admin_csrf("/admin/social/scheduled")
            resp = self.client.post("/admin/social/scheduled", data={
                "csrf_token": csrf, "action": "send_now", "post_id": post["id"],
            }, follow_redirects=True)
            self.assertEqual(resp.status_code, 200)
            self.assertIn("পাঠানো শুরু হয়েছে", resp.get_data(as_text=True))
            done = self._wait_for_status(post["id"], ("sent", "failed", "partial"))
        self.assertEqual(done["status"], "sent")
        self.assertEqual(len(calls), 1)

    # -- failure paths -------------------------------------------------------
    def test_failed_send_keeps_post_with_error_then_retry_succeeds(self):
        self._login()
        self._seed([self._fb_account()])
        post = self._make_post(scheduled_at=time.time() - 60)
        calls = []
        err = self._fake_fb_post(calls, status=400,
                                 payload={"error": {"message": "Invalid OAuth access token"}})
        with mock.patch.object(self.app.requests, "post", side_effect=err):
            sent = self.app._schedule_tick()
        self.assertEqual(sent[0]["status"], "failed")
        self.assertIn("Invalid OAuth access token", sent[0]["error"])
        self.assertEqual(len(self._stored_posts()), 1)  # not deleted
        # Explicit retry (send-now) with a working token succeeds.
        calls.clear()
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fake_fb_post(calls)):
            ok, _msg = self.app._schedule_send_now(post["id"])
            self.assertTrue(ok)
            done = self._wait_for_status(post["id"], ("sent", "failed", "partial"))
        self.assertEqual(done["status"], "sent")
        self.assertEqual(len(calls), 1)

    def test_removed_account_fails_naming_it(self):
        self._login()
        self._seed([self._fb_account()])
        post = self._make_post(scheduled_at=time.time() - 60)
        # The account is removed after scheduling.
        self._seed([])
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fake_fb_post(calls)):
            sent = self.app._schedule_tick()
        self.assertEqual(calls, [])
        self.assertEqual(sent[0]["status"], "failed")
        self.assertIn("Goince", sent[0]["results"][0]["error"])
        self.assertIn("আবার Connect করুন", sent[0]["results"][0]["error"])
        self.assertEqual(len(self._stored_posts()), 1)

    def test_validation_reruns_at_send_time(self):
        self._login()
        self._seed([self._fb_account()])
        post = self._make_post(scheduled_at=time.time() - 60)
        # The caption was edited (in the file) past the limit after scheduling.
        self.app._schedule_update(post["id"], {"caption": "x" * 5001})
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fake_fb_post(calls)):
            sent = self.app._schedule_tick()
        self.assertEqual(calls, [])
        self.assertEqual(sent[0]["status"], "failed")
        self.assertIn("৫০০০ অক্ষরের বেশি", sent[0]["error"])

    def test_missing_video_fails_at_send_time(self):
        self._login()
        self._seed([self._fb_account()])
        post = self._make_post(scheduled_at=time.time() - 60)
        self.video_path.unlink()
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fake_fb_post(calls)):
            sent = self.app._schedule_tick()
        self.assertEqual(calls, [])
        self.assertEqual(sent[0]["status"], "failed")
        self.assertIn("ভিডিও ফাইল পাওয়া যায়নি", sent[0]["error"])

    def test_upload_thumbnail_persisted_until_send(self):
        self._login()
        self._seed([self._fb_account()])
        csrf = self._admin_csrf("/admin/social/post")
        resp = self.client.post("/admin/social/post", data={
            "csrf_token": csrf, "video": VIDEO_NAME,
            "caption": "Test Product\n\nএখনই অর্ডার করুন",
            "accounts": ["facebook:111"],
            "post_mode": "schedule", "schedule_at": self._future_dhaka(days=10)[0],
            "thumb_source": "upload",
            "thumb_file": (io.BytesIO(_tiny_jpeg()), "thumb.jpg"),
        }, content_type="multipart/form-data", follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("সময়সূচি করা হয়েছে", resp.get_data(as_text=True))
        post = self._stored_posts()[0]
        self.assertEqual(post["thumb_source"], "upload")
        stored_thumb = Path(post["thumb_file"])
        self.assertTrue(stored_thumb.is_file())
        self.assertTrue(str(stored_thumb).startswith(str(ROOT / ".scheduled_thumbs")))
        # The send uses the stored thumbnail (Facebook gets a "thumb" part).
        self.app._schedule_update(post["id"], {"scheduled_at": time.time() - 60})
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fake_fb_post(calls)):
            sent = self.app._schedule_tick()
        self.assertEqual(sent[0]["status"], "sent")
        self.assertIn("thumb", calls[0]["files"])


if __name__ == "__main__":
    unittest.main()
