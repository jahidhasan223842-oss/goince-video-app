#!/usr/bin/env python3
"""Mocked tests for LOOP_LIVE_V1 — loop a finished video as a live
broadcast over RTMP (no real streaming, dummy keys only).

Proves, with a mocked subprocess (plus two bounded real-ffmpeg
checks that never leave the machine):
- the FFmpeg command loops (-stream_loop -1), re-encodes (libx264 +
  AAC), burns the "Recorded video" label only when asked, and takes
  -t only with a chosen duration,
- the stream key NEVER appears in a displayed command, a log tail or
  an error (redaction),
- keys are stored chmod 600 and shown masked (•••••• + last 4),
- YouTube refuses to start until the channel-restored flag is ticked
  (the Goince channel is removed; appeal pending),
- a missing key fails in Bengali naming the destination,
- no double-start while live; stop terminates the process and is
  verified; a crashed FFmpeg becomes "failed" with the log tail;
  an auto-stop is noted as such; "starting" promotes to "live",
- the page renders with zero destinations configured (setup steps +
  per-platform warnings),
- the real filter graph (scale/pad/drawtext) renders a file, and a
  real FFmpeg against a closed localhost RTMP port fails fast and is
  reported as failed (never a silent live).
Run:  ~/workspace/video-app/venv/bin/python -m unittest
tests.test_loop_live -v  from the app root, in a scratch copy
(never the live repo copy). No real account, key or stream is used.
"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

JOB_ID = "c" * 32
VIDEO_NAME = "product_ad_" + JOB_ID + ".mp4"
RTMP_HOST = "rtmp://127.0.0.1:9/live"
DUMMY_KEY = "DUMMYKEY1234567890"


class FakeProc:
    """A stand-in for subprocess.Popen (never spawns anything)."""

    def __init__(self, pid=3999999, exit_code=None, stderr_lines=()):
        self.pid = pid
        self._exit = exit_code
        self.stderr = io.StringIO("".join(stderr_lines))
        self.terminated = False
        self.killed = False

    def poll(self):
        return self._exit

    def terminate(self):
        self.terminated = True
        self._exit = -15

    def kill(self):
        self.killed = True
        self._exit = -9

    def wait(self, timeout=None):
        if self._exit is None:
            raise subprocess.TimeoutExpired("ffmpeg", timeout)
        return self._exit


def _dummy_job():
    return {
        "status": "done", "progress": 100, "stage": "done", "error": "",
        "created_at": time.time(), "updated_at": time.time(),
        "want_video": True, "script_provider": "manual",
        "voice_provider": "auto", "video": VIDEO_NAME,
        "product": {"title": "Test Product"},
        "scenes": [("HOOK", "দারুণ প্রোডাক্ট")],
    }


class LoopLiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module
        cls.client = app_module.app.test_client()
        cls.ffmpeg_ok = shutil.which("ffmpeg") is not None
        # One small real video for the real-ffmpeg checks.
        cls.real_video = ROOT / "output" / ("product_ad_" + "d" * 32 + ".mp4")
        (ROOT / "output").mkdir(exist_ok=True)
        if cls.ffmpeg_ok:
            r = subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                 "-i", "testsrc=duration=2:size=640x360:rate=30",
                 "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                 "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                 "-shortest", str(cls.real_video)],
                capture_output=True, text=True, timeout=60)
            cls.real_video_ok = r.returncode == 0 and cls.real_video.is_file()
        else:
            cls.real_video_ok = False

    @classmethod
    def tearDownClass(cls):
        try:
            cls.real_video.unlink()
        except OSError:
            pass

    def setUp(self):
        for name in (".live_keys.json", ".live_sessions.json",
                     ".admin_auth.json", ".admin_settings.json"):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
        (ROOT / "output").mkdir(exist_ok=True)
        self.video_path = ROOT / "output" / VIDEO_NAME
        self.video_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2000)
        self.app._AD_VIDEO_JOBS.clear()
        self.app._AD_VIDEO_JOBS[JOB_ID] = _dummy_job()
        self.app._live_reset_state()

    def tearDown(self):
        try:
            self.app._live_stop()
        except Exception:
            pass
        self.app._live_reset_state()
        self.app._AD_VIDEO_JOBS.clear()
        for name in (".live_keys.json", ".live_sessions.json",
                     ".admin_auth.json", ".admin_settings.json"):
            try:
                (ROOT / name).unlink()
            except OSError:
                pass
        try:
            self.video_path.unlink()
        except OSError:
            pass

    # -- helpers ---------------------------------------------------------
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
        # Password already set by an earlier test: log in with it instead.
        page = self.client.get("/admin/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"',
                         page.get_data(as_text=True)).group(1)
        resp = self.client.post("/admin/login", data={
            "csrf_token": csrf, "password": "DummyPass123456",
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302, "admin login should redirect")

    def _admin_csrf(self, path="/admin/social/live"):
        page = self.client.get(path)
        m = re.search(r'name="csrf_token" value="([^"]+)"',
                      page.get_data(as_text=True))
        self.assertIsNotNone(m, "csrf token not found on " + path)
        return m.group(1)

    def _seed_key(self, destination="facebook", key=DUMMY_KEY,
                  rtmp_url="rtmps://live-api-s.facebook.com:443/rtmp/"):
        data = {"destinations": {destination: {
            "rtmp_url": rtmp_url, "stream_key": key,
            "updated_at": time.time()}}, "youtube_restored": False}
        path = ROOT / ".live_keys.json"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.chmod(path, 0o600)
        return data

    def _mock_popen(self, fake):
        return mock.patch.object(self.app.subprocess, "Popen",
                                 return_value=fake)

    def _start_mocked(self, destination="facebook", duration=0, label_on=True,
                      session_key="", video_name=None):
        self._seed_key(destination)
        fake = FakeProc(exit_code=None)
        with self._mock_popen(fake):
            ok, message = self.app._live_start(
                video_name or VIDEO_NAME, destination, duration, label_on,
                session_key)
        return ok, message, fake

    # -- FFmpeg command ---------------------------------------------------
    def test_command_loops_and_reencodes(self):
        cmd = self.app._live_build_command(
            "/tmp/x.mp4", RTMP_HOST + "/" + DUMMY_KEY, True, 0)
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertIn("-stream_loop", cmd)
        self.assertEqual(cmd[cmd.index("-stream_loop") + 1], "-1")
        self.assertIn("-re", cmd)
        self.assertIn("libx264", cmd)
        self.assertIn("aac", cmd)
        self.assertNotIn("-t", cmd)
        self.assertEqual(cmd[-1], RTMP_HOST + "/" + DUMMY_KEY)
        self.assertEqual(cmd[-2], "flv")

    def test_command_duration_adds_t_flag(self):
        cmd = self.app._live_build_command("/tmp/x.mp4", RTMP_HOST + "/k", True, 1800)
        self.assertIn("-t", cmd)
        self.assertEqual(cmd[cmd.index("-t") + 1], "1800")

    def test_command_label_drawtext_on_and_off(self):
        on = self.app._live_build_command("/tmp/x.mp4", RTMP_HOST + "/k", True, 0)
        vf = on[on.index("-vf") + 1]
        self.assertIn("drawtext", vf)
        self.assertIn("Recorded video", vf)
        self.assertIn(r"\[wght\]", vf, "font brackets must be escaped for ffmpeg")
        self.assertIn("scale=720:1280", vf)
        off = self.app._live_build_command("/tmp/x.mp4", RTMP_HOST + "/k", False, 0)
        self.assertNotIn("drawtext", off[off.index("-vf") + 1])

    def test_redacted_command_and_log_hide_key(self):
        self._seed_key()
        cmd = self.app._live_build_command(
            "/tmp/x.mp4", RTMP_HOST + "/" + DUMMY_KEY, True, 0)
        shown = self.app._live_redacted_command(cmd)
        self.assertNotIn(DUMMY_KEY, shown)
        self.assertNotIn(RTMP_HOST, shown)
        self.assertIn("key লুকানো", shown)
        dirty = "connecting to " + RTMP_HOST + "/" + DUMMY_KEY + " failed"
        self.assertNotIn(DUMMY_KEY, self.app._live_clean_log(dirty))
        self.assertNotIn(RTMP_HOST, self.app._live_clean_log(dirty))

    # -- key storage -------------------------------------------------------
    def test_key_storage_masked_and_0600(self):
        self._login()
        csrf = self._admin_csrf()
        resp = self.client.post("/admin/social/live", data={
            "csrf_token": csrf, "action": "save_key",
            "destination": "facebook",
            "rtmp_url": "rtmps://live-api-s.facebook.com:443/rtmp/",
            "stream_key": DUMMY_KEY,
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        path = ROOT / ".live_keys.json"
        self.assertTrue(path.is_file())
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        html = resp.get_data(as_text=True)
        self.assertNotIn(DUMMY_KEY, html, "full key must never appear on screen")
        self.assertIn("••••••" + DUMMY_KEY[-4:], html)

    # -- start validation ---------------------------------------------------
    def test_youtube_blocked_until_channel_restored(self):
        self._seed_key("youtube", key=DUMMY_KEY,
                       rtmp_url="rtmp://a.rtmp.youtube.com/live2/")
        fake = FakeProc(exit_code=None)
        with self._mock_popen(fake):
            ok, message = self.app._live_start(VIDEO_NAME, "youtube", 0, True, "")
        self.assertFalse(ok)
        self.assertIn("চ্যানেল", message)
        self.assertIn("আপিল", message)
        # Tick "channel is back" -> start proceeds.
        data = self.app._live_load_keys()
        data["youtube_restored"] = True
        self.app._live_save_keys(data)
        with self._mock_popen(fake):
            ok, message = self.app._live_start(VIDEO_NAME, "youtube", 0, True, "")
        self.assertTrue(ok, message)

    def test_start_missing_key_fails_naming_destination(self):
        ok, message = self.app._live_start(VIDEO_NAME, "facebook", 0, True, "")
        self.assertFalse(ok)
        self.assertIn("Facebook Page", message)
        self.assertIn("Stream Key", message)

    def test_start_session_key_not_saved(self):
        fake = FakeProc(exit_code=None)
        with self._mock_popen(fake):
            ok, message = self.app._live_start(
                VIDEO_NAME, "facebook", 0, True, DUMMY_KEY)
        self.assertTrue(ok, message)
        _url, saved = self.app._live_destination_saved("facebook")
        self.assertEqual(saved, "", "a session key must not be persisted")

    def test_double_start_refused(self):
        ok, _msg, _fake = self._start_mocked()
        self.assertTrue(ok)
        fake2 = FakeProc(exit_code=None)
        with self._mock_popen(fake2):
            ok2, message2 = self.app._live_start(VIDEO_NAME, "facebook", 0, True, "")
        self.assertFalse(ok2)
        self.assertIn("ইতিমধ্যে", message2)

    # -- stop / monitor ------------------------------------------------------
    def test_stop_terminates_and_verifies(self):
        ok, _msg, fake = self._start_mocked()
        self.assertTrue(ok)
        with mock.patch.object(self.app, "_live_terminate_proc",
                               return_value=True) as term:
            ok, message = self.app._live_stop()
        self.assertTrue(ok)
        term.assert_called_once()
        self.assertEqual(self.app._live_status()["status"], "stopped")
        history = self.app._live_history()
        self.assertEqual(len(history), 1, "one session = one history row")
        self.assertEqual(history[0]["status"], "stopped")

    def test_stop_when_nothing_live(self):
        ok, message = self.app._live_stop()
        self.assertFalse(ok)
        self.assertIn("কোনো লাইভ", message)

    def test_monitor_promotes_starting_to_live(self):
        ok, _msg, fake = self._start_mocked()
        self.assertTrue(ok)
        started = self.app._live_status()["session"]["started_at"]
        self.assertEqual(self.app._live_monitor_tick(started + 5), "starting")
        self.assertEqual(
            self.app._live_monitor_tick(started + self.app._LIVE_PROMOTE_AFTER + 1),
            "live")

    def test_monitor_crash_marks_failed_with_log_tail(self):
        self._seed_key()
        fake = FakeProc(exit_code=1, stderr_lines=(
            "Connection to " + RTMP_HOST + "/" + DUMMY_KEY + " refused\n",))
        with self._mock_popen(fake):
            ok, _msg = self.app._live_start(VIDEO_NAME, "facebook", 0, True, "")
        self.assertTrue(ok)
        # The reader thread drains stderr; give it a moment.
        deadline = time.time() + 5
        while time.time() < deadline and not self.app._live_status()["log_tail"]:
            time.sleep(0.05)
        status = self.app._live_monitor_tick()
        self.assertEqual(status, "failed")
        state = self.app._live_status()
        self.assertIn("FFmpeg", state["last_error"])
        self.assertNotIn(DUMMY_KEY, "\n".join(state["log_tail"]))
        self.assertNotIn(DUMMY_KEY, state["last_error"])

    def test_monitor_auto_stop_note(self):
        self._seed_key()
        fake = FakeProc(exit_code=0)
        with self._mock_popen(fake):
            ok, _msg = self.app._live_start(VIDEO_NAME, "facebook", 60, True, "")
        self.assertTrue(ok)
        self.assertEqual(self.app._live_monitor_tick(), "stopped")
        history = self.app._live_history()
        self.assertEqual(len(history), 1)
        self.assertIn("সময় শেষ", history[0]["end_note"])

    def test_estimated_loops(self):
        session = {"started_at": 1000.0, "video_duration": 30.0}
        loops, known = self.app._live_estimated_loops(session, 1000.0 + 95)
        self.assertTrue(known)
        self.assertEqual(loops, 3)
        loops, known = self.app._live_estimated_loops(
            {"started_at": 1000.0, "video_duration": None}, 2000.0)
        self.assertFalse(known)

    # -- page -----------------------------------------------------------------
    def test_page_renders_with_zero_destinations(self):
        self._login()
        page = self.client.get("/admin/social/live")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("লুপ লাইভ", html)
        self.assertIn("লাইভ শুরু করুন", html)  # MULTI_LIVE_V1 button label
        self.assertIn("Facebook", html)
        self.assertIn("pre-recorded", html)
        self.assertIn("চ্যানেল", html)  # YouTube blocked note
        self.assertIn("TikTok", html)
        self.assertIn("Instagram", html)
        self.assertIn("অ্যাপ আর পিসি চালু থাকতে হবে", html)

    def test_page_anon_redirects(self):
        anon_client = self.app.app.test_client()
        anon = anon_client.get("/admin/social/live")
        self.assertEqual(anon.status_code, 302)

    # -- real ffmpeg (bounded, never leaves the machine) ----------------------
    def test_real_ffmpeg_filter_renders_to_file(self):
        if not self.ffmpeg_ok or not self.real_video_ok:
            self.skipTest("ffmpeg or a real test video is unavailable")
        out = Path(tempfile.mkdtemp()) / "live.flv"
        try:
            # Same command, but to a local file instead of RTMP, and
            # -t 2 so the loop actually ends (no -t would run forever).
            cmd = self.app._live_build_command(
                self.real_video, RTMP_HOST + "/" + DUMMY_KEY, True, 2)
            cmd = cmd[:-1] + [str(out)]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr[-500:])
            self.assertTrue(out.is_file() and out.stat().st_size > 0)
            info = self.app._social_video_info(out)
            self.assertEqual(info.get("width"), 720)
            self.assertEqual(info.get("height"), 1280)
        finally:
            shutil.rmtree(out.parent, ignore_errors=True)

    def test_real_ffmpeg_rtmp_refused_marks_failed(self):
        if not self.ffmpeg_ok or not self.real_video_ok:
            self.skipTest("ffmpeg or a real test video is unavailable")
        self._seed_key("custom", key=DUMMY_KEY, rtmp_url=RTMP_HOST)
        ok, message = self.app._live_start(
            self.real_video.name, "custom", 0, True, "")
        self.assertTrue(ok, message)
        # FFmpeg must exit on its own: nothing listens on 127.0.0.1:9.
        deadline = time.time() + 25
        proc = None
        while time.time() < deadline:
            with self.app._LIVE_LOCK:
                proc = self.app._LIVE_STATE["proc"]
            if proc is None or proc.poll() is not None:
                break
            time.sleep(0.2)
        self.assertIsNotNone(proc)
        self.assertIsNotNone(proc.poll(), "ffmpeg should have exited (refused)")
        status = self.app._live_monitor_tick()
        self.assertEqual(status, "failed")
        state = self.app._live_status()
        self.assertNotIn(DUMMY_KEY, "\n".join(state["log_tail"]))
        self.assertNotIn(DUMMY_KEY, state["last_error"])


if __name__ == "__main__":
    unittest.main()
