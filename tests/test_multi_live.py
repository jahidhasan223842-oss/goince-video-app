#!/usr/bin/env python3
"""Mocked tests for MULTI_LIVE_V1 — one video live on many
destinations at once, unified Facebook + YouTube comments, reply
all/one (no real streaming, dummy keys/tokens only).

Proves:
- multi start spawns one FFmpeg per destination; a destination that
  fails validation (missing key / YouTube gate) never blocks others,
- stop-one leaves others running; stop-all stops everything;
  restart-one revives only that destination,
- a crashed destination auto-reconnects (max 3) without touching
  others; monitor promotes starting -> live,
- Facebook/YouTube comment parsing + merge/dedupe/filter counts,
- reply targeting all / facebook / youtube with honest per-target
  failure (never a fake "sent"), pin attempt on Facebook only,
- stream keys never appear in status/comments payloads or the page,
- quick replies save/load, comments/reply endpoints are admin+CSRF.
Run: ~/workspace/video-app/venv/bin/python -m unittest
tests.test_multi_live -v  (scratch copy, dummy data only).
"""
import io
import json
import os
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

JOB_ID = "e" * 32
VIDEO_NAME = "product_ad_" + JOB_ID + ".mp4"
DUMMY_KEY = "DUMMYKEY1234567890"
DUMMY_TOKEN = "DUMMYTOKEN1234567890abcdef"


class FakeProc:
    def __init__(self, pid=3999998, exit_code=None):
        self.pid = pid
        self._exit = exit_code
        self.stderr = io.StringIO("")
        self.stdout = None

    def poll(self):
        return self._exit

    def terminate(self):
        self._exit = -15

    def kill(self):
        self._exit = -9

    def wait(self, timeout=None):
        if self._exit is None:
            raise subprocess.TimeoutExpired("ffmpeg", timeout)
        return self._exit


class FakeResp:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body or {}

    def json(self):
        return self._body


def _dummy_job():
    return {"status": "done", "progress": 100, "stage": "done",
            "error": "", "created_at": time.time(),
            "updated_at": time.time(), "want_video": True,
            "script_provider": "manual", "voice_provider": "auto",
            "video": VIDEO_NAME, "product": {"title": "Test Product"},
            "scenes": [("HOOK", "দারুণ প্রোডাক্ট")]}


class MultiLiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module
        cls.client = app_module.app.test_client()

    def setUp(self):
        for name in (".live_keys.json", ".live_sessions.json",
                     ".live_quick_replies.json", ".social_accounts.json",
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
        self._pid = 3999900
        # ffprobe goes through subprocess.run->Popen; stub it so the
        # Popen mock counts only live FFmpeg spawns.
        self._info_patch = mock.patch.object(
            self.app, "_social_video_info",
            return_value={"duration": 32.0, "width": 1080, "height": 1920,
                          "duration_known": True})
        self._info_patch.start()

    def tearDown(self):
        self._info_patch.stop()
        try:
            self.app._live_multi_stop_all()
            self.app._live_stop()
        except Exception:
            pass
        self.app._live_reset_state()
        self.app._AD_VIDEO_JOBS.clear()
        for name in (".live_keys.json", ".live_sessions.json",
                     ".live_quick_replies.json", ".social_accounts.json",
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
    def _seed_keys(self, dests=("facebook", "tiktok"), youtube_restored=False):
        urls = {"facebook": "rtmps://live-api-s.facebook.com:443/rtmp/",
                "youtube": "rtmp://a.rtmp.youtube.com/live2/",
                "tiktok": "rtmp://push.tiktok.example/live/",
                "instagram": "rtmps://live-upload.instagram.com:443/rtmp/",
                "custom": "rtmp://127.0.0.1:9/live/"}
        data = {"destinations": {
                    d: {"rtmp_url": urls[d], "stream_key": DUMMY_KEY + d,
                        "updated_at": time.time()} for d in dests},
                "youtube_restored": youtube_restored}
        path = ROOT / ".live_keys.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(path, 0o600)

    def _seed_accounts(self):
        data = {"clients": {}, "accounts": [
            {"id": "facebook:111", "platform": "facebook",
             "label": "Goince", "remote_id": "111",
             "access_token": DUMMY_TOKEN, "expires_at": None,
             "extra": {"picture_url": ""}},
            {"id": "youtube:UC1", "platform": "youtube",
             "label": "Goince", "remote_id": "UC1",
             "access_token": DUMMY_TOKEN, "expires_at": None,
             "extra": {"picture_url": ""}},
        ]}
        path = ROOT / ".social_accounts.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(path, 0o600)

    def _popen_factory(self, procs):
        def fake_popen(cmd, **kwargs):
            self._pid += 1
            proc = FakeProc(pid=self._pid)
            procs.append((cmd, proc))
            return proc
        return fake_popen

    def _start(self, dests=("facebook", "tiktok"), **kw):
        self._seed_keys(tuple(dests),
                        youtube_restored=kw.pop("youtube_restored", False))
        procs = []
        with mock.patch.object(self.app.subprocess, "Popen",
                               side_effect=self._popen_factory(procs)):
            ok, message, results = self.app._live_multi_start(
                VIDEO_NAME, list(dests), kw.pop("duration", 60), True,
                kw.pop("session_keys", {}), kw.pop("session_urls", {}),
                kw.pop("auto_reconnect", True))
        return ok, message, results, procs

    def _login(self):
        page = self.client.get("/admin/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"',
                         page.get_data(as_text=True)).group(1)
        resp = self.client.post("/admin/login", data={
            "csrf_token": csrf, "new_password": "DummyPass123456",
            "confirm_password": "DummyPass123456"}, follow_redirects=False)
        if resp.status_code != 302:
            page = self.client.get("/admin/login")
            csrf = re.search(r'name="csrf_token" value="([^"]+)"',
                             page.get_data(as_text=True)).group(1)
            resp = self.client.post("/admin/login", data={
                "csrf_token": csrf, "password": "DummyPass123456"},
                follow_redirects=False)
            self.assertEqual(resp.status_code, 302)

    # -- multi start -------------------------------------------------------
    def test_start_spawns_one_ffmpeg_per_destination(self):
        ok, message, results, procs = self._start(
            ("facebook", "tiktok", "instagram"))
        self.assertTrue(ok, message)
        self.assertEqual(len(procs), 3, "one FFmpeg per destination")
        urls = [cmd[-1] for cmd, _p in procs]
        self.assertTrue(any("facebook" in u for u in urls))
        self.assertTrue(any("tiktok" in u for u in urls))
        for cmd, _p in procs:
            self.assertIn("-stream_loop", cmd)
            self.assertIn("drawtext", cmd[cmd.index("-vf") + 1])
        status = self.app._live_multi_status()
        self.assertEqual(status["active_count"], 3)
        self.assertNotIn(DUMMY_KEY, json.dumps(status))

    def test_one_destination_failing_never_blocks_others(self):
        # instagram has no key; facebook + tiktok must still start.
        self._seed_keys(("facebook", "tiktok"))
        procs = []
        with mock.patch.object(self.app.subprocess, "Popen",
                               side_effect=self._popen_factory(procs)):
            ok, message, results = self.app._live_multi_start(
                VIDEO_NAME, ["facebook", "instagram", "tiktok"], 60, True)
        self.assertTrue(ok, message)
        self.assertTrue(results["facebook"][0])
        self.assertTrue(results["tiktok"][0])
        self.assertFalse(results["instagram"][0])
        self.assertIn("Stream Key", results["instagram"][1])
        self.assertEqual(len(procs), 2)
        rows = {r["destination"]: r
                for r in self.app._live_multi_status()["dests"]}
        self.assertEqual(rows["instagram"]["status"], "failed")
        self.assertEqual(rows["facebook"]["status"], "starting")

    def test_youtube_gate_blocks_only_youtube(self):
        self._seed_keys(("facebook", "youtube"), youtube_restored=False)
        procs = []
        with mock.patch.object(self.app.subprocess, "Popen",
                               side_effect=self._popen_factory(procs)):
            ok, message, results = self.app._live_multi_start(
                VIDEO_NAME, ["facebook", "youtube"], 60, True)
        self.assertTrue(ok, message)
        self.assertFalse(results["youtube"][0])
        self.assertIn("চ্যানেল", results["youtube"][1])
        self.assertEqual(len(procs), 1, "only facebook spawned")

    def test_no_destination_selected_refused(self):
        ok, message, results = self.app._live_multi_start(
            VIDEO_NAME, [], 60, True)
        self.assertFalse(ok)
        self.assertIn("টিক", message)

    def test_double_multi_start_refused(self):
        ok, _m, _r, _p = self._start()
        self.assertTrue(ok)
        ok2, message2, _r2 = self.app._live_multi_start(
            VIDEO_NAME, ["facebook"], 60, True)
        self.assertFalse(ok2)
        self.assertIn("ইতিমধ্যে", message2)
        # single live also refused while multi runs
        ok3, message3 = self.app._live_start(VIDEO_NAME, "facebook", 0, True, "")
        self.assertFalse(ok3)
        self.assertIn("মাল্টি", message3)

    # -- stop one / all / restart -------------------------------------------
    def test_stop_one_leaves_others_running(self):
        ok, _m, _r, procs = self._start(("facebook", "tiktok"))
        self.assertTrue(ok)
        with mock.patch.object(self.app, "_live_terminate_proc",
                               return_value=True) as term:
            ok, message = self.app._live_multi_stop_one("tiktok")
        self.assertTrue(ok)
        term.assert_called_once()
        rows = {r["destination"]: r
                for r in self.app._live_multi_status()["dests"]}
        self.assertEqual(rows["tiktok"]["status"], "stopped")
        self.assertEqual(rows["facebook"]["status"], "starting")
        history = self.app._live_history()
        self.assertEqual(len(history), 2, "one history row per destination")

    def test_stop_all_and_restart_one(self):
        ok, _m, _r, _p = self._start(("facebook", "tiktok"))
        self.assertTrue(ok)
        with mock.patch.object(self.app, "_live_terminate_proc",
                               return_value=True):
            ok, _msg = self.app._live_multi_stop_all()
        self.assertTrue(ok)
        self.assertEqual(self.app._live_multi_status()["active_count"], 0)
        procs = []
        with mock.patch.object(self.app.subprocess, "Popen",
                               side_effect=self._popen_factory(procs)):
            ok, message = self.app._live_multi_restart_one("facebook")
        self.assertTrue(ok, message)
        self.assertEqual(len(procs), 1)
        rows = {r["destination"]: r
                for r in self.app._live_multi_status()["dests"]}
        self.assertEqual(rows["facebook"]["status"], "starting")
        self.assertEqual(rows["tiktok"]["status"], "stopped")

    def test_monitor_promotes_and_reconnects_only_crashed(self):
        ok, _m, _r, procs = self._start(("facebook", "tiktok"))
        self.assertTrue(ok)
        now = time.time()
        self.app._live_multi_monitor_tick(now + 11)
        rows = {r["destination"]: r
                for r in self.app._live_multi_status()["dests"]}
        self.assertEqual(rows["facebook"]["status"], "live")
        # tiktok crashes -> reconnect scheduled, facebook untouched
        procs[1][1]._exit = 1
        self.app._live_multi_monitor_tick(now + 12)
        rows = {r["destination"]: r
                for r in self.app._live_multi_status()["dests"]}
        self.assertEqual(rows["facebook"]["status"], "live")
        self.assertEqual(rows["tiktok"]["status"], "starting")
        self.assertTrue(rows["tiktok"]["reconnecting"])
        # reconnect moment: respawn tiktok only
        new_procs = []
        with mock.patch.object(self.app.subprocess, "Popen",
                               side_effect=self._popen_factory(new_procs)):
            self.app._live_multi_monitor_tick(now + 23)
        self.assertEqual(len(new_procs), 1)
        self.assertIn("tiktok", new_procs[0][0][-1])
        rows = {r["destination"]: r
                for r in self.app._live_multi_status()["dests"]}
        self.assertEqual(rows["tiktok"]["reconnect_attempts"], 1)

    def test_crash_without_reconnect_marks_failed_others_live(self):
        ok, _m, _r, procs = self._start(("facebook", "tiktok"),
                                        auto_reconnect=False)
        self.assertTrue(ok)
        procs[0][1]._exit = 1
        self.app._live_multi_monitor_tick()
        rows = {r["destination"]: r
                for r in self.app._live_multi_status()["dests"]}
        self.assertEqual(rows["facebook"]["status"], "failed")
        self.assertIn("বাকি", rows["facebook"]["error"])
        self.assertEqual(rows["tiktok"]["status"], "starting")

    # -- comments -------------------------------------------------------------
    def test_comment_parsing_and_merge(self):
        fb = self.app._live_parse_fb_comments({"data": [{
            "id": "c1", "message": "দাম কত?",
            "from": {"name": "রহিম", "picture": {"data": {"url": "http://x/y.jpg"}}},
            "created_time": "2026-12-19T18:00:00+0000", "like_count": 3}]})
        yt = self.app._live_parse_yt_comments({"items": [{
            "id": "m1",
            "snippet": {"publishedAt": "2026-12-19T18:01:00Z",
                        "textMessageDetails": {"messageText": "অর্ডার করবো"}},
            "authorDetails": {"displayName": "সুমাইয়া",
                              "profileImageUrl": "http://x/z.jpg"}}]})
        self.assertEqual(fb[0]["author"], "রহিম")
        self.assertEqual(fb[0]["likes"], 3)
        self.assertEqual(yt[0]["text"], "অর্ডার করবো")
        merged = self.app._live_merge_comments(fb, yt + fb)
        self.assertEqual(len(merged), 2, "dedupe by platform:id")
        self.assertEqual(merged[0]["platform"], "youtube", "newest first")

    def _mock_comment_apis(self):
        def fake_get(url, params=None, headers=None, timeout=None):
            if url.endswith("/live_videos"):
                return FakeResp(200, {"data": [
                    {"id": "live123", "status": "LIVE",
                     "creation_time": "2026-12-19T17:00:00+0000"}]})
            if url.endswith("/comments"):
                return FakeResp(200, {"data": [{
                    "id": "c1", "message": "দাম কত ভাই?",
                    "from": {"name": "রহিম"},
                    "created_time": "2026-12-19T18:00:00+0000",
                    "like_count": 2}]})
            if url.endswith("/live123"):
                return FakeResp(200, {"live_views": 128,
                                      "likes": {"summary": {"total_count": 46}},
                                      "comments": {"summary": {"total_count": 23}}})
            if "liveBroadcasts" in url:
                return FakeResp(200, {"items": [{
                    "id": "vid9", "snippet": {"liveChatId": "chat9"}}]})
            if "liveChat/messages" in url:
                return FakeResp(200, {"nextPageToken": "tok2", "items": [{
                    "id": "m1",
                    "snippet": {"publishedAt": "2026-12-19T18:01:00Z",
                                "textMessageDetails": {"messageText": "নিতে চাই"}},
                    "authorDetails": {"displayName": "সুমাইয়া"}}]})
            if url.endswith("/videos"):
                return FakeResp(200, {"items": [{
                    "liveStreamingDetails": {"concurrentViewers": "84"},
                    "statistics": {"likeCount": "31"}}]})
            return FakeResp(404, {"error": {"message": "not found"}})
        return fake_get

    def test_poll_comments_merged_with_stats(self):
        self._seed_accounts()
        ok, _m, _r, _p = self._start(("facebook", "youtube"),
                                     youtube_restored=True)
        self.assertTrue(ok)
        with mock.patch.object(self.app.requests, "get",
                               side_effect=self._mock_comment_apis()):
            payload = self.app._live_poll_comments(force=True)
        self.assertEqual(payload["counts"],
                         {"all": 2, "facebook": 1, "youtube": 1})
        self.assertEqual(payload["errors"], {})
        rows = {r["destination"]: r
                for r in self.app._live_multi_status()["dests"]}
        self.assertEqual(rows["facebook"]["viewers"], 128)
        self.assertEqual(rows["youtube"]["viewers"], 84)
        self.assertNotIn(DUMMY_TOKEN, json.dumps(payload))
        self.assertNotIn(DUMMY_KEY, json.dumps(payload))

    def test_poll_honest_error_when_live_not_found(self):
        self._seed_accounts()
        ok, _m, _r, _p = self._start(("facebook",))
        self.assertTrue(ok)
        with mock.patch.object(
                self.app.requests, "get",
                return_value=FakeResp(200, {"data": []})):
            payload = self.app._live_poll_comments(force=True)
        self.assertIn("facebook", payload["errors"])
        self.assertIn("LIVE", payload["errors"]["facebook"])
        self.assertEqual(payload["counts"]["all"], 0)

    # -- reply ------------------------------------------------------------------
    def test_reply_all_targets_both_with_pin(self):
        self._seed_accounts()
        ok, _m, _r, _p = self._start(("facebook", "youtube"),
                                     youtube_restored=True)
        self.assertTrue(ok)
        posts = []

        def fake_post(url, data=None, json=None, params=None,
                      headers=None, timeout=None):
            posts.append(url)
            if url.endswith("/comments"):
                return FakeResp(200, {"id": "newcomment1"})
            if url.endswith("/newcomment1"):
                return FakeResp(200, {"success": True})
            if "liveChat/messages" in url:
                return FakeResp(200, {"id": "msg1"})
            return FakeResp(404, {})

        with mock.patch.object(self.app.requests, "get",
                               side_effect=self._mock_comment_apis()), \
             mock.patch.object(self.app.requests, "post",
                               side_effect=fake_post):
            ok, message, results = self.app._live_reply(
                "all", "দাম ৳৯৯৯, ক্যাশ অন ডেলিভারি আছে", pin=True)
        self.assertTrue(ok, message)
        self.assertEqual([r["platform"] for r in results],
                         ["facebook", "youtube"])
        self.assertTrue(all(r["ok"] for r in results))
        self.assertIn("পিন হয়েছে", results[0]["message"])
        self.assertIn("পিন করা যায় না", results[1]["message"])

    def test_reply_single_target_and_honest_failure(self):
        self._seed_accounts()
        ok, _m, _r, _p = self._start(("facebook", "youtube"),
                                     youtube_restored=True)
        self.assertTrue(ok)

        def fake_post(url, data=None, json=None, params=None,
                      headers=None, timeout=None):
            return FakeResp(403, {"error": {"message": "insufficient scope"}})

        with mock.patch.object(self.app.requests, "get",
                               side_effect=self._mock_comment_apis()), \
             mock.patch.object(self.app.requests, "post",
                               side_effect=fake_post):
            ok, message, results = self.app._live_reply(
                "youtube", "হ্যালো", pin=False)
        self.assertFalse(ok, "never claim sent when the API failed")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["platform"], "youtube")
        self.assertIn("যায়নি", results[0]["message"])

    def test_reply_without_live_refused(self):
        ok, message, results = self.app._live_reply("all", "হ্যালো")
        self.assertFalse(ok)
        self.assertIn("চলছে না", message)

    # -- quick replies + endpoints ------------------------------------------------
    def test_quick_replies_save_load(self):
        self.assertIn("ক্যাশ অন ডেলিভারি আছে", self.app._live_quick_replies())
        saved = self.app._live_save_quick_replies(["এক", " দুই ", ""])
        self.assertEqual(saved, ["এক", "দুই"])
        self.assertEqual(self.app._live_quick_replies(), ["এক", "দুই"])
        mode = oct((ROOT / ".live_quick_replies.json").stat().st_mode & 0o777)
        self.assertEqual(mode, "0o600")


    # -- stopped-state honesty (screenshot 2026-12-20) -------------------
    def test_all_failed_clock_resets_and_restart_disabled(self):
        # No keys saved, YouTube gate closed: every destination fails
        # at once, like the screenshot. The clock must not keep
        # counting next to a stopped badge, health must not repeat
        # the stopped status, and restart must be blocked with the
        # reason (missing key / channel not back).
        ok, _msg, results = self.app._live_multi_start(
            VIDEO_NAME, ["facebook", "youtube", "tiktok"], 60, True)
        self.assertFalse(ok)
        self.app._LIVE_MULTI["started_at"] = time.time() - 346
        self.app._LIVE_MULTI["clock_started_at"] = time.time() - 346
        status = self.app._live_multi_status()
        self.assertEqual(status["active_count"], 0)
        self.assertEqual(status["elapsed_seconds"], 0)
        self.assertEqual(status["elapsed_text"], "00:00:00")
        self.assertEqual(status["health_text"], "")
        rows = {r["destination"]: r for r in status["dests"]}
        for dest in ("facebook", "tiktok"):
            self.assertFalse(rows[dest]["can_restart"])
            self.assertIn("Stream Key", rows[dest]["restart_reason"])
        self.assertFalse(rows["youtube"]["can_restart"])
        self.assertIn("চ্যানেল", rows["youtube"]["restart_reason"])
        ok, message = self.app._live_multi_restart_one("facebook")
        self.assertFalse(ok)
        self.assertIn("Stream Key", message)

    def test_restart_after_saving_key_revives_and_resets_clock(self):
        ok, _msg, _r = self.app._live_multi_start(
            VIDEO_NAME, ["facebook"], 60, True)
        self.assertFalse(ok)  # no key yet
        self._seed_keys(("facebook",))
        status = self.app._live_multi_status()
        self.assertTrue(status["dests"][0]["can_restart"])
        self.app._LIVE_MULTI["started_at"] = time.time() - 346
        self.app._LIVE_MULTI["clock_started_at"] = time.time() - 346
        procs = []
        with mock.patch.object(self.app.subprocess, "Popen",
                               side_effect=self._popen_factory(procs)):
            ok, _msg = self.app._live_multi_restart_one("facebook")
        self.assertTrue(ok)
        self.assertEqual(len(procs), 1)
        # Clock restarted from ~zero, not counting the stopped gap.
        self.assertLess(self.app._live_multi_status()["elapsed_seconds"], 5)

    def test_stop_all_resets_clock_and_clear_dashboard(self):
        ok, _msg, _r, _p = self._start(("facebook", "tiktok"))
        self.assertTrue(ok)
        self.app._LIVE_MULTI["started_at"] = time.time() - 346
        self.app._LIVE_MULTI["clock_started_at"] = time.time() - 346
        self.assertGreaterEqual(
            self.app._live_multi_status()["elapsed_seconds"], 340)
        ok, _msg = self.app._live_multi_clear()
        self.assertFalse(ok)  # still live: clear refused
        self.app._live_multi_stop_all()
        status = self.app._live_multi_status()
        self.assertEqual(status["elapsed_text"], "00:00:00")
        self.assertEqual(status["health_text"], "")
        ok, _msg = self.app._live_multi_clear()
        self.assertTrue(ok)
        self.assertEqual(self.app._live_multi_status()["dests"], [])

    def test_stopped_page_disables_restart_and_reply(self):
        self.app._live_multi_start(
            VIDEO_NAME, ["facebook", "youtube"], 60, True)
        self._login()
        html = self.client.get("/admin/social/live").get_data(as_text=True)
        self.assertIn("সব বন্ধ", html)
        self.assertNotIn("বন্ধ আছে</span>", html)
        self.assertIn("00:00:00", html)
        # Both restart buttons disabled, reply box + send disabled.
        self.assertEqual(html.count('class="retry-one" disabled'), 2)
        self.assertIn('id="replyText"', html)
        self.assertIn('id="replySendBtn" disabled', html)
        self.assertIn("clear_multi", html)

    def test_page_and_endpoints(self):
        self._login()
        page = self.client.get("/admin/social/live")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("মাল্টি লাইভ", html)
        self.assertIn("কোথায় কোথায় লাইভ যাবে", html)
        self.assertIn('name="destinations"', html)
        self.assertIn("আপলোড স্পিড", html)
        self.assertNotIn(DUMMY_KEY, html)
        # comments.json admin-only
        anon = self.app.app.test_client()
        self.assertEqual(
            anon.get("/admin/social/live/comments.json").status_code, 302)
        resp = self.client.get("/admin/social/live/comments.json")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("counts", resp.get_json())
        # reply needs CSRF
        resp = self.client.post("/admin/social/live/reply",
                                data={"target": "all", "text": "হ্যালো"})
        self.assertEqual(resp.status_code, 400)
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
        resp = self.client.post("/admin/social/live/reply", data={
            "csrf_token": csrf, "target": "all", "text": "হ্যালো"})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.get_json()["ok"])


if __name__ == "__main__":
    unittest.main()
