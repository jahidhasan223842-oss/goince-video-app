"""FB_REELS_FORMAT_V1 geometry tests: full-screen fill, NO title text.

NO_TITLE_TEXT_V1: donal marked the writings on a photo scene too
("mark kora box er vitore ekhono lekha gulo dekha jacce. ei lekha
gulo remove kore dite boleci") — NO title, NO price, NO COD, NO
goince.com text on any scene, photo scenes and end card, all sizes.
The frame is full-width photo + blurred/dark fill + gold G logo on
the photo's top-left + word-by-word subtitles. Nothing else drawn.
The subtitle strip is anchored explicitly: block bottom y1372 on
1080x1920, just above the photo's bottom edge.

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
# Product data still flows through make_video (script/voice/subtitles);
# none of it may be drawn into the frame anymore.
TITLE = "৪-ইন-১ রিচার্জেবল হ্যান্ডহেল্ড ফুড চপার"
CAPTION = "টেস্ট ভিডিও — নতুন ফরম্যাট"
CTA = "এখনই অর্ডার করুন — ক্যাশ অন ডেলিভারি"
PRICE = "৳৯৯৯"


def _layout(W, H, end_card=False, fill_variant="blur"):
    import app as m
    return m._frame_layout_reel(W, H, end_card=end_card,
                                fill_variant=fill_variant)


class FrameReelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m
        cls.m = m

    def test_fill_variants_and_no_black_letterbox_geometry(self):
        for variant in ("blur", "dark"):
            lay = _layout(1080, 1920, fill_variant=variant)
            self.assertEqual(lay["fill_variant"], variant)
            self.assertNotEqual(lay["canvas"], (0, 0, 0))
        # Unknown values fall back to the professional blurred fill.
        self.assertEqual(_layout(1080, 1920, fill_variant="x")["fill_variant"],
                         "blur")

    def test_layout_has_no_title_text_geometry(self):
        # NO_TITLE_TEXT_V1: no label/title/price/brand/COD layout keys
        # survive at any size, on photo scenes or the end card.
        dead_keys = ("label", "label_content_w", "label_max_w",
                     "label_bg", "label_radius", "label_pad_x",
                     "label_pad_y", "panel", "band", "text_x", "text_w",
                     "title", "title_y", "title_h", "title_font",
                     "title_lines", "body", "body_y", "body_h",
                     "body_font", "body_lines", "body_drawn",
                     "price", "price_y", "price_h", "price_font",
                     "price_color", "cod_y", "cod_h", "cod_font",
                     "brand_y", "brand_h", "brand_font", "host",
                     "contrast", "text_outline", "scale", "band_h",
                     "stack_h")
        for name, (W, H) in SIZES.items():
            for end_card in (False, True):
                lay = _layout(W, H, end_card=end_card)
                for key in dead_keys:
                    self.assertNotIn(key, lay, (name, end_card, key))

    def test_photo_full_width_geometry_all_sizes(self):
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
            self.assertAlmostEqual(py1 / H, expected[name][0],
                                   places=2, msg=name)
            self.assertAlmostEqual((py2 - py1) / H, expected[name][1],
                                   places=2, msg=name)
        self.assertEqual(_layout(1080, 1920)["photo"], (0, 300, 1080, 1380))

    def test_subtitle_anchor_explicit_block_bottom(self):
        # The strip's bottom edge sits just above the photo's bottom
        # edge over its lower area — y1372 on 1080x1920, unchanged
        # from when it sat above the old title text.
        lay = _layout(1080, 1920)
        self.assertEqual(lay["subtitle_block_bottom"], 1372)
        self.assertEqual(lay["photo"][3] - lay["subtitle_block_bottom"], 8)
        for name, (W, H) in SIZES.items():
            for end_card in (False, True):
                lay = _layout(W, H, end_card=end_card)
                bottom = lay["subtitle_block_bottom"]
                self.assertLess(bottom, lay["photo"][3], (name, end_card))
                self.assertGreater(bottom, lay["photo"][1], (name, end_card))
                self.assertLessEqual(lay["photo"][3] - bottom,
                                     max(5, round(H / 240)) + 1,
                                     (name, end_card))

    def test_end_card_geometry_same_as_photo_scene(self):
        # With no text anywhere, the end card is framed exactly like a
        # photo scene at every size and fill variant.
        for name, (W, H) in SIZES.items():
            for variant in ("blur", "dark"):
                photo = _layout(W, H, end_card=False, fill_variant=variant)
                end = _layout(W, H, end_card=True, fill_variant=variant)
                self.assertEqual(photo["photo"], end["photo"], (name, variant))
                self.assertEqual(photo["subtitle_block_bottom"],
                                 end["subtitle_block_bottom"], (name, variant))

    def test_safe_zone_overlap_reported_honestly(self):
        # The subtitle block bottom (y1372) is below the y1248 safe
        # line on 9:16; the layout reports that, and nothing else —
        # there is no title/price/brand left to violate it.
        lay = _layout(1080, 1920)
        self.assertEqual(lay["safe"][3], 1248)
        self.assertEqual(lay["safe_violation"], ["subtitle"])
        self.assertEqual(lay["subtitle_block_bottom"] - 1248, 124)

    def _render(self, tmp, name, W, H, idx, end_card):
        from PIL import Image, ImageDraw
        photo = Path(tmp) / "frame_reel_test_photo.png"
        if not photo.is_file():
            img = Image.new("RGB", (1000, 1000), (255, 255, 255))
            d = ImageDraw.Draw(img)
            d.rounded_rectangle((300, 250, 700, 650), radius=60,
                                fill=(120, 180, 90))
            d.ellipse((400, 350, 600, 550), fill=(240, 140, 40))
            img.save(photo)
        p = {"title": TITLE, "price": PRICE,
             "url": "https://goince.com/product/food-chopper"}
        scenes = [("HOOK", CAPTION), ("PRODUCT", CAPTION),
                  ("DETAILS", CAPTION), ("PRICE", CAPTION), ("CTA", CTA)]
        fp = Path(tmp) / f"{name}.png"
        self.m._render_ad_scene(p, scenes, idx, photo, str(fp),
                                canvas=(W, H), end_card=end_card)
        return fp

    def test_render_full_screen_fill(self):
        # Real renders: blurred/dark fill reaches every edge (no pure
        # black letterbox rows), photo zone centre is the photo.
        import tempfile
        from PIL import Image
        with tempfile.TemporaryDirectory() as tmp:
            for name, (W, H) in SIZES.items():
                fp = self._render(tmp, name, W, H, 0, False)
                self.assertTrue(fp.is_file())
                with Image.open(fp) as im:
                    self.assertEqual(im.size, (W, H))
                    px = im.convert("RGB")
                    for cy in (2, H // 4, H // 2, (3 * H) // 4, H - 3):
                        row = [px.getpixel((x, cy)) for x in range(0, W, 17)]
                        self.assertFalse(
                            all(all(v <= 8 for v in q) for q in row),
                            (name, cy))
                    lay = _layout(W, H)
                    _, py1, _, py2 = lay["photo"]
                    mid = px.getpixel((W // 2, (py1 + py2) // 2))
                    self.assertGreater(sum(mid), 200, (name, mid))
            # End card renders at exact size, fill reaches the corner.
            fp = self._render(tmp, "endcard", 1080, 1920, 4, True)
            with Image.open(fp) as im:
                self.assertEqual(im.size, (1080, 1920))
                self.assertFalse(
                    all(v <= 8 for v in im.convert("RGB").getpixel((5, 5))))
            # Base/overlay split is kept; overlay transparent over the
            # photo centre.
            self.assertTrue((Path(tmp) / "9:16_base.png").is_file())
            ov_fp = Path(tmp) / "9:16_overlay.png"
            self.assertTrue(ov_fp.is_file())
            with Image.open(ov_fp) as ov:
                lay = _layout(1080, 1920)
                _, py1, _, py2 = lay["photo"]
                self.assertEqual(ov.convert("RGBA").getpixel(
                    (540, (py1 + py2) // 2))[3], 0)

    def test_no_text_ink_below_photo_any_scene_any_size(self):
        # NO_TITLE_TEXT_V1: the overlay below the photo is fully
        # transparent on photo scenes AND the end card, every size —
        # no title/price/COD/brand ink anywhere below the photo.
        import tempfile
        from PIL import Image
        with tempfile.TemporaryDirectory() as tmp:
            for name, (W, H) in SIZES.items():
                py2 = _layout(W, H)["photo"][3]
                for idx, end_card in ((0, False), (4, True)):
                    tag = f"{name}_{'end' if end_card else 'photo'}"
                    self._render(tmp, tag, W, H, idx, end_card)
                    with Image.open(Path(tmp) / f"{tag}_overlay.png") as ov:
                        alpha = ov.convert("RGBA").getchannel("A").crop(
                            (0, py2, W, H))
                        self.assertFalse(
                            any(a > 0 for a in alpha.tobytes()),
                            (name, end_card, "text ink below photo"))

    def test_overlay_ink_is_logo_only(self):
        # The only overlay ink in the whole frame is the gold G logo
        # on the photo's top-left corner.
        import tempfile
        from PIL import Image
        with tempfile.TemporaryDirectory() as tmp:
            for name, (W, H) in SIZES.items():
                self._render(tmp, f"{name}_logo", W, H, 0, False)
                with Image.open(
                        Path(tmp) / f"{name}_logo_overlay.png") as ov:
                    alpha = ov.convert("RGBA").getchannel("A")
                    bbox = alpha.getbbox()
                    self.assertIsNotNone(bbox, (name, "logo missing"))
                    # Logo sits in the photo's top-left corner area:
                    # a small mark in the left half, near the photo top,
                    # and nothing else is drawn anywhere in the overlay.
                    self.assertLess(bbox[2], W // 2, name)
                    self.assertLess(bbox[2] - bbox[0],
                                    round(0.16 * min(W, H)), name)
                    self.assertLess(bbox[3] - bbox[1],
                                    round(0.16 * min(W, H)), name)
                    self.assertLess(bbox[1],
                                    _layout(W, H)["photo"][1]
                                    + round(0.08 * H), name)
                    self.assertLess(bbox[3], _layout(W, H)["photo"][3], name)

    def test_full_screen_look_all_sizes(self):
        for (W, H) in SIZES.values():
            for variant in ("blur", "dark"):
                lay = _layout(W, H, fill_variant=variant)
                self.assertEqual(lay["fill_variant"], variant, (W, H))
                self.assertGreater(lay["subtitle_block_bottom"], 0, (W, H))
                self.assertLessEqual(lay["photo"][3], H, (W, H, variant))


if __name__ == "__main__":
    unittest.main()
