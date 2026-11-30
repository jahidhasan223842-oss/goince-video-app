# Quota Monitor v3 — behavior

## Dashboard
Open **Admin → API Usage** (`/admin/usage`). Each provider is listed independently: Gemini Script, Groq Script, OpenRouter Script, Cerebras Script, Gemini TTS, Google Cloud TTS, ElevenLabs Voice and Edge TTS.

## Status meaning
- **LIMIT শেষ**: the provider reported a quota/credit exhaustion or a provider usage endpoint reported zero remaining/100% used.
- **HTTP 429 / rate limit**: the provider returned 429, but the error did not clearly establish that a daily quota was exhausted. This may be a per-minute/token limit.
- **App cap শেষ**: one of the configured local app caps was reached; it does not prove provider quota exhaustion.
- **Near limit / warning**: provider-reported quota usage or an app-configured local cap reached the alert threshold.
- **Exact quota unavailable/manual**: no exact remaining account quota has been exposed by the available provider endpoint yet. The row links to official quota documentation/console.

## Data sources
- ElevenLabs: subscription endpoint fields including character count and character limit; a reset time is shown only if the endpoint returns one.
- OpenRouter: current-key usage, daily/monthly usage, key spending limit, remaining amount and reset cadence where returned.
- Groq and compatible numeric `x-ratelimit-*` responses: effective limit/remaining/reset values from the most recent API response. These can be model/org-specific and are not a lifetime billing report.
- Gemini: limit errors and any available retry/reset metadata are retained; exact account/model remaining counts cannot generally be pulled from a generic API key endpoint. AI Studio shows the active limits.
- Google Cloud TTS: project quotas are managed through Google Cloud Console; exact account/project usage is not assumed from published defaults.
- Edge TTS: no API-key quota endpoint.

## Alerts and fallback
Warning threshold defaults to 80% and can be set to 50–99%. Warnings/critical states show on the Admin page. If that page is open, official usage endpoints where available are checked every five minutes; the page reloads only when quota/alert state changes. The refresh/poll does not generate script or audio. In Auto mode, cooldown/local-cap/API failures are handled through existing Script/Voice fallback orders. An explicitly selected provider will not silently switch.

## Local limits versus provider limits
The editable daily/monthly character/request caps remain app-level guardrails. Local usage history starts from this feature's event history; older totals without timestamps cannot be divided into prior days/months. Text character counts are not exact token counts.

## Offline validation
`python -m py_compile app.py`, `python tests/smoke_test.py`, and `python tests/test_api_quotas.py` are local tests and make no live provider API calls. Live account endpoints were not called as part of package testing.
