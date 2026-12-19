#!/usr/bin/env python3
"""Mocked tests for the Gemini voice selection path (no network, dummy keys only).

GEMINI_SELECTION_AUDIT_V1: proves, with mocked HTTP, that
- an explicitly chosen Gemini slot is really called with that slot's key,
- a 429 on one slot moves to the next slot (not straight to Edge),
- all Gemini slots failing falls back to Edge and the session records it,
- a daily-quota 429 puts EVERY Gemini slot (not just slot 1) on cooldown
  until the next Pacific midnight,
- Remove really removes a key that also lives in .env (and warns if not),
- the Test button calls the real Gemini endpoint with the slot's key and
  reports 401 as a bad key,
- the plain-form result page shows which voice actually spoke.
Run:  PYTHONPATH=/tmp/pylibs python3 -m unittest tests.test_gemini_selection -v
from the app root. No real API key is used anywhere here.
"""
import base64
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

DUMMY_KEYS = {f"GEMINI_TTS_API_KEY{'' if n == 1 else '_' + str(n)}": f"DUMMY-KEY-SLOT-{n}"
              for n in range(1, 9)}


class FakeResponse:
    def __init__(self, status_code=200, text="", headers=None, json_data=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}
        self._json = json_data

    def json(self):
        if self._json is not None:
            return self._json
        return json.loads(self.text or "{}")


def gemini_audio_response():
    import math
    import struct
    samples = [int(12000 * math.sin(2 * math.pi * 440 * i / 24000)) for i in range(4800)]
    pcm = base64.b64encode(struct.pack("<%dh" % len(samples), *samples)).decode()
    return FakeResponse(200, json_data={
        "candidates": [{"content": {"parts": [
            {"inlineData": {"mimeType": "audio/L16;codec=pcm;rate=24000", "data": pcm}}]}}]})


class GeminiSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for name, value in DUMMY_KEYS.items():
            os.environ[name] = value
        os.environ.pop("AD_TTS_ORDER", None)
        import app as app_module
        cls.app = app_module
        cls.client = app_module.app.test_client()

    def setUp(self):
        # Fresh quota/usage state per test so cooldowns cannot leak across tests.
        for name in (".api_quotas.json", ".api_usage.json"):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
        for name, value in DUMMY_KEYS.items():
            os.environ[name] = value
        # No .env in the test copy unless a test creates one.
        try:
            (ROOT / ".env").unlink()
        except OSError:
            pass

    def tearDown(self):
        for name in (".api_quotas.json", ".api_usage.json", ".env", ".api_keys.json",
                     ".admin_auth.json", ".admin_settings.json"):
            try:
                (ROOT / name).unlink()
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
        # Password already set by an earlier test: log in with it instead.
        page = self.client.get("/admin/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)).group(1)
        resp = self.client.post("/admin/login", data={
            "csrf_token": csrf, "password": "DummyPass123456",
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302, "admin login should redirect")

    def _admin_csrf(self):
        page = self.client.get("/admin")
        return re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)).group(1)

    def _mock_post(self, behaviour):
        """behaviour: dict key -> FakeResponse, or callable(key, url, body) -> FakeResponse."""
        calls = []

        def fake_post(url, headers=None, json=None, timeout=None, **kwargs):
            key = (headers or {}).get("x-goog-api-key", "")
            calls.append({"url": url, "key": key, "body": json})
            if callable(behaviour):
                return behaviour(key, url, json)
            return behaviour.get(key, FakeResponse(401, text="API key not valid."))

        return calls, fake_post

    # -- 1. explicit slot is honoured ------------------------------------
    def test_explicit_slot3_uses_slot3_key(self):
        calls, fake_post = self._mock_post(lambda k, u, b: gemini_audio_response())
        out = str(ROOT / "out-slot3.mp3")
        with mock.patch.object(self.app.requests, "post", side_effect=fake_post):
            session = self.app._VoiceSession("gemini3")
            session.speak("হ্যালো টেস্ট", out)
        self.assertEqual(session.provider, "gemini3")
        self.assertEqual(len(calls), 1)
        self.assertIn("gemini-2.5-flash-preview-tts", calls[0]["url"])
        self.assertEqual(calls[0]["key"], "DUMMY-KEY-SLOT-3")
        self.assertEqual(calls[0]["body"]["generationConfig"]["speechConfig"]
                         ["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"], "Kore")

    # -- 2. 429 moves to the next slot ------------------------------------
    def test_slot3_429_moves_to_slot4_not_edge(self):
        # Explicit order after the chosen slot is the remaining slots 1-8
        # in numeric order, then Edge. Fail 3, 1 and 2 so slot 4 must speak.
        def behaviour(key, url, body):
            if key in ("DUMMY-KEY-SLOT-3", "DUMMY-KEY-SLOT-1", "DUMMY-KEY-SLOT-2"):
                return FakeResponse(429, text="Quota exceeded for quota metric, requests per day",
                                    headers={"Retry-After": "3600"})
            return gemini_audio_response()

        calls, fake_post = self._mock_post(behaviour)
        edge_calls = []
        out = str(ROOT / "out-slot4.mp3")
        with mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
                mock.patch.object(self.app, "_save_bangla_voice_natural",
                                  side_effect=lambda *a, **k: edge_calls.append(a)):
            session = self.app._VoiceSession("gemini3")
            session.speak("হ্যালো টেস্ট", out)
        self.assertEqual(session.provider, "gemini4")
        self.assertEqual([c["key"] for c in calls],
                         ["DUMMY-KEY-SLOT-3", "DUMMY-KEY-SLOT-1",
                          "DUMMY-KEY-SLOT-2", "DUMMY-KEY-SLOT-4"])
        self.assertEqual(edge_calls, [])

    # -- 3. all Gemini fail -> Edge, session records it -------------------
    def test_all_gemini_fail_then_edge(self):
        calls, fake_post = self._mock_post(lambda k, u, b: FakeResponse(
            401, text="API key not valid. Please pass a valid API key."))
        edge_calls = []

        def fake_edge(text, out_path, bn_voice=None, rate='-10%', pitch='+0Hz'):
            edge_calls.append(text)
            Path(out_path).write_bytes(b"\x00" * 500)

        out = str(ROOT / "out-edge.mp3")
        with mock.patch.object(self.app.requests, "post", side_effect=fake_post), \
                mock.patch.object(self.app, "_save_bangla_voice_natural", side_effect=fake_edge):
            session = self.app._VoiceSession("gemini5")
            session.speak("হ্যালো টেস্ট", out)
        self.assertEqual(session.provider, "edge")
        self.assertEqual(len(calls), 8)  # all 8 Gemini slots tried, in order
        self.assertEqual([c["key"] for c in calls],
                         [f"DUMMY-KEY-SLOT-{n}" for n in (5, 1, 2, 3, 4, 6, 7, 8)])
        self.assertEqual(len(edge_calls), 1)

    # -- 4. auto order: Gemini slots first, then Edge ---------------------
    def test_auto_order_gemini_first_then_edge(self):
        for name in list(DUMMY_KEYS):
            if name not in ("GEMINI_TTS_API_KEY_2", "GEMINI_TTS_API_KEY_5"):
                os.environ.pop(name, None)
        order = self.app._tts_order()
        self.assertEqual(order[:3], ["gemini2", "gemini5", "edge"])

    # -- 5. daily-quota cooldown applies to every Gemini slot ------------
    def test_daily_quota_cooldown_applies_to_slot3(self):
        now = time.time()
        resp = FakeResponse(429, text="Quota exceeded for quota metric, requests per day")
        self.app._api_quota_handle_response("gemini3", "voice", resp)
        state = self.app._api_quota_load()
        cd = state.get("cooldowns", {}).get("voice:gemini3", {})
        self.assertTrue(cd.get("until", 0) - now > 3600,
                        f"slot 3 daily-quota cooldown should last until Pacific midnight, got {cd}")
        self.assertEqual(cd.get("quota_state"), "quota_exhausted")

    def test_daily_quota_cooldown_applies_to_slot1(self):
        now = time.time()
        resp = FakeResponse(429, text="Quota exceeded for quota metric, requests per day")
        self.app._api_quota_handle_response("gemini", "voice", resp)
        state = self.app._api_quota_load()
        cd = state.get("cooldowns", {}).get("voice:gemini", {})
        self.assertTrue(cd.get("until", 0) - now > 3600)

    # -- 6. Remove really removes a key that also lives in .env ----------
    def test_remove_key_also_in_dotenv_stays_removed(self):
        (ROOT / ".env").write_text("GEMINI_TTS_API_KEY_3=DUMMY-ENV-KEY-3\n", encoding="utf-8")
        (ROOT / ".api_keys.json").write_text(
            json.dumps({"GEMINI_TTS_API_KEY_3": "DUMMY-SAVED-KEY-3"}), encoding="utf-8")
        self._login()
        csrf = self._admin_csrf()
        page = self.client.post("/admin", data={
            "csrf_token": csrf, "action": "remove_key",
            "key_name": "GEMINI_TTS_API_KEY_3", "gemini_slot": "3",
        })
        text = page.get_data(as_text=True)
        self.assertIn("মুছে ফেলা হয়েছে", text)
        # The key must NOT come back into the running process from .env...
        self.assertFalse((os.environ.get("GEMINI_TTS_API_KEY_3") or "").strip(),
                         "removed key resurrected from .env into the running process")
        # ...and the panel must show the slot as not set (বসানো হয়নি) afterwards.
        page2 = self.client.get("/admin")
        text2 = page2.get_data(as_text=True)
        self.assertIn("বসানো হয়নি", text2)
        # ...and the admin must be warned that .env still holds the key.
        self.assertIn(".env", text, "remove message should warn the key also lives in .env")

    # -- 7. Test button: real call with the slot's key --------------------
    def test_test_button_uses_slot_key_and_reports_success(self):
        (ROOT / ".api_keys.json").write_text(
            json.dumps({"GEMINI_TTS_API_KEY_4": "DUMMY-KEY-SLOT-4"}), encoding="utf-8")
        calls, fake_post = self._mock_post(lambda k, u, b: gemini_audio_response())
        self._login()
        csrf = self._admin_csrf()
        with mock.patch.object(self.app.requests, "post", side_effect=fake_post):
            page = self.client.post("/admin", data={
                "csrf_token": csrf, "action": "test_gemini_key",
                "gemini_slot": "4", "api_key_value": "",
            })
        text = page.get_data(as_text=True)
        self.assertIn("SUCCESS", text)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["key"], "DUMMY-KEY-SLOT-4")

    def test_test_button_cooldown_reports_cooldown(self):
        # Slot 4 is on cooldown from an earlier 429: Test must say so
        # instead of reporting a generic failure or a bad key.
        resp = FakeResponse(429, text="Quota exceeded for quota metric, requests per day")
        self.app._api_quota_handle_response("gemini4", "voice", resp)
        (ROOT / ".api_keys.json").write_text(
            json.dumps({"GEMINI_TTS_API_KEY_4": "DUMMY-KEY-SLOT-4"}), encoding="utf-8")
        self._login()
        csrf = self._admin_csrf()
        page = self.client.post("/admin", data={
            "csrf_token": csrf, "action": "test_gemini_key",
            "gemini_slot": "4", "api_key_value": "",
        })
        self.assertIn("cooldown", page.get_data(as_text=True))

    def test_test_button_401_reports_bad_key(self):
        calls, fake_post = self._mock_post(lambda k, u, b: FakeResponse(
            401, text="API key not valid. Please pass a valid API key."))
        self._login()
        csrf = self._admin_csrf()
        with mock.patch.object(self.app.requests, "post", side_effect=fake_post):
            page = self.client.post("/admin", data={
                "csrf_token": csrf, "action": "test_gemini_key",
                "gemini_slot": "4", "api_key_value": "",
            })
        text = page.get_data(as_text=True)
        self.assertIn("key সঠিক নয়", text)
        self.assertEqual(calls[0]["key"], "DUMMY-KEY-SLOT-4")

    # -- 8. generate page tells the truth about fallback ------------------
    def test_generate_page_does_not_claim_no_fallback(self):
        source = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("অন্য provider-এ যাবে না", source)
        self.assertNotIn("Edge TTS আগে চেষ্টা করবে", source)

    def test_api_panel_warns_about_dotenv_keys(self):
        # ADMIN_UI_FIX_V1: developer text removed — the panel warns in
        # plain Bangla instead of naming the .env file.
        source = (ROOT / "templates" / "admin_panel.html").read_text(encoding="utf-8")
        self.assertNotIn(".env", source)
        self.assertIn("আর ব্যবহার হবে না", source)

    # -- 9. plain-form result shows the voice that actually spoke --------
    def test_plain_form_result_records_actual_voice(self):
        self._login()
        csrf = self._admin_csrf()
        product = {"title": "Test", "description": "x", "price": "৳100",
                   "url": "https://example.com/product",
                   "images": ["https://example.com/x.jpg"]}

        def fake_make_video(p, scenes, **kwargs):
            self.app._AD_VIDEO_PROGRESS_LOCAL.voice_provider = "edge"
            return "test-video.mp4"

        with mock.patch.object(self.app, "fetch_product", return_value=product), \
                mock.patch.object(self.app, "make_video", side_effect=fake_make_video):
            resp = self.client.post("/admin/generate", data={
                "csrf_token": csrf, "url": "https://example.com/product",
                "make_video": "yes",
                "manual-scene-HOOK": "হুক", "manual-scene-PRODUCT": "পণ্য",
                "manual-scene-DETAILS": "বিবরণ", "manual-scene-PRICE": "দাম",
                "manual-scene-CTA": "অর্ডার করুন",
                "voice_provider": "gemini3",
            }, follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        job = re.search(r"job=([a-f0-9]{32})", resp.headers["Location"]).group(1)
        state = json.loads((ROOT / "job_state" / f"{job}.json").read_text(encoding="utf-8"))
        self.assertEqual(state.get("voice_provider"), "edge",
                         "plain-form result must record the voice that actually spoke")
        page = self.client.get(f"/admin/generate?job={job}")
        self.assertIn("Edge", page.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
