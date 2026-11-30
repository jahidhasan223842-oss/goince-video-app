# AI Product Video Studio — Feature Map

1. **API Usage & Cost Dashboard** — tracks app-observed provider calls, success/failure, input characters, elapsed time and an optional configurable cost estimate.
2. **Smart API Fallback** — configurable `SCRIPT_API_ORDER` and `AD_TTS_ORDER` for Auto; an explicitly selected provider does not silently fall back.
3. **Script Editor** — edit the five generated scenes on the main result, then regenerate the video from the edits.
4. **Voice Preview Studio** — synthesize a short sample from Admin Voice Settings and play it back.
5. **Video Designer** — Admin settings for 9:16/1:1/16:9, 540/720/1080 output size, 24/30 FPS, blurred/black background and BGM volume.
6. **Product Image Manager** — choose a product photo in the result gallery and browse/reuse images from recent job history in Admin.
7. **Video Library & Job History** — list/download/delete rendered MP4s and retain the latest 200 job summaries locally.
8. **Batch Video Generator** — queue 1–10 public product URLs and process them sequentially.
9. **API Health Monitor** — manually test supported Script and Voice providers; tests make live provider calls.
10. **Automatic Backup & Recovery** — backup sensitive local config on save/restore changes, create explicit snapshots, and restore selected snapshots.

Separate Admin pages: Dashboard, API Management, Script Settings, Voice Settings, API Usage, Video Library, Product Images, Batch Generator, API Test, Jobs & Logs, Video Profile, Backup & Restore, Security.

**Important limits:** provider cost is an estimate, not official billing; Custom API data is not a universal plugin system; renderer controls are the settings currently connected to the actual FFmpeg/Pillow code.

## API quota visibility and reset timers
- The `/admin/usage` page records timestamped, app-observed script/voice request text characters and call counts. Historical aggregate counts without timestamps cannot be reconstructed into daily/monthly usage; daily/monthly history starts when this feature is installed.
- Admin-configured daily/monthly character and request caps are local safety caps, not the provider's official quotas. A value of `0` leaves that app cap unset.
- Provider response rate-limit headers and `Retry-After` are captured. When a provider supplies no reset metadata, any 60-second timer is explicitly labelled estimated. Gemini daily quota error responses mentioning per-day quotas use midnight Pacific as the expected reset only when that quota is indicated. ElevenLabs and OpenRouter quota-reset metadata are queried when their APIs expose it.
- The refresh button reads ElevenLabs subscription character usage/limit/next reset and OpenRouter current-key usage/spending limit where authorized. Gemini/Groq/Cerebras/Google Cloud quotas are usually account/project/model-specific and may need the provider console; this app does not invent a universal provider quota.
- Script character counts are prompt/input text sent by this app; Voice counts are narration text sent. They are observed characters, not exact billable tokens or official billing records. Costs shown are estimates from Admin-configured per-1K-character rates.
- Quota state lives in `.api_quotas.json` with restrictive file permissions; reset timers use the server's local timezone except provider-specific resets that are explicitly labelled.
- Offline tests: `python tests/smoke_test.py` and `python tests/test_api_quotas.py`. The latter tests app-local caps, observed usage, and countdown behaviour without calling any provider.


## Quota Monitor v3 add-on
- Provider status is shown separately for Script and Voice; exact official usage/limits are used where a provider exposes them (ElevenLabs subscription and OpenRouter key usage).
- Groq and any compatible provider that returns numeric `x-ratelimit-*` headers show last-response limit/remaining/reset windows. This is a last-response snapshot, not a full billing ledger.
- HTTP 429 is distinguished from explicit daily/credit quota exhaustion wherever the provider error text makes that distinction. Reset/retry countdowns label provider-provided versus estimated times.
- Alerts default to 80%, configurable from 50–99%, and appear on Admin → API Usage; critical quota/app-cap states are marked separately. While this page is open, it checks quota endpoints where available every 5 minutes and reloads when status/alert or observed quota percentage changes.
- Auto Script/Voice mode continues to use its configured fallback order after a provider cooldown/local cap/error. A manually selected provider does not silently switch.
- Provider keys/quota secrets are never shown in the dashboard/status endpoint.
