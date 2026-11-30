# AI Product Video Studio — Quota Monitor v3

Local Flask app for Bengali product-video generation with Script/Voice providers and Admin tools. This upgrade adds per-provider quota status, response-header monitoring, reset/retry countdowns, warning/critical alerts, and a 5-minute admin-page status refresh.

## Video size (new)
Pick the size on the main page — Reels 9:16 (1080×1920), Facebook Feed 1:1 (1080×1080), Facebook Feed 4:5 (864×1080), Website 16:9 (1280×720). The scene artwork is drawn on a canvas with the same aspect ratio, so the output is never centre-cropped. (`VIDEO_SIZE_PRESETS` in app.py; the old `VIDEO_ASPECT_RATIO` / `VIDEO_RESOLUTION` admin settings still work as fallback.)

## What you need to make a video
- Python 3 + `./run.sh` (creates `.venv`, installs requirements) · FFmpeg + ffprobe on PATH · Playwright Chromium (`.venv/bin/playwright install chromium`) for JS-heavy product pages · Internet (Edge TTS calls Microsoft's servers).
- Script: one AI key (Gemini free tier, Groq, OpenRouter or Cerebras) in Admin → API Management — or write the 5 scenes by hand. The "✨ AI দিয়ে স্ক্রিপ্ট লেখান" button on the generate page fills the 5 scene boxes with AI and lets you edit them first.
- Voice is free by default (Edge TTS, no key). Bangla captions use the OFL fonts bundled in `assets/fonts/` — no system font install needed.

## Voice — free by default (new)
Bangla voice-over uses free Microsoft Edge TTS (no API key): female `bn-BD-NabanitaNeural` (Nabanita) or male `bn-BD-PradeepNeural` (Pradeep), selectable on the main page. Auto mode now tries Edge first, then Vexyl / Gemini / Google Cloud / ElevenLabs if they are configured. Test it with `python3 test_voice.py edge "বাংলা লেখা"` or `python3 voice_check.py`.

- Safe installer: `bash install_upgrade.sh /mnt/data3/Ai-Video`
- Offline tests: `python tests/smoke_test.py` and `python tests/test_api_quotas.py`
- The installer creates a timestamped backup and preserves `.env`, API keys, admin credentials, Google Cloud credentials, history, assets and generated videos.
- Never share `.env`, `.api_keys.json`, `.admin_auth.json`, `.admin_secret_key`, Google Cloud service-account JSON or `.admin_backups/`.

See `QUOTA_MONITOR_V3.md`, `ADMIN_FEATURES.md` and `INSTALL_UPGRADE.md` for behavior, limitations and installation steps.
