#!/usr/bin/env python3
"""FB_TOKEN_GUARD_V1 mocked tests (2026-12-23): Facebook checkpoint
code 190 killed a post with only raw English shown. Now: preflight
token check before upload, Bangla steps for checkpoint/190, card
warning after a failed check, verified long-lived exchange."""
import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
VIDEO = ROOT / "output" / "guard-test.mp4"
CHECKPOINT = ("You cannot access the app till you log in to "
              "www.facebook.com and follow the instructions given. "
              "(code 190)")


class FakeResponse:
    def __init__(self, status_code=200, json_data=None):
        self.status_code = status_code
        self._json = json_data or {}
        self.text = json.dumps(self._json)

    def json(self):
        return self._json


def fb_acct(**over):
    base = {"id": "facebook:111", "platform": "facebook",
            "label": "Goince", "remote_id": "111",
            "access_token": "DUMMY-TOKEN", "expires_at": None,
            "extra": {}}
    base.update(over)
    return base


class FbTokenGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module

    def setUp(self):
        (ROOT / "output").mkdir(exist_ok=True)
        VIDEO.write_bytes(b"\x00" * 100)
        self.app._social_save({"accounts": [fb_acct()], "clients": {
            "facebook": {"client_id": "cid", "client_secret": "csecret"}}})

    def tearDown(self):
        for name in (".social_accounts.json",):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
        try:
            VIDEO.unlink()
        except OSError:
            pass

    def test_checkpoint_text_gets_bangla_steps(self):
        bn = self.app._social_fb_auth_error_bn(CHECKPOINT)
        self.assertIn("checkpoint", bn)
        self.assertIn("facebook.com-এ login", bn)
        self.assertIn("নতুন token বসান", bn)
        self.assertEqual(bn, self.app._social_friendly_error(CHECKPOINT))
        wrapped = self.app._social_fb_wrap_error(CHECKPOINT)
        self.assertIn("আসল error", wrapped)
        self.assertIn("code 190", wrapped)

    def test_preflight_blocks_checkpoint_before_upload(self):
        uploads = []

        def fake_get(url, **kw):
            return FakeResponse(400, {"error": {
                "message": CHECKPOINT, "code": 190}})

        def fake_post(url, **kw):
            uploads.append(url)
            return FakeResponse(200, {"id": "999"})

        with mock.patch.object(self.app.requests, "get", side_effect=fake_get), \
                mock.patch.object(self.app.requests, "post", side_effect=fake_post):
            ok, url, err, note, state = self.app._social_publish_one(
                fb_acct(), VIDEO, "ক্যাপশন", self.app._social_load(),
                {"description": "ক্যাপশন"})
        self.assertFalse(ok)
        self.assertEqual(uploads, [])  # never uploaded into a dead token
        self.assertIn("নতুন token বসান", err)
        # Card now warns until a Test passes again.
        stored = self.app._social_load()["accounts"][0]
        self.assertIs(stored.get("last_test_ok"), False)
        self.assertIn("শেষ যাচাই ব্যর্থ",
                      self.app._social_expiry_warning(stored))

    def test_preflight_ok_proceeds_and_stamps(self):
        def fake_get(url, **kw):
            if (kw.get("params") or {}).get("fields") == "id,name":
                return FakeResponse(200, {"id": "111", "name": "Goince"})
            return FakeResponse(200, {
                "status": {"video_status": "ready"}, "published": True,
                "permalink_url": "/Goince/videos/999/"})

        def fake_post(url, **kw):
            return FakeResponse(200, {"id": "999"})

        with mock.patch.object(self.app.requests, "get", side_effect=fake_get), \
                mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
                mock.patch("time.sleep", return_value=None):
            ok, url, err, note, state = self.app._social_publish_one(
                fb_acct(), VIDEO, "ক্যাপশন", self.app._social_load(),
                {"description": "ক্যাপশন"})
        self.assertTrue(ok, err)
        stored = self.app._social_load()["accounts"][0]
        self.assertIs(stored.get("last_test_ok"), True)

    def test_preflight_network_failure_does_not_block(self):
        with mock.patch.object(self.app.requests, "get",
                               side_effect=RuntimeError("down")):
            self.assertIsNone(
                self.app._social_meta_preflight(fb_acct(), "DUMMY-TOKEN"))

    def test_long_lived_verified_and_failure_reported(self):
        client = {"client_id": "cid", "client_secret": "csecret"}

        def ok_get(url, **kw):
            return FakeResponse(200, {"access_token": "LONG",
                                      "expires_in": 5184000})

        with mock.patch.object(self.app.requests, "get", side_effect=ok_get):
            token, expires, verified, err = \
                self.app._social_facebook_long_lived(client, "SHORT")
        self.assertEqual((token, verified), ("LONG", True))

        def bad_get(url, **kw):
            return FakeResponse(400, {"error": {
                "message": CHECKPOINT, "code": 190}})

        with mock.patch.object(self.app.requests, "get", side_effect=bad_get):
            token, expires, verified, err = \
                self.app._social_facebook_long_lived(client, "SHORT")
        self.assertEqual(token, "SHORT")
        self.assertFalse(verified)
        self.assertIn("নতুন token বসান", err)

        token, expires, verified, err = \
            self.app._social_facebook_long_lived({}, "SHORT")
        self.assertFalse(verified)
        self.assertIn("Client ID/Secret", err)

    def test_short_lived_card_warning(self):
        acct = fb_acct(extra={"token_kind": "short_lived"},
                       last_test_at=time.time(), last_test_ok=True)
        self.assertIn("short-lived",
                      self.app._social_expiry_warning(acct))


class FbPasteSessionTests(unittest.TestCase):
    """FB_TOKEN_SESSION_V1: dead Page tokens never staged/saved."""

    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module

    def setUp(self):
        self.app._social_save({"accounts": [], "clients": {
            "facebook": {"client_id": "cid", "client_secret": "csecret"}}})

    def tearDown(self):
        try:
            (ROOT / ".social_accounts.json").unlink()
        except OSError:
            pass

    def _paste_with_page_check(self, page_check_status):
        def fake_get(url, **kw):
            if url.endswith("/me"):
                return FakeResponse(200, {"id": "999", "name": "Jahid"})
            if url.endswith("/me/permissions"):
                return FakeResponse(200, {"data": [
                    {"permission": p, "status": "granted"} for p in
                    ("pages_show_list", "pages_read_engagement",
                     "pages_manage_posts")]})
            if url.endswith("/debug_token"):
                return FakeResponse(200, {"data": {
                    "is_valid": True, "app_id": "cid",
                    "expires_at": 0, "scopes": []}})
            if url.endswith("/oauth/access_token"):
                return FakeResponse(200, {"access_token": "LONG",
                                          "expires_in": 5184000})
            if url.endswith("/me/accounts"):
                return FakeResponse(200, {"data": [{
                    "id": "111", "name": "Goince",
                    "access_token": "PAGE-TOKEN"}]})
            if url.endswith("/111"):
                if page_check_status == 200:
                    return FakeResponse(200, {"id": "111", "name": "Goince"})
                return FakeResponse(400, {"error": {
                    "message": "session invalidated", "code": 190}})
            return FakeResponse(404, {})
        with mock.patch.object(self.app.requests, "get", side_effect=fake_get):
            return self.app._social_fb_paste("USER-TOKEN")

    def test_dead_page_token_refused(self):
        kind, payload, msg = self._paste_with_page_check(400)
        self.assertEqual(kind, "error")
        self.assertIn("code 190", msg)

    def test_live_page_token_staged(self):
        # FB_TOKEN_AUTOSAVE_V1: one Page = saved immediately, no pick
        # step where Test still hits the old dead token.
        kind, payload, msg = self._paste_with_page_check(200)
        self.assertEqual(kind, "saved")
        self.assertIn("Goince", msg)


if __name__ == "__main__":
    unittest.main()
