#!/usr/bin/env python3
"""Deep-audit fixes after 857e95b (dummy data only)."""
import io, json, os, stat, subprocess, sys, time, unittest
from pathlib import Path
from unittest import mock
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
VIDEO = "product_ad_" + "e" * 32 + ".mp4"
KEY = "DUMMYKEY1234567890"

class FakeProc:
    def __init__(self, pid=3999998, exit_code=None):
        self.pid = pid; self._exit = exit_code
        self.stderr = io.StringIO(""); self.stdout = None
    def poll(self): return self._exit
    def terminate(self): self._exit = -15
    def kill(self): self._exit = -9
    def wait(self, timeout=None):
        if self._exit is None: raise subprocess.TimeoutExpired("ffmpeg", timeout)
        return self._exit

class AuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m; cls.app = m
    def setUp(self):
        for n in (".live_keys.json", ".live_sessions.json"):
            try: (ROOT / n).unlink()
            except OSError: pass
        (ROOT / "output").mkdir(exist_ok=True)
        self.video = ROOT / "output" / VIDEO
        self.video.write_bytes(b"\x00" * 2000)
        self.app._live_reset_state()
        self.app._LIVE_SESSION_SECRETS.clear()
        self._info = mock.patch.object(self.app, "_social_video_info",
            return_value={"duration": 32.0, "has_audio": True})
        self._info.start(); self._pid = 3999900
    def tearDown(self):
        self._info.stop()
        try: self.app._live_multi_stop_all()
        except Exception: pass
        self.app._live_reset_state()
        for n in (".live_keys.json", ".live_sessions.json"):
            try: (ROOT / n).unlink()
            except OSError: pass
        try: self.video.unlink()
        except OSError: pass
    def seed(self, dests):
        urls = {d: "rtmp://127.0.0.1:9/live/" for d in dests}
        data = {"destinations": {d: {"rtmp_url": urls[d],
                "stream_key": KEY + d} for d in dests}}
        (ROOT / ".live_keys.json").write_text(json.dumps(data))
    def popen(self, procs):
        def fake(cmd, **kw):
            self._pid += 1; proc = FakeProc(self._pid)
            procs.append((cmd, proc)); return proc
        return fake
    def start(self, dests=("facebook", "tiktok"), **kw):
        self.seed(dests); procs = []
        with mock.patch.object(self.app.subprocess, "Popen",
                               side_effect=self.popen(procs)):
            r = self.app._live_multi_start(VIDEO, list(dests),
                kw.get("duration", 60), True, kw.get("keys", {}),
                kw.get("urls", {}), True)
        return r, procs

    def test_duplicate_url_key_second_dest_refused(self):
        (ok, msg, results), procs = self.start(
            urls={"tiktok": "rtmp://127.0.0.1:9/live/"},
            keys={"tiktok": KEY + "facebook"})
        self.assertTrue(ok); self.assertEqual(len(procs), 1)
        self.assertFalse(results["tiktok"][0])
        self.assertIn("দুবার", results["tiktok"][1])

    def test_key_with_space_refused_and_session_key_redacted(self):
        (ok, msg, results), procs = self.start(
            dests=("tiktok",), keys={"tiktok": "abc def123456"})
        self.assertFalse(ok); self.assertIn("ফাঁকা", results["tiktok"][1])
        self.app._LIVE_SESSION_SECRETS.add("SESSIONSECRET999")
        cleaned = self.app._live_clean_log("key SESSIONSECRET999 leaked")
        self.assertNotIn("SESSIONSECRET999", cleaned)

    def test_spawn_failure_reconnect_retries_not_stuck_failed(self):
        (ok, msg, results), procs = self.start(dests=("facebook",))
        st = self.app._LIVE_MULTI["dests"]["facebook"]
        procs[0][1]._exit = 1
        now = time.time()
        self.app._live_multi_monitor_tick(now)          # schedule reconnect
        self.assertEqual(st["status"], "starting")
        with mock.patch.object(self.app.subprocess, "Popen",
                               side_effect=OSError("no ffmpeg")):
            self.app._live_multi_monitor_tick(now + 11)  # spawn fails
        self.assertEqual(st["status"], "starting")       # will retry
        self.assertGreater(st["reconnect_at"], now + 11)
        procs2 = []
        with mock.patch.object(self.app.subprocess, "Popen",
                               side_effect=self.popen(procs2)):
            self.app._live_multi_monitor_tick(st["reconnect_at"] + 1)
        self.assertEqual(len(procs2), 1)

    def test_stalled_ffmpeg_terminated_for_reconnect(self):
        (ok, msg, results), procs = self.start(dests=("facebook",))
        st = self.app._LIVE_MULTI["dests"]["facebook"]
        st["status"] = "live"
        st["last_progress_at"] = time.time() - 200
        self.app._live_multi_monitor_tick(time.time())
        self.assertIsNotNone(procs[0][1].poll())

    def test_all_failed_aggregate_and_stopping_block(self):
        (ok, msg, results), procs = self.start()
        self.app._live_multi_finish_dest("facebook", "failed", "x", "e")
        self.app._live_multi_finish_dest("tiktok", "failed", "x", "e")
        self.assertEqual(self.app._LIVE_MULTI["status"], "failed")
        st = self.app._LIVE_MULTI["dests"]["facebook"]
        st["status"] = "stopping"
        self.assertIn("বন্ধ করা হচ্ছে",
                      self.app._live_multi_restart_block("facebook", st))

    def test_reply_duplicate_guard(self):
        (ok, msg, results), procs = self.start(dests=("facebook",))
        with self.app._LIVE_LOCK:
            self.app._LIVE_MULTI["last_reply_sent"] = {
                "text": "দাম ৯৯০", "target": "all", "at": time.time()}
        ok2, msg2, _ = self.app._live_reply("all", "দাম ৯৯০")
        self.assertFalse(ok2); self.assertIn("দুবার", msg2)

    def test_poll_lock_serves_cache(self):
        (ok, msg, results), procs = self.start(dests=("facebook",))
        self.app._LIVE_POLL_LOCK.acquire()
        try:
            payload = self.app._live_poll_comments()
        finally:
            self.app._LIVE_POLL_LOCK.release()
        self.assertEqual(payload["targets"], ["facebook"])

    def test_pid_verify_and_secure_file_and_no_audio(self):
        self.assertFalse(self.app._live_pid_is_ffmpeg(os.getpid()))
        self.app._live_save_keys({"destinations": {}})
        mode = stat.S_IMODE(os.stat(ROOT / ".live_keys.json").st_mode)
        self.assertEqual(mode, 0o600)
        cmd = self.app._live_build_command(
            Path(VIDEO), "rtmp://x/live/k", True, 0, has_audio=False)
        self.assertIn("anullsrc=channel_layout=stereo:sample_rate=44100", cmd)
        self.assertIn("1:a:0", cmd)

    def test_template_audit_fixes(self):
        tpl = (ROOT / "templates" / "admin_social_live.html").read_text()
        self.assertIn("viewers_label", tpl)
        self.assertIn("not multi.dests", tpl)          # setup hidden w/ dashboard
        self.assertIn("bwTotal", tpl)                  # dynamic bandwidth
        self.assertIn("liveReplyDraft", tpl)           # draft survives reload
        self.assertIn("কারিগরি লগ", tpl)
        self.assertIn("comment_targets", tpl)

if __name__ == "__main__":
    unittest.main()
