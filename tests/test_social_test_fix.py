#!/usr/bin/env python3
"""SOCIAL_TEST_FIX_V1 mocked tests: TikTok Test GET (was POST -> 404
live), Facebook Page fields without profile_picture_url (Graph #100
live), provider error surfacing, near-expiry token refresh."""
import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class FakeResponse:
    def __init__(self, status_code=200, json_data=None):
        self.status_code = status_code
        self._json = json_data or {}
        self.text = json.dumps(self._json)

    def json(self):
        return self._json


def acct(platform, **over):
    base = {"id": platform + ":1", "platform": platform, "label": "Goince",
            "remote_id": "1", "access_token": "DUMMY-TOKEN",
            "refresh_token": "DUMMY-REFRESH", "expires_at": None,
            "extra": {}}
    base.update(over)
    return base


class SocialTestFixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module

    def setUp(self):
        for name in (".social_accounts.json",):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass

    def tearDown(self):
        try:
            (ROOT / ".social_accounts.json").unlink()
        except OSError:
            pass

    def _seed(self, account):
        self.app._social_save({"accounts": [account], "clients": {
            "tiktok": {"client_id": "ck", "client_secret": "cs"}}})
        data = self.app._social_load()
        return data, data["accounts"][0]

    def test_tiktok_test_uses_get_with_open_id_fields(self):
        data, stored = self._seed(acct("tiktok"))
        seen = {}

        def fake_get(url, **kw):
            seen["url"] = url
            return FakeResponse(200, {"data": {"user": {
                "open_id": "1", "display_name": "Goince",
                "avatar_url": "https://example.com/tt.jpg"}},
                "error": {"code": "ok", "message": "", "log_id": "x"}})

        def fake_post(url, **kw):
            raise AssertionError("TikTok user/info must be GET, not POST")

        with mock.patch.object(self.app.requests, "get", side_effect=fake_get), \
                mock.patch.object(self.app.requests, "post", side_effect=fake_post):
            ok, msg = self.app._social_test_account_inner(stored, data)
        self.assertTrue(ok, msg)
        self.assertIn("fields=open_id,display_name,avatar_url", seen["url"])

    def test_tiktok_test_surfaces_provider_error(self):
        data, stored = self._seed(acct("tiktok"))

        def fake_get(url, **kw):
            return FakeResponse(401, {"error": {
                "code": "access_token_invalid",
                "message": "The access token is invalid.",
                "log_id": "LOG123"}})

        with mock.patch.object(self.app.requests, "get", side_effect=fake_get):
            ok, msg = self.app._social_test_account_inner(stored, data)
        self.assertFalse(ok)
        self.assertIn("access_token_invalid", msg)
        self.assertIn("LOG123", msg)
        self.assertNotIn("DUMMY-TOKEN", msg)

    def test_facebook_test_fields_have_no_profile_picture_url(self):
        data, stored = self._seed(acct("facebook"))
        seen = []

        def fake_get(url, **kw):
            seen.append(kw.get("params", {}).get("fields", ""))
            if kw.get("params", {}).get("fields") == "picture":
                return FakeResponse(200, {"picture": {"data": {
                    "url": "https://example.com/fb.jpg"}}})
            return FakeResponse(200, {"id": "1", "name": "Goince",
                                      "username": "goince"})

        with mock.patch.object(self.app.requests, "get", side_effect=fake_get):
            ok, msg = self.app._social_test_account_inner(stored, data)
        self.assertTrue(ok, msg)
        self.assertIn("id,name,username", seen)
        self.assertFalse(any("profile_picture_url" in f for f in seen))
        fresh = self.app._social_load()["accounts"][0]
        self.assertEqual((fresh.get("extra") or {}).get("picture_url"),
                         "https://example.com/fb.jpg")

    def test_facebook_picture_failure_never_fails_test(self):
        data, stored = self._seed(acct("facebook"))

        def fake_get(url, **kw):
            if kw.get("params", {}).get("fields") == "picture":
                return FakeResponse(500, {"error": {"message": "boom"}})
            return FakeResponse(200, {"id": "1", "name": "Goince"})

        with mock.patch.object(self.app.requests, "get", side_effect=fake_get):
            ok, msg = self.app._social_test_account_inner(stored, data)
        self.assertTrue(ok, msg)

    def test_instagram_test_keeps_profile_picture_url(self):
        data, stored = self._seed(acct("instagram"))
        seen = {}

        def fake_get(url, **kw):
            seen["fields"] = kw.get("params", {}).get("fields", "")
            return FakeResponse(200, {"id": "1", "username": "goince",
                "profile_picture_url": "https://example.com/ig.jpg"})

        with mock.patch.object(self.app.requests, "get", side_effect=fake_get):
            ok, msg = self.app._social_test_account_inner(stored, data)
        self.assertTrue(ok, msg)
        self.assertIn("profile_picture_url", seen["fields"])

    def test_near_expiry_tiktok_token_refreshes_on_test(self):
        account = acct("tiktok", expires_at=time.time() + 600)
        data, stored = self._seed(account)
        calls = []

        def fake_post(url, **kw):
            calls.append(("post", url, kw.get("data", {}).get("grant_type")))
            return FakeResponse(200, {
                "access_token": "NEW-TOKEN", "refresh_token": "NEW-REFRESH",
                "expires_in": 86400, "refresh_expires_in": 31536000,
                "open_id": "1", "scope": "user.info.basic"})

        def fake_get(url, **kw):
            calls.append(("get", kw.get("headers", {}).get("Authorization")))
            return FakeResponse(200, {"data": {"user": {
                "display_name": "Goince"}}, "error": {"code": "ok"}})

        with mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
                mock.patch.object(self.app.requests, "get", side_effect=fake_get):
            ok, msg = self.app._social_test_account_inner(stored, data)
        self.assertTrue(ok, msg)
        self.assertEqual(calls[0][2], "refresh_token")
        self.assertEqual(calls[1][1], "Bearer NEW-TOKEN")
        fresh = self.app._social_load()["accounts"][0]
        self.assertEqual(fresh["access_token"], "NEW-TOKEN")

    def test_refresh_failure_falls_back_to_valid_token(self):
        account = acct("tiktok", expires_at=time.time() + 600)
        data, stored = self._seed(account)

        def fake_post(url, **kw):
            return FakeResponse(400, {"error": "invalid_grant",
                                      "error_description": "expired"})

        def fake_get(url, **kw):
            self.assertEqual(kw["headers"]["Authorization"],
                             "Bearer DUMMY-TOKEN")
            return FakeResponse(200, {"data": {"user": {
                "display_name": "Goince"}}, "error": {"code": "ok"}})

        with mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
                mock.patch.object(self.app.requests, "get", side_effect=fake_get):
            ok, msg = self.app._social_test_account_inner(stored, data)
        self.assertTrue(ok, msg)


if __name__ == "__main__":
    unittest.main()
