"""SUBTITLES_WORD_BY_WORD_V1 tests: word timings, reveal steps,
strip rendering (gold current word), toggle plumbing, Bangla shaping.

Run from repo/scratch root: python -m unittest tests.test_subtitles -v
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SCENES = [
    ("HOOK", "পেঁয়াজ কাটতে গিয়ে চোখে পানি আসে?"),
    ("PRODUCT", "এই চার-ইন-এক রিচার্জেবল ফুড চপারটি দেখুন"),
    ("DETAILS", "এক চার্জে অনেকক্ষণ চলে, ধোয়াও খুব সহজ"),
    ("PRICE", "আজকের অফারে মাত্র নয়শো নিরানব্বই টাকা"),
    ("CTA", "এখনই অর্ডার করুন, ক্যাশ অন ডেলিভারি"),
]
DURATIONS = [3.0, 3.0, 3.0, 3.0, 3.0]


class SubtitleTimingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m
        cls.m = m

    def test_word_timings_sum_and_monotonic(self):
        for _label, caption in SCENES:
            timings = self.m._subtitle_word_timings(caption, 3.0)
            self.assertEqual([w for w, _s, _e in timings],
                             caption.split())
            self.assertAlmostEqual(timings[0][1], 0.0)
            self.assertAlmostEqual(timings[-1][2], 3.0)
            total = sum(e - s for _w, s, e in timings)
            self.assertAlmostEqual(total, 3.0, places=6)
            for (_w1, _s1, e1), (_w2, s2, _e2) in zip(timings, timings[1:]):
                self.assertAlmostEqual(e1, s2, places=6)
                self.assertLess(_s1, e1)

    def test_longer_words_get_more_time(self):
        # Proportional to character length: a long word's span beats a
        # short word's span in the same line.
        timings = dict((w, e - s) for w, s, e in
                       self.m._subtitle_word_timings(
                           "অনেকক্ষণ চলে", 2.0))
        self.assertGreater(timings["অনেকক্ষণ"], timings["চলে"])

    def test_empty_text_no_timings(self):
        self.assertEqual(self.m._subtitle_word_timings("", 3.0), [])
        self.assertEqual(self.m._subtitle_word_timings("কথা", 0), [])

    def test_steps_cover_all_scenes_including_cta(self):
        steps = self.m._subtitle_steps(SCENES, DURATIONS)
        expected = sum(len(c.split()) for _l, c in SCENES)
        self.assertEqual(len(steps), expected)
        self.assertEqual({s["scene"] for s in steps}, {0, 1, 2, 3, 4})
        # Absolute times: monotonic, contiguous, end at total duration.
        self.assertAlmostEqual(steps[0]["t0"], 0.0)
        self.assertAlmostEqual(steps[-1]["t1"], sum(DURATIONS))
        for a, b in zip(steps, steps[1:]):
            self.assertAlmostEqual(a["t1"], b["t0"], places=6)
        # Reveal counts climb 1..n inside each scene.
        for scene in range(5):
            shown = [s["shown"] for s in steps if s["scene"] == scene]
            self.assertEqual(shown, list(range(1, len(shown) + 1)))


class SubtitleRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m
        cls.m = m

    def _strip(self, shown, scene=0):
        words = SCENES[scene][1].split()
        layout = self.m._subtitle_line_layout(words, 1080, 1920)
        strip_h = layout["block_h"] + 2 * layout["stroke"]
        return self.m._render_subtitle_strip(layout, shown, 1080, strip_h)

    def test_current_word_gold_earlier_white_unshown_absent(self):
        img = self._strip(3).convert("RGBA")
        px = img.load()
        gold = white = 0
        for y in range(img.height):
            for x in range(0, img.width, 2):
                r, g, b, a = px[x, y]
                if a < 200:
                    continue
                if r > 180 and 100 < g < 210 and b < 100:
                    gold += 1
                elif r > 230 and g > 230 and b > 230:
                    white += 1
        self.assertGreater(gold, 50, "current word not gold")
        self.assertGreater(white, 50, "earlier words not white")
        # Fewer shown words = strictly less ink (unshown words absent).
        def ink(shown):
            im = self._strip(shown).convert("RGBA")
            return sum(1 for v in im.getchannel("A").tobytes() if v > 200)
        self.assertLess(ink(1), ink(3))
        self.assertLess(ink(3), ink(6))

    def test_bangla_conjunct_shaping_renders(self):
        # Conjunct-heavy line must render real ink with correct shaping
        # (Pillow + RAQM), never broken glyphs or an exception.
        from PIL import features
        self.assertTrue(features.check_feature("raqm"),
                        "RAQM shaping required for Bangla subtitles")
        words = "ক্ষত্রিয় স্ত্রী স্কুলে যাচ্ছে".split()
        layout = self.m._subtitle_line_layout(words, 1080, 1920)
        strip_h = layout["block_h"] + 2 * layout["stroke"]
        img = self.m._render_subtitle_strip(
            layout, len(words), 1080, strip_h).convert("RGBA")
        ink = sum(1 for v in img.getchannel("A").tobytes() if v > 200)
        self.assertGreater(ink, 1000)
        # Shaped width differs from naive per-character sum: conjuncts
        # fuse, so the shaped line is narrower than isolated glyphs.
        from PIL import Image, ImageDraw
        draw = ImageDraw.Draw(Image.new("RGBA", (8, 8)))
        font = self.m.load_font(layout["font_size"], True, lang="bn")
        shaped = draw.textlength("ক্ষত্রিয়", font=font)
        naive = sum(draw.textlength(ch, font=font) for ch in "ক্ষত্রিয়")
        self.assertLess(shaped, naive)

    def test_layout_centred_and_bounded(self):
        for _label, caption in SCENES:
            layout = self.m._subtitle_line_layout(
                caption.split(), 1080, 1920)
            self.assertLessEqual(len(layout["lines"]), 3)
            self.assertGreaterEqual(layout["font_size"], 40)
            for row in layout["lines"]:
                for _i, _w, x, _f in row:
                    self.assertGreaterEqual(x, 0)
                    self.assertLess(x, 1080)


class SubtitleToggleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m
        cls.m = m

    def test_default_on_everywhere(self):
        # Missing key (old API clients) means ON, like the BGM toggle.
        parsed = self.m._parse_variation_request({"mode": "auto"})
        self.assertTrue(parsed["subtitles_enabled"])
        self.assertTrue(self.m._resolve_variation(
            {"mode": "auto", "seed": 3})["subtitles_enabled"])
        self.assertTrue(self.m._resolve_variation(
            {"mode": "off"})["subtitles_enabled"])

    def test_explicit_off_respected_both_modes(self):
        parsed = self.m._parse_variation_request(
            {"mode": "auto", "subtitles_enabled": False})
        self.assertFalse(parsed["subtitles_enabled"])
        self.assertFalse(self.m._resolve_variation(
            {"mode": "auto", "seed": 3,
             "subtitles_enabled": False})["subtitles_enabled"])
        self.assertFalse(self.m._resolve_variation(
            {"mode": "off", "subtitles_enabled": "off"}
            )["subtitles_enabled"])
        self.assertTrue(self.m._resolve_variation(
            {"mode": "auto", "seed": 3,
             "subtitles_enabled": "on"})["subtitles_enabled"])

    def test_templates_have_toggle_and_memory(self):
        for name in ("index.html", "admin_batch.html"):
            html = (ROOT / "templates" / name).read_text(encoding="utf-8")
            self.assertIn('id="subtitles-enabled"', html, name)
            self.assertIn('name="subtitles_enabled"', html, name)
            self.assertIn("goince_subtitles", html, name)
        index = (ROOT / "templates" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn("subtitles_enabled:", index)


if __name__ == "__main__":
    unittest.main()
