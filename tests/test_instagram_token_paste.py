#!/usr/bin/env python3
"""INSTAGRAM_TOKEN_PASTE_V1 mocked tests (2026-12-23): Instagram card
had only OAuth Connect, which Meta rejects for the local http
callback ("Can't load URL"). Now token paste like Facebook: validate,
permissions, long-lived exchange, resolve instagram_business_account,
verify Page token, save + auto-Test."""
import json
import sys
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


PERMS = ["instagram_basic", "instagram_content_publish",
         "pages_show_list", "pages_read_engagement"]


def make_get(perms=PERMS, ig=True, dead=False):
    def fake_get(url, **kw):
        params = kw.get("params") or {}
        if url.endswith("/me/permissions"):
            return FakeResponse(200, {"data": [
                {"permission": p, "status": "granted"} for p in perms]})
        if url.endswith("/oauth/access_token"):
            return FakeResponse(200, {"access_token": "LONG-TOKEN",
                                      "expires_in": 5184000})
        if url.endswith("/me/accounts"):
            page = {"id": "1526", "name": "Goince",
                    "access_token": "PAGE-TOKEN"}
            if ig:
                page["instagram_business_account"] = {
                    "id": "1784", "username": "goince0",
                    "profile_picture_url": "https://cdn.example/ig.jpg"}
            return FakeResponse(200, {"data": [page]})
        if url.endswith("/1784"):
            if dead:
                return FakeResponse(400, {"error": {
                    "message": "Session invalidated (code 190)", "code": 190}})
            return FakeResponse(200, {"id": "1784", "username": "goince0",
                                      "profile_picture_url": "https://cdn.example/ig.jpg"})
        if url.endswith("/me"):
            return FakeResponse(200, {"id": "999", "name": "Jahid"})
        return FakeResponse(404, {"error": {"message": "nope " + url}})
    return fake_get


class InstagramTokenPasteTests(unittest.TestCase):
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

    def test_paste_saves_ig_account_and_tests(self):
        with mock.patch.object(self.app.requests, "get", side_effect=make_get()):
            kind, count, msg = self.app._social_ig_paste("USER-TOKEN")
        self.assertEqual(kind, "saved", msg)
        self.assertIn("@goince0", msg)
        self.assertIn("long-lived", msg)
        self.assertIn("Test: ✅", msg)
        accts = self.app._social_load()["accounts"]
        self.assertEqual(len(accts), 1)
        a = accts[0]
        self.assertEqual(a["id"], "instagram:1784")
        self.assertEqual(a["platform"], "instagram")
        self.assertEqual(a["remote_id"], "1784")
        self.assertEqual(a["access_token"], "PAGE-TOKEN")
        self.assertEqual(a["extra"]["auth_method"], "token")
        self.assertEqual(a["extra"]["page_id"], "1526")

    def test_missing_publish_permission_refused(self):
        with mock.patch.object(self.app.requests, "get",
                               side_effect=make_get(perms=["instagram_basic"])):
            kind, count, msg = self.app._social_ig_paste("USER-TOKEN")
        self.assertEqual(kind, "error")
        self.assertIn("instagram_content_publish", msg)
        self.assertEqual(self.app._social_load()["accounts"], [])

    def test_no_linked_ig_account_named(self):
        with mock.patch.object(self.app.requests, "get",
                               side_effect=make_get(ig=False)):
            kind, count, msg = self.app._social_ig_paste("USER-TOKEN")
        self.assertEqual(kind, "error")
        self.assertIn("Linked accounts", msg)
        self.assertEqual(self.app._social_load()["accounts"], [])

    def test_dead_page_token_never_saved(self):
        with mock.patch.object(self.app.requests, "get",
                               side_effect=make_get(dead=True)):
            kind, count, msg = self.app._social_ig_paste("USER-TOKEN")
        self.assertEqual(kind, "error")
        self.assertIn("code 190", msg)
        self.assertEqual(self.app._social_load()["accounts"], [])

    def test_card_has_token_field(self):
        html = (ROOT / "templates" / "admin_social.html").read_text(encoding="utf-8")
        self.assertIn('id="ig-token-paste"', html)
        self.assertIn('value="paste_instagram_token"', html)
        self.assertIn('name="ig_token"', html)
        self.assertIn("instagram_content_publish", html)


if __name__ == "__main__":
    unittest.main()
