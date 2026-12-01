#!/usr/bin/env python3
"""Tests for MOTION_EFFECTS_ALL_V1 + MOTION_PREVIEW_V1 + SIDEBAR_STICKY_V1
+ VOICE_PROVIDERS_REMOVED_V1.

Proves (offline, dummy data only — no network, no real key):
- all 20 motion presets resolve to distinct FFmpeg zoompan expressions,
  Static has no movement at all, pure pans hold a constant zoom,
- the API, plain form and batch routes accept the new presets (they used
  to be reset to "default" by the old 6-preset allow-list),
- the generate + batch pages list all 20 presets with a live preview box
  per scene, and no longer offer ElevenLabs / Google Cloud / Vexyl /
  Custom voices,
- the admin sidebar is sticky (stays visible while the page scrolls),
- real FFmpeg zoompan clips for 3 presets actually move differently
  (pan_left moves across frames, zoom_in_fast zooms, static is frozen).
Run:  PYTHONPATH=/tmp/pylibs python3 -m unittest tests.test_motion_effects -v
from the app root.
"""
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ALL_PRESETS = (
    "default", "camera_push", "orbit_360",
    "product_rotate", "hand_interaction", "sewing_demo",
    "zoom_in_slow", "zoom_in_fast", "zoom_out_slow", "zoom_out_fast",
    "pan_left", "pan_right", "pan_up", "pan_down",
    "diag_up_right", "diag_down_left",
    "zoom_in_pan_left", "zoom_in_pan_right", "zoom_out_pan",
    "static",
)


class MotionEffectsTests(unittest.TestCase):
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

    def tearDown(self):
        for name in (".api_quotas.json", ".api_usage.json", ".env",
                     ".api_keys.json", ".admin_auth.json",
                     ".admin_settings.json"):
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

    # -- 1. preset table: 20 distinct zoompan expressions ---------------
    def test_all_presets_have_distinct_exprs(self):
        exprs = {}
        for preset in ALL_PRESETS:
            self.assertIn(preset, self.app._KEN_BURNS_PRESETS,
                          f"preset {preset} missing from the table")
            self.assertIn(preset, self.app.VARIATION_MOTION_PRESETS,
                          f"preset {preset} missing from variation picks")
            self.assertIn(preset, self.app.VARIATION_MOTION_LABELS,
                          f"preset {preset} missing an honest label")
            exprs[preset] = self.app._ken_burns_exprs(preset, 120)
        self.assertEqual(len(set(exprs.values())), len(ALL_PRESETS),
                         "every preset must move differently: " +
                         ", ".join(p for p in ALL_PRESETS
                                   if list(exprs.values()).count(exprs[p]) > 1))

    def test_static_has_no_movement(self):
        z, x, y = self.app._ken_burns_exprs("static", 120)
        self.assertEqual(z, "1.000", "static must hold zoom at 1.0")
        self.assertNotIn("on", x, "static x must be constant")
        self.assertNotIn("on", y, "static y must be constant")

    # -- 1b. MOTION_OFF_V1: explicit Off is a frozen frame, never random --
    def test_off_preset_is_frozen_and_not_randomly_picked(self):
        self.assertIn("off", self.app._KEN_BURNS_PRESETS,
                      "off must be a real preset in the table")
        self.assertIn("off", self.app.VARIATION_MOTION_LABELS,
                      "off must have an honest label")
        self.assertNotIn("off", self.app.VARIATION_MOTION_PRESETS,
                         "Variation auto-pick must never randomly choose Off")
        self.assertEqual(self.app._ken_burns_exprs("off", 120),
                         self.app._ken_burns_exprs("static", 120),
                         "off must render exactly like static (frozen)")

    def test_off_accepted_by_api_and_batch(self):
        # The route allow-lists are set(_KEN_BURNS_PRESETS): "off" must
        # pass through, not be reset to "default".
        self._login()
        captured = {}

        def fake_worker(*args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs

        with mock.patch.object(self.app, "_check_public_url", return_value=None), \
                mock.patch.object(self.app, "_ad_video_worker", side_effect=fake_worker):
            resp = self.client.post("/api/ad-generate", json={
                "url": "https://example.com/product", "make_video": "yes",
                "voice_provider": "auto",
                "edited_scenes": self._api_scenes(),
                "motion_scenes": [
                    {"preset": "off"}, {"preset": "pan_left"},
                    {"preset": "off"}, {"preset": "static"},
                ],
            })
        self.assertEqual(resp.status_code, 202)
        got = [m["preset"] for m in captured["args"][8]]
        self.assertEqual(got, ["off", "pan_left", "off", "static"],
                         "off must survive the API allow-list")

    def test_pan_presets_hold_constant_zoom(self):
        for preset in ("pan_left", "pan_right", "pan_up", "pan_down",
                       "diag_up_right", "diag_down_left"):
            z, _, _ = self.app._ken_burns_exprs(preset, 120)
            self.assertEqual(z, "1.150", f"{preset} must hold zoom 1.15")
            self.assertNotIn("on", z)

    def test_unknown_preset_falls_back_to_default(self):
        self.assertEqual(
            self.app._ken_burns_exprs("bogus_preset", 120),
            self.app._ken_burns_exprs("default", 120))

    # -- 2. routes accept the new presets -------------------------------
    def _api_scenes(self):
        return [{"label": label, "text": text} for label, text in [
            ("HOOK", "হুক"), ("PRODUCT", "পণ্য"), ("DETAILS", "বিবরণ"),
            ("PRICE", "দাম"), ("CTA", "অর্ডার করুন")]]

    def test_api_accepts_new_presets(self):
        self._login()
        captured = {}

        def fake_worker(*args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs

        with mock.patch.object(self.app, "_check_public_url", return_value=None), \
                mock.patch.object(self.app, "_ad_video_worker", side_effect=fake_worker):
            resp = self.client.post("/api/ad-generate", json={
                "url": "https://example.com/product", "make_video": "yes",
                "voice_provider": "auto",
                "edited_scenes": self._api_scenes(),
                "motion_scenes": [
                    {"preset": "zoom_in_fast"}, {"preset": "pan_left"},
                    {"preset": "static"}, {"preset": "diag_up_right"},
                ],
            })
        self.assertEqual(resp.status_code, 202)
        # motion_scenes is passed positionally (args[8]) to _ad_video_worker.
        got = [m["preset"] for m in captured["args"][8]]
        self.assertEqual(got, ["zoom_in_fast", "pan_left", "static",
                               "diag_up_right"],
                         "new presets must not be reset to default")

    def test_batch_accepts_new_presets(self):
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
                "voice_provider": "auto",
                "scene_HOOK": "হুক", "scene_PRODUCT": "পণ্য",
                "scene_DETAILS": "বিবরণ", "scene_PRICE": "দাম",
                "scene_CTA": "অর্ডার করুন",
                "motion_preset_1": "pan_right",
                "motion_preset_2": "zoom_out_fast",
                "motion_preset_3": "static",
                "motion_preset_4": "zoom_in_pan_left",
            }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        specs = captured.get("specs") or []
        self.assertEqual(len(specs), 1)
        got = [m["preset"] for m in specs[0][6]]
        self.assertEqual(got, ["pan_right", "zoom_out_fast", "static",
                               "zoom_in_pan_left"])

    # -- 3. pages: all presets + preview, removed voices gone -----------
    def _assert_motion_page(self, path, preview_fn):
        self._login()
        page = self.client.get(path)
        self.assertEqual(page.status_code, 200, f"GET {path} should be 200")
        html = page.get_data(as_text=True)
        for preset in ALL_PRESETS:
            self.assertIn(f'value="{preset}"', html,
                          f"{path} is missing motion preset {preset}")
        # One live preview box per scene (1-4).
        for n in (1, 2, 3, 4):
            self.assertIn(f'id="motion-preview-{n}"', html,
                          f"{path} is missing the Scene {n} motion preview")
        self.assertIn(preview_fn, html,
                      f"{path} must wire the preview to the selects")
        # Removed voice providers must not be offered.
        for value in ("elevenlabs", "googlecloud", "vexyl"):
            self.assertNotIn(f'value="{value}"', html,
                             f"{path} selector must not offer {value}")
        self.assertNotIn("Custom Voice API", html,
                         f"{path} selector must not offer Custom voices")
        # Remaining voice options still there.
        for value in ("auto", "edge_female", "edge_male", "gemini8"):
            self.assertIn(f'value="{value}"', html,
                          f"{path} selector lost option {value}")

    def test_generate_page_motion_and_voices(self):
        self._assert_motion_page("/admin/generate", "refreshMotionPreviews")

    def test_batch_page_motion_and_voices(self):
        self._assert_motion_page("/admin/batch", "refreshBatchMotionPreviews")

    # -- 3b. MOTION_OFF_V1: Off is the first, discoverable choice --------
    def test_off_is_first_option_on_both_pages(self):
        self._login()
        for path in ("/admin/generate", "/admin/batch"):
            page = self.client.get(path)
            self.assertEqual(page.status_code, 200, f"GET {path} should be 200")
            html = page.get_data(as_text=True)
            self.assertIn('value="off"', html, f"{path} must offer Off")
            self.assertLess(html.index('value="off"'),
                            html.index('value="default"'),
                            f"{path} must list Off before any motion preset")
            self.assertIn("মোশন বন্ধ (Off)", html,
                          f"{path} must label Off clearly")

    # -- 4. sidebar stays visible while the page scrolls -----------------
    def test_sidebar_is_sticky(self):
        self._login()
        page = self.client.get("/admin/batch")
        html = page.get_data(as_text=True)
        self.assertIn("SIDEBAR_STICKY_V1", html)
        self.assertIn("position:sticky", html)
        self.assertIn("height:100vh", html)
        self.assertIn("overflow-y:auto", html)

    # -- 5. real FFmpeg zoompan: the new presets really move ------------
    def _test_pattern(self, path):
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (480, 270), (20, 20, 30))
        draw = ImageDraw.Draw(img)
        colors = [(220, 40, 40), (40, 200, 80), (40, 90, 230), (230, 200, 40)]
        for i, color in enumerate(colors):
            x0 = (i % 2) * 240
            y0 = (i // 2) * 135
            draw.rectangle([x0, y0, x0 + 240, y0 + 135], fill=color)
        for x in range(0, 480, 24):
            draw.line([(x, 0), (x + 120, 270)], fill=(255, 255, 255), width=3)
        draw.ellipse([190, 85, 290, 185], fill=(255, 255, 255))
        draw.ellipse([215, 110, 265, 160], fill=(10, 10, 10))
        img.save(path)

    def _zoompan_frames(self, image, preset, out_dir, frames=30):
        z, x, y = self.app._ken_burns_exprs(preset, frames)
        filt = (f"zoompan=z='{z}':x='{x}':y='{y}':d=1:s=320x180:fps=10")
        cmd = ["ffmpeg", "-y", "-v", "error", "-framerate", "10",
               "-loop", "1", "-t", "3", "-i", str(image),
               "-vf", filt, "-frames:v", str(frames),
               str(out_dir / "f%02d.png")]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0,
                         f"ffmpeg zoompan failed for {preset}: {result.stderr}")
        return sorted(out_dir.glob("f*.png"))

    @staticmethod
    def _digest(path):
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()

    def test_ffmpeg_presets_render_differently(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            image = tmp / "pattern.png"
            self._test_pattern(image)
            digests = {}
            for preset in ("static", "zoom_in_fast", "pan_left"):
                out_dir = tmp / preset
                out_dir.mkdir()
                frames = self._zoompan_frames(image, preset, out_dir)
                self.assertEqual(len(frames), 30, f"{preset} frame count")
                digests[preset] = self._digest(frames[-1])
            self.assertEqual(len(set(digests.values())), 3,
                             "last frames must differ per preset: " + str(digests))
            # pan_left actually moves across its own clip.
            pan_dir = tmp / "pan_left"
            pan_frames = sorted(pan_dir.glob("f*.png"))
            self.assertNotEqual(self._digest(pan_frames[0]),
                                self._digest(pan_frames[-1]),
                                "pan_left first/last frames must differ")
            # static is frozen: every frame identical.
            static_dir = tmp / "static"
            static_frames = sorted(static_dir.glob("f*.png"))
            self.assertEqual(
                len({self._digest(f) for f in static_frames}), 1,
                "static must produce identical frames")


    # -- 6. MOTION_OFF_V1 + MOTION_PRESET_FIX_V1: a real render ----------
    # Off + Variation Auto on must produce a frozen Scene 1, while the
    # same Variation plan with an explicit "default" pick must move.
    # (Before MOTION_PRESET_FIX_V1, every non-original preset was silently
    # reset to "default" when Variation was off, so explicit picks were
    # ignored entirely.)
    @staticmethod
    def _silent_wav(path, seconds=4.0):
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(22050)
            w.writeframes(b"\x00\x00" * int(22050 * seconds))

    class _FakeVoiceSession:
        provider = "edge"

        def __init__(self, *args, **kwargs):
            pass

        def speak(self, text, path):
            MotionEffectsTests._silent_wav(path, seconds=4.0)

    def _extract_frame(self, mp4, t, out):
        cmd = ["ffmpeg", "-y", "-v", "error", "-ss", str(t), "-i", str(mp4),
               "-frames:v", "1", str(out)]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0,
                         f"frame extract failed at {t}s: {result.stderr}")
        return out

    @staticmethod
    def _mean_abs_diff(path_a, path_b):
        # Mean per-pixel brightness difference (0-255). A frozen photo
        # scores ~0; a zooming/panning photo scores ~10 on this pattern.
        from PIL import Image, ImageChops, ImageStat
        a = Image.open(path_a).convert("RGB")
        b = Image.open(path_b).convert("RGB")
        return sum(ImageStat.Stat(
            ImageChops.difference(a, b).convert("L")).mean)

    def test_off_honoured_under_variation_auto(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg not installed")
        # Pick a seed whose Variation plan moves Scene 1 hard (not static).
        strong = {"pan_left", "pan_right", "pan_up", "pan_down",
                  "zoom_in_fast", "zoom_out_fast"}
        seed = None
        plan = None
        for candidate in (11, 23, 42, 7, 99, 1234):
            candidate_plan = self.app._resolve_variation(
                {"mode": "auto", "seed": candidate})
            if candidate_plan["motions"][0] in strong:
                seed, plan = candidate, candidate_plan
                break
        self.assertIsNotNone(seed, "need a seed with a moving Scene 1")
        scenes = [("HOOK", "হুক কথা"), ("CTA", "অর্ডার করুন")]
        product = {"title": "Test Product", "price": "৳850",
                   "url": "https://example.com/p", "images": []}
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            image = tmp / "pattern.png"
            self._test_pattern(image)
            out_dir = tmp / "out"
            out_dir.mkdir()
            env = {"VIDEO_ASPECT_RATIO": "1:1", "VIDEO_RESOLUTION": "540",
                   "VIDEO_FPS": "24"}
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(self.app, "OUT", out_dir), \
                    mock.patch.object(self.app, "_download_ad_product_images",
                                      return_value=[str(image)]), \
                    mock.patch.object(self.app, "_VoiceSession",
                                      self._FakeVoiceSession):
                off_mp4 = out_dir / self.app.make_video(
                    product, scenes, voice_provider="auto",
                    motion_scenes=[{"preset": "off"}] * 4,
                    variation={"mode": "auto", "seed": seed})
                on_mp4 = out_dir / self.app.make_video(
                    product, scenes, voice_provider="auto",
                    motion_scenes=[{"preset": "default"}] * 4,
                    variation={"mode": "auto", "seed": seed})
            self.assertTrue(Path(off_mp4).is_file(), "off render must exist")
            self.assertTrue(Path(on_mp4).is_file(), "control render must exist")
            times = (0.3, 0.7, 1.1, 1.5)
            # NOTE: frames are never byte-identical even for a frozen photo —
            # a shine band sweeps across every clip. So "frozen" is measured,
            # not assumed: the photo must barely change (mean abs diff < 1)
            # while the moving control changes ~100x more.
            off_frames = [self._extract_frame(off_mp4, t, tmp / f"off_{t}.png")
                          for t in times]
            off_change = self._mean_abs_diff(off_frames[0], off_frames[-1])
            self.assertLess(off_change, 1.0,
                            "Off + Variation Auto: the photo must stay frozen "
                            f"(first-vs-last mean diff {off_change:.2f})")
            on_frames = [self._extract_frame(on_mp4, t, tmp / f"on_{t}.png")
                         for t in times]
            on_change = self._mean_abs_diff(on_frames[0], on_frames[-1])
            self.assertGreater(on_change, 5.0,
                               "same Variation plan with a moving pick must "
                               f"change the photo (mean diff {on_change:.2f})")


if __name__ == "__main__":
    unittest.main(verbosity=2)
