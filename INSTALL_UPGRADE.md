# Safe Upgrade — AI Product Video Studio

This package is built from the user-provided `ai-video-source.zip` baseline, with the requested feature set layered on top. It is designed to replace the current code/templates without deleting the current project folder.

## Install (preserves secrets and generated videos)

1. Download and extract this ZIP into a temporary folder, e.g. `~/Downloads/ai-video-studio-complete-v2`.
2. Run the installer with your current project path:

   ```bash
   bash ~/Downloads/ai-video-studio-complete-v2/install_upgrade.sh /mnt/data3/Ai-Video
   ```

   If you extracted the ZIP elsewhere, use that path instead.
3. After `SUCCESS`, run:

   ```bash
   cd /mnt/data3/Ai-Video
   source .venv/bin/activate
   pip install -r requirements.txt
   python -m py_compile app.py
   python tests/smoke_test.py
   ./run.sh
   ```

4. Open `http://127.0.0.1:8787/admin/control`, test one script API, one voice API, a preview, then generate one test video before using batch generation.

The installer makes a timestamped backup under `.upgrade-backups/` before replacing code/templates and restores the backed-up files if Python/template smoke checks fail. It intentionally does not overwrite `.env`, `.api_keys.json`, `.admin_auth.json`, `.admin_secret_key`, `.admin_settings.json`, `google-cloud-tts-sa.json`, `.api_usage.json`, `.video_jobs.json`, `output/`, `assets/`, or `job_state/`. It merges `.gitignore` entries rather than erasing custom ignore rules.

## Features and limits

1. **API Usage & Cost Dashboard:** tracks app-observed requests, success/failure, character counts and elapsed time. Cost is an estimate from configurable per-1K-character rates, not the provider's official billing ledger.
2. **Smart API Fallback:** separate configurable Script and Voice orders for Auto mode. An explicitly selected provider does not silently switch to another provider.
3. **Script Editor:** edit the five scenes on the main product result and regenerate the video using those edits.
4. **Voice Preview:** create and listen to a short sample from Admin Voice Settings; this can consume API quota.
5. **Video Designer:** settings for aspect ratio, resolution, FPS, background mode and background-music volume are connected to rendering.
6. **Product Image Manager:** choose images in the main result and reuse image candidates from recent jobs in Admin.
7. **Video Library & Job History:** list/download/delete output MP4s and persist a bounded list of recent job summaries.
8. **Batch Generator:** queue 1–10 public product URLs and process them sequentially in a batch.
9. **API Health Test:** sends small live requests for supported Script and Voice providers. Tests may use provider quota.
10. **Backup & Recovery:** local permission-restricted snapshots for settings, API keys, Google service-account JSON and usage counters; restore validates the selected backup.

A Custom API entry stores its name, key and Script/Voice label but does not magically implement a new vendor protocol. Integration code is required before an unknown provider can generate scripts or voice. Keep `.admin_backups/` private because key backups can contain secrets. Do not expose Flask's development server to the public internet.
