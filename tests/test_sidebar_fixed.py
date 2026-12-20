#!/usr/bin/env python3
"""Tests for SIDEBAR_FIXED_V1.

Donal reported the marked admin sidebar hid / moved up when he scrolled
down a long page. The old desktop rule was position:sticky, but the
shared shell also sets overflow-x:hidden on html/body, which made the
sticky sidebar scroll away with the document in his browser. The
desktop sidebar is now viewport-fixed, the shell reserves its width,
only the menu area scrolls internally, and logout stays pinned at the
bottom. Mobile keeps the existing fixed off-canvas drawer.

Run from app root in a scratch copy:
  ~/workspace/video-app/venv/bin/python -m unittest tests.test_sidebar_fixed -v
"""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class SidebarFixedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module
        cls.client = app_module.app.test_client()
        cls.style = (ROOT / "templates" / "_admin_ui_style.html").read_text(
            encoding="utf-8")
        cls.sidebar = (ROOT / "templates" / "_admin_sidebar.html").read_text(
            encoding="utf-8")

    def tearDown(self):
        try:
            (ROOT / ".admin_auth.json").unlink()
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

    def test_desktop_sidebar_is_viewport_fixed(self):
        self.assertIn("SIDEBAR_FIXED_V1", self.style)
        self.assertIn("--sidebar-w:262px", self.style)
        self.assertIn(".shell{min-height:100vh;padding-left:var(--sidebar-w)",
                      self.style)
        self.assertIn("position:fixed;top:0;left:0;bottom:0;"
                      "width:var(--sidebar-w)", self.style)
        self.assertIn("height:100vh;height:100dvh", self.style)
        # The unreliable desktop sticky sidebar rule is gone.
        self.assertNotIn("position:sticky;top:0;align-self:start", self.style)

    def test_menu_scrolls_internally_and_logout_is_pinned(self):
        self.assertIn('<div class="sidebar-scroll">', self.sidebar)
        self.assertLess(self.sidebar.index("sidebar-scroll"),
                        self.sidebar.index("sidebar-foot"))
        self.assertIn(".sidebar-scroll{flex:1 1 auto;min-height:0;"
                      "overflow-y:auto", self.style)
        self.assertIn("overscroll-behavior:contain", self.style)
        self.assertIn(".sidebar-foot{flex:0 0 auto", self.style)

    def test_mobile_drawer_is_unchanged(self):
        self.assertIn("@media(max-width:860px)", self.style)
        self.assertIn(".shell{padding-left:0;padding-top:63px}", self.style)
        self.assertIn(".topbar{display:flex;align-items:center;gap:12px;"
                      "position:fixed", self.style)
        self.assertIn("width:min(300px,86vw)", self.style)
        self.assertIn("transform:translateX(-105%)", self.style)
        self.assertIn("body.nav-open .sidebar{transform:translateX(0)}",
                      self.style)

    def test_all_admin_shell_pages_carry_fixed_sidebar(self):
        self._login()
        for path in ("/admin/control", "/admin/generate", "/admin/batch",
                     "/admin/social", "/admin/social/post",
                     "/admin/social/scheduled", "/admin/social/live",
                     "/admin/social/history"):
            with self.subTest(path=path):
                page = self.client.get(path)
                self.assertEqual(page.status_code, 200)
                html = page.get_data(as_text=True)
                self.assertIn("SIDEBAR_FIXED_V1", html)
                self.assertIn('class="sidebar-scroll"', html)
                self.assertIn('id="adminSidebar"', html)


if __name__ == "__main__":
    unittest.main()
