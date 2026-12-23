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
    def test_auto_refresh_stale_only(self):
        m=self.app
        with patch.object(m,"_insights_cache",return_value={"updated_at":9999999999}):
            self.assertFalse(m._insights_maybe_auto_refresh())
if __name__=="__main__": unittest.main()
