#!/usr/bin/env python3
"""Mocked tests for SOCIAL_ADVANCED_POST_V1 (no network, dummy tokens)."""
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
JOB_ID = "e" * 32
VIDEO_NAME = "product_ad_" + JOB_ID + ".mp4"
DHAKA = ZoneInfo("Asia/Dhaka")
STATE_FILES = (
    ".api_quotas.json", ".api_usage.json", ".social_accounts.json",
    ".scheduled_posts.json", ".caption_templates.json", ".post_history.json",
    ".post_drafts.json", ".post_insights_cache.json",
    ".live_keys.json", ".live_sessions.json",
)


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


class SocialAdvancedTests(unittest.TestCase):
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
        (ROOT / "output" / VIDEO_NAME).write_bytes(
            b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2000)
        self.app._AD_VIDEO_JOBS.clear()
        self.app._AD_VIDEO_JOBS[JOB_ID] = {
            "status": "done", "progress": 100, "stage": "done", "error": "",
            "created_at": time.time(), "updated_at": time.time(),
            "want_video": True, "video": VIDEO_NAME,
            "product": {
                "title": "Rechargeable Food Chopper",
                "url": "https://goince.com/product/9",
                "image_url": "https://example.com/chopper.jpg",
            },
            "scenes": [("HOOK", "দারুণ"), ("PRODUCT", "ভালো"),
                       ("DETAILS", "বিস্তারিত"), ("PRICE", "দাম"),
                       ("CTA", "অর্ডার করুন")],
        }

    def tearDown(self):
        self._fb_get_patcher.stop()
        self.app._AD_VIDEO_JOBS.clear()
        for name in STATE_FILES + (".env", ".api_keys.json",
                                   ".admin_auth.json", ".admin_settings.json"):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
        shutil.rmtree(ROOT / ".scheduled_thumbs", ignore_errors=True)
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

    def _csrf(self, path="/admin/social/post"):
        page = self.client.get(path)
        return re.search(r'name="csrf_token" value="([^"]+)"',
                         page.get_data(as_text=True)).group(1)

    def _seed(self, accounts):
        path = ROOT / ".social_accounts.json"
        path.write_text(json.dumps({"clients": {}, "accounts": accounts},
                                   ensure_ascii=False), encoding="utf-8")
        os.chmod(path, 0o600)

    def _fb(self):
        return {"id": "facebook:111", "platform": "facebook",
                "label": "Goince", "remote_id": "111",
                "access_token": "PAGE-TOKEN-DUMMY-1111",
                "expires_at": None, "extra": {}}

    def test_draft_crud_route_and_resume(self):
        self._login()
        self._seed([self._fb()])
        csrf = self._csrf()
        payload = {
            "video": VIDEO_NAME, "caption": "ড্রাফট ক্যাপশন",
            "accounts": ["facebook:111"],
            "fields": {"fb_description": "Facebook লেখা"},
            "thumb_source": "photo", "cover_ms": 1200,
            "post_mode": "schedule", "schedule_at": "2026-12-20T21:00",
            "first_comment_enabled": True,
            "first_comment_text": "আজই অর্ডার করুন: https://goince.com/product/9 — সারা দেশে ক্যাশ অন ডেলিভারি",
            "access_token": "SHOULD-NOT-SAVE",
        }
        resp = self.client.post("/admin/social/post/drafts", data={
            "csrf_token": csrf, "action": "save",
            "payload": json.dumps(payload, ensure_ascii=False)})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        draft_id = data["draft"]["id"]
        raw = (ROOT / ".post_drafts.json").read_text(encoding="utf-8")
        self.assertNotIn("SHOULD-NOT-SAVE", raw)
        self.assertEqual(
            oct(os.stat(ROOT / ".post_drafts.json").st_mode & 0o777), "0o600")
        page = self.client.get(
            "/admin/social/post?draft=" + draft_id).get_data(as_text=True)
        self.assertIn("ড্রাফট ক্যাপশন", page)
        self.assertIn("আজই অর্ডার করুন", page)
        self.assertIn("আমার ড্রাফট", page)
        resp = self.client.post("/admin/social/post/drafts", data={
            "csrf_token": csrf, "action": "delete", "draft_id": draft_id})
        self.assertTrue(resp.get_json()["ok"])
        self.assertEqual(self.app._post_drafts(), [])

    def test_hashtag_suggestions(self):
        tags = self.app._hashtag_suggestions(
            "Rechargeable Food Chopper", "রান্নাঘরের কাজ সহজ")
        self.assertIn("#foodchopper", tags)
        self.assertIn("#rechargeable", tags)
        self.assertIn("#goince", tags)
        self.assertLessEqual(len(tags), 12)
        self.assertEqual(len(tags), len({t.lower() for t in tags}))

    def test_best_time_general_and_history(self):
        now = datetime(2026, 12, 19, 12, 0, tzinfo=DHAKA)
        general = self.app._best_time_suggestion(now)
        self.assertEqual(general["source"], "general")
        self.assertIn("সাধারণ পরামর্শ", general["source_text"])
        self.assertEqual(general["peak_hour"], 21)
        self.assertTrue(general["slots"])
        cache = {"updated_at": time.time(), "entries": {}}
        for i, hour in enumerate((20, 20, 21)):
            created = datetime(2026, 12, 18, hour, 0, tzinfo=DHAKA).timestamp()
            cache["entries"][str(i)] = {
                "created_at": created, "stats": {"views": 100 + i}}
        self.app._insights_save(cache)
        history = self.app._best_time_suggestion(now)
        self.assertEqual(history["source"], "history")
        self.assertEqual(history["peak_hour"], 20)

    def test_first_comment_facebook_pin_and_failure(self):
        acct = self._fb()
        result = {"url": "https://facebook.com/999", "remote_id": "999"}
        calls = []

        def fake_post(url, data=None, **kw):
            calls.append((url, data or {}))
            if url.endswith("/999/comments"):
                return FakeResponse(200, {"id": "COMMENT1"})
            return FakeResponse(200, {"success": True})

        with mock.patch.object(self.app.requests, "post", fake_post):
            out = self.app._social_first_comment(
                acct, result,
                {"enabled": True,
                 "text": "আজই অর্ডার করুন: https://goince.com/product/9 — ক্যাশ অন ডেলিভারি"},
                {})
        self.assertEqual(out["status"], "pinned")
        self.assertEqual(len(calls), 2)
        self.assertIn("আজই অর্ডার করুন", calls[0][1]["message"])
        self.assertIn("ক্যাশ অন ডেলিভারি", calls[0][1]["message"])

        def fail_post(url, data=None, **kw):
            return FakeResponse(400, {"error": {"message": "permission denied"}})

        with mock.patch.object(self.app.requests, "post", fail_post):
            out = self.app._social_first_comment(
                acct, result, {"enabled": True, "text": "অর্ডার করুন"}, {})
        self.assertEqual(out["status"], "failed")
        self.assertIn("পোস্ট হয়ে গেছে", out["message"])
        unsupported = self.app._social_first_comment(
            {"platform": "instagram", "access_token": "DUMMY"}, result,
            {"enabled": True, "text": "অর্ডার করুন"}, {})
        self.assertEqual(unsupported["status"], "unsupported")

    def test_post_now_first_comment_does_not_block(self):
        self._login()
        self._seed([self._fb()])
        calls = []

        def fake_post(url, data=None, files=None, **kw):
            calls.append(url)
            if "/comments" in url:
                return FakeResponse(400, {"error": {"message": "no comment permission"}})
            return FakeResponse(200, {"id": "FBVID9"})

        csrf = self._csrf()
        with mock.patch.object(self.app.requests, "post", fake_post):
            resp = self.client.post("/admin/social/post", data={
                "csrf_token": csrf, "video": VIDEO_NAME,
                "caption": "ক্যাপশন", "accounts": ["facebook:111"],
                "post_mode": "now", "thumb_source": "frame",
                "first_comment_enabled": "1",
                "first_comment_text": "আজই অর্ডার করুন: https://goince.com/product/9 — ক্যাশ অন ডেলিভারি",
            })
        page = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("প্রথম কমেন্ট বসানো যায়নি", page)
        history = self.app._post_history()
        self.assertEqual(history[0]["results"][0]["first_comment"]["status"],
                         "failed")
        self.assertTrue(history[0]["results"][0]["ok"])

    def test_insights_parsers_refresh_and_honest_unavailable(self):
        fb = self.app._insights_parse_facebook(
            {"data": [
                {"name": "total_video_views", "values": [{"value": 321}]},
                {"name": "total_video_reactions_by_type_total",
                 "values": [{"value": {"like": 10, "love": 2}}]},
            ]},
            {"likes": {"summary": {"total_count": 12}},
             "comments": {"summary": {"total_count": 3}},
             "shares": {"count": 1}})
        self.assertEqual(fb["views"], 321)
        self.assertEqual(fb["likes"], 12)
        self.assertEqual(fb["comments"], 3)
        yt = self.app._insights_parse_youtube({"items": [{"statistics": {
            "viewCount": "44", "likeCount": "5", "commentCount": "2"}}]})
        self.assertEqual(yt, {"views": 44, "likes": 5, "comments": 2,
                              "shares": None})
        self._seed([self._fb()])
        self.app._post_history_record(VIDEO_NAME, "ক্যাপশন", [{
            "account_id": "facebook:111", "platform_key": "facebook",
            "platform": "Facebook Page", "label": "Goince", "ok": True,
            "url": "https://facebook.com/999", "remote_id": "999",
            "error": None}])

        def fake_get(url, params=None, headers=None, **kw):
            if url.endswith("/video_insights"):
                return FakeResponse(200, {"data": [
                    {"name": "total_video_views",
                     "values": [{"value": 321}]}]})
            return FakeResponse(200, {
                "likes": {"summary": {"total_count": 12}},
                "comments": {"summary": {"total_count": 3}}})

        with mock.patch.object(self.app.requests, "get", fake_get):
            updated, unavailable, _msg = self.app._insights_refresh()
        self.assertEqual((updated, unavailable), (1, 0))
        summary = self.app._insights_summary()
        self.assertTrue(summary["has_data"])
        self.assertEqual(summary["totals"]["views"], 321)
        self.assertEqual(summary["best"]["views"], 321)

        def denied_get(url, params=None, headers=None, **kw):
            return FakeResponse(403, {"error": {"message": "permission denied"}})

        with mock.patch.object(self.app.requests, "get", denied_get):
            updated, unavailable, _msg = self.app._insights_refresh()
        self.assertEqual((updated, unavailable), (0, 1))
        summary = self.app._insights_summary()
        self.assertFalse(summary["has_data"])
        self.assertIsNone(summary["totals"]["views"])
        self.assertIn("তথ্য পাওয়া যায়নি", summary["recent"][0]["error"])

    def test_calendar_grouping(self):
        self._seed([self._fb()])
        now = datetime.now(DHAKA)
        when = now + timedelta(days=1)
        when = when.replace(hour=21, minute=0, second=0, microsecond=0)
        self.app._schedule_create(
            VIDEO_NAME, ["facebook:111"], "ক্যাপশন", {}, "frame", 0,
            "https://example.com/chopper.jpg", when.timestamp(),
            account_labels={"facebook:111": "Goince"},
            first_comment={"enabled": True, "text": "অর্ডার করুন"})
        calendar = self.app._post_calendar(now)
        self.assertEqual(len(calendar), 7)
        self.assertTrue(calendar[0]["today"])
        self.assertEqual(len(calendar[1]["posts"]), 1)
        self.assertEqual(calendar[1]["posts"][0]["accounts"][0]["platform"],
                         "facebook")
        self.assertIn("schedule_date=", calendar[1]["add_url"])

    def test_advanced_page_sections_and_first_comment_text_memory(self):
        self._login()
        self._seed([self._fb()])
        page = self.client.get(
            "/admin/social/post?video=" + VIDEO_NAME).get_data(as_text=True)
        for text in (
                "সেরা সময়ের সাজেশন", "প্রথম কমেন্টে অর্ডার লিংক",
                "পোস্টের ফলাফল", "এই সপ্তাহের ক্যালেন্ডার",
                "আমার ড্রাফট", "হ্যাশট্যাগ সাজেশন",
                "অর্ডার করুন: https://goince.com/product/9 — ক্যাশ অন ডেলিভারি",
                "goince_first_comment_template",
                "লিংকের আগে/পরে নিজের লেখা",
                "পিন করা প্রথম কমেন্ট", "তথ্য পাওয়া যায়নি"):
            self.assertIn(text, page)
        self.assertNotIn("@@BLOCK_", page)


if __name__ == "__main__":
    unittest.main()
