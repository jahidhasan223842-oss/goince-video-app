"""GALLERY_SCENES_V1 + PROFESSIONAL_TRANSITIONS_V1 tests."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

LABELS = ["HOOK", "PRODUCT", "DETAILS", "PRICE", "CTA"]


class GallerySceneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m
        cls.m = m

    def test_five_photos_five_scenes(self):
        photos = ["A", "B", "C", "D", "E", "F"]
        self.assertEqual(self.m._gallery_scene_plan(photos, 5),
                         ["A", "B", "C", "D", "E"])

    def test_two_photos_no_back_to_back_repeat(self):
        plan = self.m._gallery_scene_plan(["A", "B"], 5)
        self.assertEqual(plan, ["A", "B", "A", "B", "A"])
        self.assertTrue(all(a != b for a, b in zip(plan, plan[1:])))

    def test_one_photo_unchanged_behaviour(self):
        self.assertEqual(self.m._gallery_scene_plan(["A"], 5),
                         ["A"] * 5)

    def test_duplicates_removed_hero_first(self):
        self.assertEqual(
            self.m._gallery_scene_plan(["hero", "hero", "B", "C"], 5),
            ["hero", "B", "C", "hero", "B"])


class ProfessionalTransitionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m
        cls.m = m

    def test_only_professional_set_and_short_durations(self):
        for seed in range(1, 40):
            plan = self.m._professional_transition_plan(
                LABELS,
                ["pan_left", "camera_push", "zoom_in_slow",
                 "default", "camera_push"],
                seed=seed)
            self.assertEqual(len(plan), 4)
            for join in plan:
                self.assertIn(join["type"],
                              self.m.PROFESSIONAL_TRANSITION_TYPES)
                self.assertIn(join["xfade"],
                              ("fade", "slideleft", "slideright", "slideup",
                               "slidedown", "smoothleft", "smoothright",
                               "smoothup", "smoothdown",
                               "zoomin", "fadeblack"))
                self.assertGreaterEqual(join["duration"], 0.35)
                self.assertLessEqual(join["duration"], 0.5)

    def test_dip_before_price_and_cta(self):
        plan = self.m._professional_transition_plan(
            LABELS, ["default"] * 5, seed=3)
        self.assertEqual(plan[2]["type"], "dip_black")
        self.assertEqual(plan[2]["into"], "PRICE")
        self.assertEqual(plan[3]["type"], "dip_black")
        self.assertEqual(plan[3]["into"], "CTA")
        self.assertEqual(plan[3]["xfade"], "fadeblack")

    def test_slide_follows_pan_direction(self):
        # Force the slide branch across seeds: pan_left must slide left.
        seen = set()
        for seed in range(1, 80):
            plan = self.m._professional_transition_plan(
                LABELS,
                ["pan_left", "pan_right", "default", "default", "default"],
                seed=seed)
            if plan[0]["type"] == "slide":
                seen.add(plan[0]["xfade"])
        self.assertTrue(seen <= {"slideleft", "smoothleft"}, seen)
        self.assertTrue(seen)

    def test_seed_reproduces(self):
        args = (LABELS, ["pan_right", "camera_push", "default",
                         "default", "camera_push"])
        self.assertEqual(
            self.m._professional_transition_plan(*args, seed=42),
            self.m._professional_transition_plan(*args, seed=42))

    def test_legacy_requests_map_to_professional_set(self):
        for requested in ("crossfade", "dip", "cut"):
            plan = self.m._professional_transition_plan(
                LABELS, ["default"] * 5, seed=1, requested=requested)
            self.assertTrue(all(
                j["type"] in self.m.PROFESSIONAL_TRANSITION_TYPES
                for j in plan), requested)

    def test_variation_auto_adjacent_motions_distinct(self):
        for seed in range(1, 60):
            plan = self.m._resolve_variation({"mode": "auto", "seed": seed})
            motions = plan["motions"]
            self.assertTrue(all(a != b for a, b in zip(motions, motions[1:])),
                            (seed, motions))
            self.assertNotIn("static", motions)
            self.assertEqual(plan["transition"], "professional")
            self.assertIn(plan["frame_fill"], ("blur", "dark"))

    def test_effective_motions_honour_off_and_cta_distinct(self):
        presets, off = self.m._effective_scene_motions(
            5,
            [{"preset": "off"}, {"preset": "pan_left"},
             {"preset": "pan_right"}, {"preset": "camera_push"}],
            {"mode": "off"})
        self.assertEqual(presets[0], "static")
        self.assertTrue(off[0])
        self.assertEqual(presets[1:4],
                         ["pan_left", "pan_right", "camera_push"])
        self.assertNotEqual(presets[4], presets[3])


if __name__ == "__main__":
    unittest.main()


class GalleryAllPhotosTests(unittest.TestCase):
    """GALLERY_ALL_PHOTOS_V1 + PHOTO_INTERVAL_V1 pacing.

    Donal's seconds-per-photo control: default 3s, range 1-10s.
    Slots = floor(narration / interval), CTA photo counts as one slot
    and holds its whole scene.
    """

    @classmethod
    def setUpClass(cls):
        import app as m
        cls.m = m

    @property
    def app(self):
        return self.m

    def test_default_3s_applied(self):
        # 18s at default 3s -> 6 photo slots.
        plan = self.app._gallery_visual_plan(list(range(15)), [3.6] * 5)
        self.assertEqual(len({img for img, _s, _d in plan}), 6)
        self.assertEqual(plan[0][0], 0)  # hero first
        self.assertAlmostEqual(sum(d for _i, _s, d in plan), 18.0)
        self.assertEqual(
            self.app._parse_variation_request({})["photo_interval"], 3.0)
        self.assertEqual(
            self.app._resolve_variation({})["photo_interval"], 3.0)
        self.assertEqual(
            self.app._resolve_variation(
                {"mode": "off"})["photo_interval"], 3.0)

    def test_custom_interval_honoured_more_photos(self):
        # 15s at 1.5s -> 10 slots; at 1.2s/18s all 15 show.
        plan = self.app._gallery_visual_plan(
            list(range(15)), [3.0] * 5, photo_interval=1.5)
        self.assertEqual(len({img for img, _s, _d in plan}), 10)
        plan = self.app._gallery_visual_plan(
            list(range(15)), [3.6] * 5, photo_interval=1.2)
        self.assertEqual([img for img, _s, _d in plan], list(range(15)))

    def test_cap_when_photos_exceed_slots(self):
        plan = self.app._gallery_visual_plan(
            list(range(15)), [3.0] * 5, photo_interval=3.0)
        self.assertEqual([img for img, _s, _d in plan], [0, 1, 2, 3, 4])

    def test_photos_cycle_until_voice_ends(self):
        # PHOTO_CYCLE_V1: 5 photos, 30s narration, 3s interval ->
        # rotation 1-2-3-4-5-1-2-3-4-5, CTA holds the last slot.
        plan = self.app._gallery_visual_plan(
            [1, 2, 3, 4, 5], [6.0] * 5, photo_interval=3.0)
        self.assertEqual([img for img, _s, _d in plan],
                         [1, 2, 3, 4, 5, 1, 2, 3, 4, 5])
        self.assertEqual(plan[-1][1], 4)  # CTA scene
        # Rendered duration equals narration duration.
        self.assertAlmostEqual(sum(d for _i, _s, d in plan), 30.0)
        # 3 photos cycle the same way; 2 photos alternate.
        plan = self.app._gallery_visual_plan(
            ["a", "b", "c"], [3.0] * 5, photo_interval=1.5)
        self.assertEqual([img for img, _s, _d in plan],
                         ["a", "b", "c"] * 3 + ["a"])
        plan = self.app._gallery_visual_plan(
            ["a", "b"], [3.0] * 5, photo_interval=1.5)
        self.assertEqual([img for img, _s, _d in plan],
                         ["a", "b"] * 5)

    def test_no_consecutive_repeats_any_case(self):
        for n in (2, 3, 5, 8, 15):
            for interval in (1.0, 1.5, 3.0, 5.0):
                plan = self.app._gallery_visual_plan(
                    list(range(n)), [3.6] * 5, photo_interval=interval)
                seq = [img for img, _s, _d in plan]
                self.assertTrue(
                    all(a != b for a, b in zip(seq, seq[1:])),
                    (n, interval, seq))
                self.assertAlmostEqual(
                    sum(d for _i, _s, d in plan), 18.0)

    def test_1_photo_unchanged(self):
        plan = self.app._gallery_visual_plan(
            ["only"], [3.0] * 5, photo_interval=1.5)
        self.assertEqual(plan, [("only", i, 3.0) for i in range(5)])

    def test_interval_clamped_1_to_10(self):
        self.assertEqual(self.app._clamp_photo_interval(0.2), 1.0)
        self.assertEqual(self.app._clamp_photo_interval(99), 10.0)
        self.assertEqual(self.app._clamp_photo_interval("bad"), 3.0)
        self.assertEqual(self.app._clamp_photo_interval(None), 3.0)
        self.assertEqual(
            self.app._parse_variation_request(
                {"photo_interval": "0.5"})["photo_interval"], 1.0)
        self.assertEqual(
            self.app._parse_variation_request(
                {"photo_interval": 42})["photo_interval"], 10.0)

    def test_cta_holds_one_photo(self):
        for n, interval in ((3, 1.5), (5, 3.0), (10, 1.5), (15, 1.2)):
            plan = self.app._gallery_visual_plan(
                list(range(n)), [3.0] * 5, photo_interval=interval)
            cta = [(img, d) for img, s, d in plan if s == 4]
            self.assertEqual(len(cta), 1, (n, interval))
            self.assertEqual(cta[0][1], 3.0, (n, interval))

    def test_many_photos_cycle_within_scenes(self):
        plan = self.app._gallery_visual_plan(
            list(range(10)), [3.0] * 5, photo_interval=1.5)
        self.assertEqual(len({img for img, _s, _d in plan}), 10)
        per_scene = {}
        for _img, scene, _d in plan:
            per_scene[scene] = per_scene.get(scene, 0) + 1
        self.assertTrue(any(per_scene[s] > 1 for s in range(4)))
        self.assertEqual(per_scene[4], 1)

    def test_interval_control_on_generate_and_batch_pages(self):
        for name in ("index.html", "admin_batch.html"):
            text = (ROOT / "templates" / name).read_text(encoding="utf-8")
            self.assertIn("প্রতি ছবি কত সেকেন্ড", text, name)
            self.assertIn('name="photo_interval"', text, name)
            self.assertIn('min="1"', text, name)
            self.assertIn('max="10"', text, name)
            self.assertIn('step="0.5"', text, name)
            # default 3s (literal on generate, form-state conditional
            # on batch since BATCH_FORM_PRESERVE_V1)
            self.assertRegex(text, r'value="3"|photo_interval or 3', name)
            self.assertIn("goince_photo_interval", text, name)


class PhotoShuffleTests(unittest.TestCase):
    """PHOTO_SHUFFLE_V1: order changes every render (variation seed)."""

    @classmethod
    def setUpClass(cls):
        import app as m
        cls.m = m

    def _seq(self, n, total, interval, seed):
        plan = self.m._gallery_visual_plan(
            list(range(1, n + 1)), [total / 5] * 5,
            photo_interval=interval, seed=seed)
        return [img for img, _s, _d in plan]

    def test_different_seeds_different_orders(self):
        orders = {tuple(self._seq(15, 18, 3.0, seed))
                  for seed in (1, 2, 3, 4, 5)}
        self.assertGreater(len(orders), 1)

    def test_same_seed_reproduces(self):
        self.assertEqual(self._seq(15, 18, 3.0, 42),
                         self._seq(15, 18, 3.0, 42))

    def test_no_consecutive_repeats_including_cycle_boundary(self):
        for seed in range(1, 21):
            seq = self._seq(5, 30, 3.0, seed)
            self.assertTrue(
                all(a != b for a, b in zip(seq, seq[1:])), (seed, seq))

    def test_all_photos_before_any_repeat_within_pass(self):
        seq = self._seq(5, 30, 3.0, 7)
        self.assertEqual(sorted(seq[:5]), [1, 2, 3, 4, 5])
        self.assertEqual(sorted(seq[5:10]), [1, 2, 3, 4, 5])

    def test_shuffle_even_when_variation_off_seed_present(self):
        # make_video always passes the variation seed, Off included;
        # a random seed therefore shuffles every render.
        plan = self.m._resolve_variation({"mode": "off"})
        self.assertIn("seed", plan)
        seq_a = self._seq(10, 15, 1.5, plan["seed"])
        seq_b = self._seq(10, 15, 1.5, plan["seed"])
        self.assertEqual(seq_a, seq_b)
