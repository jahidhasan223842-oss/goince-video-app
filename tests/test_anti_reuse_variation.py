"""ANTI_REUSE_V2 + PRODUCT_VIDEO_COUNT_V1 tests.

Same photo, many videos: framing/grade/fill/subtitle/logo/pacing/
audio vary per seed within professional bounds; per-product counter
counts videos and no variation combination repeats for a product.

Run: python -m unittest tests.test_anti_reuse_variation -v
"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

URL = "https://goince.com/product/7"


class VariationPlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m
        cls.m = m

    def plan(self, seed, **kw):
        req = {"mode": "auto", "seed": seed}
        req.update(kw)
        return self.m._resolve_variation(
            req, bgm_tracks=["a.mp3", "b.mp3", "c.mp3"])

    def test_same_seed_identical_plan(self):
        self.assertEqual(self.plan(42, vary_voice=True, vary_bgm=True),
                         self.plan(42, vary_voice=True, vary_bgm=True))

    def test_dimensions_vary_across_seeds(self):
        plans = [self.plan(s, vary_voice=True, vary_bgm=True)
                 for s in range(1, 41)]
        def distinct(fn):
            return len({fn(p) for p in plans})
        self.assertGreater(distinct(lambda p: p["grade"]["name"]), 3)
        self.assertGreater(distinct(
            lambda p: p["subtitle_style"]["highlight"]), 3)
        self.assertGreater(distinct(lambda p: p["logo_style"]["corner"]), 1)
        self.assertGreater(distinct(
            lambda p: round(p["hook_framing"]["zoom"], 2)), 5)
        self.assertGreater(distinct(
            lambda p: round(p["hook_framing"]["focal_x"], 2)), 5)
        self.assertGreater(distinct(lambda p: p["frame_fill"]), 1)
        self.assertGreater(distinct(
            lambda p: round(p["fill_style"]["brightness"], 2)), 5)
        self.assertGreater(distinct(
            lambda p: p["photo_interval_effective"]), 10)
        self.assertGreater(distinct(lambda p: p["bgm_offset_seconds"]), 10)
        self.assertGreater(distinct(lambda p: p["bgm_level_factor"]), 10)
        self.assertGreater(distinct(lambda p: p["voice_rate"]), 3)
        self.assertGreater(distinct(lambda p: p["voice_pitch"]), 2)
        self.assertGreater(distinct(
            lambda p: tuple(p["motion_easing"])), 5)
        self.assertGreater(distinct(
            lambda p: self.m._variation_signature(p)), 30)

    def test_bounds_all_strengths(self):
        for strength in ("light", "medium", "strong"):
            for seed in range(1, 31):
                p = self.plan(seed, strength=strength)
                g = p["grade"]
                self.assertTrue(0.94 <= g["brightness"] <= 1.09, g)
                self.assertTrue(0.92 <= g["contrast"] <= 1.12, g)
                self.assertTrue(0.40 <= g["saturation"] <= 1.32, g)
                self.assertTrue(-0.85 <= g["warmth"] <= 0.85, g)
                f = p["hook_framing"]
                self.assertTrue(1.0 <= f["zoom"] <= 1.45, f)
                self.assertTrue(0.3 <= f["focal_x"] <= 0.7, f)
                self.assertTrue(0.3 <= f["focal_y"] <= 0.7, f)
                self.assertTrue(0.85 <= f["scale"] <= 1.0, f)
                sub = p["subtitle_style"]
                self.assertTrue(0.85 <= sub["size_factor"] <= 1.18, sub)
                self.assertTrue(0.7 <= sub["stroke_factor"] <= 1.4, sub)
                self.assertTrue(120 <= sub["shadow_alpha"] <= 220, sub)
                logo = p["logo_style"]
                self.assertIn(logo["corner"], ("tl", "tr"))
                self.assertTrue(0.7 <= logo["opacity"] <= 1.0, logo)
                self.assertTrue(0.8 <= logo["size_factor"] <= 1.3, logo)
                self.assertTrue(0 <= p["bgm_offset_seconds"] <= 20)
                self.assertTrue(0.7 <= p["bgm_level_factor"] <= 1.35)
                self.assertTrue(1.0 <= p["photo_interval_effective"] <= 10.0)

    def test_strength_scales_deviation(self):
        def max_zoom(strength):
            return max(self.m._visual_framing(s, 1, strength)["zoom"]
                       for s in range(1, 60))
        self.assertLess(max_zoom("light"), max_zoom("strong"))
        mono_light = self.m._grade_params("mono", "light")["saturation"]
        mono_strong = self.m._grade_params("mono", "strong")["saturation"]
        self.assertGreater(mono_light, mono_strong)

    def test_strength_parse(self):
        m = self.m
        self.assertEqual(m._parse_variation_request({})["strength"],
                         "medium")
        self.assertEqual(
            m._parse_variation_request({"strength": "বেশি"})["strength"],
            "strong")
        self.assertEqual(
            m._parse_variation_request({"strength": "junk"})["strength"],
            "medium")

    def test_variation_off_is_neutral(self):
        p = self.m._resolve_variation({"mode": "off", "seed": 9},
                                      bgm_tracks=["a.mp3"])
        self.assertEqual(p["grade"]["saturation"], 1.0)
        self.assertEqual(p["grade"]["warmth"], 0.0)
        self.assertEqual(p["hook_framing"]["zoom"], 1.0)
        self.assertEqual(p["subtitle_style"]["highlight"], "gold")
        self.assertEqual(p["logo_style"]["corner"], "tl")
        self.assertEqual(p["logo_style"]["opacity"], 1.0)
        self.assertEqual(p["bgm_offset_seconds"], 0.0)
        self.assertEqual(p["bgm_level_factor"], 1.0)
        self.assertEqual(p["voice_rate"], "-10%")
        self.assertEqual(p["frame_fill"], "blur")

    def test_motion_tick_off_stills_everything(self):
        p = self.plan(5, motion_enabled=False)
        self.assertEqual(p["motions"], ["static"] * 4)
        self.assertEqual(p["motion_easing"], ["linear"] * 4)
        self.assertEqual(p["zoom_jitter"], 1.0)
        self.assertEqual(p["pan_jitter"], [0.0] * 4)
        # Framing/grade still vary: still photo, different look.
        self.assertGreater(p["hook_framing"]["zoom"], 1.0)

    def test_toggles_respected(self):
        p = self.plan(5, subtitles_enabled=False, bgm_enabled=False)
        self.assertFalse(p["subtitles_enabled"])
        self.assertFalse(p["bgm_enabled"])
        self.assertIsNone(p["bgm"])
        # Voice rate/pitch only with the vary-voice tick.
        self.assertEqual(self.plan(5)["voice_rate"], "-10%")
        self.assertEqual(self.plan(5)["voice_pitch"], "+0Hz")

    def test_gallery_pacing_jitter_preserves_totals(self):
        m = self.m
        base = m._gallery_visual_plan(list(range(3)), [9.0] * 5,
                                      photo_interval=1.5, seed=7)
        jit = m._gallery_visual_plan(list(range(3)), [9.0] * 5,
                                     photo_interval=1.5, seed=7,
                                     duration_jitter=0.18)
        self.assertAlmostEqual(sum(d for _i, _s, d in jit), 45.0)
        for scene in range(5):
            self.assertAlmostEqual(
                sum(d for _i, s, d in jit if s == scene), 9.0)
        self.assertNotEqual([d for _i, _s, d in base],
                            [d for _i, _s, d in jit])

    def test_transition_durations_vary_in_bounds(self):
        m = self.m
        labels = ["HOOK", "PRODUCT", "DETAILS", "PRICE", "CTA"]
        motions = ["pan_left", "camera_push", "pan_right",
                   "default", "camera_push"]
        durations = set()
        xfades = set()
        for seed in range(1, 40):
            for join in m._professional_transition_plan(
                    labels, motions, seed=seed, strength="strong"):
                self.assertTrue(0.35 <= join["duration"] <= 0.50, join)
                durations.add(join["duration"])
                xfades.add(join["xfade"])
        self.assertGreater(len(durations), 10)
        self.assertTrue(any(x.startswith("smooth") for x in xfades))
        off = m._professional_transition_plan(
            labels, motions, seed=3, mode="off")
        self.assertTrue(all(j["duration"] in (0.42, 0.45) for j in off))

    def test_easing_expressions(self):
        m = self.m
        lin = m._ken_burns_exprs("zoom_in_slow", 90)
        out = m._ken_burns_exprs("zoom_in_slow", 90, easing="ease_out")
        self.assertNotEqual(lin[0], out[0])
        self.assertIn("pow", out[0])
        static = m._ken_burns_exprs("static", 90, easing="ease_out")
        self.assertEqual(static[0], "1.000")


class CounterNoRepeatTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m
        cls.m = m

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = self.m._PRODUCT_VIDEO_FILE
        self.m._PRODUCT_VIDEO_FILE = Path(self.tmp.name) / "counts.json"
        self.product = {"url": URL, "title": "Food Chopper"}

    def tearDown(self):
        self.m._PRODUCT_VIDEO_FILE = self.old
        self.tmp.cleanup()

    def reserve_confirm(self, req=None, candidates=None):
        plan = self.m._reserve_product_variation(
            self.product, req or {"mode": "auto"},
            bgm_tracks=["a.mp3"], candidate_seeds=candidates)
        self.m._finish_product_variation(plan, True)
        return plan

    def test_key_normalisation(self):
        m = self.m
        self.assertEqual(m._product_video_key(URL),
                         m._product_video_key(
                             "https://www.goince.com/product/7/?utm=x"))
        self.assertNotEqual(m._product_video_key(URL),
                            m._product_video_key(
                                "https://goince.com/product/8"))

    def test_counter_and_numbers(self):
        self.assertEqual(self.m._product_video_info(URL)["count"], 0)
        plans = [self.reserve_confirm() for _ in range(5)]
        self.assertEqual([p["variation_number"] for p in plans],
                         [1, 2, 3, 4, 5])
        info = self.m._product_video_info(URL)
        self.assertEqual(info["count"], 5)
        self.assertEqual(info["next_number"], 6)
        self.assertEqual(info["title"], "Food Chopper")
        rows = self.m._product_video_counts()
        self.assertEqual(rows[0]["count"], 5)

    def test_no_repeat_combinations(self):
        plans = [self.reserve_confirm() for _ in range(8)]
        sigs = [self.m._variation_signature(p) for p in plans]
        self.assertEqual(len(set(sigs)), 8, sigs)
        seeds = [p["seed"] for p in plans]
        self.assertEqual(len(set(seeds)), 8, seeds)

    def test_explicit_seed_honoured_but_counted(self):
        plan = self.reserve_confirm({"mode": "auto", "seed": 777})
        self.assertEqual(plan["seed"], 777)
        self.assertEqual(plan["variation_number"], 1)
        self.assertEqual(self.m._product_video_info(URL)["count"], 1)

    def test_failure_releases_reservation(self):
        plan = self.m._reserve_product_variation(
            self.product, {"mode": "auto"}, bgm_tracks=[])
        self.m._finish_product_variation(plan, False)
        self.assertEqual(self.m._product_video_info(URL)["count"], 0)
        plan2 = self.reserve_confirm()
        self.assertEqual(plan2["variation_number"], 1)

    def test_exhaustion_picks_least_recently_used(self):
        # Two distinct combinations, then only those candidates again:
        # the older one (least recently used) must come back first.
        first = self.reserve_confirm(candidates=[11])
        second = None
        for cand in range(12, 200):
            probe = self.m._resolve_variation(
                {"mode": "auto", "seed": cand}, bgm_tracks=["a.mp3"])
            if (self.m._variation_signature(probe)
                    != self.m._variation_signature(first)):
                second = self.reserve_confirm(candidates=[cand])
                break
        self.assertIsNotNone(second)
        third = self.m._reserve_product_variation(
            self.product, {"mode": "auto"}, bgm_tracks=["a.mp3"],
            candidate_seeds=[second["seed"], first["seed"]])
        self.assertEqual(self.m._variation_signature(third),
                         self.m._variation_signature(first))
        self.assertEqual(third["variation_number"], 3)

    def test_other_product_independent(self):
        self.reserve_confirm()
        other = {"url": "https://goince.com/product/9", "title": "X"}
        plan = self.m._reserve_product_variation(
            other, {"mode": "auto"}, bgm_tracks=[])
        self.assertEqual(plan["variation_number"], 1)

    def test_count_endpoint(self):
        self.reserve_confirm()
        self.reserve_confirm()
        client = self.m.app.test_client()
        with client.session_transaction() as sess:
            sess["admin_logged_in"] = True
        resp = client.get("/api/product-video-count",
                          query_string={"url": URL})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["next_number"], 3)


class RenderDifferenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m
        cls.m = m

    def _photo(self):
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (800, 800), (240, 240, 235))
        d = ImageDraw.Draw(img)
        d.ellipse((200, 180, 600, 620), fill=(200, 60, 40))
        d.rectangle((320, 90, 480, 220), fill=(40, 90, 200))
        d.rectangle((150, 620, 650, 700), fill=(50, 160, 80))
        return img

    def test_stills_differ_by_seed_and_off_is_stable(self):
        m = self.m
        scenes = [("HOOK", "কথা")]
        with tempfile.TemporaryDirectory() as td:
            outs = {}
            for name, plan in (
                    ("a", m._resolve_variation({"seed": 11})),
                    ("b", m._resolve_variation({"seed": 222})),
                    ("off", m._resolve_variation(
                        {"mode": "off", "seed": 11})),
                    ("plain", None)):
                path = Path(td) / f"{name}.png"
                if plan is None:
                    m._render_ad_scene({}, scenes, 0, self._photo(), path,
                                       canvas=(540, 960))
                else:
                    m._render_ad_scene(
                        {}, scenes, 0, self._photo(), path,
                        canvas=(540, 960),
                        fill_variant=plan["frame_fill"],
                        grade=plan["grade"],
                        framing=m._visual_framing(
                            plan["seed"], 0, plan["strength"],
                            plan["mode"]),
                        fill_style=plan["fill_style"],
                        logo_style=plan["logo_style"])
                outs[name] = path.read_bytes()
            self.assertNotEqual(outs["a"], outs["b"])
            self.assertEqual(outs["off"], outs["plain"])

    def test_subtitle_highlight_colour(self):
        m = self.m
        layout = m._subtitle_line_layout(["অর্ডার", "করুন"], 540, 960)
        strip = m._render_subtitle_strip(
            layout, 2, 540, 160, highlight_rgb=[56, 189, 248])
        colours = strip.getcolors(maxcolors=1000000)
        self.assertTrue(any(c[1][:3] == (56, 189, 248) for c in colours))

    def test_ui_controls_present(self):
        index = (ROOT / "templates" / "index.html").read_text(
            encoding="utf-8")
        batch = (ROOT / "templates" / "admin_batch.html").read_text(
            encoding="utf-8")
        library = (ROOT / "templates" / "admin_library.html").read_text(
            encoding="utf-8")
        for text in (index, batch):
            self.assertIn("variation-strength", text)
            self.assertIn("goince_variation_strength", text)
            self.assertIn("ভিন্নতার মাত্রা", text)
        self.assertIn("product-video-count", index)
        self.assertIn("এই প্রোডাক্টের ভিডিও বানানো হয়েছে", index)
        self.assertIn("product_counts", library)
        self.assertIn("প্রোডাক্ট অনুযায়ী ভিডিওর সংখ্যা", library)


if __name__ == "__main__":
    unittest.main()
