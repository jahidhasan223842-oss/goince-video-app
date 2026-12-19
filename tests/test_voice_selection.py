#!/usr/bin/env python3
"""Tests for the single voice selector (SINGLE_VOICE_SELECTOR_V1).

The generate/batch pages send ONE "voice_provider" value that picks both
the provider and the Edge gender — no separate "বাংলা ভয়েস" dropdown.
Proves, with mocked HTTP and dummy keys only (no network, no real key):
- the resolver maps new merged values to (provider, edge_voice),
- old separate voice_provider + edge_voice posts still resolve the same,
- both pages render exactly one voice selector and no stale Edge-voice
  section or help text,
- the resolved values drive the real TTS path (Edge female/male voice
  names, Gemini slot key, Auto chain order).
Run:  PYTHONPATH=/tmp/pylibs python3 -m unittest tests.test_voice_selection -v
from the app root.
"""
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DUMMY_KEYS = {f"GEMINI_TTS_API_KEY{'' if n == 1 else '_' + str(n)}": f"DUMMY-KEY-SLOT-{n}"
              for n in range(1, 9)}


class VoiceSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for name, value in DUMMY_KEYS.items():
            os.environ[name] = value
        os.environ.pop("AD_TTS_ORDER", None)
        import app as app_module
        cls.app = app_module
        cls.client = app_module.app.test_client()

    def setUp(self):
        for name in (".api_quotas.json", ".api_usage.json"):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
        for name, value in DUMMY_KEYS.items():
            os.environ[name] = value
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
        page = self.client.get("/admin/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)).group(1)
        resp = self.client.post("/admin/login", data={
            "csrf_token": csrf, "password": "DummyPass123456",
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302, "admin login should redirect")

    def _admin_csrf(self):
        page = self.client.get("/admin")
        return re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)).group(1)

    # -- 1. resolver: new merged values ----------------------------------
    def test_resolver_merged_values(self):
        resolve = self.app._resolve_voice_selection
        self.assertEqual(resolve("edge_female"), ("edge", "female"))
        self.assertEqual(resolve("edge_male"), ("edge", "male"))
        self.assertEqual(resolve("auto_male"), ("auto", "male"))
        self.assertEqual(resolve("auto"), ("auto", "female"))

    def test_resolver_legacy_providers(self):
        resolve = self.app._resolve_voice_selection
        self.assertEqual(resolve("gemini3"), ("gemini3", "female"))
        self.assertEqual(resolve("gemini8"), ("gemini8", "female"))
        # VOICE_PROVIDERS_REMOVED_V1: removed providers fall back to Auto
        # (old saved defaults / API callers keep working, never crash).
        self.assertEqual(resolve("elevenlabs"), ("auto", "female"))
        self.assertEqual(resolve("googlecloud"), ("auto", "female"))
        self.assertEqual(resolve("vexyl"), ("auto", "female"))
        self.assertEqual(resolve("edge"), ("edge", "female"))

    def test_resolver_old_style_edge_voice_kept(self):
        # Old callers send voice_provider + a separate edge_voice field:
        # the gender they picked must survive the merge.
        resolve = self.app._resolve_voice_selection
        self.assertEqual(resolve("auto", "male"), ("auto", "male"))
        self.assertEqual(resolve("edge", "male"), ("edge", "male"))
        self.assertEqual(resolve("gemini3", "male"), ("gemini3", "male"))
        self.assertEqual(resolve("auto", "bogus"), ("auto", "female"))

    def test_resolver_unknown_returns_none(self):
        self.assertIsNone(self.app._resolve_voice_selection("bogus"))
        # Empty means "not provided" -> Auto, like every call site's default.
        self.assertEqual(self.app._resolve_voice_selection(""),
                         ("auto", "female"))
        # VOICE_PROVIDERS_REMOVED_V1: custom voice ids fall back to Auto.
        self.assertEqual(
            self.app._resolve_voice_selection("custom_voice_x"),
            ("auto", "female"))

    def test_default_selection_mapping(self):
        mapping = self.app._voice_default_selection
        self.assertEqual(mapping("edge"), "edge_female")
        self.assertEqual(mapping("auto"), "auto")
        self.assertEqual(mapping("gemini3"), "gemini3")
        # VOICE_PROVIDERS_REMOVED_V1: stored removed-provider defaults
        # preselect Auto in the selector.
        self.assertEqual(mapping("elevenlabs"), "auto")
        self.assertEqual(mapping("googlecloud"), "auto")
        self.assertEqual(mapping("vexyl"), "auto")
        self.assertEqual(mapping("custom_voice_x"), "auto")
        self.assertEqual(mapping("bogus"), "auto")

    # -- 2. pages: exactly one selector, old section gone ----------------
    def _assert_single_selector_page(self, path):
        self._login()
        page = self.client.get(path)
        self.assertEqual(page.status_code, 200, f"GET {path} should be 200")
        html = page.get_data(as_text=True)
        self.assertEqual(html.count('name="voice_provider"'), 1,
                         f"{path} must have exactly one voice selector")
        self.assertNotIn('name="edge_voice"', html,
                         f"{path} must not have a separate edge_voice field")
        self.assertNotIn("বাংলা ভয়েস — কেমন শোনাবে?", html,
                         f"{path} must not have the old Bangla-voice section")
        self.assertNotIn("Voice Provider থেকে Gemini", html,
                         f"{path} must not have the stale help text")
        for value in ("auto", "auto_male", "edge_female", "edge_male",
                      "gemini", "gemini8"):
            self.assertIn(f'value="{value}"', html,
                          f"{path} selector is missing option {value}")
        # VOICE_PROVIDERS_REMOVED_V1: the removed providers must not be
        # offered in the selector at all.
        for value in ("elevenlabs", "googlecloud", "vexyl"):
            self.assertNotIn(f'value="{value}"', html,
                             f"{path} selector must not offer {value}")
        self.assertNotIn("Custom Voice API", html,
                         f"{path} selector must not offer Custom voices")

    def test_generate_page_single_selector(self):
        self._assert_single_selector_page("/admin/generate")

    def test_batch_page_single_selector(self):
        self._assert_single_selector_page("/admin/batch")

    # -- 3. resolved values drive the real TTS path ----------------------
    def test_edge_male_resolves_to_pradeep(self):
        provider, edge_voice = self.app._resolve_voice_selection("edge_male")
        calls = []
        out = str(ROOT / "out-edge-male.mp3")
        with mock.patch.object(
                self.app, "_save_bangla_voice_natural",
                side_effect=lambda text, out_path, bn_voice=None, rate='-10%', pitch='+0Hz': (
                    calls.append(bn_voice), Path(out_path).write_bytes(b"\x00" * 500))):
            session = self.app._VoiceSession(provider, edge_voice=edge_voice)
            session.speak("হ্যালো টেস্ট", out)
        self.assertEqual(calls, ["bn-BD-PradeepNeural"])

    def test_edge_female_resolves_to_nabanita(self):
        provider, edge_voice = self.app._resolve_voice_selection("edge_female")
        calls = []
        out = str(ROOT / "out-edge-female.mp3")
        with mock.patch.object(
                self.app, "_save_bangla_voice_natural",
                side_effect=lambda text, out_path, bn_voice=None, rate='-10%', pitch='+0Hz': (
                    calls.append(bn_voice), Path(out_path).write_bytes(b"\x00" * 500))):
            session = self.app._VoiceSession(provider, edge_voice=edge_voice)
            session.speak("হ্যালো টেস্ট", out)
        self.assertEqual(calls, ["bn-BD-NabanitaNeural"])

    def test_gemini_slot_via_merged_value_uses_slot_key(self):
        # The merged Gemini options are the plain slot values, so the
        # selection audit's guarantee still holds through the resolver.
        calls, fake_post = self._mock_gemini_post()
        provider, _ = self.app._resolve_voice_selection("gemini3")
        out = str(ROOT / "out-merged-gemini3.mp3")
        with mock.patch.object(self.app.requests, "post", side_effect=fake_post):
            session = self.app._VoiceSession(provider)
            session.speak("হ্যালো টেস্ট", out)
        self.assertEqual(session.provider, "gemini3")
        self.assertEqual(calls[0]["key"], "DUMMY-KEY-SLOT-3")

    def _mock_gemini_post(self):
        calls = []

        def fake_post(url, headers=None, json=None, timeout=None, **kwargs):
            key = (headers or {}).get("x-goog-api-key", "")
            calls.append({"url": url, "key": key, "body": json})
            import tests.test_gemini_selection as gemini_tests
            return gemini_tests.gemini_audio_response()

        return calls, fake_post

    # -- 4. API keeps old-style posts working -----------------------------
    def _api_scenes(self):
        return [{"label": label, "text": text} for label, text in [
            ("HOOK", "হুক"), ("PRODUCT", "পণ্য"), ("DETAILS", "বিবরণ"),
            ("PRICE", "দাম"), ("CTA", "অর্ডার করুন")]]

    def test_api_old_style_post_still_resolves(self):
        self._login()
        captured = {}

        def fake_worker(*args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs

        with mock.patch.object(self.app, "_check_public_url", return_value=None), \
                mock.patch.object(self.app, "_ad_video_worker", side_effect=fake_worker):
            resp = self.client.post("/api/ad-generate", json={
                "url": "https://example.com/product", "make_video": "yes",
                "voice_provider": "auto", "edge_voice": "male",
                "edited_scenes": self._api_scenes(),
            })
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(captured["args"][2], "auto")
        self.assertEqual(captured["kwargs"]["edge_voice"], "male")

    def test_api_merged_edge_male_resolves(self):
        self._login()
        captured = {}

        def fake_worker(*args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs

        with mock.patch.object(self.app, "_check_public_url", return_value=None), \
                mock.patch.object(self.app, "_ad_video_worker", side_effect=fake_worker):
            resp = self.client.post("/api/ad-generate", json={
                "url": "https://example.com/product", "make_video": "yes",
                "voice_provider": "edge_male",
                "edited_scenes": self._api_scenes(),
            })
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(captured["args"][2], "edge")
        self.assertEqual(captured["kwargs"]["edge_voice"], "male")

    def test_api_unknown_voice_still_400(self):
        self._login()
        with mock.patch.object(self.app, "_check_public_url", return_value=None):
            resp = self.client.post("/api/ad-generate", json={
                "url": "https://example.com/product", "make_video": "yes",
                "voice_provider": "bogus",
                "edited_scenes": self._api_scenes(),
            })
        self.assertEqual(resp.status_code, 400)

    # -- 5. plain form + batch keep working with merged values -----------
    def test_plain_form_merged_value_reaches_make_video(self):
        self._login()
        csrf = self._admin_csrf()
        product = {"title": "Test", "description": "x", "price": "৳100",
                   "url": "https://example.com/product",
                   "images": ["https://example.com/x.jpg"]}
        seen = {}

        def fake_make_video(p, scenes, **kwargs):
            seen.update(kwargs)
            return "test-video.mp4"

        with mock.patch.object(self.app, "fetch_product", return_value=product), \
                mock.patch.object(self.app, "make_video", side_effect=fake_make_video):
            resp = self.client.post("/admin/generate", data={
                "csrf_token": csrf, "url": "https://example.com/product",
                "make_video": "yes",
                "manual-scene-HOOK": "হুক", "manual-scene-PRODUCT": "পণ্য",
                "manual-scene-DETAILS": "বিবরণ", "manual-scene-PRICE": "দাম",
                "manual-scene-CTA": "অর্ডার করুন",
                "voice_provider": "edge_male",
            }, follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(seen.get("voice_provider"), "edge")
        self.assertEqual(seen.get("edge_voice"), "male")

    def test_batch_merged_value_queues_with_resolved_voice(self):
        self._login()
        csrf = self._admin_csrf()
        captured = {}

        def fake_worker(specs):
            captured["specs"] = specs

        with mock.patch.object(self.app, "_check_public_url", return_value=None), \
                mock.patch.object(self.app, "_admin_batch_worker", side_effect=fake_worker):
            resp = self.client.post("/admin/batch", data={
                "csrf_token": csrf,
                "urls": "https://example.com/product",
                "voice_provider": "gemini3",
                "scene_HOOK": "হুক", "scene_PRODUCT": "পণ্য",
                "scene_DETAILS": "বিবরণ", "scene_PRICE": "দাম",
                "scene_CTA": "অর্ডার করুন",
            }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)  # batch redirects with plain 302
        specs = captured.get("specs") or []
        self.assertEqual(len(specs), 1)
        self.assertEqual(specs[0][2], "gemini3")  # voice_provider
        self.assertEqual(specs[0][8], "female")   # edge_voice (fallback)


if __name__ == "__main__":
    unittest.main(verbosity=2)
