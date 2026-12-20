#!/usr/bin/env python3
"""TIKTOK_PKCE_V1: TikTok Login Kit (Desktop) requires PKCE.

Proves, mocked/no network:
- connect redirect for TikTok carries code_challenge (HEX SHA256 of the
  session verifier, per TikTok Desktop docs) + code_challenge_method=S256,
- verifier is 43-128 unreserved chars and fresh per attempt,
- token exchange sends code_verifier; missing verifier = honest Bangla
  error, no crash, no token call,
- Facebook/YouTube authorize URLs carry no PKCE params.
Run from app root in a scratch copy:
  PYTHONPATH=/tmp/pylibs python3 -m unittest tests.test_tiktok_pkce -v
"""
import hashlib
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class FakeResponse:
    def __init__(self, status_code=200, json_data=None):
        self.status_code = status_code
        self._json = json_data if json_data is not None else {}
        self.text = json.dumps(self._json)

    def json(self):
        return self._json


class TikTokPkceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module
        cls.client = app_module.app.test_client()

    def setUp(self):
        for name in (".social_accounts.json", ".admin_auth.json"):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
        page = self.client.get("/admin/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"',
                         page.get_data(as_text=True)).group(1)
        resp = self.client.post("/admin/login", data={
            "csrf_token": csrf, "new_password": "DummyPass123456",
            "confirm_password": "DummyPass123456"}, follow_redirects=False)
        if resp.status_code != 302:
            page = self.client.get("/admin/login")
            csrf = re.search(r'name="csrf_token" value="([^"]+)"',
                             page.get_data(as_text=True)).group(1)
            self.client.post("/admin/login", data={
                "csrf_token": csrf, "password": "DummyPass123456"})
        data = {"clients": {
                    "tiktok": {"client_id": "TT-KEY-DUMMY",
                               "client_secret": "TT-SECRET-DUMMY"},
                    "facebook": {"client_id": "FB-ID-DUMMY",
                                 "client_secret": "FB-SECRET-DUMMY"},
                    "youtube": {"client_id": "YT-ID-DUMMY",
                                "client_secret": "YT-SECRET-DUMMY"}},
                "accounts": []}
        path = ROOT / ".social_accounts.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(path, 0o600)

    def tearDown(self):
        for name in (".social_accounts.json", ".admin_auth.json"):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass

    def _connect(self, platform):
        resp = self.client.get("/admin/social/connect/" + platform,
                               follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        with self.client.session_transaction() as sess:
            saved = dict(sess.get("_social_oauth_state") or {})
        return resp.headers["Location"], saved

    def test_tiktok_connect_carries_pkce_challenge(self):
        location, saved = self._connect("tiktok")
        qs = parse_qs(urlparse(location).query)
        verifier = saved.get("code_verifier") or ""
        self.assertTrue(43 <= len(verifier) <= 128, verifier)
        self.assertRegex(verifier, r"^[A-Za-z0-9\-._~]+$")
        self.assertEqual(qs["code_challenge_method"], ["S256"])
        self.assertEqual(
            qs["code_challenge"],
            [hashlib.sha256(verifier.encode("ascii")).hexdigest()])
        self.assertNotIn(verifier, location)  # verifier itself never sent
        # Fresh verifier on the next attempt.
        _, saved2 = self._connect("tiktok")
        self.assertNotEqual(saved2.get("code_verifier"), verifier)

    def test_other_platforms_have_no_pkce_params(self):
        for platform in ("facebook", "youtube"):
            location, saved = self._connect(platform)
            self.assertNotIn("code_challenge", location, platform)
            self.assertEqual(saved.get("code_verifier"), "", platform)

    def test_token_exchange_sends_verifier(self):
        captured = {}

        def fake_post(url, data=None, **kw):
            captured.update(data or {})
            return FakeResponse(200, {"data": {
                "access_token": "TT-ACCESS-DUMMY",
                "refresh_token": "TT-REFRESH-DUMMY", "expires_in": 86400,
                "open_id": "tt-open-1", "scope": "video.publish"}})

        with self.app.app.test_request_context("/"):
            with mock.patch.object(self.app.requests, "post",
                                   side_effect=fake_post):
                tokens, err = self.app._social_exchange_code(
                    "tiktok",
                    {"client_id": "TT-KEY-DUMMY",
                     "client_secret": "TT-SECRET-DUMMY"},
                    "CODE-DUMMY", code_verifier="v" * 64)
        self.assertIsNone(err)
        self.assertEqual(tokens["access_token"], "TT-ACCESS-DUMMY")
        self.assertEqual(captured["code_verifier"], "v" * 64)
        self.assertEqual(captured["grant_type"], "authorization_code")

    def test_missing_verifier_honest_error_no_token_call(self):
        with self.app.app.test_request_context("/"):
            with mock.patch.object(self.app.requests, "post") as post:
                tokens, err = self.app._social_exchange_code(
                    "tiktok",
                    {"client_id": "TT-KEY-DUMMY",
                     "client_secret": "TT-SECRET-DUMMY"},
                    "CODE-DUMMY")
        self.assertIsNone(tokens)
        self.assertIn("আবার Connect চাপুন", err)
        post.assert_not_called()

    def _exchange(self, body, status=200):
        with self.app.app.test_request_context("/"):
            with mock.patch.object(
                    self.app.requests, "post",
                    return_value=FakeResponse(status, body)):
                return self.app._social_exchange_code(
                    "tiktok",
                    {"client_id": "TT-KEY-DUMMY",
                     "client_secret": "TT-SECRET-DUMMY"},
                    "CODE-DUMMY", code_verifier="v" * 64)

    def test_token_exchange_flat_success(self):
        # Real TikTok /v2/oauth/token/ success body is FLAT (no data).
        tokens, err = self._exchange({
            "access_token": "TT-ACCESS-DUMMY", "expires_in": 86400,
            "open_id": "tt-open-1", "refresh_token": "TT-REFRESH-DUMMY",
            "refresh_expires_in": 31536000,
            "scope": "user.info.basic,video.publish",
            "token_type": "Bearer"})
        self.assertIsNone(err)
        self.assertEqual(tokens["access_token"], "TT-ACCESS-DUMMY")
        self.assertEqual(tokens["refresh_token"], "TT-REFRESH-DUMMY")
        self.assertEqual(tokens["refresh_expires_in"], 31536000)
        self.assertEqual(tokens["open_id"], "tt-open-1")

    def test_token_exchange_error_surfaces_description(self):
        tokens, err = self._exchange({
            "error": "invalid_grant",
            "error_description": "Authorization code is expired.",
            "log_id": "LOGDUMMY"}, status=200)
        self.assertIsNone(tokens)
        self.assertEqual(
            err, "invalid_grant: Authorization code is expired.")
        self.assertNotIn("TT-SECRET-DUMMY", err)

    def test_token_exchange_missing_token_honest_error(self):
        tokens, err = self._exchange({"unexpected": True}, status=200)
        self.assertIsNone(tokens)
        self.assertIn("TikTok token exchange", err)
        self.assertIn("HTTP 200", err)


if __name__ == "__main__":
    unittest.main()
