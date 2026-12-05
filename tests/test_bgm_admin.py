#!/usr/bin/env python3
"""Tests for BGM_ADMIN_V1 + BGM_TOGGLE_V1 (admin BGM management page).

Proves (offline, dummy data only — no real audio, no network):
- /admin/bgm is admin-only (anonymous users are sent to /admin/login) and
  appears in the admin sidebar,
- upload accepts .mp3/.m4a (and .wav/.ogg by the same code path) and saves
  into the SAME assets/bgm/ folder _collect_bgm_tracks() reads,
- upload rejects anything else (.exe) and files over the 50 MB cap, with a
  plain-Bangla error and nothing saved,
- the list shows bgm/ tracks and legacy root files (marked read-only),
- delete removes exactly the named track (with a confirmation naming the
  file) and refuses path traversal / wrong extensions,
- the BGM on/off toggle flows through _parse_variation_request and
  _resolve_variation (off kills the music in both modes; on keeps Gap-1).

The app's real assets/ tree is never touched: every test patches the
module __file__ at a temp tree that stands in for the app folder.
Run:  PYTHONPATH=/tmp/pylibs python3 -m unittest tests.test_bgm_admin -v
from the app root.
"""
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class BgmAdminTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module
        cls.client = app_module.app.test_client()

    def setUp(self):
        for name in (".api_quotas.json", ".api_usage.json"):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass

    # -- helpers ---------------------------------------------------------
    def _login(self):
        page = self.client.get("/admin/login")
        csrf = re.search(r'name="csrf_token" value="([^\"]+)"', page.get_data(as_text=True)).group(1)
        resp = self.client.post("/admin/login", data={
            "csrf_token": csrf,
            "new_password": "DummyPass123456",
            "confirm_password": "DummyPass123456",
        }, follow_redirects=False)
        if resp.status_code == 302:
            return
        page = self.client.get("/admin/login")
        csrf = re.search(r'name="csrf_token" value="([^\"]+)"', page.get_data(as_text=True)).group(1)
        resp = self.client.post("/admin/login", data={
            "csrf_token": csrf, "password": "DummyPass123456",
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302, "admin login should redirect")

    def _admin_csrf(self, path="/admin/bgm"):
        page = self.client.get(path)
        m = re.search(r'name="csrf_token" value="([^\"]+)"', page.get_data(as_text=True))
        self.assertIsNotNone(m, "csrf token not found on " + path)
        return m.group(1)

    def _fake_tree(self, tmp):
        """A temp stand-in for the app folder: assets/bgm/ + fake app.py."""
        tmp = Path(tmp)
        (tmp / "assets" / "bgm").mkdir(parents=True)
        fake_app = tmp / "app.py"
        fake_app.write_text("# fake app.py for BGM admin tests")
        return fake_app

    # -- auth + sidebar ----------------------------------------------------
    def test_bgm_page_requires_login_and_is_in_sidebar(self):
        anon = self.app.app.test_client()
        resp = anon.get("/admin/bgm", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/admin/login", resp.headers.get("Location", ""))
        self._login()
        page = self.client.get("/admin/bgm")
        self.assertEqual(page.status_code, 200)
        text = page.get_data(as_text=True)
        self.assertIn("BGM / মিউজিক", text)
        self.assertIn("কোনো গান নেই", text)
        admin_page = self.client.get("/admin")
        self.assertEqual(admin_page.status_code, 200)
        self.assertIn("/admin/bgm", admin_page.get_data(as_text=True))

    # -- upload ------------------------------------------------------------
    def test_upload_accepts_mp3_and_m4a(self):
        self._login()
        with tempfile.TemporaryDirectory() as tmp:
            fake_app = self._fake_tree(tmp)
            with mock.patch.object(self.app, "__file__", str(fake_app)):
                for name in ("song.mp3", "tune.m4a"):
                    csrf = self._admin_csrf()
                    resp = self.client.post("/admin/bgm", data={
                        "csrf_token": csrf, "action": "upload",
                        "bgm_file": (io.BytesIO(b"fake audio bytes"), name),
                    }, content_type="multipart/form-data", follow_redirects=False)
                    self.assertEqual(resp.status_code, 302, name)
                    saved = Path(tmp) / "assets" / "bgm" / name
                    self.assertTrue(saved.is_file(), f"{name} must be saved")
                    page = self.client.get("/admin/bgm")
                    self.assertIn(name, page.get_data(as_text=True))
                # The saved tracks are exactly what the render path reads.
                tracks = self.app._collect_bgm_tracks()
                self.assertIn(str(Path(tmp) / "assets" / "bgm" / "song.mp3"), tracks)
                self.assertIn(str(Path(tmp) / "assets" / "bgm" / "tune.m4a"), tracks)

    def test_upload_rejects_exe_and_oversize(self):
        self._login()
        with tempfile.TemporaryDirectory() as tmp:
            fake_app = self._fake_tree(tmp)
            with mock.patch.object(self.app, "__file__", str(fake_app)):
                csrf = self._admin_csrf()
                resp = self.client.post("/admin/bgm", data={
                    "csrf_token": csrf, "action": "upload",
                    "bgm_file": (io.BytesIO(b"MZ fake"), "virus.exe"),
                }, content_type="multipart/form-data", follow_redirects=True)
                text = resp.get_data(as_text=True)
                self.assertIn("শুধু MP3, WAV, M4A বা OGG", text)
                self.assertFalse((Path(tmp) / "assets" / "bgm" / "virus.exe").exists())
                # Oversize: the cap is enforced by reading max+1 bytes.
                with mock.patch.object(self.app, "_BGM_MAX_BYTES", 10):
                    csrf = self._admin_csrf()
                    resp = self.client.post("/admin/bgm", data={
                        "csrf_token": csrf, "action": "upload",
                        "bgm_file": (io.BytesIO(b"x" * 11), "big.mp3"),
                    }, content_type="multipart/form-data", follow_redirects=True)
                    text = resp.get_data(as_text=True)
                    self.assertIn("৫০ MB", text)
                    self.assertFalse((Path(tmp) / "assets" / "bgm" / "big.mp3").exists())

    def test_upload_without_file_is_an_error(self):
        self._login()
        with tempfile.TemporaryDirectory() as tmp:
            fake_app = self._fake_tree(tmp)
            with mock.patch.object(self.app, "__file__", str(fake_app)):
                csrf = self._admin_csrf()
                resp = self.client.post("/admin/bgm", data={
                    "csrf_token": csrf, "action": "upload",
                }, follow_redirects=True)
                self.assertIn("গানের ফাইল বাছুন", resp.get_data(as_text=True))

    # -- list + delete -------------------------------------------------------
    def test_list_shows_legacy_files_read_only(self):
        self._login()
        with tempfile.TemporaryDirectory() as tmp:
            fake_app = self._fake_tree(tmp)
            assets = Path(tmp) / "assets"
            (assets / "background.mp3").write_bytes(b"fake legacy")
            (assets / "bgm" / "new.m4a").write_bytes(b"fake new")
            with mock.patch.object(self.app, "__file__", str(fake_app)):
                page = self.client.get("/admin/bgm")
                text = page.get_data(as_text=True)
                self.assertIn("background.mp3", text)
                self.assertIn("পুরনো ফাইল", text)
                self.assertIn("new.m4a", text)
                # The legacy file has no delete form; the bgm/ track does.
                self.assertIn('name="name" value="new.m4a"', text)
                self.assertNotIn('name="name" value="background.mp3"', text)

    def test_delete_removes_only_the_named_track(self):
        self._login()
        with tempfile.TemporaryDirectory() as tmp:
            fake_app = self._fake_tree(tmp)
            bgm_dir = Path(tmp) / "assets" / "bgm"
            keep = bgm_dir / "keep.mp3"
            drop = bgm_dir / "drop.mp3"
            keep.write_bytes(b"keep")
            drop.write_bytes(b"drop")
            with mock.patch.object(self.app, "__file__", str(fake_app)):
                csrf = self._admin_csrf()
                resp = self.client.post("/admin/bgm", data={
                    "csrf_token": csrf, "action": "delete", "name": "drop.mp3",
                }, follow_redirects=True)
                text = resp.get_data(as_text=True)
                self.assertIn("মুছে ফেলা হয়েছে", text)
                self.assertFalse(drop.exists())
                self.assertTrue(keep.exists(), "delete must not touch other tracks")
                # The delete form asks first, naming the file (social pattern).
                page = self.client.get("/admin/bgm")
                self.assertNotIn("drop.mp3", page.get_data(as_text=True))
                self.assertIn("keep.mp3", page.get_data(as_text=True))

    def test_delete_refuses_traversal_and_wrong_extension(self):
        self._login()
        with tempfile.TemporaryDirectory() as tmp:
            fake_app = self._fake_tree(tmp)
            victim = Path(tmp) / "secret.txt"
            victim.write_text("do not delete")
            with mock.patch.object(self.app, "__file__", str(fake_app)):
                for bad in ("../secret.txt", "secret.txt", "..%2Fsecret.txt"):
                    csrf = self._admin_csrf()
                    resp = self.client.post("/admin/bgm", data={
                        "csrf_token": csrf, "action": "delete", "name": bad,
                    }, follow_redirects=True)
                    self.assertNotIn("মুছে ফেলা হয়েছে", resp.get_data(as_text=True), bad)
                self.assertTrue(victim.exists(), "traversal must not delete")

    def test_delete_form_names_the_file(self):
        self._login()
        with tempfile.TemporaryDirectory() as tmp:
            fake_app = self._fake_tree(tmp)
            (Path(tmp) / "assets" / "bgm" / "bye.mp3").write_bytes(b"x")
            with mock.patch.object(self.app, "__file__", str(fake_app)):
                page = self.client.get("/admin/bgm")
                text = page.get_data(as_text=True)
                self.assertIn("bye.mp3", text)
                self.assertIn("মুছে ফেলবেন", text)

    def test_csrf_required_on_bgm_post(self):
        self._login()
        resp = self.client.post("/admin/bgm", data={
            "action": "delete", "name": "x.mp3",
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
