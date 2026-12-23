"""UPLOAD_FEEDBACK_V1: video upload/post must show what is happening
(real % for supplier clip, elapsed banner for post/file forms) and
errors must say the reason instead of endless browser loading."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _tpl(name):
    return (ROOT / "templates" / name).read_text(encoding="utf-8")


class UploadFeedbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.m = app_module

    def test_shared_helper_reports_progress_and_errors(self):
        s = _tpl("_admin_ui_script.html")
        self.assertIn("goinceUploadWithProgress", s)
        self.assertIn("xhr.upload.onprogress", s)
        self.assertIn("ontimeout", s)
        self.assertIn("goince-upload-banner", s)
        self.assertIn("পেজ বন্ধ বা রিলোড করবেন না", s)
        self.assertIn("postForm", s)

    def test_supplier_clip_uses_percent_both_pages(self):
        for name in ("index.html", "admin_batch.html"):
            s = _tpl(name)
            self.assertIn("goinceUploadWithProgress('/api/supplier-clip'", s)
            self.assertIn("ক্লিপ যাচাই হচ্ছে", s)
            self.assertIn("200*1024*1024", s)
            self.assertNotIn("fetch('/api/supplier-clip'", s)

    def test_oversize_api_upload_gets_bangla_json(self):
        client = self.m.app.test_client()
        with client.session_transaction() as sess:
            sess["admin_logged_in"] = True
        self.m.app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
        self.addCleanup(self.m.app.config.__setitem__,
                        "MAX_CONTENT_LENGTH", 210 * 1024 * 1024)
        big = b"x" * (2 * 1024 * 1024)
        resp = client.post(
            "/api/supplier-clip",
            data={"supplier_clip_file": (__import__("io").BytesIO(big),
                                         "big.mp4")},
            content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 413)
        self.assertIn("বেশি বড়", resp.get_json()["error"])


if __name__ == "__main__":
    unittest.main()
