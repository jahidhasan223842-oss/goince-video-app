#!/usr/bin/env python3
"""FULL_SWEEP_V1 tests: duplicate message, scheduled normalize,
dashboard posted count, checkbox size, library Bangla labels."""
import json
import os
import re
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
STATE = (".scheduled_posts.json", ".post_history.json")


class FullSweepTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module
        cls.client = app_module.app.test_client()

    def tearDown(self):
        for name in STATE + (".admin_auth.json",):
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
            "confirm_password": "DummyPass123456"}, follow_redirects=False)
        if resp.status_code == 302:
            return
        page = self.client.get("/admin/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"',
                         page.get_data(as_text=True)).group(1)
        resp = self.client.post("/admin/login", data={
            "csrf_token": csrf, "password": "DummyPass123456"},
            follow_redirects=False)
        self.assertEqual(resp.status_code, 302)

    def _write(self, name, data):
        path = ROOT / name
        path.write_text(json.dumps(data, ensure_ascii=False),
                        encoding="utf-8")
        os.chmod(path, 0o600)

    def test_no_duplicate_message_block(self):
        for name in ("admin_jobs.html", "admin_library.html",
                     "admin_social_history.html", "admin_social_live.html",
                     "admin_social_post.html"):
            text = (ROOT / "templates" / name).read_text(encoding="utf-8")
            self.assertNotIn(
                '{% if message %}<div class="card">{{ message }}</div>',
                text, name)
        base = (ROOT / "templates" / "admin_base.html").read_text(
            encoding="utf-8")
        self.assertEqual(base.count("{{ message }}"), 1)

    def test_scheduled_old_record_does_not_crash(self):
        self._login()
        self._write(".scheduled_posts.json", {"posts": [
            {"id": "old1", "status": "scheduled",
             "scheduled_at": time.time() + 86400,
             "video": "product_ad_x.mp4", "caption": "পুরনো"},
            "garbage",
            {"id": "old2"},
        ]})
        resp = self.client.get("/admin/social/scheduled")
        self.assertEqual(resp.status_code, 200)
        posts = self.app._schedule_load()["posts"]
        self.assertEqual(len(posts), 2)
        self.assertTrue(posts[0]["scheduled_at_text"])

    def test_dashboard_posted_counts_history(self):
        self._login()
        self._write(".post_history.json", {"posts": [
            {"id": "h1", "created_at": time.time(), "video": "v.mp4",
             "results": [{"ok": True, "state": "sent"}]},
            {"id": "h2", "created_at": time.time(), "video": "v.mp4",
             "results": [{"ok": False, "state": "failed"}]},
        ]})
        self._write(".scheduled_posts.json", {"posts": []})
        html = self.client.get("/admin/control").get_data(as_text=True)
        self.assertIn('href="/admin/social/history">পোস্টের ইতিহাস</a>',
                      html)
        m = re.search(r"পোস্ট হয়েছে</span><span class=\"stat-num\">(\d+)",
                      html)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), "1")

    def test_checkbox_not_huge(self):
        style = (ROOT / "templates" / "_admin_ui_style.html").read_text(
            encoding="utf-8")
        self.assertIn("FULL_SWEEP_V1", style)
        self.assertIn("input[type=checkbox],input[type=radio]{width:18px",
                      style)
        lib = (ROOT / "templates" / "admin_library.html").read_text(
            encoding="utf-8")
        self.assertIn(".library-tools input[type=checkbox]{flex:0 0 auto",
                      lib)

    def test_library_bangla_labels(self):
        with self.app.app.test_request_context():
            rows, _totals = self.app._admin_library_rows()
        for row in rows:
            self.assertNotIn(row["label"],
                             ("Video", "Audio", "Image",
                              "Text / Narration", "Saved Script"))


if __name__ == "__main__":
    unittest.main()
