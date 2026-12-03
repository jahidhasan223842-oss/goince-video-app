"""FRAME_CLEAN_V2 geometry tests: safe zone, separation, contrast, no overlap.

Run from the repo/scratch root:  python -m unittest tests.test_frame_clean -v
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
TITLE = "Mini Bag Sealer & Cutter – 2-in-1 – Goince"
CAPTION = ("একটি ডিভাইসেই প্যাকেট কাটার সুবিধা, আবার প্যাকেটের মুখ "
           "সিল করার সুবিধা! ব্যবহার করা সহজ, সাইজে ছোট।")
CTA = "এখনই অর্ডার করুন"  # placeholder CTA for the end-card layout test only
PRICE = "৳399"
HOST = "goince.com"
LONG_TITLE = "Mini Bag Sealer & Cutter – 2-in-1 – Goince – Portable Sealing Machine"
LONG_CAPTION = ("একটি ডিভাইসেই প্যাকেট কাটার সুবিধা, আবার প্যাকেটের মুখ "
                "সিল করার সুবিধা! ব্যবহার করা সহজ, সাইজে ছোট, সাথে "
                "কাটারও আছে, ব্যাটারি ছাড়াই চলে, ভ্রমণে নেওয়া যায়।")


def _layout(W, H, end_card=False, panel="panel", title=TITLE,
            body=CAPTION, price=PRICE, host=HOST):
    import app as m
    return m._frame_layout_v2(W, H, title, body, price, host,
                              end_card=end_card, panel_style=panel)


class FrameCleanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m
        cls.m = m
        # Print the measured contrast ratios once so the report can quote them.
        lay = _layout(1080, 1920)
        print("\n[FRAME-CONTRAST] " + ", ".join(
            f"{k}={v:.2f}:1" for k, v in lay["contrast"].items()))

    def test_contrast_passes(self):
        # Titles/captions/CTA hold AAA (>= 7:1); brand/COD/pill hold AA (>= 4.5:1).
        for (W, H) in SIZES.values():
            for end_card in (False, True):
                lay = _layout(W, H, end_card=end_card)
                c = lay["contrast"]
                self.assertGreaterEqual(c["title"], 7.0, (W, H, end_card))
                self.assertGreaterEqual(c["body"], 7.0, (W, H, end_card))
                self.assertGreaterEqual(c["brand"], 4.5, (W, H, end_card))
                self.assertGreaterEqual(c["pill"], 4.5, (W, H, end_card))
                self.assertGreaterEqual(c["cta"], 7.0, (W, H, end_card))
                self.assertGreaterEqual(c["cod"], 4.5, (W, H, end_card))

    def test_text_inside_safe_zone_all_sizes(self):
        for name, (W, H) in SIZES.items():
            for end_card in (False, True):
                for panel in ("panel", "card"):
                    lay = _layout(W, H, end_card=end_card, panel=panel)
                    sx1, sy1, sx2, sy2 = lay["safe"]
                    # Card itself inside the safe zone.
                    cx1, cy1, cx2, cy2 = lay["card"]
                    self.assertGreaterEqual(cx1, sx1, (name, end_card, panel))
                    self.assertGreaterEqual(cy1, sy1, (name, end_card, panel))
                    self.assertLessEqual(cx2, sx2, (name, end_card, panel))
                    self.assertLessEqual(cy2, sy2, (name, end_card, panel))
                    # Title block inside the safe zone.
                    self.assertGreaterEqual(lay["title_y"], sy1)
                    self.assertLessEqual(
                        lay["title_y"] + lay["title_h"], sy2)
                    # Body block inside the safe zone.
                    self.assertGreaterEqual(lay["body_y"], sy1)
                    self.assertLessEqual(
                        lay["body_y"] + lay["body_h"], sy2)
                    # Price pill inside the safe zone.
                    if lay["pill"]:
                        px1, py1, px2, py2 = lay["pill"]
                        self.assertGreaterEqual(px1, sx1)
                        self.assertGreaterEqual(py1, sy1)
                        self.assertLessEqual(px2, sx2)
                        self.assertLessEqual(py2, sy2)
                    # Brand line inside the safe zone.
                    if lay["brand_y"] is not None:
                        self.assertGreaterEqual(lay["brand_y"], sy1)
                        self.assertLessEqual(lay["brand_y"], sy2)

    def test_photo_and_card_separated_by_real_gap(self):
        for (W, H) in SIZES.values():
            for panel in ("panel", "card"):
                lay = _layout(W, H, panel=panel)
                px1, py1, px2, py2 = lay["photo"]
                cx1, cy1, cx2, cy2 = lay["card"]
                self.assertGreaterEqual(cy1 - py2, 10, (W, H, panel))
                self.assertEqual(cy1 - py2, lay["gap_cards"])
                # Photo card starts at the safe top, card ends at safe bottom.
                sx1, sy1, sx2, sy2 = lay["safe"]
                self.assertEqual(py1, sy1)
                self.assertEqual(cy2, sy2)
                # Photo has a usable height on every size.
                self.assertGreaterEqual(py2 - py1, round(0.20 * H))

    def test_no_text_overlaps_photo_or_pill(self):
        for (W, H) in SIZES.values():
            lay = _layout(W, H)
            _, py1, _, py2 = lay["photo"]
            # Title starts below the photo rect (plus the gap).
            self.assertGreaterEqual(lay["title_y"], py2 + lay["gap_cards"])
            # Body starts below the title block; pill starts below the body.
            self.assertGreaterEqual(lay["body_y"],
                                    lay["title_y"] + lay["title_h"])
            if lay["pill"]:
                px1, py1, px2, py2 = lay["pill"]
                self.assertGreaterEqual(
                    py1, lay["body_y"] + lay["body_h"])

    def test_caption_is_one_line(self):
        # The one-line cut happens inside _ad_text at draw time, so check
        # the measured block height: exactly one line height + the gap.
        # (The AFTER renders visually confirm the single line + "…".)
        for (W, H) in SIZES.values():
            lay = _layout(W, H)
            self.assertEqual(lay["body_lines"], 1, (W, H))
            f = lay["body_font"]
            ascent, descent = f.getmetrics()
            line_h = max(ascent + descent, int(f.size * 1.45))
            self.assertEqual(lay["body_h"], line_h + 8, (W, H))

    def test_autofit_never_below_85_percent(self):
        for (W, H) in SIZES.values():
            lay = _layout(W, H, title=LONG_TITLE, body=LONG_CAPTION)
            self.assertGreaterEqual(lay["scale"], 0.85, (W, H))
            # Even the long title still fits: card inside the safe zone.
            sx1, sy1, sx2, sy2 = lay["safe"]
            cx1, cy1, cx2, cy2 = lay["card"]
            self.assertGreaterEqual(cy1, sy1)
            self.assertLessEqual(cy2, sy2)

    def test_all_palettes_keep_separation_and_contrast(self):
        import app as m
        for _name, top, _bottom, accent in m.VARIATION_PALETTES:
            for (W, H) in SIZES.values():
                lay = m._frame_layout_v2(
                    W, H, TITLE, CAPTION, PRICE, HOST,
                    palette=top, accent=accent)
                # Canvas tint stays near-white (brightness >= 230).
                self.assertTrue(all(c >= 230 for c in lay["tint"]),
                                (_name, lay["tint"]))
                self.assertGreaterEqual(lay["contrast"]["title"], 7.0)
                self.assertGreaterEqual(lay["contrast"]["body"], 7.0)
                px1, py1, px2, py2 = lay["photo"]
                cx1, cy1, cx2, cy2 = lay["card"]
                self.assertGreaterEqual(cy1 - py2, 10)

    def test_render_writes_all_sizes_and_end_card(self):
        import tempfile
        from PIL import Image, ImageDraw, ImageFont
        photo = Path(tempfile.gettempdir()) / "frame_clean_test_photo.png"
        img = Image.new("RGB", (1000, 800), (255, 255, 255))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((90, 260, 560, 470), radius=60,
                            fill=(225, 228, 232))
        img.save(photo)
        p = {"title": TITLE, "price": PRICE,
             "url": "https://goince.com/product/mini-bag-sealer"}
        scenes = [("HOOK", CAPTION), ("PRODUCT", CAPTION),
                  ("DETAILS", CAPTION), ("PRICE", CAPTION), ("CTA", CTA)]
        with tempfile.TemporaryDirectory() as tmp:
            for name, (W, H) in SIZES.items():
                fp = Path(tmp) / f"{name}.png"
                self.m._render_ad_scene(
                    p, scenes, 0, photo, str(fp), canvas=(W, H),
                    palette_offset=0, panel_style="panel",
                    background="blur", end_card=False)
                self.assertTrue(fp.is_file())
                with Image.open(fp) as im:
                    self.assertEqual(im.size, (W, H))
            fp = Path(tmp) / "endcard.png"
            self.m._render_ad_scene(
                p, scenes, 4, photo, str(fp), canvas=(1080, 1920),
                palette_offset=0, panel_style="panel",
                background="blur", end_card=True)
            self.assertTrue(fp.is_file())
            with Image.open(fp) as im:
                self.assertEqual(im.size, (1080, 1920))


if __name__ == "__main__":
    unittest.main()
