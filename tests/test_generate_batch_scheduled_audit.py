#!/usr/bin/env python3
"""GEN_BATCH_SCHED_AUDIT_V1 tests (offline, dummy data only).

Faults found by auditing /admin/generate, /admin/batch and
/admin/social/scheduled in the running app, and their fixes:
- untouched motion selects sent preset "off" x4, so scenes 1-4 were
  still photos despite the motion tick + Variation Auto being ON;
  the default is now "auto" (variation picks, gentle zoom if off),
  explicit "off" still stills a scene;
- batch accepted a partial script (blank scenes silently dropped);
  it now requires all five manual scenes like /admin/generate;
- a batch error wiped the whole form; submitted values are preserved;
- duplicate product links in one batch are taken once, with a note;
- scheduled page printed its message twice (base notice + card);
- finished scheduled posts can be deleted from the list, upcoming /
  sending / processing posts cannot;
- week strip marks today; caption fields carry the 5000 limit;
- BGM hint is honest when no track is uploaded;
- draft autosave + control-disable JS ships on generate + batch.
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

FULL_SCRIPT = {
    "scene_HOOK": "হুক", "scene_PRODUCT": "পণ্য", "scene_DETAILS": "বিবরণ",
    "scene_PRICE": "দাম", "scene_CTA": "অর্ডার করুন",
}


class GenBatchSchedAuditTests(unittest.TestCase):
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

    def _csrf(self, path="/admin"):
        page = self.client.get(path)
        return re.search(r'name="csrf_token" value="([^"]+)"',
                         page.get_data(as_text=True)).group(1)

    # -- motion auto default -------------------------------------------
    def test_effective_motions_auto(self):
        plan = {"mode": "auto", "motion_enabled": True,
                "motions": ["pan_left", "zoom_in_slow",
                            "pan_right", "camera_push"]}
        presets, offs = self.app._effective_scene_motions(
            5, [{"preset": "auto"}] * 4, plan)
        self.assertEqual(presets[:4], plan["motions"])
        self.assertEqual(offs[:4], [False] * 4)
        # variation off: auto = gentle default zoom, never still
        presets, offs = self.app._effective_scene_motions(
            5, [{"preset": "auto"}] * 4,
            {"mode": "off", "motion_enabled": True})
        self.assertEqual(presets[:4], ["default"] * 4)
        self.assertEqual(offs[:4], [False] * 4)
        # explicit off still stills, even under variation auto
        presets, offs = self.app._effective_scene_motions(
            5, [{"preset": "off"}] * 4, plan)
        self.assertEqual(presets[:4], ["static"] * 4)
        self.assertEqual(offs[:4], [True] * 4)

    def test_pages_default_motion_auto_and_controls(self):
        self._login()
        for path in ("/admin/generate", "/admin/batch"):
            html = self.client.get(path).get_data(as_text=True)
            self.assertIn('value="auto"', html, path)
            self.assertLess(html.index('value="auto"'),
                            html.index('value="off"'), path)
            self.assertIn("স্বয়ংক্রিয় — ভিন্নতা অনুযায়ী মোশন", html, path)
            self.assertIn("GEN_DRAFT", html, path)
            self.assertIn("gen-char-count", html, path)

    def test_bgm_hint_honest_when_no_tracks(self):
        self._login()
        with mock.patch.object(self.app, "_collect_bgm_tracks",
                               return_value=[]):
            for path in ("/admin/generate", "/admin/batch"):
                html = self.client.get(path).get_data(as_text=True)
                self.assertIn("এখনো কোনো গান যোগ করা হয়নি", html, path)
        with mock.patch.object(self.app, "_collect_bgm_tracks",
                               return_value=["a.mp3", "b.mp3"]):
            html = self.client.get("/admin/generate").get_data(as_text=True)
            self.assertIn("2টি গান যোগ করা আছে", html)

    # -- batch ----------------------------------------------------------
    def test_batch_requires_all_five_scenes_and_preserves_form(self):
        self._login()
        csrf = self._csrf("/admin/batch")
        data = {"csrf_token": csrf,
                "urls": "https://example.com/product-1",
                "voice_provider": "auto", "scene_HOOK": "শুধু হুক"}
        resp = self.client.post("/admin/batch", data=data,
                                follow_redirects=True)
        html = resp.get_data(as_text=True)
        self.assertIn("পাঁচটি scene-ই পূরণ করুন", html)
        self.assertIn("https://example.com/product-1", html)
        self.assertIn("শুধু হুক", html)

    def test_batch_duplicate_urls_taken_once(self):
        self._login()
        csrf = self._csrf("/admin/batch")
        captured = {}
        data = {"csrf_token": csrf, "voice_provider": "auto",
                "urls": "https://example.com/p1\nhttps://example.com/p1\n"
                        "https://example.com/p2"}
        data.update(FULL_SCRIPT)
        with mock.patch.object(self.app, "_check_public_url",
                               return_value=None), \
                mock.patch.object(self.app, "_admin_batch_worker",
                                  side_effect=lambda specs:
                                  captured.update(specs=specs)):
            resp = self.client.post("/admin/batch", data=data,
                                    follow_redirects=True)
        html = resp.get_data(as_text=True)
        self.assertEqual(len(captured.get("specs") or []), 2)
        self.assertIn("একই লিংক 1বার ছিল", html)

    # -- scheduled ------------------------------------------------------
    def _seed_scheduled(self, posts):
        (ROOT / ".scheduled_posts.json").write_text(
            json.dumps({"posts": posts}, ensure_ascii=False),
            encoding="utf-8")

    def _post(self, pid, status):
        now = time.time()
        return {"id": pid, "video": "product_ad_x.mp4",
                "account_ids": [], "account_labels": {},
                "caption": "ক্যাপশন", "fields": {},
                "thumb_source": "frame", "cover_ms": 0,
                "product_photo_url": "", "thumb_file": "",
                "scheduled_at": now + 3600,
                "scheduled_at_text": "2099-01-01 21:00",
                "status": status, "late": False, "attempt": 0,
                "created_at": now, "duplicate_since": now,
                "retry_only_ids": [], "uncertain": False,
                "confirm_processing": False, "claimed_at": None,
                "sent_at": None, "results": [], "error": "", "note": "",
                "first_comment": {"enabled": False, "text": ""}}

    def test_scheduled_delete_done_only(self):
        self._seed_scheduled([self._post("a", "cancelled"),
                              self._post("b", "scheduled"),
                              self._post("c", "processing")])
        ok, _msg = self.app._schedule_delete_done("a")
        self.assertTrue(ok)
        ok, _msg = self.app._schedule_delete_done("b")
        self.assertFalse(ok)
        ok, _msg = self.app._schedule_delete_done("c")
        self.assertFalse(ok)
        ids = [p["id"] for p in self.app._schedule_load()["posts"]]
        self.assertEqual(ids, ["b", "c"])

    def test_scheduled_page_message_once_today_caption_limit(self):
        self._login()
        self._seed_scheduled([self._post("a", "cancelled")])
        csrf = self._csrf("/admin/social/scheduled")
        resp = self.client.post("/admin/social/scheduled", data={
            "csrf_token": csrf, "action": "delete_done", "post_id": "a",
        }, follow_redirects=False)
        html = resp.get_data(as_text=True)
        self.assertEqual(html.count("পোস্টটি তালিকা থেকে মোছা হয়েছে।"), 1)
        self.assertIn("week-day today", html)
        self.assertIn('maxlength="5000"', html)
        self.assertIn('id="schedSearch"', html)
        self.assertIn('id="bulkSubmit"', html)


if __name__ == "__main__":
    unittest.main()
