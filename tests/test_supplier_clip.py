"""SUPPLIER_CLIP_V1 tests: supplier demo clip in the ad video."""
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

LABELS = ["HOOK", "PRODUCT", "DETAILS", "PRICE", "CTA"]
SCENES = [(label, "কথা") for label in LABELS]


def _make_clip(path, seconds=2.0, size="320x240", audio=True):
    args = ["ffmpeg", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i",
            f"testsrc2=size={size}:rate=10:duration={seconds}"]
    if audio:
        args += ["-f", "lavfi", "-i",
                 f"sine=frequency=440:duration={seconds}",
                 "-shortest", "-c:a", "aac"]
    args += ["-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)]
    subprocess.run(args, check=True)
    return path


class _Upload:
    """Minimal stand-in for a Werkzeug FileStorage."""

    def __init__(self, filename, data):
        self.filename = filename
        self.stream = io.BytesIO(data)


class SupplierClipValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m
        cls.m = m

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clip_dir = Path(self.tmp.name) / "supplier_clips"
        self._orig_dir = self.m._supplier_clip_dir
        self.m._supplier_clip_dir = lambda: self.clip_dir
        self.addCleanup(
            lambda: setattr(self.m, "_supplier_clip_dir", self._orig_dir))

    def test_good_clip_accepted_and_stored(self):
        src = _make_clip(Path(self.tmp.name) / "demo.mp4", seconds=2)
        info, error = self.m._supplier_clip_save_upload(
            _Upload("supplier demo.mp4", src.read_bytes()))
        self.assertIsNone(error)
        self.assertEqual(info["name"], "supplier_demo.mp4")
        self.assertAlmostEqual(info["duration"], 2.0, delta=0.3)
        self.assertEqual((info["width"], info["height"]), (320, 240))
        self.assertTrue(Path(info["path"]).is_file())
        self.assertEqual(self.m._supplier_clip_path(info["id"]),
                         Path(info["path"]))

    def test_bad_extension_refused(self):
        info, error = self.m._supplier_clip_save_upload(
            _Upload("notes.txt", b"hello"))
        self.assertIsNone(info)
        self.assertIn("MP4", error)

    def test_renamed_non_video_refused_and_deleted(self):
        info, error = self.m._supplier_clip_save_upload(
            _Upload("fake.mp4", b"this is not a video at all"))
        self.assertIsNone(info)
        self.assertIn("আসল ভিডিও নয়", error)
        leftovers = list(self.clip_dir.iterdir()) if self.clip_dir.exists() else []
        self.assertEqual(leftovers, [])

    def test_oversize_refused(self):
        orig = self.m.SUPPLIER_CLIP_MAX_BYTES
        self.m.SUPPLIER_CLIP_MAX_BYTES = 1024
        self.addCleanup(
            lambda: setattr(self.m, "SUPPLIER_CLIP_MAX_BYTES", orig))
        info, error = self.m._supplier_clip_save_upload(
            _Upload("big.mp4", b"x" * 4096))
        self.assertIsNone(info)
        self.assertIn("২০০ MB", error)

    def test_no_file_refused(self):
        info, error = self.m._supplier_clip_save_upload(None)
        self.assertIsNone(info)
        self.assertTrue(error)

    def test_clip_id_cannot_escape_dir(self):
        self.assertIsNone(self.m._supplier_clip_path("../../etc/passwd"))
        self.assertIsNone(self.m._supplier_clip_path("not-hex"))

    def test_remove_deletes_stored_clip(self):
        src = _make_clip(Path(self.tmp.name) / "demo.mp4", seconds=1)
        info, error = self.m._supplier_clip_save_upload(
            _Upload("demo.mp4", src.read_bytes()))
        self.assertIsNone(error)
        self.assertTrue(self.m._supplier_clip_delete(info["id"]))
        self.assertIsNone(self.m._supplier_clip_path(info["id"]))


class SupplierClipPlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m
        cls.m = m

    def _gallery(self):
        photos = [f"P{i}" for i in range(10)]
        plan = self.m._gallery_visual_plan(
            photos, [3.0] * 5, photo_interval=1.5, seed=3)
        visual_plan = [("original", image) for image, _s, _d in plan]
        scene_of = [s for _i, s, _d in plan]
        durations = [d for _i, _s, d in plan]
        return visual_plan, scene_of, durations

    def test_default_placement_is_details(self):
        self.assertEqual(self.m._supplier_clip_placement(None), "details")
        self.assertEqual(self.m._supplier_clip_placement("bogus"), "details")
        self.assertEqual(self.m._supplier_clip_placement("ROTATE"), "rotate")

    def test_clip_replaces_whole_details_scene(self):
        visual_plan, scene_of, durations = self._gallery()
        plan, scenes_of, durs = self.m._supplier_clip_insert_plan(
            visual_plan, scene_of, durations, SCENES, "/tmp/clip.mp4",
            "details", photo_interval=1.5, seed=3)
        clips = [(i, s, d) for i, ((kind, _a), s, d)
                 in enumerate(zip(plan, scenes_of, durs)) if kind == "clip"]
        self.assertEqual(len(clips), 1)
        _i, scene, duration = clips[0]
        self.assertEqual(scene, 2)               # DETAILS
        self.assertAlmostEqual(duration, 3.0)    # whole scene
        self.assertAlmostEqual(sum(durs), 15.0)  # narration-locked
        # No photo visual remains in the DETAILS scene.
        self.assertEqual(
            [k for (k, _a), s in zip(plan, scenes_of) if s == 2], ["clip"])

    def test_clip_in_cta_scene(self):
        visual_plan, scene_of, durations = self._gallery()
        plan, scenes_of, durs = self.m._supplier_clip_insert_plan(
            visual_plan, scene_of, durations, SCENES, "/tmp/clip.mp4",
            "cta", photo_interval=1.5, seed=3)
        self.assertEqual(plan[-1][0], "clip")
        self.assertEqual(scenes_of[-1], 4)
        self.assertAlmostEqual(durs[-1], 3.0)
        self.assertAlmostEqual(sum(durs), 15.0)

    def test_rotate_inserts_one_interval_slot(self):
        visual_plan, scene_of, durations = self._gallery()
        plan, scenes_of, durs = self.m._supplier_clip_insert_plan(
            visual_plan, scene_of, durations, SCENES, "/tmp/clip.mp4",
            "rotate", photo_interval=1.5, seed=3)
        clips = [(s, d) for (kind, _a), s, d
                 in zip(plan, scenes_of, durs) if kind == "clip"]
        self.assertEqual(len(clips), 1)
        scene, duration = clips[0]
        self.assertLess(scene, 4)                # never replaces CTA hold
        self.assertAlmostEqual(duration, 1.5)    # one interval slot
        self.assertAlmostEqual(sum(durs), 15.0)  # narration-locked
        self.assertEqual(plan[-1][0], "original")  # CTA photo still holds
        self.assertAlmostEqual(durs[-1], 3.0)

    def test_no_clip_plan_unchanged(self):
        visual_plan, scene_of, durations = self._gallery()
        plan, scenes_of, durs = self.m._supplier_clip_insert_plan(
            visual_plan, scene_of, durations, SCENES, None, "details")
        self.assertEqual(plan, visual_plan)
        self.assertEqual(scenes_of, scene_of)
        self.assertEqual(durs, durations)

    def test_missing_scene_falls_back_to_details(self):
        scenes = [("HOOK", "ক"), ("DETAILS", "ক"), ("CTA", "ক")]
        visual_plan = [("original", "A"), ("original", "B"),
                       ("original", "C")]
        plan, scenes_of, durs = self.m._supplier_clip_insert_plan(
            visual_plan, [0, 1, 2], [3.0, 3.0, 3.0], scenes,
            "/tmp/clip.mp4", "price")
        self.assertEqual([k for k, _a in plan],
                         ["original", "clip", "original"])


class SupplierClipTrimTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m
        cls.m = m

    def test_long_clip_plays_centre_segment(self):
        start, loops = self.m._supplier_clip_trim_window(20.0, 3.0)
        self.assertAlmostEqual(start, 8.5)
        self.assertEqual(loops, 1)

    def test_short_clip_loops(self):
        start, loops = self.m._supplier_clip_trim_window(2.0, 3.45)
        self.assertEqual(start, 0.0)
        self.assertEqual(loops, 2)

    def test_exact_fit(self):
        start, loops = self.m._supplier_clip_trim_window(3.0, 3.0)
        self.assertEqual((start, loops), (0.0, 1))


class SupplierClipRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m
        cls.m = m

    def test_ffmpeg_args_muted_with_blurred_fill(self):
        args = self.m._supplier_clip_ffmpeg_args(
            "/tmp/clip.mp4", "/tmp/overlay.png", "/tmp/out.mp4",
            3.45, 1080, 1920, 300, 1080, 24, 8.5)
        self.assertIn("-an", args)               # clip audio muted
        self.assertNotIn("[0:a]", " ".join(args))
        graph = args[args.index("-filter_complex") + 1]
        self.assertIn("gblur", graph)            # blurred self-fill
        self.assertIn("overlay=(W-w)/2:300", graph)  # sharp clip in zone
        self.assertIn("-stream_loop", args)      # short clips loop

    def test_rendered_clip_visual_is_muted_and_framed(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src = _make_clip(tmp / "supplier.mp4", seconds=2,
                             size="640x480", audio=True)
            info = self.m._supplier_clip_probe(src)
            self.assertIsNotNone(info)
            out = tmp / "visual.mp4"
            # Slot longer than the clip: must loop to fill 3s.
            self.m._render_supplier_clip_visual(
                str(src), info, out, tmp, 0, (720, 1280), 1080, 1920,
                3.0, 24)
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries",
                 "stream=codec_type,width,height",
                 "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1", str(out)],
                capture_output=True, text=True)
            self.assertIn("codec_type=video", probe.stdout)
            self.assertNotIn("codec_type=audio", probe.stdout)
            self.assertIn("width=1080", probe.stdout)
            self.assertIn("height=1920", probe.stdout)
            duration = float([line for line in probe.stdout.splitlines()
                              if line.startswith("duration=")][0]
                             .split("=")[1])
            self.assertAlmostEqual(duration, 3.0, delta=0.15)


class SupplierClipUiTests(unittest.TestCase):
    def test_generate_and_batch_pages_have_clip_controls(self):
        for name in ("index.html", "admin_batch.html"):
            html = (ROOT / "templates" / name).read_text(encoding="utf-8")
            self.assertIn('id="supplier-clip-file"', html, name)
            self.assertIn('id="supplier-clip-placement"', html, name)
            # DETAILS is the default placement (literal on generate,
            # form-state conditional on batch since BATCH_FORM_PRESERVE_V1).
            self.assertRegex(html, r'value="details"[^>]*selected', name)
            self.assertIn("ছবির সাথে ঘুরবে", html, name)
            self.assertIn('id="supplier-clip-preview"', html, name)
            self.assertIn('id="supplier-clip-remove"', html, name)
            self.assertIn("enctype=\"multipart/form-data\"", html, name)


if __name__ == "__main__":
    unittest.main()
