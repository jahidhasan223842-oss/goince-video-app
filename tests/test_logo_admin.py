"""LOGO_STAMP_V1 + LOGO_ADMIN_V1 tests (offline, temp asset tree)."""
import io
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _png_bytes(color=(240, 165, 0, 255), size=(128, 128), bg=(26, 26, 46, 255)):
    from PIL import Image, ImageDraw
    im = Image.new("RGBA", size, bg)
    d = ImageDraw.Draw(im)
    inset=max(2,min(size)//7)
    d.ellipse((inset, inset, size[0] - inset, size[1] - inset), fill=color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


class LogoAdminTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module
        cls.client = app_module.app.test_client()

    def _login(self):
        page = self.client.get("/admin/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"',
                         page.get_data(as_text=True)).group(1)
        resp = self.client.post("/admin/login", data={
            "csrf_token": csrf,
            "new_password": "DummyPass123456",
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

    def _csrf(self):
        page = self.client.get("/admin/logo")
        m = re.search(r'name="csrf_token" value="([^"]+)"',
                      page.get_data(as_text=True))
        self.assertIsNotNone(m)
        return m.group(1)

    def _fake_tree(self, tmp):
        tmp = Path(tmp)
        (tmp / "assets").mkdir(parents=True)
        fake_app = tmp / "app.py"
        fake_app.write_text("# fake app.py for logo admin tests")
        # Shipped default logo in the fake tree.
        (tmp / "assets" / "logo.png").write_bytes(_png_bytes())
        return fake_app

    def test_logo_page_requires_login_and_is_in_sidebar(self):
        anon = self.app.app.test_client()
        resp = anon.get("/admin/logo", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/admin/login", resp.headers.get("Location", ""))
        self._login()
        with tempfile.TemporaryDirectory() as tmp:
            fake_app = self._fake_tree(tmp)
            with mock.patch.object(self.app, "__file__", str(fake_app)):
                page = self.client.get("/admin/logo")
                self.assertEqual(page.status_code, 200)
                text = page.get_data(as_text=True)
                self.assertIn("লোগো / Logo", text)
                self.assertIn("/admin/logo/image", text)
                self.assertIn("/admin/logo", text)  # sidebar link
                img = self.client.get("/admin/logo/image")
                self.assertEqual(img.status_code, 200)
                self.assertEqual(img.mimetype, "image/png")
                img.close()

    def test_upload_replaces_and_remove_clears(self):
        self._login()
        with tempfile.TemporaryDirectory() as tmp:
            fake_app = self._fake_tree(tmp)
            assets = Path(tmp) / "assets"
            with mock.patch.object(self.app, "__file__", str(fake_app)):
                self.assertEqual(self.app._logo_current_path().name, "logo.png")
                csrf = self._csrf()
                resp = self.client.post("/admin/logo", data={
                    "csrf_token": csrf, "action": "upload",
                    "logo_file": (io.BytesIO(_png_bytes((0, 180, 90, 255))),
                                  "my-logo.png"),
                }, content_type="multipart/form-data", follow_redirects=True)
                self.assertIn("নতুন লোগো যোগ হয়েছে",
                              resp.get_data(as_text=True))
                self.assertTrue((assets / "logo_custom.png").is_file())
                self.assertEqual(self.app._logo_current_path().name,
                                 "logo_custom.png")
                # Uploaded navy background was keyed transparent on save.
                from PIL import Image
                with Image.open(assets / "logo_custom.png") as saved:
                    self.assertEqual(saved.convert("RGBA").getpixel((0, 0))[3], 0)
                # Remove: no logo stamped, preview 404s.
                csrf = self._csrf()
                resp = self.client.post("/admin/logo", data={
                    "csrf_token": csrf, "action": "remove",
                }, follow_redirects=True)
                self.assertIn("লোগো মুছে ফেলা হয়েছে",
                              resp.get_data(as_text=True))
                self.assertIsNone(self.app._logo_current_path())
                self.assertFalse((assets / "logo_custom.png").exists())
                self.assertEqual(
                    self.client.get("/admin/logo/image").status_code, 404)
                # Uploading again after removal re-enables the logo.
                csrf = self._csrf()
                self.client.post("/admin/logo", data={
                    "csrf_token": csrf, "action": "upload",
                    "logo_file": (io.BytesIO(_png_bytes()), "again.png"),
                }, content_type="multipart/form-data", follow_redirects=True)
                self.assertEqual(self.app._logo_current_path().name,
                                 "logo_custom.png")

    def test_invalid_uploads_rejected(self):
        self._login()
        with tempfile.TemporaryDirectory() as tmp:
            fake_app = self._fake_tree(tmp)
            assets = Path(tmp) / "assets"
            with mock.patch.object(self.app, "__file__", str(fake_app)):
                cases = [
                    (b"MZ fake", "logo.exe", "শুধু PNG"),
                    (b"not an image", "logo.png", "আসল PNG"),
                    (_png_bytes(size=(32, 32)), "small.png", "মাপ"),
                ]
                for raw, name, needle in cases:
                    csrf = self._csrf()
                    resp = self.client.post("/admin/logo", data={
                        "csrf_token": csrf, "action": "upload",
                        "logo_file": (io.BytesIO(raw), name),
                    }, content_type="multipart/form-data",
                        follow_redirects=True)
                    self.assertIn(needle, resp.get_data(as_text=True), name)
                    self.assertFalse((assets / "logo_custom.png").exists(), name)
                with mock.patch.object(self.app, "_LOGO_MAX_BYTES", 10):
                    csrf = self._csrf()
                    resp = self.client.post("/admin/logo", data={
                        "csrf_token": csrf, "action": "upload",
                        "logo_file": (io.BytesIO(_png_bytes()), "big.png"),
                    }, content_type="multipart/form-data",
                        follow_redirects=True)
                    self.assertIn("৫ MB", resp.get_data(as_text=True))

    def test_renderer_stamps_logo_and_omits_when_removed(self):
        from PIL import Image, ImageDraw
        p = {"title": "টেস্ট প্রোডাক্ট", "price": "৳৯৯৯",
             "url": "https://goince.com/product/x"}
        scenes = [("HOOK", "টেস্ট"), ("CTA", "এখনই অর্ডার করুন")]
        photo = Image.new("RGB", (900, 900), (245, 245, 245))
        d = ImageDraw.Draw(photo)
        d.rectangle((350, 300, 550, 600), fill=(90, 160, 90))
        with tempfile.TemporaryDirectory() as tmp:
            fake_app = self._fake_tree(tmp)
            with mock.patch.object(self.app, "__file__", str(fake_app)):
                fp = Path(tmp) / "with_logo.png"
                self.app._render_ad_scene(p, scenes, 0, photo, str(fp),
                                          canvas=(1080, 1920))
                with Image.open(fp) as im:
                    px = im.convert("RGB")
                    # LOGO on the photo's top-left corner (photo zone
                    # y300-1380; test photo trims/contain-fits to x180,
                    # logo inset 24px from there, 112px on 1080 wide).
                    gold = any(
                        (lambda q: q[0] > 180 and 100 < q[1] < 210
                         and q[2] < 100)(px.getpixel((x, y)))
                        for y in range(320, 450, 3)
                        for x in range(180, 340, 3))
                    self.assertTrue(gold, "logo not stamped on photo")
                    # And NOT above the photo (donal's markup removal).
                    gold_above = any(
                        (lambda q: q[0] > 180 and 100 < q[1] < 210
                         and q[2] < 100)(px.getpixel((x, y)))
                        for y in range(150, 290, 3)
                        for x in range(180, 340, 3))
                    self.assertFalse(gold_above, "logo still above photo")
                self.app._logo_remove()
                fp2 = Path(tmp) / "without_logo.png"
                self.app._render_ad_scene(p, scenes, 0, photo, str(fp2),
                                          canvas=(1080, 1920))
                with Image.open(fp2) as im:
                    px = im.convert("RGB")
                    gold = any(
                        (lambda q: q[0] > 180 and 100 < q[1] < 210
                         and q[2] < 100)(px.getpixel((x, y)))
                        for y in range(320, 450, 3)
                        for x in range(180, 340, 3))
                    self.assertFalse(gold, "logo stamped after removal")


if __name__ == "__main__":
    unittest.main()
