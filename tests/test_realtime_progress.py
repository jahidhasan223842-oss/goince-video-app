"""REALTIME_PROGRESS_V1 tests: FFmpeg time= parsing, smooth real
progress during an actual encode, monotonic float percent, no fake
100% before the job truly finishes."""
import shutil
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class RealtimeProgressTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module

    def tearDown(self):
        self.app._AD_VIDEO_JOBS.clear()
        for name in (".video_jobs.json",):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass

    def test_parse_ffmpeg_time(self):
        parse = self.app._ffmpeg_time_seconds
        self.assertAlmostEqual(
            parse("frame= 120 fps=24 time=00:00:05.25 bitrate=1"), 5.25)
        self.assertAlmostEqual(parse("time=01:02:03.50"), 3723.5)
        self.assertIsNone(parse("no time here"))
        self.assertIsNone(parse(""))

    def test_progress_float_monotonic_capped(self):
        app = self.app
        app._AD_VIDEO_JOBS["j1"] = {"status": "running", "progress": 1}
        app._AD_VIDEO_PROGRESS_LOCAL.job_id = "j1"
        try:
            app._ad_video_progress_current(61.37, "x")
            self.assertEqual(app._AD_VIDEO_JOBS["j1"]["progress"], 61.4)
            app._ad_video_progress_current(60, "x")  # never backwards
            self.assertEqual(app._AD_VIDEO_JOBS["j1"]["progress"], 61.4)
            app._ad_video_progress_current(150, "x")  # never fake 100
            self.assertLessEqual(app._AD_VIDEO_JOBS["j1"]["progress"], 99)
        finally:
            del app._AD_VIDEO_PROGRESS_LOCAL.job_id

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg needed")
    def test_real_encode_reports_smooth_progress(self):
        app = self.app
        app._AD_VIDEO_JOBS["j2"] = {"status": "running", "progress": 60}
        app._AD_VIDEO_PROGRESS_LOCAL.job_id = "j2"
        seen = []
        orig = app._ad_video_progress_current

        def spy(value, stage):
            seen.append(float(value))
            return orig(value, stage)

        app._ad_video_progress_current = spy
        try:
            result = app._ffmpeg_progress_run(
                ["ffmpeg", "-y", "-f", "lavfi",
                 "-i", "testsrc=size=320x240:rate=24:duration=3",
                 "-c:v", "libx264", "-preset", "veryfast",
                 "-f", "null", "-"],
                timeout=60, base=60, span=28, stage="render",
                total_seconds=3.0)
        finally:
            app._ad_video_progress_current = orig
            del app._AD_VIDEO_PROGRESS_LOCAL.job_id
        self.assertEqual(result.returncode, 0)
        self.assertTrue(seen, "no progress updates during encode")
        self.assertEqual(seen, sorted(seen))  # monotonic
        self.assertTrue(all(60 <= v <= 88 for v in seen))
        self.assertGreater(seen[-1], 60)  # actually climbed


if __name__ == "__main__":
    unittest.main()
