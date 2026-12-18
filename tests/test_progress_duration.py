"""RENDER_PROGRESS_STEPS_V1 + SCRIPT_DURATION_ESTIMATE_V1 +
INLINE_PREVIEW_POST_V1 tests.

Proves:
- the five pipeline steps map from real progress values, error marks
  the reached step failed, done marks everything done;
- the progress API returns steps/current_step and a one-click post
  URL with the finished video preselected;
- script duration maths (~2.2 words/sec + punctuation pauses),
  per-scene/total, balance + length warnings;
- generate + batch pages carry the live estimate box, the generate
  overlay carries the step list, and the result carries
  download/post/again actions.
"""
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

JOB_ID = "a" * 32
VIDEO_NAME = "product_ad_123456789.mp4"


class ProgressDurationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module
        cls.client = app_module.app.test_client()

    def setUp(self):
        self.app._AD_VIDEO_JOBS.clear()
        (ROOT / "output").mkdir(exist_ok=True)
        self.video_path = ROOT / "output" / VIDEO_NAME
        self.video_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2000)

    def tearDown(self):
        self.app._AD_VIDEO_JOBS.clear()
        for name in (".admin_auth.json", ".admin_secret_key",
                     ".video_jobs.json"):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
        try:
            self.video_path.unlink()
        except OSError:
            pass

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

    # -- step mapping ----------------------------------------------------
    def test_step_index_ranges(self):
        idx = self.app._render_step_index
        self.assertEqual(idx(1, "running"), 0)    # fetch
        self.assertEqual(idx(30, "running"), 0)
        self.assertEqual(idx(35, "running"), 1)   # voice
        self.assertEqual(idx(46, "running"), 2)   # photos
        self.assertEqual(idx(55, "running"), 2)
        self.assertEqual(idx(60, "running"), 3)   # render
        self.assertEqual(idx(97, "running"), 3)
        self.assertEqual(idx(100, "done"), 4)     # done

    def test_steps_states_running(self):
        steps = self.app._render_steps(55, "running")
        self.assertEqual([s["label"] for s in steps],
                         ["প্রোডাক্টের তথ্য আনা", "ভয়েস তৈরি", "ছবি সাজানো",
                          "ভিডিও বানানো", "শেষ"])
        self.assertEqual([s["state"] for s in steps],
                         ["done", "done", "current", "pending", "pending"])

    def test_steps_error_marks_reached_step_failed(self):
        steps = self.app._render_steps(35, "error")
        self.assertEqual([s["state"] for s in steps],
                         ["done", "failed", "pending", "pending", "pending"])
        self.assertEqual(
            self.app._render_current_step_label(35, "error"), "ভয়েস তৈরি")

    def test_steps_done_all_done(self):
        steps = self.app._render_steps(100, "done")
        self.assertTrue(all(s["state"] == "done" for s in steps))
        self.assertEqual(
            self.app._render_current_step_label(100, "done"), "শেষ")

    # -- duration estimate ----------------------------------------------
    def test_scene_seconds_words_and_pauses(self):
        # 11 words / 2.2 = 5.0s, one sentence ender +0.35
        text = "এক দুই তিন চার পাঁচ ছয় সাত আট নয় দশ এগারো।"
        self.assertAlmostEqual(
            self.app._script_scene_seconds(text), 5.35, places=2)
        self.assertEqual(self.app._script_scene_seconds(""), 0.0)
        self.assertEqual(self.app._script_scene_seconds("   "), 0.0)

    def test_estimate_total_and_scenes(self):
        est = self.app._script_duration_estimate(
            ["এক দুই তিন চার পাঁচ"] * 5)
        self.assertEqual(len(est["scenes"]), 5)
        self.assertAlmostEqual(est["total_seconds"], 5 * (5 / 2.2), delta=0.6)
        self.assertEqual(est["words_per_second"], 2.2)

    def test_estimate_balance_warning(self):
        long_scene = " ".join(["শব্দ"] * 44)   # ~20s
        short = " ".join(["শব্দ"] * 4)          # ~1.8s
        est = self.app._script_duration_estimate(
            [long_scene, short, short, short, short])
        self.assertTrue(any("HOOK" in w and "লম্বা" in w
                            for w in est["warnings"]))

    def test_estimate_length_warnings(self):
        long_total = self.app._script_duration_estimate(
            [" ".join(["শব্দ"] * 40)] * 5)     # ~91s
        self.assertTrue(any("১ মিনিট" in w for w in long_total["warnings"]))
        tiny = self.app._script_duration_estimate(["এক দুই", "", "", "", ""])
        self.assertTrue(any("খুব ছোট" in w for w in tiny["warnings"]))
        empty = self.app._script_duration_estimate([""] * 5)
        self.assertEqual(empty["total_seconds"], 0)
        self.assertEqual(empty["warnings"], [])

    # -- progress API + post preselect -----------------------------------
    def test_progress_api_steps_and_post_url(self):
        self._login()
        self.app._AD_VIDEO_JOBS[JOB_ID] = {
            "status": "done", "progress": 100, "stage": "সম্পন্ন",
            "video": VIDEO_NAME,
            "product": {"title": "চপার", "url": "https://example.com/p"},
            "scenes": [["HOOK", "হুক"]],
        }
        resp = self.client.get("/api/ad-progress/" + JOB_ID)
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.get_data(as_text=True))
        self.assertEqual(data["current_step"], "শেষ")
        self.assertTrue(all(s["state"] == "done" for s in data["steps"]))
        self.assertIn("/admin/social/post", data["post_url"])
        self.assertIn("video=" + VIDEO_NAME, data["post_url"])
        self.assertIn("job_id=" + JOB_ID, data["post_url"])
        # the post page really preselects this video
        page = self.client.get(data["post_url"])
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn(VIDEO_NAME, html)
        self.assertRegex(
            html, r'<option value="' + VIDEO_NAME + r'"[^>]*selected')

    def test_progress_api_running_step(self):
        self._login()
        self.app._AD_VIDEO_JOBS[JOB_ID] = {
            "status": "running", "progress": 35, "stage": "ভয়েসওভার…"}
        data = json.loads(self.client.get(
            "/api/ad-progress/" + JOB_ID).get_data(as_text=True))
        self.assertEqual(data["current_step"], "ভয়েস তৈরি")
        self.assertNotIn("post_url", data)

    # -- pages ------------------------------------------------------------
    def test_generate_page_has_estimate_steps_and_actions(self):
        self._login()
        html = self.client.get("/admin/generate").get_data(as_text=True)
        self.assertIn("আনুমানিক ভিডিওর সময়", html)
        self.assertIn("manual-scene-", html)
        self.assertIn('id="async-progress-steps"', html)
        self.assertIn("প্রোডাক্টের তথ্য আনা", html)
        self.assertIn("সোশ্যাল মিডিয়ায় পোস্ট করুন", html)
        self.assertIn("আবার বানান (নতুন ভিন্নতা)", html)
        self.assertIn("MP4 ডাউনলোড", html)
        # honest progress: no fake creep towards a ceiling
        self.assertNotIn("currentCeiling", html)
        self.assertNotIn("displayed+0.85", html)

    def test_batch_page_has_estimate(self):
        self._login()
        html = self.client.get("/admin/batch").get_data(as_text=True)
        self.assertIn("আনুমানিক ভিডিওর সময়", html)
        self.assertIn('"scene_"', html)


if __name__ == "__main__":
    unittest.main()
