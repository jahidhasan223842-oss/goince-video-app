# Ai-Video — Audit & Fixes (2026-11-30)

Source reviewed: `src/Ai-Video/` — clean extraction of donal's Drive zip
(`Ai-Video/app.py`, 1.33 GB zip, 58,951 files in the original archive; the
extracted copy here contains only the app code — no `.env`, no `.api_keys.json`,
no admin keys, no `.git`, no backup files). No secret values were opened or
copied. The app was **never executed**; all checks below are static
(`py_compile`, `grep`, AST inspection, offline test scripts).

## 1. What the app does (end-to-end)

**Stack:** Python + Flask (local web app), Pillow (scene artwork),
FFmpeg (video assembly), Playwright (scrapes JS product pages), plus
cloud APIs for script + voice. Run with `./run.sh` → `python app.py`.

**Flow:**
1. User pastes a product URL on the home page (`templates/index.html`).
2. `fetch_product()` scrapes the page (static HTML first, Playwright-rendered
   page as fallback) for title, description, price, images. Price is taken
   from meta tags / page text — never invented at this stage.
3. `make_script()` asks an AI script provider (Gemini → Groq → OpenRouter →
   Cerebras, first configured key wins) for exactly 5 scenes —
   HOOK / PRODUCT / DETAILS / PRICE / CTA — as JSON, fact-grounded in the
   scraped facts. Or the user writes the 5 scenes manually in the page
   (manual script = the only fully-free script path; AI script needs a key).
4. `make_video()` builds one master Bangla narration MP3 (`_VoiceSession`),
   renders each scene as a still image with Pillow
   (`_render_premium_commercial_layers`), animates stills with FFmpeg
   (zoom/pan + optional NiftyVid / Gemini / Cloudflare AI motion clips),
   mixes in optional BGM with voice ducking, and outputs an MP4 to `output/`.
   Video length is locked to the narration length.
5. Admin panel (`/admin/*`, login-gated) holds API keys, quotas/usage,
   script & voice settings, video settings, batch jobs, library, image
   manager, backups, security. 27 Flask routes in `app.py`.

**Extra services:** `services/vexyl-tts/` is a separate Parler-TTS server
(GPU, WebSocket) — a self-hosted voice engine. Its `_synthesize_sync`
falls back to Edge TTS when the local model is unavailable. It is **not**
needed for the free path and is not started by `run.sh`.

## 2. Video size — verdict: BROKEN for anything except 9:16 (now fixed)

**What existed:** size was only an admin setting — env vars
`VIDEO_ASPECT_RATIO` (default `9:16`) + `VIDEO_RESOLUTION` (540/720/1080),
editable in Admin → Video Profile. The main page had **no size choice**,
and `/api/ad-generate` accepted no size parameter.

**The bug:** `make_video()` computed the correct final `target_w/h` for
1:1 / 4:5 / 16:9, but every scene was drawn at a hardcoded **720×1280**
(`_render_premium_commercial_layers` L2681, `_render_ai_scene_with_caption_v1`
L3293, AI-image `ImageOps.fit(720,1280)` L3204/L3280, and a dead `W, H = 720, 1280`
in `make_video` itself). The final FFmpeg pass then did
`scale=…:force_original_aspect_ratio=increase,crop=target` — so a 16:9 or
1:1 output was a centre-crop of a vertical frame: product photo and captions
cut off at the sides/top. Output dimensions were right; the content was wrong.

**Fix (implemented):**
- `app.py` L3682 — new `VIDEO_SIZE_PRESETS` dict:
  - `reels` — 9:16, 1080×1920 (Facebook Reels / TikTok / Shorts)
  - `feed_square` — 1:1, 1080×1080 (Facebook/Instagram feed)
  - `feed_vertical` — 4:5, 864×1080 (Facebook feed vertical)
  - `website` — 16:9, 1280×720 (goince.com product page)
- `app.py` L3717 — new `_resolve_video_size(video_size)`: preset → aspect +
  resolution → `(target_w, target_h, canvas_w, canvas_h, aspect, resolution)`.
  The scene **canvas uses the same aspect ratio** (long side 1280px:
  720×1280, 720×720, 1024×1280, 1280×720), so nothing is cropped.
  Unknown/missing preset falls back to the old env vars — existing admin
  settings keep working.
- `make_video(..., video_size=None, edge_voice=None)` (L3755): old
  aspect/resolution block replaced by the resolver; `W, H` is now the canvas.
- `_render_premium_commercial_layers(..., canvas=(720,1280))` (L2678),
  `_render_ad_scene(..., canvas=...)` (L2929),
  `_render_ai_scene_with_caption_v1(..., canvas=...)` (L3304): canvas is
  threaded through all three render call sites in `make_video`.
- `_ad_video_worker(..., video_size=None, edge_voice=None)` (L4649) →
  `make_video(..., video_size=..., edge_voice=...)` (L4680).
- `/api/ad-generate` (L4713): accepts + validates `video_size` (400 on
  unknown value) and passes it to the worker.
- `templates/index.html` L24–41: new "ভিডিও সাইজ ও ভয়েস" panel with a
  plain-language size select (default Reels) and voice select; both fetch
  calls (L311 re-render, L394 form submit) now send `video_size` + `edge_voice`.
- `templates/admin_video_settings.html`: added the missing **4:5** option
  (backend already accepted it; the dropdown did not offer it).

**Verified (isolated, app.py never imported):** resolver returns
`reels (1080,1920,720,1280)`, `feed_square (1080,1080,720,720)`,
`feed_vertical (864,1080,1024,1280)`, `website (1280,720,1280,720)`;
unknown/None → 720×1280 Reels; env `16:9/720` fallback → 1280×720.

**Known limitation (left as-is):** AI-generated scene source images are
still fitted to 720×1280 inside `_generate_gemini_ad_scene_image_v1` /
`_generate_cloudflare_ad_scene_image_v1` (L3220/L3296) — they are *inputs*,
and the final scene render re-fits them to the canvas, so square/landscape
outputs centre-crop the AI image only (not the captions). Also
`_render_ai_scene_with_caption_v1` has caption-panel Y positions tuned for
720×1280 and is currently **not called anywhere** — dead code, kept for
compatibility, noted in §5.

## 3. Voice / TTS — verdict: free Edge TTS already existed but was buried (now default)

**Providers found in `app.py`:**

| Provider | Needs key / paid? | Notes |
|---|---|---|
| Edge TTS (`edge`) | **Free, no key** | `_save_bangla_voice_natural` — chunked bn/en, retries, volume/duration verification, gTTS fallback. Was hardcoded to female `bn-BD-NabanitaNeural` only. |
| gTTS | Free, no key | Fallback only, lower quality. |
| Vexyl (`vexyl`) | Self-hosted Parler-TTS server | Needs the separate `services/vexyl-tts/` server running; falls back to Edge TTS itself. |
| Gemini TTS (`gemini`, `gemini2`) | API key (Google AI, free tier exists) | Voice `Kore` default. |
| Google Cloud TTS (`googlecloud`) | Service-account credentials (paid after free tier) | Default voice `bn-IN-Standard-B` — **Indian** Bangla, not Bangladeshi. |
| ElevenLabs (`elevenlabs`) | Paid key; free tier explicitly blocked for commercial ads in code | `ELEVENLABS_ALLOW_FREE_TIER=1` needed even to test. |
| Custom voice APIs | User-supplied endpoint + key | OpenAI-compatible. |

**Problems:** default fallback order was
`gemini,gemini2,vexyl,googlecloud,elevenlabs,edge` — Edge (the only free
one) was tried **last**, so any configured paid key burned quota first.
No male Bangla voice choice anywhere. `edge-tts` was already in
`requirements.txt` (>=6.1) and `test_voice.py` / `voice_check.py` already
supported `edge`.

**Fix (implemented):**
- `app.py` L59 — `_save_bangla_voice_natural(text, output_path, bn_voice=None)`:
  new `EDGE_BANGLA_VOICES` map (L3711): `female → bn-BD-NabanitaNeural`,
  `male → bn-BD-PradeepNeural`; overridable via `EDGE_TTS_VOICE_BN` env var;
  invalid values fall back to Nabanita. English chunks still use
  `en-US-AriaNeural`.
- `app.py` L302 — `_tts_order()` default is now
  `edge,vexyl,gemini,gemini2,googlecloud,elevenlabs` (Edge first).
- `app.py` L5270 — `_ADMIN_MODEL_FIELDS`: `AD_TTS_ORDER` default updated
  to match; new `EDGE_TTS_VOICE_BN` field so admin can set the voice.
- `_VoiceSession.__init__(..., edge_voice=None)` (L757) + `speak()` (L794):
  threads the chosen voice through `_tts_call(name, text, out, bn_voice=...)`
  (L712); explicit-provider fallback order now tries Edge second
  (right after the explicitly chosen provider).
- `make_video` → `_VoiceSession(voice_provider, edge_voice=edge_voice)`
  (L3840); API + main page send `edge_voice` = `female`/`male`.
- `requirements.txt`: added a comment documenting Edge TTS as the free
  default (package itself was already listed — no new dependency).
- `README.md`: new "Voice — free by default" section.
- No API key was hardcoded anywhere (verified by grep; keys come only from
  env / admin settings, as before).

**Recommendation for donal:** keep Auto voice. It now uses free Edge TTS
(Nabanita female by default; pick Pradeep on the main page for a male
voice). Only add Gemini/ElevenLabs keys if he wants a different voice
character — Edge already sounds natural for Bangladesh Bangla.

## 4. Script / market fit (Bangladesh)

**What existed:** `make_script()` (L~2500) is already unusually good —
fact-grounded, 5 scenes, 40–45s, no invented price/discount/warranty/
rating/health claims, price only if on the page, `৳` normalised to
"টাকা" for speech. That honesty is correct for a shop.

**Gap:** the CTA was generic ("order naturally"). For a Bangladesh shopper
the CTA should push the order and mention COD/delivery — but only when true.

**Fix:** CTA instruction in the prompt (L~2537) now says: order clearly
and now; mention cash on delivery, delivery time, phone/WhatsApp order
**only if** they appear in PRODUCT_FACTS or the page description — never
invented; PRICE scene must state the price in Taka (e.g. "দাম মাত্র
১২৫০ টাকা").

**Remaining gap (needs donal, not code):** the app cannot know goince.com's
real COD / delivery-charge / phone-order policy from a product page alone.
If donal wants every video to say "ক্যাশ অন ডেলিভারি" + his phone number,
that should be added as a shop-default setting (e.g. `SHOP_COD_TEXT` /
`SHOP_PHONE` in admin settings) — not guessed per product. Manual script
(the 5 boxes on the home page) already lets him write his own CTA today.

## 5. Cleanup — extra / missing / dead code

**Fixed (real bugs):**
- `/api/product-research-v3` did not exist, but `index.html` had a
  "Research v3" button calling it → every click 404'd. Added an alias
  route (L4489) on the v2 handler. (v2 and v3 buttons do the same research;
  a future cleanup could merge the two buttons.)
- `templates/index.html`: the `#product-research-result` div was never
  closed (the v2 result div was nested inside it) — fixed; divs now
  balance 26/26 and the file parses cleanly.
- Smoke test was failing on stale markers: `ADMIN_VIDEO_LIBRARY_V1` /
  `ADMIN_PRODUCT_IMAGE_MANAGER_V1` no longer exist in `app.py` (renamed to
  `ADMIN_VIDEO_LIBRARY_V2`; image manager exists as
  `_admin_image_manager_page`). Updated `tests/smoke_test.py` markers to
  match reality — no app behaviour changed.

**Listed, not deleted (safe to remove later, needs donal's OK):**
- `_render_ai_scene_with_caption_v1` (L3304) — defined, never called.
- `upgrade_ai_video_studio_v1.py`, `upgrade_free_product_research.py` —
  one-shot upgrade scripts whose changes are already in `app.py`.
- `cleanup_files.py`, `debug_images.py` — useful utilities, keep.
- `job_state/*.json` (2 files) + `research_reports/*.json` (3 files) — user
  data / old job state; **not deleted**.
- `services/vexyl-tts/` — a whole second app (Parler-TTS GPU server);
  not started by `run.sh`, only used if `VEXYL_TTS_URL` is set. Keep, but
  it should probably live in its own repo when pushing to git.
- `assets/fonts/` contains only OFL licence texts — the actual
  Montserrat / Noto Sans Bengali variable font files are **missing**
  (`_render_ai_scene_with_caption_v1` falls back to `load_font` when they
  are absent; check `load_font`'s own fallback before relying on it).
  The 1.33 GB zip's bulk was `.git` history + ~40 `app.py.before-*.backup`
  files — none of those were extracted here and they must **not** be
  pushed to git.

## 6. Interface (main page, for a non-technical shop owner)

**Before:** no size choice, voice provider list led with paid options,
"Auto — বর্তমান fallback" said nothing, two near-identical research
buttons ("বাইরের উৎসসহ বিস্তারিত রিসার্চ" twice), manual-script boxes
labelled only HOOK/PRODUCT/… with no guidance.

**Changed:** new "ভিডিও সাইজ ও ভয়েস" panel (size in plain language with
dimensions + where it is posted; voice female/male in Bangla, marked free);
Auto voice now says it tries free Edge first; Edge option labelled
"ফ্রি — কোনো API key লাগে না, সুপারিশকৃত".

**Still to improve (small, later):** the duplicate v2/v3 research buttons;
the manual-script boxes could show a one-line example each; the page
still exposes Script/Voice provider dropdowns with API names (Gemini,
Groq, OpenRouter, Cerebras) that a shop owner does not need to see —
they could be hidden behind the Admin panel, leaving the main page with
only URL + size + voice + "ভিডিও তৈরি" .

## 7. Verification (static only — app never run)

- `python3 -m py_compile app.py test_voice.py voice_check.py cleanup_files.py debug_images.py upgrade_ai_video_studio_v1.py upgrade_free_product_research.py services/vexyl-tts/vexyl_tts_server.py tests/smoke_test.py tests/test_api_quotas.py` → **OK, no syntax errors.**
- `python3 tests/smoke_test.py` → **PASS** (all 5 checks; Jinja template
  compilation skipped here because Jinja2 is not installed in this VM —
  re-run after `pip install -r requirements.txt` on donal's machine).
- `python3 tests/test_api_quotas.py` → **PASS** (no external requests).
- Resolver check (function extracted via AST, `app.py` never imported):
  reels 1080×1920, feed_square 1080×1080, feed_vertical 864×1080,
  website 1280×720; unknown preset and env fallback behave as documented.
- `grep`: `VIDEO_SIZE_PRESETS`, `EDGE_BANGLA_VOICES`, `video_size` /
  `edge_voice` threading confirmed from `index.html` → `/api/ad-generate`
  → `_ad_video_worker` → `make_video` → renderers / `_VoiceSession`.
- HTML parse of `templates/index.html` + `admin_video_settings.html`:
  no errors, divs balanced.
- No secret files exist in the extracted copy; no secret values are
  recorded in this file.

## 8. Files changed

| File | Change |
|---|---|
| `src/Ai-Video/app.py` (6,427 lines) | `VIDEO_SIZE_PRESETS` + `EDGE_BANGLA_VOICES` + `_resolve_video_size()` (L3675–3753); `make_video(..., video_size, edge_voice)` + resolver wiring (L3755, L3770–3774); canvas params on the 3 renderers (L2678, L2929, L3304) + 3 call sites; Edge voice param on `_save_bangla_voice_natural` (L59), `_tts_call` (L712), `_VoiceSession` (L757–795); TTS default order Edge-first (L302); `EDGE_TTS_VOICE_BN` + `AD_TTS_ORDER` defaults in `_ADMIN_MODEL_FIELDS` (L5270); CTA prompt strengthened (L~2537); `/api/product-research-v3` alias (L4489); `/api/ad-generate` validates/passes `video_size` + `edge_voice` (L4713–4719, L4814); `_ad_video_worker` passes them through (L4649, L4680) |
| `src/Ai-Video/templates/index.html` (525 lines) | New size+voice panel (L24–41); fixed unclosed research-result div; Edge/Auto option labels; `video_size` + `edge_voice` in both fetch bodies (L311, L394) |
| `src/Ai-Video/templates/admin_video_settings.html` | Added missing 4:5 aspect option |
| `src/Ai-Video/requirements.txt` | Comment documenting free Edge TTS (package already present) |
| `src/Ai-Video/README.md` | New Video size + Voice sections |
| `src/Ai-Video/tests/smoke_test.py` | Markers updated to `VIDEO_SIZE_PRESETS`, `EDGE_BANGLA_VOICES`, `ADMIN_VIDEO_LIBRARY_V2`, `_admin_image_manager_page` |
| `video-app/AUDIT.md` | This file |

**Not touched:** `video-app/gdown-file` (original 1.33 GB zip), `video-app/venv/`,
backups / `.git` inside the zip, any user data (`job_state/`,
`research_reports/`), any secret file (none were extracted).

## 9. Ready for a clean git push? — Almost

- **Code is ready to push** as a new repo (e.g. `goince-video-app`):
  the fixed code is self-contained, compiles, and its offline tests pass.
- **Before pushing, still needed:**
  1. A live run on donal's machine: `./run.sh`, then one Reels video
     (Edge voice, female) + one Website 16:9 video from a real goince.com
     product URL, and watch both end-to-end. Static checks cannot prove
     FFmpeg/Playwright/Edge-TTS work on his server.
  2. A `.gitignore` for the new repo (`output/`, `__pycache__/`, `.env`,
     `.api_keys.json`, `.admin_*.json`, `.admin_settings.json`,
     `.admin_backups/`, `job_state/`, `*.mp3/mp4` in output) — **do not
     push the zip's backups/`.git`/secrets.**
  3. Confirm the missing font files in `assets/fonts/` (only OFL texts
     present) or remove that dead renderer path.
  4. Optional: `SHOP_COD_TEXT` / `SHOP_PHONE` shop-default for the CTA
     (see §4), and merging the duplicate research buttons.
- **Do NOT push:** the original zip, its `.git` history, `app.py.before-*.backup`
  files, `.env`, API keys, or `output/` videos.

---

## 10. Deep audit + fix pass (2026-11-30, second pass)

Worked in `src/Ai-Video/` (already pushed to `goince-video-app`). Verified live
in this VM with a local fixture product page + real Edge TTS + FFmpeg where
noted; goince.com itself cannot be fetched from this VM (its DNS resolves to
a sandbox CGNAT address, so the app's SSRF guard correctly refuses it there —
on donal's server it resolves to the real public IP).

### What is NEEDED to make a video (checklist for donal's AlmaLinux PC)
- Python 3.12 + `./run.sh` (creates `.venv`, installs `requirements.txt`) ✓
- **FFmpeg 7.x** (`ffmpeg` + `ffprobe` on PATH) — already installed on his PC ✓
- **Playwright Chromium** (`.venv/bin/playwright install chromium` +
  `install-deps`) — only needed when a product page is JS-heavy; plain
  goince.com pages scrape from static HTML first.
- **Internet** — Edge TTS (free, no key) calls Microsoft's servers; gTTS is
  the fallback if Edge fails. No internet = no voice = no video.
- **Script: one AI key OR hand-written scenes.** AI script needs a Gemini
  (free tier), Groq, OpenRouter or Cerebras key in Admin → API Management.
  Without any key, the 5 manual scene boxes must be filled by hand.
- **Bengali fonts — FIXED, no longer needed from the system.** `assets/fonts/`
  now ships OFL Noto Sans Bengali + Montserrat (see below); nothing to install.
- Optional: `assets/background.mp3` (own licensed music) for BGM; Vexyl
  self-hosted voice only if `VEXYL_TTS_URL` is set (GPU server, not needed).

### Fixes in this pass
1. **Bundled fonts (BUNDLED_FONTS_V1) — the big one.** `load_font()` depended
   only on system fonts (`fc-match` + `/usr/share/fonts/...`). A minimal
   AlmaLinux install has no Bengali font and maybe no fontconfig, so videos
   would either crash in `_ad_text` ("বাংলা ফন্ট পাওয়া যায়নি") or render
   captions as tofu boxes (the premium renderer's silent `load_default()`
   fallback). Fix: `assets/fonts/` now contains the real OFL font files —
   `NotoSansBengali[wdth,wght].ttf` (463,668 B) and `Montserrat[wght].ttf`
   (744,936 B), downloaded from google/fonts, verified as real TTFs
   (licence texts were already in the repo). `load_font()` tries the bundled
   fonts first, then system fonts; variable-font weight axis is set
   explicitly (400 regular / 700 bold) so bold actually renders bold.
   Verified: Bangla + Latin render, bold visibly bolder, `_ad_text` no crash.
2. **AI script button (AI_SCRIPT_BUTTON_V1).** `make_script()` existed but was
   unreachable from the UI — the page only accepted hand-written scenes and
   the JS form submit bypassed the old POST path that called it. New
   `POST /api/ad-script` (login-gated like everything else) runs
   fetch + AI script and returns the 5 scenes; the generate page has a new
   "✨ AI দিয়ে স্ক্রিপ্ট লেখান" button that fills the 5 boxes for editing.
   Needs a script API key; without one it shows the key error.
3. **Work-dir cleanup (WORKDIR_CLEANUP_V1).** `make_video()` left
   `output/ad_render_<job>/` (scene stills + clips + silent video) behind
   after every video — disk would fill up. The directory is now deleted on
   successful render (finished MP4 + narration debug copies in `output/`
   are kept; on failure the directory is kept for debugging).
4. **Dead code removed:** `_render_ai_scene_with_caption_v1` (188 lines,
   never called — the only user of the old `assets/fonts/` paths).
5. **Repo hygiene:** `job_state/` + `research_reports/` (user data) and the
   one-shot `upgrade_*.py` scripts were in the repo despite `.gitignore`.
   The push script now skips them, so this push removes them from git
   (local copies untouched). `services/vexyl-tts/` is KEPT — donal actually
   had its GPU venv installed once, and it is only used when configured.
6. **Label fix:** Feed 4:5 option said "(1080×1350)" but the preset renders
   864×1080 — label corrected.

### Still open (needs donal, not code)
- A script API key (Gemini free tier recommended) if he wants the AI-script
  button to work; otherwise hand-write the 5 scenes every time.
- Playwright Chromium install on his PC (for JS-heavy product pages).
- `SHOP_COD_TEXT` / `SHOP_PHONE` shop-default CTA (from §4) — still undecided.
- Duplicate v2/v3 research buttons (cosmetic).
- NEW 2026-11-30 preference (from MEMORY.md): donal wants Bangla UI text in
  English on website/admin/backend. NOT applied to this app yet — needs his
  confirmation whether it covers the video app, because the ad scripts and
  narration themselves must stay Bangla. Flagged as an open question.

### Fixes in this pass (continued)
7. **Square + Website scene rendering was CRASHING
   (CANVAS_PROPORTIONAL_LAYOUT_V1) — the biggest find of this pass.**
   The earlier canvas fix threaded the canvas size through, but the layout
   inside `_render_premium_commercial_layers` still used hardcoded
   720×1280 geometry (`_photo_top=95`, `_photo_bottom=930`, caption y=952,
   fonts 30/25, width 648). On a 720×720 (Feed square) or 1280×720
   (Website) canvas the caption panel rectangle had y1 < y0 and Pillow
   raised `ValueError` — so 2 of the 4 video sizes could never render a
   scene. Fix: all vertical metrics scale by H/1280, horizontal by W/720
   (fonts scale with H, min 12/11px). Verified by rendering scenes 0 and 4
   in all 4 presets — correct PNG sizes, and the square + website frames
   were visually checked: product photo centred, Bangla title + caption
   legible in the dark panel.
8. **End-to-end test (this VM):** fetch_product works (title/price/images
   from a local fixture page). Full video render could NOT be completed
   here: this sandbox's egress proxy breaks Edge TTS TLS
   (`SSL: WRONG_VERSION_NUMBER`) and gTTS is 429-rate-limited, so no voice
   could be made — the fallback chain behaved correctly (each provider
   tried, clear warnings, clean final error). On donal's PC with direct
   internet, Edge TTS is expected to work; he must make one real video
   there to prove it. Also note: goince.com cannot be fetched from this VM
   (DNS returns a sandbox CGNAT address, SSRF guard refuses it) — again
   a sandbox limit, not an app bug.

## §12 — Manual scripts only (2026-11-30)
Donal writes scripts himself separately — AI script writing removed entirely:
`make_script()` + `ANGLES` + `_free_product_research_context_v1` deleted from app.py;
`POST /api/ad-script` endpoint deleted; the "AI দিয়ে স্ক্রিপ্ট লেখান" button removed
from the generator page; the plain form POST now requires all 5 manual scenes
(HOOK/PRODUCT/DETAILS/PRICE/CTA) or it refuses with "আগে ৫টি ঘরে নিজের স্ক্রিপ্ট
লিখুন।" The async `/api/ad-generate` path already required manual scenes.
`_script_api_request` stays — admin API Test still uses it to check keys.
No Gemini/script key is needed to make videos anymore; only the free Edge TTS voice.

## §13 — Fix pass: render bugs, professional frame, removals (2026-11-30, third pass)
Donal asked to fix the issues found in the audit, check whether the video
frame is correct/professional, and remove anything unnecessary.

### Bugs fixed
1. **Plain form POST rendered 720x1280 instead of 1080x1920** (`admin_generate`,
   app.py). It called `make_video(product, scenes)` with no size/voice, so the
   user's Reels choice was ignored. Now the POST reads `video_size`,
   `edge_voice`, `voice_provider` and the motion presets from the form and
   passes them through. Verified live: plain POST with `feed_square` renders
   exactly 1080x1080 (was 720x1280).
2. **Caption overlay pasted unscaled — the frame was WRONG on 3 of 4 sizes**
   (found while checking the frame). The caption overlay PNG is drawn at
   canvas size (720x1280) but the video frame is target size (1080x1920);
   the filter graph pasted it at (0,0) with no scale, so on Reels / square /
   4:5 the black caption panel floated mid-frame with empty blurred
   background below it (only 16:9 matched, because canvas == target there).
   Fix (`OVERLAY_SCALE_FIX_V1`): overlay + shine inputs are scaled to the
   target frame before compositing, in both the still and the NiftyVid-motion
   branches. Verified visually in all 4 sizes: the panel now sits at the
   bottom of the frame as designed.
3. **NiftyVid motion could stall every render ~24 min** (app.py
   `_niftyvid_generate_clip`, timeout=(20, 360), no off-switch, attempted on
   every render). Now default OFF (`NIFTYVID_ENABLED_V1`: enable with
   `NIFTYVID_ENABLED=1` in `.env` + restart); when enabled, timeouts are
   (10, 60). A note was added to Admin → Video Profile. Verified: renders
   with it off make zero NiftyVid attempts and finish in normal time.
4. **Motion presets were decorative** — the code computed four Ken Burns
   variants and never used them (fixed centre zoom always). Now each preset
   drives real FFmpeg zoom/pan (`MOTION_PRESET_TO_KEN_BURNS_V1`): default =
   gentle zoom-in + drift; camera_push = stronger centred push-in; orbit_360
   = slow pan; product_rotate = zoom-out; hand_interaction = slow zoom-in,
   low framing; sewing_demo = zoom-in drifting down. Verified
   quantitatively: same timestamp, default vs camera_push photo-band mean
   abs diff 18.85 (0 = identical); same video t=0.6s vs t=1.9s diff 15.05.
5. **API accepted a blank scene** — `len(edited_scenes) != 5` was checked,
   but `_validate_script_scenes` then dropped blanks and accepted >=1, so 5
   objects with one blank rendered a 4-scene video. Now the API requires
   exactly 5 non-empty scenes (`STRICT_SCENES_API_V1`, `require_all=True`);
   batch keeps its lenient rule (blank scenes dropped, >=1 required) and its
   "optional" copy is unchanged. Verified: API returns 400 naming the blank
   scene; validator unit checks pass both ways.
6. **Partial narration silently dropped** (`_save_bangla_voice_natural` WAV
   concat loop `continue`d on a failed conversion). Now a failed chunk raises
   a clear error instead (`NARRATION_FAIL_LOUD_V1`) — a partial narration is
   worse than a clear error. Code-verified; the failure is hard to trigger
   live without breaking ffmpeg on purpose.
7. **Dead edge-tts guard** — `len(_tts_order()) <= 1` could never fire
   (edge+vexyl are always listed). Now the guard checks what is actually
   usable: if `edge_tts` is missing AND no fallback voice key/URL is set
   (Gemini 1/2, Google Cloud, ElevenLabs, Vexyl URL), it raises a clear
   error; with a fallback key set, rendering proceeds. Verified both ways
   with a simulated missing `edge_tts` module.

### Frame — now professional
Rendered and visually inspected all 4 sizes (mocked BINBOND sewing-machine
photo, Bangla title/caption, silent narration):
- Caption panel at the bottom on every size (see fix 2 above).
- Thin accent divider line between photo and caption panel (per-scene
  palette colour: teal on scene 1, gold on the PRICE scene).
- PRICE scene shows a gold pill badge with the real stored product price
  (top-right, `PRO_FRAME_PRICE_BADGE_V1`) — only the product's own price,
  nothing invented. Fits on all sizes incl. 864-wide 4:5.
- Caption type now scales with the frame's short side
  (`FRAME_TYPE_SCALE_V1`): square / 16:9 titles were 17px on a 1280-wide
  frame; now 30px like Reels. Title (max 2 lines) + caption (max 3 lines)
  stay inside the panel on every size.
- Discreet `goince.com` brand line at the bottom of the caption panel
  (from the product URL host; only drawn when the caption leaves room, so
  it never overlaps text).
- Photo itself is never cropped or stretched (contain-fit over a blurred
  copy of itself, as before).

### Removed (unnecessary under default settings)
- **Global + scene-wise Visual Direction inputs** (single-video page: global
  textarea + 5 per-scene textareas + apply-all button + `collectVisualDirections`
  JS) and **batch Visual Prompt + 5 scene-visual fields**: they only fed
  AI-image prompts (off by default: `CLOUDFLARE_AI_ENABLED` /
  `AD_AI_SCENE_MODE=gemini`) and the NiftyVid prompt (off by default), so
  filling them changed nothing in the video. The API still accepts
  `visual_directions` and `make_video` still honours them when those
  features are enabled; the API's dead `visual_prompt=""` is now wired to
  the real global direction instead of removed.
- **Custom Motion Prompt textareas** (single-video + batch): same reason —
  custom text only entered the NiftyVid prompt. Preset selects stay (they
  now drive real FFmpeg motion). The API still accepts `custom`.
- **Dead inner helpers** `text()` / `pill()` / `card()` inside
  `_render_premium_commercial_layers` (3,232 chars) — never called; the
  caption is drawn with `_ad_text`.
- Kept deliberately: batch/library/jobs/API-management/admin features,
  `services/vexyl-tts/`, bundled fonts, tests, `_script_api_request`
  (admin API Test uses it), the `visual_prompt` parameter plumbing.

### Verification (this VM, /tmp copy — repo untouched by tests)
- `py_compile` OK; `tests/smoke_test.py` PASS (new markers pinned);
  `tests/test_api_quotas.py` PASS.
- Real FFmpeg renders, mocked product image + silent TTS: Reels 1080x1920,
  square 1080x1080, 4:5 864x1080, website 1280x720 — all exact dims, all
  10.54s voice-locked; zero leftover `ad_render_*` dirs.
- Route tests 6/6 PASS: validator strict/lenient, API blank scene -> 400,
  plain POST -> 1080x1080.
- Motion presets verified by pixel diff (see fix 4); NiftyVid-off verified
  (zero attempts in logs); edge-tts guard verified both ways.
- NOT live-verified (needs donal's PC): real Edge TTS voice, real
  goince.com scrape, Playwright Chromium.

## §14 — Batch page redesigned to match /admin/generate (2026-11-30, merge)

Donal asked for the batch page (`/admin/batch`) to look and work like the
generate page (`/admin/generate`). Two parallel passes had to be merged: the
§13 fix pass (already on main) and a batch-design pass done from the pre-fix
code. This section records the merge — the batch-design template was ported
onto the §13 code, not the other way round.

### What was merged
- **Template** (`templates/admin_batch.html`): generate-style hero card
  (teal accent, "BATCH · একসঙ্গে অনেক ভিডিও"), section boxes for Product
  URLs / size+voice / script / motion, flex motion cards, URL counter
  ("Nটি URL"), recent-jobs table with live progress bars
  (`.gen-track` / `.gen-fill`, updated by the poller), generate-style
  submit button + "Open Jobs & Logs" link.
- **app.py** (4 hunks only): `_admin_batch_worker` spec tuples now carry
  `video_size` / `edge_voice` through to `_ad_video_worker`; the batch POST
  reads + validates `video_size` (against `VIDEO_SIZE_PRESETS`, fallback
  `"reels"`) and `edge_voice` (against `EDGE_BANGLA_VOICES`, fallback
  `"female"`); the job-creation loop unpacks the extended tuple. Nothing
  else from the batch-design app.py was taken — all §13 fix-pass code is
  intact (`NIFTYVID_ENABLED_V1`, `MOTION_PRESET_TO_KEN_BURNS_V1`,
  `STRICT_SCENES_API_V1`, `OVERLAY_SCALE_FIX_V1`, `NARRATION_FAIL_LOUD_V1`,
  `FRAME_TYPE_SCALE_V1`, `PRO_FRAME_PRICE_BADGE_V1`, `BATCH_VISUAL_REMOVED_V1`).

### Deliberately NOT restored
- The batch-design copy still had the **Visual Direction inputs** (global
  `visual_prompt` + 5 `visual_scene_*` fields + apply-all button) and the
  **Custom Motion Prompt textareas** (`motion_custom_1..4`) that §13 removed.
  They were NOT brought back: under default settings they only fed
  off-by-default AI-image prompts and the (disabled) NiftyVid prompt, so they
  changed nothing in the video. The batch page stays consistent with the
  single-video page. Motion PRESET selects stay — they drive real FFmpeg
  motion now. The backend still accepts `visual_directions` / `custom` via
  the API for when those features are enabled; the batch form sends empty
  values for them, as before.
- The batch-design "apply motion to all" JS copied the custom prompt too —
  updated to copy presets only. Hero copy no longer mentions visual
  direction.

### Verification (this VM, /tmp copy — repo untouched by tests)
- `py_compile` OK; `tests/smoke_test.py` PASS; `tests/test_api_quotas.py` PASS.
- Flask test client: logged-in GET /admin/batch → 200, contains the new
  design markers (hero, `video_size`, `edge_voice`, progress-bar markup)
  and NOT the removed fields (`visual_scene_`, `motion_custom_`).
- POST /admin/batch with `video_size=feed_square`, `edge_voice=male` → 302,
  jobs queued, stubbed worker captured `video_size=feed_square`,
  `edge_voice=male`.
- NOT live-verified (needs donal's PC): real Edge TTS voice, real
  goince.com scrape, Playwright Chromium, batch render end-to-end.

## §15 — Gemini voice API keys: 8 self-service slots (2026-12-01)

Decision: EXTEND, not rebuild. The existing key system was sound — keys live
in `.api_keys.json` (chmod 600, gitignored), are loaded into the environment
on every render via `_load_script_api_env()` (so a saved key works at once,
no restart), are shown only masked (`••••••` + last 4), and all admin forms
are CSRF-protected. Only the slot count (2 → 8), per-key remove, and per-key
test were missing.

### What was built (`GEMINI_VOICE_SLOTS_V1`)
- 8 slots: account 1 = provider `gemini` / env `GEMINI_TTS_API_KEY`, accounts
  2–8 = providers `gemini2`…`gemini8` / env `GEMINI_TTS_API_KEY_2`…`_8`
  (helpers `_gemini_voice_provider()` / `_gemini_voice_key_env()`,
  tuples `GEMINI_VOICE_PROVIDERS` / `GEMINI_VOICE_KEY_ENVS`).
- Existing keys keep working unchanged as slots 1–2 — no migration, nothing
  lost. `.env` keys also still load (admin-saved keys take precedence, as
  before).
- Fallback: `_tts_order()` tries configured Gemini slots in order 1→8 inside
  the normal auto order (Edge → Vexyl → Gemini 1–8 → Google Cloud →
  ElevenLabs by default; `AD_TTS_ORDER` can reorder them). A 429/quota
  failure on one slot raises inside `_tts_gemini()` and `_VoiceSession`
  moves to the next slot (verified live with a mocked 429 on slot 1 → slot 2
  rendered the audio). Explicit provider choice also falls back through all
  8 slots before Edge/others.
- Per-slot tracking: usage (`voice:geminiN` in `.api_usage.json`) and quota
  state/cooldowns (`.api_quotas.json`) already key off the provider name, so
  all 8 slots are tracked separately with no new file. Quota dashboard and
  refresh list all 8 slots.
- Every hardcoded gemini/gemini2 list was extended: `_tts_call`,
  `_VoiceSession`, edge-tts guard, generate/API/batch/images voice
  validation, control-centre `default_voice_provider` + `AD_TTS_ORDER`
  validation, API-test voice list, voice-preview allow-list, and the voice
  dropdowns on the generate, batch, images, voice-settings and API-test
  pages (all 8 accounts selectable everywhere).

### Admin UI — API Management (`/admin`, section 03 "Voice API Keys")
- 8 cards, one per account: status (Configured / Not set), masked key, a
  password field, and three buttons — **Save** (stores the pasted key),
  **Test** (real tiny TTS call; tests the pasted key if one is typed,
  otherwise the saved key — Test never saves), **Remove** (deletes the key
  from the store + runtime env, so it leaves the fallback order at once).
  All three are CSRF-protected POSTs (`save_gemini_key` /
  `test_gemini_key` / `remove_key` in `_admin_panel`).
- Test reports: SUCCESS (audio generated), quota finished (429), or key
  wrong (400/401/403). The full key is never shown, logged, or echoed —
  errors pass through `_admin_clean_log()` and the new env names were added
  to the redaction lists in `_record_api_usage()` / `_api_quota_clean_error()`
  (literal lists, not the module constant — the quota test execs those
  functions in isolation, so a module-global reference broke it).
- Note: Remove deletes the admin-saved key. If the same key is ALSO written
  in the app's `.env` file it will come back on the next load (pre-existing
  behaviour of the whole key system, same for every key — remove it from
  `.env` too if it is duplicated there).

### Verification (this VM, /tmp copy — repo untouched by tests)
- `py_compile` OK; `tests/smoke_test.py` PASS (new marker pinned);
  `tests/test_api_quotas.py` PASS (after the redaction-list fix above).
- Flask test client (logged-in): GET /admin → 200 with all 8 slot cards;
  save dummy key to slot 3 → Configured + masked `••••••` + last 4, full key
  never in the response; `_tts_order()` includes gemini/gemini3/gemini8 and
  excludes empty slots; mocked 429 on slot 1 → slot 2 renders;
  test pasted slot-5 key → SUCCESS and the key was NOT saved; test saved
  slot-3 with mocked 429 → "quota শেষ (429)"; remove slot 3 → gone from
  store, env and order; slot 9 rejected; bad CSRF → 400; voice-settings /
  api-test / generate / batch all 200 and list gemini8.
- NOT live-verified (needs donal's PC): a real Gemini TTS call with a real
  key from a second Google account, and a real multi-slot fallback when one
  account's daily quota is actually exhausted.

## §16 — Voice fallback chain: Gemini 1–8 first, free Edge last (2026-12-01)

### Required chain (donal's words)
Gemini 1 fails → auto Gemini 2 → … → Gemini 8 → if all 8 fail → free
voice (Edge TTS). Edge must never interrupt the Gemini chain.

### What was wrong
- Auto mode: the default `AD_TTS_ORDER` was
  `edge,vexyl,gemini,gemini2,…,gemini8,googlecloud,elevenlabs` — the free
  Edge voice was tried FIRST, so the 8 Gemini slots were only reached if
  Edge failed.
- Explicit choice: `_VoiceSession` built its fallback as
  `["edge"] + GEMINI_VOICE_PROVIDERS + […]` — after gemini1 failed it
  jumped to Edge BEFORE trying gemini2.

### Fix (`GEMINI_CHAIN_FIRST_V1`)
- `app.py` `_tts_order()`: default order is now
  `gemini,gemini2,gemini3,gemini4,gemini5,gemini6,gemini7,gemini8,edge,vexyl,googlecloud,elevenlabs`.
  Empty Gemini slots are still filtered out, so with NO Gemini key set the
  order is `edge,vexyl` — unchanged behaviour. `AD_TTS_ORDER` can still
  override the order (admin control centre); the settings default
  (`_ADMIN_MODEL_FIELDS`, `AD_TTS_ORDER`) was updated to the same string.
- `app.py` `_VoiceSession.__init__`: when the chosen provider is a Gemini
  slot, the order is chosen slot → remaining Gemini slots in numeric order
  1–8 → Edge → vexyl → googlecloud → elevenlabs. When the chosen provider
  is Edge/vexyl/googlecloud/elevenlabs, behaviour is unchanged (chosen
  first, then Edge, then the Gemini slots, then the rest).
- Nothing else about voice changed: same providers, key storage, admin UI,
  per-slot quota tracking. Only the ORDER changed. New marker pinned in
  `tests/smoke_test.py`.

### Verification (this VM, /tmp copy — repo untouched by tests)
- `py_compile` OK; `tests/smoke_test.py` PASS; `tests/test_api_quotas.py` PASS.
- Mocked `_tts_call` checks, all PASS: (a) auto + all 8 keys =
  `gemini…gemini8,edge,vexyl`; (b) auto + no Gemini keys = `edge,vexyl`
  (unchanged); (c) explicit gemini3 order =
  `gemini3,gemini,gemini2,gemini4…gemini8,edge,vexyl,googlecloud,elevenlabs`
  (Edge after gemini8); explicit edge keeps old order; (c3) explicit
  gemini3 with slots 3,1,2,4,5 failing → gemini6, Edge never tried before
  gemini8; (d) mocked 429 on slots 1–7 → audio from slot 8; (e) all 8
  failing → falls back to Edge and renders; (f) earlier scenes are
  re-rendered on provider switch (existing behaviour kept). No key value
  appeared in test output.
- NOT live-verified (needs donal's PC): a real multi-slot fallback when one
  account's daily quota is actually exhausted.

## §17 — Honest motion labels + NiftyVid live test (2026-12-01)

### Fix (`MOTION_LABELS_HONEST_V1`)
- The 6 motion presets only ever zoom/pan the still photo (FFmpeg Ken Burns),
  but 4 of the labels promised actions the video never performs (orbit, rotation,
  hand, sewing — measured in the motion audit, §16-note). Labels renamed in
  `templates/index.html` and `templates/admin_batch.html`; preset VALUES are
  unchanged, so validation, saved settings, API and batch keep working:
  - `default`: "Natural Product Movement" → "Gentle Zoom In"
  - `camera_push`: "Camera Push-in" (unchanged — literally true)
  - `orbit_360`: "360° Camera Orbit" / "360° Orbit" → "Diagonal Pan"
  - `product_rotate`: "Product Rotation" → "Zoom Out"
  - `hand_interaction`: "Hand Interaction" → "Slow Zoom In (Low)"
  - `sewing_demo`: "Sewing Demonstration" → "Zoom In + Drift"
- Intro copy on both pages now says the preset changes the still photo's
  zoom/pan (photo does not move, only zoom/pan happens). NiftyVid prompt
  texts in `app.py` (`motion_preset_prompts`) are unchanged — they describe
  what the AI clip is ASKED to do when NiftyVid is on. New marker pinned in
  `tests/smoke_test.py`.

### NiftyVid live test (this VM, 2026-12-01 — NiftyVid produced NOTHING)
- Test: `NIFTYVID_ENABLED=1` in a scratch copy (repo default still OFF),
  mocked product photo + silent 10s TTS, scenes 1–4 with presets
  hand_interaction / product_rotate / orbit_360 / sewing_demo.
- Raw probe first: `POST https://nifty-vid.ai-video-studio-bd.workers.dev/generate`
  → `ReadTimeout` after 60.2s (read timeout=60). The worker ACCEPTED the
  connection (no connect error) but returned nothing within 60s.
- Full render: all 4 scenes attempted, all 4 failed with the identical
  `ReadTimeout ... (read timeout=60)` and fell back cleanly to FFmpeg zoompan
  (`[NIFTYVID-FALLBACK]` in logs). Render finished: 311.7s total
  (~240s of NiftyVid stalling + ~66s FFmpeg render), output valid
  1080×1920, 10.00s. Zero motion clips produced, 5 consecutive timeouts
  (1 raw probe + 4 render attempts).
- Conclusion: from this VM the NiftyVid worker is effectively dead right now —
  reachable at TCP/TLS level but never answers. It may be the worker/HF Space
  being down or overloaded, or the sandbox proxy holding the connection; the
  VM test cannot tell those apart. NiftyVid stays OFF by default.
- Donal's PC test (direct internet, no proxy): in the clone folder, add
  `NIFTYVID_ENABLED=1` to `.env`, restart (`CTRL+C`, `./run.sh`), make one
  video. If a scene log shows `[NIFTYVID] Motion clip ready: ...` the worker
  works from his PC; if every scene shows `[NIFTYVID-FALLBACK] ... ReadTimeout`
  the worker is dead for him too — leave it OFF and keep the FFmpeg motion.
  Each enabled render wastes ~4 min stalling before falling back, so do not
  leave it enabled unless clips actually arrive.

### Verification (this VM, scratch copy — repo untouched by tests)
- `py_compile` OK; `tests/smoke_test.py` PASS; `tests/test_api_quotas.py` PASS.
- Flask test client (logged-in): GET `/admin/generate` and `/admin/batch` →
  200; all 6 new labels present, all 6 old labels absent from rendered HTML,
  all 6 preset values present. Render with preset value `orbit_360` →
  valid 1080×1920, 10.00s video (value unchanged works). 0 leftover
  `ad_render_*` dirs.

## §18 — Variation engine + professional polish + anti-suspension safety (2026-12-01)

### What was built (`VARIATION_V1`, `VARIATION_END_CARD_V1`, `VARIATION_XFADE_V1`)
- **Variation engine** (`_resolve_variation`, `_parse_variation_request`,
  `_variation_display`, `_ken_burns_exprs`, `_collect_bgm_tracks` in `app.py`,
  before `make_video`): every render gets a seeded plan. Random seed by
  default (1–999999); an optional seed field reproduces a variation exactly.
  Each Auto render varies, within professional bounds:
  - motion preset per scene (4 scenes, ≥2 distinct presets, from the 6 honest
    presets; Ken Burns expressions rebuilt by `_ken_burns_exprs` — verified
    byte-identical to the old literal preset table at default jitter)
  - accent palette (8 curated dark professional palettes; 5 pre-existing + 3
    new: নেভি টিল, গভীর সোনালি, বেগুনি টিল, উষ্ণ সোনালি, সাগর টিল,
    সবুজ সোনালি, চারকোল প্লাম, স্টিল নীল)
  - caption panel style (`panel` full-width vs `card` rounded inset card with
    centred accent bar), background treatment (`blur` blurred photo vs
    `gradient` soft tint), transition (`crossfade` / `dip` / `cut`),
    caption animation (`slide` vs `fade`), zoom jitter 0.85–1.15 and pan
    jitter ±0.08 per scene
  - optional toggles, default OFF: vary voice (Edge female/male, Gemini
    Kore/Puck/Fenrir/Aoede) and vary BGM track (only with >1 track)
  - `mode=off` keeps the user's own motion settings (no variation).
- **Renderer** (`_render_premium_commercial_layers`, `_render_ad_scene`,
  `make_video`): palette/panel/background threaded through; CTA scene (5th)
  renders as a clean end card — photo upper half on gradient, title in accent,
  his CTA words big and centred, REAL product price as a centred gold pill,
  brand line at the bottom. Crossfade joins via ffmpeg `xfade` (each clip
  except the last rendered 0.4s longer, so total stays narration-locked);
  any xfade failure falls back to the plain concat join with a
  `[XFADE-FALLBACK]` log line. Dip fades stay per-clip; `cut`/`crossfade`
  use no per-clip fades. BGM is picked from the plan (`_collect_bgm_tracks`:
  legacy `background.mp3/wav`, `music.mp3/wav` first, then sorted
  `assets/bgm/*.mp3|*.wav`).
- **Plumbing**: `_ad_video_worker(..., variation=None)` passes the plan to
  `make_video` and records the resolved plan on the job; API
  `_ad_video_generate_api` parses `variation` from the JSON body; plain-POST
  `admin_generate` reads `variation_mode`/`variation_seed`/`vary_voice`/
  `vary_bgm` from the form and stores the plan in the one-time state file;
  batch handler reads the same fields, `_admin_batch_worker` derives a
  per-job seed (base seed + job position) so one batch's videos all differ.
  The plan is stored on the job (`_job_summary`, `_admin_control_data`,
  `_ad_video_progress_api` all return `variation`).
- **UI**: "ভিন্নতা (Variation)" section on `/admin/generate`
  (`templates/index.html`) and `/admin/batch` (`templates/admin_batch.html`):
  Auto (default) / Off, seed field, "নতুন ভিন্নতা" re-roll button, the two
  toggles, and the 2–3 line Bangla re-posting guidance note (do not upload the
  same file repeatedly; do not post the same product back-to-back; vary the
  script too). The result view and the jobs tables
  (`admin_jobs.html`, batch Recent jobs) show the applied variation
  (seed + palette + transition/motions).
- **Honesty fix found during the build**: the batch template's PRICE label
  said "PRICE — দাম ও অফার" ("offer" implies a discount that does not exist)
  → changed to "PRICE — দাম".
- **Bug fixed during verification**: the rounded `card` caption's brand line
  was top-anchored at H−24 while the card's bottom edge is at H−14, so the
  text straddled the card edge. The brand line is now bottom-anchored inside
  the card (8px above its bottom edge, skipped if the caption leaves no room);
  the full-width panel and end card are unchanged. Re-rendered seed 954100
  and visually confirmed the fix.
- **Incidental test fix**: `tests/smoke_test.py` required marker
  `MOTION_LABELS_HONEST_V1` in `app.py`, but the marker only existed in the
  templates (from §17) — added the marker comment above
  `VARIATION_MOTION_LABELS` in `app.py`. No behaviour change.
- **Markers pinned in `tests/smoke_test.py`**: `VARIATION_V1`,
  `VARIATION_END_CARD_V1`, `VARIATION_XFADE_V1`; functions
  `_resolve_variation`, `_ken_burns_exprs`, `_collect_bgm_tracks` required.

### Safety audits (measured, not claimed)
- **CTA/price/discount audit**: narration is only his 5 manual scene texts
  (no AI script, §12); the price badge and end-card pill read only
  `p.get('price')` — the real stored product price. All 7 rendered narration
  debug files were scanned for ছাড় / % / ফ্রি গিফট / অফার / hurry /
  limited — zero hits. No discount, free-gift or urgency claim is invented
  anywhere. The only "offer" wording in the UI was the batch PRICE label,
  fixed above.
- **BGM audit**: no audio file exists anywhere under `assets/` (0 .mp3/.wav).
  BGM is user-provided only. `assets/MUSIC_README.txt` now documents the
  `assets/bgm/` folder for multiple tracks and the royalty-free / own-licensed
  only rule, with a warning that copyrighted music can get a video muted or
  an account in trouble. Nothing bundled, nothing removed (nothing to remove).

### Verification (this VM, scratch copy `/tmp/variation-verify` — repo untouched by tests)
- `py_compile` OK; `tests/smoke_test.py` PASS; `tests/test_api_quotas.py`
  PASS; all templates compile under Jinja2 (checked with the verify venv —
  system Python has no Jinja2, so the smoke test skips that step there).
- Renders used a mocked product photo + silent 12s narration (no network):
  same product, same 5 scenes, same price ৳৪,৫০০.
  - **Auto A1 vs A2 (must differ)**: seeds 169324 vs 954100; motions
    [sewing_demo, default, sewing_demo, hand_interaction] vs
    [product_rotate, sewing_demo, default, product_rotate]; palettes
    উষ্ণ সোনালি vs নেভি টিল; A1 panel/dip/fade vs A2 card/crossfade/slide.
    Per-frame mean absolute pixel difference (160×160, 7 sampled frames):
    [10.8, 5.4, 7.3, 4.2, 10.0, 4.1, 4.3], mean **6.6 / 255**. File hashes
    differ (sha256… cdce0b0145b30a2e vs 328d06852efb2ecf; 370,991 vs 477,688
    bytes). Both 720×1280, 12.00s, audio present.
  - **Fixed seed B1 vs B2 (must reproduce)**: seed 424242 both; identical
    plans (motions [hand_interaction, camera_push, orbit_360, sewing_demo],
    palette সাগর টিল, crossfade). Per-frame difference **0.0 at all 7
    frames**; file hashes **byte-identical**
    (sha256… eac60d1bf2464d89, 472,157 bytes both).
  - **All 4 sizes with variation on**: Reels 720×1280, Feed 1:1 1080×1080,
    Feed 4:5 864×1080, Website 1280×720 — all 12.00s, audio present.
    Frames visually inspected: captions readable, price badge visible,
    no overflow, professional look on all four; end card correct
    (title + big CTA + gold ৳৪,৫০০ pill + goince.com); card variant
    visibly distinct from the full-width panel.
  - **Flask test client** (logged in via first-time setup): GET
    `/admin/generate` and `/admin/batch` → 200, Variation section +
    re-roll button + guidance note present. POST `/api/ad-generate` with
    `variation: {mode: auto, seed: 777001}` → 202; job finished `done`;
    progress API returned the applied variation (seed 777001, palette
    বেগুনি টিল, motions [default, orbit_360, hand_interaction,
    hand_interaction], crossfade). Note: the first API attempt returned 400
    because goince.com is unreachable from this VM, so the app's URL safety
    check treated it as non-public — that is the check working as designed,
    not a variation bug; the test used `AD_ALLOW_PRIVATE_URLS=1`.
  - 0 leftover `ad_render_*` dirs in the repo copy (renders ran in the
    scratch copy; the repo copy was never rendered into).

### Honest limits
- Variation makes each render measurably different (different pixels,
  motions, palette, seed), which reduces the reused-content / duplicate
  detection risk — but it **cannot guarantee** a platform will never flag an
  account. Posting behaviour matters too (same file re-uploaded, same product
  back-to-back, same script) — that is why the guidance note is on the page.
- Motion is still only zoom/pan of the still photo (FFmpeg Ken Burns);
  variation changes the zoom/pan/palette/panel, it does not add real movement.
  NiftyVid stays OFF by default and was not touched.
- NOT live-verified (needs donal's PC): a real render with a real product
  photo + real Edge/Gemini voice, the Variation section in his browser, and
  a real re-post check on Facebook/Instagram.

## §19 — Light caption panel (2026-12-01, user request)

- **Why:** donal looked at a rendered Mini Bag Sealer frame and said he
  does not like the black caption panel at the bottom
  ("কালো প্যানেলটা পছন্দ না"). The panel is now light.
- **Change (`LIGHT_CAPTION_PANEL_V1`, `_render_premium_commercial_layers`
  in `app.py`):** both caption variants are now near-white
  `#f8fafc` (panel: alpha 232 over blur / solid otherwise; rounded card:
  alpha 242) with dark navy text — title `#1a1a2e`, caption `#37374b`,
  brand line `#646e82`. The teal/gold accent divider still follows the
  variation palette; the panel fill itself is a constant, so it stays
  light in all 8 palettes. The gold price pill (gold fill, dark text)
  is unchanged — it sits over the photo, not the panel, and stays
  readable. Title (≤2 lines) + caption (≤3 lines), safe margins and the
  PRICE-scene pill are unchanged; the panel/card variation choice is
  unchanged — only colours changed. No change to narration, voice,
  motion, sizes or photo treatment.
- **Deliberately unchanged:** the CTA end card (scene 5) still uses its
  dark palette-gradient background with white CTA text — it is a
  full-screen gradient card, not the caption panel, and its accent-colour
  title would lose contrast on a light background. If donal also wants
  the end card light, that is a separate change (title colour would need
  darkening per palette).
- **Verification (scratch copy, mocked Bag Sealer photo + Bangla captions):**
  `py_compile` OK; `tests/smoke_test.py` PASS (new
  `LIGHT_CAPTION_PANEL_V1` marker pinned); `tests/test_api_quotas.py`
  PASS. 20 frames rendered and visually inspected — all 4 sizes
  (Reels 1080×1920, square 1080×1080, 4:5 864×1080, website 1280×720)
  × both panel styles × scenes 0 and 3, plus 4 end cards: the panel
  reads light and clean everywhere, title + Bangla caption + gold
  ৳850 badge + goince.com brand line all readable, no overflow, no
  black panel anywhere. Panel-area pixels sampled 232–240 (near-white)
  on every flattened still. Logged-in GET `/admin/generate`,
  `/admin/batch`, `/admin` → 200; anonymous → 302 login.

## §20 — Frame audit: dead space, caption size, price/CTA on every scene (2026-12-01, user request)

- **Why:** donal said "you have the code, check it properly yourself" after
  looking at a rendered Mini Bag Sealer frame (Before/After "WHY CHOOSE
  ME?" graphic) and finding 5 faults. The black panel (#2) was already
  fixed in §19. This section audits and fixes the other 4 in code.
- **Fault 1 — top/bottom empty dark space: FIXED.** Cause found in code:
  `_render_premium_commercial_layers` fits the photo with `ImageOps.contain`
  into a 1253px-tall zone, but a landscape-ish graphic (aspect ~1.15–1.26)
  rendered at full width is only ~880px tall, so ~500px of the 9:16 frame
  was backdrop — and the backdrop was dark: the blurred copy was darkened
  to 0.38 brightness and the gradient mode used the dark palette colours,
  so the slack read as murky navy-black bars (measured 93/255 brightness).
  Fix (`FRAME_FILL_LIGHT_BG_V1`): blur brightness 0.38 → 0.62; gradient
  mode lightens the palette toward white (62%) for photo scenes only; the
  photo starts nearer the top (`_photo_top` 95 → 64 at 1280-scale). The
  end card keeps its dark gradient (white CTA text needs it). Measured
  after the fix: backdrop brightness 153 (blur) / 168–175 (gradient) — the
  bands now read as a soft light backdrop, not dead space. The photo
  itself cannot be made taller without cropping it (see fault 2), so some
  light backdrop above/below a wide graphic is inherent — it no longer
  looks like black bars.
- **Fault 2 — small Before/After bullet text ("Prone to dampness"...):
  HONESTLY NOT FIXABLE IN CODE.** That text is baked into the product's
  own marketing photo; the app cannot redraw it. What the app controls is
  the photo's scale — and it already renders the photo at 1064/1080px =
  98.5% of frame width, i.e. as large as the frame allows. Any zoom would
  crop real content: the bullets start ~4% from the left edge and the
  "WHY CHOOSE ME?" header and bottom bullets touch the top/bottom edges,
  so even a 5% zoom cuts the Before/After labels. No fake fix was applied.
  The real fix is a different source image (a version of the graphic with
  larger text) or a different photo for that scene.
- **Fault 3 — long cramped Bangla caption: FIXED.** Cause: caption type
  was 25 (× short-side scale) with 5px line gaps, 3 tight lines under the
  title. Fix (`CAPTION_AUTOFIT_V1`): caption font 25 → 28, title gap 4 →
  6, caption gap 5 → 8. His words are never rewritten — only the size
  changes. Because type scales with the short side while panel height
  scales with H, a long title + long caption could overflow the panel on
  square/website frames, so the text is now drawn on a scratch overlay
  first and the type shrinks (never below 70%) until title + caption +
  brand all fit inside the panel. Verified with a worst case (2-line
  title + over-105-char caption on square): everything fits, brand line
  shows, nothing is cut at the frame edge.
- **Fault 4 — no price / no CTA in that frame: FIXED (mostly per-scene
  design, now strengthened).** Verified in code: the PRICE scene (idx 3)
  already showed the real price as a gold pill, and the CTA end card
  (scene 5) already showed his CTA words big + the real price pill +
  goince.com — the DETAILS frame he looked at simply had no price because
  the pill was PRICE-scene-only. Fix: the gold pill (real stored price
  only, nothing invented) now shows on EVERY photo scene (idx 0–3), and
  the end card now adds a "ক্যাশ অন ডেলিভারি" line under the price pill
  (`END_CARD_COD_V1`). No phone number is shown: the app has no
  configured shop phone and none is invented. New defect found while
  doing this: the old zone-top pill position covered the graphic's own
  "WHY CHOOSE ME?" header text on 4:5 frames. Fix
  (`PRICE_BADGE_ANCHOR_V1`): the pill now anchors to the rendered photo
  rect (top-right, just below the photo's top edge, clear of any centred
  header band); `_photo_rect` is captured from the normal and fallback
  photo paths.
- **Verification (scratch copy, mocked Bag Sealer Before/After graphic +
  donal's Bangla captions):** `py_compile` OK; `tests/smoke_test.py`
  PASS (new markers `FRAME_FILL_LIGHT_BG_V1`, `CAPTION_AUTOFIT_V1`,
  `END_CARD_COD_V1`, `PRICE_BADGE_ANCHOR_V1` pinned);
  `tests/test_api_quotas.py` PASS. 22 frames rendered and visually
  inspected — all 4 sizes × both panel styles × blur/gradient backgrounds
  (DETAILS scene), plus 4 end cards and 2 worst-case long-text square
  frames: light backdrop everywhere, gold ৳850 pill on every photo scene
  without covering the header, caption bigger with more air, "ক্যাশ অন
  ডেলিভারি" on the end card, no overflow anywhere. Logged-in GET
  `/admin/generate`, `/admin/batch` → 200; anonymous `/admin/generate` →
  302 `/admin/login` (wall intact).
- NOT live-verified (needs donal's PC): a real render with a real product
  photo + real Edge/Gemini voice after `git pull`, and his eyes on the new
  light frames.

## §21 — Gemini voice selection audit (2026-12-01)

- **Ask:** donal — "check whether the Gemini API I select will actually
  work; if not, fix it; don't say everything is fine."
- **Verified working (mocked HTTP, dummy keys — no live Google call from
  the VM):** the Gemini call itself is correctly formed — model
  `gemini-2.5-flash-preview-tts` is a real current TTS model (web-checked
  2026-12-01: still available; `gemini-2.5-pro-preview-tts` and
  `gemini-3.1-flash-tts-preview` also exist), endpoint
  `generativelanguage.googleapis.com/v1beta/models/{model}:generateContent`,
  `x-goog-api-key` header, `responseModalities: ["AUDIO"]` +
  `speechConfig.voiceConfig.prebuiltVoiceConfig.voiceName`, voice `Kore`
  is valid, raw PCM `audio/L16` response parsing is right. Explicit slot
  choice is honoured (slot 3's key is sent for slot 3); a 429 moves to
  the next Gemini slot, not straight to Edge; all 8 slots failing falls
  back to Edge and the session records `edge`; auto order is Gemini
  1→8 then Edge; Test button makes a real TTS call with the slot's key
  (same `_tts_call` path as rendering) and reports 401 as a bad key;
  a failed narration chunk raises instead of dropping sentences; quota
  counters are per-slot (`voice:gemini3` etc.).
- **Bug 1 — Remove was a lie when the key was also in `.env` (FIXED):**
  `remove_key` deleted the key from `.api_keys.json` + environ, but the
  route tail calls `_load_script_api_env()`, which re-read the `.env`
  file and put the key straight back — in the same request, not just on
  the next restart — and the panel showed "Configured" again right after
  "মুছে ফেলা হয়েছে।" Fix (`GEMINI_SELECTION_AUDIT_V1`): a
  `_ADMIN_REMOVED_ENV_KEYS` marker set — `.env` reload skips removed
  keys for the process run (saving a key clears its marker) — plus the
  remove message now warns when the key also lives in `.env`, and the
  API panel's Voice section carries the same warning. A restart still
  restores a `.env` key (only editing `.env` can prevent that), which
  is why the warning exists.
- **Bug 2 — daily-quota cooldown only applied to slot 1 (FIXED):** in
  `_api_quota_handle_response_unlocked` the Pacific-midnight reset
  branch was `provider == "gemini"`; slots 2–8 with a daily-quota 429
  got only a 60-second estimated cooldown, so every later render wasted
  a call on the exhausted slot. Now matches all 8 slots
  (`gemini` / `gemini[2-8]`).
- **Bug 3 — generate page lied about fallback (FIXED):** the Auto option
  said "ফ্রি Edge TTS আগে চেষ্টা করবে" although Gemini keys are tried
  first when set, and the help text said "নির্দিষ্ট provider ব্যর্থ হলে
  অন্য provider-এ যাবে না।" although an explicit choice DOES fall back
  through the chain. Both strings corrected in `templates/index.html`.
- **Bug 4 — silent fallback was invisible on the plain-form path
  (FIXED):** the plain POST result state saved no voice, so a render
  that fell back Gemini → Edge looked exactly like Gemini had spoken.
  The state now records the voice that actually spoke and the result
  page shows "ভয়েস তৈরি করেছে: …" (same labels as the async UI).
- **Bug 5 — Test on a cooling-down slot reported generic failure
  (FIXED):** `_tts_call` hits the quota guard before any HTTP call, so
  a valid key on cooldown was reported as "test ব্যর্থ". The handler now
  reports the cooldown explicitly.
- **Verification (scratch copy, mocked HTTP, dummy keys only):** new
  `tests/test_gemini_selection.py` (13 tests) — all PASS, plus
  `tests/smoke_test.py` PASS (marker `GEMINI_SELECTION_AUDIT_V1`
  pinned) and `tests/test_api_quotas.py` PASS. Before the fixes, 5 of
  the 13 tests failed, each reproducing one bug above; the other 8
  passed on the unfixed code. `py_compile` OK. Logged-in GET `/admin`
  (API Management, 8 slots) → 200 via the test client.
- NOT live-verified (needs donal's PC + a real key): press Test on each
  of the 8 slots, and make one video with a Gemini voice selected —
  the VM cannot reach Google's APIs (Edge TTS TLS is blocked from the
  VM; gTTS got 429), so no live Gemini call was made here.

## §22 — Single voice selector (2026-12-01, user request)

- **Ask:** donal (screenshot of the generate page) — remove the separate
  "বাংলা ভয়েস — কেমন শোনাবে? (ফ্রি, Edge TTS)" dropdown and put those
  voice options INSIDE the Voice Provider selector, so everything is
  selectable from one place.
- **What the code had:** two controls that had to agree — an `edge_voice`
  dropdown (female/male, `bn-BD-NabanitaNeural` / `bn-BD-PradeepNeural`)
  in the "ভিডিও সাইজ ও ভয়েস" box, and a separate `voice_provider`
  select (auto / gemini 1–8 / elevenlabs / googlecloud / edge / vexyl /
  custom) lower on the generate page — plus the same pair duplicated on
  the batch page (edge_voice in the size box, voice_provider in a grid
  at the bottom). The help text under the Edge dropdown pointed at the
  other control ("ভিন্ন ভয়েস চাইলে Voice Provider থেকে …").
- **Change (marker `SINGLE_VOICE_SELECTOR_V1`):** ONE "ভয়েস — কেমন
  শোনাবে?" selector (`id="tts-provider"`, `name="voice_provider"`) in
  the size box on both pages, grouped with `<optgroup>` labels:
  Auto — `auto` (Gemini first, then free Edge, মেয়ে), `auto_male`
  (Gemini first, then free Edge, ছেলে); ফ্রি Edge TTS — `edge_female`
  (মেয়ে — নবনীতা, bn-BD), `edge_male` (ছেলে — প্রদীপ, bn-BD);
  Gemini — `gemini` … `gemini8` (অ্যাকাউন্ট ১–৮, API key লাগবে);
  অন্যান্য — `elevenlabs`, `googlecloud` (API key লাগবে); লোকাল —
  `vexyl`; plus Custom Voice API options on the generate page. The
  separate "বাংলা ভয়েস" dropdown + its stale help text are deleted
  from both pages, the old standalone Voice Provider select is deleted
  from the generate page, and the duplicate voice_provider select at
  the bottom of the batch page is deleted (the hidden Script Provider
  select stays). The two JS fetch bodies in `templates/index.html`
  no longer send `edge_voice`. ElevenLabs IS included: it has a real
  working backend path (`_tts_elevenlabs`, `_tts_eleven_voice`) — it
  was never a dead option, only a second control away.
- **Backend (`app.py`, `_resolve_voice_selection`):** the single value
  is the one source of truth and resolves to `(provider, edge_voice)`:
  `edge_female` → `("edge", "female")`, `edge_male` →
  `("edge", "male")`, `auto_male` → `("auto", "male")`. Old values
  still resolve the same way, so nothing breaks: `auto` + a submitted
  `edge_voice=male` still gives the male Edge fallback, `gemini3` /
  `elevenlabs` / `edge` / custom ids pass through, and an unknown value
  returns None — the API answers 400 as before, the plain form and
  batch fall back to Auto. The Gemini fallback chain itself is
  untouched (explicit slot honoured, 429 → next slot, all 8 fail →
  Edge, actual voice recorded on the result page). The stored settings
  default (`default_voice_provider`, a legacy id) is mapped for
  preselection by `_voice_default_selection` ("edge" → "edge_female",
  the historic female default). The admin images page keeps its own
  legacy voice_provider select — out of scope, still works.
- **Verification (scratch copy in /tmp, mocked HTTP, dummy keys only):**
  `py_compile` OK; `tests/smoke_test.py` PASS (marker
  `SINGLE_VOICE_SELECTOR_V1` pinned, Jinja template compilation now
  runs); new `tests/test_voice_selection.py` — 15 tests, all PASS:
  resolver mapping (merged + legacy + old-style + unknown),
  both pages return 200 with exactly one `name="voice_provider"`,
  no `edge_voice` field, no old section, no stale help text, and all
  7 key options present; mocked TTS proves `edge_male` speaks with
  `bn-BD-PradeepNeural`, `edge_female` with `bn-BD-NabanitaNeural`,
  `gemini3` sends slot 3's key; API old-style post still resolves
  (`auto` + `male`), API merged `edge_male` resolves to
  `("edge", "male")`, API unknown voice still 400; plain-form merged
  value reaches `make_video`; batch merged `gemini3` queues with
  `("gemini3", "female")`. `tests/test_gemini_selection.py` (13 tests)
  and `tests/test_api_quotas.py` still PASS — 28 unittest tests total.
- NOT live-verified (needs donal's PC): pick each voice from the single
  selector and make one video — the VM cannot reach the TTS providers.

## §23 — All motion effects + live preview, sticky sidebar, removed voice providers (2026-12-01, user request)

- **Ask (3 things, one screenshot of the admin Files page):** (1) "Scene
  1–4 Motion Direction সুন্দর একটা effect দেয় না, যত effect আছে সব
  effect এখানে add করো, and video তে দেওয়ার আগে আমি যেন সেই effect এর
  preview দেখতে পারি" — the motion presets are not beautiful, add ALL
  effects and let me preview an effect before it goes into the video.
  (2) "scroll করলে এই menu টা সরে যায়। এমন করো যেন না সরে" — the
  left sidebar scrolls away; make it stay. (3) "ElevenLabs, Google
  Cloud, Vexyl, Custom এগুলো remove করে দাও" — remove those from the
  voice selector.
- **1. Motion — what the code had:** 6 presets (`default`,
  `camera_push`, `orbit_360`, `product_rotate`, `hand_interaction`,
  `sewing_demo`) in `_KEN_BURNS_PRESETS`, one per-scene select on the
  generate page (`motion-preset-1..4`) and the batch page
  (`motion_preset_1..4`), validated against the same 6-value allow-list
  in the plain form, the API route and the batch route. All 6 are only
  zoom/pan of the still photo (honest labels since §18).
- **1. Motion — change (marker `MOTION_EFFECTS_ALL_V1`):** 20 presets
  now, all wired to real FFmpeg zoompan expressions in
  `_ken_burns_exprs` (a new `"hold"` zoom mode keeps the zoom constant
  so pure pans have room to move; `static` holds zoom 1.0 with no
  drift at all). Kept the 6 old ones unchanged; added Slow/Fast Zoom
  In, Slow/Fast Zoom Out, Pan Left/Right/Up/Down, Diagonal Pan
  (Up-Right) + (Down-Left), Zoom In + Pan Left/Right, Zoom Out + Pan,
  Static (No Motion). Labels stay honest — zoom/pan only, no hand, no
  rotation, no orbit, no sewing. Pan directions describe what the
  viewer sees (the picture moves left/right/up/down; the crop window
  moves the opposite way inside the photo). The three allow-lists are
  now `set(_KEN_BURNS_PRESETS)` so they cannot drift from the table
  again. Variation auto-pick draws from all 20. NiftyVid (off by
  default) falls back to its `default` prompt for the new presets.
- **1. Motion — preview (marker `MOTION_PREVIEW_V1`):** each scene
  card now has a live preview box under its select. CSS keyframes
  (`mp-zoom-in`, `mp-zoom-in-fast/slow`, `mp-zoom-out` (+ fast/slow),
  `mp-pan-left/right/up/down`, `mp-diag-ur/dl`, `mp-zin-pan-left/right`,
  `mp-zout-pan`, `mp-drift`) animate a frame with the same
  scale/translate the FFmpeg zoompan will apply — slow presets animate
  slowly (6s), fast ones quickly (2.5s), Static does not move. On the
  generate page the preview uses the loaded product photo when one is
  available (selected gallery image, else the main product image;
  a `MutationObserver` refreshes it when research results render),
  otherwise a sample frame; the batch page previews on a sample frame
  (no product photo exists before queueing). A help line says the
  preview shows the selected preset's movement, and that Variation
  Auto may change the motion in the actual video.
- **2. Sidebar (marker `SIDEBAR_STICKY_V1`, `templates/admin_base.html`):**
  `.sidebar` is now `position:sticky; top:0; align-self:start;
  height:100vh; overflow-y:auto` — it stays visible while the main
  content scrolls, and scrolls internally if the menu is taller than
  the viewport. Shared layout, so it applies to every admin page. The
  mobile rule (≤760px, horizontal nav bar) resets it to static so the
  small-screen layout is unchanged.
- **3. Voice providers removed (marker `VOICE_PROVIDERS_REMOVED_V1`):**
  ElevenLabs, Google Cloud TTS, Vexyl and the Custom Voice API options
  are gone from the single "ভয়েস — কেমন শোনাবে?" selector on both
  pages. What remains: Auto (female/male Edge fallback), free Edge
  নবনীতা/প্রদীপ, Gemini অ্যাকাউন্ট ১–৮. Backend: `_resolve_voice_selection`
  now maps `elevenlabs` / `googlecloud` / `vexyl` / `custom_voice_*`
  to `("auto", edge_voice)` — old saved defaults and API callers keep
  working and never crash or 500; `_voice_default_selection` maps a
  stored removed-provider default to `auto` for preselection. The
  underlying TTS functions were NOT deleted. Admin → API Management
  key slots are untouched. Note: Admin → Images (`/admin/images/use`)
  still has its own legacy voice select including those providers
  (out of scope, still works — it validates against its own list, not
  the resolver). The JS display-label map in `index.html` (names of
  voices that already spoke in a finished job) is also untouched.
- **Verification (scratch copy under ~/workspace, mocked HTTP, dummy
  keys only):** `py_compile` OK; `tests/smoke_test.py` PASS (markers
  `MOTION_EFFECTS_ALL_V1`, `VOICE_PROVIDERS_REMOVED_V1` pinned); new
  `tests/test_motion_effects.py` — 10 tests, all PASS: all 20 presets
  resolve to distinct zoompan triples, static is frozen (z=1.000, no
  `on` in x/y), pan presets hold zoom 1.150, API + batch accept the
  new presets (no reset to default), both pages list all 20 presets
  with 4 preview boxes and no removed voice options, sidebar sticky
  CSS present in rendered admin HTML, and real FFmpeg zoompan clips
  for `static` / `zoom_in_fast` / `pan_left` render 30 frames each
  with different last frames (pan moves across its clip, static
  frames are byte-identical). `tests/test_voice_selection.py` (15),
  `tests/test_gemini_selection.py` (13) and `tests/test_api_quotas.py`
  still PASS — 38 unittest tests total. `test_voice_selection.py`
  expectations were updated for the removal (removed providers now
  resolve to Auto; selector must not offer them).
- NOT live-verified (needs donal's PC / a real browser — the VM has no
  live browser): seeing the preview animate on the generate page with
  a real product photo, scrolling an admin page to watch the sidebar
  stay put, and picking a motion preset + making a real video.

## §24 — Motion Off switch + explicit-preset fix (2026-12-01, user request)

- **Ask:** "মোশন ইফেক্ট না দিতে চাইলে off করার option টা দিও।" — if I
  don't want a motion effect, give me an option to turn it off.
- **What the code had (a real bug, found while building this):** the
  per-scene preset was read from the form, then immediately reset with
  `if scene_preset not in motion_preset_prompts: scene_preset =
  "default"` — but that prompt table only knows the 6 ORIGINAL presets
  (default, camera_push, orbit_360, product_rotate, hand_interaction,
  sewing_demo), and it exists only to make the NiftyVid prompt lookup
  safe. So whenever Variation was off, EVERY other preset — pan_left,
  zoom_in_fast, static, all 14 presets added in §23 — was silently
  reset to "default" and the user's per-scene pick was ignored. The
  §23 tests never caught it because they tested the route allow-list
  and `_ken_burns_exprs` directly, never the render path. This is
  almost certainly why the user felt the Motion Direction "does not
  give a nice effect": his picks were not being applied at all unless
  Variation Auto happened to pick them.
- **Fix (marker `MOTION_PRESET_FIX_V1`):** the NiftyVid prompt now uses
  a separate key (`_niftyvid_preset`, default when the preset is not in
  the prompt table) and `scene_preset` is left untouched for FFmpeg.
- **Off switch (marker `MOTION_OFF_V1`):** a new preset `"off"` —
  first option in every motion selector (generate + batch, scenes 1–4),
  group "বন্ধ", label "মোশন বন্ধ (Off)" — renders the same frozen
  frame as `static` but is a distinct value so the render path can
  honour it: when a scene is Off, Variation Auto never overrides it,
  no zoom/pan jitter is applied, and NiftyVid never generates motion
  for it. `"off"` is deliberately NOT in `VARIATION_MOTION_PRESETS`,
  so auto-pick can never randomly choose "no motion". The preview
  boxes show no animation for Off. Help text on both pages now says
  Off stays still even with Variation Auto. The old `static` preset
  still exists and works as before (Variation Auto may still override
  a `static` pick — Off is the guaranteed switch).
- **Verification (scratch copy in /tmp, mocked TTS + mocked product
  image, real FFmpeg):** `py_compile` OK; `tests/smoke_test.py` PASS
  (markers pinned); `tests/test_motion_effects.py` now 14 tests, all
  PASS — new: off is frozen and never randomly picked, off is the
  first option on both pages, off survives the API allow-list, and a
  REAL render test: `make_video` with all scenes Off + Variation Auto
  (seed 23, whose plan moves Scene 1 with zoom_out_fast) produces a
  Scene 1 whose photo barely changes (first-vs-last mean abs diff
  0.11), while the same plan with a "default" pick changes it ~100x
  more (17.33). Note: frames are never byte-identical even when frozen
  — a shine band sweeps across every clip — so "frozen" is measured
  with a mean-abs-diff threshold (Off < 1.0, moving > 5.0), not a hash
  comparison. Full suite: 42 tests (motion 14, voice 15, Gemini 13,
  quotas) PASS.
- NOT live-verified (needs donal's PC): picking "মোশন বন্ধ (Off)" for
  a scene and making a real video after `git pull` + restart.

## §25 — Social Media posting module (2026-12-01, user request)

- **Ask (Bangla):** "ভিডিও make করলাম, তা তো upload করা দরকার। এই
  portal থেকে FB page, Instagram, TikTok, YouTube, আরো যা যা
  বাংলাদেশে ভালো চলে সেই social media-তে যেন post করতে পারি। 2টা
  option থাকবে — একটা social media add করার option, আরেকটা video
  post করার জন্য।"
- **What was built (marker `SOCIAL_MEDIA_POSTING_V1`):** two admin
  pages in the shared sticky sidebar layout, sidebar entry
  "📣 সোশ্যাল মিডিয়া" after Jobs & Logs.
  - GET/POST `/admin/social` ("সোশ্যাল মিডিয়া যোগ করুন"): one card
    per platform with connected accounts (masked tokens), Connect
    button, per-platform Test / Remove, and a short plain-Bangla
    setup guide per platform including the exact redirect URI to
    register. OAuth client ID/Secret are entered by the user in the
    UI and stored server-side only.
  - GET/POST `/admin/social/post` ("ভিডিও পোস্ট করুন"): pick a
    finished video (`OUT/product_ad_*.mp4` + done jobs), pick one or
    more connected accounts (checkboxes), edit the caption (prefilled
    from the job's product title + CTA scene text — the user's own
    words only, never an invented discount/offer/urgency), post, and
    see per-platform results with the returned post URL on success or
    the EXACT provider error on failure. Accepts `?job_id=` /
    `?video=`; Jobs & Logs rows got a "📣 Post" link for done jobs
    (one-line change in `_admin_control_data`: jobs now carry the
    finished video filename). Fit warnings on the post page when the
    video is not 9:16 / is <3s / >60s (not a Short) / >15 min /
    >300 MB / >1 GB (ffprobe-measured; unknown size/duration shows
    no warning rather than an invented one).
  - OAuth: GET `/admin/social/connect/<platform>` (state in session,
    verified on return) and GET `/admin/social/callback/<platform>`
    (code exchange). Facebook: short token → long-lived exchange →
    `/me/accounts`, every Page saved as its own account. Instagram:
    same Meta app/client (falls back to the Facebook client) → per
    Page `instagram_business_account` saved. TikTok: token exchange
    → user info. YouTube: token exchange → `channels.list(mine=true)`.
    Telegram: no OAuth — BotFather bot token + channel/chat ID, saved
    only after a live `getMe` check.
- **Platforms (endpoint shapes checked against the providers' own
  docs, 2026-12-01):** Facebook Page — multipart `POST
  graph-video.facebook.com/v21.0/{page-id}/videos` (`source`, title,
  description), ≤1 GB (resumable upload for larger files NOT built —
  returns a clear error instead). Instagram Reels — resumable flow
  verified from Meta's docs via multiple sources: `POST
  /{ig-user-id}/media` (`media_type=REELS`, `upload_type=resumable`)
  → raw bytes PUT to the returned `rupload.facebook.com` URI
  (`offset: 0`, `file_size`) → poll `status_code` until FINISHED →
  `media_publish` → permalink; needs a Business/Creator account
  linked to a Facebook Page, no public video URL needed. TikTok —
  Content Posting API: `POST /v2/post/publish/video/init/`
  (`FILE_UPLOAD`, 10 MB chunks) + chunked PUT with `Content-Range`
  + `POST /v2/post/publish/status/fetch/` polling; guide notes the
  TikTok app + scopes need TikTok approval (unaudited posts stay
  private). YouTube — Data API v3 resumable `videos.insert`
  (init → session URI → PUT `Content-Range`), refresh-token storage,
  consent screen must be Production (Testing tokens die in 7 days);
  9:16 + ≤60s becomes a Short automatically. Telegram — Bot API
  `sendVideo` (bot token + channel, bot must be channel admin).
  Manual-only, listed honestly with one line each: WhatsApp, Likee,
  SnackVideo, IMO (no public posting API — download the video and
  post from the app).
- **Auth + storage (security):** tokens + client secrets live ONLY in
  new file `.social_accounts.json` (chmod 600, added to .gitignore,
  same format family as `.api_keys.json`; backup via the existing
  `_admin_backup_local`). Never in the repo, never hardcoded, never
  logged (all stored tokens are stripped by `_social_clean_log`
  before any error/log string is shown), never shown in full
  (masked "••••••" + last 4, like the Gemini keys). Existing secret
  files were not opened, copied or touched. Token refresh where the
  API supports it (YouTube + TikTok refresh tokens); Facebook/
  Instagram Page tokens come from the long-lived user token; expired
  token with no refresh path → clear "মেয়াদ শেষ — আবার Connect
  করুন" error, never a crash. Per-account Test button does a
  read-only check per platform.
- **Scope kept:** posting module only. Motion, voice, narration,
  frames, caption panel, Gemini keys, admin auth untouched; NiftyVid
  still OFF. No credentials invented, no key from GitHub, no fake
  platform. Caption limits enforced where documented (Instagram
  2200, Telegram 1024 chars).
- **Verification (scratch copy in /tmp, mocked HTTP, dummy tokens
  only):** `py_compile` OK; `tests/smoke_test.py` PASS (new marker
  `SOCIAL_MEDIA_POSTING_V1` pinned; new templates
  `admin_social.html`, `admin_social_post.html` required); new
  `tests/test_social_media.py` — 18 tests, all PASS: sidebar entry,
  both pages 200 logged-in / redirect to `/admin/login` anonymous,
  CSRF required, client save masks + chmod 600, Telegram save after
  mocked `getMe`, Facebook callback saves 2 Pages, Instagram
  callback saves the linked IG account, TikTok + YouTube callbacks
  save accounts, state-mismatch callback rejected, per-platform
  publish call shapes (FB graph-video multipart `source`; IG
  container → rupload PUT → poll → publish → permalink; TikTok init
  + 1 chunk PUT + status → share URL; YouTube resumable init → PUT
  → watch URL; Telegram sendVideo → t.me link), exact provider error
  shown (`Invalid OAuth access token. (code 190)`), expired token →
  reconnect error without crash, YouTube refresh mints a new token
  and the post then succeeds (new token saved), Jobs page Post link
  + caption prefilled from the job's CTA scene. Full suite in the
  same scratch copy: 60 unittest tests (social 18, Gemini 13, voice
  15, quotas, motion 14) PASS.
- NOT live-verified (the VM has no real accounts/keys — NO live post
  was made, and none is claimed): donal must on his PC, after
  `git pull` + restart — (1) create his own Meta app / TikTok
  developer app / Google Cloud OAuth client and register the exact
  redirect URI shown on the connect page
  (`http://127.0.0.1:8787/admin/social/callback/<platform>`); (2)
  Connect each platform and press Test; (3) make one real video and
  post it to each platform, checking the returned post URL opens.
  Flagged as most likely to need a fix after that live check: the
  Instagram rupload host/headers and the Facebook `graph-video`
  host (some 2026 docs say Meta now routes video uploads through
  `graph.facebook.com` too), and TikTok's approval/private-post
  behaviour for an unaudited app.

## §26 — Per-platform post fields, preview & thumbnail (2026-12-02, user request)

- **Ask (Bangla):** on the "ভিডিও পোস্ট করুন" page — (1) let me SELECT which
  platforms to post to; (2) a per-platform PREVIEW of what the post will
  look like after posting, selectable per platform; (3) per-platform
  Title / Description / Thumbnail / Tags options — each platform's posting
  rules differ — manageable from this one page.
- **What was built (marker `SOCIAL_POST_FIELDS_V1`):**
  - **Platform selection:** accounts are now grouped by platform
    (Facebook Page / Instagram / TikTok / YouTube / Telegram), each
    account individually checkable; a platform with no connected account
    shows disabled with a short "আগে কানেক্ট করুন" link to /admin/social.
    Posting goes only to the selected accounts (unchanged behaviour).
  - **Live per-platform preview:** tabs (YouTube / Instagram / TikTok /
    Facebook / Telegram) on the same page, updating live as he types
    (title, description, caption, tags, channel/page label from the
    checked account). Works with ZERO accounts connected — preview is
    driven by the selected video + typed fields. Labelled honestly as an
    approximation, not the platform's real rendering.
  - **Per-platform fields** (collapsible sections, the first platform
    with a checked account opens by default): YouTube — Title (100),
    Description (5000 bytes), Tags (500 total, 30 each), Thumbnail;
    TikTok — Title (2200 UTF-16 units, hashtags inline); Instagram —
    Caption (2200); Facebook — Description (5000 app cap); Telegram —
    Caption (1024). Character counters in the UI (bytes for YouTube
    description, UTF-16 units for TikTok) + the same limits enforced
    server-side — over-limit submits are rejected with a clear Bengali
    error before anything is posted, and typed values are kept. The
    shared Caption box stays as the base text that prefills the fields
    (auto-sync unless a field was edited by hand; per-section "Caption
    থেকে আবার নিন" re-syncs). Prefill comes only from the job's product
    title + CTA scene text — nothing invented.
  - **Thumbnail:** default is the video's first frame (ffmpeg, cached
    in the system temp dir, served by new admin-only route
    `/admin/social/frame/<video>`); or upload a JPG/PNG (validated as a
    real image, ≤2 MB — the app's form cap; YouTube itself allows 50 MB).
    The chosen thumbnail shows in every preview and is uploaded to
    YouTube via `thumbnails.set` when YouTube is selected.
  - **Honest gaps (no fake fields):** Instagram and TikTok get NO
    thumbnail upload — the cover is a video frame via their APIs, and
    the UI says so in one line each. Facebook gets NO title/tags fields
    — the `/{page-id}/videos` endpoint takes description only (title is
    still derived from the description's first line, as before).
  - **Backend:** publishers now take a per-platform `meta` dict and
    return `(ok, url, error, note)`; YouTube uses its title/description/
    tags + thumbnail, TikTok its title, Instagram its caption, Facebook
    its description, Telegram its caption. A failed thumbnail upload
    does NOT fail the video post — it is shown as a note with the exact
    API error (e.g. an unverified channel). TikTok no longer silently
    truncates an over-long title — it errors instead.
- **Limits verified (2026-12-02, providers' own docs):** TikTok title
  ≤2200 UTF-16 units (developers.tiktok.com Direct Post reference);
  YouTube title 100 / description 5000 bytes / tags 500 total, 30 each,
  no `<`/`>` (YouTube Data API v3 docs); thumbnails.set needs a
  phone-verified channel; Instagram caption 2200 and Telegram caption
  1024 were already enforced.
- **Bug caught by the new tests:** the Instagram container POST still
  sent the shared caption instead of the per-platform caption — fixed;
  all other publishers already used their meta values.
- **Verification (scratch copy, mocked HTTP, dummy tokens only):**
  `py_compile` OK; `tests/smoke_test.py` PASS (marker pinned);
  `tests/test_social_media.py` now 24 tests, all PASS (6 new: fields +
  preview render with no accounts, platform grouping, publish uses
  per-platform values for all 5 platforms, YouTube thumbnail success +
  verified-channel failure note, server-side limits, frame route
  with a real ffmpeg video + 404s); full suite 66 tests PASS
  (social 24, Gemini 13, voice 15, motion 14, quotas).
- NOT live-verified (VM has no real browser/accounts — no live post
  made): donal must on his PC after `git pull` + restart — open
  /admin/social/post, pick a video, check the preview tabs switch and
  update as he types, set a YouTube title/tags/thumbnail, and post one
  real video to a connected platform.

## §27 — Facebook Page-token paste (2026-12-02, user request)

- **Ask (Bangla):** "tomake access dei tumi kore daw" — donal asked me to
  add the Facebook Page myself. A browser task did create the Meta app
  "Goince Video Post" (App ID 3633200266853338, use case "Manage
  everything on your Page") and added all three permissions
  (pages_show_list, pages_manage_posts, pages_read_engagement — all
  "Ready for testing"). BUT the OAuth callback URL could NOT be
  registered: four save attempts, no error shown, list empty after
  reload, and Meta's own validator says "This is an invalid redirect
  URI for this application". The page shows "Enforce HTTPS" switched ON
  and locked — Meta's Facebook Login for Business enforces HTTPS for
  redirect URIs, so the plain-http loopback URL
  `http://127.0.0.1:8787/admin/social/callback/facebook` is rejected
  (plain `http://localhost` is blocked too; the working alternatives
  are an HTTPS tunnel or a token-based connect). So the OAuth Connect
  button for Facebook is currently unusable for this local http app.
  The Meta setting was NOT changed; the token path was built instead.
- **What was built (marker `FACEBOOK_TOKEN_PASTE_V1`):** a "Token দিয়ে
  যুক্ত করুন — এটাই কাজের পথ" section on the Facebook card of
  `/admin/social`, next to the kept OAuth Connect button and guide:
  - Paste form (password field, `paste_facebook_token` action):
    the token is validated live against the Graph API — `/me`
    (who is this token), `/me/permissions` (granted scopes, with a
    `debug_token` fallback when the Meta client is saved) and
    `/me/accounts`. A token without `pages_manage_posts` is refused
    with a Bangla error naming the missing permission(s); an invalid
    token is refused with Meta's exact error; nothing is saved on
    failure.
  - A **user token** is exchanged for a long-lived one with the saved
    Meta client (`_social_facebook_long_lived`) before its Pages are
    listed, so the saved Page tokens last; then a page picker is
    rendered on the same page (checkboxes, all ticked — the user picks
    which Page(s) to save, never silently the first). The pending
    token + pages live in a server-side temp file (chmod 600, 30-min
    life, deleted after saving); only a random id goes in the session
    cookie — the token never leaves the server.
  - A **Page token** pasted directly is saved straight away (same
    step, `/me` is the Page itself).
  - Saved accounts use the exact OAuth format (`facebook:<id>`,
    platform, label, remote_id, access_token, expires_at None, extra
    with `page_name` + `auth_method: "token"`), so the post page,
    Test/Remove and the existing Facebook publisher work unchanged.
    Pasted accounts show "— Token দিয়ে যুক্ত" in the list.
  - Plain-Bangla guide on the card: Graph API Explorer →
    Meta App "Goince Video Post" → User Token → Add a Permission →
    pages_show_list, pages_read_engagement, pages_manage_posts →
    Generate Access Token → paste here; one honest line that the
    token is only for his own Pages and must never be shared; one
    honest line that the OAuth Connect button is kept but its callback
    URL cannot be registered because Meta enforces HTTPS — token paste
    is the working path for this local app.
  - The OAuth Connect button, its guide, the redirect URI the app
    uses, and Instagram/TikTok/YouTube/Telegram are untouched.
- **Security:** tokens are masked everywhere (•••••• + last 4),
  never shown in full, never logged (`_social_clean_log` on errors);
  the paste form is CSRF-protected like every other admin POST.
- **Verification (scratch copy in /tmp, mocked HTTP, dummy tokens
  only):** `py_compile` OK; `tests/smoke_test.py` PASS (marker
  pinned); `tests/test_social_media.py` now 30 tests, all PASS (6
  new: user token → long-lived exchange → pages list → save only the
  picked page; Page token direct → saved; invalid token → clear
  error, nothing saved; missing pages_manage_posts → refused naming
  it, no page-list call; pasted account posts a video via the existing
  Facebook publisher (mocked graph-video call); connect page renders
  the token form + guide, OAuth Connect kept, anonymous redirects to
  /admin/login). Full suite 72 tests PASS.
- NOT live-verified (VM has no real Facebook account — no live
  connect was made): donal must on his PC after `git pull` + restart
  — (1) App Settings → Basic থেকে App Secret কপি করে Facebook
  কার্ডে Client ID/Secret হিসেবে বসান (App ID 3633200266853338 —
  Secret কখনো চ্যাটে দেখানো হয় না); (2) Graph API Explorer-এ
  Meta App "Goince Video Post" বেছে User Token বানান
  (pages_show_list, pages_read_engagement, pages_manage_posts টিক
  দিয়ে) → token কপি করে "Token যাচাই করুন" চাপুন → Goince Page
  টিক দিয়ে যুক্ত করুন → Test চাপুন → একটি আসল ভিডিও পোস্ট করে
  দেখুন।

## §28 — Remove safety: confirm first, re-add is one click away (2026-12-02, user request)
- **User's worry (verified in code first):** after connecting his Pages
  with the token paste, donal feared that one accidental Remove click
  would lose the Page with no way back. Verified against
  `_social_load` / `_social_save` in `app.py`: **Remove deletes ONLY
  the account row (its token)** — the saved Client ID/Secret in the
  same `.social_accounts.json` is untouched, and the token-paste form
  and OAuth Connect stay on the page. So a removed Page CAN be
  re-added: Facebook needs only a fresh token in "Token দিয়ে যুক্ত
  করুন" (the client is already saved); Instagram/TikTok/YouTube need
  Connect again (client already saved); Telegram needs bot token +
  channel again. **Remove Client is a separate button** ("Client
  মুছুন") — it deletes only the client, never the accounts; the
  accounts keep working, only Connect stops until the client is
  re-saved. Nothing about what Remove deletes was changed.
- **What was built (marker `SOCIAL_REMOVE_SAFETY_V1`):**
  - **Confirm on every removal** (all 5 platforms + Client মুছুন):
    the form's `onsubmit` shows a JS confirm naming the exact account
    ("Goince" মুছে ফেলবেন? …) and the re-add path for that platform;
    cancelling blocks the submit — wired to the form submit, not the
    button click, so Enter-key submits are covered too. The message
    lives in a `data-confirm` attribute (Jinja autoescape), so the
    account name is shown exactly, quotes and all.
  - **Re-add is a real affordance, not a hint:** after any removal
    the flash/notice carries a prominent **"🔗 আবার যুক্ত করুন"**
    button that jumps to that platform's connect form — `#fb-token-paste`
    for Facebook, `#platform-<key>` for the others — and a small
    script focuses the form inside on jump (Connect link when the
    client is saved, else the first input; `hashchange` included, so
    clicking the button focuses too). The target card gets a
    `:target` outline in the existing admin blue. The connect/paste
    form itself is always rendered — never hidden when the account
    list becomes empty (verified by test).
  - The flash message is platform-specific and honest about the
    client state: "Client ID/Secret বসানোই আছে — …" when it survived,
    otherwise what must be re-entered. Unknown account id → old
    "অ্যাকাউন্ট পাওয়া যায়নি।" with no re-add button.
  - **Connected-accounts list polish** (same admin look, no new
    colours): each row shows "যুক্ত" + how it was connected —
    "Token দিয়ে যুক্ত" (token paste), "Connect (OAuth) দিয়ে যুক্ত"
    (OAuth callback — the only other save path), "Bot token দিয়ে
    যুক্ত" (Telegram) — plus the masked token, and only when the data
    exists: added date and token expiry (e.g. TikTok/YouTube OAuth
    tokens). New accounts are stamped with `added_at` in
    `_social_save_accounts` (kept on re-save, never overwritten);
    older accounts simply show nothing there — no date is ever
    invented. Expired accounts keep the existing "মেয়াদ শেষ" warning.
  - **One-line hint under each platform's Remove button:**
    "Remove চাপলে <Platform>-এর সংযোগ ছিন্ন হবে — <re-add path>."
- **Verification (scratch copy in /tmp, mocked HTTP, dummy tokens
  only):** `py_compile` OK; `tests/smoke_test.py` PASS (marker
  pinned); `tests/test_social_media.py` now 37 tests, all PASS (7
  new: Facebook remove → flash + `#fb-token-paste` button + client
  survives + paste form still visible; TikTok remove → `#platform-tiktok`
  button + Connect form still visible; remove_client keeps accounts,
  client gone, button to the platform card; anonymous Remove →
  redirect to `/admin/login`; list shows auth method + added date +
  expiry only where present; unknown account → no button; added_at
  stamped once and kept on re-save). Full suite **79 tests PASS**
  (social 37, Gemini 13, voice 15, motion 14, quotas). One
  template-edit pass corrupted the file (off-by-one line edits
  dropped the `{% for %}` loops, the Test form, the Connect link,
  the `{% block content %}` opener and broke a Jinja comment);
  all were restored line-by-line and the full suite + Jinja compile
  now pass — the repaired template was read back in full before
  pushing.
- NOT live-verified (VM has no real Facebook account — no live
  connect was made): donal must on his PC after `git pull` + restart
  — open `/admin/social`, click any Remove to see the confirm dialog
  (cancel it to check nothing is deleted), and after a real removal
  check the "আবার যুক্ত করুন" button jumps to the token form.

## §29 — Social pages redesigned: professional, advanced, unique (2026-12-03, user request)
- **User's ask:** the two social pages did not look professional, so
  redesign them after studying how the world's video-posting tools do
  it. Design only — zero behaviour change.
- **Patterns used (not copied):** Buffer / Publer / Metricool / Postiz
  (one composer, write once, per-channel live preview, per-network
  text/limits shown where they apply); Later (media-first, preview of
  exactly how the post will look before it goes live); Meta Business
  Suite (two-column composer — edit left, preview right, Preview
  before publishing); YouTube Studio upload (clear step structure,
  fields with visible counters, thumbnail as a real preview); TikTok
  Studio (phone-shaped preview). The result is Goince's own design,
  not a clone of any of them: the app's own palette stays the base,
  platform brand colours appear only as small accents (icon dots,
  card top border, active tab underline).
- **What changed on `/admin/social` (marker `SOCIAL_DESIGN_V1`):**
  platform cards in a responsive grid (single column ≤760px); each
  card has a brand-colour dot + top accent border and a status pill
  ("● Connected (Nটি)" green / "যুক্ত হয়নি" muted); connected
  accounts are clean rows (label + auth method + dates, masked token,
  Test/Remove) instead of a table; the Facebook token-paste panel
  has a brand left border; the manual-only list (WhatsApp / Likee /
  SnackVideo / IMO) is a grid of small cards. The accounts table's
  misplaced `<p>` (a paragraph inside `<tbody>`) now sits correctly
  below the account rows — same text.
- **What changed on `/admin/social/post`:**
  - **Two-column composer:** left = the edit column (video picker,
    caption, thumbnail, destinations, per-platform fields, Post
    button), right = a **sticky** live preview. The main column has a
    numbered step flow (১ ভিডিও → ২ Caption → ৩ Thumbnail → ৪ কোথায়
    পোস্ট করবেন → ৫ প্রতিটি প্ল্যাটফর্মের লেখা), after YouTube
    Studio's step structure.
  - **Phone-frame preview:** the preview now sits in a phone mockup
    (rounded frame + notch + per-platform chrome header with brand
    dot); the preview tabs are underline tabs with a brand-colour
    underline on the active tab. Same tabs, same panes, same live
    update behaviour.
  - **Destination checkboxes** are selectable rows (checked row gets
    the admin blue border); each platform heading carries its brand
    dot.
  - **Theme variables everywhere:** the old hard-coded dark surfaces
    in this page's own styles (`#0b1629`, `#182941`, `#213b5b`,
    `#354b69`, `#c3dcff`) are replaced with the admin's theme
    variables (`--inner`, `--line`, `--text`, `--muted`, `--blue`),
    so the pages follow the theme system instead of freezing one
    palette. NOTE — the admin today is dark-only: `admin_base.html`
    sets `color-scheme:dark` and dark variables; there is no light
    theme in this codebase (no `prefers-color-scheme`, no theme
    toggle). The redesign therefore uses theme variables throughout
    and adds no hard-coded white/black surfaces, so it stays correct
    if a light theme is ever added — but a light theme itself was
    NOT built here.
  - Mobile ≤760px: single column, preview below the form, no
    horizontal overflow (grid clamps with `min(360px, 100%)`).
- **Deliberately NOT changed:** every route, form action, field name,
  id, limit, counter, validation message, preview behaviour, token
  paste flow, OAuth Connect, Test/Remove, the Remove-confirm dialogs
  (`data-confirm` + `onsubmit`) and the "আবার যুক্ত করুন" re-add
  button; all Bangla text is exactly as before (no translation); all
  help text, guides, limit notes and honest-limit lines are kept
  (TikTok/Instagram take no custom thumbnail; Facebook takes
  description only; TikTok approval warning; Meta HTTPS warning).
  No scheduling, no drafts, no analytics — the app posts immediately,
  as before. No new feature of any kind.
- **Verification (scratch copy in /tmp, mocked HTTP, dummy tokens
  only):** `py_compile` OK; `tests/smoke_test.py` PASS (marker
  `SOCIAL_DESIGN_V1` pinned in app.py + both templates); full suite
  **81 tests PASS** (social 39, Gemini 13, voice 15, motion 14,
  quotas) — 2 new: (1) both pages render 200 with every form field
  name, preview tabs, token-paste form, Remove-confirm attribute and
  re-add button; honest-limit lines present; this page's own styles
  contain no hard-coded dark surfaces; anonymous users still redirect
  to `/admin/login`; (2) a mocked post to Facebook + Telegram still
  returns per-platform results with both post URLs. Both templates
  were read back in full after editing — every Jinja block, form,
  field and id is intact, and the preview/counter/resync script is
  byte-identical to before. One test was mine, not the code's: it
  asserted the old hex values were absent from the whole rendered
  page, but `admin_base.html` itself legitimately defines those hexes
  as theme variables — the assertion now scopes to the page's own
  `<style>` block.
- NOT live-verified (VM has no browser — no live visual check was
  done): donal must on his PC after `git pull` + restart — open both
  pages (desktop + phone, both themes if he uses them), check the
  cards, the two-column composer, the sticky phone preview and the
  step numbers, then post one real video to the Goince Page.

## §30 — Social fixes: video preview, thumbnail choice, Page logo, goince-admin skin (2026-12-03, user request)

Donal's four complaints on the redesigned social pages, all fixed in
`SOCIAL_FIXES_V1` (design + small backend additions; no route, field,
limit or behaviour removed):
- **1. Selected-video preview was missing.** `/admin/social/post` now
  shows a real `<video>` player (controls, muted, loop) right under
  the picker, fed by the existing admin-only `/output/<name>` route
  (the admin wall covers it — same session, no new route), plus the
  filename, size (MB) and duration (server ffprobe value on load,
  `loadedmetadata` when the selection changes). If the video cannot
  play, its first frame (`/admin/social/frame/<video>`) is shown
  instead — never a blank box.
- **2. Thumbnail source choice.** Step ৩ is now a choice of three:
  (a) the video's **product photo** — the job's own image
  (`selected_image_url` → `image` → first of `images` from the job
  record, downloaded at post time, JPEG/PNG ≤2 MB, same rules as an
  upload); (b) the video's **first frame** (default); (c) an
  **uploaded JPG/PNG**. A job with no stored product photo gets that
  option disabled with the one-line note "— এই ভিডিওর প্রোডাক্টের ছবি
  নেই". A photo that cannot be downloaded falls back to the first
  frame with a note — it never blocks the post. An attached file is
  still an explicit upload choice (see the incident below). The
  honest limits are unchanged: TikTok/Instagram take no custom
  thumbnail via API; the thumbnail goes via `thumbnails.set` and a
  failure is a note, never a block.
- **3. Facebook Page logo was blank.** The Page's real profile
  picture is now fetched from the Graph API
  (`/{page-id}?fields=picture`, Page token) and stored as
  `picture_url` in the account's `extra` — at connect time (OAuth
  callback, token-paste save, Page-token direct save) and re-fetched
  on every **Test** (`_social_test_account`, Facebook only). It
  renders in the accounts list and in the post page: next to the
  destination checkbox and in the Facebook preview header. The
  picture URL is a Meta CDN link — stored only as a display URL and
  re-fetched on Test, never treated as permanent. Fallback (fetch
  fails or no picture): the Page name's first letter in a
  Facebook-blue circle — never a blank white box. Instagram was NOT
  given the same treatment (its picture field differs); that is a
  separate small change if wanted.
- **4. Goince-admin design language.** The two social pages now use
  the goince.com admin panel's treatment on top of SOCIAL_DESIGN_V1
  (layout unchanged): floating cards with a light shadow, dark-mode
  colour character, gold primary accent (gold "পোস্ট করুন" button,
  gold step numbers, gold "ভিডিও পোস্ট করুন →" link). **Source
  honesty:** the goince repo could NOT be read in this run — the
  read-only clone failed an execution-risk check, so no CSS was
  taken from it. The skin follows the description recorded in
  MEMORY.md (cards float above the background with a light shadow;
  dark-mode colour character; gold buttons) — and the gold hex
  `#d9a441` is an approximation of the documented gold-button accent,
  not the exact goince value. The video-app admin is dark-only (no
  light theme exists), so only the dark-mode character was applied;
  a light theme was NOT built.
- **Incident during the build, fixed:** the first full run failed
  the existing `test_youtube_thumbnail_success_and_failure` — a
  posted thumbnail file with no `thumb_source` was treated as
  "frame", so the upload was silently ignored. Fixed by treating an
  attached file as an explicit upload choice (the pre-choice
  behaviour); the test now passes unchanged.
- **Verification (scratch copy in /tmp, mocked HTTP, dummy tokens
  only):** `py_compile` OK; `tests/smoke_test.py` PASS (marker
  `SOCIAL_FIXES_V1` pinned in app.py + both templates); full suite
  **85 tests PASS** (social 43, Gemini 13, voice 15, motion 14,
  quotas) — 4 new: post page renders the video preview element +
  thumbnail source choice (photo disabled with note when the job has
  no photo, enabled when it does); product-photo thumbnail posts to
  YouTube (mocked download + thumbnails.set) and falls back to the
  frame with a note when the download fails; Page picture fetched on
  Test, stored, rendered in the list + post page, initial-letter
  fallback when the picture call fails; goince skin classes present
  on both pages. Both templates were read back in full after
  editing — every Jinja block, form, field and id is intact.
- NOT live-verified (VM has no browser and no real account): donal
  must on his PC after `git pull` + restart — pick a video and check
  the player preview; check the three thumbnail choices (product
  photo needs a job with a stored product image); press **Test** on
  the Goince line so its logo is fetched, then check the logo in the
  accounts list and the preview header; then post one real video to
  the Goince Page.

## §31 — Frame-picker thumbnail + playing video preview (2026-12-03, user request)

- **Worldwide patterns used.** Thumbnail/cover picking: YouTube Studio
  desktop offers 3 suggested frames or an upload (verified channel);
  the YouTube mobile app lets you pick ANY frame of a Short; Instagram
  Reels "Edit cover" — slide to choose any frame or upload from camera
  roll; TikTok "Select cover" — drag the frame to any point in the
  video, saved before posting (cannot be changed after); Facebook
  custom thumbnail on desktop upload. Previews: Publer ("the most
  accurate post preview in the industry"), Planable and Later all show
  the post exactly as it will look live — the standard is the REAL
  video playing, per platform, with that platform's chrome, not a
  static mockup. This build combines both into one UI.
- **Frame-picker (step ৩, 4th thumbnail source).** "ভিডিও থেকে ফ্রেম
  বাছুন": a scrubber (range slider) over the selected video's duration
  — dragging it seeks the video and shows the live frame — plus 3
  suggested frames (শুরু / মাঝখান / শেষ, like YouTube Studio's
  suggested frames). The suggested thumbnails are captured client-side
  with canvas from an offscreen video element (same origin, so the
  canvas is not tainted) — no extra server round-trip; the live frame
  itself comes from seeking the video element. The chosen frame is
  shown large with its timestamp (mm:ss) and stored as `cover_ms`
  (hidden field, milliseconds). The other 3 sources (first frame /
  product photo / upload) are untouched; the UI makes clear which
  source is active.
- **Which platform gets its cover how.** YouTube: the exact frame is
  extracted server-side with ffmpeg at the picked timestamp
  (`_social_frame_at`, cached like the first-frame helper) and sent via
  the existing `thumbnails.set` path. TikTok: `video_cover_timestamp_ms`
  (the real Content Posting API parameter, in `post_info` of the
  init call) — a rejection surfaces as the exact provider error, never
  silently dropped. Facebook: cover stays the video frame (no
  thumbnail parameter in the API) — the UI says so. Instagram: cover
  stays the video frame — custom thumbnails are not possible via the
  API, and the UI says so plainly next to the picker. A frame that
  cannot be extracted falls back to the first frame with a note — it
  never blocks the post. The timestamp is clamped to the video's
  duration when known (ffprobe), so ffmpeg and TikTok get a frame that
  exists.
- **Playing preview.** Every per-platform preview tab now PLAYS the
  actual selected video (muted, loop, playsinline, autoplay) inside
  the phone frame with that platform's chrome — ONE shared `<video>`
  element moved between tabs (moving it does not restart playback);
  click the video to pause/resume. Switching the picked video switches
  the preview video. On mobile (≤760px) the preview sits below the
  form and still plays. If the video cannot play, its first frame
  shows instead — never a blank box. Two ordering bugs were caught
  during the build and fixed before pushing: the picker reset paused
  the video after playback started, and switching tabs resumed
  playback over a picked frame.
- **Design unchanged.** SOCIAL_DESIGN_V1 two-column composer +
  goince-admin skin (floating cards, light shadow, gold accents) kept;
  the picker and the playing preview sit inside it. All Bangla text
  kept (new strings in Bangla); the TikTok note keeps the exact line
  "কভার ভিডিওর ফ্রেম থেকেই হবে". No scheduling, drafts or analytics.
- **Verification (scratch copy in /tmp, mocked HTTP, dummy tokens
  only):** `py_compile` OK; `tests/smoke_test.py` PASS (marker
  `SOCIAL_FRAMEPICK_V1` pinned in app.py + template); full suite
  **89 tests PASS** (social 47, Gemini 13, voice 15, motion 14,
  quotas) — 4 new: post page renders the frame-picker (scrubber + 3
  suggested frames + hidden cover_ms) and a playing video element in
  the preview; frame-pick posts to YouTube with the exact
  ffmpeg-extracted JPEG frame via thumbnails.set (mocked, real 2s
  test video) and to TikTok with video_cover_timestamp_ms = 1000;
  unextractable frame falls back to the first frame with a note;
  switching the picked video updates both video elements' sources.
  The post template was read back in full after editing — every Jinja
  block, form, field and id is intact.
- NOT live-verified (VM has no browser and no real account): donal
  must on his PC after `git pull` + restart — drag the frame-picker,
  pick a frame, check each platform's playing preview, and post one
  real video to the Goince Page.

## §32 — Facebook custom thumbnail: the `thumb` part + /{video-id}/thumbnails fallback (2026-12-03, correction)

- **Correction.** §31 wrongly said Facebook takes no custom thumbnail
  and the post page said the Facebook cover stays the video frame.
  Meta's own API spec says otherwise, verified 2026-12-03: `POST
  /{page-id}/videos` accepts a `thumb` parameter (multipart binary,
  "Custom thumbnail"), and `POST /{video-id}/thumbnails` sets a
  thumbnail on a live video (image as the `source` part,
  `is_preferred=true` so Facebook shows it; at most 10 MB).
- **How Facebook gets its thumbnail now (SOCIAL_FB_THUMB_V1).** The
  post route passes the already-resolved thumbnail (framepick frame,
  product photo, or upload — the exact same file the YouTube path
  uses) to the Facebook publisher as `thumbnail_path`. The publisher
  attaches it as the `thumb` file part in the same multipart upload
  to graph-video.facebook.com. If Meta rejects the upload with an
  error naming `thumb`, the video is uploaded again without it and
  the thumbnail is then set via `POST /{video-id}/thumbnails`. A
  thumbnail failure in either path is a note in the per-platform
  result ("Thumbnail বসানো যায়নি: ...") — it never blocks or fails
  the post. A successful thumbnail reports "Thumbnail বসানো হয়েছে।"
  With no thumbnail source picked (first-frame default), no `thumb`
  is sent and Facebook uses its default frame, as before. The ≤1 GB
  size rule and exact provider-error reporting are unchanged.
- **UI text fixed.** The post page now says the picked frame goes to
  YouTube, TikTok AND Facebook as thumbnail/cover, and the upload
  note says the image goes to YouTube and Facebook. The wrong lines
  ("Instagram/Facebook-এ কভার ভিডিওর প্রথম ফ্রেমই থাকবে",
  "Instagram/Facebook-এ ভিডিওর প্রথম ফ্রেমটিই কভার হবে") are gone.
  The Instagram note is unchanged — Instagram really takes no custom
  thumbnail via the API; its cover stays the video frame.
- **Other platforms unchanged.** YouTube thumbnails.set, TikTok
  video_cover_timestamp_ms, Telegram, Instagram — all untouched.
- **Verification (scratch copy in /tmp, mocked HTTP, dummy tokens
  only):** `py_compile` OK; `tests/smoke_test.py` PASS (marker
  `SOCIAL_FB_THUMB_V1` pinned in app.py + template + smoke test);
  full suite **95 tests PASS** (social 53, Gemini 13, voice 15,
  motion 14, quotas) — 6 new: Facebook framepick posts with the
  extracted frame as `thumb` in the upload (mocked graph-video call,
  JPEG magic bytes asserted); Facebook product-photo thumbnail sent
  as `thumb`; no thumbnail source sends no `thumb` and still posts;
  `thumb` rejected → retry without it + `/{video-id}/thumbnails`
  attempted with `source` + `is_preferred=true`, post succeeds with
  "Thumbnail বসানো হয়েছে"; thumbnails endpoint also failing → post
  still succeeds with a thumbnail note; post page carries the new
  Facebook thumbnail lines and no longer carries the wrong ones.
  One existing test pinned the old UI string and was updated (the
  string itself genuinely changed). The post template and the
  publisher code were read back in full after editing — every Jinja
  block, form, field and id is intact.
- NOT live-verified (VM has no browser and no real account): donal
  must on his PC after `git pull` + restart — pick a frame (or
  product photo / upload), post one real video to the Goince Page,
  and check the thumbnail on Facebook.

## §33 — Professional frame redesign: clean separated layout, safe zones, background removed (2026-12-03, user request)

- **The complaint.** Donal sent a rendered Bag Sealer frame and said
  the background must go ("background ta tule daaw") — the text and
  the video had become one dark blob ("text ar video ek hoye na"),
  and the photo + title + caption composition looked unprofessional.
  He asked for the code to be checked properly and the video frame
  to be made professional once, so he never has to ask again.
- **The dark-panel finding (checked, not guessed).** His screenshot
  shows a BLACK caption panel with white text — but the code has not
  had a black panel since commit 3e4064f (2026-12-01), which made the
  panel near-white #f8fafc with dark navy text. His video was
  rendered before that fix landed on his PC, so the frame he saw was
  a stale render. The old black panel is gone; this redesign makes
  sure no dark-on-dark frame can come back at all.
- **Background removed.** The blurred photo backdrop and the dark
  palette gradient are gone: the canvas is now a clean flat tint —
  the palette mixed 92% toward white. The `background`
  ("blur"/"gradient"/"black", incl. AD_BACKGROUND) parameter is kept
  for API compatibility but no longer changes the canvas, and
  `_use_blur` is always False — a photo is never blurred behind text
  again. The old dark bars above/below a landscape photo (fault #1
  in §21) cannot recur.
- **Separated layout (FRAME_CLEAN_V2).** New helpers `_contrast_ratio`
  (WCAG), `_frame_safe_zone`, `_frame_layout_v2`, and a rewritten
  `_render_premium_commercial_layers`: a bounded photo card + a real
  visible gap + a solid caption card, all inside the platform safe
  zone. Photo, title and caption are three visibly separate elements
  that can never blend into one blob. The diff is renderer-only
  (lines 2623–3011 of the old app.py; motion pipeline, variation,
  voice, social posting untouched).
- **Safe zones applied (worldwide professional rules, verified
  2026-12-03).** Meta's official 9:16 numbers — ~14% top, ~35%
  bottom, ~6% sides free of text/logos — because Reels/TikTok/Shorts
  cover the bottom with the account name + caption and the right side
  with like/comment/share buttons. 4:5 uses 12%/25%, 1:1 uses 8%/15%,
  16:9 uses 6%/10%. The old caption panel sat at the very bottom of
  the frame — inside the platform-covered danger zone. All readable
  text now lives in the centre safe area.
- **Caption one-line rule.** Title max 2 lines (≤58 chars, unchanged);
  body caption exactly ONE line — cut at the last whole word that
  fits, appending '…'. The full caption stays in the voiceover; his
  words are never rewritten, shortened in meaning, translated or
  invented. Autofit floor raised 0.70 → 0.85: below that, text is
  cut, never shrunk to unreadably small sizes.
- **Contrast measured, not claimed.** WCAG ratios printed by the new
  tests: title 16.30:1, body 11.09:1, brand 7.19:1, price pill
  10.74:1, CTA 16.30:1, "ক্যাশ অন ডেলিভারি" 7.19:1 — every element
  passes AA (4.5:1) and the title/body/pill/CTA pass AAA (7:1). The
  end card keeps a dark card only because its white text passes the
  same measured check.
- **Variation palettes re-checked.** All 8 palettes keep separation
  and contrast (asserted by test); a palette that would break either
  cannot produce a dark-on-dark or light-on-light frame.
- **Honest trade-off.** The bottom ~35% of a 9:16 frame is now
  deliberately empty — that is platform UI territory, not wasted
  space. A frame that fills the bottom with text looks fuller in a
  screenshot but loses the text under TikTok/Facebook's own interface
  on a real phone.
- **Superseded markers.** LIGHT_CAPTION_PANEL_V1, FRAME_FILL_LIGHT_BG_V1,
  CAPTION_AUTOFIT_V1, PRO_FRAME_PRICE_BADGE_V1, PRICE_BADGE_ANCHOR_V1,
  END_CARD_COD_V1 are kept as comments in the renderer (their
  behaviour is replaced by FRAME_CLEAN_V2); smoke_test pins the new
  FRAME_CLEAN_V2 marker.
- **Verification (scratch copy in /tmp):** `py_compile` OK; full suite
  **103 tests PASS** (95 existing + 8 new in tests/test_frame_clean.py:
  text inside safe zone on all 4 sizes; photo/card separated by a
  real gap; contrast passes; caption is one line; autofit never below
  85%; no text overlaps photo or pill; all 8 palettes keep separation
  + contrast; render writes all sizes + end card). Sample frames
  (9:16 photo + end card, 1:1, 4:5, 16:9) were rendered and reviewed
  visually before pushing — clean and separated. Diff against GitHub
  HEAD 6c7eba87 confirmed renderer-only.
- NOT live-verified on a real phone: donal must on his PC after
  `git pull` + restart — re-render the Bag Sealer video with a real
  product photo and confirm the dark panel is gone, the photo and
  the caption card are visibly separate, and the text is readable in
  the middle of the frame.

## §34 — In-app scheduled posting: set a time, the app posts it (2026-12-03, user request)

- **The ask.** Donal wants a schedule-time option on the post page so a
  video can be scheduled — BUT the scheduling must live ONLY in this
  app, NOT as the platform's own scheduled post. When the time comes,
  the app posts it. (He explicitly does NOT want platform-native
  scheduling.) A second idea in the same message — looping a 30-second
  video as a live stream on social media — was answered separately
  (not built here; see below).
- **Post page: "এখনই পোস্ট করুন" vs "সময় ঠিক করে রাখুন".** Step 6 on
  /admin/social/post: two radios + a date+time picker (the browser's
  datetime-local, interpreted as Asia/Dhaka). The submit button follows
  the mode ("📣 পোস্ট করুন" / "🕒 সময়সূচি করুন"); the picker defaults
  to 10 minutes ahead and refuses past times client-side. The schedule
  picker works with zero accounts connected, like the preview. The
  "post now" flow is untouched (one shared per-platform meta builder,
  `_social_meta_for_post`, now serves both paths, so a scheduled send
  builds exactly the payload "post now" would have built).
- **What a schedule stores.** Everything the post page already holds:
  video, selected account ids, caption, per-platform fields, thumbnail
  choice (frame / product photo / framepick + cover_ms / upload).
  An uploaded thumbnail is copied to `.scheduled_thumbs/<id>.<ext>` at
  schedule time (the request's temp file would be gone by send time);
  frame/photo thumbnails are resolved again at send time, exactly like
  "post now" (photo download failure still falls back to the first
  frame with a note, never blocks). Account display labels are stored
  too, so a post still names its accounts if one is removed later.
- **Storage.** `.scheduled_posts.json` (chmod 600, gitignored, like
  `.social_accounts.json`): id, video, account ids + labels, caption,
  fields, thumb choice, scheduled time (UTC epoch + the Dhaka text he
  picked), status, created/sent/claimed times, attempt count,
  per-account results, error, note, late flag. NEVER a token — accounts
  are referenced by id only.
- **The scheduler.** A daemon thread started with the Flask app
  (`_schedule_start_worker()` in `__main__`; never on import, so tests
  stay quiet). One tick at startup, then one tick every 60 seconds.
  Each tick: (1) recover stuck sends, (2) claim due posts, (3) send
  them through the existing `_social_publish_one()` — no duplicated
  upload logic.
- **Honest limit: the app must be RUNNING at the scheduled time.**
  The app (and the PC) has to be up when the time comes — there is no
  external service. If it was off, the post goes out as soon as the
  app starts again, marked "late" (দেরিতে পাঠানো) — never silently
  dropped. This is stated in the UI (post page step 6 + scheduled
  list) and in code. A post claimed more than 5 minutes past its time
  is marked late.
- **No double-send.** A post is claimed (status scheduled → "sending",
  under one lock) BEFORE any upload starts, so the tick and a manual
  "send now" can never both send it. A crash mid-send leaves status
  "sending"; the next tick turns a "sending" post older than 30
  minutes into "failed" with an explicit "check the platform first,
  then press Retry" note — a retry is always explicit, never
  automatic, because the provider may already have the video.
- **Validation re-runs at send time.** Video still there, caption
  ≤5000, per-platform limits re-checked (limits may have changed, the
  video may have been deleted, the file may have been edited). A
  failure records the exact provider error (a single failed account's
  error becomes the post's own error; multi-account failures keep the
  exact error per account in the results). If an account was removed
  after scheduling, that account's result says so in Bengali naming
  the account, and the post stays failed (not deleted).
- **Scheduled list.** /admin/social/scheduled (linked from the post
  page step 6 and the /admin/social top bar, with a count of waiting
  posts): upcoming first (earliest time first), then sent / partial /
  failed / cancelled, newest first. Each row shows the video, Dhaka
  time, accounts, status badge (+ "দেরিতে পাঠানো" when late),
  per-account results with post URLs or exact errors, and: Cancel +
  Edit-time (scheduled only), "এখনই পাঠান" (scheduled) / "🔁 Retry"
  (failed/partial — the Retry note warns to check the platform first
  so a post that already went through is not doubled). Send-now runs
  in a background thread (an upload takes minutes — the browser does
  not wait) and reports "পাঠানো শুরু হয়েছে — রিফ্রেশ করে ফলাফল
  দেখুন।"
- **Statuses.** scheduled / sending / sent / partial (some accounts
  succeeded) / failed / cancelled, plus a `late` flag. "Sending" is
  never shown as final: it either completes or is recovered as failed.
- **The loop-live-stream idea (NOT built).** Donal also asked whether
  a 30-second video could be looped as a live stream on social media
  with an on/off switch. Answer given before building: it is possible
  in principle but it is NOT the same feature and NOT a scheduled
  post — it needs a 24/7 RTMP live stream (ffmpeg streaming the video
  on loop to a platform's live RTMP endpoint), which Facebook Pages
  and YouTube support via a stream key but TikTok/Instagram do not
  offer as a plain API, and it needs the PC + app running the whole
  time (a loop that stops when the PC sleeps is not a live stream).
  It was left out of this build on purpose; if he wants it, it is a
  separate build (RTMP loop streamer + stream-key storage + start/stop
  control), not part of scheduling.
- **Smoke-test repair (pre-existing failure, fixed in this commit).**
  The FRAME_CLEAN_V2 rewrite had dropped two markers the smoke test
  pins — CANVAS_PROPORTIONAL_LAYOUT_V1 and VARIATION_END_CARD_V1 —
  so `tests/smoke_test.py` was failing at HEAD 5bb15410. Both
  behaviours still exist in the new renderer (all geometry is computed
  proportionally from W/H in `_frame_layout_v2`; the CTA end card gets
  its own bigger type + COD line), so the markers are restored there
  as comments — no behaviour change. The smoke test now also pins
  SOCIAL_SCHEDULE_V1 and the new admin_social_scheduled.html template.
- **Verification (scratch copy in ~/workspace, never /tmp):**
  `py_compile` OK; full suite **122 tests PASS** (103 existing + 19
  new in tests/test_social_schedule.py: picker renders with zero
  accounts; schedule stores the right UTC time for a Dhaka date+time
  (UTC+6, no DST); past time refused; accounts + field limits enforced
  at schedule time; post-now unchanged; tick sends only due posts;
  future/cancelled untouched; late flag after a missed time; no
  double-send across repeated ticks; stuck "sending" → failed, never
  auto-retried; cancel / edit-time / send-now via the list page;
  failed send keeps the post + exact provider error, then retry
  succeeds; removed account fails naming it; validation re-runs at
  send time (over-long caption, missing video); uploaded thumbnail
  persists until send and reaches Facebook as the `thumb` part).
  `tests/smoke_test.py` passes (syntax, functions, templates, Jinja
  compile, markers). The scheduler worker was started in-process and
  verified alive + idempotent (second start is a no-op). Diff against
  GitHub HEAD 5bb15410: only additions, plus the one shared
  per-platform meta builder replacing the inline dict in the post-now
  path (same values, same comments, now in the helper).
- NOT live-verified (no real accounts from the VM): donal must on his
  PC after `git pull` + restart — schedule one test post a few minutes
  ahead (Facebook Goince page), leave the app RUNNING, and watch it go
  out at that time; then check the scheduled list shows it as sent
  with the post link. Also try Cancel on a waiting post and Edit-time
  on another. If the app is closed at the scheduled time, the post
  must appear as "দেরিতে পাঠানো" after the next start — that is the
  designed behaviour, not a bug.

## §35 — Loop live streaming (LOOP_LIVE_V1, 2026-12-03)

- **What it is.** A finished video can be looped as a LIVE broadcast
  from the app: new sidebar entry "🔴 লুপ লাইভ" → /admin/social/live.
  Pick a finished video + one destination, choose "বন্ধ না করা পর্যন্ত"
  or auto-stop after 30 min / 1 hr / 2 hr, and Start / Stop. Engine is
  the app's own FFmpeg: `ffmpeg -re -stream_loop -1 -i <video> -vf
  scale=720:1280/pad/drawtext -c:v libx264 -c:a aac -f flv
  <rtmp-url>/<key>` (re-encoded, never stream-copy, so loops restart
  cleanly; -t when a duration is chosen). The FFmpeg child runs as its
  own process group; a monitor thread (every 5s) promotes "starting" →
  "live" after 10s, marks a crashed FFmpeg "failed" with the redacted
  log tail, and notes an auto-stop. Stop is one click: SIGTERM to the
  process group, then SIGKILL, verified gone. Loop count is estimated
  from elapsed time / video length (FFmpeg reports none) and labelled
  "আনুমানিক". History of past sessions is kept (newest first).
- **Destinations (all real RTMP, researched 2026-12-03).**
  - Facebook Page: Live Producer gives server URL + stream key
    (persistent key available). WARNING in the UI, in Bengali:
    Facebook's Live Policies require pre-recorded content to be
    clearly marked as pre-recorded, and Live "should not be used to
    broadcast looping videos" — a continuous loop does not belong on
    Facebook. Built because donal asked for it; the risk is his.
  - YouTube: Studio stream key (rtmp://a.rtmp.youtube.com/live2/).
    BLOCKED in code until he ticks "আমার চ্যানেল ফিরে এসেছে": the
    Goince channel (@Goince1) was removed by YouTube on 2026-10-10
    (Circumvention policy) and the appeal (submitted 2026-12-03) is
    still awaiting a reply — YouTube live cannot start until the
    channel comes back.
  - TikTok: RTMP is real via TikTok LIVE Producer
    (livecenter.tiktok.com/producer) — a FRESH server URL + stream
    key for every broadcast, expiring after inactivity; needs LIVE
    access (18+, 1,000 followers; LIVE Studio opens at 50 followers
    on a 30+ day-old account in most regions). TikTok's LIVE
    guidelines say previously recorded content is not recommended —
    warned in the UI. (This CORRECTS the §34 line that said TikTok
    offers no plain API — that was written before this research.
    There is still no TikTok *posting* API for recorded videos; the
    RTMP live path is a different thing.)
  - Instagram: RTMP is real via Instagram Live Producer — Professional
    account, public, 1,000+ followers; fresh URL + key per session
    (rtmps://live-upload.instagram.com:443/rtmp/); the key dies when
    the Live Producer tab closes, so the tab must stay open and he
    must click "Go live" on Instagram; roughly a 1-hour cap.
  - Custom RTMP: any RTMP(S) URL + key (e.g. Twitch).
  - NOT built: multi-destination simulcast (one session, one
    destination — later build); a fake "TikTok/Instagram post" button
    (there is none — only the real RTMP live path above).
- **Pre-recorded honesty.** The label "Recorded video" is burned into
  the stream with FFmpeg drawtext (white on a dark box, bottom
  centre), ON by default. It is English, not Bangla, on purpose:
  FFmpeg drawtext cannot shape Bengali conjuncts, so a Bangla label
  would render broken — the Bengali wording lives on the page
  instead (a reminder to write "রেকর্ড করা ভিডিও" in the live's
  title on the platform). Nothing is ever presented as happening now.
- **Keys are secrets.** Stream keys live in .live_keys.json (chmod
  600, gitignored, never pushed); TikTok/Instagram keys are meant to
  be pasted fresh per broadcast into the "এই লাইভের Key" field, which
  is never saved. Display is masked (•••••• + last 4); _live_clean_log
  strips keys and full RTMP URLs from logs, errors and the displayed
  command. Starting with no key fails in Bengali naming what is
  missing.
- **Honest limits (in the UI, not hidden).** The app AND the PC must
  stay running while live — a clean shutdown kills the FFmpeg child
  (atexit); a crash leaves the session "ended — অ্যাপ বন্ধ হয়েছিল",
  and the next start tries to kill the orphaned FFmpeg process group
  by its stored PID. The page says plainly to check the platform
  after any restart.
- **Verification (scratch copy in ~/workspace, never /tmp):**
  `py_compile` OK; full suite **141 tests PASS** (122 existing + 19
  new in tests/test_loop_live.py: command construction incl. the
  escaped [wght] font brackets; label on/off; -t only with a
  duration; key redaction in command/log/error; key storage chmod
  600 + masked display; YouTube blocked until restored; missing key
  fails naming the destination; session key not persisted; no
  double-start; stop terminates (mocked) + one history row per
  session; monitor promotes starting→live, crash→failed with log
  tail, auto-stop note; loop estimate; page renders with zero
  destinations + anon redirect; REAL ffmpeg checks — the exact
  filter graph renders a 720x1280 file, and a real FFmpeg against a
  closed localhost RTMP port fails fast and is reported failed, never
  silently live). `tests/smoke_test.py` passes (marker LOOP_LIVE_V1
  + admin_social_live.html pinned). One fix found by the run itself:
  an unclosed stderr pipe (ResourceWarning) — dead children now
  close their streams.
- NOT live-verified (no real keys or accounts from the VM): donal
  must on his PC after `git pull` + restart — open Facebook Live
  Producer, copy the Goince Page server URL + stream key, paste them
  on the 🔴 লুপ লাইভ page and save; start a test loop on Facebook
  and watch it go live, then press Stop and confirm it ends. YouTube
  cannot start until the channel appeal comes back. TikTok/Instagram
  need a fresh key pasted for each live.

## §36 — Reel-style frames: the reference reel is the standard (FRAME_REEL_V1, 2026-12-05)

- **The correction.** Donal sent his own Goince food-chopper reel
  (https://www.facebook.com/reel/1425296882298067, 1080×1920, 20.97 s)
  and said its frame is beautiful and standard — then, seeing the
  FRAME_CLEAN_V2 light-card samples, asked how we could give him that
  instead: "Video formate erokom chilo kemon kore diyeceo. tomar ki
  kono common sense nei?" He was right. The light-card layout
  (§33) was our invention, not his reference. It is REPLACED by the
  reel's own format, measured frame by frame from his video. The
  parent reviewed side-by-side samples (reel_vs_new_9x16.png,
  reel_9x16_photo.png, reel_9x16_endcard.png) and approved.
- **The reel, measured.** Black canvas. The product photo spans the
  FULL WIDTH, centred vertically, occupying roughly the middle ~50%
  of the frame (9:16 photo rect y ≈ 24.5%–65% of H; 1:1 and 4:5
  similar; 16:9 the photo is small, ~37% of the width — see below).
  Bottom black band: product title in white, price in gold
  ("Tk 999") below it. Gold "G" logo watermark top-left of the
  photo. No light canvas, no white cards, no separate caption card,
  no big empty light-grey areas. The reel's own title is TRUNCATED
  mid-word ("4-in-1 Rechargeable Handheld Electric Fo") — the one
  defect we fixed while keeping the look: the title now wraps to 2
  lines and always fits whole, never cut mid-word.
- **New layout (FRAME_REEL_V1, `_frame_layout_reel` +
  `_render_premium_commercial_layers`, marker FRAME_REEL_V1).**
  Pure black canvas (0,0,0) on every palette; photo contain-fit,
  full width, no card, no shadow, no border, no inner pad; bottom
  band bottom-anchored like the reel — white title (bold, autofit
  floor 0.85, wraps to max 2 lines), gold price as plain text (the
  gold pill is GONE — the reel shows plain gold text), brand
  goince.com in muted grey. End card in the same language: big CTA
  in bold white + gold price + "ক্যাশ অন ডেলিভারি" + brand. The
  `background` argument ("blur"/"gradient"/"black") is now inert —
  the canvas is always black. Measured contrast (WCAG, AAA): title
  21.0:1, price 10.7:1, brand 7.2:1. Photo scenes draw NO caption
  line — the scene copy lives in the narration only (see the
  conflict below). Smoke-test marker changed FRAME_CLEAN_V2 →
  FRAME_REEL_V1.
- **Two honest conflicts, kept visible, not hidden.**
  - 9:16 title band sits BELOW the safe bottom (title y ≈ 76–84%
    of H, band bottom ≈ 87%) — exactly like the reel, and exactly
    where Facebook/TikTok's own UI (caption, like/comment/share)
    can cover it. The reel does it, donal wants the reel's look,
    so the layout follows the reel; the test
    `test_safe_zone_conflict_is_reported_not_hidden` asserts the
    layout reports this instead of pretending otherwise.
  - 16:9 photo is small (~37% of the frame width): a landscape
    photo contain-fit in a 16:9 canvas with the band below leaves
    the photo narrow. Same geometry as the reel's approach; no
    fill-crop was applied because cropping would cut the product.
- **What the app does NOT draw.** No gold "G" watermark — the app
  has no such logo asset; brand is the goince.com text line only.
- **Verification.** 146 unittest tests PASS (141 existing + 5 net
  new; tests/test_frame_clean.py rewritten to 13 tests: black
  canvas on all palettes, photo full-width and dominant, title
  fits whole / long titles cut only at word boundaries, band below
  the photo with a gap, price is gold text not a pill, AAA
  contrast, safe-zone conflict reported, no body caption on photo
  scenes, end-card layout, autofit floor 0.85, render matches the
  reel's measured geometry, all palettes the same reel look).
  `tests/smoke_test.py` passes. Samples reviewed visually by the
  parent before pushing.
- NOT live-verified: donal must on his PC after `git pull` +
  restart — render the real chopper video with his own 5 scenes
  (HOOK/PRODUCT/DETAILS/PRICE/CTA, his words), Reels 9:16, Auto
  voice, BGM .mp3/.wav in assets/bgm/ — and check the frames
  match the reel: black bars, full-width photo, bottom band with
  the complete title + gold ৳999.

## §37 — BGM actually reaches the video: two silent failures + on/off toggle + admin BGM page (2026-12-06, user report)

- **The report.** Donal added music (a copyrighted song he downloaded) and
  it was not in the video at all: "bgm ba je copy right music add korecilam
  ta to video ta add hocce na." He asked us to check the code ("code to
  tumi dekhte paro") — and the code proved him right twice. Both were
  silent failures: no warning anywhere, the render just came out without
  music. He then added two requirements to the same work: an explicit
  BGM on/off switch, and adding music from the admin panel without the
  terminal. All four items shipped in this one change.
- **Gap 1 — Variation "Off" silently killed the BGM**
  (`_resolve_variation()`, app.py ~3927). The off-mode plan hardcoded
  `"bgm": None` even when `_collect_bgm_tracks()` had found tracks, and
  the render path mixes BGM only when `_variation_plan.get("bgm")` is
  set — so an Off render had no music at all. The UI label for Off
  ("নিজের Motion সেটিংসই ব্যবহার হবে") promises only motion settings
  apply, so the label was a lie. FIX (BGM_OFF_FIX_V1): the off-mode
  plan now picks `tracks[0]` when tracks exist (`vary_bgm` stays False
  in off mode, so the pick is never random). BGM no longer depends on
  the variation mode; the Off label is now truthful.
- **Gap 2 — .m4a (and .ogg) BGM silently ignored**
  (`_collect_bgm_tracks()`, app.py ~3909). Only `.mp3`/`.wav` were
  accepted. A YouTube-downloaded song is usually .m4a, so it was
  skipped with no warning. FIX (BGM_FORMATS_V1): `.m4a` and `.ogg`
  are accepted too — ffmpeg decodes both natively and the mix chain
  resamples to 44.1k stereo, so they work as-is. The legacy single
  files (`background.m4a/.ogg`, `music.m4a/.ogg`) are accepted as well.
  This matches the audio upload set (`_LIBRARY_ALLOWED_EXTENSIONS`,
  `.mp3/.wav/.m4a/.ogg`) that already allowed them. `assets/MUSIC_README.txt`
  now lists all four formats.
- **Requirement 1 — BGM on/off toggle (BGM_TOGGLE_V1).** An explicit
  "BGM / মিউজিক চালু রাখুন" checkbox, default ON, on the generate page
  (templates/index.html, next to the ভিন্নতা controls) and the batch
  page (templates/admin_batch.html). Backend: `bgm_enabled` flows
  through `_parse_variation_request()` → `_resolve_variation()` →
  the render path. OFF → `plan["bgm"] = None` (no music mixed even
  when tracks exist); ON → the track is picked exactly as Gap 1
  fixed. All three paths carry the flag: the JSON API path
  (`window.collectVariation()` in index.html — a missing checkbox
  element on an old cached page still means ON), the plain-form path
  (`request.form`), and the batch path. Missing key in an old API
  client means ON, so nothing changes for anyone who never touches
  it. The job page shows the BGM state: track name when music was
  mixed ("BGM: song.m4a"), "BGM বন্ধ" when the switch was off
  (index.html result line + async JS text, admin_batch.html recent
  jobs, admin_jobs.html). The plan also carries `bgm_name` for this.
- **Requirement 2 — Admin BGM page (`/admin/bgm`, BGM_ADMIN_V1).**
  Linked from the admin sidebar ("🎵 BGM / মিউজিক", next to Voice
  Settings) and gated by the same global admin wall as every other
  /admin page. Upload: multipart form, server-side extension check
  allowing ONLY .mp3/.wav/.m4a/.ogg (anything else rejected with a
  plain-Bangla error), filename sanitised with `secure_filename`,
  saved into the SAME `assets/bgm/` folder `_collect_bgm_tracks()`
  reads; same-name uploads get a `-2` suffix instead of overwriting.
  Size cap 50 MB with a Bangla error — the global
  `MAX_CONTENT_LENGTH` was raised 2 MB → 64 MB so a 50 MB file
  reaches the route at all (Flask 413s before the view otherwise);
  every other upload keeps its own smaller cap (thumbnail 2 MB).
  List: every `assets/bgm/` track (name, size, duration via ffprobe,
  "—" when unreadable) + legacy root files (`background.*` /
  `music.*`) shown read-only. Delete: per-track POST with a
  confirmation naming the file (same pattern as the social-account
  Remove safety); the delete helper only accepts a plain file name
  directly inside `assets/bgm/` with an audio extension, so path
  traversal cannot touch anything else. The page states the rules in
  Bangla: first track (alphabetical) is the default, "BGM-ও বদলাক"
  randomises when several tracks exist, the generate-page switch
  controls whether any music is mixed. No new secrets, no new config
  files.
- **Verification.** 164 unittest tests PASS (146 existing + 18 new:
  9 in `VariationBgmTests` — off-mode keeps BGM, off-mode with no
  tracks still None, off never varies BGM, auto-mode unchanged,
  .m4a/.ogg collection, toggle off kills BGM in both modes, toggle
  on + off-mode still picks, toggle defaults on — and 9 in the new
  `tests/test_bgm_admin.py` — login wall + sidebar link, upload
  accepts .mp3/.m4a and the saved tracks are exactly what the render
  path reads, upload rejects .exe and over-cap files, upload without
  a file errors, legacy files listed read-only, delete removes only
  the named track, delete refuses traversal/wrong extension, delete
  form names the file, CSRF required). Diagnostic render (scratch
  copy, silent stand-in voice, real .m4a BGM, Variation Off):
  **mean −48.2 dB / max −41.6 dB** — the music bed, vs the no-BGM
  control at **mean −91.0 dB / max −91.0 dB** (near digital silence);
  the suite render test now renders both and asserts the bed sits
  ≥20 dB above the control, because a bare absolute threshold would
  pass on loudnorm noise alone. (An earlier diagnostic run shared
  one temp tree for both renders, so the control was contaminated
  and both measured −48.2 dB — re-run with separate trees before
  trusting the numbers above.)
- NOT live-verified: donal must on his PC after `git pull` +
  restart — upload a song at Admin → 🎵 BGM / মিউজিক (or drop an
  .mp3/.m4a into `assets/bgm/`), leave the "BGM / মিউজিক" switch ON
  on the generate page, render the real chopper video, and confirm
  the music is in it; untick the switch once and confirm a render
  has no music.

## §38 — Cleanup: dead files/options removed, AI scene images kept (2026-12-18, user-approved)

- **Approval.** Donal asked whether the many unnecessary files/options
  in his video generator could be removed. A read-only audit listed
  them as A (dead/broken/duplicate, no live path) and B (working but
  unwanted). He approved removing **all of A and B** ("A আর B সব
  সরাও") with ONE explicit exception: **"AI দৃশ্যের ছবি … eta bade"** —
  the AI scene-image feature stays. Prime rule, his words from
  earlier: "ager ta nosto koro na" (do not ruin what exists). Result:
  `app.py` 10,581 → 9,213 lines (−1,368); `services/vexyl-tts/`
  (13 files, ~3,396 lines), 2 templates, 2 upgrade scripts and 4
  stale docs deleted. The social/scheduled/loop-live code (~3,200
  lines) is untouched — the diff has no hunks in it.
- **A removed.** (A1) Product Images page (`/admin/images` + `/use`,
  template, sidebar link) — its "use" action always errored since
  manual scripts became required. (A2) Script Settings page + the
  hidden script-provider select on the generate page +
  `SCRIPT_API_ORDER` (never read). (A3) Variation palette/panel/
  background: undrawn since FRAME_REEL_V1 (black canvas, gold price),
  yet the job pages still claimed "রং: {palette}" — constants, plan
  fields, renderer params and that display are gone; mode/seed/
  motions/transition/caption_anim/zoom-pan jitter/vary-voice/
  vary-BGM/BGM on-off all kept. (A4) `VIDEO_ASPECT_RATIO` /
  `VIDEO_RESOLUTION` Video Profile controls — size presets always
  overrode them; `_resolve_video_size` is presets-only now (unknown
  → "reels"); `VIDEO_FPS` + `BGM_VOLUME` kept. (A5) Product research
  entirely: 3 buttons, 3 routes (`/api/product-research[-v2|-v3]`),
  `research_reports/` writing, and the `make_video=no` no-video path
  — the generate flow is video-only, his 5 manual scenes always
  required. (A6) Dead code after `app.run()`
  (`enhance_product_image`, `run_full_video_pipeline`; imported
  `rembg`, not in requirements). (A7) ElevenLabs/Google Cloud options
  in Voice Settings + result-label maps. (A8)
  `upgrade_ai_video_studio_v1.py`, `upgrade_free_product_research.py`,
  `ADMIN_FEATURES.md`, `INSTALL_UPGRADE.md`, `QUOTA_MONITOR_V3.md`,
  `README.md` (all stale Nov-30 docs; README even claimed the wrong
  fallback order). `AUDIT.md` and `assets/MUSIC_README.txt` kept.
- **B removed.** (B1) Dead voice backends: ElevenLabs, Google Cloud
  TTS, Vexyl (incl. the whole `services/vexyl-tts/` folder, never
  started by `run.sh`) and the Custom Voice branch. Fallback is now
  simply **Gemini slots 1–8 → free Edge** (gTTS stays inside the Edge
  path). Also gone: their API Management sections, quota rows
  (`voice:googlecloud`, `voice:elevenlabs`), Voice Preview + API
  Test options, model/settings fields, and `google-auth` from
  `requirements.txt` (its only use was Google Cloud TTS).
  `AD_TTS_ORDER` was **kept**: it still meaningfully orders the
  Gemini slots and where Edge sits; dead names in an old saved value
  are filtered out. (B2) Script API stack: `_script_api_request`,
  script key fields (Groq/OpenRouter/Cerebras/Priyo), script model
  settings, `script:*` quota rows + dead-provider live-refresh
  (ElevenLabs/OpenRouter blocks), Custom API registry + its admin
  add/delete UI. API Test is voice-only now. `_load_script_api_env`
  renamed `_load_app_env` (it loads admin keys/settings/.env
  generally). (B3) NiftyVid: `_niftyvid_generate_clip` +
  `make_video` integration + prompt table + `_niftyvid_preset` +
  `NIFTYVID_*` env + Video Profile info card. It never answered in
  live testing (5× 60 s timeouts, §-history 2026-12-01). Ken Burns
  presets are independent and unchanged; the per-scene preset now
  flows straight to `_ken_burns_exprs`, so the old preset-reset bug
  `_niftyvid_preset` guarded against cannot return
  (`MOTION_PRESET_FIX_V1` comment kept at the spot).
- **Kept — the exception, verified.** AI scene images untouched:
  `_generate_gemini_ad_scene_image_v1`,
  `_generate_cloudflare_ad_scene_image_v1`, `make_video`
  integration, Cloudflare API Management section,
  `CLOUDFLARE_*`/`AD_AI_SCENE_MODE`/`AD_AI_IMAGE_MAX`. One catch
  found during the diff review: the Gemini image generator reads
  **`GEMINI_API_KEY`** — the field the audit had filed under "script
  keys". Removing it would have broken the kept feature, so the
  field stays, relabelled "Gemini API Key (AI scene images)" with its
  own API Management section (03), and it is back in the secret
  redaction lists. The 8 Gemini **voice** keys
  (`GEMINI_TTS_API_KEY[_2..8]`) are separate and untouched, as are
  the voice selector, quota/cooldown system, `/admin/usage` (minus
  dead rows), BGM + toggle + `/admin/bgm`, FRAME_REEL_V1, motion
  presets + Motion Off, Batch, Library, Backup & Restore, Security,
  Voice Preview (Edge/Gemini), and the admin login wall.
- **Compatibility notes.** Old stored/API voice values naming a
  removed provider (`elevenlabs`, `googlecloud`, `vexyl`,
  `custom_voice_*`) still resolve to Auto — nothing 500s. Dead fields
  in API posts (`script_provider`, `make_video`) are ignored; a
  `make_video=no` post without scenes now gets the honest 400
  "পাঁচটি scene-এর নিজের লেখা পূরণ করুন" instead of a research job.
  Saved script keys / `custom_apis` in `.api_keys.json` become
  orphaned and unread — the file itself was not deleted or edited,
  and panel saves preserve unknown keys. Dead keys in
  `.admin_settings.json` models are ignored on load; a settings
  backup naming a removed voice provider restores as Auto. Old job
  history records keep loading (extra keys ignored). **Seed
  behaviour:** removing the palette/panel/background RNG draws
  changes what a given variation seed produces vs before — same seed
  no longer reproduces a pre-cleanup video exactly; from now on it is
  stable again.
- **Verification.** Full suite in a scratch copy (no secret files
  copied): **164 unittest tests PASS — same count as before; no test
  was deleted.** Palette tests were rewritten as single-reel-look
  assertions, quota tests retargeted from `script:*`/
  `voice:elevenlabs` rows to `voice:gemini*` rows (same machinery),
  worker-args/batch-specs indices updated for the slimmer tuples.
  `smoke_test.py` (removed function/templates/markers dropped; BGM +
  Cloudflare markers added) and `test_api_quotas.py` PASS. Boot
  check via Flask test client, 80/80: every kept page 200 (generate,
  API Management, control, voice/BGM/usage/library/batch/api-test/
  jobs/social×4/video-settings/backup/security), removed routes
  404 (`/admin/images`, `/admin/images/use`,
  `/admin/script-settings`, `/api/product-research[-v2|-v3]`),
  sidebar links gone, API Management shows Gemini slots + Cloudflare
  + Gemini AI-image key and none of the dead sections, voice
  resolution + `_tts_order` (no keys → `[edge]`; slot 3 key →
  `[gemini3, edge]`; dead names in `AD_TTS_ORDER` ignored),
  variation plan has no palette/panel/background and BGM on/off
  still works in both modes, size presets + unknown→reels, AI image
  functions present and still called from `make_video`, API scenes
  validation, voice preview rejects ElevenLabs.
- NOT live-verified: donal must on his PC `git pull` + restart, then
  confirm — sidebar no longer shows Product Images / Script
  Settings, generate page has no research buttons, API Management
  shows only Voice API Keys + Cloudflare + Gemini AI Scene Images,
  and a normal render (his 5 scenes, Auto voice, BGM switch ON)
  still produces the reel-format video with music. If he ever used
  `AD_AI_SCENE_MODE=gemini`, his saved `GEMINI_API_KEY` should still
  show as Configured in the new section 03.

## §39 — Gallery photos + Facebook Reels format + professional transitions + logo (2026-12-18, user-approved)

- **Approval.** Donal asked for, in his own words across one sitting:
  a different product-gallery photo per scene ("gallery photo"),
  transitions that never feel like a slideshow ("protita photo ta
  jeno slide show mone na hoye professional adds mone hoye", and
  specifically the photo-to-photo moment), the video made "exactly
  in the format Facebook reel videos are in" — dropping the current
  frame treatment if needed — his gold G logo stamped on every
  frame with an admin option to change it later, a control for how
  many seconds each photo stays (default 3), photos cycling in
  rotation until the voice ends, and the photo order changing every
  render (3,1,4 one time, 2,4,1,5 the next). Samples were rendered
  first (two fill variants); donal marked up a sample frame (logo
  onto the photo, title below the photo), the corrections were
  applied, he reviewed the new sample video and approved: "ok. ebar
  thik ace". Nothing was pushed before that approval.
- **Gallery photos (GALLERY_SCENES_V1).** ALL product gallery
  photos are collected — the old 40-photo collector cap, download
  cap and 10-photo preview cap are removed. Batch uses the same
  path. AI scene-image mode is unchanged and still takes precedence
  when enabled; gallery is the default photo source otherwise.
  Every photo sits in the same photo zone at the same size/position
  — no jumping between scenes; the title/price band is unchanged
  during sub-scene photo changes.
- **Seconds-per-photo control.** "প্রতি ছবি কত সেকেন্ড" number input
  on the generate page (`templates/index.html`) and batch page
  (`templates/admin_batch.html`): default **3**, range 1–10, step
  0.5, remembered via localStorage key `goince_photo_interval`
  (shared by both pages). Server clamps 1–10
  (`_clamp_photo_interval`); the value flows through variation
  parse/resolve in both Auto and Off modes. Pacing: slots =
  floor(total narration seconds / interval). The CTA photo counts
  as one slot and holds its whole scene; remaining slots cycle
  through scenes 1–4, allocated proportional to scene duration and
  stretched evenly within a scene, so the average seconds-per-photo
  matches the chosen interval (individual photos can be somewhat
  shorter/longer, e.g. PRICE-scene photos ~1.0 s at a 1.5 s
  interval, because the CTA holds longer). Photos exceeding slots:
  the first slots-many of the shuffled order show, the rest are
  skipped — donal lowers the interval himself to fit more (told to
  him plainly: default 3 s in an 18 s video shows ~6 photos; 1.2 s
  shows all 15).
- **Cycling + shuffle.** Video duration stays locked to the
  narration (script voice ends → video ends). Fewer photos than
  slots: the sequence wraps in rotation until the voice ends
  (5 photos / 30 s / 3 s → 1-2-3-4-5-1-2-3-4-5, CTA holds the
  final slot; 2 photos alternate 1-2-1-2; 1 photo = previous
  behaviour). Order is shuffled per render via the variation seed
  (`_shuffled_photo_sequence`) — always, including Variation Off
  (Off still draws a random seed unless one is fixed; a fixed seed
  reproduces the order). Each pass is a fresh shuffle with every
  photo appearing once before any repeat, and the pass boundary
  never repeats the last photo — the same photo never shows twice
  back-to-back. The hero/first gallery photo need not come first;
  the CTA photo is the next in the shuffled sequence.
- **Facebook Reels format (Variant A, blurred fill)** replaces
  FRAME_REEL_V1's black bars on 9:16: full-screen 1080×1920, an
  enlarged blurred copy of the photo fills the frame, the sharp
  photo sits full-width centred (photo zone x0–1080, y300–1380),
  title + gold price + goince.com in a semi-opaque near-black
  panel with gold outline (x40–888, clearing the right button
  column). A Variant B (designed dark canvas, taller photo zone)
  was rendered as a sample; donal's markup was on Variant A, so A
  shipped. Title wraps fully, never truncated; price is plain gold
  text, no pill; no caption line is drawn on photo scenes
  (narration only, as before). 1:1, 4:5 and 16:9 keep working in
  the same design language, photo zones resized so the panel fits
  below the photo inside the frame (1:1 photo y0–760, panel
  y770–1008; 4:5 photo y40–700, panel y710–911; 16:9 photo
  y0–470, panel y480–643). Contrast on the panel: title/CTA
  19.93:1, price 9.11:1, brand 8.24:1, COD 8.09:1.
- **Title panel below the photo — honest consequence recorded.**
  Per donal's markup ("text title nice hobe"), the panel no longer
  overlays the photo; it sits immediately below the photo's bottom
  edge in the bottom blurred-fill band, as high as that band allows
  (9:16 photo-scene panel y1392–1668, 12 px gap below the photo;
  end-card panel y1392–1835). The Facebook safe line is y1248
  (bottom 35%): the photo-scene panel starts 144 px below it and
  its bottom is **420 px past it — the entire panel is below the
  safe line** (end card bottom 587 px past). So on Facebook the
  caption/page-name/buttons overlay will cover part of the
  title/price area. This was told to donal before he approved, and
  he approved the sample knowing it ("nomuna video er motoi to hobe
  naki?" — yes, exactly like the sample). `safe_violation` now
  reports title/price/brand (cta/price/cod/brand on the end card)
  honestly instead of claiming compliance. If he later wants the
  panel back above the safe line, that is a geometry change only.
- **Logo stamp + admin logo page.** Donal supplied his gold G logo
  (512×512 PNG, gold on dark navy); the navy background was keyed
  transparent (feathered edges, no halo — verified on a
  checkerboard) and it ships as the tracked default
  `assets/logo.png`. Per his markup the stamp sits ON the photo at
  its top-left corner (inset 24 px from the contain-fit photo
  edge, 112×112 on 1080 wide, drop shadow, static while the photo
  zooms) — not above the photo zone; same on the end card and
  other sizes. New admin page `/admin/logo` (sidebar "🖼 লোগো /
  Logo", Bangla labels, admin-gated, CSRF): preview the current
  logo, upload a PNG replacement (extension + real-PNG validation,
  64–4096 px, 5 MB cap, flat background auto-keyed, re-encoded),
  Remove with confirmation. Uploads go to `assets/logo_custom.png`
  and removal writes an `assets/logo_disabled` marker — both
  gitignored, so his custom choice never enters the repo.
  Renderer resolution: disabled → no stamp, else custom, else
  default. Note: supplier photos that already have a G baked in
  will show it next to/under the stamp; clean gallery photos show
  only the stamped logo.
- **Professional transitions (PROFESSIONAL_TRANSITIONS_V1).** Only
  four types (`PROFESSIONAL_TRANSITION_TYPES`): smooth fade,
  slide/push (direction follows the outgoing camera pan), zoom
  (FFmpeg `zoomin`, scale continuity), and dip-to-black into PRICE
  and CTA for emphasis. No page-curl, cube, circle wipe, pixelate
  or long dissolves; legacy crossfade/dip/cut values map onto the
  professional set (no hard cuts). Duration 0.42–0.45 s, clamped
  for short scenes (≥0.18 s, ≤35% of the shorter neighbour). Each
  clip renders join-duration longer so the total stays
  narration-locked and BOTH photos are moving mid-transition — no
  freeze at boundaries; sub-scene photo changes rotate motion
  presets so consecutive photos never move identically. User
  per-scene presets and Motion Off are honoured as chosen
  (explicit identical adjacent presets and Motion Off stillness
  stay). The only hard-cut path left is the emergency xfade-failure
  fallback (plain concat), failure-only.
- **Verification.** Full suite in the repo copy: **194 unittest
  tests PASS** (164 baseline + 30 new), `py_compile` clean, smoke
  test PASS (scratch). New/updated tests: frame fill / safe-zone /
  contrast / no-black-bars, gallery distribution, interval
  default/custom/cap/clamp + control present on both pages,
  cycling rotation + no consecutive repeats + plan durations sum
  to narration, shuffle different-seed/same-seed + pass
  completeness + boundary, transition set / dip into PRICE+CTA /
  slide direction / seed choice, logo upload-replaces /
  remove-clears / invalid-rejected / renderer stamps-and-omits,
  panel-below-photo geometry for all sizes with exact 9:16
  coordinates and safe-overlap amounts, logo on photo and absent
  above it. Diagnostic sample MP4 (10 distinct reel-frame photos,
  1.5 s interval, seed 3, test title, silent stand-in narration +
  reel audio as BGM — Edge TTS unreachable from the build VM)
  verified with ffprobe: 1080×1920, 24 fps, audio present,
  15.000 s; donal watched it and approved the format. Diff confined
  to `app.py`, `templates/index.html`, `templates/admin_batch.html`,
  `templates/admin_base.html`, new `templates/admin_logo.html`,
  `assets/logo.png`, `.gitignore`, tests — social/scheduling/
  loop-live/BGM/voice untouched; no secret files opened or copied.
- NOT live-verified: donal must on his PC `git pull` + restart,
  then render one real video (his 5 scenes, a product with several
  gallery photos) and confirm — full-screen reel format, photos
  changing at his chosen seconds in a different order each render,
  transitions smooth (not slideshow), G logo on the photo corner,
  title/price below the photo, and check on Facebook how much of
  the title panel the caption/buttons cover. Admin → 🖼 লোগো / Logo
  should show his G; upload/remove should take effect on the next
  render.

## §40 — Word-by-word subtitles; all title/price/brand text removed (2026-12-18, user-approved)

Donal asked for subtitles that appear along with the voice "as if
typing" and, over five demo rounds (v1–v5) with marked-up
screenshots, had every piece of drawn text removed step by step:
first the fixed title panel below the photo, then the shrink-wrap
label box that replaced it, then the end-card writings, finally
the title/price/goince.com text on photo scenes too. Final
approved frame: full-width photo + blurred fill + gold G logo on
the photo top-left + word-by-word subtitles — nothing else drawn.
He reviewed demo v5 (10 clean gallery photos, 1.5 s interval,
seed 3, silent stand-in narration + reel audio as BGM) and said
"ঠিক আছে, ফাইনাল করে পাঠাও" (OK, finalize and send it).

- **Subtitles (SUBTITLES_WORD_BY_WORD_V1).** Each scene's
  narration text is burned in word by word, synced to the voice:
  words reveal progressively in place (full-line layout fixed per
  scene, no jumping), the word being spoken is gold, earlier
  words white, bold Bangla 60 px at 1080 wide with black outline
  + soft shadow, centred over the photo's lower area (strip
  y1192–1372, block bottom y1372 on 1080×1920, just above the
  photo's bottom edge), max 3 lines with font shrink for long
  lines. CTA scene subtitled too. Applied as one overlay pass on
  the joined video before audio mux; any failure falls back to
  the unsubtitled video so a render never breaks.
- **Timing method — proportional, with the honest caveat.**
  Neither voice path exposes word-boundary timings (checked:
  narration is one master TTS, scenes are equal slices of it),
  so each scene's words are distributed across its narration
  slice proportional to character length — longer words get more
  time. It reads as typing along with the voice but is not
  frame-exact sync: a word may appear a fraction of a second
  before/after it is spoken. Donal was told this before
  approving.
- **Shaping.** Pillow + RAQM (verified available), never FFmpeg
  text drawing. Bengali conjuncts render correctly — checked
  visually (পেঁয়াজ, কাটতে, রিচার্জেবল) and by test (ক্ষত্রিয়
  স্ত্রী shaped narrower than the naive glyph sum).
- **Toggle.** "সাবটাইটেল চালু রাখুন" checkbox on generate + batch
  pages, default ON, remembered via localStorage
  `goince_subtitles` (same pattern as the photo-interval
  control); flows through parse/resolve in both variation modes
  and both form paths. Missing key = ON (same contract as the
  BGM toggle). OFF = exactly the previous output.
- **No title text anywhere (NO_TITLE_TEXT_V1).** Title, price,
  COD and goince.com text are no longer drawn on any scene —
  photo scenes or end card, all four sizes (9:16, 1:1, 4:5,
  16:9). Dead layout code removed cleanly:
  `_frame_layout_reel(W, H, end_card, fill_variant)` now only
  places the photo zone + subtitle anchor (`subtitle_block_bottom`
  explicit); all label/title/price/COD/brand geometry, fonts,
  contrast measurement and stack code deleted; the renderer
  draws photo + blurred fill + logo only. The safe-zone report
  now honestly lists only `["subtitle"]` on 9:16 — the old
  below-the-safe-line title panel (§39) no longer exists, so
  Facebook caption/buttons have nothing of ours to cover. Price
  and CTA reach viewers through the subtitles (his script
  lines) and the voice.
- **Demo rounds, for the record.** v1 was rejected (raw reel
  frames as stand-ins made the demo look like a video inside a
  video — donal: "video demo amr cawa moto hoye ni"); v2 clean
  photos + compact label; v3 box removed, text only; v4
  end-card writings removed; v5 all title text removed —
  approved. No app-code change was needed between v2 and v5
  beyond the text-removal steps; each demo was frame-checked
  before showing.
- **Verification.** Full suite in the repo copy: **201 unittest
  tests PASS** (194 baseline + 10 new subtitle tests + 1
  shrink-wrap test, −5 frame tests consolidated in the
  `test_frame_clean.py` rewrite for NO_TITLE_TEXT_V1),
  `py_compile` clean, smoke test PASS. New/updated tests: word
  timings sum to scene duration / monotonic / proportional,
  reveal steps cover all scenes incl. CTA, gold/white/unshown
  pixel checks, conjunct shaping, toggle default/off/present on
  both pages, no text-layout keys survive, explicit subtitle
  anchor (block bottom 1372), end-card geometry = photo-scene
  geometry, zero overlay ink below the photo on any scene/size,
  overlay ink is logo-only. Demo MP4 verified with ffprobe:
  1080×1920, 24 fps, audio present, 15.000 s. Diff confined to
  `app.py`, `templates/index.html`, `templates/admin_batch.html`,
  `tests/smoke_test.py`, `tests/test_frame_clean.py`, new
  `tests/test_subtitles.py` — social/scheduling/loop-live/BGM/
  voice/gallery/transitions/logo untouched; no secret files
  opened or copied.
- NOT live-verified: donal must on his PC `git pull` + restart,
  then render one real video with his 5 scenes and confirm —
  subtitles appear word by word with the real Bangla voice
  (timing close enough), current word gold, no title/price text
  anywhere, logo on the photo corner, and the subtitle toggle
  on the generate page turns them off/on. Demo had no voiceover
  (Edge TTS unreachable from the build VM), so real-voice sync
  is the one thing only his PC can prove.

## §41 — Supplier demo-clip option (2026-12-18, user-approved)

Donal approved the remaining-feature list item "supplier demo
clip" ("koro"), asked that it stay an OPTION ("eta optiona
rekho"), reviewed the demo, and closed with "aro check kore
tumi kor ami pore real video dekhe video add kore nibo"
(check more and do it yourself; later I'll watch a real video
and add clips myself) — approval to finalize. Demo frames were
re-checked at 2 s / 6.5 s / 8.5 s / 14 s before pushing: clip
scene full-width with logo + subtitle, photo scenes and end
card clean, no title text anywhere.

- **Optional upload.** "সাপ্লায়ারের ডেমো ক্লিপ (ঐচ্ছিক)" box on
  both the generate and batch pages (batch: one clip shared by
  the whole batch) with file upload, instant preview, file
  name + duration, and a "ক্লিপ সরান" remove button. No clip
  uploaded = exactly the previous output (plan unchanged,
  covered by test).
- **Validation and limits.** MP4/MOV/WebM only, 200 MB cap;
  ffprobe must confirm a real video stream — renamed
  non-videos are refused and deleted. Bangla error messages.
  Upload/remove routes are CSRF-checked. Clips are stored
  under `supplier_clips/` in the app folder, gitignored —
  user media never enters git.
- **Placement.** Select: HOOK / PRODUCT / DETAILS (default —
  real use shown while the details are spoken) / PRICE / CTA /
  "ছবির সাথে ঘুরবে" (rotate in the gallery sequence like a
  photo, one photo-interval slot at a seed-chosen position;
  the CTA photo still holds its scene). Scene placement
  replaces that scene's photos for the whole scene duration;
  other scenes keep the shuffle/cycling/interval/motion rules
  (§39). Total duration stays locked to the narration.
- **Rendering.** The clip is contain-fit full-width into the
  same photo zone as photos, blurred fill made from the clip
  itself, gold G stamped top-left at the same size/inset,
  word-by-word subtitles (§40) burned over it, professional
  xfade in/out. Motion preset is forced static for the clip
  (it already moves); neighbouring photos are adjusted so
  motion does not repeat across it. **Clip audio is muted** —
  narration + BGM play over it.
- **Trim/loop rule.** Clip longer than its slot: the CENTRE
  segment plays (skips supplier intros/outros with logos).
  Clip shorter than its slot: it loops to fill the slot.
- **Demo honesty.** The demo stand-in clip was donal's old
  reel cropped to its photo area — itself a photo slideshow
  with crossfades, so it briefly darkens mid-crossfade around
  7.5 s; that is the source clip, not the feature. A real
  supplier clip of hands using the product moves smoothly.
  The reel's baked-in G was removed from the stand-in; real
  supplier clips will not have one. Demo had no voiceover
  (silent stand-in narration + reel audio as BGM, as before).
- **Verification.** Full suite in the repo copy: **220
  unittest tests PASS** (201 baseline + 19 new in
  `tests/test_supplier_clip.py`: upload validation
  good/bad/oversize/renamed, scene assignment incl. CTA and
  missing-scene fallback, rotate slot math, trim/loop math,
  muted-audio args + rendered visual, no-clip unchanged, UI
  controls on both pages), `py_compile` clean, smoke test
  PASS. Diff confined to `app.py`, `templates/index.html`,
  `templates/admin_batch.html`, `.gitignore` (supplier_clips/),
  new `tests/test_supplier_clip.py` —
  social/scheduling/loop-live/BGM/voice/gallery/transitions/
  logo/subtitles untouched; no secret files opened or copied.
- NOT live-verified: donal must on his PC `git pull` +
  restart, then render one real video with a real supplier
  clip uploaded and confirm — clip plays in the chosen scene
  full-width with logo + subtitles, clip audio muted under
  his Bangla voice, trim/loop behaves, and removing the clip
  returns to photo-only output.

## §42 — Midnight Neon admin theme (2026-12-18, user-chosen design)

- Donal asked how the admin panel would look with a proper
  design; 4 style demos of the same generate screen were shown
  (Midnight Neon / Dark Gold / Clean Light / Glass Dark) and he
  picked **1. Midnight Neon** — deep navy background with
  cyan/violet/magenta radial glows and a faint grid,
  cyan→violet→magenta gradient accents (brand, page headings,
  active sidebar item, primary buttons), glass cards
  (translucent navy, blur, 18px radius), matching the
  live-chat console look he chose the same day.
- **Design only, zero behaviour change.** Applied through the
  shared theme layer in `templates/admin_base.html` (CSS
  variables + component styles), so every admin page gets it:
  generate (`index.html`, standalone — themed separately),
  batch, dashboard, API management, voice settings, BGM, logo,
  usage, library, API test, jobs, social, social/post,
  scheduled, loop live, video profile, backup, security, and
  the login page (`admin_login.html`, standalone — themed
  separately). All Bangla labels, layout structure, controls,
  ids and form fields are exactly as before.
- Page-specific hardcoded colours from the old blue/gold
  palette were remapped to the neon palette in 11 templates
  (batch, BGM, library, logo, social, social live, social
  post, scheduled, usage, voice, index) — including the old
  gold `.sp-gold-btn` becoming the neon gradient, and dark
  red/amber/green usage-status text lightened for contrast on
  the navy background. Platform brand colours (Facebook blue,
  Instagram pink, etc.) kept.
- **Verification.** App booted in scratch; generate, social
  and batch pages screenshotted at 1440px and visually
  checked against the mockup — gradient heading/active nav/
  buttons, glass cards, readable text, no overlap, sidebar
  and forms complete (login page checked too). Two faults
  found and fixed before pushing: native grey selects on the
  generate page, and the washed-out former-gold button.
  Full suite: **220 unittest tests PASS** (unchanged count —
  no test asserted old colours), smoke test PASS.
- NOT live-verified: donal must on his PC `git pull` +
  restart, then open the admin panel and confirm the new
  look on his own screen.

## §43 — Admin panel professional UI fix pass (2026-12-18)

- Donal approved the full fix list ("সবগুলো ঠিক করে দাও")
  after the Midnight Neon theme (§42) still left the panel
  looking unprofessional in places. **Design/display only —
  no behaviour change:** same routes, form fields, ids,
  settings keys and logic; `app.py` changes are display-only
  (Bangla model/key/quota labels and dashboard counts).
- **Consistent Bangla labels** across every admin page
  (model names, key/quota wording, status text), replacing
  mixed English/developer wording; developer and stale text
  removed.
- **Sidebar rebuilt** as shared includes
  (`templates/_admin_sidebar.html`,
  `templates/_admin_ui_style.html`,
  `templates/_admin_ui_script.html`): SVG icons (no emoji),
  grouped কাজ / সোশ্যাল / সেটিংস, and a visible লগআউট item.
- **Styled upload boxes** (drag/drop-style file pickers
  instead of bare native inputs), clear **button hierarchy**
  (one primary gradient action per card, quiet secondary
  buttons), and **quiet delete/remove** actions (no loud red
  blocks).
- **Mobile:** hamburger menu for the sidebar, responsive
  layout with no horizontal overflow.
- **Per-page fixes:** generate page now uses the sidebar
  shell with a sticky generate button; dashboard shows real
  stats/counts; compact API-management rows; equal-height
  social account cards; social-post preview placeholder;
  loop-live double-highlight fix + accordion sections;
  library row alignment; Bangla usage cards; friendlier
  voice/video controls; centred login card; batch page
  duplicate title removed.
- Templates touched: `admin_base`, `admin_control`,
  `admin_panel`, `admin_voice`, `admin_video_settings`,
  `admin_backup`, `admin_security`, `admin_api_test`,
  `admin_login`, `admin_bgm`, `admin_logo`, `admin_jobs`,
  `admin_library`, `admin_usage`, `admin_social`,
  `admin_social_post`, `admin_social_scheduled`,
  `admin_social_live`, `admin_batch`, `index` (all `.html`),
  plus the three new `_admin_*` includes above.
- **Tests updated** (old labels/classes only, no assertion
  weakened): `tests/test_gemini_selection.py`,
  `tests/test_motion_effects.py`, `tests/test_bgm_admin.py`,
  `tests/test_logo_admin.py`, `tests/test_social_media.py`.
  Full suite in the repo copy: **220 unittest tests PASS**,
  `py_compile` clean. Visually verified in scratch
  (generate page + mobile view: grouped Bangla sidebar, SVG
  icons, upload box, toggles, 4 motion cards, mobile
  hamburger, no overflow).
- Honest notes: social-post platform tabs use short labels
  (YT/IG/TT/FB/TG) to fit; setup-guide proper nouns
  (provider/platform names) remain in English where they are
  names, not UI wording.
- NOT live-verified: donal must on his PC `git pull` +
  restart, then open the admin panel (desktop + phone) and
  confirm the professional look, sidebar groups, upload
  boxes and mobile menu on his own screen.

## §44 — AI extra photos (2026-12-18)

- Donal approved "AI দিয়ে ৩টা বাড়তি ছবির অপশন যোগ করো":
  AI looks at the product photo and makes 3 extra photos of
  the SAME product, which join the gallery rotation.
- **Engine:** Gemini image editing (`gemini-2.5-flash-image`,
  env `AI_EXTRA_PHOTOS_MODEL` override) via
  `generativelanguage.googleapis.com` `generateContent` with
  the product's first gallery photo as inline reference image
  and one prompt per shot: (1) different three-quarter angle
  on a clean studio background, (2) realistic home/kitchen
  lifestyle setting, hands-free, (3) close-up detail. Every
  prompt insists on the same product identity (shape, colour,
  logo, construction) and forbids invented text/watermarks.
  The key is the existing `GEMINI_API_KEY` already stored for
  AI scene images (Admin → API সেটিংস, field relabelled
  "Gemini API Key (AI দৃশ্য ও বাড়তি ছবি)"); it travels in the
  `x-goog-api-key` header, never in the URL.
- **UI (generate page only):** "AI দিয়ে ৩টা বাড়তি ছবি
  (ঐচ্ছিক)" box after the supplier-clip box. Button →
  progress text → 3 thumbnails with per-photo "ভিডিওতে
  রাখুন" toggle (default kept) and "সরান" remove, plus
  "আবার বানান" regenerate (old set deleted server-side).
  Changing the product link clears the set. Honest warning
  in the box: "AI ছবিতে প্রোডাক্টের চেহারা একটু বদলাতে
  পারে, দেখে নিন।" Batch page intentionally unchanged —
  AI photos are per-product and a batch has many products,
  so a shared set would put one product's photos in another
  product's video.
- **States:** no key → Bangla message pointing to API
  সেটিংস (`code: no_key`), checked before any fetch/API
  call; quota (429), key-rejected (400/401/403), network
  and non-image responses each get an honest Bangla error;
  partial success keeps the photos that worked with a
  "৩টার মধ্যে Nটা" warning. Every failure leaves normal
  video generation working without AI photos.
- **Storage/validation:** generated JPEGs under gitignored
  `ai_photos/` (push script also skips the folder), 12 MB
  payload cap, PIL-validated real image ≥256px, resized to
  ≤1400px; ids are server-minted 32-hex (traversal refused);
  a sidecar records the source product link and kept ids
  are validated against the generate link, so one product's
  AI photos cannot land in another product's video.
- **Render:** kept ids flow through the plain form
  (`ai_extra_photo_ids` hidden field) and the async API
  into `make_video(ai_extra_photos=...)`; loaded photos are
  appended to the gallery pool after the real gallery (hero
  stays the real first photo), so shuffle/cycling/
  photo-interval rules apply unchanged. No kept photos =
  exactly the previous output (covered by test).
- **Tests:** new `tests/test_ai_extra_photos.py` (18 tests,
  all Gemini HTTP mocked — the VM cannot reach Google APIs,
  no live result faked): request shape (image+prompt, key
  header, model), 3-photo flow, partial success, no-key,
  quota/API/network errors, non-image refusal, keep/remove,
  mismatch + traversal refusal, gallery-pool inclusion,
  no-photos unchanged, route generate/preview/remove, page
  UI, plain-form + async-API plumbing. Full suite:
  **238 unittest tests PASS** (220 baseline + 18 new),
  `py_compile` clean.
- **Demo:** UI screenshot with a mock result state
  (stand-in gallery photos, labelled as a UI demo in the
  shot) at `frame-samples/ai-photos/demo_ui.png`,
  visually verified (button, warning, 3 cards with
  keep/remove, regenerate).
- NOT live-verified: real generation needs donal's Gemini
  key on his PC (key creation was stuck at AI Studio on
  2026-12-18). On his PC: `git pull` + restart, paste the
  key in API সেটিংস, enter a product link, press
  "AI দিয়ে ৩টা বাড়তি ছবি বানান", check the product still
  looks like itself, keep/remove, then render and confirm
  kept photos rotate with the gallery.

## 45. Render progress steps + script duration estimate + inline preview/post (2026-12-18, donal: "ALL ADD KORO")

Three professional-UX improvements, rendering itself unchanged:

- **Render progress steps (RENDER_PROGRESS_STEPS_V1):** the
  generate overlay now shows the five real pipeline stages —
  প্রোডাক্টের তথ্য আনা → ভয়েস তৈরি → ছবি সাজানো → ভিডিও
  বানানো → শেষ — with done (✓) / current (pulsing) / pending
  states. Steps are derived server-side (`_render_steps`) from
  the job's actual progress value, which is set at real pipeline
  points (fetch 5-30, voice 35, AI photos 46-58, a new real
  "ছবি সাজানো হচ্ছে…" point at 55 before the visual plan
  renders, visuals 60-88, finalise 97, done 100). The old
  client-side percentage creep (displayed+0.85 towards a
  ceiling) is REMOVED — the bar shows exactly what the server
  reported, never a faked percentage. On error the reached
  stage is marked failed (✕) and the result box names it
  ("যে ধাপে আটকেছে: …") with the Bangla error. `/api/ad-progress`
  returns `steps` + `current_step`; job summaries and the
  batch jobs table show the current step label live (batch
  polling updates it, no reload).
- **Script duration estimate (SCRIPT_DURATION_ESTIMATE_V1):**
  generate + batch pages show "আনুমানিক ভিডিওর সময়" under
  the 5 script boxes, updating as donal types: per-scene chips
  + total, Bangla numerals. Maths shared with
  `_script_duration_estimate` in app.py: ~2.2 Bangla
  words/second + 0.35s per sentence ender (।.!?) + 0.15s per
  comma/semicolon/colon/dash. Labelled আনুমানিক — the real
  length stays locked to the actual voice. Warnings: a scene
  >2× or <0.4× the average of filled scenes, total >60s
  (long for Reels), total <10s (too short).
- **Inline preview + one-click post (INLINE_PREVIEW_POST_V1):**
  the finished video already played inline; it now has three
  actions under the player: MP4 ডাউনলোড, সোশ্যাল মিডিয়ায়
  পোস্ট করুন (opens `/admin/social/post?video=<name>&job_id=<id>`
  with this exact video preselected — `post_url` from the
  progress API; preselect verified by test against the real
  post page), and আবার বানান (নতুন ভিন্নতা) which clears the
  variation seed and re-renders from the script editor. The
  plain-form result and finished batch rows get the same
  download/post/again links.
- **Tests:** new `tests/test_progress_duration.py` (12 tests):
  step ranges/states/error-failed/done, duration maths +
  warnings, progress API steps + post_url + real post-page
  preselect, generate/batch page UI, no fake-creep code.
  Full suite: **250 unittest tests PASS** (238 baseline + 12
  new), `py_compile` clean.
- **Demo:** `frame-samples/progress/demo_duration.png`
  (typing → মোট ≈ ২২ সেকেন্ড with per-scene chips),
  `demo_progress.png` (55%, ছবি সাজানো current, first two
  steps ✓), `demo_result.png` (inline player + three action
  buttons). Job state for the progress/result shots was
  simulated via Playwright route mock; the UI code, duration
  maths and the demo MP4 player are real. Visually verified.
- NOT live-verified on donal's PC: `git pull` + restart,
  type a script and watch the estimate, render one real
  video and watch the steps, then post it from the new button.

## 46. Social media + loop-live professional fix (2026-12-18, donal: "সোশ্যাল আর লাইভের সব ঠিক করে দাও")

All 19 audit items (SOCIAL_PRO_V1), posting/scheduling/live logic and
safety rules unchanged (claim-before-send, no double-send, YouTube
gate, recorded-video label):

- **Connect page:** Facebook Token path is now FIRST and prominent;
  the dead Client ID/Secret + OAuth fields and the token guide are
  collapsed ("উন্নত অপশন" / "কীভাবে Token নেবেন"). Connected-summary
  chips at the top (Goince ✓ · Moner Abeg ✓). Token health per
  account: last Test time + outcome (stamped on every Test), expiry
  warning when a known expiry is ≤7 days away, "never / 30+ days not
  tested" warning otherwise — timestamps only, never token values.
  Manual platforms (WhatsApp/Likee/SnackVideo/IMO) collapsed into one
  compact section with a real video-download button + picker.
- **Post page:** sticky phone preview (desktop) / collapsible preview
  (mobile, on top). Main caption live counter (n/5000) with
  Instagram 2200 / Telegram 1024 limit warnings. Caption templates +
  hashtag sets: save named templates, one-click insert, edit, delete
  (`.caption_templates.json`, gitignored; fetch CRUD, no nested
  forms). "সবগুলো বেছে নিন" select-all; with zero accounts one clear
  connect prompt instead of five dead rows. Thumbnail upload box only
  visible when "নিজের ছবি আপলোড" is chosen. Duplicate-post warning:
  posting the same video to an account it already succeeded on is
  blocked with a Bangla warning + explicit "তবুও পোস্ট করুন"
  override (applies to post-now and scheduling). Best-time hint
  (রাত ৮–১০টা) by the schedule picker.
- **Post history (new `/admin/social/history`, sidebar link):** every
  post attempt — post-now and scheduled sends — is recorded
  (`.post_history.json`, gitignored, account ids/labels/results only,
  NO tokens): date, video thumbnail/name, caption, per-platform
  results with post links, failure reasons, and an explicit
  "আবার পাঠান" retry that re-sends only the failed accounts through
  the scheduled-send path. History starts from this build — older
  posts were never recorded and are not invented.
- **Scheduled page:** weekly bulk schedule — up to 7 videos, daily
  time (default রাত ৯টা), start date, one action creates one post
  per day; a caption template can apply to all. Week strip (next 7
  Dhaka days with counts/times), upcoming grouped by day
  (আজ/আগামীকাল/weekday) with "আর কতক্ষণ পরে" relative time. Caption
  edit for scheduled posts (per-platform fields that still equal the
  old caption follow; customised fields untouched).
  "অ্যাপ চালু থাকতে হবে" is one short line + expandable detail.
- **Loop live:** Start button disabled with a clear hint when no
  video exists/selected; selected-video thumbnail preview before
  starting; choosing a destination shows only that destination's key
  panel + one clearly-labelled session-key field (persistent vs
  per-live wording). Live status card: elapsed clock (HH:MM:SS),
  connection state, prominent stop, 5-second status polling
  (`/admin/social/live/status.json`, no key/URL) instead of page
  reloads, optional alert sound on failure. Optional auto-reconnect
  (default on in the form): if FFmpeg drops, up to 3 reconnect
  attempts 10s apart using in-memory context only (the key is never
  persisted, logged or exposed); after 3 failures it marks failed
  honestly — the platform session itself may have ended, which no
  reconnect can fix.
- **Tests:** new `tests/test_social_pro.py` (18 tests): template
  CRUD + route, history record/duplicate/retry, post-now history +
  duplicate block/override, bulk schedule + validation, caption
  edit, relative/day labels, token-health stamp + expiry warning,
  connect/post/scheduled/live page UI, live status JSON (no key),
  auto-reconnect attempt. Existing social/schedule tests updated
  only to clean the two new state files and to override the new
  duplicate warning where a test posts the same video twice.
  Full suite: **268 unittest tests PASS** (250 baseline + 18 new),
  `py_compile` clean.
- **Screenshots:** `frame-samples/social-fix/fixed_connect.png`,
  `fixed_post.png`, `fixed_history.png`, `fixed_scheduled.png`,
  `fixed_live.png` (1440px) + `fixed_post_mobile.png` (390px), all
  0px horizontal overflow, visually verified (seeded dummy accounts
  Goince/Moner Abeg, one template, one history entry, one scheduled
  post; no real tokens).
- NOT live-verified on donal's PC: `git pull` + restart, Test on
  Goince (health stamp appears), post one real video (history +
  duplicate warning on a second try), bulk-schedule a week, and a
  short loop-live to see the clock/connection card.

## 47. Scene-motion tick mark (2026-12-19, donal: "rakho tobe ekta tik mark rakho oi tik mark ta on korle video te on hobe na korle add hobe na")

- Donal found the scene-motion presets unprofessional-looking and asked
  to keep them behind a tick mark: tick ON = motion in the video,
  tick OFF = no motion added. Existing presets are unchanged.
- **UI:** "দৃশ্যের মোশন চালু রাখুন" tick at the top of the scene-motion
  box on both the generate and batch pages, default ON, remembered via
  localStorage `goince_motion` (shared by both pages, like photo
  interval / subtitles). The label says plainly that with the tick off
  the photos stay still and only the photo-change transitions happen.
- **Tick ON:** exactly the previous behaviour — per-scene presets,
  per-scene Motion Off, Variation Auto motions and jitter all as before.
- **Tick OFF:** every photo is completely still (static preset, zoom
  held at 1.000, no pan, no jitter) on every scene including the CTA
  end card and sub-scene photo changes. The tick wins over per-scene
  presets, Variation Auto and explicit motion overrides
  (`_resolve_variation` forces static motions; `_effective_scene_motions`
  returns static + off for all scenes; `_visual_motion_plan` — the
  extracted sub-scene rotation — never rotates or "fixes" the photo
  after a supplier clip back into moving). Professional transitions
  between photos (fade / dip-to-black into PRICE and CTA) STAY — they
  are separate from motion. The supplier clip is unaffected (it already
  moves); subtitles, logo and BGM are unchanged.
- **Server contract:** `motion_enabled` in the variation request;
  missing/None means ON, so old API clients and old posts keep today's
  motion. Plain-form posts send a hidden `off` plus the checkbox `on`,
  so an unchecked tick is explicit while a form with no field at all
  (old cached page) still defaults ON (`_form_motion_enabled`).
  Job/variation summaries show "মোশন বন্ধ" when the tick is off.
- **Tests:** new `tests/test_motion_toggle.py` (14 tests): missing =
  ON (parse/resolve/form), explicit values, tick ON auto + variation-off
  behaviour unchanged, tick OFF static plan with no jitter and no
  override re-enabling, all scenes incl. CTA static with frozen zoompan
  expressions, sub-scene + after-clip photos stay static, tick-ON
  rotation/clip behaviour unchanged, transitions stay when OFF
  (dip into PRICE/CTA), display text, tick present + checked +
  remembered on both pages, API and batch posts carrying the tick.
  Full suite: **282 unittest tests PASS** (268 baseline + 14 new),
  `py_compile` clean.
- **Screenshot:** `frame-samples/motion-toggle/demo_tick.png` (generate
  page motion box with the tick ON, visually verified).
- NOT live-verified on donal's PC: `git pull` + restart, render one
  video with the tick off (photos still, transitions only) and one
  with it on (motion as before).

## 48. Platform logos + social-page professional fix (2026-12-19, donal: "Facebook Page add koreci page e facebook er logo thakbe. je social media r page add korbo sei social media er logo add korbo. r ekhane onek unprofessional jinish royeche ja tumi check koro ni. check kore issue fix koro")

- **Real platform logos everywhere** (`templates/_social_brand.html`,
  one shared Jinja macro, inline SVG, no external assets/CDN):
  Facebook, Instagram, TikTok, YouTube, Telegram + WhatsApp / Likee /
  SnackVideo / IMO (manual section) + RTMP (loop-live custom). Used in
  connect card headers, connected chips (avatar + name + platform +
  ✓, so two accounts both named "Goince" on different platforms are
  distinguishable), post destination headings/rows, per-platform
  folds, preview tabs (logo + full name — no YT/IG/TT/FB/TG
  abbreviations) and preview phone header, post results, history
  rows, scheduled bulk accounts + pending/past posts, loop-live
  destination cards + key panels + history, and the manual section.
  The old f/◎/♪/▶/✈ text glyphs are gone.
- **Account avatar, one consistent shape:** profile picture (or the
  initial letter) with a small platform-logo badge on its corner, on
  every surface above. Profile pictures are now fetched at connect
  and refreshed on Test for Instagram (`profile_picture_url`), TikTok
  (`avatar_url`), YouTube (channel thumbnail) and Telegram (channel
  photo via an admin-only proxy route `/admin/social/avatar/<id>` —
  Telegram file URLs embed the bot token, so the token never reaches
  the browser or stored HTML), like Facebook already did. Any fetch
  failure leaves the initial letter and never breaks connect/Test.
  The preview phone shows the real connected account's name/avatar
  per platform (following the destination selection), not
  "আপনার চ্যানেল".
- **Connect page:** when an account is connected its connect form is
  folded ("আরেকটি … যুক্ত করুন / আবার যুক্ত করুন"), account info is
  prominent, cards have natural heights (no empty pits), the
  "মুছুন চাপলে…" note shows once for the whole page, disabled buttons
  are truly quiet/greyed, reconnect is a quiet link-style button (not
  a glowing primary), the Facebook heading no longer says "অথবা …"
  when already connected, dates/numbers are Bangla ("২৮ নভেম্বর
  ২০২৬") with no mid-line date breaks, and ⚠️/gradient-"?" badges are
  SVG icons. On mobile the connected summary is first and forms stay
  folded, so connected accounts are visible without endless scroll.
- **Post page:** step numbers large/readable; destination rows are
  checkbox-first with avatar+logo badge and no 80% empty width;
  thumbnail radio rows compact, the unavailable product-photo option
  clearly disabled; per-platform folds in the same order as the
  destination step (Facebook, Instagram, TikTok, YouTube, Telegram)
  with only selected platforms' folds open by default; Bangla field
  labels (শিরোনাম/বিবরণ/ট্যাগ/ক্যাপশন, platform term kept clear) and
  Bangla-numeral counters; template Insert/Edit/Delete disabled
  until a template is chosen; sticky post button at the bottom; no
  huge empty space under the preview; mobile horizontal overflow
  fixed.
- **History:** product name as the title (file name small/secondary),
  thumbnail placeholder when the frame is missing, green/red
  success/failure badges, failure reason in plain Bangla with the raw
  provider error in an expandable detail, balanced columns, mobile
  card-rows with no mid-word/filename overflow.
- **Scheduled:** bulk list with thumbnails + product names and
  account avatar/logo badges; Bangla date/time display ("১৯ ডিসেম্বর
  ২০২৬, সকাল ৬:০০"), week cards that do not break dates, SVG bulb
  instead of 💡, "এখনই পাঠান" quiet with a confirmation, relative
  time fully in Bangla numerals ("আর ৪ ঘণ্টা ৫৯ মিনিট পরে"). Stored
  `scheduled_at_text` format is unchanged (display conversion only).
- **Loop live:** destination selection as logo cards (the select
  stays as the form field, synced by JS), video picker with a compact
  thumbnail and no huge empty space, guide/warning/key form folded
  when a key is already saved, "Key মুছুন" quiet, history rows with
  thumbnail + destination logo + status badge matching the history
  page style, Bangla dates.
- **Sidebar/mobile:** পোস্ট হিস্ট্রি has its own history icon (not the
  কাজ ও লগ list icon); the mobile drawer pins logout at the bottom.
- **Unchanged:** Midnight Neon look, Bangla labels, and ALL
  posting/scheduling/live logic and safety rules (claim-before-send,
  no double-send, duplicate warning, YouTube loop-live gate,
  recorded-video label, token masking). Design/UX + avatar fetch
  only.
- **Tests:** new `tests/test_social_logos.py` (10 tests): logo macro
  presence per page + no old glyphs/abbreviations, same-name chip
  disambiguation, folded connect form + quiet reconnect + remove-note
  once, avatar fetch on Test for Instagram/TikTok/YouTube/Telegram
  (mocked HTTP, incl. failure fallback and token never in the avatar
  URL), Bangla dates/relative time, friendly Bangla errors. Existing
  tests updated only where they asserted old labels/glyphs (Bangla
  numerals in counts/relative time, chip markup, preview account id).
  Full suite: **292 unittest tests PASS** (282 baseline + 10 new),
  `py_compile` clean.
- **Screenshots:** `frame-samples/social-fix2/fixed_*.png` — connect /
  post / history / scheduled / live at 1440px + 390px, mobile sidebar
  drawer, preview phone, scheduled upcoming and live history, seeded
  with dummy accounts (incl. two same-name "Goince" accounts on
  Facebook + Instagram, fake history/scheduled/live rows; no real
  tokens), visually verified: logos recognisable at small sizes,
  each audited fault gone.
- **Honest limits:** avatar pictures are provider CDN URLs (Telegram
  proxied) and can expire — Test re-fetches them; a platform that
  returns no picture shows the initial letter. NOT live-verified on
  donal's PC: `git pull` + restart, then Test each connected account
  once so its real profile picture is fetched, and check the logos on
  his phone.

## 49. Advanced post page (SOCIAL_ADVANCED_POST_V1, 2026-12-19)

Donal approved the advanced demo ("অ্যাডভান্সড সবগুলো যোগ করো") and then
added: the first comment must allow additional text with the link
("additional sekhar option ta rekho").

- **Design (demo order):** 1 video card (thumbnail + product name +
  size/duration, recent-video thumbnails, no raw filename) →
  2 destination account cards in one grid (avatar + platform-logo
  badge + tick, platform name under the account; unconnected platforms
  listed once with a connect link) → 3 caption (counter inside the
  box, template chips + existing template CRUD, hashtag suggestion
  chips) → 4 per-platform rows (real logo + ঠিক আছে/বদলান status,
  same fields/limits as before) + first-comment card → 5 thumbnail
  choice cards (product photo / first frame / frame picker / upload,
  frame-picker unchanged) → 6 এখনই/শিডিউল switch + best-time card.
  Sticky preview phone (Facebook tab first) shows the real account
  name/avatar, caption, like/comment/share row and the pinned first
  comment; sticky bottom bar summarises accounts + timing. Readable
  Latin step numbers, Midnight Neon, Bangla labels, mobile
  composer-first with preview after, 0px horizontal overflow at
  1440px and 390px. The old literal `@@BLOCK_*@@` placeholders are
  gone.
- **1. Best time:** audience-activity bar chart (09:00–23:00) + slot
  chips that set schedule mode + Dhaka datetime. With ≥3 cached
  insight entries that have views, the chart is weighted by the
  account's own posting hours and labelled as calculated from its
  results; otherwise Bangladesh defaults peaking 21:00, labelled
  honestly "সাধারণ পরামর্শ: রাত ৮–১০টা". No page-specific data is
  faked.
- **2. First comment with additional text:** toggle + editable text
  field prefilled "অর্ডার করুন: {product link} — ক্যাশ অন ডেলিভারি"
  when the product URL is known. Donal can change the wording around
  the link; the wording is remembered in localStorage
  (`goince_first_comment_template`, link stored as a placeholder so a
  new product gets its own link in the same position; if the link is
  deleted it is appended again). The preview phone shows the full
  first-comment text. After a successful Facebook post the comment is
  posted via Graph API (`/{video-id}/comments`) and pinning is
  attempted (`is_pinned`); Telegram gets a reply + pin attempt.
  Instagram/TikTok/YouTube cannot do this through the app's API and
  the card says so. Failure is an honest note in the result/history
  and never blocks or undoes the post. Works for post-now, scheduled
  sends and history retries (config stored with the post).
- **3. Results:** totals (views/likes/comments), last-7-days views
  chart, recent posts with per-post stats and best-video highlight,
  cache timestamp + refresh button. Facebook video insights +
  likes/comments/shares, YouTube statistics, Instagram insights where
  a media id is known. Where permission/data is unavailable the panel
  shows "তথ্য পাওয়া যায়নি" with the provider reason — never invented
  numbers, and no order/sales figures (no reliable source). Cache:
  `.post_insights_cache.json` (chmod 600, gitignored).
- **4. Calendar:** next 7 Dhaka days from scheduled posts (thumbnail
  + platform logo + time, today highlighted, "+ পোস্ট যোগ করুন" per
  day opens the composer with that date preset at 21:00).
- **5. Drafts:** debounced auto-save of the whole composer (video,
  caption, accounts, per-platform fields, thumbnail choice/frame,
  mode/time, first comment), saved indicator with time, drafts list
  with resume/delete, max 20, allowlisted fields only (no tokens).
  Storage: `.post_drafts.json` (chmod 600, gitignored). A draft is
  deleted after a successful post from it.
- **6. Hashtag suggestions:** deterministic chips from product
  title/caption keywords + saved template hashtags + a small shop
  set; click toggles the tag in/out of the caption. No invented
  offer claims.
- **Unchanged safety rules:** claim-before-send, no double-send,
  duplicate warning + explicit override, per-platform limits/fields,
  thumbnail frame-picker, in-app-only scheduling, templates, token
  masking. New runtime files are gitignored and skipped by the push
  script.
- **Tests:** new `tests/test_social_advanced.py` (8 tests): draft
  CRUD route + resume + no-token storage, hashtag generation,
  best-time general fallback + history-weighted source, first-comment
  Facebook comment/pin mocked + failure never blocks the post +
  unsupported platforms, insights parsers + refresh mocked +
  honest unavailable state, calendar grouping/add URL, advanced page
  sections + first-comment additional-text memory. Full suite:
  **300 unittest tests PASS** (292 baseline + 8 new), `py_compile`
  clean.
- **Screenshots:** `frame-samples/post-advanced/real_desktop.png`
  (1440px) + `real_mobile.png` (390px), dummy connected accounts,
  visually compared with the approved demo: section order/cards,
  account grid, first comment in field + preview, best-time chart,
  drafts, honest empty results, calendar, sticky bar, mobile
  composer-first, 0px overflow. Faults found in the first screenshot
  round and fixed: draft saved time "undefined", full-width account
  cards, huge select-all row, best-time card hidden until schedule
  mode, raw filename under the player, preview tabs cut off.
- **Honest limits:** insights need provider permission
  (Facebook/Instagram token insights access, YouTube statistics) —
  without it the panel stays in the honest unavailable state;
  best-time is general advice until enough of the account's own
  results accumulate; first-comment pinning depends on Graph API
  permission. NOT live-verified on donal's PC: `git pull` + restart,
  then check the post page on desktop + phone, post one real video
  to the Goince Page and confirm the first comment + pin, and press
  "ফলাফল রিফ্রেশ করুন" to see whether his token returns insights.

## 50. Scheduled-post faults fixed (SCHEDULE_FIXES_V1, 2026-12-19, donal: "শিডিউলের দোষগুলো ঠিক করে দাও")

Code audit found eight faults in scheduled posting; all fixed, safety
rules kept (claim-before-send, no double-send, Dhaka time, in-app
scheduling, history recording, duplicate warning + override,
first-comment flow):

- **1. Partial retry duplicated successes:** schedule-page "আবার পাঠান"
  resent to ALL accounts. Now a retry resends ONLY to failed accounts
  (like history retry), earlier successes are merged back with their
  links, and the page/button name exactly which accounts will retry
  ("আবার পাঠান (শুধু ব্যর্থ ১টি: Moner Abeg)") and which will not.
- **2. No duplicate check at send time:** if the same video was posted
  manually after scheduling, the scheduled copy still went. Send now
  checks post history per account: a success (or processing-unknown)
  recorded after the post was scheduled skips that account with an
  honest Bangla note + link to the earlier post (status "skipped" when
  all skip) — never a silent double-post. Successes from before
  scheduling were already warned about and overridden, so they do not
  block. Bulk creation also duplicate-checks with warn + explicit
  "তবুও শিডিউল করুন" override, form state preserved across the warning.
- **3. Bulk schedule gaps:** bulk create now takes the first-comment
  toggle + wording (same remembered wording as the post page, `{link}`
  replaced by each video's own product link where known, default
  order-link wording when empty) and a thumbnail choice (first frame /
  product photo) applied to all; per-platform fields are still
  generated per video (own title/caption).
- **4. Thumbnail inconsistency aligned with post-now:** first-frame
  choice sends NO thumbnail (platform picks the first frame); product
  photo failure sends NO thumbnail with an honest note in the post and
  history; missing upload thumbnail likewise; framepick failure keeps
  the extracted-first-frame fallback. Both paths now identical.
- **5. Old scheduled posts crashed:** validation's normalized fields
  were discarded and stored field keys read directly, so a missing key
  crashed the send with NO history record. Field access is tolerant
  with caption defaults, validation is honoured, and EVERY send
  outcome — success, failure, validation error, crash, stuck-send
  recovery — writes a history record.
- **6. TikTok creator-info ignored:** the response is now read; the
  allowed privacy level is sent (public only when offered), comment/
  duet/stitch switches are respected, and when public is not offered
  (unaudited) a Bangla warning says the post may stay private — at
  schedule time and in the publish result/history note.
- **7. Processing timeout false-failed:** Instagram/TikTok now poll up
  to 3 minutes; still processing is a "processing-unknown" state
  (badge "প্রসেস হচ্ছে — নিশ্চিত নয়"), not "failed". Blind retry is
  blocked with a Bangla warning; after checking the platform donal
  ticks "প্ল্যাটফর্মে দেখেছি, পোস্ট যায়নি" to retry. History counts
  failed / skipped / unknown separately.
- **8. Late burst:** app off for days no longer fires every overdue
  post back-to-back. The earliest sends now, the rest are spaced
  3 minutes apart, stay scheduled, carry the "দেরিতে পাঠানো হবে" badge
  and an honest note with old/new Dhaka times, and are never dropped.
  Posts that merely came due together still go together.

- **Tests:** new `tests/test_schedule_faults.py` (20 tests, mocked
  platform APIs): partial retry only-failed + UI labels, send-time
  duplicate skip + override-before-scheduling still sends, bulk
  duplicate warn/override + form preservation, bulk first comment
  per-product link + photo/frame thumbnail, scheduled thumbnail
  alignment (no thumb part / failure note), old post missing keys,
  validation + crash history records, TikTok unaudited/public/
  schedule-time warning, Instagram + TikTok processing-unknown +
  blind-retry block + confirm escape, history processing block,
  overdue spacing + same-time not spaced. Full suite: **320 unittest
  tests PASS** (300 baseline + 20 new), `py_compile` clean.
- **Screenshots:** `frame-samples/schedule-fix/fixed_desktop.png`
  (1440px) + `fixed_mobile.png` (390px), dummy accounts, visually
  checked: bulk first-comment field with remembered `{link}` wording,
  thumbnail choice, late badge + spacing note, partial post retry
  button naming only the failed account, 0px overflow.
- **Honest limits:** TikTok public posting still needs TikTok's audit
  — until then the warning is the truth, not a fix. A
  processing-unknown post can only be settled by looking at the
  platform; the app blocks the blind retry but cannot know the
  outcome. Overdue spacing delays later posts by design (3-minute
  gaps). NOT live-verified on donal's PC: `git pull` + restart, then
  schedule one post, post the same video manually first and confirm
  the scheduled one is skipped with the note; bulk-schedule two
  videos and confirm first comment + thumbnail; check the TikTok
  warning with his real account.

## 51. Facebook publish verification (FB_PUBLISH_VERIFY_V1, 2026-12-19, donal: "ঠিক করে দাও — publish যাচাইসহ")

Donal's scheduled post showed "পোস্ট হয়েছে" in history but never
appeared on the Goince Page (2+ hours). Root cause: the app marked
success the moment Meta accepted the upload — no `published`
parameter was sent, publish state was never read back, the history
link was fabricated from the video ID, and the thumbnail note was
unverified. A video stuck in processing / unpublished / restricted
at Meta therefore looked successful. Fixed on the shared publish
path (post-now, scheduled, bulk, history retry all identical):

- **Explicit publish + verification poll:** upload now sends
  `published=true`, then polls
  `GET /{video-id}?fields=status,permalink_url,published` (bounded,
  36 x 5s ≈ 3 minutes, first check immediate — same pattern as
  Instagram/TikTok). Only `ready` + `published` is success; an
  `error` status is an honest Bangla failure with the reason;
  still-processing / unpublished / unverifiable after the wait is
  the existing processing-unknown state ("প্রসেস হচ্ছে — নিশ্চিত
  নয়") with blind retry blocked behind the check-first tick.
  Ready-but-unpublished during the wait gets one in-place
  `POST /{video-id}` `published=true` attempt on the SAME video,
  then polling continues — success is only ever proven by a later
  status read.
- **Real permalink:** history stores Meta's `permalink_url`
  (path form normalised). The constructed ID link is only a
  fallback and is labelled as such ("লিংকটি ভিডিও ID দিয়ে বানানো");
  the processing row's link reads "ভিডিওটি দেখুন (যাচাই হয়নি)".
- **Stuck-video rescue:** every Facebook history result (sent or
  processing-unknown) has an "অবস্থা যাচাই করুন" button. It
  re-checks status; ready+unpublished publishes the same video in
  place (no re-upload, no duplicate), error/processing updates the
  entry to failed/processing-unknown, and the linked scheduled
  post is kept in step. This also covers donal's existing stuck
  entry, which predates verification and is marked sent. A
  deferred first comment is posted once publish is confirmed.
- **First comment deferred:** never commented on a possibly
  unpublished object; processing-unknown records the comment as
  deferred with an honest note, and the rescue posts it after
  confirmed publish.
- **Thumbnail wording:** "থাম্বনেইল বসানো হয়েছে (Facebook-এ যাচাই
  করা)" only when Meta's thumbnails list shows a preferred
  thumbnail; otherwise "থাম্বনেইল পাঠানো হয়েছে।"
- **States/UI:** success / failed / processing-unknown badges and
  history counts unchanged in shape, now truthful for Facebook too.

- **Tests:** new `tests/test_fb_publish_verify.py` (10 tests, mocked
  Graph API): published param sent + ready success + real permalink
  stored, error status failed, processing timeout unknown + retry
  blocked on both paths + first comment deferred with no comment
  call, unpublished-during-publish in-place publish with one
  upload, rescue unpublished (same video, no upload call, history
  updated, deferred comment pinned), rescue of an old sent entry,
  rescue still-processing downgrades history to unknown, thumbnail
  sent-vs-verified wording, permalink fallback labelled, history
  page badge + rescue button. Older Facebook tests gained a
  default ready-status Graph mock (their upload mocks predate
  verification). Full suite: **330 unittest tests PASS** (320
  baseline + 10 new), `py_compile` clean.
- **Screenshots:** `frame-samples/fb-publish/fixed_desktop.png`
  (1440px) + `fixed_mobile.png` (390px), dummy processing-unknown
  history entry, visually checked: processing badge, unverified
  link label, honest error/note text, "অবস্থা যাচাই করুন (Goince)"
  rescue button with no-re-upload explanation, retry warning,
  0px overflow.
- **Honest limits:** if the Meta app ("Goince Video Post") is still
  in development mode, API posts can have limited visibility even
  when published — verification proves Meta's reported state, not
  audience visibility; donal should confirm the app is Live. A
  rights/copyright restriction at Meta will surface as error or
  unknown, which the app now reports instead of hiding. NOT
  live-verified on donal's PC: `git pull` + restart, open post
  history, press "অবস্থা যাচাই করুন" on the stuck Goince post —
  if it was unpublished it publishes in place; then post one new
  video and confirm the history success matches the Page.

## 52. Anti-reuse variation + per-product video counter (ANTI_REUSE_V2 + PRODUCT_VIDEO_COUNT_V1, 2026-12-19, donal: "ekhon eki photo use kore onek video make korbo ei video jeno re use mone na hoy sei rokom koro" + "koto ta video make korbo ta o gonito hobe. tao jeno re-use na mone hoy")

- **Audit of the old variation:** before this section, renders of the
  same photo+script varied only in photo shuffle order, per-scene
  motion preset, transition type, caption animation, zoom/pan jitter
  and (behind toggles) voice gender / BGM track. Framing/crop, colour,
  blurred fill, subtitle style/position, logo corner/size, pacing,
  BGM start/level and voice rate/pitch were identical every time —
  with ONE photo the videos still looked reused.
- **Strength control:** one new select on generate + batch —
  ভিন্নতার মাত্রা হালকা / মাঝারি (default) / বেশি, remembered in
  localStorage (`goince_variation_strength`), sent as
  `variation.strength`, parsed server-side (Bangla aliases accepted,
  unknown = medium). Strength scales how far each dimension may move
  from neutral. Same seed + strength = identical plan; Variation Off
  = neutral style = the previous stable look (verified byte-identical
  still vs the old default render).
- **Framing:** per-visual crop zoom (hook framed tighter so thumbnails
  differ) around a seed-chosen focal point, photo size 0.90–1.0 of the
  zone and a small vertical seat shift. Product stays recognisable;
  no distortion.
- **Colour grade:** per-video preset — natural / warm / cool / vivid /
  soft / mono-ish light — brightness/contrast/saturation/warmth
  strength-scaled and clamped (saturation 0.40–1.32, warmth ±0.85).
  Applied to the photo (PIL) and to a supplier clip (ffmpeg
  eq+colorbalance). Subtle on purpose: product colour stays true.
- **Blurred fill:** blur depth, brightness, saturation and a colour
  tint vary; the designed dark fill joins the rotation sometimes
  (medium 15%, strong 30%, light never). Reel blurred-fill format,
  gold G, word-by-word subtitles and NO title/price/COD text are
  unchanged.
- **Subtitles:** current-word highlight from a 7-colour professional
  palette (gold stays in rotation), size factor, outline strength,
  shadow alpha and vertical seat vary inside readability bounds
  (black outline always). Toggle respected exactly as before.
- **Logo:** top-left/top-right corner, size, opacity (≥0.7) and inset
  vary; still clearly his gold G, on photo scenes and supplier clip.
- **Motion/transitions:** wider zoom/pan jitter by strength,
  per-visual speed/anchor jitter, per-scene easing
  (linear/ease-out/ease-in zoompan curves), smooth slides join the
  professional transition rotation, join durations jitter inside
  0.35–0.50s. Motion tick OFF = every photo still, no jitter/easing,
  transitions remain; per-scene Motion Off honoured.
- **Pacing:** effective photo interval jitters around donal's chosen
  seconds (his control value itself is kept in the plan), and
  per-photo hold times jitter within each scene with scene totals
  unchanged — narration lock preserved.
- **Audio:** BGM start offset (0–20s) and level jitter per render;
  track rotation still behind the vary-BGM tick. Voice rate
  (-16%..-4%) and pitch (-4..+4Hz) vary only with the vary-voice
  tick (Edge; Gemini voice choice already varied). No claims/text
  are ever invented; script stays his manual five scenes.
- **Per-product counter:** `.product_video_counts.json` (gitignored,
  chmod 600, push-script skip list) keyed by normalised product URL
  (host+path, www/query stripped). Generate page shows "এই
  প্রোডাক্টের ভিডিও বানানো হয়েছে: Nটা — পরেরটা হবে ভিন্নতা নম্বর
  N+1" as the link is typed (`GET /api/product-video-count`,
  admin-walled); batch shows a count per link; library lists
  per-product counts; job/batch/result lines show ভিন্নতা নম্বর N.
- **No-repeat guarantee:** every auto render reserves its visible
  combination (strength+grade+subtitle colour+logo corner+fill+hook
  framing bucket+motions+caption animation) for that product and
  picks a seed whose combination was never used there; when
  combinations exhaust, the least-recently-used returns first.
  Explicitly entered seeds are honoured (reproducibility) but still
  counted/recorded. Success confirms the count; failure releases
  the reservation (stale reservations expire after 2h). Batch jobs
  reserve sequentially, so one batch never repeats a combination
  for the same product either.
- **Tests:** new `tests/test_anti_reuse_variation.py` (22 tests):
  same-seed identical plan, every dimension varies across seeds,
  bounds at all strengths, strength scaling/parse, Off neutral,
  motion-tick-off stillness, toggle respect, pacing totals,
  transition bounds/smooth rotation, easing expressions, counter
  numbers, 8 sequential no-repeat combinations, explicit seed
  counted, failure release, exhaustion least-recently-used, other
  product independence, count endpoint, stills differ by seed while
  Off equals the old default byte-for-byte, subtitle highlight
  colour, UI controls present. One existing transition assertion
  widened for smooth slides. Full suite: **352 unittest tests PASS**
  (330 baseline + 22 new), `py_compile` clean.
- **Sample renders:** 4 videos from the SAME synthetic test photo,
  silent stand-in narration (labelled test, no real voice in VM),
  auto variation sequential through the counter (ভিন্নতা নম্বর 1–4,
  count reached 4, all signatures distinct):
  `frame-samples/variation/sample_video_1..4.mp4`, hook/mid frames,
  side-by-side `frame-samples/variation/compare.png` — visually
  checked: framing, grade, fill (blur tint vs dark), subtitle
  colour/position and logo corner clearly differ; subtitles
  readable, product recognisable, no title/price text.
- **Honest limits:** variation reduces duplicate-detection risk; it
  cannot guarantee any platform never flags an account — script
  wording and posting rhythm still matter (the UI advice stays).
  The counter starts from this build; videos made before it are not
  in the count. NOT live-verified on donal's PC: `git pull` +
  restart, make 3–4 videos of one product and check the counter
  line, ভিন্নতা নম্বর and that each looks different; try হালকা/বেশি.

## 53. Generate/batch/scheduled audit + fixes (GEN_BATCH_SCHED_AUDIT_V1, 2026-12-19, donal: "dekho oi page ta ro kono kichur komti roye gelo ki na. ki ki issue ache ta khuje ber kore fix koro. aro sundor UI and professional look dite hole demo dekhao. issue fix kore bolo" + scheduled page "eta o")

- **Audit method:** booted a scratch copy with dummy data, screenshotted
  /admin/generate, /admin/batch and /admin/social/scheduled at
  1440 + 390 (0px overflow on all), and click-tested every control
  (empty submit, toggles, seed reroll, AI-photos without link, batch
  duplicate/invalid/>10 links, bulk empty submit, edit-time to the
  past, caption edit, retry labels).
- **MAJOR fault — untouched form meant still photos:** the per-scene
  motion selects defaulted to their first option, "মোশন বন্ধ"
  (preset `off`), and explicit off wins over Variation Auto in
  `_effective_scene_motions`. So a video made without touching the
  motion selects had STILL photos in scenes 1–4 despite the motion
  tick and Variation Auto both being ON (verified by direct call:
  off x4 → static x4). The earlier belief "variation auto will add
  motion anyway" was wrong. Fix (MOTION_AUTO_DEFAULT_V1): new first
  option "স্বয়ংক্রিয় — ভিন্নতা অনুযায়ী মোশন" (`auto`) is the default
  on generate + batch; variation auto picks the motion, variation
  off falls back to the gentle default zoom, explicit "মোশন বন্ধ"
  still stills that scene, motion tick OFF still stills everything.
- **Generate fixes:** motion tick OFF now disables the scene selects
  + apply-all button; Variation OFF disables strength/seed/reroll/
  vary-voice/vary-bgm (shared `_gen_controls.html`); live character
  counter (n/৯০০) on every scene; draft autosave of link + script to
  localStorage with restore notice + "খসড়া মুছুন" (cleared after a
  successful render); honest BGM state line (track count, or a
  warning + link when no music is uploaded — the toggle alone never
  meant music would play); `[hidden]{display:none!important}` so the
  AI "আবার বানান" button no longer shows before any photo exists.
- **Batch fixes:** all five manual scenes are now required
  (BATCH_FIVE_SCENES_V1 — blank scenes were silently dropped, making
  a shortened video, unlike /admin/generate); a form error no longer
  wipes the typed links/script/settings (BATCH_FORM_PRESERVE_V1,
  session-held for one render; success clears it); duplicate product
  links are taken once with a note (BATCH_DEDUPE_URLS_V1) and the
  live link counter warns in Bangla digits about duplicates,
  non-URL lines and >10; draft autosave like generate (the old
  refresh-clears-urls script removed); same motion/variation/BGM
  fixes as generate.
- **Scheduled fixes:** the page printed its message twice (base
  notice + template card) — card removed; week strip marks today
  ("আজ" + gold ring, `is_today`); edit-time and bulk start date get
  `min` = now/today (Dhaka); caption edit + bulk caption carry
  maxlength 5000 with a live counter; bulk submit stays disabled
  until ≥1 video and ≥1 account are chosen, with a Bangla hint;
  first-comment text field disables with its tick; finished posts
  (sent/partial/failed/cancelled/skipped) can be deleted from the
  list (`_schedule_delete_done` — upcoming/sending/processing can
  never be deleted); search filter across upcoming + done rows;
  gentle 30s auto-refresh while a post is sending/processing (never
  while a field is focused); invalid `<p><details>` nesting fixed;
  aria-labels on time/caption fields.
- **Tests:** 7 new in `tests/test_generate_batch_scheduled_audit.py`
  (motion auto on/off/explicit-off, page defaults + draft/controls
  present, BGM hint both states, batch five-scenes + form preserve,
  batch dedupe, scheduled delete rules, message-once/today/caption
  limit). Two older source-text assertions updated for the new
  conditional markup (supplier DETAILS default, photo-interval
  default — rendered behaviour unchanged). Full suite: **359
  unittest tests PASS** (352 baseline + 7 new), `py_compile` clean.
  Browser-verified in scratch: motion default `auto` x4, draft
  restore after reload, tick/variation disabling, char counters,
  BGM warning, batch error preserving form, bulk validation +
  search filter, scheduled today highlight + delete buttons.
- **UI demo (mockup only, NOT applied):**
  `frame-samples/generate-ui/demo_generate.html` (variant 1: step
  flow + sticky live Reel preview + settings summary),
  `demo_generate_v2.html` (variant 2: simple 3-step, advanced
  options folded), `demo_scheduled.html` (stat cards, today week
  strip, status tabs, search, bulk folded) — desktop + mobile
  screenshots beside each. Donal picks before any redesign is built.
- **Still missing / his decision:** voice preview button on the
  generate page (preview exists on the voice settings page; demo
  variant 1 shows a "শুনুন" chip), product photo/name preview before
  render, scheduled done-list pagination/filter tabs (search added;
  tabs are in the demo), duplicate message card also exists on
  jobs/library/history/live/post templates (out of this scope).
- **Honest limits:** not live-verified on donal's PC — `git pull` +
  restart, then: make a video without touching motion selects and
  confirm photos move; type a script, refresh, confirm draft
  returns; batch with a blank scene and confirm the error keeps the
  form; scheduled page message once + delete a cancelled post.

## 54. Demo 1 UI applied (DEMO1_UI_V1, 2026-12-19, donal picked "Demo ১ লাগাও — ধাপ + লাইভ প্রিভিউ")

- **Generate = Demo 1:** step row on top (প্রোডাক্ট / স্ক্রিপ্ট /
  মোশন ও ভিন্নতা / তৈরি করুন, state from link + 5-scene
  completeness, ready text in the sticky bar); two-column desktop
  with composer cards left (১ প্রোডাক্ট incl. size/voice, ২ নিজের
  স্ক্রিপ্ট, ৩ মোশন ও ভিন্নতা, variation/supplier-clip/AI-photo
  cards preserved) and a sticky Reel live preview right (gold G
  logo, real product photo/name/price, HOOK subtitle sample with
  gold ending, like/comment/share marks) plus a settings summary
  (size, estimated duration, voice, variation number, motion,
  subtitles, photo seconds, music state). Size/voice/photo-seconds
  chips sync both ways with the existing selects/input, which stay
  visible as the source of truth (full Gemini 1–8 list). Preview
  reacts to size aspect, subtitle toggle and HOOK text. Per-scene
  duration + char counters + total estimate kept. Mobile is
  composer-first, preview after the composer.
- **New small endpoints:** admin-only `GET /api/product-preview?url=`
  (existing `fetch_product`; debounced, failure leaves placeholder
  + honest note, never blocks the form) and AJAX JSON mode on
  `POST /admin/voice-preview` for the "▶ শুনুন" chip (old redirect
  flow preserved; auto/Edge choices preview via Edge, Gemini chips
  preview that exact slot; CSRF required; honest error state, no
  silent fallback).
- **Batch:** same design language — step row, composer cards,
  chips, sticky preview + summary (link count, variation mode;
  placeholder photo, no per-link preview by design), listen chip.
  All batch functions/ids/names/form_state/draft/jobs table kept.
- **Scheduled = scheduled demo:** 4 stat cards computed from the
  existing posts data (অপেক্ষায়, পরের পোস্ট day + Dhaka time,
  এই সপ্তাহে পাঠানো = sent/partial with recorded `sent_at` in the
  current Dhaka Mon–Sun week, ব্যর্থ = failed+partial+processing);
  today-marked week strip restyled; status tabs (অপেক্ষায় /
  পাঠানো হয়েছে / ব্যর্থ / সব + bulk toggle) filtering client-side
  combined with the existing search (partial rows under both sent
  and failed; cancelled/skipped only under সব); bulk schedule
  folded in `<details>` at the bottom, open on duplicate warning
  or preserved selections; grouped upcoming + done rows restyled.
  All actions preserved: send-now, edit time/caption, cancel,
  delete finished, retry-only-failed incl. processing confirm tick,
  bulk create incl. duplicate override / first comment / thumbnail
  choice, search, auto-refresh, caption counters, account chips.
- **Preserved:** every existing generate/batch id, name and JS hook
  (counter line, draft autosave, motion tick + auto default +
  per-scene selects/previews/apply-all, variation
  mode/strength/seed/reroll/vary-voice/vary-bgm, subtitles, BGM
  status, supplier clip, AI extra photos, async progress/result/
  post/remake, plain-form result). Shared partials:
  `_demo1_style.html`, `_demo1_preview.html`, `_demo1_script.html`.
- **Tests:** 8 new in `tests/test_demo1_ui.py` (product-preview
  auth/validation/success/honest errors; voice-preview AJAX mapping
  + CSRF + errors + old redirect preserved; scheduled stats/tabs/
  bulk fold; generate/batch markup + preserved hooks). No older
  tests changed. Full suite **367 PASS** (359 + 8), `py_compile`
  clean. Headless-Chromium click-tests 27/27 (chips↔selects, aspect,
  subtitle toggle, HOOK→preview, product/variation in preview,
  steps, listen status, batch link count, scheduled tabs+search,
  bulk fold, mobile composer-first); 0px horizontal overflow at
  1440 and 390 on all three pages. Screenshots:
  `frame-samples/generate-ui/real_{generate,batch,scheduled}_{desktop,mobile}.png`
  (dummy data; product/count/voice responses intercepted).
- **Honest limits:** selects remain visible under the chips, so
  card ১ is taller than the demo; batch preview photo is a
  placeholder by design; product preview can be slow on hard sites.
  Not live-verified on donal's PC/phone or against a real product
  URL / real TTS key — `git pull` + restart, then check generate
  preview with a real link, শুনুন, batch, and scheduled tabs/bulk.

## 55. Multi-platform loop live (MULTI_LIVE_V1, 2026-12-20, donal: "এইভাবেই বানিয়ে দাও")

- **What donal asked:** from `/admin/social/live`, go live on many
  social media at once, like/comment options, and while live comment
  separately per platform or on all together. Demo approved first
  (`frame-samples/multi-live/demo_multi_live.html`), then built as-is.
- **Setup (demo order):** video picker with frame preview → destination
  multi-select cards (Facebook Page / YouTube / TikTok / Instagram /
  Custom RTMP) with real logo, connected account name/avatar + logo
  badge, per-card session Server URL (non-persistent/custom) and
  Stream Key fields (masked, saved key = leave blank), tick to include
  → auto-stop chips (বন্ধ করবো না / ৩০ / ৬০ / ১২০ মিনিট, default ৬০)
  → recorded-video label + auto-reconnect toggles → bandwidth warning
  (~৪–৬ Mbps upload per destination, title reminder, app+PC must stay
  running) → start button counting selected destinations
  ("🔴 ৩ জায়গায় লাইভ শুরু করুন", disabled until video + ≥1 tick).
- **Engine:** one FFmpeg process PER destination (not one tee
  fan-out): a destination failing validation (missing key, YouTube
  gate) or crashing never blocks/kills the others; per-destination
  log tail (redacted), auto-reconnect max 3 × 10s, stop-one,
  restart-one (in-memory context), stop-all, auto-stop. Single-live
  path unchanged and mutually exclusive with multi. History: one row
  per destination (group_id + multi flag). Keys: same
  `.live_keys.json` storage/masking/redaction; session keys never
  persisted.
- **Dashboard:** LIVE pill + elapsed clock + health text + stop-all;
  per-destination stat cards (লাইভ চলছে / সংযোগ হচ্ছে / বন্ধ হয়ে
  গেছে + reason, viewers/likes/comments, stop-one / restart-one).
  Numbers only where the API provides them (Facebook live_views +
  likes/comments summary; YouTube concurrentViewers + likeCount);
  TikTok/Instagram honestly "—".
- **Unified comments:** Facebook live comments (Graph
  `/{page-id}/live_videos` discovery → `/{live-id}/comments`) +
  YouTube live chat (`liveBroadcasts` active → `liveChat/messages`
  with page token) merged newest-first, deduped, platform logo badge,
  filter tabs সব/Facebook/YouTube with counts, 8s polling
  (`GET /admin/social/live/comments.json`, admin-only, throttled).
  TikTok/Instagram honest note: no comment API, live only. Discovery
  failure = honest Bangla error, never invented comments/numbers.
- **Reply:** target সবগুলোতে / শুধু Facebook / শুধু YouTube, editable
  saved quick-reply chips (`.live_quick_replies.json`, chmod 600,
  gitignored), pin tick (Facebook pin attempt; YouTube chat has no
  pin API — said honestly), per-target success/failure message —
  never claims sent when the API failed. `POST
  /admin/social/live/reply`, admin + CSRF. YouTube connect scope now
  also requests `youtube.force-ssl` (needed to post live chat);
  an older token without it fails honestly per target until reconnect.
- **Safety preserved:** YouTube gate blocks only the YouTube
  destination until "আমার চ্যানেল ফিরে এসেছে" is ticked; recorded-video
  label burned in; keys masked/gitignored/stripped from logs and
  status/comments payloads; app+PC-running note.
- **Tests:** 17 new in `tests/test_multi_live.py` (one FFmpeg per
  destination, one-fails-others-continue, YouTube gate isolation,
  stop-one/all, restart-one, reconnect-only-crashed, comment
  parse/merge, poll stats + honest discovery error, reply
  all/single/pin/honest failure, quick replies, page + endpoint
  auth/CSRF, key/token absence). One older assertion updated for the
  new start-button label ("লাইভ শুরু করুন"). Full suite **384 PASS**
  (367 + 17), `py_compile` clean. Headless-Chromium click-tests
  15/15 (dest ticks + start count, YouTube gate note, dashboard
  cards, comments render/filter, quick chip, stop/restart buttons);
  0px overflow at 1440/390. Screenshots (dummy data, comments payload
  intercepted): `frame-samples/multi-live/real_{setup,dashboard}_{desktop,mobile}.png`.
- **Honest limits:** TikTok/Instagram comments/viewers/likes are not
  available via API — live only. Facebook comment read/reply and
  YouTube chat reply depend on token permissions (FB
  pages_read_engagement/pages_manage_posts; YT force-ssl scope —
  reconnect may be needed). Live discovery needs the platform live to
  actually be LIVE (Facebook Live Producer Go Live, Instagram Go live
  click). Upload bandwidth and one encode per destination on donal's
  PC. Not live-verified on donal's PC — `git pull` + restart, tick
  Facebook + one more destination with real keys, start, check both
  platforms, comments panel, reply all + single, stop-one.

## 56. Social page SaaS layout in Midnight Neon (SOCIAL_SAAS_UI_V1, 2026-12-20)

- **What donal picked:** Variant 3 "SaaS Dashboard" for `/admin/social`,
  with his clarification "but ekhon je ui ache sei ui e hobe" — the
  LAYOUT (stat strip, equal card grid, meta rows, button hierarchy,
  connect steps) rendered in the CURRENT Midnight Neon UI (deep navy,
  cyan/violet/magenta glows, glass cards, existing sidebar/fonts), not
  the demo's light theme. It sits with generate/post/scheduled.
- **Layout:** quick actions (ভিডিও পোস্ট করুন / শিডিউল করা পোস্ট with
  waiting count / লুপ লাইভ / পোস্ট হিস্ট্রি) → 4 stat cards (যুক্ত
  অ্যাকাউন্ট / এই সপ্তাহে পোস্ট / শিডিউল অপেক্ষায় / সতর্কতা) with
  sparklines → token-security line → connected chips → যুক্ত অ্যাকাউন্ট
  account-card grid (avatar + logo badge, status pill ঠিক আছে/সতর্কতা/
  টেস্ট ব্যর্থ/মেয়াদ শেষ, meta rows শেষ টেস্ট:/টোকেনের মেয়াদ দিন বাকি
  + date/শেষ পোস্ট/যুক্ত:, primary টেস্ট করুন, soft আবার যুক্ত করুন on
  warning, quiet ghost মুছুন) → connect-again compact bars per
  connected platform (folded forms, no empty-pit cards) → এখনো যুক্ত
  হয়নি cards (big logo, ৩ ধাপ, honest note, primary যুক্ত করুন,
  guide fold, folded উন্নত অপশন Client ID/Secret) + manual platform
  card (WhatsApp/Likee/SnackVideo/IMO rows, video picker + download).
  Facebook stays token-first with its guide; advanced OAuth/Client
  fold after it. Mobile stacked, stats 2-up, 0px overflow 1440/390.
- **Real numbers only:** `_social_dashboard_stats` computes the strip
  from local records — connected accounts (+ added this Dhaka month),
  successful per-account post-history results this Dhaka week vs last,
  scheduled waiting + next post day/time, warnings (expired / failed
  test / token ≤৭ দিন / untested) naming the first account. Sparklines
  draw only from real series (known added_at cumulative, last-৭-day
  sent results, next-৭-day scheduled counts); no data = ০ with an
  honest sub-line and no sparkline. Last-post meta comes from post
  history; none recorded says so. `_social_public_accounts` now also
  exposes added_at + expires_days (timestamps only, never tokens).
- **Preserved:** token connect + Page picker, OAuth connect, Test
  (profile picture fetch + health stamp), remove with confirmation +
  re-add jump, Client ID/Secret save/remove, all setup guides, manual
  download, token-health warnings, remove-note once. Two small fixes
  on the way: the flash message no longer renders twice (base notice
  + old template card), and Instagram's card now shows the shared
  Meta client Connect will actually use. Connect buttons without a
  saved client open the Client fold instead of dead-ending.
- **Tests:** 6 new in `tests/test_social_saas_ui.py` (real stat
  numbers, empty-state honesty, expiry days/no token leak, page
  layout/meta/forms/quick actions, remove message once + re-add);
  two older assertions updated for the new meta-row/marker format.
  Full suite **394 PASS**, `py_compile` clean. Headless-Chromium
  click-tests: TikTok Client fold opens from its connect button,
  manual download href, stat numbers ৪/২/২/১, status pills, remove
  confirm dismiss keeps page; screenshots connected + empty,
  desktop + mobile: `frame-samples/social-ui/real_{desktop,mobile,
  empty_desktop,empty_mobile}.png`, visually compared with the demo.
- **Honest limits:** stat sparklines need recorded history/added_at —
  older accounts without stamps contribute no series, never an
  invented one. The বাংলা ৪ glyph still depends on the system font
  (Hind Siliguri is preferred in the stat stack when installed; the
  VM's Noto renders it 8-like). Not live-verified on donal's PC —
  `git pull` + restart, open /admin/social, check stat numbers against
  his accounts/history, Test one account, open a connect fold.

## 57. Fixed admin sidebar (SIDEBAR_FIXED_V1, 2026-12-20)

- **What donal reported:** with the left admin sidebar marked in red,
  scrolling down a long page made the marked part hide / move up; it
  must not move up ("nicer dike asle mark kora part ta hide hoye jay
  mane upre uthe jay, eta jeno upre chole na jay").
- **Root cause reproduced:** the desktop sidebar was
  `position:sticky; top:0; height:100vh`, but the shared shell also
  sets `overflow-x:hidden` on `html,body`. In Chromium at 1440×900 on
  `/admin/social`, scrolling to the bottom (scrollY 1974) moved the
  sidebar to y=-1974 — completely above the viewport. The sticky rule
  was therefore not doing what its name promised.
- **Fix:** the shared desktop sidebar is now viewport-fixed
  (`position:fixed; top/left/bottom:0; width:262px; height:100dvh`)
  on every admin shell page (dashboard, generate, batch, social,
  post, scheduled, live, history and settings). `.shell` reserves the
  same 262px with left padding, so main content never slides under
  the sidebar and its centred max-width layout is unchanged.
- **Internal menu scroll + pinned logout:** the menu groups now live
  in `.sidebar-scroll` (`flex:1; min-height:0; overflow-y:auto;
  overscroll-behavior:contain`); brand stays at the top and the
  logout footer is a non-scrolling flex item pinned to the bottom.
  At 1440×520 with the page scrolled 900px and the menu scrolled to
  its end, sidebar y=0/height=520 and logout bottom=520.
- **Mobile:** the off-canvas drawer behaviour is unchanged (fixed,
  translateX(-105%) closed, translateX(0) open, scrim, internal menu
  scroll, logout pinned). The mobile topbar had the same broken
  sticky dependency, so it is now fixed too and the shell reserves
  its 63px height; after scrolling 900px at 390×844 the hamburger is
  still at y=10, opens the drawer, and a sidebar link click reaches
  the scheduled page.
- **Verification:** headless Chromium with dummy accounts — desktop
  1440×900 top and fully scrolled (sidebar x/y/width/height/bottom
  identical: 0/0/262/900/900; logout bottom 900; 0px horizontal
  overflow), coordinate click on the sidebar post link while scrolled
  (no scroll-into-view), short-viewport internal menu scroll, mobile
  390×844 closed/open while scrolled. Screenshots:
  `frame-samples/sidebar-fixed/{before,after}_desktop_{top,scrolled}.png`,
  `after_desktop_short_internal.png`,
  `after_mobile_{closed,open_scrolled}.png`.
- **Tests:** 4 new in `tests/test_sidebar_fixed.py` (desktop fixed
  rule + reserved shell width, internal menu scroll/pinned logout,
  mobile drawer/topbar, fixed sidebar present on dashboard/generate/
  batch/social/post/scheduled/live/history); the older motion-effects
  sidebar assertion updated from sticky to fixed. Full suite
  **398 PASS** (394 + 4), `py_compile` clean.
- **Honest limits:** verified in headless Chromium with dummy data,
  not yet on donal's PC/Brave — `git pull` + restart, scroll to the
  bottom of /admin/social, and confirm the marked sidebar and logout
  stay in place. On short windows the lower menu items are reached by
  scrolling inside the sidebar, by design, so logout never leaves.

## 58. FULL_SWEEP_V1 — full-app issue sweep (2026-12-20)

Donal asked "r kono issue ache ki?" Every admin page was run in
scratch with dummy connected data at 1440 + 390 (dashboard, generate,
batch, library, jobs, social, post, scheduled, history, live, BGM,
logo, API settings, API test, voice, usage, backup, security, video
settings, login), controls click-tested, empty states checked, server
log inspected. All pages 200 and 0px overflow except the faults below.

Faults found and fixed:
- **Scheduled page 500 on old/partial records:** a stored post missing
  `scheduled_at_text` (or `scheduled_at`) crashed the whole page
  (Jinja UndefinedError / float(None)). `_schedule_load()` now
  normalises every record (defaults + derived Dhaka text + numeric
  epoch, non-dict rows dropped) so old data can never break the page.
- **Duplicate message:** jobs, library, history, live and post
  templates rendered `message` again on top of admin_base's notice.
  Removed; base renders it once.
- **Dashboard "পোস্ট হয়েছে" wrong:** counted only scheduled-sent
  posts (post-now posts showed 0) and its link went to scheduled.
  Now counts successful post-history entries; link goes to history.
- **Huge checkboxes:** global input padding made every checkbox a big
  grey box (library select-all worst, also flex-stretched). Checkbox/
  radio now 18px, padding 0; library select-all flex-fixed, label
  no-wrap.
- **Library English leftovers:** kind labels Video/Audio/Image/Text/
  Saved Script → Bangla; stats/size/date/count now Bangla digits.
- **Live destination cards** unequal height with empty pits → grid
  stretch + card height 100%.

Checked OK: no dead controls (folds/tabs/chips/select-all/ticks work),
no console pageerrors, empty states present, sidebar/topbar fixed on
all pages, no stale TODO/developer text. Frame-thumbnail 404 console
noise only when a video file is missing/invalid (placeholder shows).

Tests: 5 new in `tests/test_full_sweep.py`. Full suite **403 PASS**
(398 + 5), py_compile clean. Screenshots:
`frame-samples/full-sweep/{scheduled,library,control,live}_desktop.png`.
Honest limits: dummy data/headless only — real key/token flows, real
render/post/live still need donal's PC (`git pull` + restart).

## 59. TIKTOK_PKCE_V1 — TikTok Connect PKCE fix (2026-12-21)

Donal pasted the Sandbox Client Key/Secret and clicked Connect; TikTok
rejected the authorize request: "Something went wrong ... code_challenge".
Root cause: the developer app uses the Desktop platform (loopback
redirect http://127.0.0.1:8787/...), and TikTok Login Kit for Desktop
REQUIRES PKCE. The authorize URL carried no code_challenge.

Fix (TikTok only; Facebook/Instagram/YouTube unchanged):
- Connect generates a fresh code_verifier per attempt
  (`secrets.token_urlsafe(64)` = 86 unreserved chars, inside TikTok's
  43-128 rule), stores it only in the session OAuth state.
- Authorize URL adds `code_challenge` + `code_challenge_method=S256`.
  Per TikTok's Desktop docs the challenge is the HEX-encoded SHA256 of
  the verifier — not RFC 7636 base64url; implemented exactly that way.
- Callback passes the verifier to the token exchange, which sends
  `code_verifier` to open.tiktokapis.com/v2/oauth/token/.
- Missing verifier on callback: honest Bangla error ("আবার Connect
  চাপুন"), no token call, no crash.

Tests: 4 new in `tests/test_tiktok_pkce.py` (connect URL challenge =
hex SHA256 of session verifier + S256, verifier length/charset/freshness
and never in the URL, other platforms carry no PKCE params, token
exchange sends verifier, missing verifier errors honestly); the older
TikTok callback test now seeds a verifier like real Connect does.
Full suite **407 PASS** (403 + 4), py_compile clean.
Honest limits: mocked only — NOT live-verified. Donal: `git pull` +
restart, then TikTok Connect again. Sandbox/unaudited posts may still
stay private until TikTok Production audit approval.

## 60. TIKTOK_TOKEN_FLAT_V1 — TikTok token response parsing fix (2026-12-21)

After the PKCE fix, Connect reached the token exchange and failed:
"Token নেওয়া যায়নি: TikTok token exchange ব্যর্থ (HTTP 200)".
Root cause: `_social_exchange_code` expected `body["data"]["access_token"]`,
but TikTok POST open.tiktokapis.com/v2/oauth/token/ returns FLAT JSON
on success {access_token, expires_in, open_id, refresh_token,
refresh_expires_in, scope, token_type} and flat
{error, error_description, log_id} on failure (verified against TikTok
developer docs, "Get a User Access Token"). HTTP 200 with a valid flat
token was therefore reported as failure.

Fix:
- `_tiktok_token_payload()` parses the flat body first, falls back to a
  data-wrapped body; used by BOTH token exchange and token refresh
  (refresh had the same bug).
- `_tiktok_token_error()` surfaces "error: error_description" exactly
  instead of generic "HTTP 200"; no tokens/secrets in errors.
- `refresh_expires_in` is returned and stored as `refresh_expires_at`
  on the account (connect + refresh).

Tests: 3 new in `tests/test_tiktok_pkce.py` (flat success incl.
refresh_expires_in, error body surfaces invalid_grant description,
missing token honest error); data-wrapped success already covered.
Full suite **410 PASS** (407 + 3), py_compile clean.
Honest limits: mocked only — NOT live-verified. Donal: `git pull` +
restart, then TikTok Connect again. Sandbox/unaudited posts may still
stay private until TikTok Production audit approval.

## 61. TIKTOK_DRAFT_V1 — TikTok draft-to-inbox posting (2026-12-22)

Donal approved draft mode: unaudited Direct Post is private-only /
may error on public @goince4, so the video goes to the TikTok
inbox as a draft and he taps publish on the phone for a real
public post. Verified against TikTok docs (Content Posting API,
"Upload Content as a Draft" / "Upload a Video as a Draft",
updated 2026-12-16): POST /v2/post/publish/inbox/video/init/ with
source_info only (FILE_UPLOAD, video_size, chunk_size,
total_chunk_count; scope video.upload), PUT chunks to upload_url,
poll /v2/post/publish/status/fetch/ until SEND_TO_USER_INBOX.
No post_info — caption/cover do not ride along. Limit: max 5
pending drafts per 24h (spam_risk_too_many_pending_share).

- Post page TikTok section: mode radio, draft default
  ("Draft পাঠান (ফোনে পোস্ট করবেন) — সুপারিশ") vs direct
  ("সরাসরি পোস্ট (audit ছাড়া private থাকবে)"), remembered in
  localStorage goince_tt_mode + composer draft autosave.
  Caption copy button for pasting on the phone.
- tt_mode rides in per-platform fields: scheduled + weekly bulk
  store it (bulk has its own radio); old scheduled records with
  no tt_mode default to DRAFT (documented choice — direct would
  silently go private). Claim-before-send / duplicate-skip /
  no-double-send unchanged.
- Draft success note + result/history badge: "TikTok inbox-এ
  draft গেছে — ফোনে পোস্ট করুন", never "পোস্ট হয়েছে". History
  shows the TikTok title copy button. Errors carry provider text;
  the 5-draft limit is explained in Bangla. Processing-unknown
  wording is draft-specific (check inbox before resending).
- Direct mode unchanged (creator-info, privacy choice, cover).

Tests: 6 new in tests/test_tiktok_draft.py (inbox payload without
post_info, chunk PUT, SEND_TO_USER_INBOX wording, FAILED + 5-draft
limit error, direct unchanged, mode default/old-record/bulk
stored, UI wording); older direct-post tests now select direct mode
explicitly. Full suite 416 PASS (410 + 6). Screenshots: frame-samples/tiktok-draft/
post_tiktok_desktop.png + post_tiktok_mobile.png (verified
visually). Honest limits: mocked only — NOT live-verified.
Donal: git pull + restart, Connect TikTok first if not connected,
post with draft mode, then phone inbox tap to publish.

## 62. SOCIAL_TEST_FIX_V1 — TikTok/Facebook Test failures (2026-12-22)

Live on donal's PC: TikTok Test "Test ব্যর্থ (HTTP 404)", Facebook
Test "(#100) Tried accessing nonexisting field
(profile_picture_url)". Both were app bugs:

- TikTok Test called POST /v2/user/info/ — the endpoint is GET
  (developers.tiktok.com/docs/en/tiktok-api-v2-get-user-info);
  POST 404s. Now GET with fields=open_id,display_name,avatar_url,
  aligned with the connect callback that worked. error.code != ok
  also fails the test; provider error code/message/log_id are
  surfaced instead of a bare HTTP status.
- Facebook Test asked the Page node for profile_picture_url, an
  Instagram field. Facebook now requests id,name,username; Page
  picture stays the separate best-effort picture fetch (failure
  never fails Test). Instagram keeps
  id,username,profile_picture_url (correct there; callback
  instagram_business_account{...profile_picture_url} unchanged).
  Swept other fields= calls: no same-class fault (YouTube
  channels?part=snippet and Telegram getMe were already right).
- Token refresh: _social_access_token now refreshes proactively
  when expiry is within 1 hour (TikTok access token ~24h, card
  showed "1 day left"), so Test/post auto-refresh via the stored
  refresh_token (flat response parsing already fixed §60). If
  refresh fails while the old token is still valid, the old token
  is used; only an already-expired token surfaces the refresh
  error.

Tests: 7 new in tests/test_social_test_fix.py; the old TikTok
picture test mocked POST (which hid the bug) and now mocks GET.
Full suite 423 PASS (416 + 7).
Honest limit: mocked only — NOT live-verified until donal pulls,
restarts and presses Test on both cards again.

## 63. TikTok chunk size invalid_params fix (2026-12-22, TIKTOK_CHUNK_FIX_V1)

Live draft send failed: "The chunk size is invalid
(code invalid_params)". Root cause: chunk_size fixed 10MB with
total=ceil(size/chunk) — for a ~6.7MB video chunk_size exceeded
video_size, and ceil violates TikTok's floor rule
(developers.tiktok.com content-posting-api-reference-send-video-file:
total_chunk_count = floor(video_size/chunk_size); each chunk
5-64MB, final chunk absorbs trailing bytes; <=64MB may send whole
with chunk_size=video_size, count 1).

Fix _tiktok_chunk_plan(size) shared by draft inbox init and direct
post init: size <= 64MB -> (size, 1); larger -> 10MB chunks,
count=floor. _tiktok_chunk_ranges: final PUT range ends at size
(absorbs remainder), Content-Range exact; PUT 206 accepted as
intermediate success in both paths.

Tests: tests/test_tiktok_chunk.py (3 tests: 1MB/6.7MB/64MB/100MB/
105MB/200MB plans, ranges cover exactly, floor rule). All test
files pass in scratch venv run. Mocked only — NOT live-verified
until donal pulls, restarts and retries the draft send.

## 64. THUMB_FIX_V1 — thumbnail not sticking (2026-12-22)

Donal: post korle thumbnail bose na. Audit of all paths (post-now,
scheduled, bulk, history retry share _social_publish_facebook /
_social_meta_for_post): thumbnail reaches FB as `thumb` part and
TikTok direct as video_cover_timestamp_ms (framepick only).
Root bug: FB fallback POST /{video-id}/thumbnails ran ONLY when the
upload itself errored with "thumb" in the message. Meta accepting
the upload but silently ignoring the thumb part (reels) never
triggered the fallback, so the picked thumbnail never stuck.
Fix: after publish verified, if thumbnails list shows no preferred
thumbnail, set it via POST /{video-id}/thumbnails (is_preferred)
and verify again; honest note either way. TikTok draft inbox API
takes no cover — success note now says picked frame does not ride
the draft, choose cover on phone when posting. Default "frame"
source still sends nothing (platform first frame) by design.
Tests: test_fb_publish_verify mock updated for fallback POST;
fb_publish + tiktok_chunk + social_media 66 tests OK. Mocked only —
NOT live-verified until donal posts with a picked thumbnail.

## 65. THUMB_CHANGE_V1 — change posted video thumbnail (2026-12-23)

Donal: "post kora video er thamnel change korar option daw".
History page: each sent Facebook result gets a "থাম্বনেইল বদলান"
fold — product photo (disabled when the entry has no photo URL) /
video frame at chosen second (clamped before end) / own JPG-PNG
upload (<=2MB). _post_history_fb_thumbnail sets it on the SAME
posted video via POST /{video-id}/thumbnails (is_preferred=true),
verifies via thumbnails list, honest sent-vs-verified wording,
note + chosen source persisted on the history entry. Failures
(photo download, missing video file, bad upload, no token/remote
id) say thumbnail was NOT changed, no silent fallback. TikTok /
Instagram sent results show a plain note: posted cover cannot be
changed via API, use the phone app if it offers it. THUMB_FIX_V1
(b4cc7ee) untouched.
Tests: tests/test_thumb_change.py (4: upload set+verify+is_preferred,
photo failure honest/no POST, framepick clamp+unverified wording,
template option+TikTok note) + fb_publish + tiktok_chunk = 17 OK
mocked. NOT live-verified until donal pulls, restarts, changes one.

## 66. THUMB_CHANGE_V2 — option hidden on processing posts (2026-12-23)

Donal pulled + restarted and still saw no "থাম্বনেইল বদলান" in
History. Cause: template + _post_history_fb_thumbnail gated on
state == "sent" only; his Facebook posts sit in processing_unknown,
so the fold never rendered. Fix: _social_enrich_results adds
has_video_id (remote_id or parsed from URL); template shows the
fold for sent OR processing_unknown Facebook rows with a video id,
and a plain reason line when the id is missing (verify first / use
the Facebook app); backend accepts both states. TikTok/Instagram
note likewise covers processing rows.
Tests: test_thumb_change 5 OK (new: processing_unknown enrich +
backend + template gate). Mocked only; live check after donal pulls.

## 67. THUMB_CHANGE_V3 — all platforms (2026-12-23)

Donal: thumbnail change must work everywhere he posted.
Facebook + YouTube have real APIs: History fold now covers both
(YouTube via thumbnails.set on the same video id, route whitelists
facebook/youtube by account prefix, other platforms get an honest
refusal). TikTok: no post-publish cover API and the app cannot
change it either — page says choose cover at post time (phone draft
/ Direct frame). Instagram: no API; page points to app Reel
Edit > Cover. Telegram: no API; page says delete + resend with new
thumbnail. No fake success anywhere.
Tests: test_thumb_change 6 OK mocked (new YouTube set + notes).

## 68. REALTIME_PROGRESS_V1 — smooth real progress (2026-12-23)

Donal: percent must climb gradually in real time, not jump.
_ffmpeg_progress_run streams FFmpeg stderr and parses time=, mapping
encoded seconds / total into each stage's percent window: per-visual
clips 60-88 (each visual its slice, supplier clip included), join
88-91, subtitles 91-94, final mux 94-99. Percent is now float
(one decimal), monotonic (never backwards), capped 99 in the
progress helper — 100 only when the job truly finishes. Voice end
anchors 44. Generate overlay eases the bar toward the reported
percent every animation frame, never above reported; poll 400ms.
Batch poll 700ms, integer display, fill transition already smooth.
Tests: test_realtime_progress 3 OK (time parse, float/monotonic/cap,
real 3s encode climbs monotonically inside its window) +
test_progress_duration 12 OK. Live check after donal pulls.

## 69. UPLOAD_FEEDBACK_V1 — no more blind loading (2026-12-23)

Donal: "video upload e only loading" — during upload/post the page
showed only the browser loading indicator. Audit of every upload
path found: (1) social post submit is synchronous (platform upload
takes minutes) with NO page feedback and the button stayed live
(double-post risk); (2) supplier-clip upload used fetch() with no
progress — a big clip sat on "আপলোড হচ্ছে…" with no %, no timeout;
(3) over-size uploads died as bare HTML 413 the page could not
explain; (4) BGM/logo/thumbnail file forms likewise silent.
Fix: shared goinceUploadWithProgress (XHR) in _admin_ui_script —
supplier clip (generate+batch) shows real % + MB, then "যাচাই
হচ্ছে", 10-min timeout, Bangla reason on error (413/session/
network), client-side 200MB pre-check naming actual size. Every
real submit of postForm or a form with a chosen file shows a fixed
banner "…হচ্ছে… N সেকেন্ড — পেজ বন্ধ/রিলোড করবেন না" and locks the
submit button; async-handled submits (defaultPrevented) untouched.
413 handler returns Bangla JSON for /api/*.
Tests: test_upload_feedback 3 OK + test_supplier_clip 19 OK.
Live check after donal pulls: upload a clip (watch %), post a video
(watch banner + locked button).

## 70. FB_TOKEN_GUARD_V1 — checkpoint/code 190 prevention (2026-12-23)

Donal: Facebook post failed code 190 checkpoint ("log in to
www.facebook.com and follow the instructions"), raw English only;
"bar bar jeno ekoi issue na hoye". Fix: _social_meta_preflight
checks the Meta token (GET page/IG node) BEFORE uploading — a
checkpoint/dead token now fails in ~1s with Bangla steps
(facebook.com login, finish instructions, reconnect with new
token) instead of after a long upload; network failure does not
block. _social_fb_auth_error_bn translates code 190/checkpoint
everywhere (friendly error, upload error, Test, token paste).
Failed preflight/Test stamps last_test_ok=False so the account
card warns until a Test passes. Long-lived exchange is verified
(expires_in/debug_token): _social_facebook_long_lived returns
verified flag + reason; paste/OAuth store extra.token_kind and
the card warns while short-lived; missing client vs failed
exchange are named separately. Also fixed a pre-existing NameError
(platform undefined) in _post_history_fb_verify rescue.
Tests: test_fb_token_guard 6 OK + social_test_fix/fb_publish_verify/
social_pro/social_logos/thumb_change OK mocked.
Live check after donal pulls: press Test on Facebook card; if
checkpoint, follow the Bangla steps and paste a new token.

## §71 FB_TOKEN_SESSION_V1 (2026-12-23)
New token pasted, Test still code 190 session invalidated.
Audit: paste flow validated user token (/me) and listed Pages,
but never verified the Page tokens themselves; a dead-session
user token can list Pages whose tokens are already invalid, and
those were saved — Test (stored Page token, correct) then failed.
Also short-lived warning vanished at picker-save step, and a
token minted for a different Meta app than saved Client ID
(exchange impossible, same symptom as wrong App Secret) was
never named. Fix: verify each Page token (GET /{page-id}) before
staging, refuse all-dead with Bangla fresh-token steps;
debug_token app_id mismatch warning; picker-save keeps
short-lived warning and auto-Tests immediately.
Tests: test_fb_token_guard 8 OK (2 new), test_social_media 53 OK.

## §72 FB_TOKEN_AUTOSAVE_V1 (2026-12-23)
Verified-valid Explorer token still showed code 190 on Test.
Deep audit: no maxlength truncation (4096 cap only), save replaces
same-id account, Test uses stored Page token, exchange fallback
warns. Real trap: paste only staged Pages for picking; pressing
Test before tick+save tested the OLD dead stored token. Fix:
exactly one Page auto-saves immediately with auto-Test; pasted
token whitespace/newlines stripped. Tests: guard 8, social 53 OK.

## §73 RESULT_RETRY_V1 (2026-12-23)
Donal: some platforms fail, some succeed — retry the failed ones
without hunting History. Post-now result card now carries the retry
button itself ("আবার পাঠান (শুধু ব্যর্থ Nটি: labels)"), wired to the
existing _post_history_retry (failed only; sent/skipped never resent;
processing-unknown needs the checked-platform tick, shown on the
card too). return_to=post redirects back to the post page showing
the same results + outcome message. Tests: new
test_result_card_retry_failed_only (FB ok + Telegram fail -> button
names only Telegram; retry resends only telegram:999) + social_pro
suite OK mocked.

## §74 HISTORY_PRO_V1 (2026-12-23)
Donal: /admin/social/history unprofessional, many issues. Audit
(filled+empty, desktop+mobile screenshots) faults: raw
product_ad_<hash>.mp4 filename as headline; no totals/filter/search
(300 entries one long wall); full caption walls; per-entry repeated
long cover-no-API + FB-verify paragraphs; lowercase platform names
("facebook"); raw "processing" error; TikTok draft badge duplicated
as note; mobile badges clipped (nowrap); ⚠️ emoji; duplicate empty-
state button; retry not primary. Fix: friendly title (product name
or caption first line), stat strip (total/sent/failed/unknown),
filter chips + search + show-more (10), day grouping (আজ/গতকাল),
status chip per entry, caption clamped 2 lines + expand, cover
notes + verify explanation folded under "থাম্বনেইল বদলানো ও আরও
তথ্য", proper platform names, Bangla processing sentence, badge
wrap on mobile, warn icon, play overlay on thumb, retry primary.
All forms/actions unchanged (retry failed-only, fb_verify,
fb_thumbnail, tt-copy). Tests: new test_history_pro 3 + social_pro/
logos/thumb_change/fb_publish_verify/social_media = 101 OK mocked.

## §75 HISTORY_PRO_V2 (2026-12-23)
Donal again: history theme "kichu kaj kore na", very unprofessional.
Real Playwright click-test (25 seeded entries): filter chips,
show-more, caption fold, thumbnail fold, retry buttons all worked;
BROKEN: search by platform name returned 0 (placeholder promised
platform search, data-search lacked platform/label), TikTok title
copy button showed on entries with no TikTok result. Visual faults:
sparse tall cards, filename line, redundant "সফল · ১ সফল" chip,
big stat boxes, result rows too tall. Fix: data-search includes
platform/platform_key/label; tt-copy only with a TikTok result;
filename line removed; chip counts only when mixed; compact cards/
thumbs/result rows/actions, inline stat pills, sticky filter bar,
day heading rule. Click-test re-run: all pass, search facebook=10,
tiktok=6. Screenshot frame-samples/history-fix2/after_desktop.png.

## §76 HISTORY_ALL_V1 (2026-12-23)
Donal picked "all features from the 3 demos together" after demo
screenshot (frame-samples/history-combined/demo_combined.png).
Built with real data, no invented numbers: per-result + per-entry
views/likes/comments from the existing insights cache (refresh button
calls _insights_refresh; TikTok/Telegram show "—" with the reason,
missing cache shows the reason), KPI strip (attempts, success rate,
total views/likes/comments), attention banner (failed entries,
TikTok drafts waiting on phone, unknown), platform + date
(today/7/30/custom) filters, sort (new/views/failed/old), table/card
view toggle (localStorage), bulk select + bulk retry (failed only) +
bulk delete, single delete (history record only, platform video
untouched, confirm), CSV export (?export=csv, UTF-8 BOM, stats
columns), best post star + best-3 panel, 7-day views chart and
platform totals rail (from _insights_summary), caption copy, repost
link (?video= preselect). Click-test (Playwright, seeded): platform
filter 4→2, views sort best first, today filter, card view, select-all
count, 0 JS errors; screenshots history-combined/real_desktop.png +
real_mobile.png. Tests: history_pro 8 (2 new) + social_pro/advanced/
thumb_change/fb_publish_verify = 51 OK mocked.

## §77 RETRY_MERGE_V1 (2026-12-23)
Donal: some platforms posted, some failed; retry option exists, but
when the retry uploads, no separate new notification/entry is
needed — where "failed" showed, "posted" must show; the same entry
updates. Fault: _post_history_retry created a new scheduled post
and _schedule_send_post always recorded a NEW history entry with
only the retry attempt's results (original entry stayed "failed"
forever, plus a second entry appeared); scheduled-post retries did
the same. Fix: scheduled posts carry history_entry_id (set by
history retry; a first send records its entry and stores the id
back; pre-fix posts fall back to lookup by scheduled_post_id).
_schedule_send_post and stuck-send recovery merge the attempt into
that SAME entry via _post_history_merge (per-account row replaced,
order kept, counts recomputed, created_at unchanged = same card in
the same place, attempts/updated_at stamped, error cleared when
all sent). Entry deleted meanwhile -> fresh record, outcome never
lost. Per-result updated_at added so duplicate-skip still sees a
merged retry success at its real send time. Result-page retry
already re-showed the original entry, so the same card now flips
failed -> posted on refresh; message wording says so. Tests:
social_pro 20 (history retry + result-card retry now assert ONE
entry updated in place; new scheduled retry fail-again-then-succeed
stays one entry) + schedule_faults/social_schedule/
fb_publish_verify/history_pro 57 — all OK mocked.

## 78. PLATFORM_IDENTITY_V1 (2026-12-23)
Donal: which social media a post went to was not clear. Fault:
History meta line showed only small 22px logos with no names, result
rows showed a small avatar badge + account label with the platform
name in muted text, per-result stats were plain text. Fix: one
platform_chip macro (templates/_social_brand.html) — 30px real logo,
full platform name bold, account name under it, brand-colour border
+ tint (--brand per platform). Used in result_rows (History, post
result, Scheduled done — rows also get a brand-colour left border),
History "কোথায় পোস্ট হয়েছে:" chip row per entry, per-result stats
rows, Platform totals panel, account_chip (Scheduled rows), post
page duplicate warning / drafts / calendar / recent insights, and
Scheduled bulk account picker. Tests: social_logos +1 (chip, names,
brand colours on History/Scheduled), same-name chip assertions
updated; social_logos+history_pro+social_pro 39 OK mocked.
Screenshot verified desktop+mobile (frame-samples/platform-identity).

## 79. HISTORY_ROW_V3 (2026-12-23)
Donal picked Demo 3 clean-list row: status dot, small thumbnail,
title, meta line "Facebook ✓ · TikTok ✕ ব্যর্থ · date", views on
the right, "আবার পাঠান" primary button when failed, ⋯ expands the
rest (platform chips, caption, stats, result rows, verify/copy/
repost/delete, thumbnail change). All other features unchanged
(KPIs, attention, filters/search/platform/date/sort, table+card
view, bulk, CSV, chart, platform totals, best 3, retry merge).
Click-test found and fixed during build: retry button was inside
the folded area (invisible in the row) and ⋯ dropped below the
row; retry now sits in the row, ⋯ toggles the expand inline.
Full click-test: status/platform/date filters, search, views
sort, card view, select-all bulk count, expand, caption copy,
retry button visible — all OK, no JS errors.
Tests: history_pro+social_logos+social_pro 39 OK mocked.
Screenshot frame-samples/history-row-v3.

## 80. INSIGHTS_FIX_V1 (2026-12-23)
Platform totals showed views — for TikTok and Facebook. Causes:
(1) Facebook reel URL regex captured "reel" as the video ID, so
video_insights queried a bogus ID; fixed for reel/watch/videos/posts.
(2) One combined metric call — an invalid metric poisoned views and
the error was swallowed when likes existed; views metric now fetched
alone (total_video_views, fallback post_video_views) and a missing
views value always surfaces its reason. (3) No auto-update: History
GET now background-refreshes insights when cache is missing or >6h
old. (4) Platform totals panel now shows the reason under views —
(TikTok draft API has no views; Facebook permission/error text).
Note: app.py carries duplicate definitions of insights helpers; fix
applied to both copies. Tests: test_insights_fix 4 new +
history_pro 8, OK mocked.

## 81. READ_INSIGHTS_GUIDE_V1 (2026-12-23)
Facebook views need read_insights, but the token guide never asked
for it — every future token would arrive without views access and
History would show views — again. Fix: read_insights added to both
guide spots in templates/admin_social.html (Meta app permissions +
Graph API Explorer tick list, now "এই ৪টাই টিক দিন") with a plain
Bangla note that without it posting works but views do not come;
added to the Facebook OAuth scope; added to
_SOCIAL_FB_TOKEN_PERMISSIONS as expected-but-not-blocking — paste
still saves a token without it (posting must not break) but the
result message now warns in Bangla that views will not come and
how to mint a token that has it. Applied to both duplicate copies
of _social_fb_paste in app.py. Tests: test_insights_fix +3 (guide/
scope/permissions carry read_insights; paste without it warns but
saves; paste with it no warning) + fb_token_guard + social_media
68 OK, history_pro/social_logos/social_pro 39 OK, mocked. Existing
saved token unchanged — donal must mint a fresh token ticking
read_insights for views to start working.

## 82. FB_VIEWS_FIX_V2 (2026-12-23)
After read_insights was granted, Facebook views still failed with
code 1 "unknown error" — total_video_views alone is not reliable for
reels, and post_video_views is a post-level metric, not a
video_insights metric. Fix: try each path alone in order —
video_insights total_video_views (period=lifetime),
blue_reels_play_count, fb_reels_total_plays, bare video_insights
totals, then post insights post_video_views and post_media_view.
Parser accepts the reel/post metric names. If all fail, the reason
shows every attempt's real error labelled by metric. Applied to
both duplicate copies. Tests: test_insights_fix +2 (code1 then reel
metric succeeds; all-fail lists each error), 9 OK mocked. Real
views still need donal's pull/restart + refresh to confirm.

## 83. INSTAGRAM_TOKEN_PASTE_V1 (2026-12-23)
Instagram card had only OAuth Connect, which Meta rejects for the
local http callback ("Can't load URL" — app domains/HTTPS enforced),
so @goince0 could not be connected at all. Fix, mirroring Facebook
token paste: Instagram card now leads with "Token দিয়ে যুক্ত করুন"
(ig-token-paste) + Bangla Graph API Explorer guide (tick
instagram_basic, instagram_content_publish, pages_show_list,
pages_read_engagement); OAuth/Client ID-Secret folded as advanced.
New _social_ig_paste (both duplicate copies): validates /me,
refuses naming missing instagram permissions, exchanges long-lived
with the saved Meta client (short-lived warned plainly), resolves
each Page's instagram_business_account via /me/accounts (Page-token
paste also works via /{page}), verifies the Page token against the
IG node before saving (dead/code-190 tokens never stored), saves in
the exact OAuth account format (instagram:<id>, @username, Page
token, extra page_id/page_name/auth_method token) and auto-Tests.
No linked IG account is named plainly with the Linked accounts fix.
Re-add hint/anchor and remove message point at the token field.
Tests: test_instagram_token_paste 5 new + fb_token_guard +
social_saas_ui 19 OK; social_media/social_pro/social_logos 84 OK,
mocked. Real connect still needs donal's pull/restart + token paste.

## 84. THUMB_VISIBLE_V1 (2026-12-24)
Thumbnail change was buried two folds deep (row ⋯ -> "থাম্বনেইল
বদলানো ও আরও তথ্য" details -> "থাম্বনেইল বদলান" details), with a
bare native Choose File that clipped and no preview — donal kept
reporting it missing. Fix (template only): every Facebook/YouTube
sent/processing row now shows a visible "🖼 থাম্বনেইল বদলান"
button in the row itself; clicking opens the row detail and
scrolls to the thumbnail card. Both folds removed — the card is
open inside the detail with current-thumbnail preview (frame
route), three option cards (own upload / product photo / video
frame seconds), a styled drag-drop upload box (full filename,
never clipped), live preview of the chosen new image before
submit, and a primary submit button. Backend fb_thumbnail
unchanged. Click-test (Playwright, dummy post): row button
visible, click opens card, current preview + upload box visible,
choosing a file shows filename + new preview, mobile card
visible with 0px overflow. Tests: test_thumb_change (assertions
added) + history_pro + social_pro OK, mocked.
