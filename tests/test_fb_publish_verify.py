#!/usr/bin/env python3
"""Mocked tests for FB_PUBLISH_VERIFY_V1 (2026-12-19, donal approved
"ঠিক করে দাও — publish যাচাইসহ") — no network, dummy tokens only:
1. explicit published=true on upload; ready+published = success with
   Meta's real permalink stored,
2. error status = honest failure, never "পোস্ট হয়েছে",
3. still processing after the bounded wait = processing-unknown,
   blind retry blocked, first comment deferred (not posted on a
   possibly-unpublished object),
4. ready-but-unpublished during publish: in-place publish of the
   SAME video, then success — one upload only,
5. history rescue "অবস্থা যাচাই করুন": unpublished -> publish same
   video (no re-upload), history updated, deferred first comment
   posted; older entries marked sent before verification existed
   are rescuable too,
6. thumbnail wording: "পাঠানো হয়েছে" unless Meta's thumbnails list
   proves a preferred thumbnail ("বসানো হয়েছে (যাচাই করা)"),
7. missing permalink_url: constructed ID link, labelled as such,
8. history page shows the processing badge + rescue button.
Run from app root in a scratch copy:
  ~/workspace/video-app/venv/bin/python -m unittest tests.test_fb_publish_verify -v
"""
import json
import os
import re
import shutil
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
JOB = "a" * 32
VIDEO = "product_ad_" + JOB + ".mp4"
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


def _status(video_status="ready", published=True, permalink="/Goince/videos/123456789/"):
    body = {"status": {"video_status": video_status}, "published": published}
    if permalink is not None:
        body["permalink_url"] = permalink
    return FakeResponse(200, body)


class FbPublishVerifyTests(unittest.TestCase):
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
        shutil.rmtree(ROOT / ".scheduled_thumbs", ignore_errors=True)
        (ROOT / "output").mkdir(exist_ok=True)
        (ROOT / "output" / VIDEO).write_bytes(
            b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2000)
        self.app._AD_VIDEO_JOBS.clear()
        self.app._AD_VIDEO_JOBS[JOB] = {
            "status": "done", "progress": 100, "stage": "done", "error": "",
            "created_at": time.time(), "updated_at": time.time(),
            "want_video": True, "video": VIDEO,
            "product": {"title": "Product One",
                        "url": "https://goince.com/product/1",
                        "selected_image_url": ""},
            "scenes": [("HOOK", "দারুণ"), ("PRODUCT", "ভালো"),
                       ("DETAILS", "বিস্তারিত"), ("PRICE", "দাম"),
                       ("CTA", "অর্ডার করুন")]}
        self._seed([self._fb()])

    def tearDown(self):
        self.app._AD_VIDEO_JOBS.clear()
        for name in STATE_FILES + (".env", ".api_keys.json",
                                   ".admin_auth.json",
                                   ".admin_settings.json"):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
        shutil.rmtree(ROOT / ".scheduled_thumbs", ignore_errors=True)
        try:
            (ROOT / "output" / VIDEO).unlink()
        except OSError:
            pass

    # -- helpers ---------------------------------------------------------
    def _fb(self):
        return {"id": "facebook:111", "platform": "facebook",
                "label": "Goince", "remote_id": "111",
                "access_token": "PAGE-TOKEN-DUMMY-111",
                "expires_at": None, "extra": {}}

    def _seed(self, accounts):
        path = ROOT / ".social_accounts.json"
        path.write_text(json.dumps({"clients": {}, "accounts": accounts},
                                   ensure_ascii=False), encoding="utf-8")
        os.chmod(path, 0o600)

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

    def _publish(self, fake_post, fake_get, meta=None):
        with mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
                mock.patch.object(self.app.requests, "get", side_effect=fake_get), \
                mock.patch("time.sleep", return_value=None):
            return self.app._social_publish_one(
                self._fb(), ROOT / "output" / VIDEO, "ক্যাপশন",
                self.app._social_load(),
                meta if meta is not None else {"description": "ক্যাপশন"})

    def _upload_post(self, calls, video_id="123456789"):
        def fake_post(url, data=None, files=None, **kw):
            calls.append({"url": url, "data": dict(data or {}),
                          "files": list((files or {}).keys())})
            if "graph-video.facebook.com" in url:
                return FakeResponse(200, {"id": video_id})
            if str(url).endswith("/thumbnails"):
                # THUMB_FIX_V1 fallback set-thumbnail call
                return FakeResponse(200, {"id": "thumb1"})
            raise AssertionError("unexpected POST " + url)
        return fake_post

    # -- 1. published=true + ready + real permalink -----------------------
    def test_published_param_sent_ready_success_real_permalink(self):
        calls = []

        def fake_get(url, params=None, **kw):
            self.assertEqual((params or {}).get("fields"),
                             "status,permalink_url,published")
            return _status()

        ok, url, err, note, state = self._publish(
            self._upload_post(calls), fake_get)
        self.assertTrue(ok, err)
        self.assertEqual(state, "sent")
        self.assertEqual(calls[0]["data"].get("published"), "true")
        self.assertEqual(url, "https://www.facebook.com/Goince/videos/123456789/")
        entry = self.app._post_history_record(VIDEO, "ক্যাপশন", [{
            "account_id": "facebook:111", "platform": "Facebook Page",
            "platform_key": "facebook", "label": "Goince", "ok": True,
            "state": "sent", "url": url, "error": None}])
        self.assertEqual(entry["results"][0]["url"], url)
        self.assertEqual(entry["results"][0]["remote_id"], "123456789")

    # -- 2. error status = honest failure ----------------------------------
    def test_error_status_is_failed_not_success(self):
        calls = []
        ok, url, err, _note, state = self._publish(
            self._upload_post(calls),
            lambda url_, params=None, **kw: _status("error", False))
        self.assertFalse(ok)
        self.assertEqual(state, "failed")
        self.assertIn("প্রকাশ করতে পারেনি", err)

    # -- 3. processing timeout = unknown + retry blocked + FC deferred -----
    def test_processing_unknown_blocks_retry_and_defers_first_comment(self):
        fields = self.app._social_prefill_fields("ক্যাপশন", "Product One")
        post = self.app._schedule_create(
            VIDEO, ["facebook:111"], "ক্যাপশন", fields, "frame", 0, "",
            time.time() - 60, account_labels={"facebook:111": "Goince"},
            first_comment={"enabled": True,
                           "text": "অর্ডার করুন: https://goince.com/product/1"})
        calls = []
        with mock.patch.object(self.app.requests, "post",
                               side_effect=self._upload_post(calls)), \
                mock.patch.object(
                    self.app.requests, "get",
                    side_effect=lambda url, params=None, **kw:
                        _status("processing", False)), \
                mock.patch("time.sleep", return_value=None):
            sent = self.app._schedule_tick()
        self.assertEqual(sent[0]["status"], "processing")
        result = sent[0]["results"][0]
        self.assertEqual(result["state"], "processing_unknown")
        self.assertFalse(result["ok"])
        self.assertEqual(result["remote_id"], "123456789")
        self.assertEqual(result["first_comment"]["status"], "deferred")
        # No comment was posted on the unverified object.
        self.assertFalse(any("/comments" in c["url"] for c in calls))
        history = self.app._post_history()
        self.assertEqual(history[0]["unknown_count"], 1)
        self.assertEqual(history[0]["ok_count"], 0)
        # Blind retry blocked on both paths.
        ok, message = self.app._schedule_send_now(post["id"])
        self.assertFalse(ok)
        self.assertIn("নিশ্চিত নয়", message)
        ok, message = self.app._post_history_retry(history[0]["id"])
        self.assertFalse(ok)
        self.assertIn("নিশ্চিত নয়", message)

    # -- 4. unpublished during publish: in-place publish, one upload -------
    def test_unpublished_during_publish_publishes_same_video(self):
        calls = []
        state = {"published": False}

        def fake_post(url, data=None, files=None, **kw):
            calls.append({"url": url, "data": dict(data or {})})
            if "graph-video.facebook.com" in url:
                return FakeResponse(200, {"id": "123456789"})
            if url.endswith("/123456789") and (data or {}).get("published") == "true":
                state["published"] = True
                return FakeResponse(200, {"success": True})
            raise AssertionError("unexpected POST " + url)

        def fake_get(url, params=None, **kw):
            return _status("ready", state["published"])

        ok, url, err, _note, pub_state = self._publish(fake_post, fake_get)
        self.assertTrue(ok, err)
        self.assertEqual(pub_state, "sent")
        uploads = [c for c in calls if "graph-video" in c["url"]]
        self.assertEqual(len(uploads), 1)

    # -- 5. history rescue ---------------------------------------------------
    def _history_entry(self, state, ok, fc_status=None):
        result = {"account_id": "facebook:111", "platform": "Facebook Page",
                  "platform_key": "facebook", "label": "Goince", "ok": ok,
                  "state": state,
                  "url": "https://www.facebook.com/123456789",
                  "remote_id": "123456789", "error": None}
        if fc_status:
            result["first_comment"] = {"status": fc_status, "message": "deferred"}
        return self.app._post_history_record(
            VIDEO, "ক্যাপশন", [result],
            fields=self.app._social_prefill_fields("ক্যাপশন", "Product One"),
            first_comment={"enabled": True,
                           "text": "অর্ডার করুন: https://goince.com/product/1"})

    def test_rescue_unpublished_publishes_same_video_and_posts_comment(self):
        entry = self._history_entry("processing_unknown", False, "deferred")
        calls = []
        state = {"published": False}

        def fake_post(url, data=None, files=None, **kw):
            calls.append(url)
            if url.endswith("/123456789") and (data or {}).get("published") == "true":
                state["published"] = True
                return FakeResponse(200, {"success": True})
            if url.endswith("/123456789/comments"):
                return FakeResponse(200, {"id": "555"})
            if url.endswith("/555"):
                return FakeResponse(200, {"success": True})
            raise AssertionError("unexpected POST " + url)

        with mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
                mock.patch.object(
                    self.app.requests, "get",
                    side_effect=lambda url, params=None, **kw:
                        _status("ready", state["published"])), \
                mock.patch("time.sleep", return_value=None):
            ok, message = self.app._post_history_fb_verify(
                entry["id"], "facebook:111")
        self.assertTrue(ok, message)
        self.assertIn("আবার আপলোড করা হয়নি", message)
        # No upload call at all — same video published in place.
        self.assertFalse(any("graph-video" in u for u in calls))
        history = self.app._post_history()
        result = history[0]["results"][0]
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], "sent")
        self.assertEqual(result["url"],
                         "https://www.facebook.com/Goince/videos/123456789/")
        self.assertEqual(result["first_comment"]["status"], "pinned")
        self.assertEqual(history[0]["ok_count"], 1)
        self.assertEqual(history[0]["unknown_count"], 0)

    def test_rescue_old_sent_entry_unpublished(self):
        # Donal's stuck post: marked sent before verification existed.
        entry = self._history_entry("sent", True)
        state = {"published": False}

        def fake_post(url, data=None, files=None, **kw):
            if url.endswith("/123456789") and (data or {}).get("published") == "true":
                state["published"] = True
                return FakeResponse(200, {"success": True})
            raise AssertionError("unexpected POST " + url)

        with mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
                mock.patch.object(
                    self.app.requests, "get",
                    side_effect=lambda url, params=None, **kw:
                        _status("ready", state["published"])), \
                mock.patch("time.sleep", return_value=None):
            ok, _message = self.app._post_history_fb_verify(entry["id"])
        self.assertTrue(ok)
        self.assertTrue(self.app._post_history()[0]["results"][0]["ok"])

    def test_rescue_still_processing_updates_history_to_unknown(self):
        entry = self._history_entry("sent", True)
        with mock.patch.object(
                self.app.requests, "get",
                side_effect=lambda url, params=None, **kw:
                    _status("processing", False)), \
                mock.patch("time.sleep", return_value=None):
            ok, message = self.app._post_history_fb_verify(entry["id"])
        self.assertFalse(ok)
        self.assertIn("নিশ্চিত নয়", message)
        result = self.app._post_history()[0]["results"][0]
        self.assertEqual(result["state"], "processing_unknown")
        self.assertFalse(result["ok"])

    # -- 6. thumbnail wording ------------------------------------------------
    def test_thumbnail_note_sent_vs_verified(self):
        thumb = ROOT / "output" / "thumb-test.jpg"
        thumb.write_bytes(b"\xff\xd8\xff" + b"\x00" * 100)
        self.addCleanup(lambda: thumb.unlink(missing_ok=True))
        meta = {"description": "ক্যাপশন", "thumbnail_path": str(thumb)}

        def get_no_preferred(url, params=None, **kw):
            if str(url).endswith("/thumbnails"):
                return FakeResponse(200, {"data": [{"is_preferred": False}]})
            return _status()

        ok, _url, err, note, _state = self._publish(
            self._upload_post([]), get_no_preferred, meta)
        self.assertTrue(ok, err)
        self.assertIn("থাম্বনেইল পাঠানো হয়েছে", note)
        self.assertNotIn("বসানো হয়েছে", note)

        def get_preferred(url, params=None, **kw):
            if str(url).endswith("/thumbnails"):
                return FakeResponse(200, {"data": [{"is_preferred": True}]})
            return _status()

        ok, _url, err, note, _state = self._publish(
            self._upload_post([]), get_preferred, meta)
        self.assertTrue(ok, err)
        self.assertIn("থাম্বনেইল বসানো হয়েছে (Facebook-এ যাচাই করা)", note)

    # -- 7. permalink fallback labelled ---------------------------------------
    def test_missing_permalink_fallback_labelled(self):
        ok, url, err, note, state = self._publish(
            self._upload_post([]),
            lambda url_, params=None, **kw: _status("ready", True, None))
        self.assertTrue(ok, err)
        self.assertEqual(state, "sent")
        self.assertEqual(url, "https://www.facebook.com/123456789")
        self.assertIn("বানানো লিংক", note)

    # -- 8. history page badge + rescue button ---------------------------------
    def test_history_page_shows_processing_badge_and_rescue_button(self):
        self._history_entry("processing_unknown", False, "deferred")
        self._login()
        page = self.client.get("/admin/social/history").get_data(as_text=True)
        self.assertIn("প্রসেস হচ্ছে — নিশ্চিত নয়", page)
        self.assertIn("অবস্থা যাচাই করুন", page)
        self.assertIn("আবার আপলোড হবে না", page)


if __name__ == "__main__":
    unittest.main()
