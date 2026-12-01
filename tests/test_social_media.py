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


class SocialMediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module
        cls.client = app_module.app.test_client()

    def setUp(self):
        for name in (".api_quotas.json", ".api_usage.json", ".social_accounts.json"):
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
        self.app._AD_VIDEO_JOBS.clear()
        for name in (".api_quotas.json", ".api_usage.json", ".env",
                     ".api_keys.json", ".admin_auth.json",
                     ".admin_settings.json", ".social_accounts.json"):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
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
            sess["_social_oauth_state"] = {"platform": platform, "state": "STATE-DUMMY"}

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
    def _post_video(self, account_ids, caption="Test Product\n\nএখনই অর্ডার করুন"):
        csrf = self._admin_csrf("/admin/social/post")
        return self.client.post("/admin/social/post", data={
            "csrf_token": csrf, "video": VIDEO_NAME,
            "caption": caption, "accounts": account_ids,
        }, follow_redirects=True)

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
            resp = self._post_video(["tiktok:tt-open-1"])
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
        # Masked token is shown on the connect page, not the post page.
        connect = self.client.get("/admin/social")
        self.assertIn("••••••1111", connect.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
