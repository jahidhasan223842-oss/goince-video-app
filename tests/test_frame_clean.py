"""FB_REELS_FORMAT_V1 geometry tests: full-screen fill, panel below photo.

Run from repo/scratch root: python -m unittest tests.test_frame_clean -v
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SIZES = {
    "9:16": (1080, 1920),
    "1:1": (1080, 1080),
    "4:5": (864, 1080),
    "16:9": (1280, 720),
}
# Same test captions as the sample renders (chopper, Tk 999).
TITLE = "৪-ইন-১ রিচার্জেবল হ্যান্ডহেল্ড ফুড চপার"
CAPTION = "টেস্ট ভিডিও — নতুন ফরম্যাট"
CTA = "এখনই অর্ডার করুন — ক্যাশ অন ডেলিভারি"
PRICE = "৳৯৯৯"
HOST = "goince.com"
LONG_TITLE = ("৪-ইন-১ রিচার্জেবল হ্যান্ডহেল্ড ফুড চপার — পোর্টেবল সিলিং মেশিন "
              "— বাটন সুইচ — ব্যবহার করা সহজ")
LONG_CAPTION = ("একটি ডিভাইসেই প্যাকেট কাটার সুবিধা, আবার প্যাকেটের মুখ "
                "সিল করার সুবিধা! ব্যবহার করা সহজ, সাইজে ছোট, সাথে "
                "কাটারও আছে, ব্যাটারি ছাড়াই চলে, ভ্রমণে নেওয়া যায়।")
REEL_GOLD = (232, 162, 11)   # measured from the reel's "Tk 999"
PANEL_BG = (7, 9, 13)


def _layout(W, H, end_card=False, title=TITLE,
            body=CAPTION, price=PRICE, host=HOST, fill_variant="blur"):
    import app as m
    return m._frame_layout_reel(W, H, title, body, price, host,
                                end_card=end_card,
                                fill_variant=fill_variant)


class FrameReelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m
        cls.m = m
        # Print the measured contrast ratios once so the report can quote them.
        lay = _layout(1080, 1920)
        print("\n[FRAME-CONTRAST] " + ", ".join(
            f"{k}={v:.2f}:1" for k, v in lay["contrast"].items()))

    def test_fill_variants_and_no_black_letterbox_geometry(self):
        for variant in ("blur", "dark"):
            lay = _layout(1080, 1920, fill_variant=variant)
            self.assertEqual(lay["fill_variant"], variant)
            self.assertNotEqual(lay["canvas"], (0, 0, 0))
            self.assertEqual(lay["panel_bg"], PANEL_BG)
        # Unknown values fall back to the professional blurred fill.
        self.assertEqual(_layout(1080, 1920, fill_variant="x")["fill_variant"],
                         "blur")

    def test_photo_full_width_and_panel_below_photo(self):
        # TITLE_BELOW_PHOTO_V1: donal's markup — panel below the photo.
        expected = {
            "9:16": (0.156, 0.563),
            "4:5": (0.037, 0.611),
            "1:1": (0.000, 0.704),
            "16:9": (0.000, 0.653),
        }
        for name, (W, H) in SIZES.items():
            lay = _layout(W, H)
            px1, py1, px2, py2 = lay["photo"]
            self.assertEqual((px1, px2), (0, W), name)
            self.assertAlmostEqual(py1 / H, expected[name][0], places=2, msg=name)
            self.assertAlmostEqual((py2 - py1) / H, expected[name][1],
                                   places=2, msg=name)
            panel = lay["panel"]
            # Panel sits below the photo, inside the frame.
            self.assertGreater(panel[1], py2, name)
            self.assertLessEqual(panel[3], H, name)
            self.assertGreaterEqual(panel[0], 0, name)
            self.assertLess(panel[2], W, name)
        # 9:16 panel clears Facebook's right action column and starts
        # immediately below the photo zone (y1380 + 12 gap).
        lay = _layout(1080, 1920)
        self.assertLessEqual(lay["panel"][2], round(0.83 * 1080))
        self.assertEqual(lay["photo"], (0, 300, 1080, 1380))
        self.assertEqual(lay["panel"][1], 1392)
        self.assertEqual(lay["panel"][3], 1668)

    def test_title_fits_whole_no_midword_cut(self):
        # The reel's defect was a title cut mid-word ("...Electric Fo").
        # Here the title wraps to max 2 lines and fits whole: the height
        # of the unlimited wrap must equal the layout's measured height.
        from PIL import Image, ImageDraw
        for name, (W, H) in SIZES.items():
            lay = _layout(W, H)
            self.assertEqual(lay["title"], TITLE, name)
            scratch = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            sd = ImageDraw.Draw(scratch)
            end = self.m._ad_text(
                sd, TITLE, lay["text_x"], 0, lay["title_font"],
                (255, 255, 255), lay["text_w"], max_lines=99, gap=6,
                align="center")
            self.assertEqual(end - 6, lay["title_h"], (name, "title cut"))
            self.assertLessEqual(lay["title_lines"], 2, name)

    def test_long_title_cut_only_at_word_boundary(self):
        # Even a very long title is never cut mid-word: the layout keeps
        # the words intact (the draw-time cut is _ad_text's whole-word
        # ellipsis), the scale never drops below the 0.85 floor, and the
        # band still holds the stack.
        for name, (W, H) in SIZES.items():
            lay = _layout(W, H, title=LONG_TITLE, body=LONG_CAPTION)
            self.assertGreaterEqual(lay["scale"], 0.85, name)
            self.assertEqual(lay["title"], LONG_TITLE, name)
            self.assertLessEqual(lay["title_lines"], 2, name)
            self.assertLessEqual(lay["stack_h"], lay["band_h"], name)

    def test_text_stack_inside_panel_below_photo(self):
        for name, (W, H) in SIZES.items():
            for end_card in (False, True):
                lay = _layout(W, H, end_card=end_card)
                panel = lay["panel"]
                first_y = lay["title_y"] if not end_card else lay["body_y"]
                self.assertGreaterEqual(first_y, panel[1], (name, end_card))
                self.assertGreaterEqual(lay["price_y"],
                                        first_y + (lay["title_h"] if not end_card
                                                   else lay["body_h"]),
                                        (name, end_card))
                self.assertGreaterEqual(lay["brand_y"] - lay["brand_h"],
                                        lay["price_y"] + lay["price_h"],
                                        (name, end_card))
                self.assertLessEqual(lay["brand_y"], panel[3],
                                     (name, end_card))
                self.assertGreater(panel[1], lay["photo"][3],
                                   (name, end_card))
                self.assertLessEqual(panel[3], H, (name, end_card))

    def test_price_is_gold_text_not_pill(self):
        # The reel's price is plain gold text ("Tk 999") — no pill, no
        # badge, never floating over the photo.
        for (W, H) in SIZES.values():
            lay = _layout(W, H)
            self.assertNotIn("pill", lay)
            self.assertEqual(lay["price_color"], REEL_GOLD, (W, H))
            self.assertEqual(lay["price"], PRICE, (W, H))
            # Price sits inside the below-photo panel, above the brand.
            self.assertGreaterEqual(lay["price_y"], lay["panel"][1])
            self.assertLessEqual(lay["price_y"] + lay["price_h"],
                                 lay["panel"][3])
            self.assertLessEqual(lay["price_y"] + lay["price_h"],
                                 lay["brand_y"])

    def test_contrast_all_elements_aaa(self):
        # White title/CTA, gold price, muted-gold brand, grey COD — all on
        # the near-black overlay panel. Everything holds AAA (>= 7:1) on every size, both
        # scenes.
        for (W, H) in SIZES.values():
            for end_card in (False, True):
                lay = _layout(W, H, end_card=end_card)
                c = lay["contrast"]
                self.assertGreaterEqual(c["title"], 7.0, (W, H))
                self.assertGreaterEqual(c["price"], 7.0, (W, H))
                self.assertGreaterEqual(c["brand"], 7.0, (W, H))
                self.assertGreaterEqual(c["cta"], 7.0, (W, H))
                self.assertGreaterEqual(c["cod"], 7.0, (W, H))

    def test_safe_zone_overlap_reported_honestly(self):
        # TITLE_BELOW_PHOTO_V1 is donal's explicit choice: on 9:16 the
        # panel below the photo falls entirely below the y1248 safe
        # line. The layout must report that, with exact coordinates.
        lay = _layout(1080, 1920)
        self.assertEqual(lay["safe"][3], 1248)
        self.assertEqual(lay["panel"][1], 1392)
        self.assertEqual(lay["panel"][3], 1668)
        # Whole 276px panel is below the safe line; bottom is 420px past it.
        self.assertEqual(lay["panel"][3] - lay["panel"][1], 276)
        self.assertEqual(lay["panel"][3] - 1248, 420)
        self.assertEqual(set(lay["safe_violation"]),
                         {"title", "price", "brand"})
        lay_ec = _layout(1080, 1920, end_card=True, body=CTA)
        self.assertEqual(lay_ec["panel"][1], 1392)
        self.assertEqual(lay_ec["panel"][3], 1835)
        self.assertEqual(lay_ec["panel"][3] - 1248, 587)
        self.assertEqual(set(lay_ec["safe_violation"]),
                         {"cta", "price", "cod", "brand"})
        for name, (W, H) in SIZES.items():
            for end_card in (False, True):
                lay = _layout(W, H, end_card=end_card)
                self.assertGreater(lay["panel"][1], lay["photo"][3],
                                   (name, end_card))
                self.assertLessEqual(lay["panel"][3], H, (name, end_card))
                self.assertGreaterEqual(lay["text_x"], lay["panel"][0])
                self.assertLessEqual(lay["text_x"] + lay["text_w"],
                                     lay["panel"][2])

    def test_no_body_caption_on_photo_scenes(self):
        # The reel shows only title + price on screen; the scene caption
        # lives in the narration. On the end card the body IS the CTA.
        for (W, H) in SIZES.values():
            lay = _layout(W, H)
            self.assertFalse(lay["body_drawn"], (W, H))
            self.assertEqual(lay["body_h"], 0, (W, H))
            lay_ec = _layout(W, H, end_card=True)
            self.assertTrue(lay_ec["body_drawn"], (W, H))
            self.assertGreater(lay_ec["body_h"], 0, (W, H))

    def test_end_card_layout(self):
        # End card: big CTA line, gold price, COD line, brand — same band.
        for (W, H) in SIZES.values():
            lay = _layout(W, H, end_card=True, body=CTA)
            self.assertEqual(lay["body"], CTA, (W, H))
            self.assertIsNotNone(lay["body_y"], (W, H))
            self.assertIsNotNone(lay["cod_y"], (W, H))
            self.assertEqual(lay["price"], PRICE, (W, H))
            # CTA type is bigger than the photo-scene title type.
            self.assertGreaterEqual(lay["body_font"].size,
                                    lay["title_font"].size, (W, H))
            # Order in the band: CTA -> price -> COD -> brand.
            self.assertLess(lay["body_y"], lay["price_y"], (W, H))
            self.assertLess(lay["price_y"], lay["cod_y"], (W, H))
            self.assertLess(lay["cod_y"], lay["brand_y"], (W, H))

    def test_autofit_never_below_85_percent(self):
        for (W, H) in SIZES.values():
            for end_card in (False, True):
                lay = _layout(W, H, end_card=end_card,
                              title=LONG_TITLE, body=LONG_CAPTION)
                self.assertGreaterEqual(lay["scale"], 0.85, (W, H, end_card))
                self.assertLessEqual(lay["stack_h"], lay["band_h"],
                                     (W, H, end_card))

    def test_render_full_screen_fill(self):
        # Real renders: blurred/dark fill reaches every edge (no pure
        # black letterbox rows), below-photo panel carries title + price.
        import tempfile
        from PIL import Image, ImageDraw
        photo = Path(tempfile.gettempdir()) / "frame_reel_test_photo.png"
        img = Image.new("RGB", (1000, 1000), (255, 255, 255))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((300, 250, 700, 650), radius=60, fill=(120, 180, 90))
        d.ellipse((400, 350, 600, 550), fill=(240, 140, 40))
        img.save(photo)
        p = {"title": TITLE, "price": PRICE,
             "url": "https://goince.com/product/food-chopper"}
        scenes = [("HOOK", CAPTION), ("PRODUCT", CAPTION),
                  ("DETAILS", CAPTION), ("PRICE", CAPTION), ("CTA", CTA)]
        with tempfile.TemporaryDirectory() as tmp:
            for name, (W, H) in SIZES.items():
                fp = Path(tmp) / f"{name}.png"
                self.m._render_ad_scene(
                    p, scenes, 0, photo, str(fp), canvas=(W, H),
                    end_card=False)
                self.assertTrue(fp.is_file())
                with Image.open(fp) as im:
                    self.assertEqual(im.size, (W, H))
                    px = im.convert("RGB")
                    # No sampled row is a pure-black letterbox bar.
                    for cy in (2, H // 4, H // 2, (3 * H) // 4, H - 3):
                        row = [px.getpixel((x, cy)) for x in range(0, W, 17)]
                        self.assertFalse(
                            all(all(v <= 8 for v in q) for q in row),
                            (name, cy))
                    # Photo zone centre is the photo (bright, green shape),
                    # not black and not a white card edge.
                    lay = _layout(W, H)
                    _, py1, _, py2 = lay["photo"]
                    mid = px.getpixel((W // 2, (py1 + py2) // 2))
                    self.assertGreater(sum(mid), 200, (name, mid))
                    # Panel interior is dark; title rows carry white text.
                    panel = lay["panel"]
                    self.assertTrue(all(v <= 40 for v in px.getpixel(
                        (panel[0] + 24, panel[1] + 24))), (name, "panel"))
                    title_rows = range(lay["title_y"],
                                       lay["title_y"] + lay["title_h"])
                    bright = any(
                        sum(px.getpixel((x, y))) > 400
                        for y in title_rows
                        for x in range(lay["text_x"],
                                       lay["text_x"] + lay["text_w"], 7))
                    self.assertTrue(bright, (name, "no title text drawn"))
                    # Price rows carry gold pixels (R high, G mid, B low).
                    gold = any(
                        (lambda q: q[0] > 180 and 100 < q[1] < 210 and q[2] < 100)(px.getpixel((x, y)))
                        for y in range(lay["price_y"],
                                       lay["price_y"] + lay["price_h"])
                        for x in range(lay["text_x"],
                                       lay["text_x"] + lay["text_w"], 5))
                    self.assertTrue(gold, (name, "no gold price drawn"))
            # End card renders at exact size with the CTA text.
            fp = Path(tmp) / "endcard.png"
            self.m._render_ad_scene(
                p, scenes, 4, photo, str(fp), canvas=(1080, 1920),
                end_card=True)
            self.assertTrue(fp.is_file())
            with Image.open(fp) as im:
                self.assertEqual(im.size, (1080, 1920))
                px = im.convert("RGB")
                self.assertFalse(all(v <= 8 for v in px.getpixel((5, 5))))
            # Base/overlay split is kept: overlay is transparent over the
            # photo centre (text lives in the below-photo panel only).
            base_fp = Path(tmp) / "9:16_base.png"
            ov_fp = Path(tmp) / "9:16_overlay.png"
            self.assertTrue(base_fp.is_file())
            self.assertTrue(ov_fp.is_file())
            with Image.open(ov_fp) as ov:
                lay = _layout(1080, 1920)
                _, py1, _, py2 = lay["photo"]
                self.assertEqual(ov.convert("RGBA").getpixel(
                    (540, (py1 + py2) // 2))[3], 0)

    def test_full_screen_look_all_sizes(self):
        for (W, H) in SIZES.values():
            for variant in ("blur", "dark"):
                lay = _layout(W, H, fill_variant=variant)
                self.assertEqual(lay["fill_variant"], variant, (W, H))
                self.assertEqual(lay["price_color"], REEL_GOLD, (W, H))
                self.assertGreaterEqual(lay["contrast"]["price"], 7.0, (W, H))
                self.assertGreater(lay["panel"][1], lay["photo"][3],
                                   (W, H, variant))
                self.assertLessEqual(lay["panel"][3], H, (W, H, variant))

if __name__ == "__main__":
    unittest.main()
