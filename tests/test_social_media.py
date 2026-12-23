#!/usr/bin/env python3
"""Mocked tests for SOCIAL_MEDIA_POSTING_V1 (no network, dummy tokens only).

Proves, with mocked HTTP:
- sidebar shows "সোশ্যাল মিডিয়া"; /admin/social and /admin/social/post
  load logged-in (200) and redirect anonymous users to /admin/login,
- OAuth code exchange saves accounts (Facebook Page, Instagram via Page,
  TikTok, YouTube channel) and masks tokens (full token never in HTML),
- per-platform video upload call shape (URL + required fields) and the
  returned post URL on success,
- expired token -> clear "reconnect" error, not a crash; YouTube refresh
  token flow mints a new access token and the post then succeeds,
- post page lists connected accounts and prefills the caption from the
  job's own CTA scene text; the Jobs page carries a Post link.
Run:  PYTHONPATH=/tmp/pylibs python3 -m unittest tests.test_social_media -v
from the app root, in a scratch copy (never the live repo copy).
No real account or key is used anywhere here.
"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

JOB_ID = "a" * 32
VIDEO_NAME = "product_ad_" + JOB_ID + ".mp4"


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


class SocialMediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module
        cls.client = app_module.app.test_client()

    def setUp(self):
        self._fb_get_patcher = mock.patch.object(
            self.app.requests, "get", side_effect=_fb_ready_get)
        self._fb_get_patcher.start()
        for name in (".api_quotas.json", ".api_usage.json", ".social_accounts.json", ".post_history.json",
                     ".caption_templates.json"):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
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
                     ".admin_settings.json", ".social_accounts.json", ".post_history.json",
                     ".caption_templates.json"):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
        try:
            self.video_path.unlink()
        except OSError:
            pass
        # FACEBOOK_TOKEN_PASTE_V1: staged page-picker temp files.
        for p in Path(tempfile.gettempdir()).glob("goince-social-paste-*.json"):
            try:
                p.unlink()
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

    def _admin_csrf(self, path="/admin/social"):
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

    def _seed_clients(self):
        return {
            "facebook": {"client_id": "FB-CLIENT-ID", "client_secret": "FB-CLIENT-SECRET-DUMMY"},
            "tiktok": {"client_id": "TT-CLIENT-KEY", "client_secret": "TT-CLIENT-SECRET-DUMMY"},
            "youtube": {"client_id": "YT-CLIENT-ID", "client_secret": "YT-CLIENT-SECRET-DUMMY"},
        }

    def _start_oauth(self, platform):
        """Prime the session state the callback checks, like /connect does."""
        with self.client.session_transaction() as sess:
            sess["_social_oauth_state"] = {
                "platform": platform, "state": "STATE-DUMMY",
                # TIKTOK_PKCE_V1: connect stores a verifier for TikTok.
                "code_verifier": "v" * 64 if platform == "tiktok" else ""}

    # -- pages / auth ------------------------------------------------------
    def test_sidebar_and_pages_logged_in_anon_redirect(self):
        self._login()
        page = self.client.get("/admin")
        self.assertEqual(page.status_code, 200)
        self.assertIn("সোশ্যাল মিডিয়া", page.get_data(as_text=True))
        for path in ("/admin/social", "/admin/social/post"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, path)
        anon = self.app.app.test_client()
        for path in ("/admin/social", "/admin/social/post"):
            resp = anon.get(path, follow_redirects=False)
            self.assertEqual(resp.status_code, 302, path)
            self.assertIn("/admin/login", resp.headers.get("Location", ""))

    def test_job_page_carries_post_link_and_post_prefills_caption(self):
        self._login()
        jobs = self.client.get("/admin/jobs")
        html = jobs.get_data(as_text=True)
        self.assertIn("/admin/social/post?job_id=" + JOB_ID, html)
        post = self.client.get("/admin/social/post?job_id=" + JOB_ID)
        self.assertEqual(post.status_code, 200)
        html = post.get_data(as_text=True)
        self.assertIn(VIDEO_NAME, html)
        self.assertIn("এখনই অর্ডার করুন", html)  # CTA scene text, user's own words
        self.assertIn("Test Product", html)

    def test_csrf_required_on_social_post(self):
        self._login()
        resp = self.client.post("/admin/social", data={"action": "save_client"})
        self.assertEqual(resp.status_code, 400)

    # -- storage / masking --------------------------------------------------
    def test_save_client_masks_and_chmods(self):
        self._login()
        csrf = self._admin_csrf()
        resp = self.client.post("/admin/social", data={
            "csrf_token": csrf, "action": "save_client", "platform": "facebook",
            "client_id": "FB-CLIENT-ID-1234", "client_secret": "SECRET-DUMMY-5678",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("••••••1234", html)
        self.assertNotIn("SECRET-DUMMY-5678", html)
        self.assertNotIn("FB-CLIENT-ID-1234", html)
        saved = json.loads((ROOT / ".social_accounts.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["clients"]["facebook"]["client_id"], "FB-CLIENT-ID-1234")
        self.assertEqual(oct((ROOT / ".social_accounts.json").stat().st_mode & 0o777), "0o600")

    def test_telegram_save_tests_bot_and_masks_token(self):
        self._login()
        csrf = self._admin_csrf()
        with mock.patch.object(self.app.requests, "get",
                               return_value=FakeResponse(200, {"ok": True, "result": {"username": "goincebot"}})):
            resp = self.client.post("/admin/social", data={
                "csrf_token": csrf, "action": "save_telegram",
                "bot_token": "123456:ABCDEF-DUMMY-TOKEN-1234567890",
                "chat_id": "@goince",
            }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Telegram", html)
        self.assertNotIn("123456:ABCDEF-DUMMY-TOKEN-1234567890", html)
        saved = json.loads((ROOT / ".social_accounts.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["accounts"][0]["platform"], "telegram")
        self.assertEqual(saved["accounts"][0]["extra"]["chat_id"], "@goince")

    # -- OAuth callbacks (mocked) -------------------------------------------
    def test_facebook_callback_saves_pages(self):
        self._login()
        self._seed([], self._seed_clients())
        self._start_oauth("facebook")

        def fake_get(url, params=None, **kw):
            if "oauth/access_token" in url and params.get("grant_type") == "fb_exchange_token":
                return FakeResponse(200, {"access_token": "LONG-USER-TOKEN-DUMMY", "expires_in": 5000000})
            if "oauth/access_token" in url:
                return FakeResponse(200, {"access_token": "SHORT-USER-TOKEN-DUMMY", "expires_in": 3600})
            if "/me/accounts" in url:
                return FakeResponse(200, {"data": [
                    {"id": "111", "name": "Goince", "access_token": "PAGE-TOKEN-DUMMY-1111"},
                    {"id": "222", "name": "Other", "access_token": "PAGE-TOKEN-DUMMY-2222"}]})
            raise AssertionError("unexpected GET " + url)

        with mock.patch.object(self.app.requests, "get", side_effect=fake_get):
            resp = self.client.get("/admin/social/callback/facebook?code=CODE-DUMMY&state=STATE-DUMMY",
                                   follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        saved = json.loads((ROOT / ".social_accounts.json").read_text(encoding="utf-8"))
        self.assertEqual(len(saved["accounts"]), 2)
        self.assertEqual(saved["accounts"][0]["id"], "facebook:111")
        self.assertEqual(saved["accounts"][0]["label"], "Goince")
        self.assertNotIn("PAGE-TOKEN-DUMMY-1111", resp.get_data(as_text=True))

    def test_instagram_callback_saves_linked_ig_account(self):
        self._login()
        self._seed([], self._seed_clients())
        self._start_oauth("instagram")

        def fake_get(url, params=None, **kw):
            if "oauth/access_token" in url:
                return FakeResponse(200, {"access_token": "USER-TOKEN-DUMMY", "expires_in": 3600})
            if "/me/accounts" in url:
                return FakeResponse(200, {"data": [
                    {"id": "111", "name": "Goince", "access_token": "PAGE-TOKEN-DUMMY-1111"}]})
            if "/111" in url:
                return FakeResponse(200, {"instagram_business_account": {"id": "999", "username": "goince"}})
            raise AssertionError("unexpected GET " + url)

        with mock.patch.object(self.app.requests, "get", side_effect=fake_get):
            resp = self.client.get("/admin/social/callback/instagram?code=CODE-DUMMY&state=STATE-DUMMY",
                                   follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        saved = json.loads((ROOT / ".social_accounts.json").read_text(encoding="utf-8"))
        self.assertEqual(len(saved["accounts"]), 1)
        self.assertEqual(saved["accounts"][0]["id"], "instagram:999")
        self.assertEqual(saved["accounts"][0]["label"], "@goince")

    def test_tiktok_and_youtube_callbacks(self):
        self._login()
        self._seed([], self._seed_clients())
        self._start_oauth("tiktok")
        with mock.patch.object(self.app.requests, "post", return_value=FakeResponse(200, {
                "data": {"access_token": "TT-ACCESS-DUMMY", "refresh_token": "TT-REFRESH-DUMMY",
                         "expires_in": 86400, "open_id": "tt-open-1", "scope": "video.upload"}})), \
             mock.patch.object(self.app.requests, "get", return_value=FakeResponse(200, {
                "data": {"user": {"open_id": "tt-open-1", "display_name": "Goince TT"}}})):
            resp = self.client.get("/admin/social/callback/tiktok?code=CODE-DUMMY&state=STATE-DUMMY",
                                   follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        saved = json.loads((ROOT / ".social_accounts.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["accounts"][0]["id"], "tiktok:tt-open-1")

        self._start_oauth("youtube")
        with mock.patch.object(self.app.requests, "post", return_value=FakeResponse(200, {
                "access_token": "YT-ACCESS-DUMMY", "refresh_token": "YT-REFRESH-DUMMY",
                "expires_in": 3600})), \
             mock.patch.object(self.app.requests, "get", return_value=FakeResponse(200, {
                "items": [{"id": "UC123", "snippet": {"title": "Goince Channel"}}]})):
            resp = self.client.get("/admin/social/callback/youtube?code=CODE-DUMMY&state=STATE-DUMMY",
                                   follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        saved = json.loads((ROOT / ".social_accounts.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["accounts"][1]["id"], "youtube:UC123")

    def test_callback_state_mismatch_rejected(self):
        self._login()
        self._seed([], self._seed_clients())
        with self.client.session_transaction() as sess:
            sess["_social_oauth_state"] = {"platform": "facebook", "state": "OTHER-STATE"}
        resp = self.client.get("/admin/social/callback/facebook?code=X&state=STATE-DUMMY",
                               follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("state মেলেনি", resp.get_data(as_text=True))

    # -- publishing (mocked) -------------------------------------------------
    def _post_video(self, account_ids, caption="Test Product\n\nএখনই অর্ডার করুন", extra=None):
        csrf = self._admin_csrf("/admin/social/post")
        data = {
            "csrf_token": csrf, "video": VIDEO_NAME,
            "caption": caption, "accounts": account_ids,
        }
        if extra:
            data.update(extra)
        return self.client.post("/admin/social/post", data=data, follow_redirects=True)

    def _all_accounts(self):
        return [
            {"id": "facebook:111", "platform": "facebook", "label": "Goince",
             "remote_id": "111", "access_token": "PAGE-TOKEN-DUMMY-1111",
             "expires_at": None, "extra": {}},
            {"id": "instagram:999", "platform": "instagram", "label": "@goince",
             "remote_id": "999", "access_token": "PAGE-TOKEN-DUMMY-1111",
             "expires_at": None, "extra": {}},
            {"id": "tiktok:tt-open-1", "platform": "tiktok", "label": "Goince TT",
             "remote_id": "tt-open-1", "access_token": "TT-ACCESS-DUMMY",
             "refresh_token": "TT-REFRESH-DUMMY",
             "expires_at": time.time() + 3600, "extra": {}},
            {"id": "youtube:UC123", "platform": "youtube", "label": "Goince Channel",
             "remote_id": "UC123", "access_token": "YT-ACCESS-DUMMY",
             "refresh_token": "YT-REFRESH-DUMMY",
             "expires_at": time.time() + 3600, "extra": {}},
            {"id": "telegram:@goince", "platform": "telegram", "label": "Telegram @goince",
             "remote_id": "@goince", "access_token": "123456:ABCDEF-DUMMY-TOKEN-1234567890",
             "expires_at": None, "extra": {"chat_id": "@goince"}},
        ]

    def _tiny_jpeg(self):
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (64, 36), "red").save(buf, "JPEG")
        return buf.getvalue()

    def test_publish_facebook_call_shape(self):
        self._login()
        self._seed([{"id": "facebook:111", "platform": "facebook", "label": "Goince",
                     "remote_id": "111", "access_token": "PAGE-TOKEN-DUMMY-1111",
                     "expires_at": None, "extra": {}}])
        calls = []

        def fake_post(url, data=None, files=None, **kw):
            calls.append({"url": url, "data": data, "files": list((files or {}).keys())})
            return FakeResponse(200, {"id": "FBVID1"})

        with mock.patch.object(self.app.requests, "post", side_effect=fake_post):
            resp = self._post_video(["facebook:111"])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["url"].startswith("https://graph-video.facebook.com/v21.0/111/videos"))
        self.assertEqual(calls[0]["files"], ["source"])
        self.assertEqual(calls[0]["data"]["description"], "Test Product\n\nএখনই অর্ডার করুন")
        self.assertIn("https://www.facebook.com/FBVID1", resp.get_data(as_text=True))

    def test_publish_instagram_resumable_flow(self):
        self._login()
        self._seed([{"id": "instagram:999", "platform": "instagram", "label": "@goince",
                     "remote_id": "999", "access_token": "PAGE-TOKEN-DUMMY-1111",
                     "expires_at": None, "extra": {}}])
        posts, puts, gets = [], [], []

        def fake_post(url, data=None, **kw):
            posts.append(url)
            if url.endswith("/media"):
                return FakeResponse(200, {"id": "CONT1", "uri": "https://rupload.facebook.com/ig-api-upload/v21.0/CONT1"})
            if url.endswith("/media_publish"):
                return FakeResponse(200, {"id": "MEDIA1"})
            raise AssertionError("unexpected POST " + url)

        def fake_put(url, data=None, headers=None, **kw):
            puts.append({"url": url, "headers": headers, "bytes": len(data or b"")})
            return FakeResponse(200, {"success": True})

        def fake_get(url, params=None, **kw):
            gets.append(url)
            if (params or {}).get("fields") == "status_code":
                return FakeResponse(200, {"status_code": "FINISHED"})
            if (params or {}).get("fields") == "permalink":
                return FakeResponse(200, {"permalink": "https://www.instagram.com/p/MEDIA1/"})
            raise AssertionError("unexpected GET " + url)

        with mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
             mock.patch.object(self.app.requests, "put", side_effect=fake_put), \
             mock.patch.object(self.app.requests, "get", side_effect=fake_get), \
             mock.patch("time.sleep", return_value=None):
            resp = self._post_video(["instagram:999"])
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(any(u.endswith("/999/media") for u in posts))
        self.assertEqual(len(puts), 1)
        self.assertTrue(puts[0]["url"].startswith("https://rupload.facebook.com/"))
        self.assertEqual(puts[0]["headers"]["offset"], "0")
        self.assertIn("https://www.instagram.com/p/MEDIA1/", resp.get_data(as_text=True))

    def test_publish_tiktok_chunked_flow(self):
        self._login()
        self._seed([{"id": "tiktok:tt-open-1", "platform": "tiktok", "label": "Goince TT",
                     "remote_id": "tt-open-1", "access_token": "TT-ACCESS-DUMMY",
                     "refresh_token": "TT-REFRESH-DUMMY",
                     "expires_at": time.time() + 3600, "extra": {}}])
        posts, puts = [], []

        def fake_post(url, headers=None, json=None, **kw):
            posts.append(url)
            if "creator_info" in url:
                return FakeResponse(200, {"data": {}})
            if "video/init" in url:
                self.assertEqual(json["source_info"]["source"], "FILE_UPLOAD")
                return FakeResponse(200, {"data": {
                    "publish_id": "PUB1",
                    "upload_url": "https://open-upload.tiktokapis.com/video/upload/?upload_id=1"}})
            if "status/fetch" in url:
                return FakeResponse(200, {"data": {"status": "PUBLISH_COMPLETE",
                                                   "share_url": "https://www.tiktok.com/@goince/video/123"}})
            raise AssertionError("unexpected POST " + url)

        def fake_put(url, data=None, headers=None, **kw):
            puts.append({"url": url, "range": headers.get("Content-Range")})
            return FakeResponse(201, {})

        with mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
             mock.patch.object(self.app.requests, "put", side_effect=fake_put), \
             mock.patch("time.sleep", return_value=None):
            resp = self._post_video(["tiktok:tt-open-1"], extra={"tt_mode": "direct"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(puts), 1)  # small dummy file = one chunk
        self.assertTrue(puts[0]["range"].startswith("bytes 0-"))
        self.assertIn("https://www.tiktok.com/@goince/video/123", resp.get_data(as_text=True))

    def test_publish_youtube_resumable_flow(self):
        self._login()
        self._seed([{"id": "youtube:UC123", "platform": "youtube", "label": "Goince Channel",
                     "remote_id": "UC123", "access_token": "YT-ACCESS-DUMMY",
                     "refresh_token": "YT-REFRESH-DUMMY",
                     "expires_at": time.time() + 3600, "extra": {}}],
                   self._seed_clients())

        def fake_post(url, headers=None, json=None, **kw):
            if "upload/youtube" in url:
                self.assertIn("uploadType=resumable", url)
                self.assertEqual(json["snippet"]["title"], "Test Product")
                return FakeResponse(200, {}, headers={"Location": "https://upload.example/session/1"})
            raise AssertionError("unexpected POST " + url)

        with mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
             mock.patch.object(self.app.requests, "put",
                               return_value=FakeResponse(200, {"id": "YTVID1"})):
            resp = self._post_video(["youtube:UC123"])
        self.assertEqual(resp.status_code, 200)
        self.assertIn("https://www.youtube.com/watch?v=YTVID1", resp.get_data(as_text=True))

    def test_publish_telegram(self):
        self._login()
        self._seed([{"id": "telegram:@goince", "platform": "telegram", "label": "Telegram @goince",
                     "remote_id": "@goince", "access_token": "123456:ABCDEF-DUMMY-TOKEN-1234567890",
                     "expires_at": None, "extra": {"chat_id": "@goince"}}])
        calls = []

        def fake_post(url, data=None, files=None, **kw):
            calls.append({"url": url, "data": data, "files": list((files or {}).keys())})
            return FakeResponse(200, {"ok": True, "result": {"message_id": 7}})

        with mock.patch.object(self.app.requests, "post", side_effect=fake_post):
            resp = self._post_video(["telegram:@goince"])
        self.assertEqual(resp.status_code, 200)
        self.assertIn("sendVideo", calls[0]["url"])
        self.assertEqual(calls[0]["data"]["chat_id"], "@goince")
        self.assertIn("https://t.me/goince/7", resp.get_data(as_text=True))

    def test_expired_token_clear_error_no_crash(self):
        self._login()
        self._seed([{"id": "youtube:UC123", "platform": "youtube", "label": "Goince Channel",
                     "remote_id": "UC123", "access_token": "YT-OLD-DUMMY",
                     "refresh_token": "", "expires_at": time.time() - 10, "extra": {}}])
        resp = self._post_video(["youtube:UC123"])
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("মেয়াদ শেষ", html)
        self.assertIn("Reconnect", html)

    def test_youtube_refresh_then_post_succeeds(self):
        self._login()
        self._seed([{"id": "youtube:UC123", "platform": "youtube", "label": "Goince Channel",
                     "remote_id": "UC123", "access_token": "YT-OLD-DUMMY",
                     "refresh_token": "YT-REFRESH-DUMMY",
                     "expires_at": time.time() - 10, "extra": {}}],
                   self._seed_clients())

        def fake_post(url, data=None, headers=None, json=None, **kw):
            if "oauth2.googleapis.com/token" in url:
                self.assertEqual(data["grant_type"], "refresh_token")
                return FakeResponse(200, {"access_token": "YT-NEW-DUMMY", "expires_in": 3600})
            if "upload/youtube" in url:
                self.assertEqual(headers["Authorization"], "Bearer YT-NEW-DUMMY")
                return FakeResponse(200, {}, headers={"Location": "https://upload.example/session/1"})
            raise AssertionError("unexpected POST " + url)

        with mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
             mock.patch.object(self.app.requests, "put",
                               return_value=FakeResponse(200, {"id": "YTVID2"})):
            resp = self._post_video(["youtube:UC123"])
        self.assertEqual(resp.status_code, 200)
        self.assertIn("https://www.youtube.com/watch?v=YTVID2", resp.get_data(as_text=True))
        saved = json.loads((ROOT / ".social_accounts.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["accounts"][0]["access_token"], "YT-NEW-DUMMY")

    def test_provider_error_shown_exactly(self):
        self._login()
        self._seed([{"id": "facebook:111", "platform": "facebook", "label": "Goince",
                     "remote_id": "111", "access_token": "PAGE-TOKEN-DUMMY-1111",
                     "expires_at": None, "extra": {}}])
        with mock.patch.object(self.app.requests, "post", return_value=FakeResponse(
                400, {"error": {"message": "Invalid OAuth access token.", "code": 190}})):
            resp = self._post_video(["facebook:111"])
        html = resp.get_data(as_text=True)
        self.assertIn("Invalid OAuth access token.", html)
        self.assertIn("(code 190)", html)

    def test_post_page_lists_connected_accounts(self):
        self._login()
        self._seed([
            {"id": "facebook:111", "platform": "facebook", "label": "Goince",
             "remote_id": "111", "access_token": "PAGE-TOKEN-DUMMY-1111",
             "expires_at": None, "extra": {}},
            {"id": "telegram:@goince", "platform": "telegram", "label": "Telegram @goince",
             "remote_id": "@goince", "access_token": "123456:ABCDEF-DUMMY-TOKEN-1234567890",
             "expires_at": None, "extra": {"chat_id": "@goince"}},
        ])
        page = self.client.get("/admin/social/post")
        html = page.get_data(as_text=True)
        self.assertIn("Goince", html)
        self.assertIn("Telegram @goince", html)
        self.assertNotIn("PAGE-TOKEN-DUMMY-1111", html)
        self.assertNotIn("123456:ABCDEF-DUMMY-TOKEN-1234567890", html)
        # ADMIN_UI_FIX_V1: no technical token line on the connect page.
        connect = self.client.get("/admin/social")
        self.assertNotIn("••••••1111", connect.get_data(as_text=True))


    # -- SOCIAL_POST_FIELDS_V1: per-platform fields, preview, thumbnail --
    def test_post_page_per_platform_fields_and_preview_no_accounts(self):
        self._login()
        page = self.client.get("/admin/social/post")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        for field in ("yt_title", "yt_description", "yt_tags", "tt_title",
                      "ig_caption", "fb_description", "tg_caption", "thumb_file"):
            self.assertIn('name="%s"' % field, html)
        for label in ("YouTube", "Instagram", "TikTok", "Facebook", "Telegram"):
            self.assertIn(label, html)
        self.assertIn("প্রিভিউ", html)
        self.assertIn("আগে কানেক্ট করুন", html)  # no accounts yet
        self.assertIn("/admin/social/frame/", html)  # thumbnail JS hook

    def test_post_page_groups_accounts_by_platform(self):
        self._login()
        self._seed([self._all_accounts()[0], self._all_accounts()[4]])
        page = self.client.get("/admin/social/post")
        html = page.get_data(as_text=True)
        self.assertIn("Facebook Page", html)
        self.assertIn("Goince", html)
        self.assertIn("Telegram @goince", html)
        self.assertIn("TikTok", html)
        self.assertIn("আগে কানেক্ট করুন", html)  # platforms with no account

    def test_publish_uses_per_platform_values(self):
        self._login()
        self._seed(self._all_accounts(), self._seed_clients())
        seen = {"fb": None, "ig": None, "tt": None, "yt": None, "tg": None, "thumb": []}

        def fake_post(url, data=None, files=None, headers=None, json=None, **kw):
            if "graph-video.facebook.com" in url:
                seen["fb"] = data
                return FakeResponse(200, {"id": "FBVID9"})
            if url.endswith("/999/media"):
                seen["ig"] = data
                return FakeResponse(200, {"id": "CONT9", "uri": "https://rupload.facebook.com/ig-api-upload/v21.0/CONT9"})
            if url.endswith("/media_publish"):
                return FakeResponse(200, {"id": "MEDIA9"})
            if "creator_info" in url:
                return FakeResponse(200, {"data": {}})
            if "video/init" in url:
                seen["tt"] = json
                return FakeResponse(200, {"data": {
                    "publish_id": "PUB9",
                    "upload_url": "https://open-upload.tiktokapis.com/video/upload/?upload_id=9"}})
            if "status/fetch" in url:
                return FakeResponse(200, {"data": {"status": "PUBLISH_COMPLETE",
                                                   "share_url": "https://www.tiktok.com/@goince/video/999"}})
            if "thumbnails/set" in url:
                seen["thumb"].append(url)
                return FakeResponse(200, {"items": [{"default": {"url": "https://i.ytimg.com/9.jpg"}}]})
            if "upload/youtube" in url:
                seen["yt"] = json
                return FakeResponse(200, {}, headers={"Location": "https://upload.example/session/9"})
            if "sendVideo" in url:
                seen["tg"] = data
                return FakeResponse(200, {"ok": True, "result": {"message_id": 9}})
            raise AssertionError("unexpected POST " + url)

        def fake_put(url, data=None, headers=None, **kw):
            if "rupload.facebook.com" in url:
                return FakeResponse(200, {"success": True})
            if "open-upload.tiktokapis.com" in url:
                return FakeResponse(201, {})
            if "upload.example" in url:
                return FakeResponse(200, {"id": "YTVID9"})
            raise AssertionError("unexpected PUT " + url)

        def fake_get(url, params=None, **kw):
            if (params or {}).get("fields") == "status_code":
                return FakeResponse(200, {"status_code": "FINISHED"})
            if (params or {}).get("fields") == "permalink":
                return FakeResponse(200, {"permalink": "https://www.instagram.com/p/MEDIA9/"})
            if (params or {}).get("fields") == "status,permalink_url,published":
                return _fb_ready_get(url, params)
            raise AssertionError("unexpected GET " + url)

        extra = {
            "yt_title": "YT Title Here", "yt_description": "YT Desc Here",
            "yt_tags": "bag sealer, kitchen",
            "tt_title": "TT Title #fyp", "tt_mode": "direct", "ig_caption": "IG Cap #goince",
            "fb_description": "FB Desc Here", "tg_caption": "TG Cap Here",
        }
        with mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
             mock.patch.object(self.app.requests, "put", side_effect=fake_put), \
             mock.patch.object(self.app.requests, "get", side_effect=fake_get), \
             mock.patch("time.sleep", return_value=None):
            resp = self._post_video([a["id"] for a in self._all_accounts()], extra=extra)
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertEqual(seen["fb"]["description"], "FB Desc Here")
        self.assertEqual(seen["fb"]["title"], "FB Desc Here")
        self.assertEqual(seen["ig"]["caption"], "IG Cap #goince")
        self.assertEqual(seen["tt"]["post_info"]["title"], "TT Title #fyp")
        self.assertEqual(seen["yt"]["snippet"]["title"], "YT Title Here")
        self.assertEqual(seen["yt"]["snippet"]["description"], "YT Desc Here")
        self.assertEqual(seen["yt"]["snippet"]["tags"], ["bag sealer", "kitchen"])
        self.assertEqual(seen["tg"]["caption"], "TG Cap Here")
        self.assertEqual(seen["thumb"], [])  # no thumbnail uploaded -> no thumbnails.set
        for url in ("https://www.facebook.com/FBVID9", "https://www.instagram.com/p/MEDIA9/",
                    "https://www.tiktok.com/@goince/video/999",
                    "https://www.youtube.com/watch?v=YTVID9", "https://t.me/goince/9"):
            self.assertIn(url, html)

    def test_youtube_thumbnail_success_and_failure(self):
        self._login()
        self._seed([self._all_accounts()[3]], self._seed_clients())
        jpeg = self._tiny_jpeg()

        def post_with_thumb(thumb_status, thumb_body):
            csrf = self._admin_csrf("/admin/social/post")
            data = {
                "csrf_token": csrf, "video": VIDEO_NAME,
                "caption": "Test Product\n\nএখনই অর্ডার করুন",
                "accounts": ["youtube:UC123"],
                "yt_title": "YT Title", "yt_description": "YT Desc", "yt_tags": "",
                "tt_title": "", "ig_caption": "", "fb_description": "", "tg_caption": "",
                "thumb_file": (io.BytesIO(jpeg), "thumb.jpg"),
            }

            def fake_post(url, data=None, headers=None, json=None, **kw):
                if "thumbnails/set" in url:
                    self.assertIn("videoId=YTVID9", url)
                    self.assertEqual(headers.get("Content-Type"), "image/jpeg")
                    return FakeResponse(thumb_status, thumb_body)
                if "upload/youtube" in url:
                    return FakeResponse(200, {}, headers={"Location": "https://upload.example/session/9"})
                raise AssertionError("unexpected POST " + url)

            with mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
                 mock.patch.object(self.app.requests, "put",
                                   return_value=FakeResponse(200, {"id": "YTVID9"})):
                return self.client.post("/admin/social/post", data=data,
                                        content_type="multipart/form-data", follow_redirects=True)

        resp = post_with_thumb(200, {"items": [{"default": {"url": "https://i.ytimg.com/9.jpg"}}]})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("https://www.youtube.com/watch?v=YTVID9", resp.get_data(as_text=True))
        self.assertIn("Thumbnail বসানো হয়েছে", resp.get_data(as_text=True))

        # SOCIAL_PRO_V1: same video+account again -> duplicate warning;
        # the test overrides it explicitly.
        (ROOT / ".post_history.json").unlink(missing_ok=True)
        resp = post_with_thumb(403, {"error": {"message": "The channel is not verified.", "code": 403}})
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("https://www.youtube.com/watch?v=YTVID9", html)
        self.assertIn("Thumbnail বসানো যায়নি", html)
        self.assertIn("The channel is not verified.", html)

    def test_limits_enforced_server_side(self):
        self._login()
        self._seed([self._all_accounts()[3]], self._seed_clients())
        with mock.patch.object(self.app.requests, "post",
                               side_effect=AssertionError("must not publish on invalid fields")):
            resp = self._post_video(["youtube:UC123"], extra={"yt_title": "x" * 101})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("১০০ অক্ষর", resp.get_data(as_text=True))
        with mock.patch.object(self.app.requests, "post",
                               side_effect=AssertionError("must not publish on invalid fields")):
            resp = self._post_video(["youtube:UC123"], extra={"tt_title": "y" * 2201})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("২২০০", resp.get_data(as_text=True))

    def test_frame_route(self):
        self._login()
        # The dummy file is not a real video -> ffmpeg cannot read it -> 404.
        resp = self.client.get("/admin/social/frame/" + VIDEO_NAME)
        self.assertEqual(resp.status_code, 404)
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg not available")
        real = ROOT / "output" / VIDEO_NAME
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                        "-i", "color=c=red:s=320x240:d=1",
                        "-pix_fmt", "yuv420p", str(real)],
                       check=True, timeout=60)
        resp = self.client.get("/admin/social/frame/" + VIDEO_NAME)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content_type, "image/jpeg")
        self.assertGreater(len(resp.data), 100)
        bad = self.client.get("/admin/social/frame/not-a-video.mp4")
        self.assertEqual(bad.status_code, 404)
        anon = self.app.app.test_client()
        self.assertEqual(anon.get("/admin/social/frame/" + VIDEO_NAME,
                                  follow_redirects=False).status_code, 302)

    # -- FACEBOOK_TOKEN_PASTE_V1: paste a Meta token, pick Pages --------
    def _paste_fb_token(self, token):
        csrf = self._admin_csrf()
        return self.client.post("/admin/social", data={
            "csrf_token": csrf, "action": "paste_facebook_token", "fb_token": token,
        }, follow_redirects=True)

    def _fb_perms_granted(self, granted):
        return {"data": [{"permission": p, "status": "granted"} for p in granted]}

    def _fb_pages(self):
        return {"data": [
            {"id": "111", "name": "Goince", "access_token": "PAGE-TOKEN-DUMMY-1111"},
            {"id": "222", "name": "Moner Abeg", "access_token": "PAGE-TOKEN-DUMMY-2222"}]}

    def test_fb_token_paste_user_token_pick_and_save(self):
        self._login()
        self._seed([], self._seed_clients())

        def fake_get(url, params=None, **kw):
            if "/me/permissions" in url:
                return FakeResponse(200, self._fb_perms_granted(
                    ["pages_show_list", "pages_read_engagement", "pages_manage_posts"]))
            if "/me/accounts" in url:
                return FakeResponse(200, self._fb_pages())
            if "oauth/access_token" in url:
                self.assertEqual(params.get("grant_type"), "fb_exchange_token")
                return FakeResponse(200, {"access_token": "LONG-USER-TOKEN-DUMMY",
                                          "expires_in": 5000000})
            if url.endswith("/me"):
                return FakeResponse(200, {"id": "USER1", "name": "Donal"})
            if "/debug_token" in url:
                return FakeResponse(200, {"data": {"is_valid": True,
                                                   "app_id": "FB-CLIENT-ID",
                                                   "expires_at": 0}})
            if url.endswith("/111") or url.endswith("/222"):
                return FakeResponse(200, {"id": url.rsplit("/", 1)[-1],
                                          "name": "Page"})
            raise AssertionError("unexpected GET " + url)

        with mock.patch.object(self.app.requests, "get", side_effect=fake_get):
            resp = self._paste_fb_token("USER-TOKEN-DUMMY")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("2টি Page পাওয়া গেছে", html)
        self.assertIn("Goince", html)
        self.assertIn("Moner Abeg", html)
        self.assertIn('name="page_ids"', html)
        self.assertNotIn("USER-TOKEN-DUMMY", html)
        saved = json.loads((ROOT / ".social_accounts.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["accounts"], [])  # nothing saved before picking

        csrf = self._admin_csrf()
        with mock.patch.object(self.app.requests, "get", side_effect=fake_get):
            resp = self.client.post("/admin/social", data={
                "csrf_token": csrf, "action": "save_pasted_pages", "page_ids": ["111"],
            }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("যুক্ত হয়েছে", html)
        self.assertNotIn('name="page_ids"', html)  # picker gone after saving
        saved = json.loads((ROOT / ".social_accounts.json").read_text(encoding="utf-8"))
        self.assertEqual(len(saved["accounts"]), 1)  # only the picked page
        acct = saved["accounts"][0]
        self.assertEqual(acct["id"], "facebook:111")
        self.assertEqual(acct["label"], "Goince")
        self.assertEqual(acct["access_token"], "PAGE-TOKEN-DUMMY-1111")
        self.assertEqual(acct["extra"]["auth_method"], "token")
        self.assertNotIn("PAGE-TOKEN-DUMMY-1111", html)
        self.assertIn("Token দিয়ে যুক্ত", html)
        self.assertNotIn("••••••1111", html)  # no token line (ADMIN_UI_FIX_V1)
        self.assertEqual(list(Path(tempfile.gettempdir()).glob("goince-social-paste-*.json")), [])

    def test_fb_token_paste_page_token_direct(self):
        self._login()
        self._seed([], self._seed_clients())

        def fake_get(url, params=None, **kw):
            if "/me/permissions" in url:
                return FakeResponse(200, self._fb_perms_granted(
                    ["pages_show_list", "pages_read_engagement", "pages_manage_posts"]))
            if "/me/accounts" in url:
                return FakeResponse(400, {"error": {"message": "Unsupported get request.",
                                                    "code": 100}})
            if "oauth/access_token" in url:
                return FakeResponse(200, {"access_token": "LONG-PAGE-TOKEN-DUMMY",
                                          "expires_in": 5000000})
            if url.endswith("/me"):
                return FakeResponse(200, {"id": "111", "name": "Goince"})
            raise AssertionError("unexpected GET " + url)

        with mock.patch.object(self.app.requests, "get", side_effect=fake_get):
            resp = self._paste_fb_token("PAGE-TOKEN-DUMMY-1111")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("যুক্ত হয়েছে", html)
        self.assertNotIn('name="page_ids"', html)  # no picker for a Page token
        saved = json.loads((ROOT / ".social_accounts.json").read_text(encoding="utf-8"))
        self.assertEqual(len(saved["accounts"]), 1)
        acct = saved["accounts"][0]
        self.assertEqual(acct["id"], "facebook:111")
        self.assertEqual(acct["label"], "Goince")
        self.assertEqual(acct["access_token"], "LONG-PAGE-TOKEN-DUMMY")
        self.assertEqual(acct["extra"]["auth_method"], "token")
        self.assertNotIn("PAGE-TOKEN-DUMMY-1111", html)
        self.assertNotIn("LONG-PAGE-TOKEN-DUMMY", html)

    def test_fb_token_paste_invalid_token(self):
        self._login()

        def fake_get(url, params=None, **kw):
            if url.endswith("/me"):
                return FakeResponse(400, {"error": {"message": "Invalid OAuth access token.",
                                                    "code": 190}})
            raise AssertionError("no further call expected, got " + url)

        with mock.patch.object(self.app.requests, "get", side_effect=fake_get):
            resp = self._paste_fb_token("BAD-TOKEN-DUMMY")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Token সঠিক নয়", html)
        self.assertIn("Invalid OAuth access token.", html)
        self.assertFalse((ROOT / ".social_accounts.json").exists())  # nothing saved

    def test_fb_token_paste_missing_permission_refused(self):
        self._login()

        def fake_get(url, params=None, **kw):
            if "/me/permissions" in url:
                return FakeResponse(200, self._fb_perms_granted(
                    ["pages_show_list", "pages_read_engagement"]))
            if url.endswith("/me"):
                return FakeResponse(200, {"id": "USER1", "name": "Donal"})
            raise AssertionError("must refuse before listing pages, got " + url)

        with mock.patch.object(self.app.requests, "get", side_effect=fake_get):
            resp = self._paste_fb_token("USER-TOKEN-DUMMY")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("pages_manage_posts", html)
        self.assertIn("permission নেই", html)
        self.assertFalse((ROOT / ".social_accounts.json").exists())  # nothing saved

    def test_fb_token_pasted_account_posts_video(self):
        self._login()
        self._seed([{"id": "facebook:111", "platform": "facebook", "label": "Goince",
                     "remote_id": "111", "access_token": "PAGE-TOKEN-DUMMY-1111",
                     "expires_at": None,
                     "extra": {"page_name": "Goince", "auth_method": "token"}}])
        calls = []

        def fake_post(url, data=None, files=None, **kw):
            calls.append({"url": url, "data": data, "files": list((files or {}).keys())})
            return FakeResponse(200, {"id": "FBVID1"})

        with mock.patch.object(self.app.requests, "post", side_effect=fake_post):
            resp = self._post_video(["facebook:111"])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["url"].startswith("https://graph-video.facebook.com/v21.0/111/videos"))
        self.assertEqual(calls[0]["files"], ["source"])
        self.assertIn("https://www.facebook.com/FBVID1", resp.get_data(as_text=True))

    def test_connect_page_renders_token_form_and_guide(self):
        self._login()
        self._seed([], self._seed_clients())  # client set -> Connect button shows
        page = self.client.get("/admin/social")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn('name="fb_token"', html)
        self.assertIn("Token দিয়ে যুক্ত করুন", html)
        self.assertIn("Graph API Explorer", html)
        self.assertIn("Goince Video Post", html)
        self.assertIn("HTTPS", html)
        # OAuth Connect is kept, not removed.
        self.assertIn('href="/admin/social/connect/facebook"', html)
        anon = self.app.app.test_client()
        resp = anon.get("/admin/social", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/admin/login", resp.headers.get("Location", ""))

    # -- remove safety (SOCIAL_REMOVE_SAFETY_V1) -------------------------
    def _page_html(self, resp):
        """Response HTML NFC-normalised, so Bangla assertions are not
        sensitive to the file's codepoint spelling."""
        return unicodedata.normalize("NFC", resp.get_data(as_text=True))

    def _bn(self, text):
        return unicodedata.normalize("NFC", text)

    def _fb_token_account(self):
        return {"id": "facebook:111", "platform": "facebook", "label": "Goince",
                "remote_id": "111", "access_token": "PAGE-TOKEN-DUMMY-1111",
                "expires_at": None,
                "extra": {"page_name": "Goince", "auth_method": "token"}}

    def test_remove_account_confirms_points_to_readd_and_keeps_client(self):
        self._login()
        self._seed([self._fb_token_account()], self._seed_clients())
        html = self._page_html(self.client.get("/admin/social"))
        # Confirm dialog names the account and the re-add path, wired to
        # the form's submit (covers Enter-key submits too).
        self.assertIn(self._bn("মুছে ফেলবেন?"), html)
        self.assertIn("Token দিয়ে যুক্ত করুন", html)
        self.assertIn('onsubmit="return confirm(this.dataset.confirm);"', html)
        self.assertIn(self._bn("Client ID/Secret মুছে ফেলবেন?"), html)
        # One-line hint under the Remove button.
        self.assertIn("“মুছুন” চাপলে", html)
        # Status shows how it was connected; full token never leaks.
        self.assertIn("Token দিয়ে যুক্ত", html)
        self.assertNotIn("PAGE-TOKEN-DUMMY-1111", html)
        resp = self.client.post("/admin/social", data={
            "csrf_token": self._admin_csrf(), "action": "remove_account",
            "account_id": "facebook:111"}, follow_redirects=False)
        self.assertEqual(resp.status_code, 200)
        html = self._page_html(resp)
        saved = json.loads((ROOT / ".social_accounts.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["accounts"], [])
        # Client survives a Remove — only the account row is deleted.
        self.assertIn("facebook", saved["clients"])
        # Flash names the re-add path and links straight to the token form.
        self.assertIn(self._bn("মুছে ফেলা হয়েছে"), html)
        self.assertIn("Client ID/Secret বসানোই আছে", html)
        self.assertIn('href="#fb-token-paste"', html)
        self.assertIn("আবার যুক্ত করুন", html)
        # The paste form stays visible after the removal.
        self.assertIn('name="fb_token"', html)

    def test_remove_oauth_account_points_to_platform_form(self):
        self._login()
        self._seed([{"id": "tiktok:abc", "platform": "tiktok", "label": "Test Channel",
                     "remote_id": "abc", "access_token": "TT-TOKEN-DUMMY",
                     "expires_at": time.time() + 3 * 86400, "extra": {}}],
                   self._seed_clients())
        resp = self.client.post("/admin/social", data={
            "csrf_token": self._admin_csrf(), "action": "remove_account",
            "account_id": "tiktok:abc"})
        html = self._page_html(resp)
        self.assertIn('href="#platform-tiktok"', html)
        self.assertIn("আবার যুক্ত করুন", html)
        self.assertIn("Client ID/Secret বসানোই আছে", html)
        # The Connect form stays on the page (client form + Connect link).
        self.assertIn("/admin/social/connect/tiktok", html)
        self.assertIn('name="client_id"', html)

    def test_remove_client_keeps_accounts_and_points_to_readd(self):
        self._login()
        self._seed([self._fb_token_account()], self._seed_clients())
        resp = self.client.post("/admin/social", data={
            "csrf_token": self._admin_csrf(), "action": "remove_client",
            "platform": "facebook"})
        html = self._page_html(resp)
        saved = json.loads((ROOT / ".social_accounts.json").read_text(encoding="utf-8"))
        self.assertEqual(len(saved["accounts"]), 1)
        self.assertNotIn("facebook", saved["clients"])
        self.assertIn('href="#platform-facebook"', html)
        self.assertIn("আবার যুক্ত করুন", html)
        self.assertIn(self._bn("যুক্ত করা অ্যাকাউন্টগুলো থাকবে"), html)

    def test_anonymous_remove_redirects_to_login(self):
        anon = self.app.app.test_client()
        resp = anon.post("/admin/social", data={
            "action": "remove_account", "account_id": "facebook:111"},
            follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/admin/login", resp.headers.get("Location", ""))

    def test_connected_list_shows_auth_method_added_and_expiry(self):
        self._login()
        added_at = 1796000000  # 2026-11-30
        expires_at = 1799000000  # ~2027-01-03, in the future
        self._seed([
            self._fb_token_account(),
            {"id": "youtube:UC1", "platform": "youtube", "label": "Goince Channel",
             "remote_id": "UC1", "access_token": "YT-TOKEN-DUMMY",
             "expires_at": expires_at, "added_at": added_at, "extra": {}},
        ], self._seed_clients())
        html = self._page_html(self.client.get("/admin/social"))
        self.assertIn("Token দিয়ে যুক্ত", html)
        self.assertIn("Connect (OAuth) দিয়ে যুক্ত", html)
        # Added date + expiry shown only where the data exists.
        # SOCIAL_SAAS_UI_V1 meta row: days left + expiry date.
        self.assertIn("যুক্ত:", html)
        self.assertIn(self.app._social_date_text(added_at), html)
        self.assertIn("টোকেনের মেয়াদ", html)
        self.assertIn("দিন বাকি (" + self.app._social_date_text(expires_at) + ")", html)
        self.assertEqual(html.count("যুক্ত:"), 1)

    def test_remove_unknown_account_no_readd_button(self):
        self._login()
        self._seed([], self._seed_clients())
        resp = self.client.post("/admin/social", data={
            "csrf_token": self._admin_csrf(), "action": "remove_account",
            "account_id": "facebook:nope"})
        html = self._page_html(resp)
        self.assertIn(self._bn("পাওয়া যায়নি"), html)
        # No re-add BUTTON (the phrase alone also lives in the page's
        # helper script comment, so assert on the button markup).
        self.assertNotIn(">🔗 আবার যুক্ত করুন</a>", html)

    def test_save_accounts_stamps_added_at_once(self):
        data = {"clients": {}, "accounts": []}
        self.app._social_save_accounts(data, [{
            "id": "facebook:111", "platform": "facebook", "label": "Goince",
            "remote_id": "111", "access_token": "T", "expires_at": None, "extra": {}}])
        first = data["accounts"][0]["added_at"]
        self.assertTrue(first > 0)
        # Re-saving the same account keeps the original stamp.
        self.app._social_save_accounts(data, [{
            "id": "facebook:111", "platform": "facebook", "label": "Goince 2",
            "remote_id": "111", "access_token": "T2", "expires_at": None, "extra": {}}])
        self.assertEqual(data["accounts"][0]["added_at"], first)
        self.assertEqual(data["accounts"][0]["label"], "Goince 2")


    # -- SOCIAL_DESIGN_V1: professional redesign, zero behaviour change --
    def test_social_design_redesign_keeps_everything(self):
        self._login()
        self._seed([self._fb_token_account()], self._seed_clients())
        html = self._page_html(self.client.get("/admin/social"))
        # SOCIAL_SAAS_UI_V1 layout: stat strip + equal card grid with
        # status pills and meta rows (Midnight Neon theme kept).
        for marker in ("sp3-stats", "sp3-grid", "sp3-card", "sp3-pill",
                       "sp3-mrow", 'id="platform-facebook"',
                       'id="platform-tiktok"', 'id="fb-token-paste"'):
            self.assertIn(marker, html)
        # Every form field / flow still present.
        for field in ('name="client_id"', 'name="client_secret"',
                      'name="fb_token"', 'name="bot_token"', 'name="chat_id"'):
            self.assertIn(field, html)
        # Remove confirm + re-add path untouched.
        self.assertIn(self._bn("মুছে ফেলবেন?"), html)
        self.assertIn('onsubmit="return confirm(this.dataset.confirm);"', html)
        self.assertIn("“মুছুন” চাপলে", html)
        self.assertIn("Token দিয়ে যুক্ত করুন", html)
        self.assertIn("Graph API Explorer", html)
        # Honest-limit lines kept: TikTok approval, Meta HTTPS warning.
        self.assertIn("অনুমোদন", html)
        self.assertIn("HTTPS", html)
        # Manual-only platforms kept.
        for name in ("WhatsApp", "Likee", "SnackVideo", "IMO"):
            self.assertIn(name, html)
        # Remove -> flash still carries the re-add button + paste form.
        resp = self.client.post("/admin/social", data={
            "csrf_token": self._admin_csrf(), "action": "remove_account",
            "account_id": "facebook:111"}, follow_redirects=False)
        html = self._page_html(resp)
        self.assertIn("আবার যুক্ত করুন", html)
        self.assertIn('href="#fb-token-paste"', html)
        self.assertIn('name="fb_token"', html)

        # Post page: two-column composer + phone-frame preview.
        self._seed([self._all_accounts()[0], self._all_accounts()[4]],
                   self._seed_clients())
        page = self.client.get("/admin/social/post")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        for marker in ("sp-layout", "sp-main", "sp-side", "sp-phone",
                       "pv-chrome", "sp-dest-row", 'id="postForm"',
                       'id="videoSelect"', 'id="sharedCaption"',
                       'id="thumbFile"', 'id="thumbReset"', 'id="thumbImg"'):
            self.assertIn(marker, html)
        for tab in ("youtube", "instagram", "tiktok", "facebook", "telegram"):
            self.assertIn('data-pv="%s"' % tab, html)
            self.assertIn('data-pv-pane="%s"' % tab, html)
        for field in ("video", "caption", "accounts", "thumb_file",
                      "yt_title", "yt_description", "yt_tags", "tt_title",
                      "ig_caption", "fb_description", "tg_caption"):
            self.assertIn('name="%s"' % field, html)
        for counter in ("yt_title", "yt_description", "yt_tags", "tt_title",
                        "ig_caption", "fb_description", "tg_caption"):
            self.assertIn('data-counter-for="%s"' % counter, html)
        # Honest-limit lines kept on the post page.
        self.assertIn("কাস্টম থাম্বনেইল API দিয়ে বসানো যায় না", html)
        self.assertIn("Facebook ভিডিওতে আলাদা Title/Tags দেওয়া যায় না", html)
        self.assertIn("কভার ভিডিওর ফ্রেম থেকেই হবে", html)
        # Theme variables, not hard-coded dark surfaces in this page's
        # own <style> block: the old declarations (background:#0b1629
        # etc.) are gone. (admin_base.html's own <style> legitimately
        # defines the theme variables and uses those hexes, so scope
        # the check to this page's style block — the second <style>.)
        page_css = html.split("<style>")[2]
        for old_decl in ("background:#0b1629", "background:#182941",
                         "background:#213b5b", "border:1px solid #354b69",
                         "color:#c3dcff"):
            self.assertNotIn(old_decl, page_css)
        self.assertIn("var(--inner)", page_css)
        # Anonymous users still go to the login page.
        anon = self.app.app.test_client()
        for path in ("/admin/social", "/admin/social/post"):
            resp = anon.get(path, follow_redirects=False)
            self.assertEqual(resp.status_code, 302, path)
            self.assertIn("/admin/login", resp.headers.get("Location", ""))

    def test_mocked_post_returns_per_platform_results_after_redesign(self):
        self._login()
        self._seed([self._all_accounts()[0], self._all_accounts()[4]],
                   self._seed_clients())

        def fake_post(url, data=None, files=None, **kw):
            if "graph-video.facebook.com" in url:
                return FakeResponse(200, {"id": "FBVID2"})
            if "sendVideo" in url:
                return FakeResponse(200, {"ok": True, "result": {"message_id": 7}})
            raise AssertionError("unexpected POST " + url)

        with mock.patch.object(self.app.requests, "post", side_effect=fake_post):
            resp = self._post_video(["facebook:111", "telegram:@goince"])
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertEqual(html.count("পোস্ট হয়েছে"), 2)
        self.assertIn("https://www.facebook.com/FBVID2", html)
        self.assertIn("https://t.me/goince/7", html)


    # -- SOCIAL_FIXES_V1: video preview, thumbnail choice, Page picture,
    # goince-admin skin ----------------------------------------------
    def test_post_page_video_preview_and_thumbnail_choice(self):
        self._login()
        self._seed([self._all_accounts()[0], self._all_accounts()[3]],
                   self._seed_clients())
        # Default dummy job has no product image -> photo option disabled.
        page = self.client.get("/admin/social/post?video=" + VIDEO_NAME)
        self.assertEqual(page.status_code, 200)
        html = self._page_html(page)
        for marker in ('id="videoPreview"', 'id="videoPreviewFrame"',
                       'id="vp-info"', 'src="/output/' + VIDEO_NAME + '"',
                       'name="thumb_source"', 'id="thumbSourcePhoto"',
                       'id="pv-fb-page"', 'pv-account-name'):  # SOCIAL_LOGOS_V1
            self.assertIn(marker, html)
        photo_input = re.search(
            r'<input[^>]*name="thumb_source"[^>]*value="photo"[^>]*>', html)
        self.assertIsNotNone(photo_input, "photo radio not found")
        self.assertIn("disabled", photo_input.group(0))
        self.assertIn("এই ভিডিওর প্রোডাক্টের ছবি নেই", html)
        # With a product photo on the job, the option is enabled.
        self.app._AD_VIDEO_JOBS[JOB_ID]["product"]["image"] = \
            "https://example.com/photo.jpg"
        html = self._page_html(
            self.client.get("/admin/social/post?video=" + VIDEO_NAME))
        photo_input = re.search(
            r'<input[^>]*name="thumb_source"[^>]*value="photo"[^>]*>', html)
        self.assertIsNotNone(photo_input, "photo radio not found")
        self.assertNotIn("disabled", photo_input.group(0))
        self.assertIn('data-photo-url="https://example.com/photo.jpg"', html)
        self.assertIn('id="thumbPhotoImg"', html)

    def test_product_photo_thumbnail_posts_to_youtube(self):
        self._login()
        self._seed([self._all_accounts()[3]], self._seed_clients())
        self.app._AD_VIDEO_JOBS[JOB_ID]["product"]["image"] = \
            "https://example.com/photo.jpg"
        jpeg = self._tiny_jpeg()

        class _PhotoResp:
            def __init__(self, status, raw):
                self.status_code = status
                self._raw = raw

            def iter_content(self, chunk_size=65536):
                yield self._raw

        def fake_get(url, params=None, timeout=None, stream=None,
                     headers=None, **kw):
            if url == "https://example.com/photo.jpg":
                return _PhotoResp(200, jpeg)
            if (params or {}).get("fields") in (
                    "status,permalink_url,published", "is_preferred"):
                return _fb_ready_get(url, params)
            raise AssertionError("unexpected GET " + url)

        def fake_post(url, data=None, headers=None, json=None, **kw):
            if "thumbnails/set" in url:
                self.assertIn("videoId=YTVID9", url)
                self.assertEqual(headers.get("Content-Type"), "image/jpeg")
                self.assertEqual(data, jpeg)
                return FakeResponse(200, {"items": [{"default": {"url": "https://i.ytimg.com/9.jpg"}}]})
            if "upload/youtube" in url:
                return FakeResponse(200, {}, headers={"Location": "https://upload.example/session/9"})
            raise AssertionError("unexpected POST " + url)

        with mock.patch.object(self.app.requests, "get", side_effect=fake_get), \
             mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
             mock.patch.object(self.app.requests, "put",
                               return_value=FakeResponse(200, {"id": "YTVID9"})):
            resp = self._post_video(["youtube:UC123"],
                                    extra={"thumb_source": "photo",
                                           "yt_title": "YT Title",
                                           "yt_description": "YT Desc",
                                           "yt_tags": ""})
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("https://www.youtube.com/watch?v=YTVID9", html)
        self.assertIn("Thumbnail বসানো হয়েছে", html)

        # Photo download fails -> post still succeeds with the frame
        # thumbnail and a note; thumbnails.set is never called.
        def fake_get_fail(url, params=None, timeout=None, stream=None,
                          headers=None, **kw):
            if url == "https://example.com/photo.jpg":
                return _PhotoResp(404, b"")
            raise AssertionError("unexpected GET " + url)

        def fake_post_nothumb(url, data=None, headers=None, json=None, **kw):
            if "thumbnails/set" in url:
                raise AssertionError("thumbnail must not be attempted")
            if "upload/youtube" in url:
                return FakeResponse(200, {}, headers={"Location": "https://upload.example/session/9"})
            raise AssertionError("unexpected POST " + url)

        with mock.patch.object(self.app.requests, "get", side_effect=fake_get_fail), \
             mock.patch.object(self.app.requests, "post", side_effect=fake_post_nothumb), \
             mock.patch.object(self.app.requests, "put",
                               return_value=FakeResponse(200, {"id": "YTVID9"})):
            resp = self._post_video(["youtube:UC123"],
                                    extra={"thumb_source": "photo",
                                           "confirm_duplicate": "1",
                                           "yt_title": "YT Title",
                                           "yt_description": "YT Desc",
                                           "yt_tags": ""})
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("https://www.youtube.com/watch?v=YTVID9", html)
        self.assertIn("প্রোডাক্টের ছবি আনা যায়নি", html)
        self.assertIn("প্রথম ফ্রেম", html)

    def test_facebook_picture_fetched_on_test_and_shown(self):
        self._login()
        self._seed([self._fb_token_account()], self._seed_clients())

        def fake_get(url, params=None, timeout=None, **kw):
            fields = (params or {}).get("fields", "")
            if url.endswith("/111") and fields == "picture":
                return FakeResponse(200, {"picture": {"data": {"url": "https://example.com/pic.jpg"}}})
            if url.endswith("/111"):
                return FakeResponse(200, {"id": "111", "name": "Goince"})
            raise AssertionError("unexpected GET " + url)

        with mock.patch.object(self.app.requests, "get", side_effect=fake_get):
            resp = self.client.post("/admin/social", data={
                "csrf_token": self._admin_csrf(), "action": "test_account",
                "account_id": "facebook:111"}, follow_redirects=True)
        html = self._page_html(resp)
        self.assertIn("সংযোগ ঠিক আছে", html)
        # Stored picture renders in the accounts list and on the post page.
        html = self._page_html(self.client.get("/admin/social"))
        self.assertIn("https://example.com/pic.jpg", html)
        html = self._page_html(self.client.get("/admin/social/post"))
        self.assertIn('data-picture="https://example.com/pic.jpg"', html)
        self.assertIn('id="pv-fb-page"', html)  # SOCIAL_LOGOS_V1 preview account

        # Picture fetch fails -> Test still succeeds, initial letter
        # fallback shows instead of a blank box, nothing stored.
        self._seed([self._fb_token_account()], self._seed_clients())

        def fake_get_nopic(url, params=None, timeout=None, **kw):
            fields = (params or {}).get("fields", "")
            if url.endswith("/111") and fields == "picture":
                return FakeResponse(400, {"error": {"message": "bad pic", "code": 400}})
            if url.endswith("/111"):
                return FakeResponse(200, {"id": "111", "name": "Goince"})
            raise AssertionError("unexpected GET " + url)

        with mock.patch.object(self.app.requests, "get", side_effect=fake_get_nopic):
            resp = self.client.post("/admin/social", data={
                "csrf_token": self._admin_csrf(), "action": "test_account",
                "account_id": "facebook:111"}, follow_redirects=True)
        self.assertIn("সংযোগ ঠিক আছে", self._page_html(resp))
        html = self._page_html(self.client.get("/admin/social"))
        self.assertNotIn("example.com/pic.jpg", html)
        self.assertIn("sp-avatar-fallback", html)

    def test_goince_admin_skin_on_social_pages(self):
        self._login()
        self._seed([self._fb_token_account()], self._seed_clients())
        html = self._page_html(self.client.get("/admin/social"))
        # ADMIN_UI_FIX_V1: Midnight Neon primary buttons + brand badges
        # replaced the old gold-button skin.
        for marker in ("btn primary", "plat-badge", "sp-avatar-wrap", "sp-avatar-fallback"):
            self.assertIn(marker, html)
        connect_css = html.split("<style>")[2]
        self.assertIn("box-shadow", connect_css)
        html = self._page_html(self.client.get("/admin/social/post"))
        for marker in ("primary", "sp-composer", "sp-vidprev",
                       "sp-thumbsrc", "sp-avatar-wrap", "pv-placeholder"):
            self.assertIn(marker, html)
        post_css = html.split("<style>")[2]
        self.assertIn("box-shadow", post_css)
    # -- SOCIAL_FRAMEPICK_V1: frame-picker thumbnail + playing preview --
    def test_framepicker_and_playing_preview_render(self):
        self._login()
        self._seed([self._all_accounts()[0], self._all_accounts()[3]],
                   self._seed_clients())
        html = self._page_html(
            self.client.get("/admin/social/post?video=" + VIDEO_NAME))
        # Frame-picker: 4th source, scrubber, 3 suggested frames,
        # hidden cover_ms field, and the honest per-platform note.
        for marker in ('value="framepick"', 'id="framePicker"',
                       'id="frameScrubber"', 'id="coverMs"',
                       'name="cover_ms"', 'data-frame-suggest="start"',
                       'data-frame-suggest="middle"',
                       'data-frame-suggest="end"', 'id="frameTime"',
                       "YouTube</b> থাম্বনেইল, <b>TikTok</b> কভার আর <b>Facebook</b> থাম্বনেইল"):
            self.assertIn(marker, html)
        # Playing preview: ONE shared video element (muted, loop,
        # playsinline) inside the phone frame; every pane has a media
        # slot; the Instagram/Facebook honest lines are kept.
        self.assertIn('id="pvVideo"', html)
        pv = re.search(r'<video[^>]*id="pvVideo"[^>]*>', html)
        self.assertIsNotNone(pv, "pvVideo element not found")
        for attr in ("muted", "loop", "playsinline", "autoplay"):
            self.assertIn(attr, pv.group(0))
        self.assertIn('src="/output/' + VIDEO_NAME + '"', pv.group(0))
        for tab in ("youtube", "instagram", "tiktok", "facebook", "telegram"):
            self.assertIn('data-pv-pane="%s"' % tab, html)
        self.assertEqual(html.count('class="pv-media"'), 5)
        self.assertIn("কাস্টম থাম্বনেইল API দিয়ে বসানো যায় না", html)
        self.assertIn("কভার ভিডিওর ফ্রেম থেকেই হবে", html)
        # Existing sources + preview player are still there.
        for marker in ('id="videoPreview"', 'name="thumb_source"',
                       'id="thumbSourcePhoto"', 'id="thumbFile"'):
            self.assertIn(marker, html)

    def _real_video(self, seconds=2):
        """Replace the dummy file with a real 2s test video (ffmpeg)."""
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg not available")
        real = ROOT / "output" / VIDEO_NAME
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                        "-i", "color=c=red:s=320x240:d=%d" % seconds,
                        "-pix_fmt", "yuv420p", str(real)],
                       check=True, timeout=60)

    def test_framepick_posts_to_youtube_and_tiktok(self):
        self._login()
        self._seed([self._all_accounts()[2], self._all_accounts()[3]],
                   self._seed_clients())
        self._real_video(seconds=2)
        seen = {"tt_init": None, "thumb": None}

        def fake_post(url, data=None, headers=None, json=None, **kw):
            if "video/init" in url:
                seen["tt_init"] = json
                return FakeResponse(200, {"data": {
                    "publish_id": "PUB9",
                    "upload_url": "https://open-upload.tiktokapis.com/video/upload/?upload_id=9"}})
            if "creator_info" in url:
                return FakeResponse(200, {"data": {}})
            if "status/fetch" in url:
                return FakeResponse(200, {"data": {"status": "PUBLISH_COMPLETE",
                                                   "share_url": "https://www.tiktok.com/@goince/video/999"}})
            if "thumbnails/set" in url:
                seen["thumb"] = data
                return FakeResponse(200, {"items": [{"default": {"url": "https://i.ytimg.com/9.jpg"}}]})
            if "upload/youtube" in url:
                return FakeResponse(200, {}, headers={"Location": "https://upload.example/session/9"})
            raise AssertionError("unexpected POST " + url)

        def fake_put(url, data=None, headers=None, **kw):
            if "open-upload.tiktokapis.com" in url:
                return FakeResponse(201, {})
            if "upload.example" in url:
                return FakeResponse(200, {"id": "YTVID9"})
            raise AssertionError("unexpected PUT " + url)

        with mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
             mock.patch.object(self.app.requests, "put", side_effect=fake_put), \
             mock.patch("time.sleep", return_value=None):
            resp = self._post_video(
                ["tiktok:tt-open-1", "youtube:UC123"],
                extra={"thumb_source": "framepick", "cover_ms": "1000",
                       "yt_title": "YT Title", "yt_description": "YT Desc",
                       "yt_tags": "", "tt_title": "TT Title", "tt_mode": "direct"})
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        # TikTok got the exact picked timestamp as its cover.
        self.assertIsNotNone(seen["tt_init"], "TikTok init not called")
        self.assertEqual(seen["tt_init"]["post_info"].get("video_cover_timestamp_ms"), 1000)
        self.assertEqual(seen["tt_init"]["post_info"]["title"], "TT Title")
        # YouTube got the ffmpeg-extracted frame at 1.0s as a JPEG.
        self.assertIsNotNone(seen["thumb"], "thumbnails.set not called")
        self.assertTrue(seen["thumb"][:3] == b"\xff\xd8\xff",
                        "thumbnail is not a JPEG frame")
        self.assertGreater(len(seen["thumb"]), 100)
        self.assertIn("https://www.youtube.com/watch?v=YTVID9", html)
        self.assertIn("https://www.tiktok.com/@goince/video/999", html)
        self.assertIn("Thumbnail বসানো হয়েছে", html)

    def test_framepick_fallback_when_frame_unextractable(self):
        self._login()
        self._seed([self._all_accounts()[3]], self._seed_clients())
        jpeg = self._tiny_jpeg()
        frame_path = Path(tempfile.gettempdir()) / "goince-framepick-test.jpg"
        frame_path.write_bytes(jpeg)
        self.addCleanup(lambda: frame_path.unlink(missing_ok=True))
        seen = {"thumb": None}

        def fake_post(url, data=None, headers=None, json=None, **kw):
            if "thumbnails/set" in url:
                seen["thumb"] = data
                return FakeResponse(200, {"items": [{"default": {"url": "https://i.ytimg.com/9.jpg"}}]})
            if "upload/youtube" in url:
                return FakeResponse(200, {}, headers={"Location": "https://upload.example/session/9"})
            raise AssertionError("unexpected POST " + url)

        with mock.patch.object(self.app, "_social_frame_at", return_value=None), \
             mock.patch.object(self.app, "_social_frame_path", return_value=frame_path), \
             mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
             mock.patch.object(self.app.requests, "put",
                               return_value=FakeResponse(200, {"id": "YTVID9"})):
            resp = self._post_video(["youtube:UC123"],
                                    extra={"thumb_source": "framepick",
                                           "cover_ms": "5000",
                                           "yt_title": "YT Title",
                                           "yt_description": "YT Desc",
                                           "yt_tags": ""})
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        # Post still succeeds; the first frame was used instead, with a
        # note — never a block.
        self.assertIn("https://www.youtube.com/watch?v=YTVID9", html)
        self.assertIn("বাছা ফ্রেম আনা যায়নি", html)
        self.assertIn("প্রথম ফ্রেম", html)
        self.assertEqual(seen["thumb"], jpeg)

    def test_switching_video_updates_preview_source(self):
        self._login()
        self._seed([self._all_accounts()[0]], self._seed_clients())
        html = self._page_html(
            self.client.get("/admin/social/post?video=" + VIDEO_NAME))
        # Both the main player and the shared phone-preview video carry
        # the selected video; the cover field starts at 0 (first frame).
        for el in ("videoPreview", "pvVideo"):
            m = re.search(r'<video[^>]*id="%s"[^>]*>' % el, html)
            self.assertIsNotNone(m, el + " not found")
            self.assertIn('src="/output/' + VIDEO_NAME + '"', m.group(0))
        self.assertIn('name="cover_ms"', html)
        self.assertIn('id="coverMs" value="0"', html)
        # Anonymous users still go to the login page.
        anon = self.app.app.test_client()
        resp = anon.get("/admin/social/post", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/admin/login", resp.headers.get("Location", ""))


    # -- SOCIAL_FB_THUMB_V1: Facebook custom thumbnail --------------
    def test_facebook_framepick_thumbnail_sent_as_thumb(self):
        self._login()
        self._seed([self._all_accounts()[0]], self._seed_clients())
        self._real_video(seconds=2)
        seen = {}

        def fake_post(url, data=None, files=None, **kw):
            if "graph-video.facebook.com" in url:
                thumb = None
                if files and "thumb" in files:
                    thumb = files["thumb"][1].read()
                seen["upload"] = {"files": list((files or {}).keys()),
                                  "thumb": thumb}
                return FakeResponse(200, {"id": "FBVID1"})
            raise AssertionError("unexpected POST " + url)

        with mock.patch.object(self.app.requests, "post", side_effect=fake_post):
            resp = self._post_video(
                ["facebook:111"],
                extra={"thumb_source": "framepick", "cover_ms": "1000"})
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIsNotNone(seen.get("upload"), "Facebook upload not called")
        self.assertEqual(seen["upload"]["files"], ["source", "thumb"])
        self.assertTrue(seen["upload"]["thumb"][:3] == b"\xff\xd8\xff",
                        "thumb is not the extracted JPEG frame")
        self.assertGreater(len(seen["upload"]["thumb"]), 100)
        self.assertIn("https://www.facebook.com/FBVID1", html)
        self.assertIn("থাম্বনেইল বসানো হয়েছে", html)

    def test_facebook_product_photo_thumbnail_sent_as_thumb(self):
        self._login()
        self._seed([self._all_accounts()[0]], self._seed_clients())
        self.app._AD_VIDEO_JOBS[JOB_ID]["product"]["image"] = \
            "https://example.com/photo.jpg"
        jpeg = self._tiny_jpeg()

        class _PhotoResp:
            def __init__(self, status, raw):
                self.status_code = status
                self._raw = raw

            def iter_content(self, chunk_size=65536):
                yield self._raw

        def fake_get(url, params=None, timeout=None, stream=None,
                     headers=None, **kw):
            if url == "https://example.com/photo.jpg":
                return _PhotoResp(200, jpeg)
            if (params or {}).get("fields") in (
                    "status,permalink_url,published", "is_preferred"):
                return _fb_ready_get(url, params)
            raise AssertionError("unexpected GET " + url)

        seen = {}

        def fake_post(url, data=None, files=None, **kw):
            if "graph-video.facebook.com" in url:
                seen["upload"] = {"files": list((files or {}).keys()),
                                  "thumb": files["thumb"][1].read()
                                  if files and "thumb" in files else None}
                return FakeResponse(200, {"id": "FBVID1"})
            raise AssertionError("unexpected POST " + url)

        with mock.patch.object(self.app.requests, "get", side_effect=fake_get), \
             mock.patch.object(self.app.requests, "post", side_effect=fake_post):
            resp = self._post_video(["facebook:111"],
                                    extra={"thumb_source": "photo"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(seen["upload"]["files"], ["source", "thumb"])
        self.assertEqual(seen["upload"]["thumb"], jpeg)
        self.assertIn("https://www.facebook.com/FBVID1",
                      resp.get_data(as_text=True))
        self.assertIn("থাম্বনেইল বসানো হয়েছে", resp.get_data(as_text=True))

    def test_facebook_no_thumbnail_source_sends_no_thumb(self):
        self._login()
        self._seed([self._all_accounts()[0]], self._seed_clients())
        calls = []

        def fake_post(url, data=None, files=None, **kw):
            calls.append({"url": url, "files": list((files or {}).keys())})
            return FakeResponse(200, {"id": "FBVID1"})

        with mock.patch.object(self.app.requests, "post", side_effect=fake_post):
            resp = self._post_video(["facebook:111"])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["files"], ["source"])
        self.assertIn("https://www.facebook.com/FBVID1",
                      resp.get_data(as_text=True))
        self.assertNotIn("থাম্বনেইল বসানো হয়েছে",
                         resp.get_data(as_text=True))

    def _facebook_thumb_rejected_flow(self, thumbnails_ok):
        """Upload with `thumb` is refused, then the retry without it
        succeeds and the thumbnails endpoint is attempted."""
        self._login()
        self._seed([self._all_accounts()[0]], self._seed_clients())
        self._real_video(seconds=2)
        calls = []

        def fake_post(url, data=None, files=None, **kw):
            if "graph-video.facebook.com" in url:
                keys = list((files or {}).keys())
                calls.append({"kind": "upload", "thumb": "thumb" in keys})
                if "thumb" in keys:
                    return FakeResponse(
                        400, {"error": {"message": "Invalid thumb parameter",
                                        "code": 100}})
                return FakeResponse(200, {"id": "FBVID2"})
            if "/thumbnails" in url:
                calls.append({"kind": "thumbnails",
                              "files": list((files or {}).keys()),
                              "preferred": (data or {}).get("is_preferred")})
                if thumbnails_ok:
                    return FakeResponse(200, {"id": "THUMB1"})
                return FakeResponse(400, {"error": {"message": "bad image",
                                                    "code": 100}})
            raise AssertionError("unexpected POST " + url)

        with mock.patch.object(self.app.requests, "post", side_effect=fake_post):
            resp = self._post_video(
                ["facebook:111"],
                extra={"thumb_source": "framepick", "cover_ms": "1000"})
        return resp, calls

    def test_facebook_thumb_rejected_falls_back_to_thumbnails_endpoint(self):
        resp, calls = self._facebook_thumb_rejected_flow(True)
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        uploads = [c for c in calls if c["kind"] == "upload"]
        self.assertEqual(len(uploads), 2, "expected upload + retry, got %r" % (calls,))
        self.assertTrue(uploads[0]["thumb"], "first upload must carry thumb")
        self.assertFalse(uploads[1]["thumb"], "retry must drop thumb")
        thumbs = [c for c in calls if c["kind"] == "thumbnails"]
        self.assertEqual(len(thumbs), 1)
        self.assertEqual(thumbs[0]["files"], ["source"])
        self.assertEqual(thumbs[0]["preferred"], "true")
        self.assertIn("https://www.facebook.com/FBVID2", html)
        self.assertIn("থাম্বনেইল বসানো হয়েছে", html)

    def test_facebook_thumbnail_fallback_failure_still_posts(self):
        resp, calls = self._facebook_thumb_rejected_flow(False)
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        # The post itself succeeded; only the thumbnail failed, as a note.
        self.assertIn("https://www.facebook.com/FBVID2", html)
        self.assertIn("Thumbnail বসানো যায়নি", html)
        self.assertIn("1/1টি প্ল্যাটফর্মে পোস্ট হয়েছে।", html)

    def test_post_page_facebook_thumbnail_note(self):
        self._login()
        self._seed([self._all_accounts()[0]], self._seed_clients())
        html = self._page_html(
            self.client.get("/admin/social/post?video=" + VIDEO_NAME))
        # The picked thumbnail now goes to Facebook too; the wrong line
        # that the Facebook cover stays the first frame is gone.
        self.assertIn("Facebook</b> থাম্বনেইল হিসেবে যাবে", html)
        self.assertIn("YouTube</b> আর <b>Facebook</b>-এ থাম্বনেইল", html)
        self.assertNotIn("Instagram/Facebook-এ কভার ভিডিওর প্রথম ফ্রেমই থাকবে", html)
        self.assertNotIn("Instagram/Facebook-এ ভিডিওর প্রথম ফ্রেমটিই কভার হবে", html)
        # The Instagram honest lines are kept as-is.
        self.assertIn("কাস্টম থাম্বনেইল API দিয়ে বসানো যায় না", html)
        self.assertIn("কভার ভিডিওর ফ্রেম থেকেই হবে", html)


if __name__ == "__main__":
    unittest.main()
