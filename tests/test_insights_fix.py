#!/usr/bin/env python3
"""INSIGHTS_FIX_V1: reel ID extraction, views metric isolation,
reason surfacing, auto-refresh trigger. Mocked."""
import sys, unittest
from pathlib import Path
from unittest.mock import patch, MagicMock
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT))

class InsightsFixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m; cls.app=m
    def test_reel_id(self):
        f=self.app._social_result_remote_id
        self.assertEqual(f("facebook","https://facebook.com/reel/1758830595807451/"),"1758830595807451")
        self.assertEqual(f("facebook","https://www.facebook.com/watch?v=123456789"),"123456789")
        self.assertEqual(f("facebook","https://facebook.com/Goince/videos/987654321/"),"987654321")
    def test_views_metric_isolated_and_reason(self):
        m=self.app
        def fake_get(url,params=None,headers=None,timeout=None):
            r=MagicMock(); r.status_code=200
            if "video_insights" in url and params["metric"]=="total_video_views":
                r.json.return_value={"data":[{"name":"total_video_views","values":[{"value":154}]}]}
            elif "video_insights" in url:
                r.json.return_value={"error":{"message":"bad metric"}}
            else:
                r.json.return_value={"likes":{"summary":{"total_count":3}},"comments":{"summary":{"total_count":1}}}
            return r
        acct={"platform":"facebook","id":"facebook:1"}
        result={"platform_key":"facebook","url":"https://facebook.com/reel/1758830595807451/","remote_id":""}
        with patch.object(m,"_social_access_token",return_value=("tok","")), patch.object(m.requests,"get",side_effect=fake_get):
            stats,err=m._insights_fetch_one(acct,result,{})
        self.assertEqual(stats["views"],154); self.assertEqual(err,"")
    def test_views_missing_reason_not_silent(self):
        m=self.app
        def fake_get(url,params=None,headers=None,timeout=None):
            r=MagicMock(); r.status_code=400
            r.json.return_value={"error":{"message":"(#100) read_insights required"}} if "video_insights" in url else {"likes":{"summary":{"total_count":2}}}
            return r
        with patch.object(m,"_social_access_token",return_value=("tok","")), patch.object(m.requests,"get",side_effect=fake_get):
            stats,err=m._insights_fetch_one({"platform":"facebook"},{"platform_key":"facebook","url":"https://facebook.com/reel/123456789/"},{})
        self.assertIsNone(stats["views"]); self.assertIn("views পাওয়া যায়নি",err)
    def test_read_insights_in_guide_scope_and_permissions(self):
        # READ_INSIGHTS_GUIDE_V1: token guide must ask for it, or
        # future tokens keep arriving without views access.
        guide = (ROOT / "templates" / "admin_social.html").read_text(encoding="utf-8")
        self.assertGreaterEqual(guide.count("read_insights"), 2)
        self.assertIn("pages_show_list, pages_read_engagement, pages_manage_posts, read_insights", guide)
        self.assertIn("read_insights", self.app._SOCIAL_FB_TOKEN_PERMISSIONS)
        with self.app.app.test_request_context():
            url = self.app._social_auth_url("facebook", {"client_id": "cid"}, "state1")
        self.assertIn("read_insights", url)
    def _paste_with_granted(self, granted):
        m = self.app
        def fake_get(url, params=None, timeout=None):
            r = MagicMock(); r.status_code = 200
            if url.endswith("/me/accounts"):
                r.json.return_value = {"data": [{"id": "111", "name": "Goince",
                                                 "access_token": "PAGE-DUMMY"}]}
            elif url.endswith("/111"):
                r.json.return_value = {"id": "111", "name": "Goince"}
            else:
                r.json.return_value = {"id": "USER1", "name": "Donal"}
            return r
        with patch.object(m, "_social_client", return_value={}), \
             patch.object(m, "_social_fb_token_permissions", return_value=(set(granted), None)), \
             patch.object(m, "_social_fb_debug_token", return_value=None), \
             patch.object(m, "_social_facebook_long_lived",
                          return_value=("LONG-DUMMY", None, True, "")), \
             patch.object(m, "_social_fb_page_picture", return_value=""), \
             patch.object(m, "_social_load", return_value={"accounts": []}), \
             patch.object(m, "_social_save_accounts", return_value=1), \
             patch.object(m, "_social_account", return_value=None), \
             patch.object(m.requests, "get", side_effect=fake_get):
            return m._social_fb_paste("USER-DUMMY")
    def test_paste_without_read_insights_warns_but_saves(self):
        kind, _payload, msg = self._paste_with_granted(
            ["pages_show_list", "pages_read_engagement", "pages_manage_posts"])
        self.assertEqual(kind, "saved")  # posting still works, not refused
        self.assertIn("read_insights অনুমতি দেখা যাচ্ছে না", msg)
        self.assertIn("views সংখ্যা আসবে না", msg)
    def test_paste_with_read_insights_no_warning(self):
        kind, _payload, msg = self._paste_with_granted(
            ["pages_show_list", "pages_read_engagement",
             "pages_manage_posts", "read_insights"])
        self.assertEqual(kind, "saved")
        self.assertNotIn("read_insights অনুমতি দেখা যাচ্ছে না", msg)
    def test_auto_refresh_stale_only(self):
        m=self.app
        with patch.object(m,"_insights_cache",return_value={"updated_at":9999999999}):
            self.assertFalse(m._insights_maybe_auto_refresh())
if __name__=="__main__": unittest.main()

class FbViewsFallbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m; cls.app=m
    def _run(self, responder):
        m=self.app
        def fake_get(url,params=None,headers=None,timeout=None):
            r=MagicMock(); r.status_code=200; r.json.return_value=responder(url,params or {})
            return r
        with patch.object(m,"_social_access_token",return_value=("tok","")), patch.object(m.requests,"get",side_effect=fake_get):
            return m._insights_fetch_one({"platform":"facebook"},{"platform_key":"facebook","url":"https://facebook.com/reel/123456789/"},{})
    def test_code1_then_reel_metric(self):
        def resp(url,p):
            if p.get("metric")=="total_video_views": return {"error":{"message":"An unknown error occurred","code":1}}
            if p.get("metric")=="blue_reels_play_count": return {"data":[{"name":"blue_reels_play_count","values":[{"value":321}]}]}
            return {"likes":{"summary":{"total_count":1}}}
        stats,err=self._run(resp); self.assertEqual(stats["views"],321); self.assertEqual(err,"")
    def test_all_fail_shows_each_error(self):
        def resp(url,p):
            if "insights" in url: return {"error":{"message":"boom "+str(p.get("metric")),"code":1}}
            return {"likes":{"summary":{"total_count":1}}}
        stats,err=self._run(resp); self.assertIsNone(stats["views"])
        self.assertIn("total_video_views",err); self.assertIn("post_media_view",err)
