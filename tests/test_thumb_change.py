#!/usr/bin/env python3
"""Mocked tests for THUMB_CHANGE_V1 (2026-12-23): change a posted
Facebook video's thumbnail from History (photo/framepick/upload ->
POST /{video-id}/thumbnails is_preferred + verify, honest wording).
TikTok/Instagram: no API — History says so. No network."""
import io
import json
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
VIDEO = "product_ad_" + "b" * 32 + ".mp4"
STATE = (".social_accounts.json", ".post_history.json")


class FakeResponse:
    def __init__(self, status_code=200, json_data=None):
        self.status_code = status_code
        self._json = json_data or {}
        self.headers = {}
        self.text = json.dumps(self._json)

    def json(self):
        return self._json


class ThumbChangeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m
        cls.app = m

    def setUp(self):
        for n in STATE:
            (ROOT / n).unlink(missing_ok=True)
        (ROOT / "output").mkdir(exist_ok=True)
        (ROOT / "output" / VIDEO).write_bytes(b"\x00" * 500)
        self.app._social_pro_save(self.app._POST_HISTORY_FILE, {"posts": [{
            "id": "e1", "created_at": 1, "video": VIDEO, "caption": "x",
            "product_photo_url": "https://example.com/p.jpg",
            "results": [
                {"account_id": "facebook:1", "platform_key": "facebook",
                 "label": "Goince", "ok": True, "state": "sent",
                 "url": "https://www.facebook.com/Goince/videos/123456789/",
                 "remote_id": "123456789"},
                {"account_id": "tiktok:1", "platform_key": "tiktok",
                 "label": "Goince TT", "ok": True, "state": "sent",
                 "url": None, "remote_id": ""},
            ]}]})

    def _acct(self):
        return {"id": "facebook:1", "platform": "facebook", "label": "Goince"}

    def test_upload_sets_and_verifies(self):
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (10, 10), "red").save(buf, "JPEG")
        buf.seek(0)
        upload = mock.Mock(filename="t.jpg")
        upload.read = lambda n=-1: buf.read(n)
        posts = []

        def fake_post(url, **kw):
            posts.append((url, kw))
            return FakeResponse(200, {"id": "999"})

        def fake_get(url, **kw):
            return FakeResponse(200, {"data": [{"is_preferred": True}]})

        with mock.patch.object(self.app, "_social_account", return_value=self._acct()), \
             mock.patch.object(self.app, "_social_load", return_value={}), \
             mock.patch.object(self.app, "_social_access_token", return_value=("tok", None)), \
             mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
             mock.patch.object(self.app.requests, "get", side_effect=fake_get):
            ok, msg = self.app._post_history_fb_thumbnail(
                "e1", "facebook:1", source="upload", upload=upload)
        self.assertTrue(ok, msg)
        self.assertIn("বদলানো হয়েছে", msg)
        self.assertEqual(len(posts), 1)
        self.assertIn("/123456789/thumbnails", posts[0][0])
        self.assertEqual(posts[0][1]["data"]["is_preferred"], "true")
        entry = self.app._post_history()[0]
        self.assertEqual(entry["thumb_source"], "upload")
        self.assertIn("যাচাই করা", entry["results"][0]["note"])

    def test_photo_download_failure_honest_no_post(self):
        with mock.patch.object(self.app, "_social_account", return_value=self._acct()), \
             mock.patch.object(self.app, "_social_download_product_photo",
                               return_value=(None, "HTTP 404")), \
             mock.patch.object(self.app.requests, "post") as post:
            ok, msg = self.app._post_history_fb_thumbnail(
                "e1", "facebook:1", source="photo")
        self.assertFalse(ok)
        self.assertIn("বদলানো হয়নি", msg)
        post.assert_not_called()

    def test_framepick_uses_frame_at(self):
        frame = ROOT / "output" / "frame.jpg"
        frame.write_bytes(b"\xff\xd8\xff")
        with mock.patch.object(self.app, "_social_account", return_value=self._acct()), \
             mock.patch.object(self.app, "_social_load", return_value={}), \
             mock.patch.object(self.app, "_social_access_token", return_value=("tok", None)), \
             mock.patch.object(self.app, "_social_video_info",
                               return_value={"duration": 30}), \
             mock.patch.object(self.app, "_social_frame_at", return_value=frame) as fa, \
             mock.patch.object(self.app.requests, "post",
                               return_value=FakeResponse(200, {"id": "1"})), \
             mock.patch.object(self.app.requests, "get",
                               return_value=FakeResponse(200, {"data": []})):
            ok, msg = self.app._post_history_fb_thumbnail(
                "e1", "facebook:1", source="framepick", cover_ms=999999)
        fa.assert_called_once()
        self.assertEqual(fa.call_args[0][1], 29900)  # clamped before end
        self.assertTrue(ok)
        self.assertIn("যাচাইয়ে এখনো দেখা যাচ্ছে না", msg)  # sent, unverified

    def test_processing_unknown_also_works_and_shows(self):
        # THUMB_CHANGE_V2: donal's posts were processing_unknown, so the
        # sent-only gate hid the option entirely.
        hist = self.app._post_history()
        hist[0]["results"][0]["state"] = "processing_unknown"
        hist[0]["results"][0]["ok"] = False
        self.app._social_pro_save(self.app._POST_HISTORY_FILE,
                                  {"posts": hist})
        rows = self.app._social_enrich_results(hist[0]["results"])
        self.assertTrue(rows[0]["has_video_id"])
        with mock.patch.object(self.app, "_social_account", return_value=self._acct()), \
             mock.patch.object(self.app, "_social_load", return_value={}), \
             mock.patch.object(self.app, "_social_access_token", return_value=("tok", None)), \
             mock.patch.object(self.app, "_social_download_product_photo",
                               return_value=(ROOT / "output" / "frame.jpg", "")), \
             mock.patch.object(self.app.requests, "post",
                               return_value=FakeResponse(200, {"id": "1"})), \
             mock.patch.object(self.app.requests, "get",
                               return_value=FakeResponse(200, {"data": [{"is_preferred": True}]})):
            (ROOT / "output" / "frame.jpg").write_bytes(b"\xff\xd8\xff")
            ok, msg = self.app._post_history_fb_thumbnail(
                "e1", "facebook:1", source="photo")
        self.assertTrue(ok, msg)
        tpl = (ROOT / "templates" / "admin_social_history.html").read_text()
        self.assertIn('r.state in ("sent", "processing_unknown") and r.has_video_id', tpl)
        self.assertIn("ভিডিওর ID সংরক্ষিত নেই", tpl)

    def test_youtube_thumbnail_and_honest_notes(self):
        hist = self.app._post_history()
        hist[0]["results"].append(
            {"account_id": "youtube:1", "platform_key": "youtube",
             "label": "Goince YT", "ok": True, "state": "sent",
             "url": "https://www.youtube.com/watch?v=abc123XYZ09",
             "remote_id": "abc123XYZ09"})
        self.app._social_pro_save(self.app._POST_HISTORY_FILE, {"posts": hist})
        (ROOT / "output" / "frame.jpg").write_bytes(b"\xff\xd8\xff")
        with mock.patch.object(self.app, "_social_account",
                               return_value={"id": "youtube:1"}), \
             mock.patch.object(self.app, "_social_load", return_value={}), \
             mock.patch.object(self.app, "_social_access_token", return_value=("tok", None)), \
             mock.patch.object(self.app, "_social_download_product_photo",
                               return_value=(ROOT / "output" / "frame.jpg", "")), \
             mock.patch.object(self.app.requests, "post",
                               return_value=FakeResponse(200, {})) as post:
            ok, msg = self.app._post_history_fb_thumbnail(
                "e1", "youtube:1", source="photo", platform="youtube")
        self.assertTrue(ok, msg)
        self.assertIn("thumbnails/set", post.call_args[0][0])
        self.assertIn("videoId=abc123XYZ09", post.call_args[0][0])
        tpl = (ROOT / "templates" / "admin_social_history.html").read_text()
        for needle in ("TikTok): পোস্টের পর cover", "Instagram): পোস্টের পর cover",
                       "Telegram): পাঠানো ভিডিওর thumbnail"):
            self.assertIn(needle, tpl)

    def test_history_page_shows_option_and_tiktok_note(self):
        tpl = (ROOT / "templates" / "admin_social_history.html").read_text()
        self.assertIn("থাম্বনেইল বদলান", tpl)
        self.assertIn("fb_thumbnail", tpl)
        self.assertIn("cover বদলানোর কোনো API TikTok দেয় না", tpl)
        # THUMB_VISIBLE_V1: row button, unfolded card, preview, styled upload
        for needle in ("hist-thumb-open", "data-thumb-card", "বর্তমান থাম্বনেইল",
                       "thumb-upload", "ছবি বাছুন বা এখানে টেনে ছাড়ুন",
                       "thumb-new-preview"):
            self.assertIn(needle, tpl)
        self.assertNotIn('class="thumb-change"', tpl)


if __name__ == "__main__":
    unittest.main()
