#!/usr/bin/env python3
"""Mocked tests for SCHEDULE_FIXES_V1 (2026-12-19, donal approved
"শিডিউলের দোষগুলো ঠিক করে দাও") — no network, dummy tokens only:
1. partial retry resends ONLY to failed accounts (+ UI names them),
2. send-time duplicate skip + bulk creation duplicate warn/override,
3. bulk first comment (remembered wording, per-product link) +
   thumbnail choice applied to all, fields per video,
4. scheduled thumbnail behaviour identical to post-now,
5. old scheduled posts (missing field keys) send with defaults;
   validation failure and crash both write a history record,
6. TikTok creator-info read: allowed privacy level + Bangla
   unaudited warning at publish and schedule time,
7. Instagram/TikTok long processing = processing-unknown, blind
   retry blocked, confirm-after-check escape, longer polling,
8. overdue burst spaced 3 minutes apart, marked late, never dropped.
Run from app root in a scratch copy:
  ~/workspace/video-app/venv/bin/python -m unittest tests.test_schedule_faults -v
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
JOB1, JOB2 = "e" * 32, "f" * 32
VIDEO1 = "product_ad_" + JOB1 + ".mp4"
VIDEO2 = "product_ad_" + JOB2 + ".mp4"
DHAKA = ZoneInfo("Asia/Dhaka")
STATE_FILES = (".api_quotas.json", ".api_usage.json", ".social_accounts.json",
               ".scheduled_posts.json", ".caption_templates.json",
               ".post_history.json", ".post_drafts.json",
               ".post_insights_cache.json")


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, headers=None):
        self.status_code = status_code
        self._json = json_data if json_data is not None else {}
        self.headers = headers or {}
        self.text = json.dumps(self._json, ensure_ascii=False)

    def json(self):
        return self._json


def _job(video, title, url="", image=""):
    return {"status": "done", "progress": 100, "stage": "done", "error": "",
            "created_at": time.time(), "updated_at": time.time(),
            "want_video": True, "video": video,
            "product": {"title": title, "url": url,
                        "selected_image_url": image},
            "scenes": [("HOOK", "দারুণ"), ("PRODUCT", "ভালো"),
                       ("DETAILS", "বিস্তারিত"), ("PRICE", "দাম"),
                       ("CTA", "অর্ডার করুন")]}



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


class ScheduleFaultsTests(unittest.TestCase):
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
        for name in (VIDEO1, VIDEO2):
            (ROOT / "output" / name).write_bytes(
                b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2000)
        self.app._AD_VIDEO_JOBS.clear()
        self.app._AD_VIDEO_JOBS[JOB1] = _job(
            VIDEO1, "Product One", "https://goince.com/product/1",
            "https://goince.com/img/1.jpg")
        self.app._AD_VIDEO_JOBS[JOB2] = _job(
            VIDEO2, "Product Two", "https://goince.com/product/2",
            "https://goince.com/img/2.jpg")

    def tearDown(self):
        self._fb_get_patcher.stop()
        self.app._AD_VIDEO_JOBS.clear()
        for name in STATE_FILES + (".env", ".api_keys.json",
                                   ".admin_auth.json",
                                   ".admin_settings.json"):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
        shutil.rmtree(ROOT / ".scheduled_thumbs", ignore_errors=True)
        for name in (VIDEO1, VIDEO2):
            try:
                (ROOT / "output" / name).unlink()
            except OSError:
                pass

    # -- helpers ---------------------------------------------------------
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

    def _csrf(self, path="/admin/social/scheduled"):
        page = self.client.get(path)
        return re.search(r'name="csrf_token" value="([^"]+)"',
                         page.get_data(as_text=True)).group(1)

    def _seed(self, accounts):
        path = ROOT / ".social_accounts.json"
        path.write_text(json.dumps({"clients": {}, "accounts": accounts},
                                   ensure_ascii=False), encoding="utf-8")
        os.chmod(path, 0o600)

    def _fb(self, remote="111", label="Goince"):
        return {"id": "facebook:" + remote, "platform": "facebook",
                "label": label, "remote_id": remote,
                "access_token": "PAGE-TOKEN-DUMMY-" + remote,
                "expires_at": None, "extra": {}}

    def _fields(self, caption="ক্যাপশন"):
        return self.app._social_prefill_fields(caption, "Product One")

    def _make_post(self, accounts=("facebook:111",), when=None, **over):
        post = self.app._schedule_create(
            VIDEO1, list(accounts), "ক্যাপশন", self._fields(), "frame", 0,
            "", when if when is not None else time.time() - 60,
            account_labels={a: a for a in accounts})
        for key, value in over.items():
            self.app._schedule_update(post["id"], {key: value})
        return self.app._schedule_load()["posts"][-1]

    def _stored(self, post_id):
        return next(p for p in self.app._schedule_load()["posts"]
                    if p["id"] == post_id)

    def _wait(self, post_id, statuses, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            post = self._stored(post_id)
            if post.get("status") in statuses:
                return post
            time.sleep(0.05)
        self.fail("post never reached %s: %s" % (statuses, post))

    def _fb_router(self, calls, fail_remotes=()):
        def fake_post(url, data=None, files=None, **kw):
            calls.append({"url": url,
                          "files": list((files or {}).keys())})
            for remote in fail_remotes:
                if "/" + remote + "/videos" in url:
                    return FakeResponse(400, {"error": {
                        "message": "Invalid OAuth access token"}})
            return FakeResponse(200, {"id": "FBVID-" + url.rsplit("/", 2)[-2]})
        return fake_post

    # -- 1. partial retry only failed ------------------------------------
    def test_partial_retry_resends_only_failed(self):
        self._seed([self._fb("111", "Goince"), self._fb("222", "Moner Abeg")])
        post = self._make_post(("facebook:111", "facebook:222"))
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fb_router(calls, ("222",))):
            sent = self.app._schedule_tick()
        self.assertEqual(sent[0]["status"], "partial")
        self.assertEqual(len(calls), 2)
        # UI names the retry account and says successes won't resend.
        self._login()
        html = self.client.get("/admin/social/scheduled").get_data(as_text=True)
        self.assertIn("শুধু ব্যর্থ ১টি", html)
        self.assertIn("Moner Abeg", html)
        self.assertIn("আগেই পোস্ট হয়েছে (Goince) সেগুলোতে আবার যাবে না", html)
        self.assertIn("bulk_first_comment_text", html)
        # Retry: only the failed account is contacted again.
        calls.clear()
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fb_router(calls)):
            ok, message = self.app._schedule_send_now(post["id"])
            self.assertTrue(ok)
            self.assertIn("শুধু ব্যর্থ অ্যাকাউন্টে", message)
            self.assertIn("Moner Abeg", message)
            done = self._wait(post["id"], ("sent", "failed", "partial"))
        self.assertEqual(done["status"], "sent")
        self.assertEqual(len(calls), 1)
        self.assertIn("/222/videos", calls[0]["url"])
        # Earlier success link retained after merge.
        urls = [r["url"] for r in done["results"]]
        self.assertTrue(any("FBVID-111" in u for u in urls))
        self.assertTrue(any("FBVID-222" in u for u in urls))

    # -- 2. duplicate at send time ---------------------------------------
    def test_send_time_duplicate_skipped_with_note(self):
        self._seed([self._fb()])
        post = self._make_post()
        # Manually posted AFTER scheduling.
        self.app._post_history_record(VIDEO1, "ক্যাপশন", [{
            "account_id": "facebook:111", "platform": "Facebook Page",
            "platform_key": "facebook", "label": "Goince", "ok": True,
            "url": "https://facebook.com/MANUAL1", "error": None}],
            created_at=post["created_at"] + 10)
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fb_router(calls)):
            sent = self.app._schedule_tick()
        self.assertEqual(calls, [])  # never double-posted
        self.assertEqual(sent[0]["status"], "skipped")
        result = sent[0]["results"][0]
        self.assertEqual(result["state"], "skipped_duplicate")
        self.assertIn("ডুপ্লিকেট এড়াতে পাঠানো হয়নি", result["note"])
        self.assertEqual(result["url"], "https://facebook.com/MANUAL1")
        history = [e for e in self.app._post_history()
                   if e.get("scheduled_post_id") == post["id"]]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["skipped_count"], 1)
        # Retry of a skipped post is refused with an honest message.
        ok, message = self.app._schedule_send_now(post["id"])
        self.assertFalse(ok)
        self.assertIn("ডুপ্লিকেট", message)

    def test_duplicate_override_before_scheduling_still_sends(self):
        self._seed([self._fb()])
        # Success BEFORE scheduling = warned + overridden at creation.
        self.app._post_history_record(VIDEO1, "ক্যাপশন", [{
            "account_id": "facebook:111", "platform": "Facebook Page",
            "platform_key": "facebook", "label": "Goince", "ok": True,
            "url": "https://facebook.com/OLD1", "error": None}],
            created_at=time.time() - 3600)
        self._make_post()
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fb_router(calls)):
            sent = self.app._schedule_tick()
        self.assertEqual(sent[0]["status"], "sent")
        self.assertEqual(len(calls), 1)

    def test_bulk_duplicate_warns_then_override(self):
        self._seed([self._fb()])
        self.app._post_history_record(VIDEO1, "ক্যাপশন", [{
            "account_id": "facebook:111", "platform": "Facebook Page",
            "platform_key": "facebook", "label": "Goince", "ok": True,
            "url": "https://facebook.com/OLD1", "error": None}])
        start = (datetime.now(DHAKA) + timedelta(days=2)).strftime("%Y-%m-%d")
        created, err = self.app._schedule_bulk_create(
            [VIDEO1], ["facebook:111"], "", "", start, "21:00")
        self.assertEqual(created, [])
        self.assertIn("ডুপ্লিকেট পোস্টের সতর্কতা", err)
        self.assertIn("তবুও শিডিউল করুন", err)
        created, err = self.app._schedule_bulk_create(
            [VIDEO1], ["facebook:111"], "", "", start, "21:00",
            confirm_duplicate=True)
        self.assertIsNone(err)
        self.assertEqual(len(created), 1)

    # -- 3. bulk first comment + thumbnail -------------------------------
    def test_bulk_first_comment_and_photo_thumb_per_video(self):
        self._seed([self._fb()])
        start = (datetime.now(DHAKA) + timedelta(days=2)).strftime("%Y-%m-%d")
        created, err = self.app._schedule_bulk_create(
            [VIDEO1, VIDEO2], ["facebook:111"], "ক্যাপশন", "", start,
            "21:00", first_comment_enabled=True,
            first_comment_text="অর্ডার করুন: {link} — ক্যাশ অন ডেলিভারি",
            thumb_source="photo")
        self.assertIsNone(err)
        self.assertEqual(len(created), 2)
        self.assertEqual(created[0]["first_comment"]["text"],
                         "অর্ডার করুন: https://goince.com/product/1 "
                         "— ক্যাশ অন ডেলিভারি")
        self.assertEqual(created[1]["first_comment"]["text"],
                         "অর্ডার করুন: https://goince.com/product/2 "
                         "— ক্যাশ অন ডেলিভারি")
        self.assertTrue(all(c["first_comment"]["enabled"] for c in created))
        self.assertEqual([c["thumb_source"] for c in created],
                         ["photo", "photo"])
        self.assertEqual(created[0]["product_photo_url"],
                         "https://goince.com/img/1.jpg")
        self.assertEqual(created[1]["product_photo_url"],
                         "https://goince.com/img/2.jpg")
        # Per-platform fields generated per video (own title).
        self.assertEqual(created[0]["fields"]["yt_title"], "Product One")
        self.assertEqual(created[1]["fields"]["yt_title"], "Product Two")

    def test_bulk_first_comment_default_and_frame_thumb(self):
        self._seed([self._fb()])
        start = (datetime.now(DHAKA) + timedelta(days=2)).strftime("%Y-%m-%d")
        created, err = self.app._schedule_bulk_create(
            [VIDEO1], ["facebook:111"], "", "", start, "21:00",
            first_comment_enabled=True, first_comment_text="",
            thumb_source="frame")
        self.assertIsNone(err)
        self.assertEqual(created[0]["first_comment"]["text"],
                         "অর্ডার করুন: https://goince.com/product/1 "
                         "— ক্যাশ অন ডেলিভারি")
        self.assertEqual(created[0]["thumb_source"], "frame")

    def test_bulk_route_duplicate_warning_preserves_form(self):
        self._login()
        self._seed([self._fb()])
        self.app._post_history_record(VIDEO1, "ক্যাপশন", [{
            "account_id": "facebook:111", "platform": "Facebook Page",
            "platform_key": "facebook", "label": "Goince", "ok": True,
            "url": "https://facebook.com/OLD1", "error": None}])
        start = (datetime.now(DHAKA) + timedelta(days=2)).strftime("%Y-%m-%d")
        csrf = self._csrf()
        resp = self.client.post("/admin/social/scheduled", data={
            "csrf_token": csrf, "action": "bulk_schedule",
            "bulk_videos": [VIDEO1], "bulk_accounts": ["facebook:111"],
            "bulk_start_date": start, "bulk_time": "21:00",
            "bulk_first_comment_enabled": "1",
            "bulk_first_comment_text": "অর্ডার করুন: {link}",
            "bulk_thumb_source": "photo"})
        html = resp.get_data(as_text=True)
        self.assertIn("ডুপ্লিকেট পোস্টের সতর্কতা", html)
        self.assertIn("confirm_bulk_duplicate", html)
        self.assertIn("তবুও শিডিউল করুন", html)
        self.assertIn("bulk_first_comment_text", html)
        self.assertIn("প্রথম কমেন্টে অর্ডার লিংক", html)
        self.assertEqual(self.app._schedule_load()["posts"], [])

    # -- 4. thumbnail alignment ------------------------------------------
    def test_scheduled_frame_thumb_sends_no_thumb_like_post_now(self):
        self._seed([self._fb()])
        self._make_post()
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fb_router(calls)):
            sent = self.app._schedule_tick()
        self.assertEqual(sent[0]["status"], "sent")
        self.assertEqual(calls[0]["files"], ["source"])  # no thumb part
        thumb, note, _del = self.app._schedule_resolve_thumb(
            {"thumb_source": "frame"}, ROOT / "output" / VIDEO1)
        self.assertIsNone(thumb)
        self.assertEqual(note, "")

    def test_scheduled_photo_thumb_failure_no_thumb_honest_note(self):
        self._seed([self._fb()])
        post = self._make_post(thumb_source="photo",
                               product_photo_url="https://goince.com/img/1.jpg")
        calls = []
        with mock.patch.object(self.app, "_social_download_product_photo",
                               return_value=(None, "ছবি ডাউনলোড ব্যর্থ (HTTP 404)।")), \
                mock.patch.object(self.app.requests, "post",
                                  side_effect=self._fb_router(calls)):
            sent = self.app._schedule_tick()
        self.assertEqual(sent[0]["status"], "sent")
        self.assertEqual(calls[0]["files"], ["source"])
        self.assertIn("থাম্বনেইল পাঠানো হবে না", sent[0]["note"])
        self.assertIn("থাম্বনেইল পাঠানো হবে না",
                      self.app._post_history()[0]["note"])

    # -- 5. old posts + history for every outcome -------------------------
    def test_old_post_missing_field_keys_sends_with_defaults(self):
        self._seed([self._fb()])
        post = self._make_post()
        # Simulate a pre-fields stored post: keys missing entirely.
        data = self.app._schedule_load()
        stored = data["posts"][0]
        stored["fields"] = {"yt_title": "Old Title"}
        stored.pop("first_comment", None)
        stored.pop("duplicate_since", None)
        stored["cover_ms"] = "not-a-number"
        self.app._schedule_save(data)
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fb_router(calls)):
            sent = self.app._schedule_tick()
        self.assertEqual(sent[0]["status"], "sent")
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(self.app._post_history()), 1)
        # Meta builder itself is tolerant.
        meta = self.app._social_meta_for_post({}, None, "x", "frame",
                                              caption="ক্যাপশন")
        self.assertEqual(meta["facebook"]["description"], "ক্যাপশন")
        meta = self.app._social_meta_for_post(None, None, None, "frame")
        self.assertEqual(meta["tiktok"]["title"], "")

    def test_validation_failure_writes_history(self):
        self._seed([self._fb()])
        post = self._make_post(caption="x" * 5001)
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fb_router(calls)):
            sent = self.app._schedule_tick()
        self.assertEqual(sent[0]["status"], "failed")
        self.assertEqual(calls, [])
        history = self.app._post_history()
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["scheduled_post_id"], post["id"])
        self.assertIn("৫০০০ অক্ষরের বেশি", history[0]["error"])

    def test_crash_during_send_writes_history(self):
        self._seed([self._fb()])
        post = self._make_post()
        with mock.patch.object(self.app, "_social_publish_one",
                               side_effect=RuntimeError("boom-crash")):
            sent = self.app._schedule_tick()
        self.assertEqual(sent[0]["status"], "failed")
        self.assertIn("boom-crash", sent[0]["error"])
        history = self.app._post_history()
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["scheduled_post_id"], post["id"])
        self.assertIn("boom-crash", history[0]["error"])

    # -- 6. TikTok creator-info -------------------------------------------
    def _tiktok_acct(self):
        return {"id": "tiktok:tt1", "platform": "tiktok", "label": "Goince TT",
                "remote_id": "tt1", "access_token": "TT-ACCESS-DUMMY",
                "refresh_token": "TT-REFRESH-DUMMY",
                "expires_at": time.time() + 3600, "extra": {}}

    def _tiktok_router(self, seen, options, status="PUBLISH_COMPLETE"):
        def fake_post(url, headers=None, json=None, **kw):
            if "creator_info" in url:
                return FakeResponse(200, {"data": {
                    "privacy_level_options": options,
                    "comment_disabled": True, "duet_disabled": False,
                    "stitch_disabled": True}})
            if "video/init" in url:
                seen["init"] = json
                return FakeResponse(200, {"data": {
                    "publish_id": "PUB1",
                    "upload_url": "https://upload.example/tt"}})
            if "status/fetch" in url:
                return FakeResponse(200, {"data": {
                    "status": status,
                    "share_url": "https://www.tiktok.com/@goince/video/1"}})
            raise AssertionError("unexpected POST " + url)

        def fake_put(url, data=None, headers=None, **kw):
            return FakeResponse(201, {})
        return fake_post, fake_put

    def test_tiktok_unaudited_uses_allowed_privacy_and_warns(self):
        self._seed([self._tiktok_acct()])
        seen = {}
        fake_post, fake_put = self._tiktok_router(seen, ["SELF_ONLY"])
        with mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
                mock.patch.object(self.app.requests, "put", side_effect=fake_put), \
                mock.patch("time.sleep", return_value=None):
            ok, _url, err, note, state = self.app._social_publish_one(
                self._tiktok_acct(), ROOT / "output" / VIDEO1, "ক্যাপশন",
                self.app._social_load(), {"title": "ক্যাপশন", "mode": "direct"})
        self.assertTrue(ok, err)
        self.assertEqual(state, "sent")
        self.assertEqual(seen["init"]["post_info"]["privacy_level"],
                         "SELF_ONLY")
        self.assertTrue(seen["init"]["post_info"]["disable_comment"])
        self.assertTrue(seen["init"]["post_info"]["disable_stitch"])
        self.assertIn("অডিট/অনুমোদিত নয়", note)
        self.assertIn("প্রাইভেট", note)

    def test_tiktok_public_option_no_warning(self):
        self._seed([self._tiktok_acct()])
        seen = {}
        fake_post, fake_put = self._tiktok_router(
            seen, ["PUBLIC_TO_EVERYONE", "SELF_ONLY"])
        with mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
                mock.patch.object(self.app.requests, "put", side_effect=fake_put), \
                mock.patch("time.sleep", return_value=None):
            ok, _url, err, note, _state = self.app._social_publish_one(
                self._tiktok_acct(), ROOT / "output" / VIDEO1, "ক্যাপশন",
                self.app._social_load(), {"title": "ক্যাপশন", "mode": "direct"})
        self.assertTrue(ok, err)
        self.assertEqual(seen["init"]["post_info"]["privacy_level"],
                         "PUBLIC_TO_EVERYONE")
        self.assertIsNone(note)

    def test_tiktok_schedule_time_warning(self):
        self._seed([self._tiktok_acct()])
        seen = {}
        fake_post, _put = self._tiktok_router(seen, ["SELF_ONLY"])
        with mock.patch.object(self.app.requests, "post", side_effect=fake_post):
            warning = self.app._tiktok_schedule_warning(["tiktok:tt1"], "direct")
        self.assertIn("অডিট/অনুমোদিত নয়", warning)
        self.assertIn("TikTok অ্যাপে গিয়ে যাচাই করুন", warning)

    # -- 7. processing-unknown --------------------------------------------
    def test_instagram_processing_unknown_blocks_blind_retry(self):
        acct = {"id": "instagram:999", "platform": "instagram",
                "label": "Goince IG", "remote_id": "999",
                "access_token": "IG-TOKEN-DUMMY", "expires_at": None,
                "extra": {}}
        self._seed([acct])
        post = self._make_post(("instagram:999",))
        polls = {"n": 0}

        def fake_post(url, data=None, **kw):
            if url.endswith("/999/media"):
                return FakeResponse(200, {"id": "CONT1",
                                          "uri": "https://rupload.example/CONT1"})
            raise AssertionError("unexpected POST " + url)

        def fake_put(url, data=None, headers=None, **kw):
            return FakeResponse(200, {"success": True})

        def fake_get(url, params=None, **kw):
            polls["n"] += 1
            return FakeResponse(200, {"status_code": "IN_PROGRESS"})

        with mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
                mock.patch.object(self.app.requests, "put", side_effect=fake_put), \
                mock.patch.object(self.app.requests, "get", side_effect=fake_get), \
                mock.patch("time.sleep", return_value=None):
            sent = self.app._schedule_tick()
        self.assertGreater(polls["n"], 20)  # longer polling than before
        self.assertEqual(sent[0]["status"], "processing")
        result = sent[0]["results"][0]
        self.assertEqual(result["state"], "processing_unknown")
        self.assertIn("নিশ্চিত নয়", result["error"])
        history = self.app._post_history()
        self.assertEqual(history[0]["unknown_count"], 1)
        self.assertEqual(history[0]["fail_count"], 0)
        # Blind retry blocked; confirm-after-check allowed.
        ok, message = self.app._schedule_send_now(post["id"])
        self.assertFalse(ok)
        self.assertIn("নিশ্চিত নয়", message)
        with mock.patch.object(self.app, "_social_publish_one",
                               return_value=(True, "https://instagram.com/p/1",
                                             None, None, "sent")):
            ok, _msg = self.app._schedule_send_now(
                post["id"], confirm_processing=True)
            self.assertTrue(ok)
            done = self._wait(post["id"], ("sent", "failed", "processing"))
        self.assertEqual(done["status"], "sent")

    def test_tiktok_processing_unknown_state(self):
        self._seed([self._tiktok_acct()])
        seen = {}
        fake_post, fake_put = self._tiktok_router(
            seen, ["PUBLIC_TO_EVERYONE"], status="PROCESSING_UPLOAD")
        with mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
                mock.patch.object(self.app.requests, "put", side_effect=fake_put), \
                mock.patch("time.sleep", return_value=None):
            ok, _url, err, _note, state = self.app._social_publish_one(
                self._tiktok_acct(), ROOT / "output" / VIDEO1, "ক্যাপশন",
                self.app._social_load(), {"title": "ক্যাপশন", "mode": "direct"})
        self.assertFalse(ok)
        self.assertEqual(state, "processing_unknown")
        self.assertIn("নিশ্চিত নয়", err)

    def test_history_retry_processing_blocked(self):
        self._seed([self._fb()])
        entry = self.app._post_history_record(VIDEO1, "ক্যাপশন", [{
            "account_id": "facebook:111", "platform": "Facebook Page",
            "platform_key": "facebook", "label": "Goince", "ok": False,
            "state": "processing_unknown", "url": None,
            "error": "প্রসেস হচ্ছে — নিশ্চিত নয়"}],
            fields=self._fields())
        ok, message = self.app._post_history_retry(entry["id"])
        self.assertFalse(ok)
        self.assertIn("নিশ্চিত নয়", message)
        self.assertEqual(self.app._schedule_load()["posts"], [])

    # -- 8. late burst spacing ---------------------------------------------
    def test_overdue_burst_spaced_and_marked_late(self):
        self._seed([self._fb()])
        now = time.time()
        posts = [self._make_post(when=now - 3 * 86400 + i * 3600)
                 for i in range(3)]
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fb_router(calls)):
            sent = self.app._schedule_tick(now=now)
        self.assertEqual(len(sent), 1)          # only the earliest now
        self.assertEqual(len(calls), 1)
        self.assertTrue(sent[0]["late"])
        rest = [self._stored(p["id"]) for p in posts[1:]]
        self.assertTrue(all(p["status"] == "scheduled" for p in rest))
        self.assertTrue(all(p["late"] for p in rest))
        self.assertAlmostEqual(rest[0]["scheduled_at"], now + 180, places=0)
        self.assertAlmostEqual(rest[1]["scheduled_at"], now + 360, places=0)
        self.assertIn("দেরিতে পাঠানো হবে", rest[0]["note"])
        self.assertIn("৩ মিনিট পরপর", rest[0]["note"])
        # Next slot sends the second; nothing is dropped.
        calls.clear()
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fb_router(calls)):
            sent = self.app._schedule_tick(now=now + 180)
        self.assertEqual(len(sent), 1)
        self.assertEqual(self._stored(posts[2]["id"])["status"], "scheduled")

    def test_same_time_due_posts_not_spaced(self):
        self._seed([self._fb(), self._fb("222", "Moner Abeg")])
        now = time.time()
        self._make_post(when=now - 30)
        self._make_post(("facebook:222",), when=now - 20)
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._fb_router(calls)):
            sent = self.app._schedule_tick(now=now)
        self.assertEqual(len(sent), 2)
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
