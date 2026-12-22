#!/usr/bin/env python3
"""TIKTOK_DRAFT_V1: inbox draft upload (mocked, no network)."""
import sys, tempfile, time, unittest
from pathlib import Path
from unittest import mock
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT))
import json
class FakeResponse:
    def __init__(self,status_code=200,json_data=None):
        self.status_code=status_code; self._json=json_data or {}; self.text=json.dumps(self._json)
    def json(self): return self._json

class TikTokDraftTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m; cls.app=m
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.video=Path(self.tmp.name)/"product_ad_x.mp4"
        self.video.write_bytes(b"x"*2048)
        self.acct={"id":"tiktok:1","platform":"tiktok","label":"Goince","access_token":"TT-DUMMY","expires_at":time.time()+3600}
    def tearDown(self): self.tmp.cleanup()
    def _run(self, mode="draft", status="SEND_TO_USER_INBOX", init_body=None):
        posts=[]; puts=[]
        def fake_post(url,headers=None,json=None,**kw):
            posts.append((url,json))
            if "inbox/video/init" in url or "publish/video/init" in url:
                return FakeResponse(200, init_body or {"data":{"publish_id":"P1","upload_url":"https://up.example/u?x=1"}})
            if "creator_info" in url: return FakeResponse(200,{"data":{"privacy_level_options":["PUBLIC_TO_EVERYONE"]}})
            if "status/fetch" in url: return FakeResponse(200,{"data":{"status":status,"share_url":"https://www.tiktok.com/@goince4/video/9"}})
            raise AssertionError(url)
        def fake_put(url,data=None,headers=None,**kw):
            puts.append((url,len(data or b""),headers)); return FakeResponse(201,{})
        with mock.patch.object(self.app.requests,"post",side_effect=fake_post), \
             mock.patch.object(self.app.requests,"put",side_effect=fake_put), \
             mock.patch("time.sleep",return_value=None):
            result=self.app._social_publish_one(self.acct,self.video,"cap",{},{"title":"T #tag","mode":mode})
        return result,posts,puts
    def test_draft_inbox_payload_and_wording(self):
        (ok,url,err,note,state),posts,puts=self._run()
        self.assertTrue(ok); self.assertEqual(state,"sent"); self.assertIsNone(url)
        init=[j for u,j in posts if "inbox/video/init" in u][0]
        self.assertNotIn("post_info",init)
        self.assertEqual(init["source_info"]["source"],"FILE_UPLOAD")
        self.assertEqual(init["source_info"]["video_size"],2048)
        self.assertEqual(len(puts),1)
        self.assertIn("TikTok inbox-এ draft গেছে",note)
        self.assertIn("ফোনে TikTok খুলে",note)
    def test_draft_failed_and_limit(self):
        (ok,url,err,note,state),_,_=self._run(status="FAILED")
        self.assertFalse(ok); self.assertIn("draft ব্যর্থ",err)
        body={"error":{"code":"spam_risk_too_many_pending_share","message":"too many"}}
        (ok,url,err,note,state),_,_=self._run(init_body=body)
        self.assertFalse(ok); self.assertIn("৫টা অপেক্ষমাণ draft",err)
    def test_direct_unchanged(self):
        (ok,url,err,note,state),posts,_=self._run(mode="direct",status="PUBLISH_COMPLETE")
        self.assertTrue(ok); self.assertIn("tiktok.com",url)
        self.assertTrue(any("publish/video/init" in u and "inbox" not in u for u,j in posts))
    def test_mode_default_and_scheduled_old_record(self):
        fields,err=self.app._social_fields_from_form({},"cap","")
        self.assertIsNone(err); self.assertEqual(fields["tt_mode"],"draft")
        fields,_=self.app._social_fields_from_form({"tt_mode":"direct"},"cap","")
        self.assertEqual(fields["tt_mode"],"direct")
        fields,_=self.app._social_fields_from_form({"tt_mode":"junk"},"cap","")
        self.assertEqual(fields["tt_mode"],"draft")
        meta=self.app._social_meta_for_post({},None,0,"frame",caption="cap")
        self.assertEqual(meta["tiktok"]["mode"],"draft")
    def test_bulk_mode_stored(self):
        created=[]
        with mock.patch.object(self.app,"_social_finished_videos",return_value=[{"name":"product_ad_"+"a"*32+".mp4","title":"T"}]), \
             mock.patch.object(self.app,"_social_account",return_value={"label":"Goince"}), \
             mock.patch.object(self.app,"_social_duplicate_posts",return_value=[]), \
             mock.patch.object(self.app.Path,"is_file",return_value=True), \
             mock.patch.object(self.app,"_schedule_create",side_effect=lambda *a,**k: created.append(a) or {"id":"1"}):
            out,err=self.app._schedule_bulk_create(["product_ad_"+"a"*32+".mp4"],["tiktok:1"],"cap","","2099-01-01","21:00",tt_mode="direct")
        self.assertIsNone(err); self.assertEqual(created[0][3]["tt_mode"],"direct")
    def test_ui_wording(self):
        post=(ROOT/"templates/admin_social_post.html").read_text()
        self.assertIn("Draft পাঠান (ফোনে পোস্ট করবেন) — সুপারিশ",post)
        self.assertIn("সরাসরি পোস্ট (audit ছাড়া private থাকবে)",post)
        self.assertIn("goince_tt_mode",post)
        brand=(ROOT/"templates/_social_brand.html").read_text()
        self.assertIn("TikTok inbox-এ draft গেছে — ফোনে পোস্ট করুন",brand)
if __name__=="__main__": unittest.main()
