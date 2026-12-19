#!/usr/bin/env python3
"""DEMO1_UI_V1 tests (offline, dummy data only).

Demo 1 UI for generate / batch / scheduled:
- step row, chip selectors driving the existing selects, sticky Reel
  live preview + settings summary, per-scene duration spans;
- every pre-existing id/name/JS hook preserved;
- POST /admin/voice-preview AJAX JSON (generate voice mapping,
  CSRF, honest errors) with the old redirect flow untouched;
- GET /api/product-preview (admin-only, http/https validation,
  honest error JSON);
- scheduled stat cards + status tabs + folded bulk schedule.
No network: fetch_product and _tts_call are mocked.
"""
import json
import re
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class Demo1UiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module
        cls.client = app_module.app.test_client()

    def tearDown(self):
        for name in (".admin_auth.json", ".admin_secret_key",
                     ".scheduled_posts.json", ".social_accounts.json",
                     ".api_quotas.json", ".api_usage.json"):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
        preview_dir = ROOT / ".admin_voice_previews"
        if preview_dir.is_dir():
            for f in preview_dir.glob("*.mp3"):
                try:
                    f.unlink()
                except OSError:
                    pass

    def _login(self):
        page = self.client.get("/admin/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"',
                         page.get_data(as_text=True)).group(1)
        resp = self.client.post("/admin/login", data={
            "csrf_token": csrf, "new_password": "DummyPass123456",
            "confirm_password": "DummyPass123456",
        }, follow_redirects=False)
        if resp.status_code == 302:
            return
        page = self.client.get("/admin/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"',
                         page.get_data(as_text=True)).group(1)
        resp = self.client.post("/admin/login", data={
            "csrf_token": csrf, "password": "DummyPass123456",
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)

    def _csrf(self, path="/admin/generate"):
        page = self.client.get(path)
        return re.search(r'name="csrf_token" value="([^"]+)"',
                         page.get_data(as_text=True)).group(1)

    # -- generate page ---------------------------------------------------
    def test_generate_demo_markup_and_preserved_hooks(self):
        self._login()
        html = self.client.get("/admin/generate").get_data(as_text=True)
        for marker in ("demo1-steps", "প্রোডাক্ট", "স্ক্রিপ্ট",
                       "মোশন ও ভিন্নতা", "তৈরি করুন",
                       'id="demo1-preview"', 'id="demo1-reel"',
                       'id="demo1-prod-img"', 'id="demo1-subs"',
                       'id="demo1-sum-size"', 'id="demo1-sum-duration"',
                       'id="demo1-sum-voice"', 'id="demo1-sum-variation"',
                       'id="demo1-sum-music"', 'id="demo1-voice-listen"',
                       "▶ শুনুন", "লাইভ প্রিভিউ",
                       'data-chip-target="video-size"',
                       'data-chip-target="tts-provider"',
                       'data-chip-target="photo-interval"',
                       "/api/product-preview", "/admin/voice-preview"):
            self.assertIn(marker, html, marker)
        for label in ("HOOK", "PRODUCT", "DETAILS", "PRICE", "CTA"):
            self.assertIn('data-demo1-scene-dur="%s"' % label, html)
            self.assertIn('id="manual-scene-%s"' % label, html)
            self.assertIn('name="manual-scene-%s"' % label, html)
        for kept in ('id="url"', 'name="url"', 'id="product-video-count"',
                     'id="video-size"', 'name="video_size"',
                     'id="tts-provider"', 'name="voice_provider"',
                     'value="gemini8"', 'id="motion-enabled"',
                     'name="motion_enabled"', 'id="motion-preset-1"',
                     'id="motion-preset-4"', 'id="apply-motion-all"',
                     'id="variation-strength"', 'id="variation-mode"',
                     'id="variation-seed"', 'id="variation-reroll"',
                     'id="vary-voice"', 'id="vary-bgm"',
                     'id="bgm-enabled"', 'id="subtitles-enabled"',
                     'id="photo-interval"', 'name="photo_interval"',
                     'id="supplier-clip-file"', 'id="supplier-clip-id"',
                     'id="supplier-clip-placement"',
                     'id="ai-extra-photos-btn"', 'id="ai-extra-photo-ids"',
                     'id="gen-draft-clear"', 'id="gen-draft-status"',
                     'id="async-progress-overlay"', 'id="async-result"',
                     'name="make_video"', "GEN_DRAFT", "gen-char-count",
                     'id="script-duration"'):
            self.assertIn(kept, html, kept)
        # composer before preview in DOM (mobile composer-first)
        self.assertLess(html.index('id="url"'),
                        html.index('id="demo1-preview"'))

    # -- batch page --------------------------------------------------------
    def test_batch_demo_markup_and_preserved_hooks(self):
        self._login()
        html = self.client.get("/admin/batch").get_data(as_text=True)
        for marker in ("demo1-steps", 'id="demo1-preview"',
                       'id="demo1-sum-links"', 'id="demo1-voice-listen"',
                       'data-chip-target="video-size"',
                       'data-chip-target="tts-provider"'):
            self.assertIn(marker, html, marker)
        for label in ("HOOK", "PRODUCT", "DETAILS", "PRICE", "CTA"):
            self.assertIn('data-demo1-scene-dur="%s"' % label, html)
            self.assertIn('id="scene_%s"' % label, html)
            self.assertIn('name="scene_%s"' % label, html)
        for kept in ('id="urls"', 'name="urls"', 'id="urls-count"',
                     'id="video-size"', 'name="video_size"',
                     'id="tts-provider"', 'name="voice_provider"',
                     'value="gemini8"', 'id="motion-enabled"',
                     'id="motion_preset_1"', 'id="motion_preset_4"',
                     'id="batch-apply-motion-all"',
                     'id="variation-strength"', 'id="variation-mode"',
                     'id="variation-seed"', 'id="variation-reroll"',
                     'id="vary-voice"', 'id="vary-bgm"',
                     'id="bgm-enabled"', 'id="subtitles-enabled"',
                     'id="photo-interval"',
                     'id="supplier-clip-file"', 'id="supplier-clip-id"',
                     'id="supplier-clip-placement"',
                     'id="gen-draft-clear"', "GEN_DRAFT",
                     "সব ভিডিও বানানো শুরু করুন", "সাম্প্রতিক কাজ"):
            self.assertIn(kept, html, kept)
        self.assertLess(html.index('id="urls"'),
                        html.index('id="demo1-preview"'))

    # -- product preview API ---------------------------------------------
    def test_product_preview_auth_and_validation(self):
        fresh = self.app.app.test_client()
        resp = fresh.get("/api/product-preview?url=https://example.com/p",
                         headers={"Accept": "application/json"})
        self.assertEqual(resp.status_code, 401)
        self.assertFalse(resp.get_json()["ok"])
        self._login()
        for url, code in (("", 400), ("ftp://example.com/p", 400),
                          ("not-a-url", 400),
                          ("http://127.0.0.1/admin", 400)):
            resp = self.client.get("/api/product-preview",
                                   query_string={"url": url})
            self.assertEqual(resp.status_code, code, url)
            self.assertFalse(resp.get_json()["ok"], url)
            self.assertTrue(resp.get_json()["error"], url)

    def test_product_preview_success_and_honest_errors(self):
        self._login()
        product = {"title": "Test Chopper", "price": "৳500",
                   "image": "https://cdn.example.com/a.jpg",
                   "images": ["https://cdn.example.com/a.jpg",
                              "https://cdn.example.com/b.jpg"]}
        with mock.patch.object(self.app, "_check_public_url",
                               return_value=None), \
                mock.patch.object(self.app, "fetch_product",
                                  return_value=product):
            resp = self.client.get(
                "/api/product-preview",
                query_string={"url": "https://example.com/product/7"})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["title"], "Test Chopper")
        self.assertEqual(data["image"], product["image"])
        self.assertEqual(data["images"], product["images"])
        self.assertEqual(data["price"], "৳500")
        with mock.patch.object(self.app, "_check_public_url",
                               return_value=None), \
                mock.patch.object(self.app, "fetch_product",
                                  side_effect=RuntimeError("boom")):
            resp = self.client.get(
                "/api/product-preview",
                query_string={"url": "https://example.com/product/7"})
        self.assertEqual(resp.status_code, 502)
        self.assertFalse(resp.get_json()["ok"])
        with mock.patch.object(self.app, "_check_public_url",
                               return_value=None), \
                mock.patch.object(self.app, "fetch_product",
                                  return_value={"title": "", "image": "",
                                                "images": [], "price": ""}):
            resp = self.client.get(
                "/api/product-preview",
                query_string={"url": "https://example.com/product/7"})
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(resp.get_json()["ok"])

    # -- voice preview -----------------------------------------------------
    def _fake_tts(self, calls):
        def fake(provider, text, out):
            calls.append((provider, text))
            Path(out).write_bytes(b"\xff\xfb" + b"\x00" * 300)
        return fake

    def test_voice_preview_ajax_mapping_csrf_and_errors(self):
        fresh = self.app.app.test_client()
        resp = fresh.post("/admin/voice-preview",
                          data={"ajax": "1", "preview_provider": "auto"},
                          headers={"Accept": "application/json"})
        self.assertEqual(resp.status_code, 401)
        self._login()
        csrf = self._csrf()
        # CSRF required
        resp = self.client.post("/admin/voice-preview",
                                data={"ajax": "1",
                                      "preview_provider": "auto",
                                      "preview_text": "হ্যালো"},
                                headers={"Accept": "application/json"})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.get_json()["ok"])
        calls = []
        with mock.patch.object(self.app, "_tts_call",
                               side_effect=self._fake_tts(calls)):
            for choice, provider in (("auto", "edge"),
                                     ("auto_male", "edge"),
                                     ("edge_female", "edge"),
                                     ("edge_male", "edge"),
                                     ("gemini", "gemini"),
                                     ("gemini3", "gemini3"),
                                     ("gemini8", "gemini8")):
                resp = self.client.post(
                    "/admin/voice-preview",
                    data={"csrf_token": csrf, "ajax": "1",
                          "preview_provider": choice,
                          "preview_text": "রান্নাঘরে পেঁয়াজ কাটতে"},
                    headers={"Accept": "application/json"})
                self.assertEqual(resp.status_code, 200, choice)
                data = resp.get_json()
                self.assertTrue(data["ok"], choice)
                self.assertEqual(data["provider"], provider, choice)
                self.assertIn("/admin/voice-preview/", data["audio_url"])
            # empty text -> sample text, still works
            resp = self.client.post(
                "/admin/voice-preview",
                data={"csrf_token": csrf, "ajax": "1",
                      "preview_provider": "auto", "preview_text": ""},
                headers={"Accept": "application/json"})
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(calls[-1][1])
        self.assertEqual([c[0] for c in calls],
                         ["edge", "edge", "edge", "edge",
                          "gemini", "gemini3", "gemini8", "edge"])
        # invalid provider / too-long text -> honest JSON errors
        resp = self.client.post(
            "/admin/voice-preview",
            data={"csrf_token": csrf, "ajax": "1",
                  "preview_provider": "nope", "preview_text": "হ্যালো"},
            headers={"Accept": "application/json"})
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post(
            "/admin/voice-preview",
            data={"csrf_token": csrf, "ajax": "1",
                  "preview_provider": "auto", "preview_text": "ক" * 701},
            headers={"Accept": "application/json"})
        self.assertEqual(resp.status_code, 400)
        # TTS failure -> 502 JSON, never a fake success
        with mock.patch.object(self.app, "_tts_call",
                               side_effect=RuntimeError("no key")):
            resp = self.client.post(
                "/admin/voice-preview",
                data={"csrf_token": csrf, "ajax": "1",
                      "preview_provider": "gemini",
                      "preview_text": "হ্যালো"},
                headers={"Accept": "application/json"})
        self.assertEqual(resp.status_code, 502)
        self.assertFalse(resp.get_json()["ok"])

    def test_voice_preview_old_redirect_flow_preserved(self):
        self._login()
        csrf = self._csrf("/admin/voice-settings")
        calls = []
        with mock.patch.object(self.app, "_tts_call",
                               side_effect=self._fake_tts(calls)):
            resp = self.client.post(
                "/admin/voice-preview",
                data={"csrf_token": csrf, "preview_provider": "edge",
                      "preview_text": "হ্যালো"},
                follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("voice-settings", resp.headers.get("Location", ""))
        resp = self.client.post(
            "/admin/voice-preview",
            data={"csrf_token": csrf, "preview_provider": "nope",
                  "preview_text": "হ্যালো"},
            follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("voice-settings", resp.headers.get("Location", ""))
        resp = self.client.post(
            "/admin/voice-preview",
            data={"csrf_token": csrf, "preview_provider": "edge",
                  "preview_text": ""},
            follow_redirects=False)
        self.assertEqual(resp.status_code, 302)

    # -- scheduled ---------------------------------------------------------
    def _seed_posts(self):
        now = time.time()
        tomorrow = now + 86400
        import datetime as dt
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Dhaka")
        tmr = dt.datetime.fromtimestamp(tomorrow, tz=tz).replace(
            hour=21, minute=0, second=0, microsecond=0)
        base = {"video": "demo.mp4", "caption": "ক্যাশ অন ডেলিভারি",
                "account_ids": ["facebook:1"],
                "account_labels": {"facebook:1": "Goince"},
                "created_at": now - 3600, "results": [], "error": "",
                "note": "", "late": False}
        posts = [
            dict(base, id="p-wait", status="scheduled",
                 scheduled_at=tmr.timestamp(),
                 scheduled_at_text=tmr.strftime("%Y-%m-%d %H:%M"),
                 sent_at=None),
            dict(base, id="p-sent", status="sent",
                 scheduled_at=now - 7200,
                 scheduled_at_text="2026-12-19 21:00", sent_at=now - 60),
            dict(base, id="p-partial", status="partial",
                 scheduled_at=now - 7200,
                 scheduled_at_text="2026-12-19 21:00", sent_at=now - 60),
            dict(base, id="p-fail", status="failed",
                 scheduled_at=now - 7200,
                 scheduled_at_text="2026-12-19 21:00", sent_at=None,
                 error="upload failed"),
            dict(base, id="p-cancel", status="cancelled",
                 scheduled_at=now - 7200,
                 scheduled_at_text="2026-12-19 21:00", sent_at=None),
        ]
        (ROOT / ".scheduled_posts.json").write_text(
            json.dumps({"posts": posts}, ensure_ascii=False),
            encoding="utf-8")
        return tmr

    def test_scheduled_stats_tabs_and_bulk_fold(self):
        self._login()
        self._seed_posts()
        html = self.client.get("/admin/social/scheduled").get_data(
            as_text=True)
        for marker in ("demo1-stats", "অপেক্ষায়", "পরের পোস্ট",
                       "এই সপ্তাহে পাঠানো", "ব্যর্থ — আবার পাঠানো যাবে",
                       'data-demo1-tab="waiting"',
                       'data-demo1-tab="sent"',
                       'data-demo1-tab="failed"',
                       'data-demo1-tab="all"',
                       'id="demo1-bulk-toggle"', 'id="demo1-bulk"',
                       'id="schedSearch"', 'id="bulkForm"',
                       'name="bulk_videos"', 'name="bulk_accounts"',
                       'name="bulk_caption"', 'name="bulk_template"',
                       'name="bulk_start_date"', 'name="bulk_time"',
                       'name="bulk_first_comment_enabled"',
                       'name="bulk_first_comment_text"',
                       'name="bulk_thumb_source"',
                       'value="send_now"', 'value="edit_time"',
                       'value="edit_caption"', 'value="cancel"',
                       'value="delete_done"', "week-strip", "week-day today"):
            self.assertIn(marker, html, marker)
        # honest stats: 1 waiting, next tomorrow 21:00 Dhaka (রাত ৯টা),
        # sent this week = sent + partial (2), failed = partial + failed (2)
        self.assertIn("আগামীকাল রাত ৯টা", html)
        stats = re.search(r'demo1-stats.*?</div>\s*<h2>', html, re.S)
        self.assertIsNotNone(stats)
        self.assertIn("১টি", stats.group(0))
        self.assertEqual(stats.group(0).count("২টি"), 2)
        # tab mapping: partial in both, cancelled in neither
        self.assertIn('data-demo1-tabs="waiting"', html)
        self.assertIn('data-demo1-tabs="sent"', html)
        self.assertIn('data-demo1-tabs="sent failed"', html)
        self.assertIn('data-demo1-tabs="failed"', html)
        self.assertIn('data-demo1-tabs="other"', html)
        # bulk folded by default
        self.assertNotIn('id="demo1-bulk" open', html)

    def test_scheduled_bulk_open_when_selections_preserved(self):
        self._login()
        csrf = self._csrf("/admin/social/scheduled")
        resp = self.client.post("/admin/social/scheduled", data={
            "csrf_token": csrf, "action": "bulk_schedule",
            "bulk_videos": ["demo.mp4"], "bulk_caption": "",
            "bulk_start_date": "2099-01-01", "bulk_time": "21:00",
        })
        html = resp.get_data(as_text=True)
        self.assertIn('id="demo1-bulk" open', html)


if __name__ == "__main__":
    unittest.main()
