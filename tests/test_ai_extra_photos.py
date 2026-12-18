"""AI_EXTRA_PHOTOS_V1 tests: Gemini extra photos of the same product.

Offline only — every Gemini HTTP response is MOCKED (the VM cannot
reach Google APIs; no live result is faked). Proves:
- request shape: reference image + prompt, key in the
  x-goog-api-key header (never the URL), gemini-2.5-flash-image,
- the 3-photo flow (angle / lifestyle / close-up), partial success,
- no-key and quota/API-error Bangla messages,
- keep/remove ids, product-link mismatch refusal, traversal refusal,
- kept photos join the gallery pool (shuffle/cycling plan),
- no AI photos = unchanged gallery plan,
- route flow (generate -> preview -> remove) and the generate-page
  button/help text, plain-form + async-API id plumbing.
"""
import base64
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

URL = "https://example.com/product/chopper"


def _jpeg_bytes(size=(600, 800), colour=(40, 160, 90)):
    from PIL import Image
    buffer = io.BytesIO()
    Image.new("RGB", size, colour).save(buffer, format="JPEG")
    return buffer.getvalue()


def _reference_image():
    from PIL import Image
    return Image.new("RGB", (500, 500), (200, 180, 40))


class _FakeResponse:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload or {}
        self.text = text
        self.headers = {}

    def json(self):
        return self._payload


def _image_response(colour=(40, 160, 90)):
    return _FakeResponse(200, {
        "candidates": [{"content": {"parts": [
            {"text": "here"},
            {"inline_data": {
                "mime_type": "image/jpeg",
                "data": base64.b64encode(
                    _jpeg_bytes(colour=colour)).decode("ascii")}},
        ]}}],
    })


class AiExtraPhotoBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as m
        cls.m = m
        cls.client = m.app.test_client()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.photo_dir = Path(self.tmp.name) / "ai_photos"
        self.photo_dir.mkdir(parents=True)
        patcher = mock.patch.object(
            self.m, "_ai_photo_dir", lambda: self.photo_dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Isolate key handling from any real saved keys / .env.
        patcher = mock.patch.object(
            self.m, "_load_app_env", lambda: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ,
                              {"GEMINI_API_KEY": "dummy-test-key"})
        env.start()
        self.addCleanup(env.stop)

    def _login(self):
        with self.client.session_transaction() as session:
            session["admin_logged_in"] = True
            session["_admin_csrf"] = "test-csrf"
        return "test-csrf"


class AiExtraPhotoGenerationTests(AiExtraPhotoBase):
    def test_request_shape_image_prompt_and_key_header(self):
        captured = {}

        def fake_post(url, headers=None, json=None, timeout=None):
            captured.update(url=url, headers=headers, json=json,
                            timeout=timeout)
            return _image_response()

        out = Path(self.tmp.name) / "one.jpg"
        with mock.patch.object(self.m.requests, "post",
                               side_effect=fake_post):
            result = self.m._generate_ai_extra_photo(
                _reference_image(),
                self.m._ai_extra_photo_prompts("Chopper")[0], out)
        self.assertEqual(result, out)
        self.assertIn("gemini-2.5-flash-image:generateContent",
                      captured["url"])
        self.assertNotIn("dummy-test-key", captured["url"])
        self.assertEqual(captured["headers"]["x-goog-api-key"],
                         "dummy-test-key")
        parts = captured["json"]["contents"][0]["parts"]
        self.assertIn("SAME product", parts[0]["text"])
        self.assertIn("No text", parts[0]["text"])
        self.assertEqual(parts[1]["inline_data"]["mime_type"],
                         "image/jpeg")
        decoded = base64.b64decode(parts[1]["inline_data"]["data"])
        self.assertTrue(decoded.startswith(b"\xff\xd8"))  # real JPEG
        from PIL import Image
        with Image.open(out) as generated:
            self.assertGreaterEqual(generated.width, 256)

    def test_three_prompts_and_labels(self):
        prompts = self.m._ai_extra_photo_prompts("Chopper")
        self.assertEqual(len(prompts), 3)
        self.assertIn("different", prompts[0])
        self.assertIn("home setting", prompts[1])
        self.assertIn("close-up", prompts[2])
        for prompt in prompts:
            self.assertIn("same product", prompt.lower())
            self.assertIn("watermark", prompt.lower())
        self.assertEqual(len(self.m.AI_EXTRA_PHOTO_LABELS), 3)

    def test_three_photo_flow_stores_files_and_meta(self):
        colours = [(200, 40, 40), (40, 200, 40), (40, 40, 200)]
        with mock.patch.object(
                self.m.requests, "post",
                side_effect=[_image_response(c) for c in colours]):
            photos, warning = self.m._generate_ai_extra_photos(
                {"title": "Chopper", "url": URL}, _reference_image())
        self.assertEqual(warning, "")
        self.assertEqual(len(photos), 3)
        self.assertEqual([p["label"] for p in photos],
                         list(self.m.AI_EXTRA_PHOTO_LABELS))
        for photo in photos:
            self.assertTrue(Path(photo["path"]).is_file())
            meta = json.loads(
                self.m._ai_photo_meta_path(photo["id"]).read_text(
                    encoding="utf-8"))
            self.assertEqual(meta["source_url"], URL)

    def test_partial_success_keeps_working_photos_with_warning(self):
        with mock.patch.object(
                self.m.requests, "post",
                side_effect=[_image_response(),
                             _FakeResponse(500, text="boom"),
                             _image_response()]):
            photos, warning = self.m._generate_ai_extra_photos(
                {"title": "Chopper", "url": URL}, _reference_image())
        self.assertEqual(len(photos), 2)
        self.assertIn("৩টার মধ্যে ২টা", warning)

    def test_no_key_bangla_message_and_no_api_call(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_API_KEY", None)
            with mock.patch.object(self.m.requests, "post") as post:
                with self.assertRaises(RuntimeError) as ctx:
                    self.m._generate_ai_extra_photos(
                        {"title": "Chopper", "url": URL},
                        _reference_image())
        self.assertIn("API সেটিংস", str(ctx.exception))
        self.assertIn("ভিডিও তৈরি হবে", str(ctx.exception))
        post.assert_not_called()

    def test_quota_and_api_error_messages(self):
        out = Path(self.tmp.name) / "x.jpg"
        with mock.patch.object(self.m.requests, "post",
                               return_value=_FakeResponse(429)):
            with self.assertRaises(RuntimeError) as ctx:
                self.m._generate_ai_extra_photo(
                    _reference_image(), "p", out)
        self.assertIn("quota", str(ctx.exception))
        with mock.patch.object(self.m.requests, "post",
                               return_value=_FakeResponse(403)):
            with self.assertRaises(RuntimeError) as ctx:
                self.m._generate_ai_extra_photo(
                    _reference_image(), "p", out)
        self.assertIn("API সেটিংস", str(ctx.exception))
        with mock.patch.object(
                self.m.requests, "post",
                side_effect=self.m.requests.ConnectionError("down")):
            with self.assertRaises(RuntimeError) as ctx:
                self.m._generate_ai_extra_photo(
                    _reference_image(), "p", out)
        self.assertIn("ইন্টারনেট", str(ctx.exception))
        self.assertFalse(out.exists())

    def test_non_image_payload_refused(self):
        bad = _FakeResponse(200, {"candidates": [{"content": {
            "parts": [{"inline_data": {
                "mime_type": "image/png",
                "data": base64.b64encode(b"not an image").decode()}}]}}]})
        out = Path(self.tmp.name) / "bad.jpg"
        with mock.patch.object(self.m.requests, "post",
                               return_value=bad):
            with self.assertRaises(RuntimeError):
                self.m._generate_ai_extra_photo(
                    _reference_image(), "p", out)
        self.assertFalse(out.exists())
        self.assertEqual(list(self.photo_dir.iterdir()), [])


class AiExtraPhotoPoolTests(AiExtraPhotoBase):
    def _store(self, photo_id, source_url=URL, colour=(10, 20, 30)):
        path = self.photo_dir / (photo_id + ".jpg")
        path.write_bytes(_jpeg_bytes(colour=colour))
        self.m._ai_photo_meta_path(photo_id).write_text(
            json.dumps({"source_url": source_url}), encoding="utf-8")
        return path

    def test_parse_ids_dedupes_and_caps_at_three(self):
        ids = ["a" * 32, "b" * 32, "a" * 32, "c" * 32, "d" * 32]
        self.assertEqual(
            self.m._parse_ai_extra_photo_ids(",".join(ids)),
            ["a" * 32, "b" * 32, "c" * 32])
        self.assertEqual(self.m._parse_ai_extra_photo_ids(ids[:2]),
                         ids[:2])
        self.assertEqual(self.m._parse_ai_extra_photo_ids(""), [])
        self.assertEqual(self.m._parse_ai_extra_photo_ids(None), [])

    def test_resolve_load_and_remove(self):
        photo_id = "a" * 32
        self._store(photo_id)
        paths = self.m._resolve_ai_extra_photo_paths(photo_id, URL)
        self.assertEqual(len(paths), 1)
        images = self.m._load_ai_extra_photo_images(photo_id, URL)
        self.assertEqual(len(images), 1)
        self.assertTrue(self.m._ai_photo_delete(photo_id))
        self.assertIsNone(self.m._ai_photo_path(photo_id))
        with self.assertRaises(RuntimeError):
            self.m._resolve_ai_extra_photo_paths(photo_id, URL)

    def test_other_product_photos_refused_and_traversal_blocked(self):
        photo_id = "b" * 32
        self._store(photo_id, source_url="https://example.com/other")
        with self.assertRaises(RuntimeError) as ctx:
            self.m._resolve_ai_extra_photo_paths(photo_id, URL)
        self.assertIn("অন্য প্রোডাক্ট", str(ctx.exception))
        self.assertIsNone(self.m._ai_photo_path("../../etc/passwd"))
        self.assertIsNone(self.m._ai_photo_path("not-hex"))

    def test_kept_photos_join_gallery_pool_shuffle_plan(self):
        ids = []
        for index, char in enumerate("abc"):
            photo_id = char * 32
            self._store(photo_id, colour=(index * 60, 30, 30))
            ids.append(photo_id)
        ai_images = self.m._load_ai_extra_photo_images(ids, URL)
        originals = [object() for _ in range(4)]
        pool = originals + ai_images
        plan = self.m._gallery_visual_plan(
            pool, [6.0] * 5, photo_interval=1.0, seed=3)
        shown = {id(image) for image, _scene, _dur in plan}
        # Enough slots: every AI photo appears in the rotation.
        for image in ai_images:
            self.assertIn(id(image), shown)
        # Narration-locked total is unchanged by the bigger pool.
        self.assertAlmostEqual(
            sum(dur for _i, _s, dur in plan), 30.0)

    def test_no_ai_photos_plan_unchanged(self):
        self.assertEqual(self.m._load_ai_extra_photo_images("", URL), [])
        self.assertEqual(self.m._load_ai_extra_photo_images(None), [])
        originals = [f"P{i}" for i in range(6)]
        before = self.m._gallery_visual_plan(
            originals, [3.0] * 5, photo_interval=1.5, seed=3)
        after = self.m._gallery_visual_plan(
            originals + self.m._load_ai_extra_photo_images("", URL),
            [3.0] * 5, photo_interval=1.5, seed=3)
        self.assertEqual(before, after)


class AiExtraPhotoRouteTests(AiExtraPhotoBase):
    def _mock_product(self):
        return mock.patch.object(
            self.m, "fetch_product",
            return_value={"title": "Chopper", "url": URL,
                          "image": "https://example.com/x.jpg",
                          "images": ["https://example.com/x.jpg"]})

    def test_route_generate_preview_remove_and_page_ui(self):
        csrf = self._login()
        with mock.patch.object(self.m, "_check_public_url",
                               lambda url: None), \
                self._mock_product(), \
                mock.patch.object(
                    self.m, "_download_ad_product_images",
                    return_value=[_reference_image()]), \
                mock.patch.object(
                    self.m.requests, "post",
                    side_effect=[_image_response()] * 3):
            resp = self.client.post("/api/ai-extra-photos", data={
                "csrf_token": csrf, "url": URL})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        data = resp.get_json()
        self.assertEqual(len(data["photos"]), 3)
        self.assertEqual(data["warning"], "")
        first = data["photos"][0]
        self.assertIn("/ai-photo/", first["preview_url"])
        preview = self.client.get(first["preview_url"])
        self.assertEqual(preview.status_code, 200)
        removed = self.client.post(
            "/api/ai-extra-photos/" + first["id"] + "/remove",
            data={"csrf_token": csrf})
        self.assertEqual(removed.status_code, 200)
        self.assertIsNone(self.m._ai_photo_path(first["id"]))
        page = self.client.get("/admin/generate")
        self.assertEqual(page.status_code, 200)
        text = page.get_data(as_text=True)
        self.assertIn("AI দিয়ে ৩টা বাড়তি ছবি", text)
        self.assertIn("চেহারা একটু বদলাতে পারে", text)
        self.assertIn('name="ai_extra_photo_ids"', text)
        self.assertIn("collectAiExtraPhotos", text)
        self.assertIn("আবার বানান", text)

    def test_route_no_key_message(self):
        csrf = self._login()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_API_KEY", None)
            with mock.patch.object(self.m, "_check_public_url",
                                   lambda url: None), \
                    mock.patch.object(self.m, "fetch_product") as fetch:
                resp = self.client.post("/api/ai-extra-photos", data={
                    "csrf_token": csrf, "url": URL})
        self.assertEqual(resp.status_code, 400)
        data = resp.get_json()
        self.assertEqual(data.get("code"), "no_key")
        self.assertIn("API সেটিংস", data["error"])
        fetch.assert_not_called()

    def test_route_quota_error_is_honest_bangla(self):
        csrf = self._login()
        with mock.patch.object(self.m, "_check_public_url",
                               lambda url: None), \
                self._mock_product(), \
                mock.patch.object(
                    self.m, "_download_ad_product_images",
                    return_value=[_reference_image()]), \
                mock.patch.object(self.m.requests, "post",
                                  return_value=_FakeResponse(429)):
            resp = self.client.post("/api/ai-extra-photos", data={
                "csrf_token": csrf, "url": URL})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("quota", resp.get_json()["error"])

    def test_route_requires_csrf_and_url(self):
        self._login()
        resp = self.client.post("/api/ai-extra-photos",
                                data={"url": URL})
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post("/api/ai-extra-photos", data={
            "csrf_token": "test-csrf", "url": ""})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("প্রোডাক্ট লিংক", resp.get_json()["error"])

    def _store_kept(self, source_url=URL):
        photo_id = "e" * 32
        (self.photo_dir / (photo_id + ".jpg")).write_bytes(_jpeg_bytes())
        self.m._ai_photo_meta_path(photo_id).write_text(
            json.dumps({"source_url": source_url}), encoding="utf-8")
        return photo_id

    def test_plain_form_passes_kept_ids_to_make_video(self):
        csrf = self._login()
        photo_id = self._store_kept()
        captured = {}

        def fake_make_video(product, scenes, **kwargs):
            captured.update(kwargs)
            return "dummy.mp4"

        form = {"csrf_token": csrf, "url": URL,
                "ai_extra_photo_ids": photo_id}
        for label in ("HOOK", "PRODUCT", "DETAILS", "PRICE", "CTA"):
            form["manual-scene-" + label] = "কথা"
        with self._mock_product(), \
                mock.patch.object(self.m, "make_video",
                                  side_effect=fake_make_video):
            resp = self.client.post("/admin/generate", data=form,
                                    follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(captured.get("ai_extra_photos"), [photo_id])

    def test_async_api_passes_kept_ids_and_refuses_mismatch(self):
        self._login()
        photo_id = self._store_kept()
        scenes = [{"label": label, "text": "কথা"}
                  for label in ("HOOK", "PRODUCT", "DETAILS",
                                "PRICE", "CTA")]
        captured = {}

        class FakeThread:
            def __init__(self, target=None, args=(), kwargs=None,
                         daemon=None):
                captured["kwargs"] = kwargs or {}

            def start(self):
                pass

        with mock.patch.object(self.m, "_check_public_url",
                               lambda url: None), \
                mock.patch.object(self.m.threading, "Thread",
                                  FakeThread):
            resp = self.client.post("/api/ad-generate", json={
                "url": URL, "edited_scenes": scenes,
                "ai_extra_photo_ids": [photo_id]})
            self.assertEqual(resp.status_code, 202,
                             resp.get_data(as_text=True))
            self.assertEqual(
                captured["kwargs"].get("ai_extra_photos"), [photo_id])
            other_id = "f" * 32
            (self.photo_dir / (other_id + ".jpg")).write_bytes(
                _jpeg_bytes())
            self.m._ai_photo_meta_path(other_id).write_text(
                json.dumps({"source_url": "https://example.com/other"}),
                encoding="utf-8")
            resp = self.client.post("/api/ad-generate", json={
                "url": URL, "edited_scenes": scenes,
                "ai_extra_photo_ids": [other_id]})
            self.assertEqual(resp.status_code, 400)
            self.assertIn("অন্য প্রোডাক্ট", resp.get_json()["error"])


if __name__ == "__main__":
    unittest.main()
