#!/usr/bin/env python3
"""Tests for MOTION_TOGGLE_V1 — donal's scene-motion tick mark.

"rakho tobe ekta tik mark rakho oi tik mark ta on korle video te on
hobe na korle add hobe na" — keep scene motion, but behind a tick:
tick ON = motion in the video, tick OFF = no motion added.

Proves (offline, dummy data only):
- missing motion_enabled means ON everywhere (parse, resolve, form),
- tick OFF stills every scene incl. CTA, wins over per-scene presets,
  Variation Auto and explicit motion overrides, and removes jitter,
- sub-scene photo changes and the photo after a supplier clip stay
  static when OFF (no rotation re-enabling motion),
- professional transitions between photos STAY when OFF,
- tick ON keeps today's behaviour (presets, per-scene Motion Off),
- generate + batch pages carry the tick (checked, remembered via
  localStorage goince_motion, sent by collectVariation / plain form),
- plain-form and batch posts carry the tick through to the plan.
"""
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

LABELS = ["HOOK", "PRODUCT", "DETAILS", "PRICE", "CTA"]
USER_PRESETS = [{"preset": "pan_left"}, {"preset": "zoom_in_fast"},
                {"preset": "off"}, {"preset": "camera_push"}]


class MotionToggleTests(unittest.TestCase):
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

    def _admin_csrf(self):
        page = self.client.get("/admin")
        return re.search(r'name="csrf_token" value="([^"]+)"',
                         page.get_data(as_text=True)).group(1)

    # -- 1. parsing: missing = ON, explicit off = OFF -------------------
    def test_missing_field_means_on(self):
        self.assertTrue(self.app._parse_variation_request({})["motion_enabled"])
        self.assertTrue(
            self.app._parse_variation_request(None)["motion_enabled"])
        self.assertTrue(self.app._resolve_variation({})["motion_enabled"])
        self.assertTrue(self.app._resolve_variation(
            {"mode": "off"})["motion_enabled"])
        self.assertTrue(self.app._motion_enabled_value(None))

    def test_explicit_values_parse(self):
        for raw, expected in [(True, True), ("on", True), ("true", True),
                              ("1", True), (False, False), ("off", False),
                              ("false", False), ("0", False), ("", False)]:
            self.assertEqual(
                self.app._parse_variation_request(
                    {"motion_enabled": raw})["motion_enabled"],
                expected, raw)

    def test_form_tick_semantics(self):
        from werkzeug.datastructures import MultiDict
        # Old post with no field at all: motion stays ON.
        self.assertTrue(self.app._form_motion_enabled(MultiDict()))
        # Page with tick unchecked: hidden "off" only.
        self.assertFalse(self.app._form_motion_enabled(
            MultiDict([("motion_enabled", "off")])))
        # Page with tick checked: hidden "off" + checkbox "on".
        self.assertTrue(self.app._form_motion_enabled(
            MultiDict([("motion_enabled", "off"),
                       ("motion_enabled", "on")])))

    # -- 2. tick ON = today's behaviour ---------------------------------
    def test_tick_on_auto_motions_move(self):
        plan = self.app._resolve_variation(
            {"mode": "auto", "seed": 7, "motion_enabled": True})
        self.assertTrue(plan["motion_enabled"])
        self.assertNotIn("static", plan["motions"])
        presets, off = self.app._effective_scene_motions(
            5, USER_PRESETS, plan)
        # Variation Auto supplies scenes 1-4 (per-scene Off honoured).
        self.assertEqual(presets[2], "static")
        self.assertTrue(off[2])
        self.assertNotEqual(presets[4], "static", "CTA keeps its push-in")

    def test_tick_on_variation_off_uses_user_presets(self):
        plan = self.app._resolve_variation(
            {"mode": "off", "seed": 7, "motion_enabled": True})
        presets, off = self.app._effective_scene_motions(
            5, USER_PRESETS, plan)
        self.assertEqual(presets[:4], ["pan_left", "zoom_in_fast",
                                       "static", "camera_push"])
        self.assertEqual(off, [False, False, True, False, False])

    # -- 3. tick OFF = completely still ---------------------------------
    def test_tick_off_auto_plan_is_static_no_jitter(self):
        plan = self.app._resolve_variation(
            {"mode": "auto", "seed": 7, "motion_enabled": False})
        self.assertFalse(plan["motion_enabled"])
        self.assertEqual(plan["motions"], ["static"] * 4)
        self.assertEqual(plan["zoom_jitter"], 1.0)
        self.assertEqual(plan["pan_jitter"], [0.0] * 4)
        # Even an explicit motion override cannot re-enable motion.
        plan2 = self.app._resolve_variation({
            "mode": "auto", "seed": 7, "motion_enabled": False,
            "motions": ["pan_left", "pan_right", "camera_push",
                        "zoom_in_fast"]})
        self.assertEqual(plan2["motions"], ["static"] * 4)

    def test_tick_off_effective_motions_all_static_incl_cta(self):
        for mode in ("auto", "off"):
            plan = self.app._resolve_variation(
                {"mode": mode, "seed": 7, "motion_enabled": False})
            presets, off = self.app._effective_scene_motions(
                5, USER_PRESETS, plan)
            self.assertEqual(presets, ["static"] * 5, mode)
            self.assertEqual(off, [True] * 5, mode)
            for preset in presets:
                z, x, y = self.app._ken_burns_exprs(preset, 120)
                self.assertEqual(z, "1.000")
                self.assertNotIn("on", x)
                self.assertNotIn("on", y)

    def test_tick_off_subscene_and_after_clip_stay_static(self):
        # Two photos in scene 0, a supplier clip in scene 1, then photos.
        visual_plan = [("original", "a"), ("original", "b"),
                       ("clip", "c"), ("original", "d"),
                       ("original", "e")]
        scene_for_visual = [0, 0, 1, 2, 2]
        presets, off = self.app._effective_scene_motions(
            5, USER_PRESETS,
            self.app._resolve_variation(
                {"mode": "auto", "seed": 7, "motion_enabled": False}))
        motions = self.app._visual_motion_plan(
            visual_plan, scene_for_visual, presets, off,
            motion_enabled=False)
        self.assertEqual(motions, ["static"] * 5,
                         "rotation / after-clip fix must not re-enable")

    def test_tick_on_subscene_rotation_and_clip_unchanged(self):
        visual_plan = [("original", "a"), ("original", "b"),
                       ("clip", "c"), ("original", "d")]
        scene_for_visual = [0, 0, 1, 2]
        presets = ["pan_left", "camera_push", "pan_left",
                   "zoom_in_fast", "camera_push"]
        motions = self.app._visual_motion_plan(
            visual_plan, scene_for_visual, presets, [False] * 5,
            motion_enabled=True)
        self.assertEqual(motions[0], "pan_left")
        self.assertNotIn(motions[1], ("pan_left", "static"),
                         "second photo in a scene rotates")
        self.assertEqual(motions[2], "static", "clip itself is static")
        self.assertNotEqual(motions[3], motions[1],
                            "photo after clip must not repeat pre-clip")

    def test_transitions_stay_when_tick_off(self):
        plan = self.app._professional_transition_plan(
            LABELS, ["static"] * 5, seed=7, mode="auto",
            requested="professional")
        self.assertEqual(len(plan), 4, "every join still transitions")
        for join in plan:
            self.assertIn(join["type"],
                          self.app.PROFESSIONAL_TRANSITION_TYPES)
            self.assertGreater(join["duration"], 0)
        # Dip-to-black into PRICE and CTA survives.
        self.assertEqual(plan[2]["type"], "dip_black")
        self.assertEqual(plan[3]["type"], "dip_black")

    def test_display_mentions_motion_off(self):
        auto = self.app._resolve_variation(
            {"mode": "auto", "seed": 7, "motion_enabled": False})
        self.assertIn("মোশন বন্ধ", self.app._variation_display(auto))
        off = self.app._resolve_variation(
            {"mode": "off", "seed": 7, "motion_enabled": False})
        self.assertIn("মোশন বন্ধ", self.app._variation_display(off))

    # -- 4. pages carry the tick ----------------------------------------
    def test_tick_on_generate_and_batch_pages(self):
        self._login()
        for path in ("/admin/generate", "/admin/batch"):
            page = self.client.get(path)
            self.assertEqual(page.status_code, 200, path)
            html = page.get_data(as_text=True)
            self.assertIn("দৃশ্যের মোশন চালু রাখুন", html, path)
            self.assertIn('id="motion-enabled"', html, path)
            self.assertIn('name="motion_enabled" value="on" checked',
                          html, f"{path} tick must default ON")
            self.assertIn('type="hidden" name="motion_enabled" value="off"',
                          html, path)
            self.assertIn("goince_motion", html,
                          f"{path} must remember the tick")
        gen = self.client.get("/admin/generate").get_data(as_text=True)
        self.assertIn("motion_enabled: !motionEl || motionEl.checked", gen,
                      "collectVariation must send the tick")

    # -- 5. posts carry the tick ----------------------------------------
    def test_api_post_tick_off_reaches_worker(self):
        self._login()
        captured = {}

        def fake_worker(*args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs

        scenes = [{"label": label, "text": text} for label, text in [
            ("HOOK", "হুক"), ("PRODUCT", "পণ্য"), ("DETAILS", "বিবরণ"),
            ("PRICE", "দাম"), ("CTA", "অর্ডার করুন")]]
        with mock.patch.object(self.app, "_check_public_url",
                               return_value=None), \
                mock.patch.object(self.app, "_ad_video_worker",
                                  side_effect=fake_worker):
            resp = self.client.post("/api/ad-generate", json={
                "url": "https://example.com/product", "make_video": "yes",
                "voice_provider": "auto", "edited_scenes": scenes,
                "variation": {"mode": "auto", "motion_enabled": False},
            })
        self.assertEqual(resp.status_code, 202)
        variation = captured["kwargs"].get("variation") or {}
        self.assertFalse(variation.get("motion_enabled"))

    def test_batch_post_tick_off_and_missing(self):
        self._login()
        csrf = self._admin_csrf()
        base = {
            "csrf_token": csrf,
            "urls": "https://example.com/product",
            "voice_provider": "auto",
            "scene_HOOK": "হুক", "scene_PRODUCT": "পণ্য",
            "scene_DETAILS": "বিবরণ", "scene_PRICE": "দাম",
            "scene_CTA": "অর্ডার করুন",
        }
        for extra, expected in [
                ({"motion_enabled": ["off"]}, False),
                ({"motion_enabled": ["off", "on"]}, True),
                ({}, True)]:
            captured = {}

            def fake_worker(specs):
                captured["specs"] = specs

            data = dict(base)
            data.update(extra)
            with mock.patch.object(self.app, "_check_public_url",
                                   return_value=None), \
                    mock.patch.object(self.app, "_admin_batch_worker",
                                      side_effect=fake_worker):
                resp = self.client.post("/admin/batch", data=data,
                                        follow_redirects=False)
            self.assertEqual(resp.status_code, 302, extra)
            variation = captured["specs"][0][9]
            self.assertEqual(variation["motion_enabled"], expected, extra)


if __name__ == "__main__":
    unittest.main()
