import uuid
import threading
import json
import os, re, json, textwrap, subprocess, shutil, time, ipaddress
import random
from urllib.parse import urlparse
from pathlib import Path
import requests
from bs4 import BeautifulSoup
from flask import Flask, request, render_template, send_from_directory, flash, redirect, url_for, Response, abort, session, jsonify
from PIL import Image, ImageDraw, ImageFont, ImageOps

BASE = Path(__file__).resolve().parent

from dotenv import load_dotenv
load_dotenv(BASE / ".env")

def _get_non_duplicate_images(images, required_count):
    """পরপর একই ছবি না এসে, বারবার ঘুরে ঘুরে ছবি দেবে"""
    if not images:
        return []
    result = []
    idx = 0
    last_img = None
    while len(result) < required_count:
        img = images[idx % len(images)]
        # যদি আগের ছবির সাথে মিলে যায়, তবে পরের ছবি নেবে
        if img == last_img and len(images) > 1:
            idx += 1
            img = images[idx % len(images)]
        
        result.append(img)
        last_img = img
        idx += 1
    return result

_TTS_CACHE = {}
OUT = BASE / "output"
ASSETS = BASE / "assets"
OUT.mkdir(exist_ok=True)
ASSETS.mkdir(exist_ok=True)
app = Flask(__name__)
app.secret_key = os.environ.get("APP_SECRET", "local-dev-secret-change-me")
HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/125 Safari/537.36"}







def _save_bangla_voice_natural(text, output_path, bn_voice=None, rate="-10%", pitch="+0Hz"):
    """Reliable Bangla/English mixed TTS with verification and fallback.

    FREE Bangla voice via Microsoft Edge TTS (no API key, edge-tts library):
    bn_voice must be "bn-BD-NabanitaNeural" (female, default) or
    "bn-BD-PradeepNeural" (male). Overridable with the EDGE_TTS_VOICE_BN env var.
    """
    import re
    import asyncio
    import subprocess
    import tempfile
    from pathlib import Path

    bn_voice = (bn_voice or os.getenv("EDGE_TTS_VOICE_BN") or "bn-BD-NabanitaNeural").strip()
    if bn_voice not in ("bn-BD-NabanitaNeural", "bn-BD-PradeepNeural"):
        bn_voice = "bn-BD-NabanitaNeural"

    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if not text:
        raise ValueError("ভয়েসওভারের স্ক্রিপ্ট খালি।")

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    # ---- ১. Chunking: বাংলা ও English আলাদা করা ----
    pattern = re.compile(
        r"[\u0980-\u09FF]+|[A-Za-z]+(?:['’][A-Za-z]+)*|"
        r"\d+(?:[.,]\d+)*|[^\w\s]+|\s+|.",
        re.UNICODE
    )

    chunks = []
    current_text = ""
    current_lang = None

    for match in pattern.finditer(text):
        token = match.group(0)
        if re.search(r"[\u0980-\u09FF]", token):
            lang = "bn"
        elif re.search(r"[A-Za-z]", token):
            lang = "en"
        else:
            current_text += token
            continue

        if current_lang is not None and lang != current_lang:
            if current_text.strip():
                chunks.append((current_lang, current_text.strip()))
            current_text = ""

        current_lang = lang
        current_text += token

    if current_text.strip():
        chunks.append((current_lang, current_text.strip()))

    if not chunks:
        raise ValueError("বলার মতো টেক্সট পাওয়া যায়নি।")

    # ---- ২. Helper: ffprobe দিয়ে অডিও duration ----
    def _audio_duration(path):
        try:
            r = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
                capture_output=True, text=True, timeout=10
            )
            return float((r.stdout or "0").strip() or 0)
        except Exception:
            return 0.0

    # ---- ৩. Helper: ffmpeg দিয়ে অডিও mean volume ----
    def _audio_mean_volume(path):
        """Return mean_volume in dB, or -999 if silent/unreadable."""
        try:
            r = subprocess.run(
                ["ffmpeg", "-i", str(path), "-af", "volumedetect",
                 "-f", "null", "-"],
                capture_output=True, text=True, timeout=15
            )
            for line in (r.stderr or "").splitlines():
                if "mean_volume:" in line:
                    val = line.split("mean_volume:")[-1].strip().split()[0]
                    return float(val)
        except Exception:
            pass
        return -999.0

    # ---- ৪. Helper: একক chunk-এর জন্য edge-tts (retry সহ) ----
    async def _edge_tts_chunk(chunk, voice, chunk_file, max_retries=3):
        import edge_tts
        for attempt in range(max_retries):
            try:
                await edge_tts.Communicate(
                    text=chunk, voice=voice,
                    rate=rate, volume="+0%", pitch=pitch,
                ).save(str(chunk_file))
                if chunk_file.exists() and chunk_file.stat().st_size >= 2000:
                    return True
                print(f"[TTS] edge retry {attempt+1}/{max_retries} size={chunk_file.stat().st_size if chunk_file.exists() else 0}: {chunk[:40]}")
            except Exception as e:
                print(f"[TTS] edge error {attempt+1}/{max_retries}: {e}")
            try:
                chunk_file.unlink(missing_ok=True)
            except Exception:
                pass
            await asyncio.sleep(1.0)
        return False

    # ---- ৫. Helper: gTTS fallback (sync) ----
    def _gtts_fallback(chunk, lang, chunk_file):
        try:
            from gtts import gTTS
            gtts_lang = "bn" if lang == "bn" else "en"
            tts = gTTS(text=chunk, lang=gtts_lang, slow=False)
            tts.save(str(chunk_file))
            return chunk_file.exists() and chunk_file.stat().st_size >= 1000
        except Exception as e:
            print(f"[TTS] gTTS fallback failed: {e}")
            return False

    # ---- ৬. Main async: প্রতিটা chunk TTS + verify + fallback ----
    async def generate(parts, temp_dir):
        files = []
        for i, (lang, chunk) in enumerate(parts):
            voice = bn_voice if lang == "bn" else "en-US-AriaNeural"
            chunk_file = Path(temp_dir) / f"part_{i:03d}.mp3"

            # ৬ক. edge-tts চেষ্টা
            ok = await _edge_tts_chunk(chunk, voice, chunk_file, max_retries=3)

            # ৬খ. fail হলে gTTS fallback
            if not ok:
                print(f"[TTS] edge failed for part_{i:03d}, trying gTTS fallback...")
                ok = _gtts_fallback(chunk, lang, chunk_file)

            if not ok:
                raise RuntimeError(f"[TTS] part_{i:03d} সম্পূর্ণ ব্যর্থ: {chunk[:80]}")

            # ৬গ. Verify: duration + mean volume
            dur = _audio_duration(chunk_file)
            vol = _audio_mean_volume(chunk_file)
            chars = len(chunk.strip())
            ratio = chars / dur if dur > 0 else 0

            print(f"[TTS-CHECK] part_{i:03d} lang={lang} dur={dur:.2f}s vol={vol:.1f}dB chars={chars} ratio={ratio:.1f} text={chunk[:40]}")

            # ৬ঘ. সন্দেহজনক হলে retry (edge দিয়ে আবার)
            if dur < 0.3 or vol < -50:
                print(f"[TTS-CHECK][WARN] part_{i:03d} সন্দেহজনক (dur={dur:.2f}s vol={vol:.1f}dB) — আবার চেষ্টা")
                try:
                    chunk_file.unlink(missing_ok=True)
                except Exception:
                    pass
                ok2 = await _edge_tts_chunk(chunk, voice, chunk_file, max_retries=2)
                if not ok2:
                    ok2 = _gtts_fallback(chunk, lang, chunk_file)
                if ok2:
                    dur = _audio_duration(chunk_file)
                    vol = _audio_mean_volume(chunk_file)
                    print(f"[TTS-CHECK] part_{i:03d} retry পর dur={dur:.2f}s vol={vol:.1f}dB")

            if dur < 0.2:
                raise RuntimeError(f"[TTS] part_{i:03d} প্রায় নীরব: {chunk[:60]}")

            files.append(chunk_file)
            print(f"[TTS-OK] {voice}: {chunk[:60]}")

        return files

    # ---- ৭. Concat: প্রতিটা WAV verify + সামান্য pause ----
    with tempfile.TemporaryDirectory(dir=str(out.parent)) as td:
        files = asyncio.run(generate(chunks, td))

        if len(files) == 1:
            import shutil
            shutil.copy2(files[0], out)
            return

        # প্রতিটা MP3 → WAV (কোনো silenceremove নেই — কথা কাটবে না)
        wav_files = []
        silence_gap = Path(td) / "gap.wav"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
             "-t", "0.15", "-c:a", "pcm_s16le", str(silence_gap)],
            check=True
        )

        for i, f in enumerate(files):
            wav = Path(td) / f"clean_{i:03d}.wav"
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-v", "error",
                     "-i", str(f),
                     "-af", "aresample=44100",
                     "-ac", "2", "-c:a", "pcm_s16le", str(wav)],
                    check=True, timeout=30
                )
            except subprocess.CalledProcessError as e:
                # NARRATION_FAIL_LOUD_V1: a failed chunk used to be silently
                # skipped, so the video rendered with missing sentences and
                # no error. Raise instead — a partial narration is worse
                # than a clear error the user can retry.
                raise RuntimeError(
                    f"[CONCAT] part_{i:03d} WAV তৈরি ব্যর্থ — narration অসম্পূর্ণ থাকবে, তাই ভিডিও বানানো হচ্ছে না: {e}"
                ) from e

            if not wav.exists() or wav.stat().st_size < 1000:
                raise RuntimeError(
                    f"[CONCAT] part_{i:03d} WAV খুব ছোট — narration অসম্পূর্ণ থাকবে, তাই ভিডিও বানানো হচ্ছে না।"
                )

            dur = _audio_duration(wav)
            if dur < 0.1:
                raise RuntimeError(
                    f"[CONCAT] part_{i:03d} WAV প্রায় নীরব ({dur:.2f}s) — narration অসম্পূর্ণ থাকবে, তাই ভিডিও বানানো হচ্ছে না।"
                )

            wav_files.append(wav)

        if not wav_files:
            raise RuntimeError("[CONCAT] কোনো বৈধ WAV পাওয়া যায়নি — TTS সম্পূর্ণ ব্যর্থ")

        print(f"[CONCAT] মোট {len(wav_files)}টি WAV merge হবে")

        # concat demuxer (filter_complex-এর চেয়ে বেশি নির্ভরযোগ্য)
        list_file = Path(td) / "concat_list.txt"
        with open(list_file, "w", encoding="utf-8") as lf:
            for i, wf in enumerate(wav_files):
                lf.write(f"file '{wf.resolve()}'\n")
                if i < len(wav_files) - 1:
                    lf.write(f"file '{silence_gap.resolve()}'\n")

        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-f", "concat", "-safe", "0",
            "-i", str(list_file),
            "-c:a", "libmp3lame", "-b:a", "192k", "-ar", "44100", "-ac", "2",
            str(out)
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)

        if res.returncode != 0 or not out.exists() or out.stat().st_size < 1000:
            raise RuntimeError(f"[CONCAT] চূড়ান্ত merge ব্যর্থ: {res.stderr[-300:] if res.stderr else 'unknown'}")

        final_dur = _audio_duration(out)
        print(f"[CONCAT] চূড়ান্ত অডিও duration={final_dur:.2f}s")


# GEMINI_VOICE_SLOTS_V1: 8 self-service Gemini TTS key slots (accounts 1-8).
# Slot 1 = GEMINI_TTS_API_KEY, slot N = GEMINI_TTS_API_KEY_N. Keys already
# saved in .api_keys.json / .env keep working unchanged as slots 1-2.
GEMINI_VOICE_SLOT_COUNT = 8

def _gemini_voice_provider(slot):
    slot = int(slot)
    return "gemini" if slot == 1 else f"gemini{slot}"

def _gemini_voice_key_env(slot):
    slot = int(slot)
    return "GEMINI_TTS_API_KEY" if slot == 1 else f"GEMINI_TTS_API_KEY_{slot}"

GEMINI_VOICE_PROVIDERS = tuple(_gemini_voice_provider(n) for n in range(1, GEMINI_VOICE_SLOT_COUNT + 1))
GEMINI_VOICE_KEY_ENVS = tuple(_gemini_voice_key_env(n) for n in range(1, GEMINI_VOICE_SLOT_COUNT + 1))

# GEMINI_SELECTION_AUDIT_V1: display names for the voice that actually
# spoke (same wording as the async result UI in templates/index.html).
_VOICE_PROVIDER_LABELS = {
    "gemini": "Gemini (Account 1)", "gemini2": "Gemini (Account 2)",
    "gemini3": "Gemini (Account 3)", "gemini4": "Gemini (Account 4)",
    "gemini5": "Gemini (Account 5)", "gemini6": "Gemini (Account 6)",
    "gemini7": "Gemini (Account 7)", "gemini8": "Gemini (Account 8)",
    "edge": "Edge TTS",
}


def _tts_order():
    _load_app_env()
    # GEMINI_CHAIN_FIRST_V1: default order is the 8 Gemini slots first (1-8),
    # then the free Edge voice. Empty Gemini slots are filtered out below, so
    # with no Gemini key set Edge is still first, exactly as before.
    # AD_TTS_ORDER still controls the slot order and where Edge sits; names
    # of removed providers in an old saved value are ignored.
    raw = (os.getenv("AD_TTS_ORDER") or "gemini,gemini2,gemini3,gemini4,gemini5,gemini6,gemini7,gemini8,edge").lower()
    order = []
    allowed = {"edge"} | set(GEMINI_VOICE_PROVIDERS)
    for name in re.split(r"[,\s]+", raw):
        if name in allowed and name not in order:
            order.append(name)
    if "edge" not in order:
        order.append("edge")
    keyed = {provider: _gemini_voice_key_env(i + 1) for i, provider in enumerate(GEMINI_VOICE_PROVIDERS)}
    return [n for n in order if n == "edge" or (os.getenv(keyed[n]) or "").strip()]


def _tts_split(text, max_bytes):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(text.encode("utf-8")) <= max_bytes:
        return [text]
    parts, cur = [], ""
    for sent in re.findall(r"[^।.!?]+[।.!?]?", text):
        if cur and len((cur + sent).encode("utf-8")) > max_bytes:
            parts.append(cur.strip())
            cur = ""
        cur += sent
    if cur.strip():
        parts.append(cur.strip())
    return parts


def _tts_ffmpeg(args, data=None):
    import subprocess
    done = subprocess.run(["ffmpeg", "-y", "-v", "error"] + args, input=data, capture_output=True)
    if done.returncode != 0:
        raise RuntimeError("ffmpeg ত্রুটি: " + done.stderr.decode(errors="ignore")[:160])


_TTS_FILTER = "loudnorm=I=-16:TP=-1.5:LRA=11,aresample=44100"


def _tts_pcm_to_mp3(pcm, rate, out_path):
    _tts_ffmpeg(["-f", "s16le", "-ar", str(rate), "-ac", "1", "-i", "pipe:0", "-af", _TTS_FILTER,
                 "-c:a", "libmp3lame", "-b:a", "192k", str(out_path)], pcm)


def _tts_retry_delay(response):
    try:
        for d in (response.json().get("error", {}).get("details") or []):
            value = d.get("retryDelay")
            if value:
                return float(str(value).rstrip("s"))
    except Exception:
        pass
    try:
        return float(response.headers.get("Retry-After"))
    except Exception:
        return None


def _tts_gemini_audio(js):
    import base64
    for cand in js.get("candidates") or []:
        for part in (cand.get("content") or {}).get("parts") or []:
            inline = part.get("inlineData") or part.get("inline_data")
            if inline and inline.get("data"):
                mime = str(inline.get("mimeType") or inline.get("mime_type") or "").lower()
                if mime and "l16" not in mime and "pcm" not in mime:
                    raise RuntimeError("Gemini TTS: অপ্রত্যাশিত অডিও ধরন " + mime)
                m = re.search(r"rate=(\d+)", mime)
                return base64.b64decode(inline["data"]), (int(m.group(1)) if m else 24000)
    return None


def _tts_gemini(text, out_path, key_env="GEMINI_TTS_API_KEY", quota_provider="gemini", gemini_voice=None):
    key = (os.getenv(key_env) or "").strip()
    if not key:
        raise RuntimeError(f"{key_env} configured নয়")
    models = [m.strip() for m in (os.getenv("GEMINI_TTS_MODEL") or "gemini-2.5-flash-preview-tts").split(",") if m.strip()]
    # VARIATION_V1: a per-render voice override; falls back to the env default.
    voice = (gemini_voice or os.getenv("GEMINI_TTS_VOICE") or "Kore").strip()
    max_wait = float(os.getenv("GEMINI_TTS_MAX_WAIT") or 60)
    style = ("Read the following aloud as a warm, clear, friendly Bangla voice-over for a product ad, at a calm and slightly "
             "slow pace. Pronounce English words and model numbers in English. Read exactly the text, add nothing:\n\n")
    pcm_all, rate = b"", 24000
    for chunk in _tts_split(text, 1500):
        got, last = None, None
        for model in models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            body = {"contents": [{"parts": [{"text": style + chunk}]}],
                    "generationConfig": {"responseModalities": ["AUDIO"],
                                         "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}}}
            for attempt in range(3):
                r = requests.post(url, headers={"x-goog-api-key": key, "Content-Type": "application/json"}, json=body, timeout=90)
                _api_quota_handle_response(quota_provider, "voice", r)
                if r.status_code == 429:
                    wait = _tts_retry_delay(r)
                    if wait is not None and wait <= max_wait and attempt < 2:
                        time.sleep(wait + 1)
                        continue
                    raise RuntimeError("Gemini TTS: ব্যবহারের সীমা শেষ (429)")
                if r.status_code in (500, 503) and attempt < 2:
                    time.sleep(2 + 2 * attempt)
                    continue
                if r.status_code in (400, 404):
                    last = RuntimeError(f"Gemini TTS মডেল/অনুরোধ ত্রুটি ({model}): " + r.text[:160])
                    break
                if r.status_code != 200:
                    raise RuntimeError(f"Gemini TTS HTTP {r.status_code}: " + r.text[:160])
                audio = _tts_gemini_audio(r.json())
                if audio is None:
                    if attempt < 2:
                        time.sleep(1.5)
                        continue
                    last = RuntimeError("Gemini TTS: অডিওর বদলে লেখা ফেরত এসেছে")
                    break
                got = audio
                break
            if got is not None:
                break
        if got is None:
            raise last or RuntimeError("Gemini TTS ব্যর্থ")
        pcm_all += got[0]
        rate = got[1]
    _tts_pcm_to_mp3(pcm_all, rate, out_path)


def _tts_call(name, text, out_path, bn_voice=None, gemini_voice=None, edge_rate="-10%", edge_pitch="+0Hz"):
    started = time.monotonic()
    try:
        _api_quota_guard(name, "voice", len(str(text or "")))
        if name == "gemini" or re.fullmatch(r"gemini[2-8]", str(name)):
            # GEMINI_VOICE_SLOTS_V1: any of the 8 Gemini slots; a 429/quota
            # failure here raises and _VoiceSession moves to the next slot.
            slot = 1 if name == "gemini" else int(str(name)[6:])
            result = _tts_gemini(text, out_path, key_env=_gemini_voice_key_env(slot), quota_provider=name, gemini_voice=gemini_voice)
        else:
            result = _save_bangla_voice_natural(text, out_path, bn_voice=bn_voice, rate=edge_rate, pitch=edge_pitch)
        _record_api_usage(name, "voice", len(str(text or "")), True, time.monotonic() - started)
        return result
    except _APIQuotaBlocked:
        raise
    except Exception as exc:
        _record_api_usage(name, "voice", len(str(text or "")), False, time.monotonic() - started, str(exc))
        raise


class _VoiceSession:
    # Picks the first working voice service and keeps it for the whole video (re-does earlier scenes if it has to switch).

    def __init__(self, provider_choice="auto", edge_voice=None, gemini_voice=None, edge_rate="-10%", edge_pitch="+0Hz"):
        _load_app_env()
        # EDGE_BANGLA_VOICES: "female" -> bn-BD-NabanitaNeural, "male" -> bn-BD-PradeepNeural.
        self.edge_voice = EDGE_BANGLA_VOICES.get(
            str(edge_voice or "").strip().lower(), EDGE_BANGLA_VOICES["female"])
        # VARIATION_V1: per-render Gemini voice override (None = env default).
        self.gemini_voice = (str(gemini_voice).strip() if gemini_voice else None) or None
        # ANTI_REUSE_V2: seed-chosen Edge rate/pitch (vary-voice tick only).
        self.edge_rate = str(edge_rate or "-10%")
        self.edge_pitch = str(edge_pitch or "+0Hz")
        choice = str(provider_choice or "auto").strip().lower()
        if choice == "auto":
            self.order = _tts_order()
        elif choice == "edge" or choice in GEMINI_VOICE_PROVIDERS:
            # VOICE_EXPLICIT_PROVIDER_FALLBACK_V1:
            # Try the selected provider first, then the others.
            # GEMINI_CHAIN_FIRST_V1: a Gemini choice runs the WHOLE Gemini
            # chain (chosen slot, then the remaining slots 1-8) BEFORE the
            # free Edge voice — Edge must not interrupt the chain.
            if choice in GEMINI_VOICE_PROVIDERS:
                fallback_order = (
                    [p for p in GEMINI_VOICE_PROVIDERS if p != choice]
                    + ["edge"]
                )
            else:
                fallback_order = ["edge"] + list(GEMINI_VOICE_PROVIDERS)
            configured_order = _tts_order()
            self.order = list(dict.fromkeys(
                [choice] + fallback_order + configured_order
            ))
        else:
            raise RuntimeError("সঠিক Voice Provider নির্বাচন করুন।")
        self.idx = 0
        self.done = []

    @property
    def provider(self):
        return self.order[self.idx]

    def speak(self, text, out_path):
        last = None
        for idx in range(self.idx, len(self.order)):
            name = self.order[idx]
            try:
                if idx != self.idx:
                    for t, o in self.done:
                        _tts_call(name, t, o, bn_voice=self.edge_voice, gemini_voice=self.gemini_voice, edge_rate=self.edge_rate, edge_pitch=self.edge_pitch)
                _tts_call(name, text, out_path, bn_voice=self.edge_voice, gemini_voice=self.gemini_voice, edge_rate=self.edge_rate, edge_pitch=self.edge_pitch)
                self.idx = idx
                self.done.append((text, out_path))
                print(f"ভয়েস সেবা: {name}")
                return
            except Exception as exc:
                last = exc
                print(f"WARNING: ভয়েস সেবা '{name}' কাজ করেনি: {str(exc)[:200]}")
        raise RuntimeError("কোনো ভয়েস সেবা কাজ করেনি: " + str(last)[:200])


def clean(s):
    return re.sub(r"\s+", " ", (s or "")).strip()

def get_meta(soup, keys):
    for key in keys:
        tag = soup.find("meta", attrs={"property": key}) or soup.find("meta", attrs={"name": key})
        if tag and tag.get("content"):
            return clean(tag["content"])
    return ""

def _normalise_url(url):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("সঠিক http:// বা https:// প্রোডাক্ট URL দিন।")
    _check_public_url(url)
    return parsed


# URL_SAFETY_V1: only public http(s) websites may be fetched (blocks localhost, LAN and cloud-metadata addresses).
# For testing a local site, start the server with AD_ALLOW_PRIVATE_URLS=1
import socket as _socket
from functools import lru_cache as _lru_cache
from urllib.parse import urljoin as _urljoin

_SELF_PREVIEW_PREFIX = "http://127.0.0.1:8787/output/"


def _allow_private_urls():
    return (os.getenv("AD_ALLOW_PRIVATE_URLS") or "").strip().lower() in ("1", "true", "yes")


@_lru_cache(maxsize=512)
def _host_is_public(host, port):
    try:
        infos = _socket.getaddrinfo(host, port, type=_socket.SOCK_STREAM)
    except Exception:
        raise ValueError("এই ঠিকানাটি খুঁজে পাওয়া যায়নি: " + str(host))
    if not infos:
        raise ValueError("এই ঠিকানাটি খুঁজে পাওয়া যায়নি: " + str(host))
    for info in infos:
        ip = ipaddress.ip_address(str(info[4][0]).split("%")[0])
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        if not ip.is_global or ip.is_multicast:
            return False
    return True


def _check_public_url(url):
    """Raise ValueError unless url is http(s) and its host resolves only to public IP addresses."""
    url = str(url or "").strip()
    if url.startswith(_SELF_PREVIEW_PREFIX):
        return
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("সঠিক http:// বা https:// প্রোডাক্ট URL দিন।")
    if _allow_private_urls():
        return
    if parsed.username or parsed.password:
        raise ValueError("URL-এ ইউজারনেম বা পাসওয়ার্ড দেওয়া যাবে না।")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise ValueError("URL-এর পোর্ট নম্বর সঠিক নয়।")
    if not _host_is_public(parsed.hostname.lower(), port):
        raise ValueError(
            "নিরাপত্তার কারণে শুধু পাবলিক ওয়েবসাইটের লিংক নেওয়া হয়; localhost বা ভেতরের নেটওয়ার্কের ঠিকানা ব্লক করা আছে। "
            "নিজের লোকাল সাইট টেস্ট করতে চাইলে সার্ভার চালান: AD_ALLOW_PRIVATE_URLS=1 ./run.sh"
        )


def _safe_get(url, **kwargs):
    """requests.get that checks the URL and every redirect hop against _check_public_url."""
    kwargs.pop("allow_redirects", None)
    session = requests.Session()
    for _ in range(8):
        _check_public_url(url)
        response = session.get(url, allow_redirects=False, **kwargs)
        if response.is_redirect:
            target = _urljoin(response.url, response.headers.get("Location", ""))
            response.close()
            url = target
            continue
        return response
    raise ValueError("লিংকটি অনেকবার রিডাইরেক্ট হয়েছে।")


def _playwright_guard(route):
    """Playwright route handler: abort any browser request that is not a public http(s) address."""
    try:
        target = route.request.url
        scheme = target.split(":", 1)[0].lower()
        if scheme in ("http", "https", "ws", "wss"):
            _check_public_url(target.replace("wss://", "https://", 1).replace("ws://", "http://", 1))
        route.continue_()
    except Exception:
        try:
            route.abort()
        except Exception:
            pass

def _is_usable_image_url(value):
    """Reject tracking pixels and non-image tracking URLs before displaying them."""
    if not isinstance(value, str):
        return False
    value = value.strip()
    if not value or value.startswith(("data:", "blob:", "javascript:")):
        return False
    try:
        u = urlparse(value)
    except Exception:
        return False
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    host = u.hostname.lower().rstrip(".")
    path = (u.path or "").lower()
    full = (host + path + "?" + u.query).lower()
    if host in ("facebook.com", "www.facebook.com") and (path == "/tr" or path.startswith("/tr/")):
        return False
    if any(bit in full for bit in ("google-analytics.com", "doubleclick.net", "/pixel", "tracking-pixel", "1x1.gif", "spacer.gif", "beacon.gif")):
        return False
    if "ev=pageview" in full or "noscript=1" in full and host.endswith("facebook.com"):
        return False
    if re.search(r"(?:^|[?&])(?:event|ev)=pageview(?:&|$)", u.query, re.I) and "facebook" in host:
        return False
    if path.endswith((".html", ".htm", ".php", ".json", ".xml")) and not any(k in u.query.lower() for k in ("format=jpg", "format=jpeg", "format=png", "format=webp", "image=")):
        return False
    return True

def _absolute_image(value, base_url):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if not value:
        return ""
    from urllib.parse import urljoin
    if value.startswith("//"):
        value = "https:" + value
    else:
        value = urljoin(base_url, value)
    return value if _is_usable_image_url(value) else ""

def _image_score(value, alt="", context="", width=0, height=0, source="dom", visible=True):
    if not _is_usable_image_url(value):
        return -10000
    score = {"product-json": 105, "itemprop": 95, "browser-dom": 55, "html-dom": 50,
             "meta": 25, "twitter": 20, "background": 35}.get(source, 0)
    altc = (alt or "").lower()
    ctx = (context or "").lower()
    u = (value or "").lower()
    positive = ("product", "gallery", "detail", "main-image", "product-image", "woocommerce", "slick-slide", "swiper-slide", "zoom")
    negative = ("logo", "avatar", "icon", "banner", "payment", "sprite", "flag", "rating", "star", "social", "facebook", "pixel", "header", "footer", "badge")
    if any(w in altc for w in ("product", "item", "প্রোডাক্ট", "পণ্য")):
        score += 16
    if altc:
        score += 4
    if any(w in ctx for w in positive):
        score += 25
    if any(w in ctx for w in negative) or any(w in u for w in ("logo", "avatar", "icon", "sprite", "pixel", "tracking")):
        score -= 55
    try:
        w, h = int(float(width or 0)), int(float(height or 0))
    except Exception:
        w, h = 0, 0
    if w and h:
        area = w * h
        if w <= 2 and h <= 2:
            return -10000
        if w >= 180 and h >= 180:
            score += 24
        elif w >= 100 and h >= 100:
            score += 12
        elif w < 60 or h < 60:
            score -= 22
        if area > 160000:
            score += 8
    if not visible:
        score -= 10
    return score

def _set_image(result, value, base_url, score):
    value = _absolute_image(value, base_url)
    if not value:
        return
    if score > result.get("image_rank", -1):
        result["image"] = value
        result["image_rank"] = score

def _walk_product_json(obj, result, base_url):
    """Extract Product/Offer fields from Schema.org JSON-LD; prioritize Product images."""
    if isinstance(obj, list):
        for item in obj:
            _walk_product_json(item, result, base_url)
        return
    if not isinstance(obj, dict):
        return
    typ = obj.get("@type", "")
    types = typ if isinstance(typ, list) else [typ]
    type_names = [str(t).lower().rsplit("/", 1)[-1] for t in types]
    is_product = any(t == "product" for t in type_names)
    if is_product:
        result["title"] = result["title"] or clean(obj.get("name", ""))
        result["description"] = result["description"] or clean(obj.get("description", ""))
        img = obj.get("image", "")
        candidates = img if isinstance(img, list) else [img]
        for candidate in candidates:
            if isinstance(candidate, dict):
                candidate = candidate.get("url") or candidate.get("contentUrl") or ""
            if isinstance(candidate, str):
                _set_image(result, candidate, base_url, _image_score(candidate, context="product schema", source="product-json"))
                if result.get("image") == _absolute_image(candidate, base_url):
                    break
    if any(t in ("offer", "aggregateoffer") for t in type_names) or "price" in obj:
        price = obj.get("price") or obj.get("lowPrice") or obj.get("highPrice")
        currency = obj.get("priceCurrency", "")
        if price and not result["price"]:
            result["price"] = clean(f"{price} {currency}")
    # Walk nested graph, product, and offers objects.
    for key, value in obj.items():
        if key != "image" and isinstance(value, (dict, list)):
            _walk_product_json(value, result, base_url)

def _extract_from_html(html, url):
    from urllib.parse import urljoin
    soup = BeautifulSoup(html, "html.parser")
    result = {"title":"", "description":"", "image":"", "image_rank":-1, "price":""}
    result["title"] = get_meta(soup, ["og:title", "twitter:title"])
    if not result["title"] and soup.title:
        result["title"] = clean(soup.title.get_text(" ", strip=True))
    result["description"] = get_meta(soup, ["og:description", "description", "twitter:description"])
    # যদি মেটা ডেসক্রিপশন খালি থাকে, তবে পেজের <p> ট্যাগ থেকে বড় টেক্সট নাও
    if not result["description"]:
        paragraphs = []
        for p_tag in soup.find_all("p"):
            txt = clean(p_tag.get_text(" ", strip=True))
            if len(txt) > 50:
                paragraphs.append(txt)
        if paragraphs:
            result["description"] = " ".join(paragraphs[:5])[:2000]

    # Metadata images are only fallback candidates. Tracking-pixel URLs are rejected.
    for prop, rank, source in (("og:image", 25, "meta"), ("og:image:url", 24, "meta"), ("twitter:image", 20, "twitter"), ("twitter:image:src", 19, "twitter")):
        tag = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
        if tag and tag.get("content"):
            value = tag.get("content")
            _set_image(result, value, url, _image_score(value, source=source, context=prop, width=tag.get("width"), height=tag.get("height")))

    for script in soup.find_all("script", attrs={"type": re.compile("ld\\+json", re.I)}):
        try:
            data = json.loads(script.string or script.get_text())
            _walk_product_json(data, result, url)
        except Exception:
            pass

    # Examine every actual img/lazy-load attribute, not just the first img on the page.
    for img in soup.find_all("img"):
        attrs = img.attrs
        values = []
        for key in ("src", "data-src", "data-lazy-src", "data-original", "data-zoom-image", "data-image", "data-large-image"):
            val = attrs.get(key)
            if isinstance(val, str) and val.strip():
                values.append(val.strip())
        for key in ("srcset", "data-srcset", "data-lazy-srcset"):
            val = attrs.get(key)
            if isinstance(val, str) and val.strip():
                first = val.split(",")[0].strip().split()[0]
                values.append(first)
        parent_bits = []
        parent = img
        for _ in range(4):
            if not parent:
                break
            parent_bits.extend([str(parent.get("id", "")), " ".join(parent.get("class", [])) if isinstance(parent.get("class", []), list) else str(parent.get("class", ""))])
            parent = parent.parent
        context = " ".join(parent_bits)
        alt = str(attrs.get("alt", ""))
        width, height = attrs.get("width", 0), attrs.get("height", 0)
        source = "itemprop" if img.get("itemprop") == "image" or img.find_parent(attrs={"itemprop":"image"}) else "html-dom"
        for value in values:
            score = _image_score(value, alt, context, width, height, source=source)
            _set_image(result, value, url, score)

    # Product price candidates from common metadata and HTML attributes.
    if not result["price"]:
        candidates = [
            soup.find("meta", attrs={"property":"product:price:amount"}),
            soup.find("meta", attrs={"itemprop":"price"}),
            soup.find(attrs={"itemprop":"price"}),
            soup.find(attrs={"data-price":True}),
        ]
        for tag in candidates:
            if tag:
                val = tag.get("content") or tag.get("data-price") or tag.get_text(" ", strip=True)
                if val and clean(val):
                    result["price"] = clean(val)
                    currency = soup.find("meta", attrs={"property":"product:price:currency"})
                    if currency and currency.get("content") and currency["content"] not in result["price"]:
                        result["price"] += " " + currency["content"]
                    break
    return result

def _generic_title(value):
    value = clean(value).lower()
    return not value or any(term in value for term in ("online shop", "online store", "shop online", "welcome to", "home page", "homepage"))

def fetch_product(url):
    parsed = _normalise_url(url)
    result = {"title":"", "description":"", "image":"", "image_rank":-1, "price":""}
    errors = []
    try:
        r = _safe_get(url, headers=HEADERS, timeout=18)
        r.raise_for_status()
        extracted = _extract_from_html(r.text, r.url)
        for key in ("title", "description", "price"):
            if extracted.get(key):
                result[key] = extracted[key]
        if extracted.get("image"):
            _set_image(result, extracted["image"], r.url, extracted.get("image_rank", 0))
    except Exception as e:
        errors.append("HTML: " + str(e)[:140])

    # Launch Chromium when the image is missing/invalid or key product details are absent.
    if not (result["title"] and result["description"] and result["price"] and _is_usable_image_url(result["image"])):
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page(viewport={"width": 1365, "height": 900}, locale="bn-BD", device_scale_factor=1)
                page.route("**/*", _playwright_guard)
                page.goto(url, wait_until="domcontentloaded", timeout=35000)
                try:
                    page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                page.wait_for_timeout(2000)
                try:
                    page.evaluate("window.scrollTo(0, Math.min(document.body.scrollHeight, 1200))")
                    page.wait_for_timeout(800)
                except Exception:
                    pass
                browser_data = page.evaluate(r"""() => {
                  const metaVals = [...document.querySelectorAll('meta[property="og:image"],meta[property="og:image:url"],meta[name="twitter:image"],meta[name="twitter:image:src"]')]
                    .map(e => ({url:e.content || '', source:e.getAttribute('property') || e.getAttribute('name') || ''})).filter(x=>x.url);
                  const h1 = [...document.querySelectorAll('h1')].map(e=>(e.innerText||e.textContent||'').trim()).find(Boolean) || '';
                  const images = [...document.querySelectorAll('img')].map(img => {
                    const r = img.getBoundingClientRect();
                    const ctx = [...(function*(e){for(let i=0;e&&i<4;i++,e=e.parentElement) yield e; })(img)]
                      .map(e => [e.id || '', typeof e.className==='string'?e.className:'', e.getAttribute('data-testid')||''].join(' ')).join(' ');
                    return {url:img.currentSrc || img.src || img.getAttribute('data-src') || img.getAttribute('data-lazy-src') || img.getAttribute('data-original') || '',
                      alt:img.alt||'', w:img.naturalWidth||Number(img.getAttribute('width'))||0, h:img.naturalHeight||Number(img.getAttribute('height'))||0,
                      cw:Math.round(r.width||0), ch:Math.round(r.height||0), context:ctx, visible:!!(r.width&&r.height&&r.bottom>0&&r.right>0)};
                  }).filter(x=>x.url);
                  const price = () => {
                    const selectors=['meta[property="product:price:amount"]','meta[itemprop="price"]','[itemprop="price"]','[data-testid*="price"]','[class*="price"]','[id*="price"]'];
                    for(const s of selectors){ const e=document.querySelector(s); if(e){ const v=(e.getAttribute('content')||e.getAttribute('data-price')||e.innerText||e.textContent||'').trim(); if(v) return v; } }
                    return '';
                  };
                  const desc = document.querySelector('meta[property="og:description"],meta[name="description"],meta[name="twitter:description"],[itemprop="description"]');
                  return {title:document.title||'', h1,
                    description:desc?(desc.content||desc.innerText||desc.textContent||'').trim():'',
                    price:price(), metaVals, images,
                    jsonld:[...document.querySelectorAll('script[type="application/ld+json"]')].map(e=>e.textContent).filter(Boolean),
                    body:(document.body?.innerText||'').slice(0,15000)};
                }""")
                browser.close()

            browser_title = clean(browser_data.get("h1") or "")
            if browser_title and (_generic_title(result["title"]) or len(browser_title) < len(result["title"]) * 0.8):
                result["title"] = browser_title
            elif not result["title"] and browser_data.get("title"):
                result["title"] = clean(browser_data["title"])
            if not result["description"] and browser_data.get("description"):
                result["description"] = clean(browser_data["description"])
            for item in browser_data.get("metaVals", []):
                value = item.get("url", "")
                source = "twitter" if "twitter" in item.get("source", "").lower() else "meta"
                _set_image(result, value, url, _image_score(value, source=source, context=item.get("source", "")))
            for item in browser_data.get("images", []):
                value = item.get("url", "")
                width = item.get("w") or item.get("cw") or 0
                height = item.get("h") or item.get("ch") or 0
                sc = _image_score(value, item.get("alt", ""), item.get("context", ""), width, height,
                                  source="browser-dom", visible=item.get("visible", True))
                _set_image(result, value, url, sc)
            for raw in browser_data.get("jsonld", []):
                try:
                    _walk_product_json(json.loads(raw), result, url)
                except Exception:
                    pass
            # Do not use the entire visible page as a product description:
            # it often includes navigation, reviews, stock labels and price widgets.
            # Keep description empty when no product-specific description was found.
            if not result["price"] and browser_data.get("body"):
                body = browser_data["body"]
                match = re.search(r"(?:৳|Tk\.?|BDT\s*)\s*[0-9০-৯][0-9০-৯,]*(?:\.[0-9০-৯]{1,2})?|[0-9০-৯][0-9০-৯,]*(?:\.[0-9০-৯]{1,2})?\s*(?:৳|Tk\.?|BDT)", body, re.I)
                if match:
                    result["price"] = clean(match.group(0))
        except Exception as e:
            errors.append("Browser: " + str(e)[:180])

    title = result["title"] or parsed.netloc
    image = result["image"] if _is_usable_image_url(result["image"]) else ""
    return {"url": url, "title": title[:180], "description": result["description"][:1200],
            "image": image, "price": result["price"][:80], "domain": parsed.netloc,
            "fetch_note": "; ".join(errors)[:350]}

# ONLY_MAIN_PRODUCT_IMAGES_V1: images come only from the linked product itself (its JSON-LD Product, og:image and its own
# product block) - never from related / recommended / "you may also like" sections, menus, footers or cards of other products.
_MP_IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".avif", ".gif", ".bmp", ".svg")
_MP_ATTRS = ("src", "data-src", "data-lazy-src", "data-original", "data-zoom-image", "data-image",
             "data-large-image", "data-full-image", "data-image-url")
_MP_RELATED_ATTR = re.compile(
    r"(?:^|[\s_\-:])(?:related|recommend\w*|similar|also[-_ ]?(?:like|bought|viewed|purchased)|"
    r"you[-_ ]?may[-_ ]?(?:also[-_ ]?)?like|up[-_ ]?sell|cross[-_ ]?sell|recent(?:ly)?[-_ ]?viewed|"
    r"more[-_ ]?(?:from|products?|items?)|other[-_ ]?(?:products?|items?)|popular|trending|best[-_ ]?sell\w*|"
    r"top[-_ ]?rated|new[-_ ]?arrivals?|hot[-_ ]?deals?|flash[-_ ]?sale|featured[-_ ]?(?:products?|items?|collection)|"
    r"same[-_ ]?categor\w*|product[-_ ]?(?:cards?|tiles?)|navbar|menu|footer|sidebar|newsletter|instagram|"
    r"testimonials?|reviews?)(?=$|[\s_\-:])", re.I)
_MP_RELATED_HEADING = re.compile(
    r"(related|similar|you may also|may also like|recommended|recently viewed|more products|other products|"
    r"more from|popular|trending|best sell|new arrival|customers also|সম্পর্কিত|রিলেটেড|একই (?:ধরনের|রকম)|"
    r"আরও দেখুন|আরো দেখুন|আপনার পছন্দ|অন্যান্য (?:পণ্য|প্রোডাক্ট)|জনপ্রিয়|নতুন পণ্য|সাজেস্টেড)", re.I)


def _mp_tokens(text):
    return set(re.findall(r"[0-9A-Za-z\u0980-\u09FF]+", str(text or "").lower()))


def _mp_overlap(a, b):
    ta, tb = _mp_tokens(a), _mp_tokens(b)
    return len(ta & tb) / max(1, len(ta)) if ta and tb else 0.0


def _mp_img_key(value):
    from urllib.parse import urlparse as _up
    name = _up(str(value or "")).path.lower().rsplit("/", 1)[-1]
    name = re.sub(r"\.(?:jpe?g|png|webp|avif|gif|bmp|svg)$", "", name)
    name = re.sub(r"(?:[-_]\d{2,4}x\d{2,4}|[-_@]\d(?:\.\d)?x|[-_](?:thumb|thumbnail|small|medium|large|grande|master|compact|pico|icon|original|full|scaled))+$", "", name)
    return name


def _mp_attr_text(tag):
    cls = tag.get("class", [])
    bits = [str(tag.get("id", "")), " ".join(cls) if isinstance(cls, list) else str(cls),
            str(tag.get("data-testid", "")), str(tag.get("data-section-type", "")), str(tag.get("aria-label", ""))]
    return " ".join(bits)


def _mp_slug(path):
    parts = [x for x in str(path or "").lower().split("/") if x]
    return parts[-1] if parts else ""


def _mp_urls_of(tag):
    out = []
    for name in _MP_ATTRS:
        value = tag.get(name)
        if isinstance(value, str) and value.strip():
            out.append(value.strip())
    for name in ("srcset", "data-srcset", "data-lazy-srcset"):
        value = tag.get(name)
        if isinstance(value, str):
            for part in value.split(","):
                bits = part.strip().split()
                if bits:
                    out.append(bits[0])
    return out


def _mp_is_other_link(tag, page_url):
    from urllib.parse import urljoin as _uj, urlparse as _up, parse_qs as _pq
    a = tag.find_parent("a")
    if a is None:
        return False
    href = str(a.get("href", "")).strip()
    if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
        return False
    target, here = _up(_uj(page_url, href)), _up(page_url)
    if target.path.lower().endswith(_MP_IMG_EXT):
        return False
    if target.netloc.lower() != here.netloc.lower():
        return True
    if _mp_slug(target.path) != _mp_slug(here.path):
        return True
    qa, qb = _pq(target.query), _pq(here.query)
    for key in ("id", "product_id", "pid", "sku", "slug", "product", "item", "p"):
        if key in qa and key in qb and qa[key] != qb[key]:
            return True
    return False


def _mp_in_chrome(tag):
    for anc in tag.parents:
        if anc.name in ("body", "html", "[document]"):
            break
        if anc.name in ("header", "nav", "footer", "aside"):
            return True
        if str(anc.get("role", "")).lower() in ("navigation", "banner", "contentinfo", "complementary"):
            return True
    return False


def _mp_excluded(tag, root, page_url):
    if _mp_in_chrome(tag):
        return "menu/header/footer"
    if _mp_is_other_link(tag, page_url):
        return "links to another product"
    for anc in tag.parents:
        if anc is root or anc.name in ("body", "html", "[document]"):
            break
        if _MP_RELATED_ATTR.search(_mp_attr_text(anc)):
            return "related/recommended section"
        for h in anc.find_all(["h2", "h3", "h4", "h5"], recursive=False):
            if _MP_RELATED_HEADING.search(h.get_text(" ", strip=True)):
                return "related/recommended heading"
    return ""


def _mp_find_root(soup, anchors, hints):
    h1s = [h for h in soup.find_all("h1") if h.get_text(strip=True) and not _mp_in_chrome(h)]
    if not h1s:
        return None
    best = max(h1s, key=lambda h: max([_mp_overlap(h.get_text(" ", strip=True), t) for t in hints] or [0]))
    for anc in best.parents:
        if anc.name in ("body", "html", "[document]"):
            break
        keys = set()
        for im in anc.find_all(["img", "source"]):
            for u in _mp_urls_of(im):
                keys.add(_mp_img_key(u))
        if anchors & keys:
            return anc
    for anc in best.parents:
        if anc.name in ("body", "html", "[document]"):
            break
        if anc.find(class_=re.compile(r"gallery|slider|swiper|zoom|carousel|product[-_ ]?image|thumb", re.I)):
            return anc
    return None


def _mp_jsonld_images(soup, page_url, hints):
    import json as _json
    from urllib.parse import urlparse as _up
    skip = {"isrelatedto", "issimilarto", "isaccessoryorsparepartfor", "isconsumablefor", "relateditem",
            "relateditems", "itemlistelement", "offers", "review", "reviews"}
    cands = []

    def visit(o, depth):
        if isinstance(o, list):
            for v in o:
                visit(v, depth)
        elif isinstance(o, dict):
            typ = o.get("@type", "")
            kinds = [str(x).lower().rsplit("/", 1)[-1] for x in (typ if isinstance(typ, list) else [typ])]
            if "product" in kinds or "productgroup" in kinds:
                cands.append((depth, o))
            for k, v in o.items():
                kl = str(k).lower()
                if kl == "image" or kl in skip or not isinstance(v, (dict, list)):
                    continue
                visit(v, depth if kl == "@graph" else depth + 1)

    for script in soup.select('script[type*="ld+json"]'):
        try:
            visit(_json.loads(script.string or script.get_text()), 0)
        except Exception:
            pass
    if not cands:
        return []
    here = _mp_slug(_up(page_url).path)
    hint_text = " ".join(hints)

    def rank(item):
        depth, o = item
        url_match = 1 if here and _mp_slug(_up(str(o.get("url", ""))).path) == here else 0
        return (url_match, _mp_overlap(o.get("name", ""), hint_text), -depth)

    best = max(cands, key=rank)
    top = rank(best)
    if len(cands) > 1 and top[0] == 0 and top[1] < 0.5:
        return []
    imgs = best[1].get("image", [])
    out = []
    for img in (imgs if isinstance(imgs, list) else [imgs]):
        if isinstance(img, dict):
            img = img.get("url") or img.get("contentUrl") or ""
        if isinstance(img, str) and img.strip():
            out.append(img.strip())
    return out


# PRIMARY_IMAGE_GUARD_V1: the image picked as "main" by the first page read is trusted only if it really sits
# in the product's own area (not in a related-product card, menu or footer).
def _mp_primary_trusted(soup, page_url, primary):
    from urllib.parse import urljoin as _uj
    key = _mp_img_key(primary)
    if not key:
        return False
    for tag in soup.find_all(["img", "source"]):
        for raw in _mp_urls_of(tag):
            if _mp_img_key(_uj(page_url, raw)) == key and not _mp_excluded(tag, None, page_url):
                return True
    return False


def _mp_scan(soup, page_url, consider, mode="dom", primary=""):
    hints = []
    for m in soup.select('meta[property="og:title"],meta[name="twitter:title"]'):
        if m.get("content"):
            hints.append(m["content"])
    if soup.title and soup.title.get_text(strip=True):
        hints.append(soup.title.get_text(" ", strip=True))
    ld = _mp_jsonld_images(soup, page_url, hints)
    og = [m.get("content", "") for m in soup.select(
        'meta[property="og:image"],meta[property="og:image:url"],meta[name="twitter:image"],meta[name="twitter:image:src"]')
        if m.get("content")]
    for u in ld:
        consider(u, context="product json-ld", source="jsonld", why="JSON-LD main product image")
    for u in og:
        consider(u, context="og:image", source="og", why="og:image")
    trusted_primary = primary if (primary and _mp_primary_trusted(soup, page_url, primary)) else ""
    if trusted_primary:
        consider(trusted_primary, context="main product image", source="primary",
                 why="main image from the first page read (inside product block)")
    anchors = {_mp_img_key(u) for u in list(ld) + og + ([trusted_primary] if trusted_primary else [])}
    anchors.discard("")
    root = _mp_find_root(soup, anchors, hints)

    def dom_pass(root_):
        count = 0
        for tag in soup.find_all(["img", "source"]):
            urls = _mp_urls_of(tag)
            if not urls:
                continue
            if root_ is not None and not any(p is root_ for p in tag.parents):
                continue
            if _mp_excluded(tag, root_, page_url):
                continue
            chain = [tag] + list(tag.parents)[:3]
            ctx = " ".join(_mp_attr_text(p) for p in chain)
            if root_ is not None:
                ctx += " product-main-block"
            for u in urls:
                consider(u, str(tag.get("alt", "")), ctx, tag.get("width"), tag.get("height"), mode,
                         why="inside product block" if root_ is not None else "page (no product block found)")
                count += 1
        return count

    if dom_pass(root) == 0 and root is not None:
        dom_pass(None)
    if root is not None:
        for el in root.find_all(style=re.compile(r"background", re.I)):
            if _mp_excluded(el, root, page_url):
                continue
            for m in re.finditer(r"url\(\s*[\"']?([^\"')]+)", str(el.get("style", ""))):
                consider(m.group(1), str(el.get("aria-label", "")), "product-main-block", 0, 0, mode,
                         why="background image in product block")
    return root


# MULTI_PRODUCT_IMAGE_FETCH_V1 (rewritten by ONLY_MAIN_PRODUCT_IMAGES_V1)
def _collect_product_image_urls(product_url, primary_image=""):
    from urllib.parse import urljoin as _urljoin, urlparse as _urlparse
    from bs4 import BeautifulSoup as _BeautifulSoup

    found = {}
    seq = 0

    def consider(raw, alt="", context="", width=0, height=0, source="dom", why=""):
        nonlocal seq
        if not isinstance(raw, str):
            return
        raw = raw.strip().strip('"\'')
        if not raw or raw.startswith(("data:", "blob:", "javascript:", "about:")):
            return
        if raw.startswith("//"):
            raw = "https:" + raw
        else:
            raw = _urljoin(product_url, raw)
        try:
            u = _urlparse(raw)
        except Exception:
            return
        if u.scheme not in ("http", "https") or not u.hostname:
            return
        host = u.hostname.lower().rstrip(".")
        path = (u.path or "").lower()
        full = (host + path + "?" + u.query).lower()
        bad_bits = ("google-analytics", "doubleclick", "facebook.com/tr", "/pixel", "tracking-pixel", "beacon", "/track/", "1x1.gif", "spacer.gif", "gtm.js", "analytics")
        if any(bit in full for bit in bad_bits) or "ev=pageview" in full:
            return
        if path.endswith((".svg", ".gif")) and any(bit in full for bit in ("logo", "icon", "sprite", "pixel", "spinner", "loader")):
            return
        if path.endswith((".html", ".htm", ".php", ".json", ".xml", ".js", ".css", ".woff", ".woff2", ".ttf")):
            return
        ctx = (str(context or "") + " " + str(alt or "")).lower()
        neg = ("logo", "avatar", "icon", "sprite", "payment", "social", "facebook", "pixel", "tracking", "wishlist", "cart-icon", "user-image", "rating-star")
        if any(bit in ctx or bit in full for bit in neg):
            return
        try:
            w, h = int(float(width or 0)), int(float(height or 0))
        except Exception:
            w, h = 0, 0
        if (w and w < 45) or (h and h < 45):
            return
        score = 0
        if source == "primary": score += 45
        if source == "jsonld": score += 100
        if source == "og": score += 25
        if source == "browser": score += 35
        if any(bit in ctx for bit in ("product", "gallery", "detail", "zoom", "slide", "swiper", "carousel", "woocommerce", "main-image", "product-image")):
            score += 35
        if str(alt).strip(): score += 5
        if w >= 500 or h >= 500: score += 24
        elif w >= 250 or h >= 250: score += 15
        elif w >= 100 or h >= 100: score += 7
        if w and h and max(w, h) / max(1, min(w, h)) > 3.8:
            score -= 12
        seq += 1
        old = found.get(raw)
        if old is None or score > old["score"]:
            found[raw] = {"url": raw, "score": score, "order": seq, "why": why or source}

    def scan(html, mode):
        soup = _BeautifulSoup(str(html or "")[:8_000_000], "html.parser")
        _mp_scan(soup, product_url, consider, mode, primary=primary_image)

    # 1) Static HTML.
    try:
        response = _safe_get(product_url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/125 Safari/537.36", "Accept": "text/html,application/xhtml+xml"}, timeout=(6, 18))
        response.raise_for_status()
        scan(response.text, "dom")
    except Exception:
        pass

    # 2) Rendered page (JavaScript + lazy-loaded pictures); the same scoping logic is applied to the rendered HTML.
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1365, "height": 900}, device_scale_factor=1)
            page.route("**/*", _playwright_guard)
            page.goto(product_url, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(900)
            for _ in range(5):
                page.evaluate("window.scrollBy(0, Math.max(450, Math.floor(window.innerHeight*0.8)))")
                page.wait_for_timeout(250)
            page.evaluate("window.scrollTo(0,0)")
            rendered = page.content()
            browser.close()
        scan(rendered, "browser")
    except Exception:
        pass

    if not found and primary_image:
        consider(primary_image, context="main product image", source="primary",
                 why="fallback: main image from the first page read")
    items = sorted(found.values(), key=lambda x: (-x["score"], x["order"]))
    result, seen, chosen = [], set(), []
    for item in items:
        value = item["url"]
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
        chosen.append(item)
    _collect_product_image_urls.last_debug = [{"url": c["url"], "score": c["score"], "why": c["why"]} for c in chosen]
    return result

# Wrap the existing, proven single-image product fetcher instead of replacing its extraction logic.
_fetch_product_before_gallery = fetch_product
def fetch_product(url):
    product = _fetch_product_before_gallery(url)
    try:
        gallery = _collect_product_image_urls(url, product.get("image", ""))
        if gallery:
            product["images"] = gallery
            # Prefer the gallery's strongest candidate as the main preview image too.
            product["image"] = gallery[0]
        else:
            product["images"] = [product["image"]] if product.get("image") else []
    except Exception as e:
        product["images"] = [product["image"]] if product.get("image") else []
        note = str(product.get("fetch_note", "")).strip()
        product["fetch_note"] = (note + ("; " if note else "") + "Gallery: " + str(e)[:120])[:350]
    return product

# ENV_LOADER_V2: later lines win, an empty value never beats a real one, a real shell value beats .env
def _load_app_env():
    _load_admin_api_keys()
    _load_admin_settings()
    env_path = BASE / ".env"
    if not env_path.is_file():
        return
    try:
        values = {}
        for raw in env_path.read_text(encoding="utf-8-sig").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and (value or key not in values):
                values[key] = value
        for key, value in values.items():
            if key in _ADMIN_REMOVED_ENV_KEYS:
                continue
            current = os.environ.get(key)
            if current is None or (not current.strip() and value):
                os.environ[key] = value
    except Exception as exc:
        print(f"WARNING: .env পড়া যায়নি: {exc}")



# API_USAGE_TRACKING_V1: persistent aggregate counters; never store keys or prompt text.
_API_USAGE_FILE = BASE / ".api_usage.json"
_API_USAGE_LOCK = threading.Lock()

def _record_api_usage(provider, kind, characters, ok, elapsed=0.0, error=""):
    try:
        with _API_USAGE_LOCK:
            data = {}
            try:
                data = json.loads(_API_USAGE_FILE.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                pass
            if not isinstance(data, dict):
                data = {}
            providers = data.setdefault("providers", {})
            events = data.setdefault("events", [])
            key = f"{kind}:{provider}"
            item = providers.setdefault(key, {"provider": str(provider), "kind": str(kind), "calls": 0,
                                              "success": 0, "failed": 0, "characters": 0,
                                              "seconds": 0.0, "last_time": "", "last_error": ""})
            item["calls"] = int(item.get("calls", 0)) + 1
            item["success"] = int(item.get("success", 0)) + (1 if ok else 0)
            item["failed"] = int(item.get("failed", 0)) + (0 if ok else 1)
            item["characters"] = int(item.get("characters", 0)) + max(0, int(characters or 0))
            item["seconds"] = round(float(item.get("seconds", 0)) + max(0.0, float(elapsed or 0)), 3)
            item["last_time"] = time.strftime("%Y-%m-%d %H:%M:%S")
            safe_error = str(error or "")
            secret_names = ["GEMINI_API_KEY", "GEMINI_TTS_API_KEY", "GEMINI_TTS_API_KEY_2",
                            "GEMINI_TTS_API_KEY_3", "GEMINI_TTS_API_KEY_4", "GEMINI_TTS_API_KEY_5",
                            "GEMINI_TTS_API_KEY_6", "GEMINI_TTS_API_KEY_7", "GEMINI_TTS_API_KEY_8",
                            "CLOUDFLARE_API_TOKEN"]
            for secret_name in secret_names:
                secret_value = os.environ.get(secret_name, "").strip()
                if secret_value:
                    safe_error = safe_error.replace(secret_value, "[REDACTED]")
            item["last_error"] = (safe_error[:250] if not ok else "")
            # Local observed character/request counters. This is not provider-reported billing usage.
            events.append({
                "ts": time.time(), "provider": str(provider), "kind": str(kind),
                "characters": max(0, int(characters or 0)), "ok": bool(ok),
                "elapsed": round(max(0.0, float(elapsed or 0)), 3),
            })
            # Keep a bounded window of recent observations, sufficient for monthly dashboard windows.
            if len(events) > 30000:
                del events[:-30000]
            data["updated_at"] = item["last_time"]
            tmp = _API_USAGE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(tmp, 0o600)
            tmp.replace(_API_USAGE_FILE)
    except Exception as exc:
        print("WARNING: usage metrics could not be saved:", str(exc)[:160])

def _api_usage_summary():
    try:
        data = json.loads(_API_USAGE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        data = {}
    providers = data.get("providers", {}) if isinstance(data, dict) else {}
    rows = []
    total_calls = total_success = total_failed = total_chars = 0
    voice_chars = 0
    for key, item in providers.items() if isinstance(providers, dict) else []:
        if not isinstance(item, dict):
            continue
        row = dict(item)
        row["key"] = str(key)
        rows.append(row)
        calls = int(row.get("calls", 0) or 0)
        total_calls += calls
        total_success += int(row.get("success", 0) or 0)
        total_failed += int(row.get("failed", 0) or 0)
        chars = int(row.get("characters", 0) or 0)
        total_chars += chars
        if row.get("kind") == "voice": voice_chars += chars
    rows.sort(key=lambda r: (r.get("kind", ""), r.get("provider", "")))
    models = _load_admin_settings().get("models", {})
    try: voice_rate = max(0.0, float(models.get("VOICE_COST_PER_1K_CHARS_USD", "0") or 0))
    except (TypeError, ValueError): voice_rate = 0.0
    estimated = voice_chars / 1000 * voice_rate
    return {"rows": rows, "calls": total_calls, "success": total_success, "failed": total_failed,
            "characters": total_chars, "voice_chars": voice_chars,
            "voice_rate": voice_rate,
            "estimated_cost": round(estimated, 4) if voice_rate else None,
            "updated_at": data.get("updated_at", "—") if isinstance(data, dict) else "—"}


# API_QUOTA_MONITOR_V3
# Provider-derived status + threshold alerts + admin-only live polling.
# API_QUOTA_TRACKING_V1
# User-configured app guard limits + provider-reported quota/cooldown snapshots.
# Provider limits vary by account/project/model. Zero means no local cap configured.
_API_QUOTA_FILE = BASE / ".api_quotas.json"
_API_QUOTA_LOCK = threading.RLock()
_API_QUOTA_PROVIDERS = [
    {"id": "voice:gemini", "kind": "voice", "provider": "gemini", "label": "Gemini — অ্যাকাউন্ট 1", "description": "Gemini অ্যাকাউন্ট ১"},
    {"id": "voice:gemini2", "kind": "voice", "provider": "gemini2", "label": "Gemini — অ্যাকাউন্ট 2", "description": "দ্বিতীয় Gemini TTS অ্যাকাউন্ট"},
    {"id": "voice:gemini3", "kind": "voice", "provider": "gemini3", "label": "Gemini — অ্যাকাউন্ট 3", "description": "Gemini TTS অ্যাকাউন্ট ৩"},
    {"id": "voice:gemini4", "kind": "voice", "provider": "gemini4", "label": "Gemini — অ্যাকাউন্ট 4", "description": "Gemini TTS অ্যাকাউন্ট ৪"},
    {"id": "voice:gemini5", "kind": "voice", "provider": "gemini5", "label": "Gemini — অ্যাকাউন্ট 5", "description": "Gemini TTS অ্যাকাউন্ট ৫"},
    {"id": "voice:gemini6", "kind": "voice", "provider": "gemini6", "label": "Gemini — অ্যাকাউন্ট 6", "description": "Gemini TTS অ্যাকাউন্ট ৬"},
    {"id": "voice:gemini7", "kind": "voice", "provider": "gemini7", "label": "Gemini — অ্যাকাউন্ট 7", "description": "Gemini TTS অ্যাকাউন্ট ৭"},
    {"id": "voice:gemini8", "kind": "voice", "provider": "gemini8", "label": "Gemini — অ্যাকাউন্ট 8", "description": "Gemini TTS অ্যাকাউন্ট ৮"},
    {"id": "voice:edge", "kind": "voice", "provider": "edge", "label": "Edge — ফ্রি ভয়েস", "description": "ফ্রি ভয়েস — কোনো key লাগে না"},
]

def _api_quota_load():
    try:
        data = json.loads(_API_QUOTA_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        data = {}
    if not isinstance(data, dict): data = {}
    for key in ("limits", "cooldowns", "rate_windows", "snapshots"):
        if not isinstance(data.get(key), dict): data[key] = {}
    return data

def _api_quota_save(data):
    with _API_QUOTA_LOCK:
        tmp = _API_QUOTA_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(_API_QUOTA_FILE)

def _api_quota_parse_duration(value):
    import email.utils as _email_utils
    text = str(value or "").strip().lower()
    if not text: return None
    try:
        number = float(text)
        if number >= 0: return number
    except (TypeError, ValueError):
        pass
    match = re.fullmatch(r"(?:(\d+(?:\.\d+)?)h)?\s*(?:(\d+(?:\.\d+)?)m)?\s*(?:(\d+(?:\.\d+)?)s)?", text)
    if match and any(part is not None for part in match.groups()):
        h, m, s = (float(x or 0) for x in match.groups())
        return h * 3600 + m * 60 + s
    try:
        dt = _email_utils.parsedate_to_datetime(str(value))
        return max(0.0, dt.timestamp() - time.time())
    except Exception:
        return None

def _api_quota_next_local_day(now=None):
    import datetime as _dt
    dt = _dt.datetime.fromtimestamp(now or time.time())
    return dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() + 86400

def _api_quota_next_local_month(now=None):
    import datetime as _dt
    dt = _dt.datetime.fromtimestamp(now or time.time())
    if dt.month == 12: nxt = dt.replace(year=dt.year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    else: nxt = dt.replace(month=dt.month + 1, day=1, hour=0, minute=0, second=0, microsecond=0)
    return nxt.timestamp()

def _api_quota_next_utc_reset(period, now=None):
    import datetime as _dt
    from datetime import timezone as _timezone
    dt = _dt.datetime.fromtimestamp(now or time.time(), _timezone.utc)
    period = str(period or "").lower()
    if period == "daily":
        nxt = (dt + _dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    elif period == "weekly":
        nxt = (dt + _dt.timedelta(days=7-dt.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        if nxt <= dt: nxt += _dt.timedelta(days=7)
    elif period == "monthly":
        if dt.month == 12: nxt = dt.replace(year=dt.year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        else: nxt = dt.replace(month=dt.month + 1, day=1, hour=0, minute=0, second=0, microsecond=0)
    else: return None
    return nxt.timestamp()

def _api_quota_next_pacific_midnight(now=None):
    import datetime as _dt
    from zoneinfo import ZoneInfo
    dt = _dt.datetime.fromtimestamp(now or time.time(), ZoneInfo("America/Los_Angeles"))
    nxt = (dt + _dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return nxt.timestamp()

def _api_quota_events():
    try: data = json.loads(_API_USAGE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError): data = {}
    events = data.get("events", []) if isinstance(data, dict) else []
    return [x for x in events if isinstance(x, dict) and isinstance(x.get("ts"), (int, float))] if isinstance(events, list) else []

def _api_quota_window_counts(row_id, events=None, now=None):
    import datetime as _dt
    now = float(now or time.time())
    dt = _dt.datetime.fromtimestamp(now)
    day_start = dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    month_start = dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
    events = _api_quota_events() if events is None else events
    result = {"daily_chars": 0, "monthly_chars": 0, "daily_requests": 0, "monthly_requests": 0,
              "daily_failed": 0, "monthly_failed": 0, "history_start": None}
    kind, provider = row_id.split(":", 1)
    for event in events:
        if event.get("kind") != kind or event.get("provider") != provider: continue
        ts = float(event.get("ts", 0))
        if result["history_start"] is None or ts < result["history_start"]: result["history_start"] = ts
        chars = max(0, int(event.get("characters", 0) or 0))
        ok = bool(event.get("ok"))
        if ts >= day_start:
            result["daily_chars"] += chars
            result["daily_requests"] += 1
            if not ok: result["daily_failed"] += 1
        if ts >= month_start:
            result["monthly_chars"] += chars
            result["monthly_requests"] += 1
            if not ok: result["monthly_failed"] += 1
    return result

def _api_quota_clean_error(text):
    text = str(text or "")
    for name in ("GEMINI_API_KEY", "GEMINI_TTS_API_KEY", "GEMINI_TTS_API_KEY_2", "GEMINI_TTS_API_KEY_3", "GEMINI_TTS_API_KEY_4", "GEMINI_TTS_API_KEY_5", "GEMINI_TTS_API_KEY_6", "GEMINI_TTS_API_KEY_7", "GEMINI_TTS_API_KEY_8", "CLOUDFLARE_API_TOKEN"):
        secret = os.environ.get(name, "").strip()
        if secret: text = text.replace(secret, "[REDACTED]")
    text = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+", r"\1[REDACTED]", text)
    text = re.sub(r"(?i)([?&](?:key|api_key|token)=)[^&\s]+", r"\1[REDACTED]", text)
    return text[:250]

class _APIQuotaBlocked(RuntimeError):
    pass

def _api_quota_guard(provider, kind, characters):
    row_id = f"{kind}:{provider}"
    now = time.time()
    state = _api_quota_load()
    cooldown = state.get("cooldowns", {}).get(row_id, {})
    until = float(cooldown.get("until", 0) or 0) if isinstance(cooldown, dict) else 0
    if until > now:
        raise _APIQuotaBlocked(f"{provider} {kind} API cooldown active; retry in {int(until-now)} seconds. {_api_quota_clean_error(cooldown.get('reason', 'Rate limit response'))}")
    counts = _api_quota_window_counts(row_id, now=now)
    limits = state.get("limits", {}).get(row_id, {})
    if not isinstance(limits, dict): return
    tests = [
        ("daily_characters", "daily_chars", int(characters or 0), "daily character"),
        ("monthly_characters", "monthly_chars", int(characters or 0), "monthly character"),
        ("daily_requests", "daily_requests", 1, "daily request"),
        ("monthly_requests", "monthly_requests", 1, "monthly request"),
    ]
    for field, count_key, amount, label in tests:
        limit = int(limits.get(field, 0) or 0)
        if limit > 0 and counts[count_key] + amount > limit:
            next_reset = _api_quota_next_local_month(now) if field.startswith("monthly") else _api_quota_next_local_day(now)
            raise _APIQuotaBlocked(f"{provider} {kind} local {label} cap reached ({counts[count_key]}/{limit}). Reset in {int(max(0, next_reset-now))} seconds. This is the app-configured cap, not the provider's official quota.")

def _api_quota_extract_metrics(headers, now=None):
    """Normalize documented rate-limit headers; values remain provider-reported observations."""
    now = float(now or time.time())
    metrics = []
    descriptors = [
        ("requests_per_day", "x-ratelimit-limit-requests", "x-ratelimit-remaining-requests", "x-ratelimit-reset-requests", "Requests/day"),
        ("tokens_per_minute", "x-ratelimit-limit-tokens", "x-ratelimit-remaining-tokens", "x-ratelimit-reset-tokens", "Tokens/minute"),
        ("generic_window", "x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset", "Provider-reported window"),
        ("generic_window_alt", "ratelimit-limit", "ratelimit-remaining", "ratelimit-reset", "Provider-reported window"),
    ]
    for metric_id, limit_name, remaining_name, reset_name, label in descriptors:
        raw_limit = headers.get(limit_name)
        raw_remaining = headers.get(remaining_name)
        raw_reset = headers.get(reset_name)
        try:
            limit = float(raw_limit) if raw_limit not in (None, "") else None
        except (TypeError, ValueError):
            limit = None
        try:
            remaining = float(raw_remaining) if raw_remaining not in (None, "") else None
        except (TypeError, ValueError):
            remaining = None
        reset_seconds = _api_quota_parse_duration(raw_reset)
        if limit is None and remaining is None and reset_seconds is None:
            continue
        item = {"id": metric_id, "label": label, "limit": limit, "remaining": remaining,
                "raw_limit": str(raw_limit) if raw_limit is not None else None,
                "raw_remaining": str(raw_remaining) if raw_remaining is not None else None,
                "raw_reset": str(raw_reset) if raw_reset is not None else None}
        if limit is not None and remaining is not None and limit > 0:
            item["used"] = max(0.0, limit - remaining)
            item["used_percent"] = round(min(100.0, max(0.0, ((limit - remaining) / limit) * 100.0)), 1)
        if reset_seconds is not None and reset_seconds >= 0:
            item["reset_at"] = int(now + reset_seconds)
        metrics.append(item)
    return metrics


def _api_quota_handle_response_unlocked(provider, kind, response):
    row_id = f"{kind}:{provider}"
    now = time.time()
    headers = {str(k).lower(): str(v) for k, v in getattr(response, "headers", {}).items()}
    field_names = (
        "x-ratelimit-limit-requests", "x-ratelimit-remaining-requests", "x-ratelimit-reset-requests",
        "x-ratelimit-limit-tokens", "x-ratelimit-remaining-tokens", "x-ratelimit-reset-tokens",
        "x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset",
        "retry-after", "ratelimit-limit", "ratelimit-remaining", "ratelimit-reset",
    )
    observed = {name: headers[name] for name in field_names if name in headers}
    state = _api_quota_load()
    state.setdefault("rate_windows", {})
    state.setdefault("cooldowns", {})
    state.setdefault("snapshots", {})
    status_code = int(getattr(response, "status_code", 0) or 0)
    provider_metrics = _api_quota_extract_metrics(headers, now)
    if observed:
        state["rate_windows"][row_id] = {
            "observed_at": now,
            "status": status_code,
            "headers": observed,
        }
    # Groq and other OpenAI-compatible APIs commonly expose their effective per-model limits
    # on ordinary completions. These are the last response's window values, not a daily billing ledger.
    if provider_metrics:
        state["snapshots"][row_id] = {
            "source": f"{provider.title()} API response rate-limit headers",
            "fetched_at": now,
            "fetched_at_label": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "status": "ok" if 200 <= status_code < 300 else ("rate_limited" if status_code == 429 else "error"),
            "metrics": provider_metrics,
            "note": "Values observed on the last normal API response; limits may be model/org specific.",
        }

    if status_code == 429:
        seconds = _api_quota_parse_duration(headers.get("retry-after"))
        source = "Retry-After response header" if seconds is not None else "rate-limit reset header"
        reset_at = None
        if seconds is None:
            candidates = []
            for name in ("x-ratelimit-reset-requests", "x-ratelimit-reset-tokens", "x-ratelimit-reset", "ratelimit-reset"):
                val = _api_quota_parse_duration(headers.get(name))
                if val is not None and val > 0:
                    candidates.append(val)
            seconds = min(candidates) if candidates else None
        body = str(getattr(response, "text", "") or "")[:2000].lower()
        reset_is_estimated = seconds is None
        quota_exhausted = any(term in body for term in (
            "quota_exceeded", "quota exceeded", "daily quota", "per_day", "perday",
            "requests per day", "insufficient_quota", "insufficient quota", "credits exhausted",
            "credit limit reached", "character limit reached", "subscription limit", "spending limit",
            "spend limit", "key limit exceeded", "daily limit", "monthly limit", "usage limit exceeded",
        ))
        limit_state = "quota_exhausted" if quota_exhausted else "rate_limited"

        # Provider-specific reset information, where documented, is used instead of inventing a daily count.
        if seconds is None and (provider == "gemini" or re.fullmatch(r"gemini[2-8]", str(provider))) and any(x in body for x in ("perday", "per_day", "requests per day", "per day", "daily quota")):
            reset_at = _api_quota_next_pacific_midnight(now)
            reset_is_estimated = False
            source = "Gemini daily quota reset; midnight Pacific (documented daily reset window)"

        if reset_at is None:
            if seconds is None:
                seconds = 60.0
                source = "estimated 60-second retry; provider supplied no reset time"
            reset_at = now + max(1.0, seconds)
        state["cooldowns"][row_id] = {
            "until": reset_at,
            "observed_at": now,
            "status": 429,
            "quota_state": limit_state,
            "reset_is_estimated": bool(reset_is_estimated),
            "source": source,
            "reason": _api_quota_clean_error(getattr(response, "text", "")[:250]) or "HTTP 429 rate limit",
        }
        previous = state["snapshots"].get(row_id, {})
        metrics = previous.get("metrics", []) if isinstance(previous, dict) else []
        state["snapshots"][row_id] = {
            "source": previous.get("source", f"{provider.title()} API 429 response") if isinstance(previous, dict) else f"{provider.title()} API 429 response",
            "fetched_at": now,
            "fetched_at_label": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "status": limit_state,
            "quota_state": limit_state,
            "note": "Daily/account quota exhaustion detected from provider error text." if quota_exhausted else "The provider returned HTTP 429; this may be a short-window rate limit, not necessarily a daily quota exhaustion.",
            "error": _api_quota_clean_error(getattr(response, "text", "")[:250]) or "HTTP 429 rate limit",
            "reset_at": int(reset_at) if not reset_is_estimated else None,
            "retry_until": int(reset_at),
            "reset_is_estimated": bool(reset_is_estimated),
            "reset_source": source,
            "metrics": metrics,
        }
    elif 200 <= status_code < 300:
        state["cooldowns"].pop(row_id, None)
        existing = state["snapshots"].get(row_id, {})
        # Only clear a historical 429 banner after the provider proves a request is working again.
        if isinstance(existing, dict) and existing.get("status") in ("rate_limited", "quota_exhausted"):
            if provider_metrics:
                pass  # The new response snapshot above already holds current values.
            else:
                state["snapshots"][row_id] = {
                    "source": f"{provider.title()} API response",
                    "fetched_at": now,
                    "fetched_at_label": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                    "status": "reachable",
                    "note": "A later API request succeeded; the previous 429 warning was cleared. This is not an account quota ledger.",
                }
    _api_quota_save(state)

def _api_quota_handle_response(provider, kind, response):
    with _API_QUOTA_LOCK:
        return _api_quota_handle_response_unlocked(provider, kind, response)

def _api_quota_dashboard_rows(now=None):
    now = float(now or time.time())
    state = _api_quota_load()
    events = _api_quota_events()
    try:
        alert_threshold = int(state.get("alert_threshold_percent", 80))
    except (TypeError, ValueError):
        alert_threshold = 80
    if alert_threshold < 50 or alert_threshold > 99:
        alert_threshold = 80
    rows = []
    for provider in _API_QUOTA_PROVIDERS:
        row_id = provider["id"]
        limit = state.get("limits", {}).get(row_id, {})
        if not isinstance(limit, dict): limit = {}
        counts = _api_quota_window_counts(row_id, events=events, now=now)
        cd = state.get("cooldowns", {}).get(row_id, {})
        if not isinstance(cd, dict): cd = {}
        until = float(cd.get("until", 0) or 0)
        active_until = int(until) if until > now else None
        live = state.get("snapshots", {}).get(row_id, {})
        if not isinstance(live, dict): live = {}
        rate = state.get("rate_windows", {}).get(row_id, {})
        if not isinstance(rate, dict): rate = {}
        headers = rate.get("headers", {}) if isinstance(rate.get("headers", {}), dict) else {}
        daily_char_limit = int(limit.get("daily_characters", 0) or 0)
        monthly_char_limit = int(limit.get("monthly_characters", 0) or 0)
        daily_request_limit = int(limit.get("daily_requests", 0) or 0)
        monthly_request_limit = int(limit.get("monthly_requests", 0) or 0)
        daily_char_remaining = max(0, daily_char_limit-counts["daily_chars"]) if daily_char_limit else None
        monthly_char_remaining = max(0, monthly_char_limit-counts["monthly_chars"]) if monthly_char_limit else None
        daily_request_remaining = max(0, daily_request_limit-counts["daily_requests"]) if daily_request_limit else None
        monthly_request_remaining = max(0, monthly_request_limit-counts["monthly_requests"]) if monthly_request_limit else None

        # Status priority: provider-declared quota exhaustion > active 429 > local cap > near-limit alert.
        alert_level, provider_status, alert_message = "none", "unknown", "Provider has not reported an exact quota yet."
        provider_reset_at = live.get("reset_at")
        reset_source = live.get("reset_source") or ""
        if active_until:
            if cd.get("reset_is_estimated"):
                provider_reset_at = None
                reset_source = "Provider reset not provided; internal retry cooldown is estimated"
            else:
                provider_reset_at = active_until
                reset_source = str(cd.get("source", "provider retry window"))
            if cd.get("quota_state") == "quota_exhausted" or live.get("status") == "quota_exhausted":
                alert_level, provider_status, alert_message = "critical", "quota_exhausted", "Provider quota/credit limit reported as exhausted."
            else:
                alert_level, provider_status, alert_message = "warning", "rate_limited", "Provider returned HTTP 429; this may be a short-window rate limit, not the daily quota."
        elif live.get("status") == "quota_exhausted" and (not provider_reset_at or float(provider_reset_at or 0) > now):
            alert_level, provider_status, alert_message = "critical", "quota_exhausted", "Provider reported a quota/credit limit error; reset time is not known." if not provider_reset_at else "Provider reported a quota/credit limit error."
        elif live.get("status") == "rate_limited" and cd.get("reset_is_estimated") and until <= now:
            provider_status = "retry_window_expired"
            alert_message = "Estimated retry cooldown elapsed; provider quota/reset is still unknown until a new API response."
        elif live.get("status") == "rate_limited" and (not provider_reset_at or float(provider_reset_at or 0) > now):
            alert_level, provider_status, alert_message = "warning", "rate_limited", "Provider last returned HTTP 429; reset information may be temporary or estimated."
        elif live.get("status") in ("quota_exhausted", "rate_limited") and provider_reset_at and float(provider_reset_at or 0) <= now:
            provider_status = "retry_window_expired"
            alert_message = "The last provider retry/reset window has passed; current quota can only be confirmed by a fresh API response."
        elif live.get("status") == "ok":
            provider_status = "ok"
            alert_message = "Latest provider-reported snapshot/response headers are available."
        elif live.get("status") == "reachable":
            provider_status = "reachable"
            alert_message = live.get("note", "Latest API call succeeded; exact remaining quota is not known.")
        elif live.get("status") == "error":
            provider_status = "error"
            alert_level, alert_message = "warning", "Quota endpoint/last API check returned an error."
        elif live.get("status") == "local":
            provider_status = "local"
            alert_message = live.get("note", "Local provider; no official API quota.")
        elif live.get("status") == "not_configured":
            provider_status = "not_configured"
            alert_message = live.get("note", "API key/credentials are not configured.")
        elif live.get("status") == "manual":
            provider_status = "manual"
            alert_message = live.get("note", "Exact provider quota is not exposed by this API endpoint.")

        # Provider-reported live quota ratios.
        ratios = []
        try:
            used_chars = live.get("used_chars", live.get("character_count"))
            limit_chars = live.get("limit_chars", live.get("character_limit"))
            if used_chars is not None and limit_chars is not None and float(limit_chars) > 0:
                ratios.append((float(used_chars) / float(limit_chars)) * 100.0)
                if float(used_chars) >= float(limit_chars) and provider_status not in ("quota_exhausted", "rate_limited"):
                    alert_level, provider_status, alert_message = "critical", "quota_exhausted", "Provider-reported character quota is exhausted."
                    if live.get("reset_at"): provider_reset_at = live.get("reset_at")
        except (TypeError, ValueError):
            pass
        for metric in live.get("metrics", []) if isinstance(live.get("metrics", []), list) else []:
            try:
                # Don't keep a stale zero-remaining warning after the provider's reported window reset.
                if metric.get("reset_at") and float(metric.get("reset_at")) <= now:
                    continue
                limit_value, remaining_value = metric.get("limit"), metric.get("remaining")
                if limit_value is not None and remaining_value is not None and float(limit_value) > 0:
                    ratio = (1.0 - max(0.0, float(remaining_value)) / float(limit_value)) * 100.0
                    ratios.append(ratio)
                    if float(remaining_value) <= 0 and provider_status not in ("quota_exhausted", "rate_limited"):
                        alert_level, provider_status, alert_message = "critical", "quota_exhausted", f"Provider-reported {metric.get('label', 'rate limit')} remaining is zero."
                    if metric.get("reset_at") and (not provider_reset_at or int(metric["reset_at"]) < int(provider_reset_at)):
                        provider_reset_at = metric["reset_at"]
            except (TypeError, ValueError):
                pass

        # Local app caps are explicitly distinguished from provider quota.
        local_ratios = []
        for count, cap in ((counts["daily_chars"], daily_char_limit), (counts["monthly_chars"], monthly_char_limit),
                           (counts["daily_requests"], daily_request_limit), (counts["monthly_requests"], monthly_request_limit)):
            if cap > 0:
                local_ratios.append((float(count) / cap) * 100.0)
        local_max = max(local_ratios) if local_ratios else None
        if local_max is not None and local_max >= 100:
            if alert_level != "critical" or provider_status not in ("quota_exhausted", "rate_limited"):
                alert_level, provider_status, alert_message = "critical", "app_cap_exhausted", "App-configured cap is exhausted; this is not proof that provider quota is exhausted."
        elif local_max is not None and local_max >= alert_threshold and alert_level == "none":
            alert_level, provider_status, alert_message = "warning", "app_cap_near_limit", f"App-configured usage has reached {local_max:.0f}% of its local cap."

        live_max = max(ratios) if ratios else None
        if live_max is not None and live_max >= 100 and provider_status not in ("quota_exhausted", "rate_limited", "app_cap_exhausted"):
            alert_level, provider_status, alert_message = "critical", "quota_exhausted", "Provider-reported usage reached its reported limit."
        elif live_max is not None and live_max >= alert_threshold and alert_level == "none":
            alert_level, provider_status, alert_message = "warning", "near_limit", f"Provider-reported usage reached {live_max:.0f}% of its reported limit."

        rows.append({
            **provider, **counts,
            "daily_char_limit": daily_char_limit,
            "monthly_char_limit": monthly_char_limit,
            "daily_request_limit": daily_request_limit,
            "monthly_request_limit": monthly_request_limit,
            "daily_char_remaining": daily_char_remaining,
            "monthly_char_remaining": monthly_char_remaining,
            "daily_request_remaining": daily_request_remaining,
            "monthly_request_remaining": monthly_request_remaining,
            "daily_reset_at": int(_api_quota_next_local_day(now)),
            "monthly_reset_at": int(_api_quota_next_local_month(now)),
            "cooldown_until": active_until,
            "cooldown_reason": str(cd.get("reason", ""))[:200],
            "cooldown_source": str(cd.get("source", ""))[:150],
            "rate_headers": headers,
            "rate_observed_at": rate.get("observed_at"),
            "snapshot": live,
            "provider_status": provider_status,
            "alert_level": alert_level,
            "alert_message": alert_message,
            "provider_reset_at": int(float(provider_reset_at)) if provider_reset_at else None,
            "provider_reset_source": str(reset_source or live.get("reset_source") or live.get("reset_kind") or "")[:180],
            "provider_used_percent": round(live_max, 1) if live_max is not None else None,
            "alert_threshold_percent": alert_threshold,
            "history_start": counts.get("history_start"),
        })
    return rows

def _api_quota_refresh_live_unlocked():
    _load_app_env()
    state = _api_quota_load()
    state.setdefault("snapshots", {})
    results = []
    now = time.time()


    # Other providers do not expose an account quota endpoint using these basic API keys.
    # Their actual limits are account/model-specific; capture response headers and user-configured local caps instead.
    provider_info = (
        ("voice:gemini", "Gemini TTS account 1", "GEMINI_TTS_API_KEY", "https://ai.google.dev/gemini-api/docs/rate-limits"),
        ("voice:gemini2", "Gemini TTS account 2", "GEMINI_TTS_API_KEY_2", "https://ai.google.dev/gemini-api/docs/rate-limits"),
        ("voice:gemini3", "Gemini TTS account 3", "GEMINI_TTS_API_KEY_3", "https://ai.google.dev/gemini-api/docs/rate-limits"),
        ("voice:gemini4", "Gemini TTS account 4", "GEMINI_TTS_API_KEY_4", "https://ai.google.dev/gemini-api/docs/rate-limits"),
        ("voice:gemini5", "Gemini TTS account 5", "GEMINI_TTS_API_KEY_5", "https://ai.google.dev/gemini-api/docs/rate-limits"),
        ("voice:gemini6", "Gemini TTS account 6", "GEMINI_TTS_API_KEY_6", "https://ai.google.dev/gemini-api/docs/rate-limits"),
        ("voice:gemini7", "Gemini TTS account 7", "GEMINI_TTS_API_KEY_7", "https://ai.google.dev/gemini-api/docs/rate-limits"),
        ("voice:gemini8", "Gemini TTS account 8", "GEMINI_TTS_API_KEY_8", "https://ai.google.dev/gemini-api/docs/rate-limits"),
    )
    for row_id, label, env_name, info_url in provider_info:
        existing = state["snapshots"].get(row_id, {})
        if not (os.getenv(env_name) or "").strip():
            state["snapshots"][row_id] = {"source": "Local configuration", "fetched_at": now,
                                         "fetched_at_label": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                                         "status": "not_configured", "note": f"{env_name} is not configured.", "url": info_url}
        elif not isinstance(existing, dict) or existing.get("status") not in ("ok", "rate_limited", "quota_exhausted"):
            state["snapshots"][row_id] = {"source": "Provider console/documentation", "fetched_at": now,
                                         "fetched_at_label": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                                         "status": "manual", "note": "Exact account/project/model quota is not available through this generic refresh endpoint. Last request rate headers or a 429 status will appear here when the provider returns them.",
                                         "url": info_url}
        results.append(f"{label}: {'key not configured' if not (os.getenv(env_name) or '').strip() else 'uses provider console/last response headers where no quota endpoint exists'}")
    state["snapshots"]["voice:edge"] = {"source": "Local Edge TTS", "fetched_at": now, "fetched_at_label": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)), "status": "local", "note": "Local Edge TTS; no account API quota endpoint."}
    _api_quota_save(state)
    return results


def _api_quota_refresh_live():
    with _API_QUOTA_LOCK:
        return _api_quota_refresh_live_unlocked()


def _strip_storefront_ui_text_v1(value):
    """Remove common store navigation/button labels from product copy and narration."""
    value = clean(str(value or ""))
    patterns = [
        r"\b(?:add\s+to\s+cart|shopping\s+cart|view\s+cart|go\s+to\s+cart)\b",
        r"\b(?:sign\s*up|sign\s*in|log\s*in|log\s*out|login|logout|signup|register)\b",
        r"\b(?:my\s+account|create\s+account|forgot\s+password|track\s+order)\b",
        r"\b(?:wishlist|wish\s*list|checkout|cart)\b",
        r"\bno\s+reviews?\s+yet\b",
        r"\b(?:in\s+stock|out\s+of\s+stock|available\s+in\s+stock)\b",
        r"\b(?:search\s+home|home\s+search|search\s+products?)\b",
        r"(?:কার্টে\s*যোগ\s*করুন|কার্টে\s*যোগ|লগইন|লগ\s*ইন|সাইন\s*আপ|সাইনআপ|উইশলিস্ট)",
    ]
    for pattern in patterns:
        value = re.sub(pattern, " ", value, flags=re.I)
    value = re.sub(r"[\t\r\n|•·]+", " ", value)
    value = re.sub(r"\s{2,}", " ", value)
    value = re.sub(r"\s+([,.;:!?।])", r"\1", value)
    value = re.sub(r"([,;|])\s*(?=[,;|])", "", value)
    return value.strip(" \t,;|:-")


def _validate_script_scenes(raw, require_all=False):
    """Validate the 5 manual scenes (HOOK/PRODUCT/DETAILS/PRICE/CTA).

    require_all=True: every scene must be non-empty (single-video API and
    plain POST rule — a blank scene used to be silently dropped, so 5 scene
    objects with one blank text rendered a 4-scene video).
    require_all=False (batch default): blank scenes are dropped, but at
    least one scene must remain.
    """
    data = json.loads(raw)
    if isinstance(data, dict):
        data = data.get("scenes", data.get("script", data))
    expected = ["HOOK", "PRODUCT", "DETAILS", "PRICE", "CTA"]
    if isinstance(data, dict):
        scenes = []
        for label in expected:
            value = data.get(label, data.get(label.lower(), ""))
            if isinstance(value, dict):
                value = value.get("text", value.get("caption", ""))
            scenes.append((label, clean(str(value or ""))))
    elif isinstance(data, list):
        found = {}
        for item in data:
            if isinstance(item, dict):
                label = str(item.get("label", item.get("scene", ""))).upper().strip()
                value = clean(str(item.get("text", item.get("caption", "")) or ""))
                if label and value:
                    found[label] = value
        scenes = [(label, found.get(label, "")) for label in expected]
    else:
        raise ValueError("স্ক্রিপ্ট JSON object/list নয়")
    result = []
    for label, value in scenes:
        value = _strip_storefront_ui_text_v1(value)
        # Blank scene: strict paths (API) reject it; batch drops it.
        if not value:
            if require_all:
                raise ValueError(
                    f"{label} scene ফাঁকা — ভিডিওর জন্য পাঁচটি scene-ই পূরণ করুন।"
                )
            continue
        # Never truncate narration text: doing so can leave the spoken sentence incomplete.
        if len(value) > 900:
            raise ValueError(f"{label} scene অস্বাভাবিক দীর্ঘ ({len(value)} অক্ষর); সম্পূর্ণ বাক্য রেখে ছোট স্ক্রিপ্ট আবার তৈরি করুন।")
        result.append((label, value))

    if not result:
        raise ValueError("HOOK, PRODUCT, DETAILS, PRICE, CTA—সবগুলো ঘরই ফাঁকা। অন্তত একটি ঘরে স্ক্রিপ্ট লিখুন।")
    if require_all and len(result) != 5:
        raise ValueError("ভিডিওর জন্য পাঁচটি scene-ই পূরণ করুন।")
    return result



# FREE_PRODUCT_RESEARCH_CONTEXT_V1: free search results are leads, not verified product facts.
def load_font(size, bold=False, lang="bn"):
    """Load a matching Bengali or Latin font; deliberately avoid italic font fallback."""
    from pathlib import Path
    from PIL import ImageFont, features
    import subprocess

    language = str(lang or "bn").lower()
    is_bengali = language in ("bn", "bangla", "bengali")
    key = (int(size), bool(bold), "bn" if is_bengali else "en")
    cache = getattr(load_font, "_mixed_font_cache", {})
    if key in cache:
        return cache[key]

    styles = ["Bold" if bold else "Regular"]
    specs = []
    if is_bengali:
        specs = [f"Noto Sans Bengali:style={styles[0]}", f"Lohit Bengali:style={styles[0]}"]
    else:
        specs = [f"Liberation Sans:style={styles[0]}", f"DejaVu Sans:style={'Bold' if bold else 'Book'}", f"Noto Sans:style={styles[0]}"]

    def style_ok(style):
        st = str(style or "").lower()
        if "italic" in st or "oblique" in st:
            return False
        if bold:
            return "bold" in st
        return "bold" not in st and "italic" not in st and "oblique" not in st

    font_path = None
    # BUNDLED_FONTS_V1: fonts shipped in assets/fonts/ (OFL-licensed Noto Sans
    # Bengali + Montserrat) are tried first, so captions render on any machine
    # — even a minimal AlmaLinux install with no system Bengali font and no
    # fontconfig. System fonts (fc-match / standard paths) remain as fallback.
    _bundled = Path(__file__).resolve().parent / "assets" / "fonts" / (
        "NotoSansBengali[wdth,wght].ttf" if is_bengali else "Montserrat[wght].ttf"
    )
    if _bundled.is_file():
        font_path = str(_bundled)

    for spec in (specs if not font_path else []):
        try:
            result = subprocess.run(
                ["fc-match", "-f", "%{family}|%{style}|%{file}", spec],
                capture_output=True, text=True, timeout=4
            )
            parts = result.stdout.strip().split("|", 2)
            if result.returncode == 0 and len(parts) == 3:
                family, style, candidate = parts
                if candidate and Path(candidate).is_file() and style_ok(style):
                    font_path = candidate
                    break
        except Exception:
            pass

    # Known standard paths as a fallback for systems without a working fc-match.
    if not font_path:
        if is_bengali:
            names = [
                "/usr/share/fonts/google-noto/NotoSansBengali-Bold.ttf" if bold else "/usr/share/fonts/google-noto/NotoSansBengali-Regular.ttf",
                "/usr/share/fonts/google-noto-sans-bengali/NotoSansBengali-Bold.ttf" if bold else "/usr/share/fonts/google-noto-sans-bengali/NotoSansBengali-Regular.ttf",
                "/usr/share/fonts/truetype/noto/NotoSansBengali-Bold.ttf" if bold else "/usr/share/fonts/truetype/noto/NotoSansBengali-Regular.ttf",
                "/usr/share/fonts/truetype/lohit-bengali/Lohit-Bengali.ttf",
            ]
        else:
            names = [
                "/usr/share/fonts/liberation-sans/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/liberation-sans/LiberationSans-Regular.ttf",
                "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
                "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            ]
        font_path = next((name for name in names if Path(name).is_file()), None)

    layout = ImageFont.Layout.RAQM if features.check_feature("raqm") else ImageFont.Layout.BASIC
    if font_path:
        font = ImageFont.truetype(font_path, int(size), layout_engine=layout)
        # Variable fonts (the bundled Noto/Montserrat): pick the weight axis
        # explicitly, otherwise bold text renders at regular weight.
        try:
            axes = font.get_variation_axes()
            if axes:
                values = []
                for axis in axes:
                    axis_name = (axis.get("name") or b"").decode("utf-8", "ignore").lower()
                    if axis_name == "weight":
                        values.append(700 if bold else 400)
                    else:
                        values.append(axis.get("default", 100))
                font.set_variation_by_axes(values)
        except Exception:
            pass
    elif is_bengali:
        raise RuntimeError("বাংলা ফন্ট পাওয়া যায়নি। Noto Sans Bengali ইনস্টল করুন।")
    else:
        font = ImageFont.load_default()

    cache[key] = font
    load_font._mixed_font_cache = cache
    return font
# PREMIUM_PRODUCT_COMMERCIAL_V1
# Layered ad visuals: independently animated product/background and typography.
def _contrast_ratio(fg, bg):
    """WCAG contrast ratio between two RGB colours. >= 4.5:1 passes normal
    text, >= 7:1 passes the AAA bar we hold titles/captions to."""
    def _lum(c):
        def _chan(v):
            v = v / 255.0
            return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
        r, g, b = (_chan(c[0]), _chan(c[1]), _chan(c[2]))
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    l1, l2 = sorted((_lum(fg), _lum(bg)), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


def _frame_safe_zone(W, H):
    """Platform safe zone as fractions of the frame. 9:16 uses Meta's
    official numbers (~14% top, ~35% bottom, ~6% sides); feed formats use
    smaller margins because no full-screen UI covers them."""
    aspect = H / max(1, W)
    if aspect >= 1.7:          # 9:16 Reels / TikTok
        top_f, bottom_f = 0.14, 0.35
    elif aspect >= 1.2:        # 4:5 feed vertical
        top_f, bottom_f = 0.12, 0.25
    elif aspect >= 0.9:        # 1:1 square
        top_f, bottom_f = 0.08, 0.15
    else:                      # 16:9 website
        top_f, bottom_f = 0.06, 0.10
    x1 = round(0.06 * W)
    return (x1, round(top_f * H), W - x1, round((1 - bottom_f) * H))



# LOGO_STAMP_V1: donal's gold "G" brand mark, stamped small on the
# photo's own top-left corner of every frame (his marked-up correction:
# not above the photo). assets/logo.png is the shipped
# default (his own brand file); an admin upload replaces it via
# assets/logo_custom.png, and Remove writes assets/logo_disabled so
# no logo is stamped until a new one is uploaded.
_LOGO_MAX_BYTES = 5 * 1024 * 1024


def _logo_dir():
    return Path(__file__).resolve().parent / "assets"


def _logo_current_path():
    """Resolved logo file the renderer stamps, or None when removed."""
    assets = _logo_dir()
    if (assets / "logo_disabled").is_file():
        return None
    custom = assets / "logo_custom.png"
    if custom.is_file():
        return custom
    default = assets / "logo.png"
    return default if default.is_file() else None


def _prepare_logo_image(image):
    """Return an RGBA logo with a flat corner-colour background keyed out.

    Donal's supplied logo is a gold G on an opaque navy square; keying
    the flat navy leaves a clean transparent watermark. Images that
    already carry real transparency are used as-is.
    """
    from PIL import Image, ImageOps
    im = ImageOps.exif_transpose(image).convert("RGBA")
    alpha = im.getchannel("A")
    if alpha.getextrema()[0] < 250:
        return im
    corners = [im.getpixel((0, 0)), im.getpixel((im.width - 1, 0)),
               im.getpixel((0, im.height - 1)),
               im.getpixel((im.width - 1, im.height - 1))]
    bg = tuple(sorted(c[i] for c in corners)[1] for i in range(3))
    px = im.load()
    for y in range(im.height):
        for x in range(im.width):
            r, g, b, a = px[x, y]
            dist = ((r - bg[0]) ** 2 + (g - bg[1]) ** 2
                    + (b - bg[2]) ** 2) ** 0.5
            if dist <= 18:
                px[x, y] = (r, g, b, 0)
            elif dist < 72:
                # Feathered edge; pull semi-transparent pixels away from
                # the navy background so no dark halo survives.
                t = (dist - 18) / 54.0
                px[x, y] = (r, g, b, round(255 * t))
    return im


def _load_logo_image():
    """Prepared current logo as PIL RGBA, or None (removed/missing/bad)."""
    path = _logo_current_path()
    if path is None:
        return None
    try:
        from PIL import Image
        with Image.open(path) as opened:
            return _prepare_logo_image(opened.copy())
    except Exception:
        return None


def _frame_layout_reel(W, H, end_card=False, fill_variant="blur"):
    """FB_REELS_FORMAT_V1 geometry: full-screen Facebook Reels treatment.

    9:16 fills 1080x1920 with no black letterbox bars. Variant "blur"
    uses an enlarged blurred copy of the product photo behind the sharp
    full-width photo; variant "dark" uses a designed near-black canvas.

    NO_TITLE_TEXT_V1 (donal marked the writings on a photo scene too:
    "mark kora box er vitore ekhono lekha gulo dekha jacce. ei lekha
    gulo remove kore dite boleci"): NO title, NO price, NO COD, NO
    goince.com text is drawn on any scene — photo scenes and end card,
    all sizes. The frame is the full-width photo + blurred/dark fill +
    gold G logo on the photo's top-left + word-by-word subtitles.
    Nothing else. Price/CTA reach viewers through the subtitles (his
    script lines) and the voice.

    This layout therefore only places the photo zone and anchors the
    subtitle strip: subtitle_block_bottom sits just above the photo's
    bottom edge (y1372 on 1080x1920), over the photo's lower area —
    the same position the strip had when it sat above the old title
    text. On 9:16 that is below the y1248 safe line; reported honestly
    in safe_violation.

    CANVAS_PROPORTIONAL_LAYOUT_V1: coordinates scale with W/H.
    """
    W, H = int(W), int(H)
    _sx1, _sy1, _sx2, _sy2 = _frame_safe_zone(W, H)

    fill_variant = str(fill_variant or "blur").strip().lower()
    if fill_variant not in ("blur", "dark"):
        fill_variant = "blur"
    REEL_BLACK = (7, 9, 13) if fill_variant == "dark" else (18, 20, 24)

    # The sharp photo dominates the upper/central frame; the background
    # (blur or designed dark) fills every remaining pixel.
    _aspect = H / max(1, W)
    if _aspect >= 1.7:              # 9:16 Facebook Reels
        if fill_variant == "dark":
            _photo_y1, _photo_y2 = round(0.115 * H), round(0.740 * H)
        else:
            _photo_y1, _photo_y2 = round(0.156 * H), round(0.719 * H)
    elif _aspect >= 1.2:            # 4:5 feed vertical
        _photo_y1, _photo_y2 = round(0.037 * H), round(0.648 * H)
    elif _aspect >= 0.9:            # 1:1 square
        _photo_y1, _photo_y2 = 0, round(0.704 * H)
    else:                           # 16:9 website
        _photo_y1, _photo_y2 = 0, round(0.653 * H)
    _photo = (0, _photo_y1, W, _photo_y2)

    # NO_TITLE_TEXT_V1: explicit subtitle anchor — the strip's bottom
    # edge, just above the photo's bottom edge (y1372 on 1080x1920:
    # photo bottom 1380 minus 8). No title text sits under it anymore.
    _subtitle_block_bottom = _photo_y2 - max(5, round(H / 240))

    _violations = []
    if _subtitle_block_bottom > _sy2:
        _violations.append('subtitle')

    return {
        'safe': (_sx1, _sy1, _sx2, _sy2),
        'safe_violation': _violations,
        'photo': _photo,
        'subtitle_block_bottom': _subtitle_block_bottom,
        'canvas': REEL_BLACK, 'tint': REEL_BLACK,
        'fill_variant': fill_variant,
        'end_card': bool(end_card),
    }


def _render_premium_commercial_layers(p, scenes, idx, product_img, filepath, canvas=(720, 1280), end_card=False, fill_variant="blur", grade=None, framing=None, fill_style=None, logo_style=None):
    # FB_REELS_FORMAT_V1: full-screen Reels canvas. Variant A fills the
    # frame with a blurred enlargement of the photo; Variant B uses a
    # designed dark canvas. NO_TITLE_TEXT_V1: no title/price/COD/brand
    # text on any scene — photo + fill + logo + subtitles only.
    # Superseded markers kept for smoke_test (their behaviour is replaced):
    # FRAME_REEL_V1, FRAME_CLEAN_V2, LIGHT_CAPTION_PANEL_V1,
    # FRAME_FILL_LIGHT_BG_V1, CAPTION_AUTOFIT_V1, PRO_FRAME_PRICE_BADGE_V1,
    # PRICE_BADGE_ANCHOR_V1, END_CARD_COD_V1, COMPACT_TITLE_LABEL_V1,
    # TITLE_BELOW_PHOTO_V1, TITLE_TEXT_ONLY_V1, END_CARD_TEXT_REMOVED_V1.
    # Superseded markers kept for smoke_test (their behaviour is replaced):
    # FRAME_CLEAN_V2, LIGHT_CAPTION_PANEL_V1, FRAME_FILL_LIGHT_BG_V1,
    # CAPTION_AUTOFIT_V1, PRO_FRAME_PRICE_BADGE_V1, PRICE_BADGE_ANCHOR_V1,
    # END_CARD_COD_V1.
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps
    from pathlib import Path as _Path
    from os import PathLike as _PathLike

    # PRODUCT_IMAGE_PATH_NORMALIZATION_V1: PIL image or file path accepted.
    if isinstance(product_img, (str, _PathLike)):
        with Image.open(product_img) as _opened_product:
            product_img = ImageOps.exif_transpose(_opened_product).copy()
    elif product_img is not None:
        product_img = ImageOps.exif_transpose(product_img).copy()

    W, H = int(canvas[0]), int(canvas[1])

    _lay = _frame_layout_reel(
        W, H, end_card=end_card, fill_variant=fill_variant,
    )
    base = Image.new('RGB', (W, H), _lay['canvas'])
    overlay = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    _px1, _py1, _px2, _py2 = _lay['photo']

    # --- photo (BASE layer: it zooms with the Ken Burns motion) -----------
    # FB_REELS_FORMAT_V1: no black letterbox. The background fills the
    # whole canvas (blurred photo or designed dark gradient); the sharp
    # product photo is contain-fit into one consistent full-width zone.
    _photo_rect = None

    def _prepared_photo():
        _photo = ImageOps.exif_transpose(product_img)
        if _photo.mode in ('RGBA', 'LA', 'P'):
            _rgba = _photo.convert('RGBA')
            _black = Image.new('RGB', _rgba.size, (0, 0, 0))
            _black.paste(_rgba, mask=_rgba.split()[-1])
            _photo = _black
        else:
            _photo = _photo.convert('RGB')
        # PRODUCT_IMAGE_TRIM_V1: remove excess near-white margins.
        from PIL import ImageChops
        _white_bg = Image.new("RGB", _photo.size, (255, 255, 255))
        _diff = ImageChops.difference(_photo, _white_bg).convert("L")
        _diff = _diff.point(lambda value: 255 if value > 24 else 0)
        _bbox = _diff.getbbox()
        if _bbox:
            _trimmed = _photo.crop(_bbox)
            if _trimmed.width > 20 and _trimmed.height > 20:
                _photo = _trimmed
        # ANTI_REUSE_V2 framing: crop tighter around a seed-chosen
        # focal point so the same photo is composed differently.
        _fr = framing if isinstance(framing, dict) else {}
        _zoom = max(1.0, min(1.45, float(_fr.get("zoom") or 1.0)))
        if _zoom > 1.005 and _photo.width > 40 and _photo.height > 40:
            _cw = max(20, round(_photo.width / _zoom))
            _ch = max(20, round(_photo.height / _zoom))
            _fx = float(_fr.get("focal_x") or 0.5)
            _fy = float(_fr.get("focal_y") or 0.5)
            _x0 = round(max(0, min(_photo.width - _cw,
                                   _fx * _photo.width - _cw / 2)))
            _y0 = round(max(0, min(_photo.height - _ch,
                                   _fy * _photo.height - _ch / 2)))
            _photo = _photo.crop((_x0, _y0, _x0 + _cw, _y0 + _ch))
        # ANTI_REUSE_V2 grade: subtle per-video colour treatment.
        _photo = _apply_grade(_photo, grade)
        return _photo

    def _paint_background(_photo):
        if _lay['fill_variant'] == 'blur' and _photo is not None:
            # ANTI_REUSE_V2 fill: blur depth / brightness / saturation /
            # tint vary per video.
            _fs = fill_style if isinstance(fill_style, dict) else {}
            _bg = ImageOps.fit(_photo, (W, H), method=Image.Resampling.LANCZOS)
            _bg = _bg.filter(ImageFilter.GaussianBlur(
                radius=max(18, W * float(_fs.get("blur_factor") or 0.038))))
            _bg = ImageEnhance.Brightness(_bg).enhance(
                float(_fs.get("brightness") or 0.58))
            _bg = ImageEnhance.Color(_bg).enhance(
                float(_fs.get("saturation") or 0.88))
            base.paste(_bg, (0, 0))
            _tint = _fs.get("tint") or [0, 0, 0, 0]
            if len(_tint) == 4 and int(_tint[3]) > 0:
                _tint_layer = Image.new(
                    'RGBA', (W, H),
                    (int(_tint[0]), int(_tint[1]), int(_tint[2]),
                     max(0, min(60, int(_tint[3])))))
                base.paste(Image.alpha_composite(
                    base.convert('RGBA'), _tint_layer).convert('RGB'),
                    (0, 0))
            return
        # Designed dark canvas: vertical near-black/navy gradient with a
        # restrained warm glow behind the product and a fine gold rule.
        _top = (25, 34, 48)
        _bottom = (8, 11, 18)
        _grad = Image.new('RGB', (1, H))
        for _y in range(H):
            _t = _y / max(1, H - 1)
            _grad.putpixel((0, _y), tuple(
                round(_top[i] + (_bottom[i] - _top[i]) * _t) for i in range(3)))
        base.paste(_grad.resize((W, H)), (0, 0))
        _glow = Image.new('RGBA', (W, H), (0, 0, 0, 0))
        _gd = ImageDraw.Draw(_glow)
        _gd.ellipse((-W * 0.25, H * 0.02, W * 1.05, H * 0.68),
                    fill=(232, 162, 11, 52))
        _glow = _glow.filter(ImageFilter.GaussianBlur(radius=max(40, W * 0.09)))
        base.paste(Image.alpha_composite(base.convert('RGBA'), _glow).convert('RGB'), (0, 0))
        _pattern = Image.new('RGBA', (W, H), (0, 0, 0, 0))
        _pd = ImageDraw.Draw(_pattern)
        _step = max(54, W // 14)
        for _x in range(-H, W + H, _step):
            _pd.line((_x, H, _x + H // 2, H // 2),
                     fill=(255, 255, 255, 13), width=1)
        for _r in range(max(120, W // 5), W, max(90, W // 7)):
            _pd.ellipse((W // 2 - _r, int(H * 0.78) - _r // 2,
                         W // 2 + _r, int(H * 0.78) + _r // 2),
                        outline=(232, 162, 11, 22), width=2)
        base.paste(Image.alpha_composite(
            base.convert('RGBA'), _pattern).convert('RGB'), (0, 0))
        _bd = ImageDraw.Draw(base)
        _bd.line((0, H - max(3, H // 360), W, H - max(3, H // 360)),
                 fill=(232, 162, 11), width=max(2, W // 360))

    try:
        if product_img is not None:
            _photo = _prepared_photo()
            _paint_background(_photo)
            # Contain-fit into the full-width photo zone; ANTI_REUSE_V2
            # scale/shift vary the photo's size and vertical seat.
            _fr = framing if isinstance(framing, dict) else {}
            _fscale = max(0.85, min(1.0, float(_fr.get("scale") or 1.0)))
            _fg = ImageOps.contain(
                _photo, (max(1, round((_px2 - _px1) * _fscale)),
                         max(1, round((_py2 - _py1) * _fscale))),
                method=Image.Resampling.LANCZOS)
            _fx = _px1 + (_px2 - _px1 - _fg.width) // 2
            _fy = _py1 + (_py2 - _py1 - _fg.height) // 2 + round(
                float(_fr.get("y_shift_frac") or 0.0) * H)
            # Soft shadow separates the sharp photo from either fill.
            _shadow = Image.new('RGBA', (W, H), (0, 0, 0, 0))
            _sd = ImageDraw.Draw(_shadow)
            _sd.rounded_rectangle(
                (_fx + 8, _fy + 14, _fx + _fg.width - 8, _fy + _fg.height + 12),
                radius=max(18, W // 45), fill=(0, 0, 0, 105))
            _shadow = _shadow.filter(ImageFilter.GaussianBlur(radius=max(12, W * 0.018)))
            base.paste(Image.alpha_composite(base.convert('RGBA'), _shadow).convert('RGB'), (0, 0))
            base.paste(_fg.convert("RGB"), (_fx, _fy))
            _photo_rect = (_fx, _fy, _fg.width, _fg.height)
    except Exception as photo_exc:
        print(f"[PRODUCT-PHOTO-RENDER-ERROR] scene={idx}: "
              f"{type(photo_exc).__name__}: {photo_exc}", flush=True)
        try:
            if product_img is None:
                raise RuntimeError("এই scene-এর জন্য কোনো product image পাওয়া যায়নি।")
            _fallback_photo = ImageOps.exif_transpose(product_img).convert("RGB")
            _paint_background(_fallback_photo)
            _fallback_photo = ImageOps.contain(
                _fallback_photo,
                (max(1, _px2 - _px1), max(1, _py2 - _py1)),
                method=Image.Resampling.LANCZOS)
            _fx = _px1 + (_px2 - _px1 - _fallback_photo.width) // 2
            _fy = _py1 + (_py2 - _py1 - _fallback_photo.height) // 2
            base.paste(_fallback_photo, (_fx, _fy))
            _photo_rect = (_fx, _fy, _fallback_photo.width, _fallback_photo.height)
            print(f"[PRODUCT-PHOTO-FALLBACK-OK] scene={idx}", flush=True)
        except Exception as fallback_exc:
            raise RuntimeError(
                f"Scene {idx}-এ product photo render এবং fallback—দুটিই ব্যর্থ: "
                f"{type(fallback_exc).__name__}: {fallback_exc}"
            ) from fallback_exc

    # --- overlay layer: logo only (static while the photo zooms) -----
    # NO_TITLE_TEXT_V1: no title/price/COD/brand text is drawn here or
    # anywhere in the frame, on photo scenes or the end card. The only
    # words in the video are the word-by-word subtitles, burned in as
    # their own overlay pass after the scenes are joined.

    # LOGO_STAMP_V1: small discreet brand mark ON the photo itself, at
    # its top-left corner (donal's markup: where the baked-in G sits in
    # his sample photo), same place on every frame incl. the end card.
    # Static in the overlay while the photo zooms beneath it.
    _logo = _load_logo_image()
    if _logo is not None:
        # ANTI_REUSE_V2 logo: corner / size / opacity / inset vary
        # within professional bounds; still clearly his gold G.
        _ls = logo_style if isinstance(logo_style, dict) else {}
        _logo_size = max(40, round(min(W, H) * 0.104
                                   * float(_ls.get("size_factor") or 1.0)))
        _logo = _logo.resize((_logo_size, _logo_size),
                             Image.Resampling.LANCZOS)
        _opacity = max(0.7, min(1.0, float(_ls.get("opacity") or 1.0)))
        if _opacity < 1.0:
            _logo.putalpha(_logo.getchannel('A').point(
                lambda a: round(a * _opacity)))
        _logo_inset = max(12, round(0.022 * W
                                    * float(_ls.get("inset_factor") or 1.0)))
        _rect = _photo_rect or (_px1, _py1, _px2 - _px1, _py2 - _py1)
        if _ls.get("corner") == "tr":
            _logo_x = _rect[0] + _rect[2] - _logo_size - _logo_inset
        else:
            _logo_x = _rect[0] + _logo_inset
        _logo_y = _rect[1] + _logo_inset
        _shadow = Image.new('RGBA', (W, H), (0, 0, 0, 0))
        _silhouette = Image.new('RGBA', _logo.size, (0, 0, 0, 150))
        _silhouette.putalpha(_logo.getchannel('A').point(
            lambda a: round(a * 0.55)))
        _shadow.paste(_silhouette, (_logo_x + 3, _logo_y + 4), _silhouette)
        _shadow = _shadow.filter(
            ImageFilter.GaussianBlur(radius=max(3, W // 240)))
        overlay.alpha_composite(_shadow)
        overlay.alpha_composite(_logo, (_logo_x, _logo_y))

    filepath = _Path(filepath)
    base_path = filepath.with_name(filepath.stem + '_base.png')
    overlay_path = filepath.with_name(filepath.stem + '_overlay.png')
    shine_path = filepath.with_name(filepath.stem + '_shine.png')
    base.save(base_path, format='PNG')
    overlay.save(overlay_path, format='PNG')
    # NO_MOVING_WHITE_SHINE_V1: transparent compatibility layer only.
    shine = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    shine.save(shine_path, format='PNG')
    # Keep a flattened still for compatibility/inspection and fallback rendering.
    flat = Image.alpha_composite(base.convert('RGBA'), overlay)
    flat.save(filepath, format='PNG')

def _render_ad_scene(p, scenes, idx, product_img, filepath, canvas=(720, 1280), end_card=False, fill_variant="blur", grade=None, framing=None, fill_style=None, logo_style=None):
    # FB_REELS_FORMAT_V1: last definition wins in Python.
    return _render_premium_commercial_layers(
        p, scenes, idx, product_img, filepath, canvas=canvas,
        end_card=end_card, fill_variant=fill_variant, grade=grade,
        framing=framing, fill_style=fill_style, logo_style=logo_style,
    )


# SUBTITLES_WORD_BY_WORD_V1: burned-in subtitles that appear word by
# word along with the voice (donal: "voice er sathe sathe subtitle er
# lekha gulo o vese uthbe, mone hobe voice er sathe typing hoce").
# The narration is one master TTS and neither voice path exposes
# word-boundary timings, so each scene's words are distributed across
# that scene's narration slice proportional to word length (characters)
# — longer words get more time. Words reveal in place: the full line's
# layout is fixed per scene, earlier words white, the word being spoken
# gold, bold Bangla with a dark outline so it reads over any photo.
# Rendered with Pillow (RAQM shaping — conjuncts stay correct), never
# FFmpeg drawtext/subtitles, which cannot shape Bengali.
_SUBTITLE_FPS = 12
_SUBTITLE_GOLD = (232, 162, 11, 255)
_SUBTITLE_WHITE = (255, 255, 255, 255)


def _subtitle_word_timings(text, duration):
    """[(word, start, end)] inside one scene, proportional to length.

    Starts/ends are seconds from the scene start, monotonic, and the
    spans sum exactly to the scene duration."""
    words = clean(str(text or "")).split()
    duration = max(0.0, float(duration or 0.0))
    if not words or duration <= 0:
        return []
    weights = [max(1, len(word)) for word in words]
    total = float(sum(weights))
    out = []
    t = 0.0
    for word, weight in zip(words, weights):
        span = duration * weight / total
        out.append((word, t, min(duration, t + span)))
        t += span
    last_word, last_start, _ = out[-1]
    out[-1] = (last_word, last_start, duration)
    return out


def _subtitle_steps(scenes, durations):
    """Absolute word-reveal steps across the whole narration.

    Each step: {t0, t1, scene, words, shown} — during [t0, t1) the
    first `shown` words of the scene line are visible and word
    shown-1 (the one being spoken) is highlighted. The CTA scene is
    subtitled like every other scene."""
    steps = []
    t = 0.0
    for idx, (_label, caption) in enumerate(scenes):
        dur = float(durations[idx]) if idx < len(durations) else 0.0
        timings = _subtitle_word_timings(caption, dur)
        words = [word for word, _s, _e in timings]
        for k, (_word, start, end) in enumerate(timings):
            steps.append({
                "t0": t + start, "t1": t + end, "scene": idx,
                "words": words, "shown": k + 1,
            })
        t += dur
    return steps


def _subtitle_line_layout(words, W, H, size_factor=1.0, stroke_factor=1.0):
    """Fixed word positions for one scene line (words reveal in place).

    Bold Bangla, centred lines, max 3 lines (font shrinks if a long
    line needs it). Returns {font_size, line_h, block_h, stroke,
    lines: [[(word_index, word, x, font), ...], ...]} with x relative
    to the frame's left edge."""
    from PIL import Image, ImageDraw
    words = list(words or [])
    max_w = max(80, round(0.88 * W))
    base_size = max(20, round(40 * min(W, H) / 720.0
                              * max(0.85, min(1.18,
                                              float(size_factor or 1.0)))))
    scratch = Image.new('RGBA', (8, 8), (0, 0, 0, 0))
    sd = ImageDraw.Draw(scratch)

    def _font_for(word, size):
        lang = "bn" if any(0x0980 <= ord(ch) <= 0x09FF for ch in word) else "en"
        return load_font(size, True, lang=lang)

    def _wrap(size):
        fonts = [_font_for(word, size) for word in words]
        widths = [float(sd.textlength(word, font=f))
                  for word, f in zip(words, fonts)]
        space_w = float(sd.textlength(" ", font=load_font(size, True, lang="bn")))
        lines = []
        current = []
        current_w = 0.0
        for i, (word, f, w) in enumerate(zip(words, fonts, widths)):
            needed = w if not current else current_w + space_w + w
            if current and needed > max_w:
                lines.append(current)
                current = [(i, word, w, f)]
                current_w = w
            else:
                current.append((i, word, w, f))
                current_w = needed
        if current:
            lines.append(current)
        placed = []
        for line in lines:
            line_w = sum(w for _i, _word, w, _f in line) \
                + space_w * (len(line) - 1)
            x = (W - line_w) / 2.0
            row = []
            for i, word, w, f in line:
                row.append((i, word, x, f))
                x += w + space_w
            placed.append(row)
        return placed

    size = base_size
    lines = _wrap(size)
    while len(lines) > 3 and size > round(base_size * 0.7):
        size = max(round(base_size * 0.7), round(size * 0.9))
        lines = _wrap(size)
    line_h = round(size * 1.38)
    return {
        "font_size": size,
        "line_h": line_h,
        "block_h": line_h * max(1, len(lines)),
        "stroke": max(3, round(size / 9
                               * max(0.7, min(1.4,
                                              float(stroke_factor or 1.0))))),
        "lines": lines,
    }


def _render_subtitle_strip(layout, shown, W, strip_h, highlight_rgb=None, shadow_alpha=170):
    """One transparent subtitle strip: shown words, current word gold."""
    from PIL import Image, ImageDraw
    img = Image.new('RGBA', (int(W), int(strip_h)), (0, 0, 0, 0))
    if not layout or shown <= 0:
        return img
    draw = ImageDraw.Draw(img)
    stroke = layout["stroke"]
    # Bottom-anchor the block inside the strip so 1-line and 3-line
    # scenes share the same bottom edge (subtitle_block_bottom).
    block_top = strip_h - stroke - layout["block_h"]
    # Soft shadow pass first, then the text itself.
    for dy, shadow in ((max(2, stroke // 2), True), (0, False)):
        for row_i, row in enumerate(layout["lines"]):
            baseline = block_top + row_i * layout["line_h"] \
                + round(layout["font_size"] * 1.05) + dy
            for word_i, word, x, font in row:
                if word_i >= shown:
                    continue
                if shadow:
                    fill = (0, 0, 0, int(max(0, min(255, shadow_alpha))))
                elif word_i == shown - 1:
                    _hl = highlight_rgb or _SUBTITLE_GOLD[:3]
                    fill = (int(_hl[0]), int(_hl[1]), int(_hl[2]), 255)
                else:
                    fill = _SUBTITLE_WHITE
                draw.text((x, baseline), word, font=font, fill=fill,
                          anchor="ls", stroke_width=stroke,
                          stroke_fill=(0, 0, 0, 255))
    return img


def _apply_subtitle_overlay(video_path, scenes, durations, target_w,
                            target_h, subtitle_block_bottom, work_dir,
                            fps=24, style=None):
    """Burn word-by-word subtitles onto the joined silent video.

    NO_TITLE_TEXT_V1: the strip is anchored explicitly by
    subtitle_block_bottom — the block's bottom edge, just above the
    photo's bottom edge over its lower area (y1372 on 1080x1920),
    clear of the centre subject. Returns the new video path, or None
    on any failure — the caller keeps the unsubtitled video, a
    subtitle problem must never break a render."""
    import subprocess as _subprocess
    steps = _subtitle_steps(scenes, durations)
    if not steps:
        return None
    work_dir = Path(work_dir)
    sub_dir = work_dir / "subtitles"
    sub_dir.mkdir(parents=True, exist_ok=True)
    # ANTI_REUSE_V2 subtitle style: highlight colour, size, outline,
    # shadow and vertical seat vary; readability bounds enforced in
    # the layout/strip helpers.
    _style = style if isinstance(style, dict) else {}
    layouts = {}
    for step in steps:
        if step["scene"] not in layouts:
            layouts[step["scene"]] = _subtitle_line_layout(
                step["words"], target_w, target_h,
                size_factor=_style.get("size_factor", 1.0),
                stroke_factor=_style.get("stroke_factor", 1.0))
    strip_h = max(lay["block_h"] + 2 * lay["stroke"]
                  for lay in layouts.values())
    _bottom = subtitle_block_bottom - float(
        _style.get("bottom_offset_frac") or 0.0) * target_h
    strip_y = max(0, int(round(_bottom)) - strip_h)
    total = sum(float(d or 0.0) for d in durations)
    frame_count = int(total * _SUBTITLE_FPS) + 1
    cache = {}
    step_i = 0
    for frame_i in range(frame_count):
        t = frame_i / _SUBTITLE_FPS
        while step_i + 1 < len(steps) and steps[step_i + 1]["t0"] <= t:
            step_i += 1
        step = steps[step_i] if steps[step_i]["t0"] <= t else None
        if step is not None and t >= step["t1"] and step_i == len(steps) - 1:
            step = None
        key = (step["scene"], step["shown"]) if step else None
        frame_path = sub_dir / f"sub_{frame_i:04d}.png"
        if key not in cache:
            cached = sub_dir / f"cache_{key[0]}_{key[1]}.png" if key \
                else sub_dir / "cache_blank.png"
            layout = layouts[step["scene"]] if step else None
            _render_subtitle_strip(
                layout, step["shown"] if step else 0,
                target_w, strip_h,
                highlight_rgb=_style.get("highlight_rgb"),
                shadow_alpha=_style.get("shadow_alpha", 170),
            ).save(cached, format="PNG")
            cache[key] = cached
        shutil.copyfile(cache[key], frame_path)
    out_path = work_dir / "video_subtitled.mp4"
    graph = (f"[0:v][1:v]overlay=x=0:y={strip_y}:eof_action=pass:"
             f"format=auto,format=yuv420p[v]")
    args = [
        "ffmpeg", "-y", "-i", str(video_path),
        "-framerate", str(_SUBTITLE_FPS),
        "-i", str(sub_dir / "sub_%04d.png"),
        "-filter_complex", graph, "-map", "[v]", "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
        "-pix_fmt", "yuv420p", "-r", str(fps), str(out_path),
    ]
    result = _ffmpeg_progress_run(
        args, timeout=300, base=91, span=3,
        stage="সাবটাইটেল বসানো হচ্ছে…", total_seconds=total)
    if result.returncode or not out_path.is_file() \
            or out_path.stat().st_size == 0:
        print("[SUBTITLE-OVERLAY-FAILED] keeping unsubtitled video: "
              + (result.stderr or "")[-300:], flush=True)
        return None
    print(f"[SUBTITLES] steps={len(steps)} strip_y={strip_y} "
          f"strip_h={strip_h} block_bottom={strip_y + strip_h}",
          flush=True)
    return out_path


# MIXED_LANGUAGE_AD_TEXT_V2
def _ad_text(draw, text, x, y, font, fill, max_width, max_lines=3, gap=9, align="left",
             stroke_width=0, stroke_fill=None, shadow=False):
    """Word-wrap and render mixed Bengali/Latin text using script-appropriate fonts.

    stroke_width/stroke_fill/shadow are opt-in: a strong dark outline
    plus a soft shadow pass keeps text readable over any background —
    the subtitle treatment family. Defaults keep every existing caller
    byte-identical."""
    import re
    text = clean(str(text or "")).replace("\n", " ").strip()
    if not text:
        return y
    size = int(getattr(font, "size", 30) or 30)
    font_path = str(getattr(font, "path", "") or "").lower()
    try:
        style = str(font.getname()[1]).lower()
    except Exception:
        style = ""
    bold = ("bold" in font_path) or ("bold" in style)

    def lang_for(token):
        if any(0x0980 <= ord(ch) <= 0x09FF for ch in token):
            return "bn"
        return "en"

    font_cache = {}
    def get_font(token):
        language = lang_for(token)
        key = language
        if key not in font_cache:
            font_cache[key] = load_font(size, bold, lang=language)
        return font_cache[key]

    def width_of(text_value, chosen_font):
        try:
            return float(draw.textlength(text_value, font=chosen_font))
        except Exception:
            box = draw.textbbox((0, 0), text_value, font=chosen_font)
            return float(box[2] - box[0])

    # Each tuple is (chunk, font, has_leading_space).
    tokens = []
    for word in text.split():
        f = get_font(word)
        if width_of(word, f) <= max_width:
            tokens.append((word, f, bool(tokens)))
            continue
        # Split unusually long Latin names/URLs rather than let text escape the safe area.
        chunk = ""
        first_chunk = True
        word_has_space = bool(tokens)
        for char in word:
            candidate = chunk + char
            if chunk and width_of(candidate, f) > max_width:
                tokens.append((chunk, f, word_has_space if first_chunk else False))
                first_chunk = False
                chunk = char
            else:
                chunk = candidate
        if chunk:
            tokens.append((chunk, f, word_has_space if first_chunk else False))

    if not tokens:
        return y

    space_width_cache = {}
    def space_width(chosen_font):
        key = str(getattr(chosen_font, "path", ""))
        if key not in space_width_cache:
            space_width_cache[key] = width_of(" ", chosen_font)
        return space_width_cache[key]

    lines = []
    current = []
    current_width = 0.0
    for token, f, has_space in tokens:
        tw = width_of(token, f)
        needed_space = space_width(f) if (current and has_space) else 0.0
        if current and current_width + needed_space + tw > max_width:
            lines.append(current)
            current = [(token, f, False)]
            current_width = tw
        else:
            current.append((token, f, bool(current and has_space)))
            current_width += needed_space + tw
    if current:
        lines.append(current)

    if max_lines and len(lines) > max_lines:
        lines = lines[:max_lines]
        last_line = lines[-1]
        ellipsis = "…"
        while last_line:
            total = 0.0
            for i, (tok, f, has_space) in enumerate(last_line):
                if i and has_space:
                    total += space_width(f)
                total += width_of(tok, f)
            ef = get_font(ellipsis)
            if total + width_of(ellipsis, ef) <= max_width:
                last_line.append((ellipsis, ef, False))
                break
            last_line.pop()
        if not last_line:
            ef = get_font(ellipsis)
            last_line = [(ellipsis, ef, False)]
        lines[-1] = last_line

    # Align mixed Bengali/Latin runs on one shared baseline per line.
    # Using anchor="lt" for each separate font makes glyphs appear to jump vertically.
    # Optional soft shadow pass first (offset down, semi-transparent
    # black, same stroke), then the text itself — subtitle treatment.
    _passes = [(max(2, stroke_width // 2), (0, 0, 0, 170)), (0, fill)] \
        if shadow else [(0, fill)]
    _yy = y
    for _dy, _fill in _passes:
        _yy = y
        for line in lines:
            metrics = [f.getmetrics() for _, f, _ in line]
            line_ascent = max((a for a, _ in metrics), default=size)
            line_descent = max((d for _, d in metrics), default=max(4, size // 4))
            line_height = max(line_ascent + line_descent, int(size * 1.45))

            total_width = 0.0
            for i, (token, f, has_space) in enumerate(line):
                if i and has_space:
                    total_width += space_width(f)
                total_width += width_of(token, f)

            cursor_x = x + ((max_width - total_width) / 2.0 if align == "center" else 0.0)
            first = True
            baseline_y = int(_yy + line_ascent) + _dy
            for token, f, has_space in line:
                if not first and has_space:
                    cursor_x += space_width(f)
                # Shared baseline keeps English and Bengali glyphs level on the same line.
                draw.text((int(cursor_x), baseline_y), token, font=f, fill=_fill,
                          anchor="ls", stroke_width=stroke_width,
                          stroke_fill=stroke_fill)
                cursor_x += width_of(token, f)
                first = False
            _yy += line_height + int(gap)
    return _yy

def _probe_seconds(path):
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=15
        )
        if result.returncode == 0:
            return max(0.1, float(result.stdout.strip()))
    except Exception:
        pass
    return 3.0


def _download_ad_product_images(p, work, limit=None):
    """Download ALL distinct product-gallery images (no artificial cap;
    limit only when a caller explicitly passes one), rejecting
    tiny/tracking assets."""
    import hashlib
    from PIL import Image, ImageOps
    candidates = []
    selected = p.get("selected_image_url")
    if isinstance(selected, str) and selected:
        parsed_selected = urlparse(selected)
        if parsed_selected.scheme in ("http", "https") and parsed_selected.netloc:
            candidates.append(selected)
    for value in (p.get("images") or []):
        if isinstance(value, str) and value and value not in candidates:
            candidates.append(value)
    for value in (p.get("image"), p.get("preview_image")):
        if isinstance(value, str) and value and value not in candidates:
            # A same-origin preview proxy can be unavailable during generation; raw image URLs are preferred.
            if not value.startswith("/") and not value.startswith("http://127.0.0.1:8787/image-proxy"):
                candidates.append(value)
    output, signatures = [], set()
    headers = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/125 Safari/537.36", "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8"}
    if p.get("url"):
        headers["Referer"] = p["url"]
    for number, source in enumerate(candidates):
        if limit is not None and len(output) >= max(1, int(limit)):
            break
        try:
            response = _safe_get(source, headers=headers, timeout=(5, 16), stream=True)
            response.raise_for_status()
            chunks, total = [], 0
            for chunk in response.iter_content(64 * 1024):
                if not chunk: continue
                total += len(chunk)
                if total > 18 * 1024 * 1024:
                    raise ValueError("image exceeds size limit")
                chunks.append(chunk)
            response.close()
            payload = b"".join(chunks)
            if len(payload) < 400: continue
            raw = work / f"product_gallery_source_{number}.img"
            raw.write_bytes(payload)
            with Image.open(raw) as opened:
                im = ImageOps.exif_transpose(opened).convert("RGB")
                if im.width < 80 or im.height < 80: continue
                # Ignore thin banner-like resources; retain normal portrait/square/landscape product photos.
                ratio = max(im.width, im.height) / max(1, min(im.width, im.height))
                if ratio > 5.2: continue
                thumb = im.copy()
                thumb.thumbnail((40, 40), Image.Resampling.LANCZOS)
                signature = hashlib.sha1(thumb.tobytes()).hexdigest()
                if signature in signatures: continue
                signatures.add(signature)
                im.thumbnail((1400, 1400), Image.Resampling.LANCZOS)
                output.append(im.copy())
        except Exception:
            continue
    return output

# AI_AD_SCENE_GENERATION_V1: optional Gemini reference-image-to-ad-scene generation.
# PRODUCT_TEXT_PRESERVATION_PROMPT_V1
def _generate_gemini_ad_scene_image_v1(product, scene_label, caption, reference_image, output_path, scene_index, visual_prompt=""):
    """Generate a clean lifestyle/hero still using the product image as visual reference.

    This is image generation, not true image-to-video. It is explicitly opt-in because
    image-generation models may incur charges and availability/quotas vary by account.
    """
    import base64
    import io
    from PIL import Image, ImageOps

    _load_app_env()
    key = (os.getenv('GEMINI_API_KEY') or '').strip()
    if not key:
        raise RuntimeError('AD_AI_SCENE_MODE=gemini দেওয়া আছে কিন্তু GEMINI_API_KEY পাওয়া যায়নি।')
    if reference_image is None:
        raise RuntimeError('AI scene তৈরির জন্য reference product image নেই।')

    model = (os.getenv('AD_IMAGE_MODEL') or 'gemini-3.1-flash-image').strip()
    image = ImageOps.exif_transpose(reference_image).convert('RGB')
    image.thumbnail((1200, 1200), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format='JPEG', quality=88, optimize=True)

    title = clean(product.get('title') or 'the supplied product')[:160]
    label = clean(str(scene_label or 'PRODUCT'))[:40]
    caption_context = clean(str(caption or ''))[:260]
    # REFERENCE_STYLE_SINGLE_PHOTO_V1
    prompt = (
        "Create ONE coherent, photorealistic commercial lifestyle photograph in vertical 9:16. "
        "This is a real camera-style advertising photo, NOT a collage, montage, grid, mood board, "
        "catalogue sheet, infographic, split screen, floating cutout, or collection of separate pictures. "
        "Use the supplied product photo as the strict identity reference. Preserve the exact product "
        "shape, proportions, colors, controls, transparent parts, logo and visible construction. "
        "Show one main product, large and clearly recognizable, in a believable real environment. "
        "Compose the scene like a polished ecommerce social-media advertisement: a natural close or "
        "medium shot, realistic perspective, attractive soft lighting, clean background, and a clear "
        "visual hierarchy. Keep the product as the hero; supporting objects must be physically present "
        "in the same scene and must not appear as separate mini-images around the edges. "
        "For a food chopper or kitchen appliance, show it naturally on a kitchen counter, with a hand "
        "using it when appropriate and a few real ingredients nearby. For other products, choose a "
        "credible setting and use that fits the actual product category; do not force a kitchen scene. "
        "Do not redesign, duplicate, stretch, or invent parts of the product. Do not invent accessories, "
        "certifications, medical benefits, performance claims, logos or prices. "
        "Preserve every genuine logo, brand name, printed label, package marking and visible product text "
        "exactly as it appears in the supplied reference image. Never translate, rewrite, replace, "
        "re-spell or generate foreign-language text on the product. Do not add any new text, "
        "typography, captions, subtitles, watermark, border, UI or graphic badges. "
        "Leave a visually calm lower area so the app can add its own title and Bengali advertising copy. "
        "Product title for context only: " + title + ". Scene purpose: " + label + ". "
        "Caption context only; never render it as text: " + caption_context + ". "
        + ("Additional visual direction from the user: " + clean(str(visual_prompt or ""))[:1200] + ". " if clean(str(visual_prompt or "")) else "")
        + "Treat this direction as visual guidance only; never speak it or render it as text. "
        "Output only one finished photograph, portrait 9:16."
    )
    url = f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent'
    response = requests.post(
        url, params={'key': key},
        json={
            'contents': [{'parts': [
                {'text': prompt},
                {'inline_data': {'mime_type': 'image/jpeg', 'data': base64.b64encode(buffer.getvalue()).decode('ascii')}}
            ]}],
            'generationConfig': {'responseModalities': ['TEXT', 'IMAGE']}
        }, timeout=int(os.getenv('AD_IMAGE_TIMEOUT', '90'))
    )
    response.raise_for_status()
    data = response.json()
    parts = (data.get('candidates') or [{}])[0].get('content', {}).get('parts', [])
    payload = None
    for part in parts:
        inline = part.get('inline_data') or part.get('inlineData') or {}
        if inline.get('data') and str(inline.get('mime_type') or inline.get('mimeType') or '').startswith('image/'):
            payload = base64.b64decode(inline['data'])
            break
    if not payload:
        detail = data.get('promptFeedback') or data.get('error') or 'model did not return image data'
        raise RuntimeError('Gemini image response-এ ছবি পাওয়া যায়নি: ' + str(detail)[:240])
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix('.ai.tmp.png')
    temp.write_bytes(payload)
    with Image.open(temp) as generated:
        generated = ImageOps.exif_transpose(generated).convert('RGB')
        # Fit/crop to 9:16 canvas; all ad text is added locally afterwards.
        generated = ImageOps.fit(generated, (720, 1280), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
        generated.save(target, format='PNG', optimize=True)
    try:
        temp.unlink()
    except OSError:
        pass
    return target


# CLOUDFLARE_WORKERS_AI_INTEGRATION_V1

def _generate_cloudflare_ad_scene_image_v1(product, scene_label, caption, reference_image, output_path, scene_index, visual_prompt=""):
    """Generate an optional product-reference scene with Cloudflare Workers AI."""
    import io
    from PIL import Image, ImageOps
    _load_admin_api_keys()
    account_id = (os.getenv("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    token = (os.getenv("CLOUDFLARE_API_TOKEN") or "").strip()
    if not account_id or not token:
        raise RuntimeError("Cloudflare Account ID/Token Admin Panel-এ সেট করা নেই।")
    if reference_image is None:
        raise RuntimeError("Cloudflare AI scene-এর জন্য product reference image নেই।")
    model = (os.getenv("CLOUDFLARE_AI_MODEL") or "@cf/black-forest-labs/flux-2-klein-4b").strip()
    image = ImageOps.exif_transpose(reference_image).convert("RGB")
    image.thumbnail((480, 480), Image.Resampling.LANCZOS)
    buf = io.BytesIO(); image.save(buf, format="JPEG", quality=86, optimize=True)
    title = clean(product.get("title") or "the supplied product")[:160]
    label = clean(str(scene_label or "PRODUCT"))[:40]
    context = clean(str(caption or ""))[:240]
    # REFERENCE_STYLE_SINGLE_PHOTO_V1
    prompt = (
        "Create ONE coherent, photorealistic commercial lifestyle photograph in vertical portrait 9:16. "
        "Use input image 0 as the strict product identity reference. Preserve the actual product shape, "
        "proportions, color, visible parts, logo and packaging as faithfully as possible. "
        "This must look like one real advertising photograph, not a collage, montage, grid, infographic, "
        "split screen, catalogue sheet, floating product cutout, or multiple tiny pictures. "
        "Make the product large, clear and the main subject, with realistic perspective and soft commercial "
        "lighting. Supporting items must belong naturally in the same physical scene, not form a border "
        "of separate images. For a food chopper or kitchen appliance, use a believable kitchen counter, "
        "a hand using it when appropriate, and a few real ingredients nearby. For another product category, "
        "choose a realistic setting and use that suit the supplied product. Never invent product parts, "
        "accessories, certifications, claims or prices. Preserve genuine product logos, brand names, "
        "printed labels, package markings and visible text exactly as shown in the input image. "
        "Never translate, rewrite, replace or re-spell existing product text, and never create "
        "new foreign-language writing. No new typography, captions, subtitles, watermarks, UI, "
        "borders or graphic badges. Keep the lower portion visually calm for the app's "
        "own title and Bengali caption panel. Product context only: " + title + ". Scene purpose: " + label +
        ". Caption context only; do not render as text: " + context + ". "
        + ("Additional visual direction from the user: " + clean(str(visual_prompt or ""))[:1200] + ". " if clean(str(visual_prompt or "")) else "")
        + "This is visual guidance only, not narration or on-image text. Output one finished photo only."
    )
    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}"
    response = requests.post(url, headers={"Authorization": "Bearer " + token},
        files={"input_image_0": ("product.jpg", buf.getvalue(), "image/jpeg")},
        data={"prompt": prompt, "width": "768", "height": "1360"},
        timeout=int(os.getenv("CLOUDFLARE_AI_TIMEOUT", "120")))
    response.raise_for_status()
    payload = response.content if response.headers.get("content-type", "").lower().startswith("image/") else None
    if not payload:
        body = response.json()
        if body.get("success") is False:
            raise RuntimeError("Cloudflare model error: " + str(body.get("errors", []))[:200])
        result = body.get("result") or {}
        encoded = result.get("image") or result.get("data")
        if isinstance(encoded, str):
            import base64
            payload = base64.b64decode(encoded)
        elif isinstance(encoded, list):
            payload = bytes(encoded)
    if not payload:
        raise RuntimeError("Cloudflare response-এ image data পাওয়া যায়নি।")
    target = Path(output_path); target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".cloudflare.tmp.png"); temp.write_bytes(payload)
    try:
        with Image.open(temp) as generated:
            generated = ImageOps.exif_transpose(generated).convert("RGB")
            generated = ImageOps.fit(generated, (720, 1280), method=Image.Resampling.LANCZOS)
            generated.save(target, format="PNG", optimize=True)
    finally:
        try: temp.unlink()
        except OSError: pass
    return target


def _bdt_speech_text_v1(text):
    """Normalize Bangladeshi taka notation for speech only; keep visual captions unchanged."""
    value = str(text or "")

    # VEXYL_SPEECH_PRONUNCIATION_V1: speech-only pronunciation hints.
    # Keep the displayed captions unchanged.
    value = re.sub(r"(?i)\\bLED\\b", "L E D", value)
    value = re.sub(r"(?i)\\bUSB-C\\b", "U S B C", value)
    value = re.sub(r"(?i)\\bUSB\\b", "U S B", value)

    # Spell model-code letters and separate digits to reduce misreading.
    def _spell_model_code(match):
        letters = " ".join(match.group(1))
        digits = " ".join(match.group(3))
        return f"{letters}, {digits}"

    value = re.sub(
        r"\\b([A-Z]{2,})([- ])(\\d{2,})\\b",
        _spell_model_code,
        value,
    )

    # ৳1,200 / ৳ ১,২০০ -> 1,200 টাকা / ১,২০০ টাকা
    value = re.sub(
        r"৳\s*([0-9০-৯][0-9০-৯,]*(?:\.[0-9০-৯]+)?)",
        r"\1 টাকা",
        value,
    )

    # 1,200 ৳ / ১,২০০৳ -> 1,200 টাকা / ১,২০০ টাকা
    value = re.sub(
        r"([0-9০-৯][0-9০-৯,]*(?:\.[0-9০-৯]+)?)\s*৳",
        r"\1 টাকা",
        value,
    )

    # Bangladesh-specific written price forms
    value = re.sub(
        r"\bBDT\s*([0-9০-৯][0-9০-৯,]*(?:\.[0-9০-৯]+)?)",
        r"\1 টাকা",
        value,
        flags=re.I,
    )
    value = re.sub(
        r"\bTk\.?\s*([0-9০-৯][0-9০-৯,]*(?:\.[0-9০-৯]+)?)",
        r"\1 টাকা",
        value,
        flags=re.I,
    )
    return value



# VIDEO_SIZE_PRESETS_V1 — one named size per publishing surface.
# The preset picks the aspect ratio and the output scale. The scene
# artwork is drawn on a canvas with the
# SAME aspect ratio (long side 1280px) so nothing is cropped away when the
# final ffmpeg pass scales it to the output size. Before this fix every scene
# was drawn at a hardcoded 720x1280 and non-vertical presets were centre-
# cropped by ffmpeg, cutting off the product photo and captions.
VIDEO_SIZE_PRESETS = {
    "reels": {
        "label": "Reels / Shorts — 9:16 খাড়া",
        "aspect": "9:16",
        "resolution": "1080",
        "use": "Facebook Reels, TikTok, YouTube Shorts",
    },
    "feed_square": {
        "label": "Facebook Feed — 1:1 বর্গ",
        "aspect": "1:1",
        "resolution": "1080",
        "use": "Facebook / Instagram feed",
    },
    "feed_vertical": {
        "label": "Facebook Feed — 4:5 খাড়া",
        "aspect": "4:5",
        "resolution": "1080",
        "use": "Facebook feed (taller than square)",
    },
    "website": {
        "label": "Website — 16:9 আড়াআড়ি",
        "aspect": "16:9",
        "resolution": "720",
        "use": "goince.com product page",
    },
}

# EDGE_BANGLA_VOICES — free Microsoft Edge TTS voices (no API key).
# female: bn-BD-NabanitaNeural (Bangladesh Bangla), male: bn-BD-PradeepNeural.
EDGE_BANGLA_VOICES = {
    "female": "bn-BD-NabanitaNeural",
    "male": "bn-BD-PradeepNeural",
}

# SINGLE_VOICE_SELECTOR_V1: the generate/batch pages send ONE
# "voice_provider" value that picks both the provider AND the Edge
# gender, so there is no separate "বাংলা ভয়েস" dropdown anymore.
# New values: auto / auto_male / edge_female / edge_male. Old values
# (auto/edge/gemini.. plus a separate edge_voice field) still resolve
# the same way, so /api/ad-generate callers and saved defaults keep
# working unchanged.
_VOICE_SELECTION_MERGED = {
    "auto_male": ("auto", "male"),
    "edge_female": ("edge", "female"),
    "edge_male": ("edge", "male"),
}


# VOICE_PROVIDERS_REMOVED_V1: ElevenLabs, Google Cloud, Vexyl and Custom
# voice APIs were removed (selector first, then the backends themselves).
# A stored default / API value naming one of them resolves to Auto
# instead of using a removed provider — old callers keep working,
# nothing crashes, nothing returns 500.
_REMOVED_VOICE_PROVIDERS = ("elevenlabs", "googlecloud", "vexyl")


def _resolve_voice_selection(voice_provider=None, edge_voice=None):
    """Map one voice-selector value to (provider, edge_voice).

    Returns None for an unknown value so the caller can decide what to
    do (the API answers 400; the plain form / batch fall back to Auto).
    "auto" keeps the submitted edge_voice, so old callers that send
    voice_provider=auto + edge_voice=male still get the male Edge
    fallback instead of silently switching to female.
    """
    value = clean(voice_provider or "auto").lower()
    if value in _VOICE_SELECTION_MERGED:
        return _VOICE_SELECTION_MERGED[value]
    ev = clean(edge_voice or "female").lower()
    if ev not in EDGE_BANGLA_VOICES:
        ev = "female"
    if value.startswith("custom_voice_") or value in _REMOVED_VOICE_PROVIDERS:
        return ("auto", ev)
    if value in (("auto", "edge") + GEMINI_VOICE_PROVIDERS):
        return (value, ev)
    return None


def _voice_default_selection(provider):
    """Map a stored legacy default provider to the merged selector value.

    The stored default never recorded an Edge gender, so "edge" maps to
    the female Edge voice — the historic default.
    """
    value = clean(provider or "auto").lower()
    if value == "edge":
        return "edge_female"
    if value.startswith("custom_voice_") or value in _REMOVED_VOICE_PROVIDERS:
        # VOICE_PROVIDERS_REMOVED_V1: a stored default naming a removed
        # provider preselects Auto in the selector.
        return "auto"
    if value in _VOICE_SELECTION_MERGED or value in (
        ("auto",) + GEMINI_VOICE_PROVIDERS
    ):
        return value
    return "auto"


def _resolve_video_size(video_size=None):
    """Return (target_w, target_h, canvas_w, canvas_h, aspect, resolution).

    video_size is a VIDEO_SIZE_PRESETS key; anything unknown (or None)
    falls back to "reels", the generate page's default.
    """
    name = str(video_size or "").strip().lower()
    if name not in VIDEO_SIZE_PRESETS:
        name = "reels"
    aspect = VIDEO_SIZE_PRESETS[name]["aspect"]
    resolution = VIDEO_SIZE_PRESETS[name]["resolution"]
    base = int(resolution)
    if aspect == "16:9":
        target_w, target_h = base * 16 // 9, base
        canvas_w, canvas_h = 1280, 720
    elif aspect == "1:1":
        target_w, target_h = base, base
        canvas_w, canvas_h = 720, 720
    elif aspect == "4:5":
        target_w, target_h = base * 4 // 5, base
        canvas_w, canvas_h = 1024, 1280
    else:  # 9:16 — resolution is the width (1080 -> 1080x1920)
        target_w, target_h = base, base * 16 // 9
        canvas_w, canvas_h = 720, 1280
    if target_w % 2:
        target_w -= 1
    if target_h % 2:
        target_h -= 1
    return target_w, target_h, canvas_w, canvas_h, aspect, resolution


# VARIATION_V1: every render of the same product comes out visibly different,
# automatically. A deterministic per-seed plan drives motion, transition,
# caption animation, zoom/pan jitter and (optionally) voice/BGM. Same seed
# -> same plan; different seed -> a different-looking video. No downloads.


VARIATION_MOTION_PRESETS = (
    "default", "camera_push", "orbit_360",
    "product_rotate", "hand_interaction", "sewing_demo",
    "zoom_in_slow", "zoom_in_fast", "zoom_out_slow", "zoom_out_fast",
    "pan_left", "pan_right", "pan_up", "pan_down",
    "diag_up_right", "diag_down_left",
    "zoom_in_pan_left", "zoom_in_pan_right", "zoom_out_pan",
    "static",
)
VARIATION_TRANSITIONS = ("professional", "crossfade", "dip", "cut")
# PROFESSIONAL_TRANSITIONS_V1: the only transition families a render may
# use. Deliberately absent: page-curl, cube, circle wipe, pixelate and
# long dissolves — those are what make photo ads feel like slideshows.
PROFESSIONAL_TRANSITION_TYPES = ("fade", "slide", "zoom", "dip_black")
FRAME_FILL_VARIANTS = ("blur", "dark")
# Gemini TTS prebuilt voices (male/female) — an unknown name fails the call
# and _VoiceSession falls through to the next provider, so a bad pick is safe.
VARIATION_GEMINI_VOICES = ("Kore", "Puck", "Fenrir", "Aoede")

# ANTI_REUSE_V2: donal will make many videos from the SAME photo; they
# must not look reused. On top of VARIATION_V1 (photo order, motion,
# transitions) every auto render now also varies framing/crop, colour
# grade, blurred-fill treatment, subtitle style, logo placement,
# pacing, BGM offset/level and (with the tick) voice rate/pitch —
# all seed-driven, bounded professional, product always recognisable.
# Strength: light / medium (default) / strong scale how far each
# dimension may move from neutral. Variation Off = neutral = the
# previous stable look. Honest limit: this reduces duplicate-
# detection risk; no platform outcome can be guaranteed.
VARIATION_STRENGTHS = ("light", "medium", "strong")
VARIATION_STRENGTH_LABELS = {
    "light": "হালকা", "medium": "মাঝারি", "strong": "বেশি",
}
_STRENGTH_SCALE = {"light": 0.5, "medium": 1.0, "strong": 1.5}
# name -> (brightness, contrast, saturation, warmth -1..1) at medium.
# Subtle on purpose: the product's own colour must stay true.
VARIATION_GRADES = {
    "natural": (1.00, 1.02, 1.03, 0.0),
    "warm": (1.03, 1.03, 1.08, 0.55),
    "cool": (1.01, 1.04, 1.02, -0.55),
    "vivid": (1.02, 1.07, 1.20, 0.10),
    "soft": (1.05, 0.96, 0.92, 0.15),
    "mono": (1.02, 1.05, 0.55, 0.0),
}
VARIATION_GRADE_LABELS = {
    "natural": "স্বাভাবিক", "warm": "উষ্ণ", "cool": "ঠান্ডা",
    "vivid": "ঝকঝকে", "soft": "নরম", "mono": "হালকা সাদা-কালো ভাব",
}
# Subtitle current-word highlight palette — bright on a black outline,
# readable over any photo. Gold (today's look) stays in the rotation.
SUBTITLE_HIGHLIGHTS = (
    ("gold", (232, 162, 11)), ("cyan", (56, 189, 248)),
    ("lime", (163, 230, 53)), ("coral", (251, 113, 133)),
    ("violet", (167, 139, 250)), ("amber", (251, 191, 36)),
    ("teal", (45, 212, 191)),
)
_FILL_TINTS = (
    (0, 0, 0, 0), (232, 162, 11, 30), (20, 120, 140, 34),
    (90, 60, 160, 32), (160, 60, 80, 28), (30, 90, 60, 30),
)


def _variation_strength(value):
    """Normalise the strength control; unknown/missing = medium."""
    raw = str(value or "").strip().lower()
    aliases = {"হালকা": "light", "মাঝারি": "medium", "বেশি": "strong",
               "low": "light", "normal": "medium", "high": "strong"}
    raw = aliases.get(raw, raw)
    return raw if raw in VARIATION_STRENGTHS else "medium"


def _grade_params(name, strength="medium"):
    """Grade preset scaled by strength, clamped to safe bounds."""
    name = name if name in VARIATION_GRADES else "natural"
    scale = _STRENGTH_SCALE[_variation_strength(strength)]
    b, c, sat, warm = VARIATION_GRADES[name]
    def _scaled(v, lo, hi):
        return round(max(lo, min(hi, 1.0 + (v - 1.0) * scale)), 4)
    return {
        "name": name,
        "brightness": _scaled(b, 0.94, 1.09),
        "contrast": _scaled(c, 0.92, 1.12),
        "saturation": _scaled(sat, 0.40, 1.32),
        "warmth": round(max(-0.85, min(0.85, warm * scale)), 4),
    }


def _neutral_variation_style():
    """The stable Variation-Off look (= previous output)."""
    return {
        "grade": {"name": "natural", "brightness": 1.0, "contrast": 1.0,
                  "saturation": 1.0, "warmth": 0.0},
        "fill_style": {"blur_factor": 0.038, "brightness": 0.58,
                       "saturation": 0.88, "tint": [0, 0, 0, 0]},
        "subtitle_style": {"highlight": "gold",
                           "highlight_rgb": [232, 162, 11],
                           "size_factor": 1.0, "bottom_offset_frac": 0.0,
                           "stroke_factor": 1.0, "shadow_alpha": 170},
        "logo_style": {"corner": "tl", "size_factor": 1.0,
                       "opacity": 1.0, "inset_factor": 1.0},
        "hook_framing": {"zoom": 1.0, "focal_x": 0.5, "focal_y": 0.5,
                         "scale": 1.0, "y_shift_frac": 0.0},
        "motion_easing": ["linear"] * 4,
        "photo_interval_effective": None,
        "bgm_offset_seconds": 0.0, "bgm_level_factor": 1.0,
        "voice_rate": "-10%", "voice_pitch": "+0Hz",
    }


def _visual_framing(seed, index, strength="medium", mode="auto"):
    """ANTI_REUSE_V2 per-visual framing: crop zoom + focal point +
    photo size/vertical shift, derived from seed+index so the same
    photo is framed differently in every video and every scene.
    The hook (index 0) is framed tighter so thumbnails differ.
    Variation Off / neutral = zoom 1.0 centred (previous look)."""
    neutral = {"zoom": 1.0, "focal_x": 0.5, "focal_y": 0.5,
               "scale": 1.0, "y_shift_frac": 0.0}
    if mode != "auto":
        return dict(neutral)
    strength = _variation_strength(strength)
    rng = random.Random((int(seed or 1) ^ 0xF12A) + int(index or 0) * 7919)
    zoom_hi = {"light": 1.12, "medium": 1.24, "strong": 1.38}[strength]
    zoom = rng.uniform(1.0, zoom_hi)
    if int(index or 0) == 0:
        _hook_lo = {"light": 1.04, "medium": 1.09, "strong": 1.14}[strength]
        zoom = rng.uniform(_hook_lo, zoom_hi + 0.06)
    spread = {"light": 0.07, "medium": 0.13, "strong": 0.18}[strength]
    return {
        "zoom": round(zoom, 4),
        "focal_x": round(0.5 + rng.uniform(-spread, spread), 4),
        "focal_y": round(0.5 + rng.uniform(-spread, spread), 4),
        "scale": round(rng.uniform(
            {"light": 0.98, "medium": 0.94, "strong": 0.90}[strength],
            1.0), 4),
        "y_shift_frac": round(rng.uniform(-0.016, 0.016)
                              * _STRENGTH_SCALE[strength], 4),
    }


def _apply_grade(image, grade):
    """Apply a subtle colour grade to a PIL RGB image (in place copy)."""
    if not isinstance(grade, dict):
        return image
    from PIL import ImageEnhance
    out = image
    if grade.get("brightness", 1.0) != 1.0:
        out = ImageEnhance.Brightness(out).enhance(grade["brightness"])
    if grade.get("contrast", 1.0) != 1.0:
        out = ImageEnhance.Contrast(out).enhance(grade["contrast"])
    if grade.get("saturation", 1.0) != 1.0:
        out = ImageEnhance.Color(out).enhance(grade["saturation"])
    warm = float(grade.get("warmth") or 0.0)
    if warm:
        r, g, b = out.split()
        r = r.point(lambda v: max(0, min(255, round(v * (1 + 0.07 * warm)))))
        b = b.point(lambda v: max(0, min(255, round(v * (1 - 0.07 * warm)))))
        from PIL import Image as _Image
        out = _Image.merge("RGB", (r, g, b))
    return out


def _variation_signature(plan):
    """The visible combination of a plan, for no-repeat selection."""
    plan = plan if isinstance(plan, dict) else {}
    grade = (plan.get("grade") or {}).get("name", "natural")
    sub = (plan.get("subtitle_style") or {}).get("highlight", "gold")
    logo = (plan.get("logo_style") or {}).get("corner", "tl")
    hook = plan.get("hook_framing") or {}
    hook_bucket = round(float(hook.get("zoom") or 1.0), 1)
    motions = ",".join(plan.get("motions") or [])
    return "|".join([
        str(plan.get("strength", "medium")), grade, sub, logo,
        str(plan.get("frame_fill", "blur")), str(hook_bucket), motions,
        str(plan.get("caption_anim", "slide")),
    ])
# MOTION_LABELS_HONEST_V1: these labels describe only what the preset does
# (zoom/pan of the still photo) — no hand, no rotation, no orbit, no sewing.
# MOTION_EFFECTS_ALL_V1: every effect below is still only zoom/pan of the
# still photo; the labels say exactly that (zoom in/out, pan, zoom+pan,
# static) and nothing else.
VARIATION_MOTION_LABELS = {
    "default": "Gentle Zoom In", "camera_push": "Camera Push-in",
    "orbit_360": "Diagonal Pan", "product_rotate": "Zoom Out",
    "hand_interaction": "Slow Zoom In (Low)", "sewing_demo": "Zoom In + Drift",
    "zoom_in_slow": "Slow Zoom In", "zoom_in_fast": "Fast Zoom In",
    "zoom_out_slow": "Slow Zoom Out", "zoom_out_fast": "Fast Zoom Out",
    "pan_left": "Pan Left", "pan_right": "Pan Right",
    "pan_up": "Pan Up", "pan_down": "Pan Down",
    "diag_up_right": "Diagonal Pan (Up-Right)",
    "diag_down_left": "Diagonal Pan (Down-Left)",
    "zoom_in_pan_left": "Zoom In + Pan Left",
    "zoom_in_pan_right": "Zoom In + Pan Right",
    "zoom_out_pan": "Zoom Out + Pan",
    "static": "Static (No Motion)",
    # MOTION_OFF_V1: explicit Off — honoured even when Variation Auto is on.
    "off": "Motion Off — Still Image",
}

# MOTION_PRESET_TO_KEN_BURNS_V1 data table: z is ("in"|"out"|"hold", rate, cap);
# x/y are (anchor, drift) with drift*on/frame_count. "hold" keeps the zoom
# constant (cap) so a pure pan has room to move; "static" holds zoom 1.0
# with no drift at all. _ken_burns_exprs builds the exact zoompan strings
# the old literal table produced when zoom_jitter=1.0 and pan_jitter=0.0.
# Pan directions describe what the viewer sees: the picture moves left
# (pan_left), right, up, down, or diagonally — the crop window moves the
# opposite way inside the still photo.
_KEN_BURNS_PRESETS = {
    "default": {"z": ("in", 0.00070, 1.075), "x": (0.20, 0.50), "y": (0.65, -0.30)},
    "camera_push": {"z": ("in", 0.00120, 1.140), "x": (0.50, 0.0), "y": (0.50, 0.0)},
    "orbit_360": {"z": ("in", 0.00030, 1.030), "x": (0.75, -0.50), "y": (0.30, 0.35)},
    "product_rotate": {"z": ("out", 0.00070, 1.075), "x": (0.50, 0.0), "y": (0.35, 0.30)},
    "hand_interaction": {"z": ("in", 0.00055, 1.060), "x": (0.35, 0.30), "y": (0.62, 0.0)},
    "sewing_demo": {"z": ("in", 0.00070, 1.075), "x": (0.50, 0.0), "y": (0.30, 0.35)},
    "zoom_in_slow": {"z": ("in", 0.00035, 1.040), "x": (0.50, 0.0), "y": (0.50, 0.0)},
    "zoom_in_fast": {"z": ("in", 0.00200, 1.250), "x": (0.50, 0.0), "y": (0.50, 0.0)},
    "zoom_out_slow": {"z": ("out", 0.00040, 1.060), "x": (0.50, 0.0), "y": (0.50, 0.0)},
    "zoom_out_fast": {"z": ("out", 0.00160, 1.200), "x": (0.50, 0.0), "y": (0.50, 0.0)},
    "pan_left": {"z": ("hold", 0, 1.150), "x": (0.05, 0.90), "y": (0.50, 0.0)},
    "pan_right": {"z": ("hold", 0, 1.150), "x": (0.95, -0.90), "y": (0.50, 0.0)},
    "pan_up": {"z": ("hold", 0, 1.150), "x": (0.50, 0.0), "y": (0.05, 0.90)},
    "pan_down": {"z": ("hold", 0, 1.150), "x": (0.50, 0.0), "y": (0.95, -0.90)},
    "diag_up_right": {"z": ("hold", 0, 1.150), "x": (0.95, -0.90), "y": (0.05, 0.90)},
    "diag_down_left": {"z": ("hold", 0, 1.150), "x": (0.05, 0.90), "y": (0.95, -0.90)},
    "zoom_in_pan_left": {"z": ("in", 0.00120, 1.200), "x": (0.25, 0.50), "y": (0.50, 0.0)},
    "zoom_in_pan_right": {"z": ("in", 0.00120, 1.200), "x": (0.75, -0.50), "y": (0.50, 0.0)},
    "zoom_out_pan": {"z": ("out", 0.00080, 1.150), "x": (0.30, 0.40), "y": (0.50, 0.0)},
    "static": {"z": ("hold", 0, 1.000), "x": (0.50, 0.0), "y": (0.50, 0.0)},
    # MOTION_OFF_V1: explicit Off — same frozen frame as static, but a
    # distinct value so the render path can honour it over Variation Auto.
    # It is deliberately NOT in VARIATION_MOTION_PRESETS: auto-pick must
    # never randomly choose "no motion" for a scene.
    "off": {"z": ("hold", 0, 1.000), "x": (0.50, 0.0), "y": (0.50, 0.0)},
}


def _ken_burns_exprs(preset, frame_count, zoom_jitter=1.0, pan_jitter=0.0, easing="linear"):
    """Build the zoompan (z, x, y) expressions for a motion preset.

    zoom_jitter scales the zoom speed; pan_jitter shifts the pan anchor.
    With zoom_jitter=1.0 and pan_jitter=0.0 the output is byte-identical to
    the old literal preset table.
    """
    spec = _KEN_BURNS_PRESETS.get(str(preset or "default").strip().lower())
    if spec is None:
        spec = _KEN_BURNS_PRESETS["default"]
    mode, rate, cap = spec["z"]
    rate = max(0.00005, rate * float(zoom_jitter or 1.0))
    # ANTI_REUSE_V2 easing: same start/end framing, different speed
    # curve. Linear (default) keeps the exact previous expressions.
    easing = str(easing or "linear").strip().lower()
    frames = max(1, int(frame_count or 1))
    if easing in ("ease_out", "ease_in") and mode in ("in", "out"):
        if easing == "ease_out":
            prog = f"(1-pow(1-on/{frames},2))"
        else:
            prog = f"pow(on/{frames},2)"
        if mode == "in":
            z_expr = f"min(1+({cap:.3f}-1)*{prog},{cap:.3f})"
        else:
            z_expr = f"max({cap:.3f}-({cap:.3f}-1)*{prog},1.0)"
    elif mode == "hold":
        # Constant zoom (pure pan, or static at 1.0) — no "on" in the expr.
        z_expr = f"{cap:.3f}"
    elif mode == "out":
        z_expr = f"max({cap:.3f}-on*{rate:.5f},1.0)"
    else:
        z_expr = f"min(1+on*{rate:.5f},{cap:.3f})"

    def _axis(axis, size):
        anchor, drift = spec[axis]
        a = min(0.95, max(0.05, anchor + float(pan_jitter or 0.0)))
        if drift == 0:
            return f"({size}-{size}/zoom)*{a:.2f}"
        sign = "+" if drift >= 0 else "-"
        if easing == "ease_out":
            prog = f"(1-pow(1-on/{frames},2))"
        elif easing == "ease_in":
            prog = f"pow(on/{frames},2)"
        else:
            prog = f"on/{frame_count}"
        return f"({size}-{size}/zoom)*({a:.2f}{sign}{abs(drift):.2f}*{prog})"

    return z_expr, _axis("x", "iw"), _axis("y", "ih")



def _gallery_scene_plan(images, scene_count):
    """GALLERY_SCENES_V1: one product photo per narration scene.

    The first image is the hero/chosen product image and stays in scene
    1. With at least as many distinct photos as scenes, every scene gets
    a different photo. With fewer, photos cycle without the same photo
    appearing back-to-back (possible whenever there are 2+ photos).
    One photo repeats exactly as before.
    """
    scene_count = max(0, int(scene_count or 0))
    distinct = []
    seen = set()
    for image in images or []:
        key = id(image) if not isinstance(image, (str, os.PathLike)) else str(image)
        if key in seen:
            continue
        seen.add(key)
        distinct.append(image)
    if not distinct or scene_count == 0:
        return []
    return [distinct[i % len(distinct)] for i in range(scene_count)]




def _clamp_photo_interval(value, default=3.0):
    """PHOTO_INTERVAL_V1: seconds-per-photo, donal's control.

    Default 3s, clamped server-side to 1-10s (UI steps by 0.5s).
    """
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        seconds = float(default)
    if seconds != seconds or seconds in (float("inf"), float("-inf")):
        seconds = float(default)
    return max(1.0, min(10.0, seconds))



def _shuffled_photo_sequence(distinct, count, seed):
    """PHOTO_SHUFFLE_V1: per-render shuffled photo sequence.

    Each pass is a fresh shuffle of all gallery photos (driven by the
    variation seed: random seed = new order every render, fixed seed
    reproduces). Every photo appears once per pass before any repeat,
    and the first photo of a pass never equals the last of the
    previous pass, so the same photo never sits back-to-back.
    seed=None keeps plain gallery order (direct/test calls).
    """
    distinct = list(distinct or [])
    count = max(0, int(count or 0))
    if not distinct or count == 0:
        return []
    if len(distinct) == 1:
        return [distinct[0]] * count
    if seed is None:
        return [distinct[i % len(distinct)] for i in range(count)]
    rng = random.Random(int(seed) ^ 0x9E3779B9)
    sequence = []
    while len(sequence) < count:
        pass_photos = list(distinct)
        rng.shuffle(pass_photos)
        if sequence and pass_photos[0] is sequence[-1]:
            swap = rng.randrange(1, len(pass_photos))
            pass_photos[0], pass_photos[swap] = (
                pass_photos[swap], pass_photos[0])
        sequence.extend(pass_photos)
    return sequence[:count]


def _gallery_visual_plan(images, scene_durations, photo_interval=3.0,
                         seed=None, duration_jitter=0.0):
    """GALLERY_ALL_PHOTOS_V1: distribute ALL gallery photos over the video.

    Exact pacing rule (PHOTO_INTERVAL_V1, donal's seconds-per-photo
    control, default 3s, clamped 1-10s):
    - Photo slots = floor(total narration seconds / interval). The
      CTA/end-card photo counts as ONE of those slots and holds for
      its whole scene; the remaining slots cycle through scenes
      1..n-1 (a scene may show several photos in sequence), allocated
      in proportion to scene duration and stretched evenly within a
      scene, so the average seconds-per-photo matches the interval.
    - Photo order is shuffled per render (PHOTO_SHUFFLE_V1, variation
      seed; always shuffled, even Variation Off — a fixed seed
      reproduces the order). More gallery photos than slots: the
      first slots-many of the shuffled order show; the rest are
      skipped. (18s at the 3s default = 6 photos; lowering to 1.2s
      shows 15.) The CTA photo is the next in the shuffled sequence.
    - Fewer photos than slots (PHOTO_CYCLE_V1, donal's rotation rule):
      the sequence cycles back around in gallery order
      (1-2-3-4-5-1-2-3...) at the chosen interval until scenes 1..n-1
      end; the CTA photo is the next in rotation and holds its scene.
      The same photo never repeats back-to-back (2+ photos; two
      photos alternate 1-2-1-2). Video duration stays locked to the
      narration: the plan durations always sum to the scene durations.
    - One photo: one visual per scene, exactly the old behaviour.

    Returns [(image, scene_index, duration_seconds), ...] in play order.
    """
    durations = [max(0.1, float(d or 0.1)) for d in (scene_durations or [])]
    if not durations:
        return []
    distinct = []
    seen = set()
    for image in images or []:
        key = id(image) if not isinstance(image, (str, os.PathLike)) else str(image)
        if key in seen:
            continue
        seen.add(key)
        distinct.append(image)
    if not distinct:
        return []
    scene_count = len(durations)
    if len(distinct) == 1 or scene_count == 1:
        return [(distinct[0], i, durations[i]) for i in range(scene_count)]
    total = sum(durations)
    interval = _clamp_photo_interval(photo_interval)
    slots = max(1, int(total // interval))
    if slots <= scene_count:
        # Interval so long that slots fit inside the scene count:
        # one photo per scene from the first slots-many of the
        # shuffled order, rotating without back-to-back repeats.
        used = _shuffled_photo_sequence(
            distinct, max(1, min(len(distinct), slots)), seed)
        return [(used[i % len(used)], i, durations[i])
                for i in range(scene_count)]
    cycle_scenes = scene_count - 1
    # PHOTO_CYCLE_V1: cycling slots fill scenes 1..n-1 in gallery
    # order, wrapping around when photos run out before the voice
    # does; CTA takes the next photo in rotation. When photos exceed
    # slots this is simply the first slots-many (no wrap reached).
    cycling_count = slots - 1
    sequence = _shuffled_photo_sequence(distinct, slots, seed)
    cycling, cta_photo = sequence[:-1], sequence[-1]
    # Allocate cycling photos to scenes balancing per-photo duration,
    # at least one per scene.
    counts = [1] * cycle_scenes
    while sum(counts) < len(cycling):
        i = max(range(cycle_scenes),
                key=lambda k: (durations[k] / (counts[k] + 1), k))
        counts[i] += 1
    plan = []
    idx = 0
    for scene_index in range(cycle_scenes):
        count = counts[scene_index]
        per_photo = durations[scene_index] / count
        for _ in range(count):
            plan.append((cycling[idx], scene_index, per_photo))
            idx += 1
    plan.append((cta_photo, scene_count - 1, durations[-1]))
    # ANTI_REUSE_V2 pacing: per-photo hold times jitter within each
    # scene (scene totals unchanged, narration lock preserved), so
    # photo-change moments differ between videos of the same photo.
    jitter = max(0.0, min(0.4, float(duration_jitter or 0.0)))
    if jitter and seed is not None:
        rng = random.Random(int(seed) ^ 0x9ACE)
        by_scene = {}
        for i, (_img, scene_i, _d) in enumerate(plan):
            by_scene.setdefault(scene_i, []).append(i)
        out = list(plan)
        for scene_i, idxs in by_scene.items():
            if len(idxs) < 2:
                continue
            weights = [rng.uniform(1 - jitter, 1 + jitter) for _ in idxs]
            total_w = sum(weights)
            scene_total = durations[scene_i]
            for i, w in zip(idxs, weights):
                img, sc, _d = out[i]
                out[i] = (img, sc, scene_total * w / total_w)
        return out
    return plan


# SUPPLIER_CLIP_V1: a supplier's real demo clip (hands using the
# product) inside the ad. The clip is muted (narration + BGM play over
# it), fitted into the same full-width photo zone as gallery photos
# with a blurred fill made from the clip itself, the gold G logo on
# its top-left and the word-by-word subtitles over it. It either
# replaces one whole scene (default DETAILS — real use shown while
# the details are spoken) or rotates in the gallery sequence like one
# photo slot. Trim rule: a longer clip plays its CENTRE segment (skips
# supplier intros/outros); a shorter clip loops. Total duration stays
# locked to the narration either way.
SUPPLIER_CLIP_PLACEMENTS = ("hook", "product", "details", "price",
                            "cta", "rotate")
SUPPLIER_CLIP_DEFAULT_PLACEMENT = "details"
SUPPLIER_CLIP_ALLOWED_EXTS = {".mp4", ".mov", ".webm"}
SUPPLIER_CLIP_MAX_BYTES = 200 * 1024 * 1024


def _supplier_clip_placement(value):
    """Normalise a placement choice; unknown values use the default."""
    placement = str(value or "").strip().lower()
    if placement not in SUPPLIER_CLIP_PLACEMENTS:
        return SUPPLIER_CLIP_DEFAULT_PLACEMENT
    return placement


def _supplier_clip_dir():
    return Path(__file__).resolve().parent / "supplier_clips"


def _supplier_clip_path(clip_id):
    """Stored clip path for an id from the upload endpoint, or None.

    Only a bare 32-hex id naming a file directly inside
    supplier_clips/ — never a caller-supplied path."""
    clip_id = str(clip_id or "").strip().lower()
    if not re.fullmatch(r"[a-f0-9]{32}", clip_id):
        return None
    clip_dir = _supplier_clip_dir()
    for ext in SUPPLIER_CLIP_ALLOWED_EXTS:
        candidate = clip_dir / (clip_id + ext)
        if candidate.is_file():
            return candidate
    return None


def _supplier_clip_probe(path):
    """ffprobe a clip. Returns {duration,width,height} or None when the
    file is not really a playable video."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_type,width,height",
             "-show_entries", "format=duration",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=60)
        if result.returncode:
            return None
        data = json.loads(result.stdout or "{}")
        streams = data.get("streams") or []
        if not streams or streams[0].get("codec_type") != "video":
            return None
        width = int(streams[0].get("width") or 0)
        height = int(streams[0].get("height") or 0)
        duration = float((data.get("format") or {}).get("duration") or 0)
        if width <= 0 or height <= 0 or duration <= 0:
            return None
        return {"duration": duration, "width": width, "height": height}
    except Exception:
        return None


def _supplier_clip_save_upload(upload):
    """Validate + store an uploaded supplier clip.

    Returns (info, error): info={id,name,duration,width,height,path}.
    Extension and size are checked, then ffprobe must confirm the file
    really is a video — a renamed non-video is refused and deleted."""
    if not upload or not upload.filename:
        return None, "সাপ্লায়ার ক্লিপের ফাইল বাছুন।"
    from werkzeug.utils import secure_filename
    name = secure_filename(str(upload.filename or ""))
    ext = Path(name).suffix.lower()
    if not name or ext not in SUPPLIER_CLIP_ALLOWED_EXTS:
        return None, "শুধু MP4, MOV বা WebM ভিডিও ক্লিপ দেওয়া যাবে।"
    clip_dir = _supplier_clip_dir()
    try:
        clip_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None, "ক্লিপ সংরক্ষণ করা যায়নি।"
    clip_id = uuid.uuid4().hex
    target = clip_dir / (clip_id + ext)
    size = 0
    try:
        with open(target, "wb") as out:
            while True:
                chunk = upload.stream.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > SUPPLIER_CLIP_MAX_BYTES:
                    out.close()
                    target.unlink(missing_ok=True)
                    return None, "ক্লিপ ২০০ MB-এর বেশি হতে পারবে না (ছোট ক্লিপ দিন)।"
                out.write(chunk)
        os.chmod(target, 0o644)
    except OSError:
        target.unlink(missing_ok=True)
        return None, "ক্লিপ সংরক্ষণ করা যায়নি।"
    info = _supplier_clip_probe(target)
    if info is None:
        target.unlink(missing_ok=True)
        return None, "ফাইলটি আসল ভিডিও নয় — MP4, MOV বা WebM ক্লিপ দিন।"
    info.update({"id": clip_id, "name": name, "path": str(target)})
    return info, None


def _supplier_clip_delete(clip_id):
    """Remove a stored clip. Returns True when a file was removed."""
    path = _supplier_clip_path(clip_id)
    if path is None:
        return False
    try:
        path.unlink()
        return True
    except OSError:
        return False


def _supplier_clip_trim_window(clip_duration, needed):
    """(start_seconds, loops) for fitting a clip into its slot.

    Longer clip: play the centre segment. Shorter clip: loop it from
    the start until the slot is full."""
    clip_duration = max(0.0, float(clip_duration or 0.0))
    needed = max(0.0, float(needed or 0.0))
    if clip_duration <= 0 or needed <= 0:
        return 0.0, 1
    if clip_duration >= needed:
        return (clip_duration - needed) / 2.0, 1
    import math
    return 0.0, max(1, math.ceil(needed / clip_duration))


def _supplier_clip_insert_plan(visual_plan, scene_for_visual,
                               visual_durations, scenes, clip_path,
                               placement, photo_interval=3.0, seed=None):
    """Insert the supplier clip into a visual plan.

    visual_plan is [(kind, asset)], scene_for_visual/visual_durations
    are parallel lists. Returns the three lists updated; durations
    still sum to the narration length. A scene placement replaces
    every visual of that scene with the clip for the whole scene.
    "rotate" inserts the clip once among the non-CTA visuals at a
    seeded position, lasting one photo-interval slot taken
    proportionally from the other non-CTA visuals (the CTA photo
    still holds its whole scene)."""
    plan = list(visual_plan or [])
    scene_of = list(scene_for_visual or [])
    durations = [float(d or 0.0) for d in (visual_durations or [])]
    if not plan or not clip_path or len(plan) != len(scene_of) \
            or len(plan) != len(durations):
        return plan, scene_of, durations
    labels = [str(label or "").strip().upper() for label, _c in (scenes or [])]
    placement = _supplier_clip_placement(placement)
    if placement == "rotate":
        last_scene = max(scene_of) if scene_of else 0
        cycling = [i for i, s in enumerate(scene_of) if s < last_scene] \
            or list(range(len(plan)))
        cycling_total = sum(durations[i] for i in cycling)
        clip_duration = min(_clamp_photo_interval(photo_interval),
                            cycling_total * 0.5)
        if clip_duration <= 0 or cycling_total <= clip_duration:
            return plan, scene_of, durations
        scale = (cycling_total - clip_duration) / cycling_total
        for i in cycling:
            durations[i] *= scale
        rng = random.Random((int(seed or 1) ^ 0xC11F))
        slot = rng.randrange(len(cycling) + 1)
        if slot < len(cycling):
            insert_at = cycling[slot]
            clip_scene = scene_of[insert_at]
        else:
            insert_at = cycling[-1] + 1
            clip_scene = scene_of[cycling[-1]]
        plan.insert(insert_at, ("clip", clip_path))
        scene_of.insert(insert_at, clip_scene)
        durations.insert(insert_at, clip_duration)
        return plan, scene_of, durations
    target_label = placement.upper()
    if target_label not in labels:
        # Batch can drop blank scenes; fall back to DETAILS, else first.
        target_label = "DETAILS" if "DETAILS" in labels else (
            labels[0] if labels else "")
    if target_label not in labels:
        return plan, scene_of, durations
    target_scene = labels.index(target_label)
    replaced = [i for i, s in enumerate(scene_of) if s == target_scene]
    if not replaced:
        return plan, scene_of, durations
    clip_duration = sum(durations[i] for i in replaced)
    insert_at = replaced[0]
    keep = [i for i in range(len(plan)) if i not in set(replaced)]
    plan = [plan[i] for i in keep]
    scene_of = [scene_of[i] for i in keep]
    durations = [durations[i] for i in keep]
    plan.insert(insert_at, ("clip", clip_path))
    scene_of.insert(insert_at, target_scene)
    durations.insert(insert_at, clip_duration)
    return plan, scene_of, durations


def _supplier_clip_ffmpeg_args(clip_path, overlay_path, out_path,
                               duration, target_w, target_h, zone_y,
                               zone_h, fps, start, grade=None,
                               fill_style=None):
    """FFmpeg args rendering the clip into the photo zone: blurred
    fill from the clip itself, sharp clip contain-fit full-width in
    the zone, logo overlay on top, audio muted (-an, no audio map)."""
    _fs = fill_style if isinstance(fill_style, dict) else {}
    blur_sigma = max(12, round(
        target_w * float(_fs.get("blur_factor") or 0.038)))
    _bg_bright = round(float(_fs.get("brightness") or 0.58) - 0.76, 3)
    _bg_sat = float(_fs.get("saturation") or 0.88)
    # ANTI_REUSE_V2 grade on the clip itself (eq + warmth balance).
    _g = grade if isinstance(grade, dict) else {}
    _fg_eq = (
        f"eq=brightness={round((float(_g.get('brightness') or 1.0) - 1) * 0.5, 3)}"
        f":contrast={round(1.03 * float(_g.get('contrast') or 1.0), 3)}"
        f":saturation={round(1.05 * float(_g.get('saturation') or 1.0), 3)}")
    _warm = float(_g.get("warmth") or 0.0)
    if _warm:
        _fg_eq += (f",colorbalance=rs={round(0.08 * _warm, 3)}"
                   f":bs={round(-0.08 * _warm, 3)}")
    graph = (
        "[0:v]split=2[bgin][fgin];"
        f"[bgin]scale={target_w}:{target_h}:force_original_aspect_ratio=increase,"
        f"crop={target_w}:{target_h},gblur=sigma={blur_sigma},"
        f"eq=brightness={_bg_bright}:saturation={_bg_sat},setsar=1[bg];"
        f"[fgin]scale={target_w}:{zone_h}:force_original_aspect_ratio=decrease,"
        f"{_fg_eq},setsar=1[fg];"
        f"[bg][fg]overlay=(W-w)/2:{zone_y}[comp];"
        f"[1:v]scale={target_w}:{target_h},setsar=1,format=rgba,"
        "fade=t=in:st=0:d=0.28:alpha=1[logo];"
        "[comp][logo]overlay=x=0:y=0:format=auto,"
        f"fps={fps},format=yuv420p[v]"
    )
    return [
        "ffmpeg", "-y",
        "-stream_loop", "-1", "-ss", f"{max(0.0, float(start)):.3f}",
        "-i", str(clip_path),
        "-loop", "1", "-framerate", str(fps), "-i", str(overlay_path),
        "-filter_complex", graph, "-map", "[v]",
        "-t", f"{float(duration):.3f}", "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
        "-pix_fmt", "yuv420p", "-r", str(fps), str(out_path),
    ]


def _render_supplier_clip_visual(clip_path, clip_info, out_path, work,
                                 visual_index, canvas, target_w, target_h,
                                 duration, fps, fill_variant="blur",
                                 grade=None, fill_style=None,
                                 logo_style=None, progress_base=None,
                                 progress_span=0.0, progress_stage=None):
    """Render one supplier-clip visual to out_path (muted, framed)."""
    W, H = int(canvas[0]), int(canvas[1])
    layout = _frame_layout_reel(W, H, fill_variant=fill_variant)
    _px1, _py1, _px2, _py2 = layout["photo"]
    zone_y = round(_py1 * target_h / max(1, H))
    zone_h = max(2, round((_py2 - _py1) * target_h / max(1, H)))
    # Logo overlay at target resolution, on the clip's own top-left
    # corner (contain-fit rect), same size/inset as photo scenes.
    from PIL import Image, ImageFilter
    overlay = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 0))
    logo = _load_logo_image()
    if logo is not None:
        clip_w = max(1, int(clip_info.get("width") or target_w))
        clip_h = max(1, int(clip_info.get("height") or zone_h))
        scale = min(target_w / clip_w, zone_h / clip_h)
        fg_w, fg_h = round(clip_w * scale), round(clip_h * scale)
        fg_x = (target_w - fg_w) // 2
        fg_y = zone_y + (zone_h - fg_h) // 2
        _ls = logo_style if isinstance(logo_style, dict) else {}
        logo_size = max(40, round(min(W, H) * 0.104 * target_w / max(1, W)
                                  * float(_ls.get("size_factor") or 1.0)))
        logo = logo.resize((logo_size, logo_size), Image.Resampling.LANCZOS)
        _opacity = max(0.7, min(1.0, float(_ls.get("opacity") or 1.0)))
        if _opacity < 1.0:
            logo.putalpha(logo.getchannel("A").point(
                lambda a: round(a * _opacity)))
        inset = max(12, round(0.022 * target_w
                              * float(_ls.get("inset_factor") or 1.0)))
        if _ls.get("corner") == "tr":
            logo_x = fg_x + fg_w - logo_size - inset
        else:
            logo_x = fg_x + inset
        logo_y = fg_y + inset
        shadow = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 0))
        silhouette = Image.new("RGBA", logo.size, (0, 0, 0, 150))
        silhouette.putalpha(logo.getchannel("A").point(
            lambda a: round(a * 0.55)))
        shadow.paste(silhouette, (logo_x + 3, logo_y + 4), silhouette)
        shadow = shadow.filter(
            ImageFilter.GaussianBlur(radius=max(3, target_w // 240)))
        overlay.alpha_composite(shadow)
        overlay.alpha_composite(logo, (logo_x, logo_y))
    overlay_path = work / f"clip_{visual_index:03d}_overlay.png"
    overlay.save(overlay_path, format="PNG")
    start, _loops = _supplier_clip_trim_window(
        clip_info.get("duration"), duration)
    args = _supplier_clip_ffmpeg_args(
        clip_path, overlay_path, out_path, duration, target_w, target_h,
        zone_y, zone_h, fps, start, grade=grade, fill_style=fill_style)
    result = _ffmpeg_progress_run(
        args, timeout=300, base=progress_base, span=progress_span,
        stage=progress_stage, total_seconds=duration)
    if result.returncode:
        raise RuntimeError(
            "সাপ্লায়ার ক্লিপের দৃশ্য তৈরি করা যায়নি: " + result.stderr[-900:])


# AI_EXTRA_PHOTOS_V1: optional Gemini image-editing extra photos.
# The product's own gallery photo is the identity reference; Gemini
# returns three new photos of the SAME product (different angle /
# lifestyle / close-up). Kept photos join the gallery pool, so the
# existing shuffle/cycling/photo-interval rules apply unchanged.
# No kept AI photos = exactly the previous output. Generation needs
# the same GEMINI_API_KEY already stored for AI scene images
# (Admin -> API সেটিংস); without it the button explains that in
# Bangla and video generation still works without the extra photos.
AI_EXTRA_PHOTO_COUNT = 3
AI_EXTRA_PHOTO_MAX_BYTES = 12 * 1024 * 1024
AI_EXTRA_PHOTO_MODEL_DEFAULT = "gemini-2.5-flash-image"
AI_EXTRA_PHOTO_LABELS = (
    "অন্য অ্যাঙ্গেল",
    "বাসা / রান্নাঘরে",
    "কাছ থেকে ডিটেইল",
)


def _ai_photo_dir():
    return Path(__file__).resolve().parent / "ai_photos"


def _ai_photo_path(photo_id):
    """Resolve a generated-photo id to its file, or None. The id is
    32 hex chars minted server-side; anything else (including path
    traversal) is refused — never a caller-supplied path."""
    photo_id = str(photo_id or "").strip().lower()
    if not re.fullmatch(r"[a-f0-9]{32}", photo_id):
        return None
    path = _ai_photo_dir() / (photo_id + ".jpg")
    return path if path.is_file() else None


def _ai_photo_meta_path(photo_id):
    return _ai_photo_dir() / (str(photo_id) + ".json")


def _ai_photo_delete(photo_id):
    path = _ai_photo_path(photo_id)
    removed = False
    if path is not None:
        try:
            path.unlink()
            removed = True
        except OSError:
            pass
    try:
        _ai_photo_meta_path(photo_id).unlink()
    except OSError:
        pass
    return removed


def _ai_extra_photo_normalize_url(url):
    value = str(url or "").strip()
    try:
        parsed = urlparse(value)
    except Exception:
        return value.rstrip("/")
    if not parsed.scheme or not parsed.netloc:
        return value.rstrip("/")
    return (parsed.scheme.lower() + "://" + parsed.netloc.lower()
            + (parsed.path or "/").rstrip("/")
            + (("?" + parsed.query) if parsed.query else ""))


def _parse_ai_extra_photo_ids(raw):
    """Kept-photo ids from the form (comma string) or API (list).
    Deduped, order kept, capped at the 3 generated photos."""
    if isinstance(raw, (list, tuple)):
        values = []
        for item in raw:
            values.extend(str(item or "").split(","))
    else:
        values = str(raw or "").split(",")
    ids = []
    for value in values:
        photo_id = value.strip().lower()
        if photo_id and photo_id not in ids:
            ids.append(photo_id)
    return ids[:AI_EXTRA_PHOTO_COUNT]


def _resolve_ai_extra_photo_paths(raw, source_url=None):
    """Validate kept ids -> file paths. Raises a Bangla RuntimeError
    for a missing photo or photos generated for a different product
    link (so one product's AI photos never land in another video)."""
    paths = []
    for photo_id in _parse_ai_extra_photo_ids(raw):
        path = _ai_photo_path(photo_id)
        if path is None:
            raise RuntimeError(
                "AI বাড়তি ছবিটি পাওয়া যায়নি — আবার তৈরি করুন।")
        if source_url:
            try:
                meta = json.loads(
                    _ai_photo_meta_path(photo_id).read_text(
                        encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                meta = {}
            made_for = _ai_extra_photo_normalize_url(
                meta.get("source_url") if isinstance(meta, dict) else "")
            if made_for and made_for != _ai_extra_photo_normalize_url(source_url):
                raise RuntimeError(
                    "AI বাড়তি ছবিগুলো অন্য প্রোডাক্ট লিংকের জন্য তৈরি — "
                    "এই লিংকের জন্য আবার তৈরি করুন।")
        paths.append(path)
    return paths


def _load_ai_extra_photo_images(raw, source_url=None):
    """Kept AI photos as PIL images for the gallery pool."""
    images = []
    for path in _resolve_ai_extra_photo_paths(raw, source_url):
        try:
            with Image.open(path) as opened:
                image = ImageOps.exif_transpose(opened).convert("RGB")
                image.thumbnail((1400, 1400), Image.Resampling.LANCZOS)
                images.append(image.copy())
        except Exception:
            raise RuntimeError(
                "AI বাড়তি ছবিটি পড়া যায়নি — আবার তৈরি করুন।")
    return images


def _ai_extra_photo_prompts(title=""):
    """The three fixed shots. Every prompt insists on the same
    product identity and forbids invented text/watermarks."""
    title = clean(str(title or "the supplied product"))[:160]
    identity = (
        "Use the supplied product photo as the strict identity "
        "reference. Show the SAME product: identical shape, "
        "proportions, colour, materials, controls, transparent "
        "parts, logo and visible construction. Do not redesign, "
        "duplicate, stretch or invent parts of the product, and do "
        "not invent accessories, certifications, claims or prices. "
        "Preserve any genuine logo or printed label exactly as in "
        "the reference. No text, typography, captions, subtitles, "
        "watermark, border, UI or graphic badges anywhere. "
        "Photorealistic, one coherent real camera-style photograph, "
        "not a collage or grid. Vertical portrait composition. "
        "Product title for context only: " + title + ". "
    )
    return [
        identity + (
            "Shot 1: the same product from a clearly different "
            "three-quarter angle on a clean, bright studio "
            "background with soft commercial lighting, product "
            "large and fully visible."),
        identity + (
            "Shot 2: the same product in a realistic home setting "
            "that fits the product (a kitchen counter for a kitchen "
            "product), natural daylight, a few believable everyday "
            "items nearby, no people and no hands."),
        identity + (
            "Shot 3: a close-up detail photograph of the same "
            "product showing its material, texture and main "
            "working part, shallow depth of field, soft light."),
    ]


def _ai_extra_photo_key():
    _load_app_env()
    return (os.getenv("GEMINI_API_KEY") or "").strip()


def _generate_ai_extra_photo(reference_image, prompt, output_path):
    """One Gemini image-editing call: reference photo + prompt in,
    one validated JPEG out. Raises Bangla RuntimeErrors; the key
    travels in the x-goog-api-key header, never in the URL."""
    import base64
    import io

    key = _ai_extra_photo_key()
    if not key:
        raise RuntimeError(
            "Gemini API key বসানো নেই — API সেটিংস পেজে "
            "“Gemini API Key (AI দৃশ্য ও বাড়তি ছবি)” ঘরে key বসিয়ে "
            "আবার চেষ্টা করুন। key ছাড়াও ভিডিও তৈরি হবে, শুধু "
            "AI বাড়তি ছবি হবে না।")
    if reference_image is None:
        raise RuntimeError("AI ছবির জন্য প্রোডাক্টের ছবি পাওয়া যায়নি।")
    model = (os.getenv("AI_EXTRA_PHOTOS_MODEL")
             or AI_EXTRA_PHOTO_MODEL_DEFAULT).strip()
    image = ImageOps.exif_transpose(reference_image).convert("RGB")
    image.thumbnail((1200, 1200), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=88, optimize=True)
    url = ("https://generativelanguage.googleapis.com/v1beta/models/"
           + model + ":generateContent")
    try:
        response = requests.post(
            url,
            headers={"x-goog-api-key": key,
                     "Content-Type": "application/json"},
            json={
                "contents": [{"parts": [
                    {"text": prompt},
                    {"inline_data": {
                        "mime_type": "image/jpeg",
                        "data": base64.b64encode(
                            buffer.getvalue()).decode("ascii")}},
                ]}],
                "generationConfig": {
                    "responseModalities": ["TEXT", "IMAGE"]},
            },
            timeout=int(os.getenv("AI_EXTRA_PHOTOS_TIMEOUT", "90")),
        )
    except requests.RequestException as exc:
        raise RuntimeError(
            "AI ছবির সার্ভারে পৌঁছানো যায়নি — ইন্টারনেট দেখে "
            "আবার চেষ্টা করুন। (" + type(exc).__name__ + ")")
    status = int(getattr(response, "status_code", 0) or 0)
    if status == 429:
        raise RuntimeError(
            "Gemini-এর আজকের সীমা (quota) শেষ হয়ে গেছে — পরে "
            "আবার চেষ্টা করুন। AI ছবি ছাড়াও ভিডিও তৈরি হবে।")
    if status in (400, 401, 403):
        raise RuntimeError(
            "Gemini API key গ্রহণ করেনি — API সেটিংসে key ঠিক "
            "আছে কিনা দেখুন। (HTTP " + str(status) + ")")
    if status >= 400:
        detail = _api_quota_clean_error(
            getattr(response, "text", "") or "")
        raise RuntimeError(
            "AI ছবি তৈরি হয়নি (HTTP " + str(status) + ")"
            + (": " + detail if detail else "")
            + " — আবার চেষ্টা করুন।")
    try:
        data = response.json()
    except Exception:
        raise RuntimeError("AI ছবির উত্তর পড়া যায়নি — আবার চেষ্টা করুন।")
    payload = None
    candidates = data.get("candidates") or []
    parts = []
    if candidates and isinstance(candidates[0], dict):
        parts = (candidates[0].get("content") or {}).get("parts") or []
    for part in parts:
        if not isinstance(part, dict):
            continue
        inline = part.get("inline_data") or part.get("inlineData") or {}
        mime = str(inline.get("mime_type")
                   or inline.get("mimeType") or "")
        if inline.get("data") and mime.startswith("image/"):
            try:
                payload = base64.b64decode(inline["data"], validate=True)
            except Exception:
                payload = None
            break
    if not payload:
        raise RuntimeError(
            "AI কোনো ছবি ফেরত দেয়নি — আবার চেষ্টা করুন।")
    if len(payload) > AI_EXTRA_PHOTO_MAX_BYTES:
        raise RuntimeError("AI ছবিটি অস্বাভাবিক বড় — আবার চেষ্টা করুন।")
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp.jpg")
    try:
        temp.write_bytes(payload)
        with Image.open(temp) as generated:
            generated = ImageOps.exif_transpose(generated).convert("RGB")
            if generated.width < 256 or generated.height < 256:
                raise RuntimeError(
                    "AI ছবিটি খুব ছোট এসেছে — আবার চেষ্টা করুন।")
            generated.thumbnail((1400, 1400), Image.Resampling.LANCZOS)
            generated.save(target, format="JPEG", quality=90,
                           optimize=True)
    except RuntimeError:
        raise
    except Exception:
        raise RuntimeError(
            "AI ছবিটি আসল ছবি হিসেবে পড়া যায়নি — আবার চেষ্টা করুন।")
    finally:
        try:
            temp.unlink()
        except OSError:
            pass
    return target


def _generate_ai_extra_photos(product, reference_image):
    """Generate the 3 extra photos. Returns (photos, warning):
    photos is a list of {id, path, label}; a partial success keeps
    the photos that worked and warns honestly. Zero success raises
    the first Bangla error."""
    if not _ai_extra_photo_key():
        # Fail fast with the no-key message before any API call.
        _generate_ai_extra_photo(reference_image, "", Path("unused.jpg"))
    prompts = _ai_extra_photo_prompts(
        (product or {}).get("title") if isinstance(product, dict) else "")
    source_url = (product or {}).get("url") if isinstance(product, dict) else ""
    photos, errors = [], []
    for index, prompt in enumerate(prompts):
        photo_id = uuid.uuid4().hex
        target = _ai_photo_dir() / (photo_id + ".jpg")
        try:
            _generate_ai_extra_photo(reference_image, prompt, target)
        except RuntimeError as exc:
            errors.append(str(exc))
            _ai_photo_delete(photo_id)
            continue
        try:
            _ai_photo_meta_path(photo_id).write_text(
                json.dumps({
                    "source_url": str(source_url or ""),
                    "label": AI_EXTRA_PHOTO_LABELS[index],
                    "created_at": time.time(),
                }, ensure_ascii=False),
                encoding="utf-8")
        except OSError:
            pass
        photos.append({"id": photo_id, "path": str(target),
                       "label": AI_EXTRA_PHOTO_LABELS[index]})
    if not photos:
        raise RuntimeError(errors[0] if errors else
                           "AI বাড়তি ছবি তৈরি হয়নি — আবার চেষ্টা করুন।")
    warning = ""
    if errors:
        warning = ("৩টার মধ্যে " + "০১২৩"[len(photos)]
                   + "টা ছবি হয়েছে, বাকিগুলো হয়নি।")
    return photos, warning


def _professional_transition_plan(scene_labels, motions, seed=1, mode="auto",
                                  requested=None, strength="medium"):
    """PROFESSIONAL_TRANSITIONS_V1: per-join transition plan.

    Returns one dict per join: {type, xfade, duration}. Dip-to-black is
    reserved for the joins into PRICE and CTA. Other joins use a short
    fade, a slide in the camera-pan direction, or a zoom transition,
    chosen deterministically from the variation seed. Legacy requests
    map onto the professional set ("crossfade" -> fade joins, "dip" ->
    dip joins, "cut" -> fade joins; hard cuts are not used).
    """
    labels = [str(x or "").strip().upper() for x in (scene_labels or [])]
    motions = list(motions or [])
    rng = random.Random(int(seed or 1) ^ 0x5EED)
    requested = str(requested or "").strip().lower()
    slide_for = {
        "pan_left": "slideleft", "zoom_in_pan_left": "slideleft",
        "diag_down_left": "slideleft",
        "pan_right": "slideright", "zoom_in_pan_right": "slideright",
        "diag_up_right": "slideright", "orbit_360": "slideright",
        "pan_up": "slideup", "pan_down": "slidedown",
        "sewing_demo": "slidedown",
    }
    zoom_motions = {"camera_push", "zoom_in_fast", "zoom_in_slow",
                    "zoom_in_pan_left", "zoom_in_pan_right", "default",
                    "hand_interaction"}
    # ANTI_REUSE_V2: join durations jitter inside the professional
    # 0.35-0.50s window; smooth slides join the rotation. Variation
    # Off (mode != auto) keeps the previous fixed durations.
    _strength = _variation_strength(strength)
    _dur_lo, _dur_hi = {"light": (0.40, 0.48), "medium": (0.36, 0.50),
                        "strong": (0.35, 0.50)}[_strength]
    plan = []
    for join in range(max(0, len(labels) - 1)):
        incoming = labels[join + 1]
        outgoing_motion = motions[join] if join < len(motions) else "default"
        incoming_motion = motions[join + 1] if join + 1 < len(motions) else "default"
        if (incoming in ("PRICE", "CTA") and labels[join] != incoming) or requested == "dip":
            kind, xfade, duration = "dip_black", "fadeblack", 0.42
        elif requested == "crossfade" or requested == "cut":
            kind, xfade, duration = "fade", "fade", 0.45
        elif outgoing_motion in slide_for and rng.random() < 0.72:
            kind, xfade, duration = "slide", slide_for[outgoing_motion], 0.42
            if mode == "auto" and rng.random() < 0.35:
                xfade = "smooth" + xfade[len("slide"):]
        elif (outgoing_motion in zoom_motions
              and incoming_motion in zoom_motions and rng.random() < 0.55):
            kind, xfade, duration = "zoom", "zoomin", 0.45
        else:
            kind, xfade, duration = "fade", "fade", 0.45
        if mode == "auto":
            duration = round(rng.uniform(_dur_lo, _dur_hi), 3)
        plan.append({"type": kind, "xfade": xfade, "duration": duration,
                     "into": incoming})
    return plan



def _effective_scene_motions(scene_count, motion_scenes=None, variation_plan=None):
    """Resolve the motion preset + Motion-Off flag for every scene.

    User per-scene choices (scenes 1-4) and explicit Motion Off are
    honoured. Variation Auto supplies adjacent-distinct presets. The
    CTA/end-card scene (no user preset) gets a slow push-in that never
    repeats scene 4's movement.
    """
    plan = variation_plan if isinstance(variation_plan, dict) else {}
    # MOTION_TOGGLE_V1: tick OFF stills every scene, CTA included, and
    # wins over per-scene presets and Variation Auto alike.
    if plan.get("motion_enabled") is False:
        _count = max(0, int(scene_count or 0))
        return ["static"] * _count, [True] * _count
    auto_motions = plan.get("motions") if plan.get("mode") == "auto" else None
    presets, off_flags = [], []
    for i in range(max(0, int(scene_count or 0))):
        raw = "default"
        if (isinstance(motion_scenes, list) and i < 4
                and i < len(motion_scenes)
                and isinstance(motion_scenes[i], dict)):
            raw = str(motion_scenes[i].get("preset") or "default").strip().lower()
        off = raw == "off"
        if auto_motions and i < 4 and not off:
            preset = auto_motions[i]
        elif i >= 4:
            preset = "camera_push"
        elif raw == "auto":
            # MOTION_AUTO_DEFAULT_V1: the untouched form sends "auto" —
            # variation picks above; with variation off it is the gentle
            # default zoom, never a still photo.
            preset = "default"
        else:
            preset = raw
        if preset == "off":
            preset = "static"
        if preset not in _KEN_BURNS_PRESETS:
            preset = "default"
        if i >= 4 and presets and preset == presets[-1]:
            preset = "zoom_in_slow" if presets[-1] != "zoom_in_slow" else "camera_push"
        presets.append(preset)
        off_flags.append(off)
    return presets, off_flags


def _visual_motion_plan(visual_plan, scene_for_visual, scene_presets,
                        scene_motion_off, motion_enabled=True):
    """Motion preset for every rendered visual (sub-scene photos too).

    The first photo of a scene uses the scene preset; later photos in
    the same scene rotate through other moving presets so consecutive
    photos never move identically. Motion-Off scenes stay still, the
    supplier clip is static (it already moves), and with the motion
    tick OFF every photo is static — including the photo after a clip,
    which must not be "fixed" back into moving.
    """
    rotation = ["zoom_in_slow", "pan_left", "camera_push",
                "pan_right", "zoom_in_pan_left", "pan_up",
                "zoom_in_pan_right", "pan_down"]
    motions = []
    for i in range(len(visual_plan or [])):
        scene_i = scene_for_visual[i]
        if (not motion_enabled or scene_motion_off[scene_i] or i == 0
                or scene_for_visual[i - 1] != scene_i):
            motions.append(scene_presets[scene_i]
                           if motion_enabled else "static")
        else:
            prev = motions[-1]
            motions.append(next(
                (m for m in rotation
                 if m != prev and m != scene_presets[scene_i]),
                "zoom_in_slow"))
    for ci, (kind, _asset) in enumerate(visual_plan or []):
        if kind != "clip":
            continue
        motions[ci] = "static"
        if (motion_enabled and 0 < ci < len(visual_plan) - 1
                and motions[ci + 1] == motions[ci - 1]):
            motions[ci + 1] = next(
                (m for m in rotation if m != motions[ci - 1]),
                "zoom_in_slow")
    return motions


def _collect_bgm_tracks():
    """User-provided BGM only. Legacy single files first (today's behaviour),
    then every track in assets/bgm/ (sorted). No bundled music exists in the
    repo — nothing copyrighted is ever mixed in by default."""
    assets_dir = Path(__file__).resolve().parent / "assets"
    tracks = []
    # BGM_FORMATS_V1: .m4a (YouTube downloads) and .ogg are accepted too —
    # ffmpeg decodes both natively and the mix chain resamples to 44.1k
    # stereo, so they work as-is. Before this, an .m4a was silently skipped.
    for name in ("background.mp3", "background.wav", "background.m4a",
                 "background.ogg", "music.mp3", "music.wav", "music.m4a",
                 "music.ogg"):
        p = assets_dir / name
        if p.is_file():
            tracks.append(str(p))
    bgm_dir = assets_dir / "bgm"
    if bgm_dir.is_dir():
        for p in sorted(bgm_dir.iterdir()):
            if p.is_file() and p.suffix.lower() in (".mp3", ".wav", ".m4a", ".ogg") and str(p) not in tracks:
                tracks.append(str(p))
    return tracks


def _motion_enabled_value(raw):
    """MOTION_TOGGLE_V1: donal's tick mark for scene motion.

    Missing/None means ON (old API clients and old posts keep today's
    motion); only an explicit off value stills every photo.
    """
    if raw is None:
        return True
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "on", "true", "yes")
    return bool(raw)


def _form_motion_enabled(form):
    """Plain-form tick: the pages send a hidden "off" plus the checkbox
    "on", so an unchecked tick is explicit. A form with no field at all
    (old cached page / old post) keeps motion ON."""
    values = form.getlist("motion_enabled") if hasattr(form, "getlist") else []
    if not values:
        return True
    return "on" in values



# PRODUCT_VIDEO_COUNT_V1: donal counts how many videos he has made
# per product, and no variation combination may repeat for the same
# product. Local state only (.product_video_counts.json, gitignored,
# chmod 600): per product key -> count + used combinations (seed +
# signature + variation number). A new auto render reserves a
# combination not used before for that product; when combinations
# exhaust, the least-recently-used one is reused. An explicitly
# entered seed is always honoured (reproducibility) but still
# counted and recorded. Failed renders release their reservation.
_PRODUCT_VIDEO_FILE = BASE / ".product_video_counts.json"
_PRODUCT_VIDEO_LOCK = threading.Lock()
_PRODUCT_RESERVATION_TTL = 2 * 3600


def _product_video_key(url):
    """Stable per-product key from its URL (host + path, no query)."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
    except Exception:
        return raw.lower().rstrip("/")
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = re.sub(r"/+", "/", parsed.path or "/").rstrip("/").lower()
    return (host + path) if host else path


def _load_product_video_store():
    try:
        data = json.loads(_PRODUCT_VIDEO_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _save_product_video_store(store):
    try:
        tmp = _PRODUCT_VIDEO_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(store, ensure_ascii=False),
                       encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(_PRODUCT_VIDEO_FILE)
    except Exception as exc:
        print("WARNING: product video count could not be saved:",
              str(exc)[:150])


def _product_video_info(url):
    """{count, next_number, title} for one product URL."""
    key = _product_video_key(url)
    if not key:
        return {"count": 0, "next_number": 1, "title": ""}
    with _PRODUCT_VIDEO_LOCK:
        entry = _load_product_video_store().get(key) or {}
    count = int(entry.get("count") or 0)
    return {"count": count, "next_number": count + 1,
            "title": str(entry.get("title") or "")}


def _product_video_counts():
    """All products with counts, most videos first (library page)."""
    with _PRODUCT_VIDEO_LOCK:
        store = _load_product_video_store()
    rows = []
    for key, entry in store.items():
        if not isinstance(entry, dict):
            continue
        rows.append({
            "key": key, "url": str(entry.get("url") or ""),
            "title": str(entry.get("title") or ""),
            "count": int(entry.get("count") or 0),
            "updated_at": float(entry.get("updated_at") or 0),
        })
    rows.sort(key=lambda r: (-r["count"], -r["updated_at"]))
    return rows


def _reserve_product_variation(product, variation_req, bgm_tracks=None,
                               candidate_seeds=None):
    """Resolve the plan + reserve its combination for this product.

    Auto mode without an explicit seed picks a seed whose visible
    combination was never used for this product (least-recently-used
    when exhausted). Returns the plan with variation_number set.
    No product URL = plain resolve, no counting."""
    req = dict(variation_req) if isinstance(variation_req, dict) else {}
    url = str((product or {}).get("url") or "") if isinstance(product, dict) else ""
    key = _product_video_key(url)
    if not key:
        return _resolve_variation(req, bgm_tracks=bgm_tracks)
    explicit_seed = req.get("seed") not in (None, "")
    mode = str(req.get("mode") or "auto").strip().lower()
    with _PRODUCT_VIDEO_LOCK:
        store = _load_product_video_store()
        entry = store.get(key) or {"url": url, "title": "", "count": 0,
                                   "used": []}
        used = [u for u in (entry.get("used") or [])
                if isinstance(u, dict)]
        now = time.time()
        # Stale reservations (render died) free their combination.
        used = [u for u in used
                if not (u.get("status") == "reserved"
                        and now - float(u.get("at") or 0)
                        > _PRODUCT_RESERVATION_TTL)]
        if mode == "auto" and not explicit_seed:
            used_sigs = [str(u.get("signature") or "") for u in used]
            if candidate_seeds is None:
                _sys = random.SystemRandom()
                candidate_seeds = [_sys.randint(1, 999999)
                                   for _ in range(200)]
            plan = None
            fallback = None  # (last_used_index, plan)
            for cand in candidate_seeds:
                cand_req = dict(req, seed=int(cand))
                cand_plan = _resolve_variation(
                    cand_req, bgm_tracks=bgm_tracks)
                sig = _variation_signature(cand_plan)
                if sig not in used_sigs:
                    plan = cand_plan
                    break
                last_idx = max(i for i, s in enumerate(used_sigs)
                               if s == sig)
                if fallback is None or last_idx < fallback[0]:
                    fallback = (last_idx, cand_plan)
            if plan is None:
                plan = fallback[1] if fallback else _resolve_variation(
                    req, bgm_tracks=bgm_tracks)
        else:
            plan = _resolve_variation(req, bgm_tracks=bgm_tracks)
        number = max([int(entry.get("count") or 0)]
                     + [int(u.get("number") or 0) for u in used]) + 1
        used.append({
            "seed": plan.get("seed"),
            "signature": _variation_signature(plan),
            "number": number, "status": "reserved", "at": now,
            "strength": plan.get("strength", "medium"),
            "grade": (plan.get("grade") or {}).get("name", ""),
        })
        entry["used"] = used[-500:]
        entry["url"] = url
        title = str((product or {}).get("title") or "").strip()
        if title:
            entry["title"] = title[:180]
        entry["updated_at"] = now
        store[key] = entry
        _save_product_video_store(store)
    plan["variation_number"] = number
    plan["product_key"] = key
    plan["product_count_before"] = number - 1
    return plan


def _finish_product_variation(plan, success):
    """Confirm (count++) or release a reserved combination."""
    if not isinstance(plan, dict):
        return
    key = plan.get("product_key")
    number = plan.get("variation_number")
    if not key or not number:
        return
    with _PRODUCT_VIDEO_LOCK:
        store = _load_product_video_store()
        entry = store.get(key)
        if not isinstance(entry, dict):
            return
        used = []
        for u in entry.get("used") or []:
            if (isinstance(u, dict) and u.get("number") == number
                    and u.get("status") == "reserved"):
                if success:
                    u = dict(u, status="done", at=time.time())
                    used.append(u)
                # failed: reservation dropped, number may be reused
                continue
            used.append(u)
        entry["used"] = used
        entry["count"] = sum(1 for u in used
                             if isinstance(u, dict)
                             and u.get("status") == "done")
        entry["updated_at"] = time.time()
        store[key] = entry
        _save_product_video_store(store)
        if success:
            plan["product_video_count"] = entry["count"]


def _resolve_variation(variation=None, bgm_tracks=None):
    """Resolve a variation request into a full deterministic plan.

    variation may be None (auto, random seed) or a dict with mode/seed/toggles.
    Optional explicit overrides (transition/motions) are honoured when
    valid — used by tests; the UI does not send them.
    """
    req = variation if isinstance(variation, dict) else {}
    mode = str(req.get("mode") or "auto").strip().lower()
    if mode not in ("auto", "off"):
        mode = "auto"
    seed = req.get("seed")
    try:
        seed = int(seed) if seed not in (None, "") else None
    except (TypeError, ValueError):
        seed = None
    if seed is None:
        seed = random.SystemRandom().randint(1, 999999)
    seed = max(1, min(999999999, int(seed)))
    vary_voice = bool(req.get("vary_voice"))
    vary_bgm = bool(req.get("vary_bgm"))
    strength = _variation_strength(req.get("strength"))
    frame_fill = str(req.get("frame_fill") or "blur").strip().lower()
    if frame_fill not in FRAME_FILL_VARIANTS:
        frame_fill = "blur"
    photo_interval = _clamp_photo_interval(req.get("photo_interval"))
    # BGM_TOGGLE_V1: explicit music on/off. Missing key (old API clients)
    # means ON — only an explicit off turns the music off.
    _bgm_enabled = req.get("bgm_enabled", True)
    if _bgm_enabled is None:
        _bgm_enabled = True
    elif isinstance(_bgm_enabled, str):
        _bgm_enabled = _bgm_enabled.strip().lower() in ("1", "on", "true", "yes")
    else:
        _bgm_enabled = bool(_bgm_enabled)
    # SUBTITLES_WORD_BY_WORD_V1: same contract — missing key means ON.
    _subtitles_enabled = req.get("subtitles_enabled", True)
    if _subtitles_enabled is None:
        _subtitles_enabled = True
    elif isinstance(_subtitles_enabled, str):
        _subtitles_enabled = _subtitles_enabled.strip().lower() in ("1", "on", "true", "yes")
    else:
        _subtitles_enabled = bool(_subtitles_enabled)
    # MOTION_TOGGLE_V1: tick ON = today's motion; tick OFF = every photo
    # still (transitions between photos are separate and stay).
    _motion_enabled = _motion_enabled_value(req.get("motion_enabled", True))
    if mode == "off":
        # BGM_OFF_FIX_V1: Off means "my own motion settings only" — it must
        # NOT drop the music. The track is still picked (first track, never
        # varied), so BGM no longer depends on the variation mode.
        _off_tracks = list(bgm_tracks or [])
        _off_bgm = _off_tracks[0] if (_bgm_enabled and _off_tracks) else None
        return {
            "mode": "off", "seed": seed,
            "motions": None,
            "transition": "professional", "caption_anim": "slide",
            "frame_fill": frame_fill, "photo_interval": photo_interval,
            "zoom_jitter": 1.0, "pan_jitter": [0.0, 0.0, 0.0, 0.0],
            "edge_voice": None, "gemini_voice": None,
            "bgm": _off_bgm, "bgm_varied": False,
            "bgm_name": Path(_off_bgm).name if _off_bgm else None,
            "bgm_enabled": _bgm_enabled,
            "subtitles_enabled": _subtitles_enabled,
            "motion_enabled": _motion_enabled,
            "vary_voice": False, "vary_bgm": False,
            "strength": strength,
            **_neutral_variation_style(),
        }
    rng = random.Random(seed)
    _scale = _STRENGTH_SCALE[strength]
    # Adjacent scenes never move identically in Auto mode; the static
    # preset is also excluded so every scene keeps slow camera motion.
    _auto_motions = [m for m in VARIATION_MOTION_PRESETS if m != "static"]
    motions = []
    for _ in range(4):
        _choices = [m for m in _auto_motions if not motions or m != motions[-1]]
        motions.append(rng.choice(_choices))
    plan = {
        "mode": "auto", "seed": seed,
        "motions": motions,
        "transition": "professional", "frame_fill": frame_fill,
        "photo_interval": photo_interval,
        "caption_anim": rng.choice(["slide", "fade"]),
        "zoom_jitter": round(rng.uniform(1 - 0.15 * _scale,
                                         1 + 0.15 * _scale), 3),
        "pan_jitter": [round(rng.uniform(-0.08 * _scale, 0.08 * _scale), 3)
                       for _ in range(4)],
        "strength": strength,
        "edge_voice": rng.choice(["female", "male"]) if vary_voice else None,
        "gemini_voice": rng.choice(VARIATION_GEMINI_VOICES) if vary_voice else None,
        "bgm": None, "bgm_varied": False,
        "bgm_name": None, "bgm_enabled": _bgm_enabled,
        "subtitles_enabled": _subtitles_enabled,
        "motion_enabled": _motion_enabled,
        "vary_voice": vary_voice, "vary_bgm": vary_bgm,
    }
    # ANTI_REUSE_V2 style dimensions (seed-driven, strength-scaled).
    _grade_name = rng.choices(
        list(VARIATION_GRADES),
        weights=[18, 18, 16, 18, 18, 12])[0]
    plan["grade"] = _grade_params(_grade_name, strength)
    _dark_prob = {"light": 0.0, "medium": 0.15, "strong": 0.30}[strength]
    if frame_fill == "blur" and rng.random() < _dark_prob:
        plan["frame_fill"] = "dark"
    _tint = list(rng.choice(_FILL_TINTS))
    _tint[3] = round(_tint[3] * _scale)
    plan["fill_style"] = {
        "blur_factor": round(rng.uniform(0.030, 0.048), 4),
        "brightness": round(rng.uniform(0.58 - 0.10 * _scale,
                                        0.58 + 0.10 * _scale), 3),
        "saturation": round(rng.uniform(0.88 - 0.14 * _scale,
                                        0.88 + 0.10 * _scale), 3),
        "tint": _tint,
    }
    _hl_name, _hl_rgb = rng.choice(SUBTITLE_HIGHLIGHTS)
    plan["subtitle_style"] = {
        "highlight": _hl_name, "highlight_rgb": list(_hl_rgb),
        "size_factor": round(rng.uniform(1 - 0.07 * _scale,
                                         1 + 0.10 * _scale), 3),
        "bottom_offset_frac": round(
            rng.uniform(-0.004, 0.020) * _scale, 4),
        "stroke_factor": round(rng.uniform(1 - 0.18 * _scale,
                                           1 + 0.25 * _scale), 3),
        "shadow_alpha": int(max(120, min(220,
                                         170 + rng.uniform(-35, 35) * _scale))),
    }
    plan["logo_style"] = {
        "corner": "tr" if rng.random() < 0.35 else "tl",
        "size_factor": round(rng.uniform(1 - 0.14 * _scale,
                                         1 + 0.18 * _scale), 3),
        "opacity": round(rng.uniform(1 - 0.16 * _scale, 1.0), 3),
        "inset_factor": round(rng.uniform(0.8, 1.5), 3),
    }
    plan["hook_framing"] = _visual_framing(seed, 0, strength, "auto")
    plan["motion_easing"] = [
        rng.choices(["linear", "ease_out", "ease_in"],
                    weights=[45, 35, 20])[0] for _ in range(4)]
    _interval_factor = rng.uniform(1 - 0.15 * _scale, 1 + 0.15 * _scale)
    plan["photo_interval_effective"] = round(
        _clamp_photo_interval(photo_interval * _interval_factor), 3)
    plan["bgm_offset_seconds"] = round(rng.uniform(0, 20), 2)
    plan["bgm_level_factor"] = round(
        rng.uniform(1 - 0.16 * _scale, 1 + 0.20 * _scale), 3)
    if vary_voice:
        plan["voice_rate"] = f"{rng.choice([-16, -14, -12, -10, -8, -6, -4]):+d}%"
        plan["voice_pitch"] = f"{rng.choice([-4, -2, 0, 2, 4]):+d}Hz"
    else:
        plan["voice_rate"] = "-10%"
        plan["voice_pitch"] = "+0Hz"
    if req.get("transition") in VARIATION_TRANSITIONS:
        plan["transition"] = req["transition"]
    if (
        isinstance(req.get("motions"), list) and len(req["motions"]) == 4
        and all(m in VARIATION_MOTION_PRESETS for m in req["motions"])
    ):
        plan["motions"] = list(req["motions"])
    if not _motion_enabled:
        # MOTION_TOGGLE_V1: the tick wins over Variation Auto and over any
        # explicit motion override — no zoom/pan anywhere, no jitter.
        plan["motions"] = ["static"] * 4
        plan["zoom_jitter"] = 1.0
        plan["pan_jitter"] = [0.0, 0.0, 0.0, 0.0]
        plan["motion_easing"] = ["linear"] * 4
    tracks = list(bgm_tracks or [])
    if tracks and _bgm_enabled:
        if vary_bgm and len(tracks) > 1:
            plan["bgm"] = tracks[rng.randrange(len(tracks))]
            plan["bgm_varied"] = True
        else:
            plan["bgm"] = tracks[0]
        plan["bgm_name"] = Path(plan["bgm"]).name
    return plan


def _parse_variation_request(raw):
    """Validate a variation request from the API / form. Returns a small dict
    that _resolve_variation() turns into the full plan."""
    if not isinstance(raw, dict):
        return {"mode": "auto", "photo_interval": 3.0,
                "motion_enabled": True, "strength": "medium"}
    mode = str(raw.get("mode") or "auto").strip().lower()
    if mode not in ("auto", "off"):
        mode = "auto"
    seed = raw.get("seed")
    try:
        seed = int(seed) if seed not in (None, "") else None
    except (TypeError, ValueError):
        seed = None
    if seed is not None:
        seed = max(1, min(999999999, seed))
    # BGM_TOGGLE_V1: missing key means ON (old API clients keep music).
    _bgm_raw = raw.get("bgm_enabled", None)
    if _bgm_raw is None:
        bgm_enabled = True
    elif isinstance(_bgm_raw, str):
        bgm_enabled = _bgm_raw.strip().lower() in ("1", "on", "true", "yes")
    else:
        bgm_enabled = bool(_bgm_raw)
    # SUBTITLES_WORD_BY_WORD_V1: missing key means ON.
    _sub_raw = raw.get("subtitles_enabled", None)
    if _sub_raw is None:
        subtitles_enabled = True
    elif isinstance(_sub_raw, str):
        subtitles_enabled = _sub_raw.strip().lower() in ("1", "on", "true", "yes")
    else:
        subtitles_enabled = bool(_sub_raw)
    # MOTION_TOGGLE_V1: missing key means ON (old posts keep motion).
    motion_enabled = _motion_enabled_value(raw.get("motion_enabled", None))
    frame_fill = str(raw.get("frame_fill") or "blur").strip().lower()
    if frame_fill not in FRAME_FILL_VARIANTS:
        frame_fill = "blur"
    photo_interval = _clamp_photo_interval(raw.get("photo_interval"))
    transition = str(raw.get("transition") or "professional").strip().lower()
    if transition not in VARIATION_TRANSITIONS:
        transition = "professional"
    return {
        "mode": mode, "seed": seed,
        "strength": _variation_strength(raw.get("strength")),
        "vary_voice": bool(raw.get("vary_voice")),
        "vary_bgm": bool(raw.get("vary_bgm")),
        "bgm_enabled": bgm_enabled,
        "subtitles_enabled": subtitles_enabled,
        "motion_enabled": motion_enabled,
        "frame_fill": frame_fill,
        "photo_interval": photo_interval,
        "transition": transition,
    }


def _variation_display(plan):
    """One-line Bangla summary of the applied variation, for job pages."""
    if not isinstance(plan, dict):
        return ""
    if plan.get("mode") == "off":
        _txt = f"ভিন্নতা বন্ধ • seed {plan.get('seed')}"
        if plan.get("motion_enabled") is False:
            _txt += " • মোশন বন্ধ"
        return _txt
    motions = plan.get("motions") or []
    if plan.get("motion_enabled") is False:
        motion_txt = "মোশন বন্ধ"
    else:
        motion_txt = " / ".join(
            VARIATION_MOTION_LABELS.get(m, m) for m in motions
        )
    parts = []
    if plan.get("variation_number"):
        parts.append(f"ভিন্নতা নম্বর {plan['variation_number']}")
    parts += [
        f"seed {plan.get('seed')}",
        motion_txt,
        f"ট্রানজিশন: {plan.get('transition', '')}",
    ]
    _grade = (plan.get("grade") or {}).get("name")
    if _grade:
        parts.append("রঙ: " + VARIATION_GRADE_LABELS.get(_grade, _grade))
    if plan.get("vary_voice"):
        parts.append("ভয়েস বদলেছে")
    if plan.get("bgm_varied") and plan.get("bgm"):
        parts.append(f"BGM: {Path(plan['bgm']).name}")
    return " • ".join(p for p in parts if p)


def _make_video_render(p, scenes, voice_provider="auto", visual_prompt="", motion_scenes=None, visual_directions=None, video_size=None, edge_voice=None, variation=None, supplier_clip=None, supplier_clip_placement="details", ai_extra_photos=None):
    """Render a phone-first animated ad with synced Bangla narration and optional licensed BGM."""
    if not shutil.which("ffmpeg"):
        raise RuntimeError("FFmpeg ইনস্টল নেই। MP4 তৈরির জন্য FFmpeg ইনস্টল করুন।")
    if not scenes:
        raise RuntimeError("ভিডিওর জন্য কোনো scene/script পাওয়া যায়নি।")
    try:
        import edge_tts  # noqa: F401
    except Exception:
        # EDGE_TTS_GUARD_V1: check what is actually usable — if edge-tts
        # is missing AND no Gemini voice key is configured, no voice can
        # be made at all.
        _other_voice_ready = any(
            (os.getenv(_key) or "").strip()
            for _key in GEMINI_VOICE_KEY_ENVS
        )
        if not _other_voice_ready:
            raise RuntimeError(
                "edge-tts পাওয়া যায়নি এবং অন্য কোনো ভয়েস API key-ও বসানো নেই। "
                "সার্ভার বন্ধ করে ./run.sh চালিয়ে dependencies ইনস্টল করুন।"
            )

    job = str(time.time_ns())
    work = OUT / ("ad_render_" + job)
    work.mkdir(parents=True, exist_ok=True)
    # VIDEO_SIZE_PRESETS_V1: one named size per surface; the scene canvas
    # uses the same aspect ratio so the final ffmpeg scale does not crop.
    target_w, target_h, canvas_w, canvas_h, aspect, resolution = _resolve_video_size(video_size)
    try: fps = int(os.getenv("VIDEO_FPS") or "24")
    except ValueError: fps = 24
    if fps not in (24, 30): fps = 24
    W, H = canvas_w, canvas_h
    # GALLERY_ALL_PHOTOS_V1: collect every gallery photo — donal asked
    # for all of them ("15 ta photo ase... unlimited"), no small cap.
    # Pacing (how many fit) is decided later by _gallery_visual_plan.
    product_images = _download_ad_product_images(p, work)
    # STABLE_PRODUCT_IMAGE_ORDER_V1:
    # Preserve the scraper's ranked order so the primary product image
    # remains first; never randomly select a gallery collage as the hero.
    if not product_images:
        raise RuntimeError(
            "পণ্যের আসল ছবি ডাউনলোড করা যায়নি। Product URL বা image access পরীক্ষা করুন; "
            "ভুল abstract placeholder ভিডিও তৈরি করা বন্ধ রাখা হয়েছে।"
        )
    product_img = product_images[0]
    # AI_EXTRA_PHOTOS_V1: kept AI extra photos join the gallery pool
    # (after the real gallery, hero stays the real first photo), so
    # shuffle/cycling/photo-interval treat them like gallery photos.
    # None/empty = exactly the previous output.
    if ai_extra_photos:
        _ai_extra_images = _load_ai_extra_photo_images(
            ai_extra_photos, source_url=p.get("url"))
        if _ai_extra_images:
            product_images = product_images + _ai_extra_images
            print(f"[AI-EXTRA-PHOTOS] kept={len(_ai_extra_images)} "
                  f"gallery_pool={len(product_images)}", flush=True)
    scenes = list(scenes)

    # GLOBAL_AND_SCENE_VISUAL_DIRECTIONS_V1
    visual_directions = visual_directions if isinstance(visual_directions, dict) else {}
    global_visual_direction = clean(str(
        visual_directions.get("global") or visual_prompt or ""
    ))[:1200]
    raw_scene_directions = visual_directions.get("scenes")
    scene_visual_directions = []
    for visual_index in range(5):
        item = (
            raw_scene_directions[visual_index]
            if isinstance(raw_scene_directions, list)
            and visual_index < len(raw_scene_directions)
            else {}
        )
        if not isinstance(item, dict):
            item = {}
        scene_visual_directions.append(
            clean(str(item.get("prompt") or ""))[:800]
        )

    def _visual_direction_for_scene(scene_index):
        parts = []
        if global_visual_direction:
            parts.append("Global visual direction: " + global_visual_direction)
        if (
            0 <= scene_index < len(scene_visual_directions)
            and scene_visual_directions[scene_index]
        ):
            parts.append(
                f"Scene {scene_index + 1} visual direction: "
                + scene_visual_directions[scene_index]
            )
        return ". ".join(parts)

    # Never generate narration for gallery or punctuation-only scenes.
    scenes = [
        (label, caption)
        for label, caption in scenes
        if str(label).strip().upper() != "GALLERY"
        and re.sub(r"[\s।.!?;:,…\-—]+", "", clean(str(caption or "")))
    ]
    if not scenes:
        raise RuntimeError("ভিডিওর জন্য বৈধ narration scene পাওয়া যায়নি।")

    # VARIATION_V1: resolve the per-render variation plan (seeded, reproducible).
    # PRODUCT_VIDEO_COUNT_V1 + ANTI_REUSE_V2: reserve a combination
    # never used for this product; count it on success.
    _variation_plan = _reserve_product_variation(
        p, variation, bgm_tracks=_collect_bgm_tracks())
    _AD_VIDEO_PROGRESS_LOCAL.variation = _variation_plan
    print(
        f"[VARIATION] mode={_variation_plan['mode']} seed={_variation_plan['seed']} "
        f"motions={_variation_plan.get('motions')} "
        f"transition={_variation_plan.get('transition')}",
        flush=True,
    )
    _eff_edge_voice = _variation_plan.get("edge_voice") or edge_voice
    voice_session = _VoiceSession(
        voice_provider, edge_voice=_eff_edge_voice,
        gemini_voice=_variation_plan.get("gemini_voice"),
        edge_rate=_variation_plan.get("voice_rate", "-10%"),
        edge_pitch=_variation_plan.get("voice_pitch", "+0Hz"),
    )
    clips, voice_files, durations = [], [], []

    # PHASE 1: Generate a single unified master audio track for the entire video
    try:
        _ad_video_progress_current(35, "সম্পূর্ণ মাস্টার ভয়েসওভার একসাথে তৈরি হচ্ছে...")
    except Exception:
        pass

    all_texts = []
    for label, caption in scenes:
        s = clean(str(caption or "")).strip()
        s = _bdt_speech_text_v1(s)
        if s:
            all_texts.append(s)

    combined_text = " ".join(all_texts)
    if not combined_text.strip():
        combined_text = "সেরা পণ্যটি আজই অর্ডার করুন।"

    master_voice = work / "full_narration.mp3"
    full_voice_path = master_voice
    voice = master_voice

    try:
        _ad_video_progress_current(35, "ভয়েসওভার জেনারেট হচ্ছে...")
    except Exception:
        pass

    # SINGLE_MASTER_NARRATION_V1: synthesize the full narration exactly once.
    # Do not concatenate MP3 bytes or synthesize every scene a second time.
    try:
        master_voice.unlink(missing_ok=True)
        voice_session.speak(combined_text, master_voice)

        if not master_voice.is_file() or master_voice.stat().st_size < 1000:
            raise RuntimeError(
                f"Voice provider returned no usable master audio: {master_voice}"
            )

        audio_duration_check = _probe_seconds(master_voice)
        if audio_duration_check <= 0:
            raise RuntimeError(
                f"Master audio has invalid duration: {master_voice}"
            )

        print(
            f"[MASTER-TTS-OK] provider={voice_session.provider} "
            f"bytes={master_voice.stat().st_size} "
            f"duration={audio_duration_check:.2f}s"
        )
    except Exception as exc:
        print(f"[MASTER-TTS-ERROR] {type(exc).__name__}: {exc}")
        raise RuntimeError(
            f"সম্পূর্ণ narration অডিও তৈরি ব্যর্থ: "
            f"{type(exc).__name__}: {str(exc)[:300]}"
        ) from exc

    try:
        _ad_video_progress_current(44, "ভয়েস তৈরি হয়ে গেছে…")
    except Exception:
        pass
    total_duration = _probe_seconds(master_voice)
    if total_duration < 2.0:
        total_duration = max(6.0, len(scenes) * 3.5)

    scene_duration = total_duration / len(scenes) if len(scenes) > 0 else 3.5
    # স্ক্রিপ্ট অনুযায়ী সিনের সময় বাড়ানো বা কমানো হবে (মিনিমাম ২ সেকেন্ড)
    if scene_duration < 2.0:
        scene_duration = 2.0
    for i, (label, caption) in enumerate(scenes):
        voice = master_voice
        voice_files.append(voice)
        durations.append(scene_duration)

    # PREGENERATED_ALTERNATING_PHOTO_PLAN_V2
    # Prepare AI images before rendering any video clips.
    cloudflare_enabled = (
        (os.getenv("CLOUDFLARE_AI_ENABLED") or "0").strip().lower()
        in ("1", "true", "yes", "on")
    )
    gemini_enabled = (
        (os.getenv("AD_AI_SCENE_MODE") or "off").strip().lower()
        == "gemini"
    )

    ai_images = []
    if product_images and (cloudflare_enabled or gemini_enabled):
        try:
            ai_image_limit = int(os.getenv("AD_AI_IMAGE_MAX", "6"))
        except (TypeError, ValueError):
            ai_image_limit = 6
        ai_image_limit = max(0, min(ai_image_limit, 8))
        requested_ai_images = min(
            ai_image_limit,
            (len(scenes) + 1) // 2,
            len(product_images),
        )

        for ai_index in range(requested_ai_images):
            source_scene_index = min(len(scenes) - 1, ai_index * 2)
            label, caption = scenes[source_scene_index]
            reference_image = product_images[ai_index % len(product_images)]
            ai_path = work / f"ai_scene_source_{ai_index:02d}.png"

            try:
                try:
                    _ad_video_progress_current(
                        46 + int(12 * ai_index / max(1, requested_ai_images)),
                        f"AI বিজ্ঞাপনের ছবি তৈরি হচ্ছে: {ai_index + 1}/{requested_ai_images}…",
                    )
                except Exception:
                    pass

                # AI_IMAGE_PROVIDER_FALLBACK_V1:
                # Gemini is only tried when AD_AI_SCENE_MODE=gemini is enabled.
                provider_errors = []
                providers_to_try = []

                if cloudflare_enabled:
                    providers_to_try.append((
                        "Cloudflare",
                        _generate_cloudflare_ad_scene_image_v1,
                    ))
                if gemini_enabled:
                    providers_to_try.append((
                        "Gemini",
                        _generate_gemini_ad_scene_image_v1,
                    ))

                generated_ok = False
                for provider_name, provider_fn in providers_to_try:
                    try:
                        ai_path.unlink(missing_ok=True)
                        ai_scene_visual_direction = _visual_direction_for_scene(source_scene_index)
                        provider_fn(
                            p, label, caption, reference_image, ai_path, ai_index,
                            ai_scene_visual_direction
                        )

                        if not ai_path.is_file() or ai_path.stat().st_size < 400:
                            raise RuntimeError("AI image output is missing or too small.")

                        from PIL import Image
                        with Image.open(ai_path) as generated_image:
                            generated_image.verify()

                        generated_ok = True
                        print(
                            f"[AI-IMAGE-PROVIDER-OK] provider={provider_name} "
                            f"scene={ai_index + 1}/{requested_ai_images}"
                        )
                        break

                    except Exception as provider_exc:
                        ai_path.unlink(missing_ok=True)
                        provider_errors.append(
                            f"{provider_name}: {type(provider_exc).__name__}: "
                            f"{str(provider_exc)[:220]}"
                        )
                        print(
                            f"[AI-IMAGE-PROVIDER-FAILED] provider={provider_name} "
                            f"scene={ai_index + 1}/{requested_ai_images}: "
                            f"{str(provider_exc)[:220]}"
                        )

                if not generated_ok:
                    raise RuntimeError(
                        "; ".join(provider_errors)
                        or "No enabled AI image provider succeeded."
                    )

                if not ai_path.is_file() or ai_path.stat().st_size < 400:
                    raise RuntimeError("AI image output is missing or too small.")

                # Confirm the file really is a readable image.
                from PIL import Image
                with Image.open(ai_path) as generated_image:
                    generated_image.verify()

                ai_images.append(ai_path)
                print(f"AI product scene prepared: {ai_index + 1}/{requested_ai_images}")
            except Exception as ai_exc:
                print(
                    "AI scene generation failed; continuing without this AI image:",
                    str(ai_exc)[:300],
                )

    if not product_images:
        raise RuntimeError(
            "ভিডিওর প্রথম দৃশ্য তৈরির জন্য আসল Product Photo পাওয়া যায়নি।"
        )

    if ai_images:
        # AI scene mode keeps its established alternating original/AI
        # visual plan unchanged.
        visual_plan = []
        ai_pos = 0
        original_pos = 0
        max_visuals = max(10, int(total_duration / 2.5))
        while len(visual_plan) < max_visuals and (
            original_pos < len(product_images) or ai_pos < len(ai_images)
        ):
            if original_pos < len(product_images):
                visual_plan.append(("original", product_images[original_pos]))
                original_pos += 1
            if len(visual_plan) < max_visuals and ai_pos < len(ai_images):
                visual_plan.append(("ai", ai_images[ai_pos]))
                ai_pos += 1
        if len(visual_plan) < len(scenes):
            original_plan = list(visual_plan)
            while len(visual_plan) < len(scenes):
                visual_plan.append(
                    original_plan[len(visual_plan) % len(original_plan)])
    else:
        # GALLERY_ALL_PHOTOS_V1: default photo source is the product
        # gallery — ALL photos distributed over the narration at the
        # _gallery_visual_plan pacing (hero first, CTA holds one photo).
        _gallery_plan = _gallery_visual_plan(
            product_images, durations,
            duration_jitter=(0.18 * _STRENGTH_SCALE[
                _variation_plan.get("strength", "medium")]
                if _variation_plan.get("mode") == "auto" else 0.0),
            photo_interval=_variation_plan.get("photo_interval_effective") or _variation_plan.get("photo_interval", 3.0),
            seed=_variation_plan.get("seed"))
        visual_plan = [("original", image)
                       for image, _scene, _dur in _gallery_plan]
        print(
            f"[GALLERY] photos={len(product_images)} "
            f"shown={len({id(image) for image, _s, _d in _gallery_plan})} "
            f"visuals={len(_gallery_plan)} "
            f"interval={_variation_plan.get('photo_interval', 3.0)}s",
            flush=True,
        )

    # RENDER_PROGRESS_STEPS_V1: real pipeline point — gallery/AI photos
    # are chosen and arranged into the visual plan here.
    try:
        _ad_video_progress_current(55, "ছবি সাজানো হচ্ছে…")
    except Exception:
        pass
    total_visuals = len(visual_plan)
    if ai_images:
        scene_for_visual = [
            min(len(scenes) - 1, (visual_index * len(scenes)) // total_visuals)
            for visual_index in range(total_visuals)
        ]
        visuals_per_scene = [0] * len(scenes)
        for scene_index in scene_for_visual:
            visuals_per_scene[scene_index] += 1
        # VOICE_LOCKED_VISUAL_DURATION_V1: fit visuals within each
        # scene's narration time; never extend beyond narration.
        visual_durations = [0.0] * total_visuals
        for scene_index, visual_count in enumerate(visuals_per_scene):
            if not visual_count:
                continue
            per_visual_duration = durations[scene_index] / visual_count
            for visual_index in [
                    idx for idx, assigned in enumerate(scene_for_visual)
                    if assigned == scene_index]:
                visual_durations[visual_index] = per_visual_duration
    else:
        scene_for_visual = [scene for _image, scene, _dur in _gallery_plan]
        visual_durations = [dur for _image, _scene, dur in _gallery_plan]

    # SUPPLIER_CLIP_V1: insert the supplier's real demo clip (muted;
    # narration + BGM play over it). No clip = exactly today's output.
    _supplier_clip_path = None
    _supplier_clip_info = None
    if supplier_clip:
        _raw_clip = supplier_clip.get("path") if isinstance(
            supplier_clip, dict) else supplier_clip
        _supplier_clip_path = Path(str(_raw_clip))
        _supplier_clip_info = _supplier_clip_probe(_supplier_clip_path)
        if _supplier_clip_info is None:
            raise RuntimeError(
                "সাপ্লায়ার ক্লিপটি পড়া যায়নি — MP4, MOV বা WebM "
                "ভিডিও ক্লিপ আবার দিন।")
        visual_plan, scene_for_visual, visual_durations = \
            _supplier_clip_insert_plan(
                visual_plan, scene_for_visual, visual_durations, scenes,
                str(_supplier_clip_path), supplier_clip_placement,
                photo_interval=_variation_plan.get("photo_interval_effective") or _variation_plan.get("photo_interval", 3.0),
                seed=_variation_plan.get("seed"))
        total_visuals = len(visual_plan)
        print(
            f"[SUPPLIER-CLIP] placement="
            f"{_supplier_clip_placement(supplier_clip_placement)} "
            f"clip={_supplier_clip_info['duration']:.1f}s "
            f"visuals={total_visuals}",
            flush=True,
        )

    # PROFESSIONAL_TRANSITIONS_V1: every join is a short xfade (fade /
    # slide / zoom / dip-to-black). Each clip except the last renders
    # its join duration longer, so the joined video still ends exactly
    # on the narration length and both photos are moving mid-transition.
    _scene_presets, _scene_motion_off = _effective_scene_motions(
        len(scenes), motion_scenes, _variation_plan)
    _visual_labels = [scenes[scene_for_visual[i]][0]
                      for i in range(total_visuals)]
    # Sub-scene photo changes never repeat the previous photo's motion
    # (see _visual_motion_plan). MOTION_TOGGLE_V1: tick OFF = every
    # photo static; the professional transitions below still join them.
    _visual_motions = _visual_motion_plan(
        visual_plan, scene_for_visual, _scene_presets, _scene_motion_off,
        motion_enabled=_variation_plan.get("motion_enabled", True))
    _transition_plan = _professional_transition_plan(
        _visual_labels, _visual_motions,
        seed=_variation_plan.get("seed", 1),
        mode=_variation_plan.get("mode", "auto"),
        requested=_variation_plan.get("transition", "professional"),
        strength=_variation_plan.get("strength", "medium"),
    )
    _render_durations = list(visual_durations)
    _use_crossfade = total_visuals > 1
    if _use_crossfade:
        for _ri, _join in enumerate(_transition_plan):
            _join["duration"] = min(
                _join["duration"],
                max(0.18, min(visual_durations[_ri],
                              visual_durations[_ri + 1]) * 0.35),
            )
            _render_durations[_ri] = visual_durations[_ri] + _join["duration"]
    print(f"[TRANSITIONS] {_transition_plan}", flush=True)

    # PHASE 3: Render every prepared visual while keeping each narration
    # segment in its original order. Long segments can contain multiple
    # separate photos.
    for visual_index, (visual_kind, visual_asset) in enumerate(visual_plan):
        scene_index = scene_for_visual[visual_index]
        label, caption = scenes[scene_index]
        duration = _render_durations[visual_index]

        try:
            _ad_video_progress_current(
                60 + 28 * visual_index / max(1, total_visuals),
                f"ছবি ও দৃশ্য {visual_index + 1}/{total_visuals} তৈরি হচ্ছে…",
            )
        except Exception:
            pass

        # SUPPLIER_CLIP_V1: the clip renders as real moving video in
        # the photo zone (muted, blurred self-fill, logo on top);
        # subtitles are burned over it later like every scene.
        if visual_kind == "clip":
            clip = work / f"visual_{visual_index:03d}.mp4"
            _render_supplier_clip_visual(
                visual_asset, _supplier_clip_info, clip, work,
                visual_index, (W, H), target_w, target_h, duration, fps,
                fill_variant=_variation_plan.get("frame_fill", "blur"),
                grade=_variation_plan.get("grade"),
                fill_style=_variation_plan.get("fill_style"),
                logo_style=_variation_plan.get("logo_style"),
                progress_base=60 + 28 * visual_index / max(1, total_visuals),
                progress_span=28 / max(1, total_visuals),
                progress_stage=f"ছবি ও দৃশ্য {visual_index + 1}/{total_visuals} তৈরি হচ্ছে…")
            clips.append(clip)
            continue

        scene_preset = _visual_motions[visual_index]
        _motion_off = _scene_motion_off[scene_index]

        still = work / f"scene_{visual_index:03d}.png"

        # VARIATION_END_CARD_V1: the last scene is the CTA end card — clean centred
        # layout with his CTA words and the real price pill.
        _render_ad_scene(
            p, scenes, scene_index,
            visual_asset if visual_kind in ("ai", "original") else None,
            still, canvas=(W, H),
            end_card=(scene_index == len(scenes) - 1),
            fill_variant=_variation_plan.get("frame_fill", "blur"),
            grade=_variation_plan.get("grade"),
            framing=_visual_framing(
                _variation_plan.get("seed", 1), visual_index,
                _variation_plan.get("strength", "medium"),
                _variation_plan.get("mode", "auto")),
            fill_style=_variation_plan.get("fill_style"),
            logo_style=_variation_plan.get("logo_style"),
        )

        frame_count = max(1, int(duration * fps))
        # MOTION_PRESET_FIX_V1 / MOTION_PRESET_TO_KEN_BURNS_V1: the scene's Motion Direction preset
        # drives the built-in FFmpeg zoom/pan (see _ken_burns_exprs).
        # VARIATION_V1: Auto mode jitters the zoom speed and pan anchor per
        # render, so the same preset never moves exactly the same way twice.
        # MOTION_OFF_V1: an Off scene gets no jitter at all.
        _pan_jitter = 0.0
        _zoom_jitter = 1.0
        _easing = "linear"
        if (
            _variation_plan.get("mode") == "auto"
            and _variation_plan.get("motion_enabled", True)
            and not _motion_off
        ):
            # ANTI_REUSE_V2: per-visual speed/anchor/easing jitter on
            # top of the per-scene plan. Motion tick OFF or a Motion
            # Off scene stays perfectly still.
            _vrng = random.Random(
                (int(_variation_plan.get("seed", 1)) ^ 0x40710)
                + visual_index * 104729)
            _zoom_jitter = _variation_plan.get("zoom_jitter", 1.0) \
                * _vrng.uniform(0.92, 1.08)
            _base_pan = (_variation_plan.get("pan_jitter")
                         or [0.0, 0.0, 0.0, 0.0])
            _pan_jitter = (_base_pan[scene_index]
                           if 0 <= scene_index < 4 else 0.0) \
                + _vrng.uniform(-0.04, 0.04)
            _easings = _variation_plan.get("motion_easing") or []
            if 0 <= scene_index < len(_easings):
                _easing = _easings[scene_index]
        z_expr, x_expr, y_expr = _ken_burns_exprs(
            scene_preset, frame_count,
            zoom_jitter=_zoom_jitter,
            pan_jitter=_pan_jitter,
            easing=_easing,
        )

        # PROFESSIONAL_TRANSITIONS_V1: no per-clip dip fades — every
        # join is an xfade below, so motion never freezes at a boundary.
        _clip_fades = ""

        # PHOTO_TO_MOTION_KEN_BURNS_V1:
        # Gentle continuous zoom on the real product photograph; no diagonal shine.
        # z/x/y come from the scene's Motion Direction preset (see above).
        zoom_filter = (
            f"zoompan=z='{z_expr}':"
            f"x='{x_expr}':y='{y_expr}':"
            f"d=1:s={target_w}x{target_h}:fps={fps},"
            "eq=contrast=1.03:saturation=1.05"
        )
        base_layer = still.with_name(still.stem + "_base.png")
        overlay_layer = still.with_name(still.stem + "_overlay.png")
        shine_layer = still.with_name(still.stem + "_shine.png")

        # FIX_UNDEFINED_CLIP_PATH_V1
        clip = work / f"visual_{visual_index:03d}.mp4"

        # OVERLAY_SCALE_FIX_V1: the caption overlay PNG is drawn at canvas
        # size (e.g. 720x1280) but the video frame is target size (e.g.
        # 1080x1920). It used to be pasted unscaled at (0,0), so on Reels /
        # square / 4:5 the caption panel floated mid-frame with empty
        # background below it (only 16:9 matched, because canvas == target
        # there). Scale overlay + shine to the target frame first.
        # VARIATION_V1: caption animation — "slide" slides the caption up
        # as it fades in; "fade" only fades it in.
        if _variation_plan.get("caption_anim") == "fade":
            _overlay_slide = 0
        else:
            _overlay_slide = max(0, int(round(28 * target_h / max(1, H))))
        _shine_speed = target_w + 430


        if base_layer.is_file() and overlay_layer.is_file() and shine_layer.is_file():
            graph = (
                f"[0:v]{zoom_filter},format=yuv420p[base];"
                f"[1:v]scale={target_w}:{target_h},setsar=1[shine_in];"
                f"[base][shine_in]overlay=x='-{target_w}+t*{_shine_speed}':y=0:eval=frame:format=auto[shine];"
                f"[2:v]scale={target_w}:{target_h},setsar=1,format=rgba,fade=t=in:st=0:d=0.28:alpha=1[text];"
                f"[shine][text]overlay=x=0:y='if(lt(t\\,0.28)\\,{_overlay_slide}*(1-t/0.28)\\,0)':eval=frame:format=auto{_clip_fades},"
                f"format=yuv420p[v]"
            )
            args = [
                "ffmpeg", "-y",
                "-loop", "1", "-framerate", str(fps), "-i", str(base_layer),
                "-loop", "1", "-framerate", str(fps), "-i", str(shine_layer),
                "-loop", "1", "-framerate", str(fps), "-i", str(overlay_layer),
                "-filter_complex", graph, "-map", "[v]", "-t", f"{duration:.3f}",
                "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                "-pix_fmt", "yuv420p", "-r", str(fps), str(clip),
            ]
        else:
            vf = f"{zoom_filter}{_clip_fades},format=yuv420p"
            args = [
                "ffmpeg", "-y", "-loop", "1", "-framerate", str(fps), "-i", str(still),
                "-vf", vf, "-t", f"{duration:.3f}", "-an",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                "-pix_fmt", "yuv420p", "-r", str(fps), str(clip),
            ]

        result = _ffmpeg_progress_run(
            args, timeout=180,
            base=60 + 28 * visual_index / max(1, total_visuals),
            span=28 / max(1, total_visuals),
            stage=f"ছবি ও দৃশ্য {visual_index + 1}/{total_visuals} তৈরি হচ্ছে…",
            total_seconds=duration)
        if result.returncode:
            raise RuntimeError(
                "FFmpeg দৃশ্য তৈরি করতে পারেনি: " + result.stderr[-900:]
            )
        clips.append(clip)

    silent = work / "video_only.mp4"
    # PROFESSIONAL_TRANSITIONS_V1 / VARIATION_XFADE_V1: professional
    # xfade joins (total length stays narration-locked because each clip
    # except the last rendered its join duration longer). Any failure
    # falls back to the plain concat join.
    _joined = False
    if _use_crossfade and len(clips) > 1:
        try:
            _xf_inputs = ["ffmpeg", "-y"]
            for _clip in clips:
                _xf_inputs += ["-i", str(_clip)]
            _xf_parts = []
            _acc = _render_durations[0]
            for _k in range(1, len(clips)):
                _join = _transition_plan[_k - 1]
                _src = "[0:v]" if _k == 1 else f"[x{_k - 1}]"
                _xf_parts.append(
                    f"{_src}[{_k}:v]xfade=transition={_join['xfade']}:"
                    f"duration={_join['duration']:.3f}:"
                    f"offset={_acc - _join['duration']:.3f}[x{_k}]"
                )
                _acc = _acc + _render_durations[_k] - _join["duration"]
            _xf_parts.append(
                f"[x{len(clips) - 1}]fade=t=in:st=0:d=0.25,"
                f"fade=t=out:st={max(0.0, _acc - 0.25):.3f}:d=0.25,format=yuv420p[v]"
            )
            _xf_inputs += [
                "-filter_complex", ";".join(_xf_parts), "-map", "[v]", "-an",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                "-pix_fmt", "yuv420p", "-r", str(fps), str(silent),
            ]
            _xf_result = _ffmpeg_progress_run(
                _xf_inputs, timeout=300, base=88, span=3,
                stage="দৃশ্যগুলো জোড়া দেওয়া হচ্ছে…",
                total_seconds=_acc)
            if _xf_result.returncode == 0 and silent.is_file() and silent.stat().st_size > 0:
                _joined = True
            else:
                print(
                    "[XFADE-FALLBACK] xfade join failed; using concat: "
                    + (_xf_result.stderr or "")[-300:],
                    flush=True,
                )
        except Exception as _xf_exc:
            print(
                f"[XFADE-FALLBACK] xfade join failed; using concat: {_xf_exc}",
                flush=True,
            )
    if not _joined:
        concat_file = work / "concat.txt"
        def ffconcat_quote(path):
            return str(path.resolve()).replace("'", "'\\''")
        concat_file.write_text("".join("file '" + ffconcat_quote(path) + "'\n" for path in clips), encoding="utf-8")
        result = _ffmpeg_progress_run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_file),
             "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
             "-pix_fmt", "yuv420p", "-r", str(fps), str(silent)],
            timeout=300, base=88, span=3,
            stage="দৃশ্যগুলো জোড়া দেওয়া হচ্ছে…",
            total_seconds=sum(_render_durations))
        if result.returncode:
            raise RuntimeError("দৃশ্যগুলো একত্র করা যায়নি: " + result.stderr[-900:])

    # SUBTITLES_WORD_BY_WORD_V1: burn the narration words onto the joined
    # video, appearing along with the voice (toggle default ON; OFF is
    # exactly the previous output). Any failure keeps the unsubtitled
    # video — subtitles must never break a render.
    if _variation_plan.get("subtitles_enabled", True):
        try:
            _frame_lay = _frame_layout_reel(
                W, H,
                fill_variant=_variation_plan.get("frame_fill", "blur"))
            _subtitle_bottom_target = (
                _frame_lay['subtitle_block_bottom'] * target_h / max(1, H))
            _subtitled = _apply_subtitle_overlay(
                silent, scenes, durations, target_w, target_h,
                _subtitle_bottom_target, work, fps=fps,
                style=_variation_plan.get("subtitle_style"))
            if _subtitled is not None:
                silent = _subtitled
        except Exception as _sub_exc:
            print(f"[SUBTITLES-SKIPPED] {type(_sub_exc).__name__}: "
                  f"{_sub_exc}", flush=True)

    outfile = OUT / f"product_ad_{job}.mp4"
    voice_duration = _probe_seconds(master_voice)
    if voice_duration <= 0:
        raise RuntimeError("মাস্টার narration-এর দৈর্ঘ্য নির্ণয় করা যায়নি।")
    total_duration = voice_duration
    print(
        f"[VOICE-LOCKED-DURATION] Final video duration={total_duration:.2f}s "
        f"(master narration={voice_duration:.2f}s)"
    )
    # Play the complete narration once; never repeat it for each scene.
    inputs = ["ffmpeg", "-y", "-i", str(silent), "-i", str(full_voice_path)]
    filter_parts = [
        "[1:a]aresample=44100,"
        "aformat=sample_fmts=fltp:channel_layouts=stereo,"
        "loudnorm=I=-16:TP=-1.5:LRA=11,"
        f"apad=whole_dur={total_duration:.3f},atrim=duration={total_duration:.3f}[voice]"
    ]

    # VARIATION_V1: BGM comes only from user-provided files (see
    # assets/MUSIC_README.txt — royalty-free / own-licensed only). With the
    # "vary BGM" toggle and several tracks, one is picked per render.
    _bgm_name = _variation_plan.get("bgm")
    bgm = Path(_bgm_name) if _bgm_name else None
    if bgm:
        inputs.extend(["-stream_loop", "-1", "-i", str(bgm)])
        music_input_idx = 2
        try:
            bgm_volume = max(0.0, min(1.0, float(os.getenv("BGM_VOLUME") or "0.12")))
        except (TypeError, ValueError):
            bgm_volume = 0.12
        # ANTI_REUSE_V2: BGM starts at a seed-chosen offset and level
        # so the same track never sits identically under the voice.
        _bgm_offset = float(_variation_plan.get("bgm_offset_seconds") or 0.0)
        _bgm_level = max(0.0, min(1.0, bgm_volume * float(
            _variation_plan.get("bgm_level_factor") or 1.0)))
        filter_parts.append(
            f"[{music_input_idx}:a]aresample=44100,"
            f"aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"atrim=start={_bgm_offset:.2f},asetpts=PTS-STARTPTS,"
            f"volume={_bgm_level:.3f},atrim=duration={total_duration:.3f}[music]"
        )
        # BGM_VOICE_ASPLIT_FIX_V1: split narration before using it twice.
        filter_parts.append(
            "[voice]asplit=2[voice_sc][voice_mix]"
        )
        filter_parts.append(
            "[music][voice_sc]sidechaincompress=threshold=0.025:ratio=8:attack=20:release=350[duckedmusic]"
        )
        filter_parts.append(
            "[voice_mix][duckedmusic]amix=inputs=2:duration=longest:dropout_transition=1,"
            "alimiter=limit=0.96[aout]"
        )
    else:
        filter_parts.append("[voice]alimiter=limit=0.96[aout]")
    # Standard 9:16 Vertical Framing with Clean Padding
    # PRO_AD_STABLE_FRAMING_V1: deterministic framing; no random zoom.
    # Standard 9:16 Cover Mode: ছবি পুরো স্ক্রিন জুড়ে বসবে, কোনো কালো বর্ডার থাকবে না
    profile_filter = (f"fps={fps},scale={target_w}:{target_h}:force_original_aspect_ratio=increase,crop={target_w}:{target_h},"
                      f"crop={target_w}:{target_h}:0:0,"
                      f"setsar=1")
    inputs.extend(["-filter_complex", ";".join(filter_parts), "-map", "0:v:0", "-map", "[aout]",
                   "-vf", profile_filter, "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p", "-r", str(fps), "-c:a", "aac", "-b:a", "160k", "-t", f"{total_duration:.3f}",
                   "-movflags", "+faststart", str(outfile)])
    result = _ffmpeg_progress_run(
        inputs, timeout=300, base=94, span=5,
        stage="ভয়েস ও মিউজিক যোগ হচ্ছে…", total_seconds=total_duration)
    if result.returncode:
        raise RuntimeError("ভয়েস/অডিও যুক্ত করতে সমস্যা হয়েছে: " + result.stderr[-1100:])

    # NARRATION_DIAGNOSTICS_V1: preserve TTS output for debugging.
    try:
        debug_audio = OUT / f"narration_debug_{job}.mp3"
        debug_text = OUT / f"narration_debug_{job}.txt"
        shutil.copy2(master_voice, debug_audio)
        debug_text.write_text(combined_text, encoding="utf-8")
        print(f"[NARRATION-DEBUG-SAVED] audio={debug_audio} text={debug_text}")
    except Exception as debug_exc:
        print(f"[NARRATION-DEBUG-WARNING] {type(debug_exc).__name__}: {debug_exc}")

    # Keep the render directory until narration diagnostics are inspected.
    # Do not delete the original master narration during this diagnostic test.
    # WORKDIR_CLEANUP_V1: the render directory (scene stills, clips, silent
    # video) is only needed while rendering. Delete it on success so the disk
    # does not fill up — the finished MP4 + narration debug copies in output/
    # are kept. On failure the directory is kept for debugging.
    try:
        shutil.rmtree(work, ignore_errors=True)
    except Exception:
        pass

    _AD_VIDEO_PROGRESS_LOCAL.voice_provider = voice_session.provider
    # PRODUCT_VIDEO_COUNT_V1: success confirms the count.
    _finish_product_variation(_variation_plan, True)
    return outfile.name


def make_video(p, scenes, voice_provider="auto", visual_prompt="",
               motion_scenes=None, visual_directions=None, video_size=None,
               edge_voice=None, variation=None, supplier_clip=None,
               supplier_clip_placement="details", ai_extra_photos=None):
    """Render wrapper: a failed render releases its reserved
    variation combination so the count only grows on success."""
    try:
        return _make_video_render(
            p, scenes, voice_provider=voice_provider,
            visual_prompt=visual_prompt, motion_scenes=motion_scenes,
            visual_directions=visual_directions, video_size=video_size,
            edge_voice=edge_voice, variation=variation,
            supplier_clip=supplier_clip,
            supplier_clip_placement=supplier_clip_placement,
            ai_extra_photos=ai_extra_photos)
    except Exception:
        _plan = getattr(_AD_VIDEO_PROGRESS_LOCAL, "variation", None)
        if isinstance(_plan, dict):
            _finish_product_variation(_plan, False)
        raise

@app.route("/")
def index():
    # ADMIN_ONLY_V1: the root IS the admin panel — logged-in users land on
    # the admin dashboard; logged-out users are sent to login by the guard.
    return redirect(url_for("_admin_panel"))

@app.route("/admin/generate", methods=["GET", "POST"])
def admin_generate():
    """Explicit POST does work; GET never creates a product video.

    Result data is displayed once after a redirect. Its one-time state file is
    removed on that GET, so refreshing the result URL returns to a blank home
    page instead of replaying the result or generating another video.
    """
    product = None
    scenes = None
    video = None
    variation = None
    voice_provider = None
    state_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "job_state")
    os.makedirs(state_dir, exist_ok=True)

    if request.method == "POST":
        url = clean(request.form.get("url") or "")
        if not url:
            flash("আগে একটি প্রোডাক্ট URL দিন।")
            return redirect(url_for("admin_generate"), code=303)
        try:
            product = fetch_product(url)
            product["preview_images"] = list(product.get("images") or [])
            # MANUAL_ONLY_V1: no AI script — the user writes all 5 scenes.
            scenes = []
            for _label in ("HOOK", "PRODUCT", "DETAILS", "PRICE", "CTA"):
                _text = clean(request.form.get("manual-scene-" + _label) or "")
                if not _text:
                    flash("আগে ৫টি ঘরে নিজের স্ক্রিপ্ট লিখুন।")
                    return redirect(url_for("admin_generate"), code=303)
                scenes.append((_label, _text))
            _form_variation_plan = None
            _form_voice_used = None
            # PLAIN_POST_SIZE_V1: read the size/voice/motion choices
            # from the form, like the API path does.
            _form_video_size = clean(request.form.get("video_size") or "reels")
            if _form_video_size not in VIDEO_SIZE_PRESETS:
                _form_video_size = "reels"
            # SINGLE_VOICE_SELECTOR_V1: one selector value carries both
            # provider and Edge gender; old separate fields still work.
            _resolved_voice = _resolve_voice_selection(
                request.form.get("voice_provider"),
                request.form.get("edge_voice"),
            ) or ("auto", "female")
            _form_voice_provider, _form_edge_voice = _resolved_voice
            _form_motion = []
            # MOTION_EFFECTS_ALL_V1: every preset in the table is valid.
            _allowed_presets = set(_KEN_BURNS_PRESETS)
            for _motion_n in range(1, 5):
                _preset = clean(
                    request.form.get(f"motion-preset-{_motion_n}") or "default"
                )
                if _preset not in _allowed_presets:
                    _preset = "default"
                _form_motion.append({"preset": _preset, "custom": ""})
            # VARIATION_V1: read the variation choices from the form too.
            _form_variation = _parse_variation_request({
                "mode": request.form.get("variation_mode"),
                "strength": request.form.get("variation_strength"),
                "seed": request.form.get("variation_seed"),
                "vary_voice": request.form.get("vary_voice") == "on",
                "vary_bgm": request.form.get("vary_bgm") == "on",
                "bgm_enabled": request.form.get("bgm_enabled") == "on",
                "subtitles_enabled": request.form.get("subtitles_enabled") == "on",
                "motion_enabled": _form_motion_enabled(request.form),
                "photo_interval": request.form.get("photo_interval"),
            })
            # SUPPLIER_CLIP_V1: plain-form path — an already-uploaded
            # clip id, or a file sent with this form (no-JS fallback).
            _form_clip = None
            _form_clip_id = clean(
                request.form.get("supplier_clip_id") or "")
            if _form_clip_id:
                _clip_path = _supplier_clip_path(_form_clip_id)
                if _clip_path is None:
                    flash("সাপ্লায়ার ক্লিপটি পাওয়া যায়নি — আবার আপলোড করুন।")
                    return redirect(url_for("admin_generate"), code=303)
                _form_clip = str(_clip_path)
            elif request.files.get("supplier_clip_file") and \
                    request.files["supplier_clip_file"].filename:
                _clip_info, _clip_error = _supplier_clip_save_upload(
                    request.files["supplier_clip_file"])
                if _clip_error:
                    flash(_clip_error)
                    return redirect(url_for("admin_generate"), code=303)
                _form_clip = _clip_info["path"]
            # AI_EXTRA_PHOTOS_V1: kept AI photo ids from the form;
            # validated against this product link before rendering.
            _form_ai_photos = _parse_ai_extra_photo_ids(
                request.form.get("ai_extra_photo_ids"))
            if _form_ai_photos:
                _resolve_ai_extra_photo_paths(
                    _form_ai_photos, source_url=url)
            video = make_video(
                product, scenes,
                voice_provider=_form_voice_provider,
                motion_scenes=_form_motion,
                video_size=_form_video_size,
                edge_voice=_form_edge_voice,
                variation=_form_variation,
                supplier_clip=_form_clip,
                supplier_clip_placement=_supplier_clip_placement(
                    request.form.get("supplier_clip_placement")),
                ai_extra_photos=_form_ai_photos,
            )
            _form_variation_plan = getattr(_AD_VIDEO_PROGRESS_LOCAL, "variation", None)
            # GEMINI_SELECTION_AUDIT_V1: record the voice that actually
            # spoke, so a silent Gemini -> Edge fallback stays visible
            # on the result page instead of looking like Gemini worked.
            _form_voice_used = getattr(_AD_VIDEO_PROGRESS_LOCAL, "voice_provider", None)
            job_id = os.urandom(16).hex()
            state_path = os.path.join(state_dir, job_id + ".json")
            with open(state_path, "w", encoding="utf-8") as state_file:
                json.dump({"product": product, "scenes": scenes, "video": video,
                           "voice_provider": _form_voice_used,
                           "variation": _form_variation_plan if isinstance(_form_variation_plan, dict) else None},
                          state_file, ensure_ascii=False)
            return redirect(url_for("admin_generate", job=job_id), code=303)
        except Exception as exc:
            flash(str(exc))
            return redirect(url_for("admin_generate"), code=303)

    # GET with no job is always the blank default page. A result token is
    # one-time only; reloading it cannot trigger work and shows the blank page.
    job_id = clean(request.args.get("job") or "")
    if job_id:
        if not re.fullmatch(r"[a-f0-9]{32}", job_id):
            return redirect(url_for("admin_generate"), code=303)
        state_path = os.path.join(state_dir, job_id + ".json")
        if not os.path.isfile(state_path):
            return redirect(url_for("admin_generate"), code=303)
        try:
            with open(state_path, "r", encoding="utf-8") as state_file:
                saved = json.load(state_file)
            product = saved.get("product")
            scenes = saved.get("scenes")
            video = saved.get("video")
            variation = saved.get("variation")
            voice_provider = saved.get("voice_provider")
        except (OSError, ValueError, TypeError):
            flash("ফলাফল পড়া যায়নি। নতুন করে প্রোডাক্ট URL দিন।")
        finally:
            try:
                os.remove(state_path)
            except OSError:
                pass
    settings = _load_admin_settings()
    return render_template(
        "index.html", product=product, scenes=scenes, video=video, variation=variation,
        voice_provider_label=_VOICE_PROVIDER_LABELS.get(str(voice_provider or ""), ""),
        voice_default_provider=_voice_default_selection(settings.get("default_voice_provider", "auto")),
        bgm_track_count=len(_collect_bgm_tracks()),
        csrf=_admin_csrf(),
    )

@app.route("/output/<path:filename>")
def output_file(filename):
    return send_from_directory(OUT, filename, as_attachment=False)


@app.route("/health")
def health():
    return {"status":"ok","ffmpeg":bool(shutil.which("ffmpeg"))}

# ASYNC_AD_PROGRESS_V1
# Video generation runs in a background thread; the browser polls status without reloading.
_AD_VIDEO_JOBS = {}
_AD_VIDEO_JOBS_LOCK = threading.Lock()
_AD_VIDEO_PROGRESS_LOCAL = threading.local()
_JOB_HISTORY_FILE = BASE / ".video_jobs.json"


# RENDER_PROGRESS_STEPS_V1: the five real pipeline stages donal sees
# while a video renders. Derived from the job's actual progress value
# (set at real pipeline points in _ad_video_worker / make_video), never
# invented client-side: fetch <32, voice 32-44, photos 45-59,
# render 60-99, done at status=done. An error marks the stage the job
# had actually reached as failed.
_RENDER_STEPS = (
    ("fetch", "প্রোডাক্টের তথ্য আনা"),
    ("voice", "ভয়েস তৈরি"),
    ("photos", "ছবি সাজানো"),
    ("render", "ভিডিও বানানো"),
    ("done", "শেষ"),
)

def _render_step_index(progress, status=""):
    if str(status or "") == "done":
        return len(_RENDER_STEPS) - 1
    try:
        value = int(progress or 0)
    except (TypeError, ValueError):
        value = 0
    if value < 32:
        return 0
    if value < 45:
        return 1
    if value < 60:
        return 2
    return 3

def _render_steps(progress, status=""):
    """Step list with done/current/pending/failed state for the UI."""
    status = str(status or "")
    current = _render_step_index(progress, status)
    steps = []
    for index, (key, label) in enumerate(_RENDER_STEPS):
        if status == "done":
            state = "done"
        elif status == "error" and index == current:
            state = "failed"
        elif index < current:
            state = "done"
        elif index == current:
            state = "current"
        else:
            state = "pending"
        steps.append({"key": key, "label": label, "state": state})
    return steps

def _render_current_step_label(progress, status=""):
    if str(status or "") == "done":
        return _RENDER_STEPS[-1][1]
    return _RENDER_STEPS[_render_step_index(progress, status)][1]

# SCRIPT_DURATION_ESTIMATE_V1: honest estimate of narration length
# from the typed script. Bangla TTS speaks roughly 2.2 words/second;
# sentence enders add a breath pause, commas a shorter one. The real
# video length is locked to the actual voice, so this is labelled
# আনুমানিক (estimate) in the UI. The generate/batch pages run the
# same maths in JS as donal types.
_SCRIPT_WORDS_PER_SECOND = 2.2

def _script_scene_seconds(text):
    words = [w for w in re.split(r"\s+", str(text or "").strip()) if w]
    if not words:
        return 0.0
    pauses = sum(str(text).count(mark) for mark in ("।", ".", "!", "?")) * 0.35
    pauses += sum(str(text).count(mark) for mark in (",", ";", ":", "—")) * 0.15
    return len(words) / _SCRIPT_WORDS_PER_SECOND + pauses

def _script_duration_estimate(texts):
    """Per-scene + total estimated seconds and balance warnings."""
    labels = ("HOOK", "PRODUCT", "DETAILS", "PRICE", "CTA")
    scenes = []
    for index, text in enumerate(texts or []):
        scenes.append({
            "label": labels[index] if index < len(labels) else str(index + 1),
            "seconds": round(_script_scene_seconds(text), 1),
            "words": len([w for w in re.split(r"\s+", str(text or "").strip()) if w]),
        })
    total = round(sum(scene["seconds"] for scene in scenes), 1)
    warnings = []
    filled = [scene for scene in scenes if scene["seconds"] > 0]
    if len(filled) >= 3:
        average = sum(scene["seconds"] for scene in filled) / len(filled)
        for scene in filled:
            if scene["seconds"] > average * 2:
                warnings.append(
                    scene["label"] + " দৃশ্যটা বাকিগুলোর তুলনায় অনেক লম্বা — "
                    "একটু ছোট করলে ভিডিওর ছন্দ ভালো হবে।")
            elif scene["seconds"] < average * 0.4:
                warnings.append(
                    scene["label"] + " দৃশ্যটা খুব ছোট — আরেকটু লিখলে "
                    "দৃশ্যগুলোর সময় কাছাকাছি হবে।")
    if total > 60:
        warnings.append("মোট ভিডিও প্রায় ১ মিনিটের বেশি হবে — Reels-এর জন্য একটু ছোট স্ক্রিপ্ট ভালো।")
    elif 0 < total < 10:
        warnings.append("ভিডিওটা খুব ছোট হবে (১০ সেকেন্ডের কম) — আরেকটু স্ক্রিপ্ট যোগ করুন।")
    return {"scenes": scenes, "total_seconds": total, "warnings": warnings,
            "words_per_second": _SCRIPT_WORDS_PER_SECOND}

def _job_summary(job_id, job):
    product = job.get("product") or {}
    return {
        "id": str(job_id), "status": str(job.get("status", "")),
        "progress": int(job.get("progress", 0) or 0), "stage": str(job.get("stage", ""))[:180],
        "steps": _render_steps(job.get("progress", 0), job.get("status", "")),
        "current_step": _render_current_step_label(job.get("progress", 0), job.get("status", "")),
        "error": str(job.get("error", ""))[:700], "created_at": float(job.get("created_at", time.time())),
        "updated_at": float(job.get("updated_at", time.time())),
        "voice_provider": str(job.get("voice_provider", "—")), "video": Path(str(job.get("video", ""))).name if job.get("video") else None,
        "variation": job.get("variation") if isinstance(job.get("variation"), dict) else {},
        "product": {k: product.get(k) for k in ("title", "url", "price", "description", "domain", "image", "images", "selected_image_url") if product.get(k) is not None},
        "scenes": job.get("scenes", []),
    }

def _persist_jobs_locked():
    try:
        records = [_job_summary(jid, job) for jid, job in sorted(_AD_VIDEO_JOBS.items(), key=lambda pair: pair[1].get("updated_at", 0))][-200:]
        tmp = _JOB_HISTORY_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(_JOB_HISTORY_FILE)
    except Exception as exc:
        print("WARNING: job history could not be saved:", str(exc)[:150])

def _restore_job_history():
    try:
        data = json.loads(_JOB_HISTORY_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            for job in data[-200:]:
                if isinstance(job, dict) and re.fullmatch(r"[a-f0-9]{32}", str(job.get("id", ""))) and job.get("status") in ("done", "error"):
                    _AD_VIDEO_JOBS[job["id"]] = job
    except (OSError, ValueError, TypeError):
        pass

def _ad_video_job_update(job_id, **changes):
    with _AD_VIDEO_JOBS_LOCK:
        job = _AD_VIDEO_JOBS.get(job_id)
        if job is None:
            return
        job.update(changes)
        job["updated_at"] = time.time()
        _persist_jobs_locked()

_restore_job_history()

def _ad_video_progress_current(progress, stage):
    # REALTIME_PROGRESS_V1: float percent (one decimal), monotonic —
    # the bar only ever moves forward, and never reaches 100 here;
    # 100 is set only when the job truly finishes.
    job_id = getattr(_AD_VIDEO_PROGRESS_LOCAL, "job_id", None)
    if job_id:
        value = round(max(1.0, min(99.0, float(progress))), 1)
        with _AD_VIDEO_JOBS_LOCK:
            current = (_AD_VIDEO_JOBS.get(job_id) or {}).get("progress") or 0
        value = max(value, float(current))
        _ad_video_job_update(job_id, progress=value, stage=str(stage)[:180])


class _FFmpegResult:
    def __init__(self, returncode, stderr):
        self.returncode = returncode
        self.stderr = stderr


def _ffmpeg_time_seconds(text):
    """Parse FFmpeg's time=HH:MM:SS.xx status field, else None."""
    match = re.search(r"time=(\d+):(\d\d):(\d\d(?:\.\d+)?)", text or "")
    if not match:
        return None
    return (int(match.group(1)) * 3600 + int(match.group(2)) * 60
            + float(match.group(3)))


def _ffmpeg_progress_run(args, timeout=300, base=None, span=0.0,
                         stage=None, total_seconds=None):
    """REALTIME_PROGRESS_V1: run FFmpeg, streaming its stderr so the
    job percent climbs smoothly with the real encoded time
    (time= / total_seconds mapped into [base, base+span]).
    Without base/total it behaves like subprocess.run capture.
    The percent never exceeds base+span and never hits 100 here."""
    proc = subprocess.Popen(
        args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        text=True, errors="replace")
    tail = []
    buffer = ""
    last_update = 0.0
    deadline = time.time() + timeout
    try:
        while True:
            if time.time() > deadline:
                proc.kill()
                raise subprocess.TimeoutExpired(args, timeout)
            import select as _select
            ready, _, _ = _select.select([proc.stderr], [], [], 0.5)
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            chunk = proc.stderr.read(256)
            if not chunk:
                break
            buffer += chunk
            parts = re.split(r"[\r\n]", buffer)
            buffer = parts.pop()
            for line in parts:
                if line.strip():
                    tail.append(line)
                    del tail[:-40]
                if base is None or not total_seconds:
                    continue
                seconds = _ffmpeg_time_seconds(line)
                if seconds is None:
                    continue
                now = time.time()
                if now - last_update < 0.25:
                    continue
                last_update = now
                frac = max(0.0, min(1.0, seconds / float(total_seconds)))
                try:
                    _ad_video_progress_current(
                        base + span * frac, stage or "ভিডিও বানানো হচ্ছে…")
                except Exception:
                    pass
        proc.wait(timeout=max(1, deadline - time.time()))
    except BaseException:
        try:
            proc.kill()
        except Exception:
            pass
        raise
    if buffer.strip():
        tail.append(buffer)
    return _FFmpegResult(proc.returncode, "\n".join(tail))

def _ad_video_worker(job_id, url, voice_provider='auto', edited_scenes=None, selected_image_index=0, visual_prompt='', motion_scenes=None, visual_directions=None, video_size=None, edge_voice=None, variation=None, supplier_clip=None, supplier_clip_placement='details', ai_extra_photos=None):
    _AD_VIDEO_PROGRESS_LOCAL.job_id = job_id
    _AD_VIDEO_PROGRESS_LOCAL.voice_provider = None
    try:
        with app.app_context():
            _ad_video_job_update(job_id, progress=5, stage="প্রোডাক্ট লিংক খোলা ও তথ্য/ছবি সংগ্রহ হচ্ছে…")
            product = fetch_product(url)
            image_list = list(product.get("images") or [])
            try: image_index = int(selected_image_index or 0)
            except (TypeError, ValueError): image_index = 0
            if image_list and 0 <= image_index < len(image_list):
                chosen_image = image_list[image_index]
                # Keep original gallery order so selected image indices remain stable.
                product["selected_image_url"] = chosen_image
                product["image"] = chosen_image
            _ad_video_job_update(job_id, progress=22, stage="প্রোডাক্টের তথ্য সাজানো হচ্ছে…")
            if edited_scenes is None:
                raise RuntimeError("নিজের লেখা স্ক্রিপ্ট পাওয়া যায়নি।")
            scenes = edited_scenes
            _ad_video_job_update(job_id, progress=30, stage="বিজ্ঞাপনের দৃশ্য প্রস্তুত হচ্ছে…")
            video = make_video(product, scenes, voice_provider=voice_provider, visual_prompt=visual_prompt, motion_scenes=motion_scenes, visual_directions=visual_directions, video_size=video_size, edge_voice=edge_voice, variation=variation, supplier_clip=supplier_clip, supplier_clip_placement=supplier_clip_placement, ai_extra_photos=ai_extra_photos)
            provider = getattr(_AD_VIDEO_PROGRESS_LOCAL, "voice_provider", None)
            _ad_video_job_update(job_id, voice_provider=provider)
            # VARIATION_V1: record the applied variation so the job page
            # can show how this video differs from the others.
            _plan = getattr(_AD_VIDEO_PROGRESS_LOCAL, "variation", None)
            if isinstance(_plan, dict):
                _ad_video_job_update(job_id, variation=_plan)
            _ad_video_job_update(job_id, progress=97, stage="ভিডিও ফাইল চূড়ান্ত করা হচ্ছে…")
            _ad_video_job_update(job_id, status="done", progress=100, stage="সম্পন্ন! (⚠️ আপলোডের আগে নিজের কিছু কথা/এডিট যোগ করুন)", product=product, scenes=scenes, video=video, error="")
    except Exception as exc:
        _ad_video_job_update(job_id, status="error", stage="তৈরির সময় সমস্যা হয়েছে", error=(str(exc) or repr(exc))[:700])
    finally:
        try:
            del _AD_VIDEO_PROGRESS_LOCAL.job_id
        except Exception:
            pass

def _ad_video_json(payload, status=200):
    return app.response_class(json.dumps(payload, ensure_ascii=False), status=status, mimetype="application/json")

@app.route("/api/ad-generate", methods=["POST"])
def _ad_video_generate_api():
    payload = request.get_json(silent=True) or request.form
    url = clean(payload.get("url") or "")
    if not url:
        return _ad_video_json({"error": "আগে প্রোডাক্ট URL দিন।"}, 400)
    if not re.match(r"^https?://", url, re.I):
        return _ad_video_json({"error": "http:// অথবা https:// দিয়ে শুরু হওয়া সঠিক URL দিন।"}, 400)
    try:
        _check_public_url(url)
    except ValueError as exc:
        return _ad_video_json({"error": str(exc)}, 400)
    _load_app_env()
    admin_defaults = _load_admin_settings()
    # SINGLE_VOICE_SELECTOR_V1: one selector value carries both provider
    # and Edge gender; old separate fields still resolve the same way.
    _voice_resolved = _resolve_voice_selection(
        payload.get("voice_provider") or admin_defaults.get("default_voice_provider") or "auto",
        payload.get("edge_voice"),
    )
    if _voice_resolved is None:
        return _ad_video_json({"error": "সঠিক Voice Provider নির্বাচন করুন।"}, 400)
    voice_provider, edge_voice = _voice_resolved
    # VIDEO_SIZE_PRESETS_V1: per-video size choice from the main page.
    video_size = str(payload.get("video_size") or "reels").strip().lower()
    if video_size not in VIDEO_SIZE_PRESETS:
        return _ad_video_json({"error": "সঠিক ভিডিও সাইজ নির্বাচন করুন (Reels / Feed / Website)।"}, 400)
    # VARIATION_V1: per-render variation request (mode/seed/toggles).
    variation = _parse_variation_request(payload.get("variation"))
    edited_scenes = payload.get("edited_scenes")
    selected_image_index = payload.get("product_image_index", 0)
    try: selected_image_index = max(0, min(9, int(selected_image_index or 0)))
    except (ValueError, TypeError): selected_image_index = 0

    # SCENE_MOTION_PROMPTS_V1: four bounded scene-specific motion settings.
    # MOTION_EFFECTS_ALL_V1: every preset in the table is valid.
    allowed_motion_presets = set(_KEN_BURNS_PRESETS)
    raw_motion_scenes = payload.get("motion_scenes")
    motion_scenes = []
    for motion_index in range(4):
        item = (
            raw_motion_scenes[motion_index]
            if isinstance(raw_motion_scenes, list) and motion_index < len(raw_motion_scenes)
            else {}
        )
        if not isinstance(item, dict):
            item = {}
        preset = str(item.get("preset") or "default").strip().lower()
        if preset not in allowed_motion_presets:
            preset = "default"
        custom = clean(str(item.get("custom") or ""))[:800]
        motion_scenes.append({
            "scene": motion_index + 1,
            "preset": preset,
            "custom": custom,
        })
    # GLOBAL_AND_SCENE_VISUAL_DIRECTIONS_API_V1
    raw_visual_directions = payload.get("visual_directions")
    if isinstance(raw_visual_directions, str):
        try:
            raw_visual_directions = json.loads(raw_visual_directions)
        except Exception:
            raw_visual_directions = {}
    if not isinstance(raw_visual_directions, dict):
        raw_visual_directions = {}

    visual_directions = {
        "global": clean(str(raw_visual_directions.get("global") or ""))[:1200],
        "scenes": [],
    }
    raw_scene_directions = raw_visual_directions.get("scenes")
    for visual_index in range(5):
        item = (
            raw_scene_directions[visual_index]
            if isinstance(raw_scene_directions, list)
            and visual_index < len(raw_scene_directions)
            else {}
        )
        if not isinstance(item, dict):
            item = {}
        visual_directions["scenes"].append({
            "scene": visual_index + 1,
            "prompt": clean(str(item.get("prompt") or ""))[:800],
        })

    if not isinstance(edited_scenes, list) or len(edited_scenes) != 5:
        return _ad_video_json({"error": "ভিডিও তৈরির আগে পাঁচটি scene-এর নিজের লেখা পূরণ করুন।"}, 400)
    try:
        # STRICT_SCENES_API_V1: exactly 5 non-empty scenes, like the plain POST.
        edited_scenes = _validate_script_scenes(json.dumps({"scenes": edited_scenes}, ensure_ascii=False), require_all=True)
    except Exception as exc:
        return _ad_video_json({"error": "নিজের স্ক্রিপ্ট যাচাই করা যায়নি: " + str(exc)[:250]}, 400)
    # SUPPLIER_CLIP_V1: optional uploaded demo clip (id from the
    # /api/supplier-clip upload) + where it plays.
    supplier_clip = None
    _clip_id = str(payload.get("supplier_clip_id") or "").strip()
    if _clip_id:
        _clip_path = _supplier_clip_path(_clip_id)
        if _clip_path is None:
            return _ad_video_json(
                {"error": "সাপ্লায়ার ক্লিপটি পাওয়া যায়নি — আবার আপলোড করুন।"},
                400)
        supplier_clip = str(_clip_path)
    supplier_clip_placement = _supplier_clip_placement(
        payload.get("supplier_clip_placement"))
    # AI_EXTRA_PHOTOS_V1: kept AI photo ids (list or comma string),
    # validated against this product link before the job starts.
    ai_extra_photos = _parse_ai_extra_photo_ids(
        payload.get("ai_extra_photo_ids"))
    if ai_extra_photos:
        try:
            _resolve_ai_extra_photo_paths(ai_extra_photos, source_url=url)
        except RuntimeError as exc:
            return _ad_video_json({"error": str(exc)}, 400)
    job_id = uuid.uuid4().hex
    now = time.time()
    with _AD_VIDEO_JOBS_LOCK:
        # Discard old completed/error jobs to avoid unbounded in-memory growth.
        for old_id, old_job in list(_AD_VIDEO_JOBS.items()):
            if old_job.get("status") != "running" and now - old_job.get("updated_at", now) > 3600:
                _AD_VIDEO_JOBS.pop(old_id, None)
        _AD_VIDEO_JOBS[job_id] = {"status": "running", "progress": 1, "stage": "কাজ শুরু হচ্ছে…", "created_at": now, "updated_at": now}
    worker = threading.Thread(
        target=_ad_video_worker,
        # VISUAL_PROMPT_WIRED_V1: the API used to pass "" here even though the
        # user-sent global visual direction lives in visual_directions.
        # Pass it through so make_video's global-direction fallback is real.
        args=(job_id, url, voice_provider,
              edited_scenes, selected_image_index,
              visual_directions.get("global", ""), motion_scenes),
        kwargs={"visual_directions": visual_directions, "video_size": video_size, "edge_voice": edge_voice, "variation": variation, "supplier_clip": supplier_clip, "supplier_clip_placement": supplier_clip_placement, "ai_extra_photos": ai_extra_photos},
        daemon=True,
    )
    worker.start()
    return _ad_video_json({"job_id": job_id}, 202)

# SUPPLIER_CLIP_V1: upload / preview / remove for the supplier demo
# clip. The admin wall gates these routes; uploads and removal also
# require the CSRF token from the generate/batch form.
@app.route("/api/supplier-clip", methods=["POST"])
def _supplier_clip_upload_api():
    if not _admin_csrf_ok():
        return _ad_video_json({"error": "সেশন মেয়াদ শেষ — পেজ রিলোড করুন।"}, 400)
    info, error = _supplier_clip_save_upload(
        request.files.get("supplier_clip_file"))
    if error:
        return _ad_video_json({"error": error}, 400)
    return _ad_video_json({
        "id": info["id"], "name": info["name"],
        "duration": round(info["duration"], 1),
        "width": info["width"], "height": info["height"],
        "preview_url": url_for("_supplier_clip_preview",
                               clip_id=info["id"]),
    })


@app.route("/api/supplier-clip/<clip_id>/remove", methods=["POST"])
def _supplier_clip_remove_api(clip_id):
    if not _admin_csrf_ok():
        return _ad_video_json({"error": "সেশন মেয়াদ শেষ — পেজ রিলোড করুন।"}, 400)
    _supplier_clip_delete(clip_id)
    return _ad_video_json({"ok": True})


@app.route("/supplier-clip/<clip_id>", methods=["GET"])
def _supplier_clip_preview(clip_id):
    path = _supplier_clip_path(clip_id)
    if path is None:
        abort(404)
    return send_from_directory(path.parent, path.name, max_age=0)


# AI_EXTRA_PHOTOS_V1: generate / remove / preview the AI extra
# photos. Admin wall gates these routes; generation and removal
# also require the CSRF token from the generate form.
@app.route("/api/ai-extra-photos", methods=["POST"])
def _ai_extra_photos_api():
    if not _admin_csrf_ok():
        return _ad_video_json({"error": "সেশন মেয়াদ শেষ — পেজ রিলোড করুন।"}, 400)
    url = clean(request.form.get("url") or "")
    if not url:
        return _ad_video_json(
            {"error": "আগে প্রোডাক্ট লিংক দিন, তারপর AI ছবি বানান।"}, 400)
    if not re.match(r"^https?://", url, re.I):
        return _ad_video_json(
            {"error": "http:// অথবা https:// দিয়ে শুরু হওয়া সঠিক "
                      "প্রোডাক্ট লিংক দিন।"}, 400)
    try:
        _check_public_url(url)
    except ValueError as exc:
        return _ad_video_json({"error": str(exc)}, 400)
    if not _ai_extra_photo_key():
        return _ad_video_json({
            "error": "Gemini API key বসানো নেই — API সেটিংস পেজে "
                     "“Gemini API Key (AI দৃশ্য ও বাড়তি ছবি)” ঘরে key "
                     "বসিয়ে আবার চেষ্টা করুন। key ছাড়াও ভিডিও "
                     "তৈরি হবে, শুধু AI বাড়তি ছবি হবে না।",
            "code": "no_key",
        }, 400)
    try:
        product = fetch_product(url)
        product["url"] = url
        import tempfile
        with tempfile.TemporaryDirectory(
                dir=str(_ai_photo_dir().parent)) as _tmp:
            reference_images = _download_ad_product_images(
                product, Path(_tmp), limit=1)
        if not reference_images:
            return _ad_video_json(
                {"error": "প্রোডাক্টের ছবি পাওয়া যায়নি — লিংকটি "
                          "দেখে আবার চেষ্টা করুন।"}, 400)
        photos, warning = _generate_ai_extra_photos(
            product, reference_images[0])
    except RuntimeError as exc:
        return _ad_video_json({"error": str(exc)}, 400)
    except Exception as exc:
        return _ad_video_json(
            {"error": "AI বাড়তি ছবি তৈরি হয়নি: "
                      + str(exc)[:220]
                      + " — AI ছবি ছাড়াও ভিডিও তৈরি হবে।"}, 400)
    return _ad_video_json({
        "photos": [{
            "id": photo["id"],
            "label": photo["label"],
            "preview_url": url_for("_ai_extra_photo_preview",
                                   photo_id=photo["id"]),
        } for photo in photos],
        "warning": warning,
        "product_title": clean(str(product.get("title") or ""))[:160],
    })


@app.route("/api/ai-extra-photos/<photo_id>/remove", methods=["POST"])
def _ai_extra_photo_remove_api(photo_id):
    if not _admin_csrf_ok():
        return _ad_video_json({"error": "সেশন মেয়াদ শেষ — পেজ রিলোড করুন।"}, 400)
    _ai_photo_delete(photo_id)
    return _ad_video_json({"ok": True})


@app.route("/ai-photo/<photo_id>", methods=["GET"])
def _ai_extra_photo_preview(photo_id):
    path = _ai_photo_path(photo_id)
    if path is None:
        abort(404)
    return send_from_directory(path.parent, path.name, max_age=0)


@app.route("/api/ad-progress/<job_id>", methods=["GET"])
def _ad_video_progress_api(job_id):
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        return _ad_video_json({"error": "Invalid job id"}, 404)
    with _AD_VIDEO_JOBS_LOCK:
        job = _AD_VIDEO_JOBS.get(job_id)
        if job is None:
            return _ad_video_json({"error": "Job পাওয়া যায়নি বা মেয়াদ শেষ"}, 404)
        result = {k: job.get(k) for k in ("status", "progress", "stage", "error", "product", "scenes", "video", "voice_provider", "variation") if k in job}
        result["steps"] = _render_steps(job.get("progress", 0), job.get("status", ""))
        result["current_step"] = _render_current_step_label(
            job.get("progress", 0), job.get("status", ""))
    if result.get("video"):
        try:
            result["video_url"] = url_for("output_file", filename=Path(str(result["video"])).name)
        except Exception:
            result["video_url"] = "/output/" + Path(str(result["video"])).name
        # INLINE_PREVIEW_POST_V1: one-click post — the post page opens
        # with this exact video preselected (?video= + ?job_id=).
        try:
            result["post_url"] = url_for(
                "_admin_social_post_page",
                video=Path(str(result["video"])).name, job_id=job_id)
        except Exception:
            result["post_url"] = ("/admin/social/post?video="
                                  + Path(str(result["video"])).name)
    return _ad_video_json(result)




# AI_VIDEO_ADMIN_PANEL_V1
# Admin-managed API credentials. Secrets are stored outside HTML in permission-restricted files.
import hmac as _admin_hmac
import json as _admin_json
import secrets as _admin_secrets
import os as _admin_os
from pathlib import Path as _AdminPath
from werkzeug.security import check_password_hash as _admin_check_password_hash

_ADMIN_ROOT = _AdminPath(__file__).resolve().parent
_ADMIN_AUTH_FILE = _ADMIN_ROOT / ".admin_auth.json"
_ADMIN_SECRET_FILE = _ADMIN_ROOT / ".admin_secret_key"
_ADMIN_KEYS_FILE = _ADMIN_ROOT / ".api_keys.json"
_ADMIN_KEY_FIELDS = {
    "GEMINI_TTS_API_KEY": "Gemini TTS (Voice - Account 1)",
    "GEMINI_TTS_API_KEY_2": "Gemini TTS (Voice - Account 2)",
    "GEMINI_TTS_API_KEY_3": "Gemini TTS (Voice - Account 3)",
    "GEMINI_TTS_API_KEY_4": "Gemini TTS (Voice - Account 4)",
    "GEMINI_TTS_API_KEY_5": "Gemini TTS (Voice - Account 5)",
    "GEMINI_TTS_API_KEY_6": "Gemini TTS (Voice - Account 6)",
    "GEMINI_TTS_API_KEY_7": "Gemini TTS (Voice - Account 7)",
    "GEMINI_TTS_API_KEY_8": "Gemini TTS (Voice - Account 8)",
    # GEMINI_API_KEY is NOT a script key anymore (scripts are manual);
    # it is the key _generate_gemini_ad_scene_image_v1 uses for AI scene
    # images when AD_AI_SCENE_MODE=gemini. Removing the field would break
    # that kept feature, so it stays with an honest label.
    "GEMINI_API_KEY": "Gemini API Key (AI দৃশ্য ও বাড়তি ছবি)",
    "CLOUDFLARE_ACCOUNT_ID": "Cloudflare Account ID",
    "CLOUDFLARE_API_TOKEN": "Cloudflare Workers AI Token",
}

_ADMIN_BACKUP_DIR = _ADMIN_ROOT / ".admin_backups"

def _admin_backup_local(path, label):
    try:
        path = Path(path)
        if not path.is_file(): return
        _ADMIN_BACKUP_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(_ADMIN_BACKUP_DIR, 0o700)
        stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{time.time_ns() % 1000000:06d}"
        destination = _ADMIN_BACKUP_DIR / f"{label}-{stamp}.json"
        shutil.copy2(path, destination)
        os.chmod(destination, 0o600)
        matches = sorted(_ADMIN_BACKUP_DIR.glob(f"{label}-*.json"), key=lambda x: x.stat().st_mtime, reverse=True)
        for old in matches[15:]: old.unlink(missing_ok=True)
    except Exception as exc:
        print("WARNING: config backup failed:", str(exc)[:160])

def _admin_read_json(path, default):
    try:
        return _admin_json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default

def _load_admin_api_keys():
    saved = _admin_read_json(_ADMIN_KEYS_FILE, {})
    if not isinstance(saved, dict):
        return
    for name in _ADMIN_KEY_FIELDS:
        value = saved.get(name)
        if isinstance(value, str) and value.strip():
            # GEMINI_SELECTION_AUDIT_V1: a key saved here is an explicit
            # admin choice, so it clears any earlier Remove marker for it.
            _ADMIN_REMOVED_ENV_KEYS.discard(name)
            # Admin-saved credentials intentionally take precedence over .env.
            _admin_os.environ[name] = value.strip()
    enabled = saved.get("CLOUDFLARE_AI_ENABLED")
    if isinstance(enabled, bool):
        _admin_os.environ["CLOUDFLARE_AI_ENABLED"] = "1" if enabled else "0"
    model = saved.get("CLOUDFLARE_AI_MODEL")
    if isinstance(model, str) and model.strip():
        _admin_os.environ["CLOUDFLARE_AI_MODEL"] = model.strip()

# GEMINI_SELECTION_AUDIT_V1: env names the admin explicitly Removed from
# the panel. _load_app_env() must not resurrect them from .env in
# the same process run — without this, Remove was undone on the very next
# render (the route tail reloads .env). A restart still restores a .env
# key, which is why Remove also warns about .env in the UI.
_ADMIN_REMOVED_ENV_KEYS = set()


def _dotenv_value(name):
    """Value of one key in the app's .env file ("" if absent). Read-only;
    only used to tell the admin honestly that a removed key still lives there."""
    try:
        for raw in (BASE / ".env").read_text(encoding="utf-8-sig").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            key, value = line.split("=", 1)
            if key.strip() == name:
                return value.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


# Load saved server-side API settings at startup.
_load_admin_api_keys()


# Use a persistent random session secret rather than Flask's development default.
try:
    _secret_value = _ADMIN_SECRET_FILE.read_text(encoding="utf-8").strip()
except OSError:
    _secret_value = ""
if not _secret_value:
    _secret_value = _admin_secrets.token_urlsafe(48)
    _ADMIN_SECRET_FILE.write_text(_secret_value + "\n", encoding="utf-8")
    _ADMIN_OS_CHMOD = getattr(__import__("os"), "chmod")
    _ADMIN_OS_CHMOD(_ADMIN_SECRET_FILE, 0o600)
app.secret_key = _admin_os.environ.get("APP_SECRET") or _secret_value
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# BGM_ADMIN_V1 / SUPPLIER_CLIP_V1: raised so a music file up to the
# 50 MB BGM cap and a supplier clip up to its 200 MB cap can reach
# their routes (Flask 413s before the view otherwise). Every other
# upload keeps its own smaller cap (thumbnail 2 MB, etc.).
app.config["MAX_CONTENT_LENGTH"] = 210 * 1024 * 1024

# UPLOAD_FEEDBACK_V1: an over-size upload used to die as a bare HTML
# 413 the page could not explain ("only loading"). API uploads now
# get a Bangla JSON reason the page shows as-is.
@app.errorhandler(413)
def _upload_too_large(_error):
    if request.path.startswith("/api/"):
        return _ad_video_json(
            {"error": "ফাইলটা বেশি বড় — ছোট ফাইল দিন।"}, 413)
    return ("ফাইলটা বেশি বড় — ছোট ফাইল দিয়ে আবার চেষ্টা করুন।", 413)

def _admin_csrf():
    token = session.get("_admin_csrf")
    if not token:
        token = _admin_secrets.token_urlsafe(32)
        session["_admin_csrf"] = token
    return token

def _admin_csrf_ok():
    supplied = request.form.get("csrf_token", "")
    stored = session.get("_admin_csrf", "")
    return bool(supplied and stored and _admin_hmac.compare_digest(supplied, stored))

def _admin_logged_in():
    return session.get("admin_logged_in") is True

@app.before_request
def _admin_login_required():
    # ADMIN_ONLY_V1: no public page — every route except login/static/health
    # needs admin login. Opening http://127.0.0.1:8787 asks for login first.
    path = request.path
    if path == "/admin/login" or path == "/health" or path.startswith("/static/"):
        return None
    if not _admin_logged_in():
        # DEMO1_UI_V1: the generate page's AJAX helpers need honest JSON,
        # not a login HTML page they cannot parse. Still admin-only.
        if path in ("/api/product-preview", "/admin/voice-preview") and (
                request.headers.get("X-Requested-With") == "XMLHttpRequest"
                or "application/json" in (request.headers.get("Accept") or "")):
            return jsonify({"ok": False, "error": "আগে লগইন করুন।"}), 401
        return redirect(url_for("_admin_login"))
    return None

def _admin_key_status(name):
    _load_app_env()
    return bool(_admin_os.environ.get(name, "").strip())

@app.after_request
def _admin_no_cache(response):
    if request.path.startswith("/admin"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response

@app.route("/admin/login", methods=["GET", "POST"])
def _admin_login():
    error = ""
    auth = _admin_read_json(_ADMIN_AUTH_FILE, {})
    password_hash = auth.get("password_hash", "") if isinstance(auth, dict) else ""
    no_password = not password_hash
    if request.method == "POST":
        if not _admin_csrf_ok():
            error = "ফর্মের নিরাপত্তা যাচাই ব্যর্থ হয়েছে। পেজ রিফ্রেশ করে আবার চেষ্টা করুন।"
        elif no_password:
            # FIRST_SETUP_V1: fresh install has no admin password yet — let the
            # user set one (min 12 chars) from the login page itself, then log in.
            new_password = request.form.get("new_password", "")
            confirm = request.form.get("confirm_password", "")
            if len(new_password) < 12:
                error = "নতুন পাসওয়ার্ড কমপক্ষে ১২ অক্ষরের হতে হবে।"
            elif new_password != confirm:
                error = "দুটি পাসওয়ার্ড মিলছে না।"
            else:
                _ADMIN_AUTH_FILE.write_text(
                    _admin_json.dumps(
                        {"password_hash": _admin_generate_password_hash(new_password)},
                        indent=2,
                    ) + "\n",
                    encoding="utf-8",
                )
                _admin_os.chmod(_ADMIN_AUTH_FILE, 0o600)
                session.clear()
                session["admin_logged_in"] = True
                session["_admin_csrf"] = _admin_secrets.token_urlsafe(32)
                return redirect(url_for("_admin_panel"))
        else:
            password = request.form.get("password", "")
            if _admin_check_password_hash(password_hash, password):
                session.clear()
                session["admin_logged_in"] = True
                session["_admin_csrf"] = _admin_secrets.token_urlsafe(32)
                return redirect(url_for("_admin_panel"))
            error = "পাসওয়ার্ড সঠিক নয়।"
    return render_template("admin_login.html", error=error, csrf=_admin_csrf(), no_password=no_password)

@app.route("/admin/logout", methods=["POST"])
def _admin_logout():
    if not _admin_logged_in():
        return redirect(url_for("_admin_login"))
    if not _admin_csrf_ok():
        abort(400)
    session.clear()
    return redirect(url_for("_admin_login"))

@app.route("/admin", methods=["GET", "POST"])
def _admin_panel():
    if not _admin_logged_in():
        return redirect(url_for("_admin_login"))

    message = ""
    if request.method == "POST":
        if not _admin_csrf_ok():
            abort(400)

        action = request.form.get("action", "")
        saved = _admin_read_json(_ADMIN_KEYS_FILE, {})
        if not isinstance(saved, dict):
            saved = {}

        if action == "save_keys":
            changed = 0
            for name in _ADMIN_KEY_FIELDS:
                value = request.form.get("api_" + name, "").strip()
                if value:
                    saved[name] = value
                    _admin_os.environ[name] = value
                    changed += 1

            _admin_backup_local(_ADMIN_KEYS_FILE, "api_keys")
            _ADMIN_KEYS_FILE.write_text(
                _admin_json.dumps(saved, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            _admin_os.chmod(_ADMIN_KEYS_FILE, 0o600)
            _load_admin_api_keys()
            message = "API key সংরক্ষণ করা হয়েছে।" if changed else "কোনো নতুন key দেওয়া হয়নি; আগের key অপরিবর্তিত আছে।"

        elif action == "save_cloudflare":
            account_id = request.form.get("api_CLOUDFLARE_ACCOUNT_ID", "").strip()
            token = request.form.get("api_CLOUDFLARE_API_TOKEN", "").strip()
            model = request.form.get("cloudflare_model", "@cf/black-forest-labs/flux-2-klein-4b").strip()
            enabled = request.form.get("cloudflare_enabled") == "yes"
            if account_id and not re.fullmatch(r"[a-fA-F0-9]{32}", account_id):
                message = "Cloudflare Account ID ৩২ অক্ষরের hexadecimal ID হতে হবে।"
            elif token and len(token) > 4096:
                message = "Cloudflare Token অস্বাভাবিক দীর্ঘ।"
            elif model not in ("@cf/black-forest-labs/flux-2-klein-4b", "@cf/black-forest-labs/flux-2-klein-9b"):
                message = "Cloudflare model নির্বাচনটি বৈধ নয়।"
            else:
                for name, value in (("CLOUDFLARE_ACCOUNT_ID", account_id), ("CLOUDFLARE_API_TOKEN", token)):
                    if value:
                        saved[name] = value
                        _admin_os.environ[name] = value
                saved["CLOUDFLARE_AI_ENABLED"] = enabled
                saved["CLOUDFLARE_AI_MODEL"] = model
                _admin_os.environ["CLOUDFLARE_AI_ENABLED"] = "1" if enabled else "0"
                _admin_os.environ["CLOUDFLARE_AI_MODEL"] = model
                _admin_backup_local(_ADMIN_KEYS_FILE, "api_keys")
                _ADMIN_KEYS_FILE.write_text(_admin_json.dumps(saved, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                _admin_os.chmod(_ADMIN_KEYS_FILE, 0o600)
                _load_admin_api_keys()
                message = "Cloudflare settings সংরক্ষণ হয়েছে। Image generation " + ("চালু" if enabled else "বন্ধ") + " আছে।"

        elif action == "test_cloudflare":
            account_id = (request.form.get("api_CLOUDFLARE_ACCOUNT_ID", "").strip() or str(saved.get("CLOUDFLARE_ACCOUNT_ID", "")).strip() or _admin_os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip())
            token = (request.form.get("api_CLOUDFLARE_API_TOKEN", "").strip() or str(saved.get("CLOUDFLARE_API_TOKEN", "")).strip() or _admin_os.environ.get("CLOUDFLARE_API_TOKEN", "").strip())
            if not account_id or not token:
                message = "Test করার আগে Account ID ও Token দিন অথবা আগে Save করুন।"
            elif not re.fullmatch(r"[a-fA-F0-9]{32}", account_id):
                message = "Cloudflare Account ID ৩২ অক্ষরের hexadecimal ID হতে হবে।"
            else:
                try:
                    test_response = requests.get(
                        f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/models/search",
                        headers={"Authorization": "Bearer " + token},
                        params={"search": "flux-2-klein-4b", "per_page": 1}, timeout=15)
                    body = test_response.json()
                    if test_response.status_code == 200 and body.get("success") is True:
                        message = "Cloudflare connection সফল। এটি শুধু model-list পরীক্ষা করেছে, ছবি তৈরি করেনি।"
                    elif test_response.status_code in (401, 403):
                        message = "Cloudflare authentication/permission ব্যর্থ। Token permission ও Account ID পরীক্ষা করুন।"
                    else:
                        message = f"Cloudflare test ব্যর্থ (HTTP {test_response.status_code}); Account/permission পরীক্ষা করুন।"
                except Exception as exc:
                    message = "Cloudflare test-এ সংযোগ ব্যর্থ: " + str(exc)[:160]


        elif action == "save_gemini_key":
            # GEMINI_VOICE_SLOTS_V1: save one Gemini voice slot (1-8) from the
            # admin panel. Takes effect immediately — _load_admin_api_keys()
            # reloads it into the environment, no restart needed.
            try:
                slot_n = int(request.form.get("gemini_slot", ""))
            except (TypeError, ValueError):
                slot_n = 0
            value = request.form.get("api_key_value", "").strip()
            if slot_n < 1 or slot_n > GEMINI_VOICE_SLOT_COUNT:
                message = "Gemini slot ১–৮ এর মধ্যে হতে হবে।"
            elif not value:
                message = "আগে Gemini API key লিখুন।"
            elif len(value) > 4096:
                message = "API key অস্বাভাবিক দীর্ঘ।"
            else:
                env_name = _gemini_voice_key_env(slot_n)
                saved[env_name] = value
                _admin_os.environ[env_name] = value
                _admin_backup_local(_ADMIN_KEYS_FILE, "api_keys")
                _ADMIN_KEYS_FILE.write_text(
                    _admin_json.dumps(saved, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                _admin_os.chmod(_ADMIN_KEYS_FILE, 0o600)
                _load_admin_api_keys()
                message = f"Gemini TTS অ্যাকাউন্ট {slot_n}-এর key সংরক্ষণ হয়েছে।"

        elif action == "remove_key":
            # GEMINI_VOICE_SLOTS_V1: delete a saved key (admin store + runtime
            # environment) so it leaves the voice fallback order at once.
            env_name = request.form.get("key_name", "").strip()
            if env_name not in _ADMIN_KEY_FIELDS:
                message = "এই key মুছে ফেলা যাবে না।"
            elif env_name not in saved and not (_admin_os.environ.get(env_name) or "").strip():
                message = "এই key আগে থেকেই বসানো নেই।"
            else:
                label = _ADMIN_KEY_FIELDS.get(env_name, env_name)
                saved.pop(env_name, None)
                _admin_os.environ.pop(env_name, None)
                # GEMINI_SELECTION_AUDIT_V1: stop .env resurrecting this key
                # in the running process (see _ADMIN_REMOVED_ENV_KEYS).
                _ADMIN_REMOVED_ENV_KEYS.add(env_name)
                _admin_backup_local(_ADMIN_KEYS_FILE, "api_keys")
                _ADMIN_KEYS_FILE.write_text(
                    _admin_json.dumps(saved, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                _admin_os.chmod(_ADMIN_KEYS_FILE, 0o600)
                _load_admin_api_keys()
                message = f"{label} মুছে ফেলা হয়েছে।"
                if _dotenv_value(env_name):
                    message += (" একই key .env ফাইলেও আছে — .env থেকে না মুছলে "
                                "রিস্টার্টের পর আবার ফিরে আসবে।")

        elif action == "test_gemini_key":
            # GEMINI_VOICE_SLOTS_V1: test one Gemini voice slot with a tiny
            # real TTS call. Tests the pasted key if given, otherwise the
            # saved key — the pasted key is NOT saved. Full key is never
            # shown or logged; errors pass through _admin_clean_log.
            try:
                slot_n = int(request.form.get("gemini_slot", ""))
            except (TypeError, ValueError):
                slot_n = 0
            pasted = request.form.get("api_key_value", "").strip()
            if slot_n < 1 or slot_n > GEMINI_VOICE_SLOT_COUNT:
                message = "Gemini slot ১–৮ এর মধ্যে হতে হবে।"
            else:
                env_name = _gemini_voice_key_env(slot_n)
                provider = _gemini_voice_provider(slot_n)
                saved_key = str(saved.get(env_name, "") or "").strip() or _admin_os.environ.get(env_name, "").strip()
                key_to_test = pasted or saved_key
                if not key_to_test:
                    message = f"অ্যাকাউন্ট {slot_n}-এর key বসানো নেই — ঘরে key লিখে Test চাপুন, অথবা Save করে তারপর Test করুন।"
                elif len(key_to_test) > 4096:
                    message = "API key অস্বাভাবিক দীর্ঘ।"
                else:
                    previous = _admin_os.environ.get(env_name)
                    _admin_os.environ[env_name] = key_to_test
                    fd, temp_name = _admin_tempfile.mkstemp(prefix="ai-video-gemini-test-", suffix=".mp3")
                    _admin_os.close(fd)
                    try:
                        _tts_call(provider, "This is a Gemini voice test.", temp_name)
                        if not Path(temp_name).is_file() or Path(temp_name).stat().st_size < 100:
                            raise RuntimeError("No valid audio output was produced.")
                        message = f"SUCCESS: Gemini TTS অ্যাকাউন্ট {slot_n} কাজ করছে।"
                    except Exception as exc:
                        err = _admin_clean_log(f"{type(exc).__name__}: {str(exc)}")
                        if "cooldown active" in err:
                            # GEMINI_SELECTION_AUDIT_V1: the slot is on
                            # cooldown from an earlier 429 — the key was not
                            # even tried, so say that instead of "test failed".
                            message = (f"Gemini TTS অ্যাকাউন্ট {slot_n} এখন cooldown-এ আছে "
                                       "(আগের 429-এর পর)। কিছুক্ষণ পরে আবার Test করুন।")
                        elif "429" in err or "সীমা শেষ" in err or "quota" in err.lower():
                            message = f"Gemini TTS অ্যাকাউন্ট {slot_n}-এর quota শেষ (429)। অন্য অ্যাকাউন্টের key ব্যবহার করুন।"
                        elif "400" in err or "401" in err or "403" in err or "API key not valid" in err:
                            message = f"Gemini TTS অ্যাকাউন্ট {slot_n}-এর key সঠিক নয় (authentication ব্যর্থ)।"
                        else:
                            message = f"Gemini TTS অ্যাকাউন্ট {slot_n} test ব্যর্থ: " + err[:200]
                    finally:
                        try:
                            Path(temp_name).unlink(missing_ok=True)
                        except OSError:
                            pass
                        if previous is None:
                            _admin_os.environ.pop(env_name, None)
                        else:
                            _admin_os.environ[env_name] = previous

        else:
            abort(400)

    _load_app_env()
    rows = [
        {
            "name": name,
            "label": label,
            "configured": _admin_key_status(name),
            "masked_key": (("••••••" + _admin_os.environ.get(name, "").strip()[-4:])
                           if _admin_os.environ.get(name, "").strip() else "—"),
        }
        for name, label in _ADMIN_KEY_FIELDS.items()
    ]


    # GEMINI_VOICE_SLOTS_V1: the 8 Gemini voice slots, in order, for the panel.
    gemini_slots = []
    for slot_n in range(1, GEMINI_VOICE_SLOT_COUNT + 1):
        env_name = _gemini_voice_key_env(slot_n)
        slot_row = next((r for r in rows if r["name"] == env_name), None)
        gemini_slots.append({
            "slot": slot_n,
            "name": env_name,
            "label": f"Gemini TTS (Voice - Account {slot_n})",
            "configured": bool(slot_row and slot_row["configured"]),
            "masked_key": (slot_row["masked_key"] if slot_row else "—"),
        })

    return render_template(
        "admin_panel.html",
        keys=rows,
        gemini_slots=gemini_slots,
        settings_cloudflare_enabled=(str(_admin_os.environ.get("CLOUDFLARE_AI_ENABLED", "0")).lower() in ("1", "true", "yes", "on")),
        settings_cloudflare_model=_admin_os.environ.get("CLOUDFLARE_AI_MODEL", "@cf/black-forest-labs/flux-2-klein-4b"),
        csrf=_admin_csrf(),
        message=message,
    )




# ADMIN_CONTROL_CENTER_V1
import platform as _admin_platform
import shutil as _admin_shutil
import tempfile as _admin_tempfile
from werkzeug.security import generate_password_hash as _admin_generate_password_hash

_ADMIN_SETTINGS_FILE = _ADMIN_ROOT / ".admin_settings.json"

_ADMIN_MODEL_FIELDS = {
    "GEMINI_TTS_MODEL": ("Gemini মডেল", "gemini-2.5-flash-preview-tts"),
    "GEMINI_TTS_VOICE": ("Gemini ভয়েসের নাম", "Kore"),
    "GEMINI_TTS_MAX_WAIT": ("Gemini-র জন্য সর্বোচ্চ অপেক্ষা (সেকেন্ড)", "60"),
    "AD_TTS_ORDER": ("স্বয়ংক্রিয় ভয়েসের ক্রম", "gemini,gemini2,gemini3,gemini4,gemini5,gemini6,gemini7,gemini8,edge"),
    "EDGE_TTS_VOICE_BN": ("Edge বাংলা ভয়েস", "bn-BD-NabanitaNeural"),
    "VIDEO_FPS": ("ভিডিও FPS", "24"),
    "BGM_VOLUME": ("BGM-এর ভলিউম", "0.12"),
    "VOICE_COST_PER_1K_CHARS_USD": ("প্রতি ১০০০ অক্ষরে আনুমানিক খরচ (USD)", "0"),
}

def _load_admin_settings():
    data = _admin_read_json(_ADMIN_SETTINGS_FILE, {})
    if not isinstance(data, dict):
        data = {}
    models = data.get("models", {})
    if isinstance(models, dict):
        for key in _ADMIN_MODEL_FIELDS:
            value = models.get(key)
            if isinstance(value, str) and value.strip():
                _admin_os.environ[key] = value.strip()
    return data

def _admin_settings():
    return _load_admin_settings()

def _admin_clean_log(text):
    for name in (*_ADMIN_KEY_FIELDS.keys(), "GEMINI_TTS_API_KEY"):
        secret = _admin_os.environ.get(name, "").strip()
        if secret:
            text = text.replace(secret, "[REDACTED]")
    text = re.sub(r"(?i)(authorization:\s*bearer\s+)\S+", r"\1[REDACTED]", text)
    return text

def _admin_control_data():
    settings = _load_admin_settings()
    models = settings.get("models", {})
    if not isinstance(models, dict):
        models = {}

    model_rows = []
    for name, (label, default) in _ADMIN_MODEL_FIELDS.items():
        model_rows.append({
            "name": name,
            "label": label,
            "value": models.get(name) or _admin_os.environ.get(name) or default,
        })

    with _AD_VIDEO_JOBS_LOCK:
        jobs = []
        for job_id, job in sorted(
            _AD_VIDEO_JOBS.items(),
            key=lambda pair: pair[1].get("updated_at", 0),
            reverse=True,
        )[:20]:
            jobs.append({
                "id": job_id,
                "status": str(job.get("status", "")),
                "progress": int(job.get("progress", 0) or 0),
                "stage": str(job.get("stage", ""))[:160],
                "current_step": _render_current_step_label(
                    job.get("progress", 0), job.get("status", "")),
                "voice_provider": str(job.get("voice_provider", "—")),
                "variation": job.get("variation") if isinstance(job.get("variation"), dict) else {},
                "error": _admin_clean_log(str(job.get("error", "")))[:350],
                "product_title": str((job.get("product") or {}).get("title") or "Untitled product")[:180],
                # SOCIAL_MEDIA_POSTING_V1: finished video filename (if any)
                # so Jobs & Logs can link straight to the Post page.
                "video": (Path(str(job.get("video") or "")).name if job.get("video") else None),
                "scenes": job.get("scenes", []) if isinstance(job.get("scenes", []), list) else [],
                "updated": time.strftime(
                    "%Y-%m-%d %H:%M:%S",
                    time.localtime(job.get("updated_at", time.time())),
                ),
            })

    log_path = Path("/tmp/ai-video-tts.log")
    log_text = "No log file found. If the server runs in a terminal, check that terminal output."
    if log_path.is_file():
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-60:]
            log_text = _admin_clean_log("\n".join(lines))
        except OSError as exc:
            log_text = "Cannot read log: " + str(exc)[:200]

    usage = _admin_shutil.disk_usage(_ADMIN_ROOT)
    # ADMIN_UI_FIX_V1: dashboard stat cards show real counts only
    # (finished videos on disk, posted/scheduled posts, BGM tracks).
    _dash_counts = {"videos": 0, "posted": 0, "scheduled": 0, "bgm_tracks": 0}
    try:
        _out_dir = _ADMIN_ROOT / "output"
        if _out_dir.is_dir():
            _dash_counts["videos"] = sum(
                1 for _f in _out_dir.iterdir()
                if _f.is_file() and _f.suffix.lower() == ".mp4")
    except OSError:
        pass
    try:
        for _post in _schedule_load().get("posts", []):
            if not isinstance(_post, dict):
                continue
            if _post.get("status") == "scheduled":
                _dash_counts["scheduled"] += 1
            elif _post.get("status") in ("sent", "partial"):
                _dash_counts["posted"] += 1
    except Exception:
        pass
    # FULL_SWEEP_V1: post-now posts live in history, not scheduled;
    # count successful history entries (scheduled sends are recorded
    # there too, so history is the single source when it has data).
    try:
        _hist_posted = sum(
            1 for _e in _post_history()
            if any(isinstance(_r, dict) and _r.get("ok")
                   for _r in (_e.get("results") or [])))
        if _hist_posted:
            _dash_counts["posted"] = _hist_posted
    except Exception:
        pass
    try:
        _bgm_folder = _ADMIN_ROOT / "assets" / "bgm"
        if _bgm_folder.is_dir():
            _dash_counts["bgm_tracks"] = sum(
                1 for _f in _bgm_folder.iterdir()
                if _f.is_file() and _f.suffix.lower() in (".mp3", ".wav", ".m4a", ".ogg"))
        if (_ADMIN_ROOT / "assets" / "background.mp3").is_file():
            _dash_counts["bgm_tracks"] += 1
    except OSError:
        pass
    system = {
        "counts": _dash_counts,
        "python": _admin_platform.python_version(),
        "platform": _admin_platform.platform(),
        "disk_total": round(usage.total / (1024**3), 2),
        "disk_free": round(usage.free / (1024**3), 2),
        "usage": _api_usage_summary(),
    }
    return settings, model_rows, jobs, log_text, system

@app.route("/admin/control", methods=["GET", "POST"])
def _admin_control_center():
    if not _admin_logged_in():
        return redirect(url_for("_admin_login"))

    message = session.pop("_admin_flash_message", "")
    if request.method == "POST":
        if not _admin_csrf_ok():
            abort(400)

        action = request.form.get("action", "")
        settings = _admin_settings()
        if not isinstance(settings, dict):
            settings = {}

        if action == "save_settings":
            voice_default = request.form.get("default_voice_provider", settings.get("default_voice_provider", "auto")).strip().lower()
            if voice_default not in (("auto", "edge") + GEMINI_VOICE_PROVIDERS):
                message = "Invalid Voice Provider."
            else:
                models = settings.get("models", {})
                if not isinstance(models, dict):
                    models = {}
                submitted = {}
                valid = True
                for key in _ADMIN_MODEL_FIELDS:
                    value = request.form.get("model_" + key, "").strip()
                    if not value:
                        continue
                    if len(value) > 240:
                        message = f"{key} value too long."
                        valid = False
                        break
                    if key == "GEMINI_TTS_MAX_WAIT":
                        try:
                            number = int(value)
                            if number < 1 or number > 600:
                                raise ValueError()
                        except ValueError:
                            message = f"{key} must be an integer between 1 and 600."
                            valid = False
                            break
                    if key == "VIDEO_FPS" and value not in ("24", "30"):
                        message = "FPS must be 24 or 30."
                        valid = False
                        break
                    if key == "BGM_VOLUME":
                        try:
                            number = float(value)
                            if not 0 <= number <= 1: raise ValueError()
                            value = str(number)
                        except ValueError:
                            message = "BGM volume must be from 0 to 1."
                            valid = False
                            break
                    if key == "VOICE_COST_PER_1K_CHARS_USD":
                        try:
                            number = float(value)
                            if number < 0 or number > 1000: raise ValueError()
                            value = str(number)
                        except ValueError:
                            message = f"{key} must be between 0 and 1000."
                            valid = False
                            break
                    if key == "AD_TTS_ORDER":
                        values = [part.strip().lower() for part in value.split(",") if part.strip()]
                        allowed = {"edge"} | set(GEMINI_VOICE_PROVIDERS)
                        if not values or any(part not in allowed for part in values):
                            message = "Fallback order accepts " + ", ".join(list(GEMINI_VOICE_PROVIDERS) + ["edge"]) + "."
                            valid = False
                            break
                        value = ",".join(dict.fromkeys(values))
                        if "edge" not in value.split(","):
                            value += ",edge"
                    submitted[key] = value

                if valid:
                    models.update(submitted)
                    settings["models"] = models
                    settings["default_voice_provider"] = voice_default
                    _admin_backup_local(_ADMIN_SETTINGS_FILE, "settings")
                    _ADMIN_SETTINGS_FILE.write_text(
                        _admin_json.dumps(settings, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )
                    _admin_os.chmod(_ADMIN_SETTINGS_FILE, 0o600)
                    _load_admin_settings()
                    message = "Settings saved. Refresh the main page to apply provider defaults."

        elif action == "test_api":
            provider = request.form.get("test_provider", "").strip().lower()
            try:
                _load_app_env()
                if provider in (("edge",) + GEMINI_VOICE_PROVIDERS):
                    fd, temp_name = _admin_tempfile.mkstemp(prefix="ai-video-admin-test-", suffix=".mp3")
                    _admin_os.close(fd)
                    try:
                        _tts_call(provider, "This is an API voice test.", temp_name)
                        if not Path(temp_name).is_file() or Path(temp_name).stat().st_size < 100:
                            raise RuntimeError("No valid audio output was produced.")
                        message = f"SUCCESS: {provider.upper()} voice API generated test audio."
                    finally:
                        try:
                            Path(temp_name).unlink(missing_ok=True)
                        except OSError:
                            pass
                else:
                    raise RuntimeError("Choose a valid Voice provider.")
            except Exception as exc:
                message = "API TEST FAILED: " + _admin_clean_log(
                    f"{type(exc).__name__}: {str(exc)}"
                )[:450]

        elif action == "change_password":
            from werkzeug.security import check_password_hash
            current = request.form.get("current_password", "")
            new_password = request.form.get("new_password", "")
            confirm = request.form.get("confirm_password", "")
            auth = _admin_read_json(_ADMIN_AUTH_FILE, {})
            stored_hash = auth.get("password_hash", "") if isinstance(auth, dict) else ""
            if not stored_hash or not check_password_hash(stored_hash, current):
                message = "Current password is incorrect."
            elif len(new_password) < 12:
                message = "New password must contain at least 12 characters."
            elif new_password != confirm:
                message = "New passwords do not match."
            else:
                _ADMIN_AUTH_FILE.write_text(
                    _admin_json.dumps(
                        {"password_hash": _admin_generate_password_hash(new_password)},
                        indent=2,
                    ) + "\n",
                    encoding="utf-8",
                )
                _admin_os.chmod(_ADMIN_AUTH_FILE, 0o600)
                message = "Admin password changed."

        elif action == "restore_settings":
            upload = request.files.get("settings_file")
            if not upload or not upload.filename:
                message = "Choose a settings backup file first."
            else:
                try:
                    data = _admin_json.loads(upload.read(128 * 1024 + 1).decode("utf-8"))
                    if not isinstance(data, dict) or not isinstance(data.get("models", {}), dict):
                        raise ValueError("Invalid settings file.")
                    models = {
                        k: str(v)[:240]
                        for k, v in data.get("models", {}).items()
                        if k in _ADMIN_MODEL_FIELDS and isinstance(v, str)
                    }
                    voice_default = data.get("default_voice_provider", "auto")
                    if voice_default not in (("auto", "edge") + GEMINI_VOICE_PROVIDERS):
                        # Old backups may name a removed provider; Auto is
                        # the same fallback the voice selector applies.
                        voice_default = "auto"
                    settings = {
                        "models": models,
                        "default_voice_provider": voice_default,
                    }
                    _admin_backup_local(_ADMIN_SETTINGS_FILE, "settings")
                    _ADMIN_SETTINGS_FILE.write_text(
                        _admin_json.dumps(settings, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )
                    _admin_os.chmod(_ADMIN_SETTINGS_FILE, 0o600)
                    _load_admin_settings()
                    message = "Settings restored. API keys are not included in this backup."
                except Exception as exc:
                    message = "Restore failed: " + str(exc)[:250]

        else:
            abort(400)

    if request.method == "POST":
        return_to = request.form.get("return_to", "")
        allowed_returns = {
            "/admin/control", "/admin/voice-settings",
            "/admin/api-test", "/admin/jobs", "/admin/video-settings",
            "/admin/backup", "/admin/security", "/admin/usage",
            "/admin/library", "/admin/batch",
        }
        if return_to in allowed_returns:
            session["_admin_flash_message"] = message or "কাজ সম্পন্ন হয়েছে।"
            return redirect(return_to)

    settings, model_rows, jobs, log_text, system = _admin_control_data()
    return render_template(
        "admin_control.html",
        csrf=_admin_csrf(),
        message=message,
        settings=settings,
        model_rows=model_rows,
        jobs=jobs,
        log_text=log_text,
        system=system,
    )

@app.route("/admin/control/settings-backup", methods=["GET"])
def _admin_control_settings_backup():
    if not _admin_logged_in():
        return redirect(url_for("_admin_login"))
    settings = _admin_settings()
    # Exports settings/model selection only, never API keys or service-account credentials.
    body = _admin_json.dumps(settings, ensure_ascii=False, indent=2) + "\n"
    return Response(
        body,
        mimetype="application/json",
        headers={"Content-Disposition": "attachment; filename=ai-video-settings-backup.json"},
    )




# ADMIN_MENU_PAGES_V1
def _admin_page_context():
    settings, model_rows, jobs, log_text, system = _admin_control_data()
    return {
        "csrf": _admin_csrf(),
        "message": session.pop("_admin_flash_message", ""),
        "settings": settings,
        "model_rows": model_rows,
        "jobs": jobs,
        "log_text": log_text,
        "system": system,
    }

def _admin_page_allowed():
    if not _admin_logged_in():
        return redirect(url_for("_admin_login"))
    return None


@app.route("/admin/voice-settings", methods=["GET"])
def _admin_voice_settings():
    denied = _admin_page_allowed()
    if denied:
        return denied
    ctx = _admin_page_context()
    ctx["model_rows"] = [x for x in ctx["model_rows"] if x["name"] in (
        "GEMINI_TTS_MODEL", "GEMINI_TTS_VOICE", "GEMINI_TTS_MAX_WAIT",
        "AD_TTS_ORDER", "VOICE_COST_PER_1K_CHARS_USD",
    )]
    preview_name = session.get("_admin_voice_preview", "")
    ctx["preview_url"] = url_for("_admin_voice_preview_file", filename=preview_name) if re.fullmatch(r"[a-f0-9]{32}\.mp3", preview_name) else ""
    return render_template("admin_voice.html", **ctx)

@app.route("/admin/api-test", methods=["GET"])
def _admin_api_test_page():
    denied = _admin_page_allowed()
    if denied:
        return denied
    return render_template("admin_api_test.html", **_admin_page_context())

@app.route("/admin/jobs", methods=["GET"])
def _admin_jobs_page():
    denied = _admin_page_allowed()
    if denied:
        return denied
    return render_template("admin_jobs.html", **_admin_page_context())

# SOCIAL_MEDIA_POSTING_V1
# Post finished videos (OUT/product_ad_*.mp4) to Facebook Page, Instagram
# Reels, TikTok, YouTube and Telegram from this admin panel.
# - Every platform needs the USER's own developer app / OAuth client
#   (Meta app, TikTok developer app, Google Cloud OAuth client). This app
#   never creates those and never ships a shared/found key.
# - Tokens + OAuth client secrets live ONLY in .social_accounts.json
#   (chmod 600, gitignored, same family as .api_keys.json). They are
#   never logged, never shown in full (masked like the Gemini keys:
#   "••••••" + last 4), and never leave the server except to the
#   provider they belong to.
# - Captions come ONLY from the user's own job scenes / product title.
#   Nothing here invents a discount, offer or urgency claim.
# - Endpoint shapes were checked against the providers' own docs
#   (2026-12-01): FB graph-video multipart /{page-id}/videos; IG
#   resumable container (media_type=REELS, upload_type=resumable ->
#   rupload -> poll status_code -> media_publish); TikTok Content
#   Posting API /v2/post/publish/video/init/ FILE_UPLOAD chunked PUT +
#   /v2/post/publish/status/fetch/; YouTube Data API v3 resumable
#   videos.insert; Telegram Bot API sendVideo. NO live post has been
#   made from this VM (no real accounts/keys) — donal must live-check
#   each platform on his PC.
_SOCIAL_FILE = _ADMIN_ROOT / ".social_accounts.json"
_SOCIAL_GRAPH_VERSION = "v21.0"
_SOCIAL_PLATFORMS = {
    "facebook": {"label": "Facebook Page", "kind": "oauth"},
    "instagram": {"label": "Instagram Reels", "kind": "oauth"},
    "tiktok": {"label": "TikTok", "kind": "oauth"},
    "youtube": {"label": "YouTube", "kind": "oauth"},
    "telegram": {"label": "Telegram", "kind": "bot"},
}
# SOCIAL_MEDIA_POSTING_V1: no public posting API — manual only, never faked.
_SOCIAL_MANUAL_ONLY = {
    "whatsapp": "WhatsApp — কোনো public posting API নেই; ভিডিও ডাউনলোড করে WhatsApp অ্যাপ থেকে পোস্ট করুন।",
    "likee": "Likee — কোনো public posting API নেই; ভিডিও ডাউনলোড করে Likee অ্যাপ থেকে পোস্ট করুন।",
    "snackvideo": "SnackVideo — কোনো public posting API নেই; ভিডিও ডাউনলোড করে SnackVideo অ্যাপ থেকে পোস্ট করুন।",
    "imo": "IMO — কোনো public posting API নেই; ভিডিও ডাউনলোড করে IMO অ্যাপ থেকে পোস্ট করুন।",
}
_SOCIAL_MANUAL_NAMES = {"whatsapp": "WhatsApp", "likee": "Likee",
                        "snackvideo": "SnackVideo", "imo": "IMO"}


# SOCIAL_REMOVE_SAFETY_V1: Remove asks first, and a removed account can
# always be re-added — the flash after a removal carries a button that
# jumps straight to that platform's connect form. Remove deletes ONLY
# the account row (its token); the saved Client ID/Secret survives, so
# re-adding needs just the token step (Facebook) or Connect again.
_SOCIAL_READD_HINT = {
    "facebook": "আবার যুক্ত করতে নিচের 'Token দিয়ে যুক্ত করুন'-এ নতুন token বসাতে হবে।",
    "instagram": "আবার যুক্ত করতে নিচের 'Token দিয়ে যুক্ত করুন'-এ নতুন token বসাতে হবে।",
    "tiktok": "আবার যুক্ত করতে আবার Connect করতে হবে।",
    "youtube": "আবার যুক্ত করতে আবার Connect করতে হবে।",
    "telegram": "আবার যুক্ত করতে bot token ও channel আবার বসাতে হবে।",
}


def _social_readd_anchor(platform):
    """Anchor of the form that re-adds this platform (token paste for
    Facebook, the platform's own card — client form + Connect — else)."""
    return {"facebook": "fb-token-paste", "instagram": "ig-token-paste"}.get(platform, "platform-" + str(platform))


_BN_DIGITS = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")
_BN_MONTHS = ("জানুয়ারি", "ফেব্রুয়ারি", "মার্চ", "এপ্রিল", "মে", "জুন",
              "জুলাই", "আগস্ট", "সেপ্টেম্বর", "অক্টোবর", "নভেম্বর", "ডিসেম্বর")


def _bn_digits(value):
    """ASCII digits -> Bangla numerals (display only)."""
    return str(value).translate(_BN_DIGITS)


@app.template_filter("bn")
def _bn_filter(value):
    return _bn_digits(value)


def _bn_time_text(hour, minute):
    """24h -> Bangla 12h with day-part: 'রাত ৯:০৫'."""
    if hour < 4:
        part = "রাত"
    elif hour < 6:
        part = "ভোর"
    elif hour < 12:
        part = "সকাল"
    elif hour < 16:
        part = "দুপুর"
    elif hour < 18:
        part = "বিকেল"
    elif hour < 20:
        part = "সন্ধ্যা"
    else:
        part = "রাত"
    h12 = hour % 12 or 12
    return "%s %s:%s" % (part, _bn_digits(h12), _bn_digits("%02d" % minute))


def _bn_date_parts(year, month, day):
    return "%s %s %s" % (_bn_digits(day), _BN_MONTHS[month - 1],
                         _bn_digits(year))


def _bn_datetime_display(text):
    """Stored 'YYYY-MM-DD HH:MM' -> Bangla display text. Anything else
    is returned with Bangla numerals only (never invented)."""
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})",
                     str(text or "").strip())
    if not m:
        m2 = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", str(text or "").strip())
        if m2:
            y, mo, d = (int(x) for x in m2.groups())
            return _bn_date_parts(y, mo, d)
        return _bn_digits(text or "")
    y, mo, d, h, mi = (int(x) for x in m.groups())
    return _bn_date_parts(y, mo, d) + ", " + _bn_time_text(h, mi)


def _social_date_text(ts):
    """Epoch -> Bangla date ('৩০ নভেম্বর ২০২৬') in server local time,
    or '' if unknown. Never invents a date."""
    try:
        ts = float(ts)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    t = time.localtime(ts)
    return _bn_date_parts(t.tm_year, t.tm_mon, t.tm_mday)


def _social_datetime_text(ts):
    try:
        ts = float(ts)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def _social_expiry_warning(acct, now=None):
    """Warn before a known token expiry (<=7 days) or when a token has
    never / not recently been tested. '' when nothing to warn about."""
    now = float(now if now is not None else time.time())
    # FB_TOKEN_GUARD_V1: a failed Test/preflight (e.g. checkpoint)
    # warns on the card until a Test passes again — posting blindly
    # into a dead token is the recurring failure donal hit.
    if acct.get("last_test_ok") is False:
        return ("শেষ যাচাই ব্যর্থ হয়েছিল — পোস্টের আগে টেস্ট চাপুন; "
                "ব্যর্থ হলে facebook.com-এ login করে নির্দেশ শেষ করে "
                "নতুন token বসান।")
    expires_at = acct.get("expires_at")
    try:
        expires_at = float(expires_at) if expires_at else None
    except (TypeError, ValueError):
        expires_at = None
    extra = acct.get("extra") if isinstance(acct.get("extra"), dict) else {}
    if extra.get("token_kind") == "short_lived":
        return ("এই token short-lived (long-lived করা যায়নি) — মেয়াদ "
                "শেষ হওয়ার আগেই Client ID/Secret বসিয়ে আবার যুক্ত করুন।")
    if expires_at:
        if expires_at <= now:
            return "Token-এর মেয়াদ শেষ — আবার যুক্ত করুন।"
        days = (expires_at - now) / 86400
        if days <= 7:
            return "Token-এর মেয়াদ শীঘ্রই শেষ হবে (প্রায় %s দিন বাকি) — আগে থেকে আবার যুক্ত করে রাখুন।" % _bn_digits(max(1, int(days + 0.5)))
        return ""
    last = acct.get("last_test_at")
    try:
        last = float(last) if last else None
    except (TypeError, ValueError):
        last = None
    if not last:
        return "এখনো টেস্ট করা হয়নি — টেস্ট চেপে সংযোগ যাচাই করুন।"
    if now - last > 30 * 86400:
        return "৩০ দিনের বেশি টেস্ট করা হয়নি — টেস্ট চেপে সংযোগ যাচাই করুন।"
    return ""


def _social_health_text(acct):
    last = _bn_datetime_display(_social_datetime_text(acct.get("last_test_at")))
    if not last:
        return "শেষ টেস্ট: এখনো করা হয়নি"
    ok = acct.get("last_test_ok")
    state = "ঠিক ছিল" if ok else ("ব্যর্থ হয়েছিল" if ok is False else "করা হয়েছে")
    return "শেষ টেস্ট: " + last + " (" + state + ")"


def _social_mask(value):
    value = str(value or "").strip()
    if not value:
        return "—"
    if len(value) <= 4:
        return "••••••"
    return "••••••" + value[-4:]


def _social_load():
    data = _admin_read_json(_SOCIAL_FILE, {})
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("clients"), dict):
        data["clients"] = {}
    if not isinstance(data.get("accounts"), list):
        data["accounts"] = []
    return data


def _social_save(data):
    _admin_backup_local(_SOCIAL_FILE, "social_accounts")
    tmp = _SOCIAL_FILE.with_suffix(".tmp")
    tmp.write_text(_admin_json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _admin_os.chmod(tmp, 0o600)
    tmp.replace(_SOCIAL_FILE)


def _social_clean_log(text):
    """Strip every stored social token/secret out of a string (errors, logs)."""
    text = str(text or "")
    try:
        data = _social_load()
        secrets = []
        for client in data.get("clients", {}).values():
            if isinstance(client, dict):
                secrets += [str(client.get("client_id") or ""), str(client.get("client_secret") or "")]
        for acct in data.get("accounts", []):
            if isinstance(acct, dict):
                secrets += [str(acct.get("access_token") or ""), str(acct.get("refresh_token") or "")]
        for secret in secrets:
            if secret and len(secret) >= 6:
                text = text.replace(secret, "[REDACTED]")
    except Exception:
        pass
    text = re.sub(r"(?i)(authorization:\s*bearer\s+)\S+", r"\1[REDACTED]", text)
    return text


def _social_client(platform):
    data = _social_load()
    client = data.get("clients", {}).get(platform)
    return client if isinstance(client, dict) else {}


def _social_meta_client(platform):
    """Instagram has no separate login: it uses the same Meta app as
    Facebook. An Instagram client entry wins; otherwise fall back to the
    Facebook client the user already saved."""
    client = _social_client(platform)
    if str(client.get("client_id") or "").strip() and str(client.get("client_secret") or "").strip():
        return client
    if platform == "instagram":
        return _social_client("facebook")
    return client


def _social_accounts(platform=None):
    data = _social_load()
    out = []
    for acct in data.get("accounts", []):
        if not isinstance(acct, dict):
            continue
        if platform and acct.get("platform") != platform:
            continue
        out.append(dict(acct))
    return out


def _social_account(account_id):
    for acct in _social_accounts():
        if str(acct.get("id") or "") == str(account_id):
            return acct
    return None


def _social_public_accounts(platform=None):
    """Accounts safe to render: tokens masked, expiry flagged, and —
    only when the data exists — when it was added and the token expiry.
    No date is ever invented: accounts saved before added_at existed
    simply show nothing there."""
    out = []
    for acct in _social_accounts(platform):
        expires_at = acct.get("expires_at")
        expired = bool(expires_at) and float(expires_at) <= time.time()
        platform_key = str(acct.get("platform") or "")
        extra = acct.get("extra") if isinstance(acct.get("extra"), dict) else {}
        # How it was connected: token paste always stamps auth_method;
        # the only other way an account gets saved is the OAuth callback.
        if extra.get("auth_method") == "token":
            auth_label = "Token দিয়ে যুক্ত"
        elif platform_key == "telegram":
            auth_label = "Bot token দিয়ে যুক্ত"
        else:
            auth_label = "Connect (OAuth) দিয়ে যুক্ত"
        out.append({
            "id": str(acct.get("id") or ""),
            "platform": platform_key,
            "label": str(acct.get("label") or acct.get("remote_id") or "Account"),
            "remote_id": str(acct.get("remote_id") or ""),
            "masked_token": _social_mask(acct.get("access_token") or acct.get("bot_token") or ""),
            "expired": expired,
            "auth_label": auth_label,
            "added_text": _social_date_text(acct.get("added_at")),
            # SOCIAL_SAAS_UI_V1: raw stamps for the dashboard stat strip
            # (timestamps only, never token values).
            "added_at": (_safe_float(acct.get("added_at"), 0.0) or None),
            "expires_days": (int((float(expires_at) - time.time()
                                  + 86399) // 86400)
                             if expires_at and not expired else None),
            "expires_text": _social_date_text(expires_at) if not expired else "",
            # SOCIAL_PRO_V1: token health — last Test outcome + expiry
            # warning. Timestamps only, never token values.
            "last_test_text": _social_datetime_text(acct.get("last_test_at")),
            "last_test_ok": acct.get("last_test_ok"),
            "expiry_warning": _social_expiry_warning(acct),
            "health_text": _social_health_text(acct),
            # SOCIAL_FIXES_V1: stored Page picture URL (display only) —
            # "" when never fetched or the fetch failed; the UI then shows
            # the account's initial letter instead, never a blank box.
            "picture_url": str(extra.get("picture_url") or ""),
            "extra": extra,
        })
    return out


# FB_TOKEN_GUARD_V1 (2026-12-23): a Facebook checkpoint killed the
# stored Page token mid-post (Graph code 190: "You cannot access the
# app till you log in to www.facebook.com and follow the instructions
# given") and the UI only showed the raw English error. Donal asked
# that the same issue not keep recurring blindly. Prevention: check
# the token BEFORE uploading (preflight), translate code 190 /
# checkpoint into plain Bangla steps everywhere it can surface, stamp
# the account health so the card warns, and verify the long-lived
# exchange really happened instead of silently keeping a short token.
_FB_CHECKPOINT_BN = (
    "Facebook আপনার অ্যাকাউন্টে যাচাই (checkpoint) চাইছে — আগে "
    "facebook.com-এ login করে Facebook যা যা করতে বলে তা শেষ করুন, "
    "তারপর এই অ্যাপে Facebook কার্ডে ‘আবার যুক্ত করুন’ দিয়ে নতুন token "
    "বসান। পুরনো token দিয়ে পোস্ট হবে না।")
_FB_TOKEN_DEAD_BN = (
    "Facebook token আর কাজ করছে না — facebook.com-এ login করে কোনো "
    "নির্দেশ থাকলে শেষ করুন, তারপর এই অ্যাপে Facebook কার্ডে ‘আবার "
    "যুক্ত করুন’ দিয়ে নতুন token বসান।")


def _social_fb_auth_error_bn(raw):
    """Bangla instruction for a Meta auth/checkpoint error, '' if the
    error is not one. Matches Graph code 190 (and its subcodes) and
    the checkpoint wording, in raw text or '(code 190)' form."""
    text = str(raw or "")
    low = text.lower()
    if any(k in low for k in (
            "log in to www.facebook.com", "follow the instructions",
            "checkpoint", "confirm your identity",
            "unusual activity", "account is locked",
            "temporarily locked")):
        return _FB_CHECKPOINT_BN
    if (re.search(r"\(code 190\)", low) or '"code": 190' in low
            or "error validating access token" in low
            or "session has expired" in low
            or "invalid oauth access token" in low
            or "access token has expired" in low):
        return _FB_TOKEN_DEAD_BN
    return ""


def _social_fb_wrap_error(raw):
    """Prefix a Meta auth error with the Bangla steps; raw text stays."""
    bn = _social_fb_auth_error_bn(raw)
    if bn and bn not in str(raw or ""):
        return bn + " (আসল error: " + str(raw)[:300] + ")"
    return raw


def _social_friendly_error(raw):
    """Raw provider error -> one plain Bangla sentence for the UI.
    The raw text stays available in an expandable detail; nothing is
    hidden and no cause is invented beyond the known patterns."""
    text = str(raw or "").strip()
    if not text:
        return ""
    low = text.lower()
    # FB_TOKEN_GUARD_V1: checkpoint/code 190 gets the exact steps,
    # never the generic token sentence.
    auth_bn = _social_fb_auth_error_bn(text)
    if auth_bn:
        return auth_bn
    if any(k in low for k in ("expired", "invalid oauth", "invalid access token",
                              "token", "unauthorized", "401", "মেয়াদ শেষ")):
        return "সংযোগের মেয়াদ শেষ বা token সঠিক নয় — সোশ্যাল মিডিয়া পেজ থেকে আবার যুক্ত করে টেস্ট করুন।"
    if any(k in low for k in ("permission", "scope", "not authorized",
                              "forbidden", "403")):
        return "এই অ্যাকাউন্টে পোস্ট করার অনুমতি নেই — অনুমতি দিয়ে আবার যুক্ত করুন।"
    if any(k in low for k in ("quota", "rate limit", "too many", "429")):
        return "প্ল্যাটফর্মের সীমা শেষ হয়েছে — কিছুক্ষণ পরে আবার চেষ্টা করুন।"
    if any(k in low for k in ("timeout", "timed out", "connection",
                              "network", "সংযোগ ব্যর্থ")):
        return "ইন্টারনেট সংযোগে সমস্যা হয়েছে — সংযোগ ঠিক করে আবার পাঠান।"
    if any(k in low for k in ("not found", "404", "পাওয়া যায়নি")):
        return "অ্যাকাউন্ট বা ভিডিও পাওয়া যায়নি — অ্যাকাউন্ট যুক্ত আছে কিনা দেখুন।"
    if "private" in low:
        return "পোস্টটি private হয়েছে — প্ল্যাটফর্মের অনুমোদন ছাড়া public পোস্ট হবে না।"
    return "পোস্ট করা যায়নি — নিচে আসল error দেখে ঠিক করুন।"


def _social_enrich_results(results):
    """Display rows for stored/fresh results: platform key (inferred
    from the account id for old rows), the account's current profile
    picture, and a Bangla failure sentence. Display only."""
    by_id = {a["id"]: a for a in _social_public_accounts()}
    out = []
    for r in results or []:
        if not isinstance(r, dict):
            continue
        row = dict(r)
        key = str(row.get("platform_key") or "")
        if not key:
            aid = str(row.get("account_id") or "")
            key = aid.split(":", 1)[0] if ":" in aid else ""
        row["platform_key"] = key
        # HISTORY_PRO_V1: stored rows carry the raw key ("facebook") in
        # platform — always show the proper short name instead.
        row["platform"] = {"facebook": "Facebook", "instagram": "Instagram",
                           "tiktok": "TikTok", "youtube": "YouTube",
                           "telegram": "Telegram"}.get(
                               key, str(row.get("platform") or key))
        acct = by_id.get(str(row.get("account_id") or ""))
        row["picture_url"] = acct["picture_url"] if acct else ""
        if acct and not row.get("label"):
            row["label"] = acct["label"]
        row["state"] = _result_state(row)
        # THUMB_CHANGE_V2: History thumbnail option must show for every
        # Facebook post that reached Facebook (sent OR processing),
        # not only verified-sent — donal's posts were processing_unknown
        # so the option never appeared. has_video_id drives the template;
        # without an id the page states the reason instead of hiding it.
        row["has_video_id"] = bool(_social_result_remote_id(
            key, row.get("url"), row.get("remote_id")))
        if row["state"] == "processing_unknown":
            _perr = str(row.get("error") or "").strip()
            # HISTORY_PRO_V1: raw "processing" is not a sentence donal
            # can act on — show the Bangla meaning, keep real detail.
            row["error_bn"] = (_perr if len(_perr) > 20 else
                               "প্ল্যাটফর্মে প্রসেস হচ্ছে — পোস্ট গেছে কিনা নিশ্চিত নয়।")
        elif row["state"] == "skipped_duplicate":
            row["error_bn"] = ""
        else:
            row["error_bn"] = _social_friendly_error(row.get("error"))
        out.append(row)
    return out


def _social_video_title(video_name):
    """Product name for a finished video ('' when unknown)."""
    for v in _social_finished_videos():
        if v["name"] == video_name:
            return str(v.get("title") or "")
    return ""


def _social_redirect_uri(platform):
    return url_for("_social_callback", platform=platform, _external=True)


def _social_error_text(payload, default="Provider error"):
    """Exact provider error message, so a failure is shown as-is."""
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            msg = str(err.get("message") or err.get("error_description") or "")
            code = err.get("code")
            log_id = str(err.get("log_id") or payload.get("log_id") or "")
            if msg:
                out = f"{msg} (code {code})" if code is not None else msg
                return (out + f" [log_id {log_id}]")[:500] if log_id else out
            if code is not None:
                return f"Provider error (code {code})"
        elif isinstance(err, str) and err:
            return err
        for key in ("message", "description", "error_description", "fail_reason"):
            if payload.get(key):
                return str(payload[key])[:500]
        data = payload.get("data")
        if isinstance(data, dict):
            for key in ("fail_reason", "message", "description"):
                if data.get(key):
                    return str(data[key])[:500]
    return default


def _social_http_ok(resp):
    try:
        return resp.json()
    except Exception:
        return {"_raw": (resp.text or "")[:500]}


def _social_is_expired(acct):
    expires_at = acct.get("expires_at")
    try:
        return bool(expires_at) and float(expires_at) <= time.time()
    except (TypeError, ValueError):
        return False


# -- OAuth ---------------------------------------------------------------

# TIKTOK_PKCE_V1: TikTok Login Kit (Desktop platform, loopback redirect)
# REQUIRES PKCE — without code_challenge TikTok shows "Something went
# wrong ... code_challenge". Per TikTok's Desktop docs the challenge is
# the HEX-encoded SHA256 of the verifier (not RFC 7636 base64url), with
# code_challenge_method=S256, and the token exchange sends code_verifier.
def _tiktok_pkce_pair():
    """Return (code_verifier, code_challenge) for one TikTok connect."""
    import hashlib
    # token_urlsafe(64) -> 86 chars from [A-Za-z0-9_-], inside TikTok's
    # 43-128 length and unreserved-character rules.
    verifier = _admin_secrets.token_urlsafe(64)
    challenge = hashlib.sha256(verifier.encode("ascii")).hexdigest()
    return verifier, challenge


def _social_auth_url(platform, client, state, code_verifier=""):
    from urllib.parse import urlencode
    redirect_uri = _social_redirect_uri(platform)
    client_id = str(client.get("client_id") or "").strip()
    if platform in ("facebook", "instagram"):
        return ("https://www.facebook.com/" + _SOCIAL_GRAPH_VERSION + "/dialog/oauth?" + urlencode({
            "client_id": client_id, "redirect_uri": redirect_uri,
            "state": state, "response_type": "code",
            "scope": "pages_show_list,pages_manage_posts,pages_read_engagement,read_insights,instagram_basic,instagram_content_publish",
        }))
    if platform == "tiktok":
        import hashlib
        params = {
            "client_key": client_id, "redirect_uri": redirect_uri,
            "state": state, "response_type": "code",
            "scope": "user.info.basic,video.upload,video.publish",
        }
        if code_verifier:
            params["code_challenge"] = hashlib.sha256(
                code_verifier.encode("ascii")).hexdigest()
            params["code_challenge_method"] = "S256"
        return "https://www.tiktok.com/v2/auth/authorize/?" + urlencode(params)
    if platform == "youtube":
        return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
            "client_id": client_id, "redirect_uri": redirect_uri,
            "state": state, "response_type": "code",
            "scope": "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly https://www.googleapis.com/auth/youtube.force-ssl",
            "access_type": "offline", "prompt": "consent",
        })
    return ""


def _tiktok_token_payload(body):
    """TikTok /v2/oauth/token/ success body is FLAT JSON
    {access_token, expires_in, open_id, refresh_token,
    refresh_expires_in, scope, token_type} — no "data" wrapper
    (unlike user/info). Accept the flat body first, fall back to a
    data-wrapped body. Returns {} when no token is present."""
    if not isinstance(body, dict):
        return {}
    if body.get("access_token"):
        return body
    data = body.get("data")
    if isinstance(data, dict) and data.get("access_token"):
        return data
    return {}


def _tiktok_token_error(body, default):
    """TikTok token failure body is flat {error, error_description,
    log_id}. Surface "error: error_description" exactly; never
    include tokens/secrets (they are not in this body)."""
    if isinstance(body, dict):
        for src in (body, body.get("data") if isinstance(body.get("data"), dict) else {}):
            err = src.get("error")
            desc = str(src.get("error_description") or "").strip()
            if isinstance(err, str) and err:
                return f"{err}: {desc}"[:500] if desc else err
            if desc:
                return desc[:500]
    return _social_error_text(body, default)

def _social_exchange_code(platform, client, code, code_verifier=""):
    """Exchange an OAuth code for tokens. Returns (token_dict, error)."""
    redirect_uri = _social_redirect_uri(platform)
    client_id = str(client.get("client_id") or "").strip()
    client_secret = str(client.get("client_secret") or "").strip()
    try:
        if platform in ("facebook", "instagram"):
            resp = requests.get(
                "https://graph.facebook.com/" + _SOCIAL_GRAPH_VERSION + "/oauth/access_token",
                params={"client_id": client_id, "client_secret": client_secret,
                        "redirect_uri": redirect_uri, "code": code}, timeout=30)
            body = _social_http_ok(resp)
            if resp.status_code != 200 or not body.get("access_token"):
                return None, _social_error_text(body, f"Facebook token exchange ব্যর্থ (HTTP {resp.status_code})")
            return {"access_token": body["access_token"],
                    "expires_in": body.get("expires_in")}, None
        if platform == "tiktok":
            if not code_verifier:
                return None, ("TikTok যাচাইয়ের তথ্য (code_verifier) পাওয়া যায়নি — "
                              "আবার Connect চাপুন।")
            resp = requests.post(
                "https://open.tiktokapis.com/v2/oauth/token/",
                data={"client_key": client_id, "client_secret": client_secret,
                      "code": code, "grant_type": "authorization_code",
                      "redirect_uri": redirect_uri,
                      "code_verifier": code_verifier}, timeout=30)
            body = _social_http_ok(resp)
            d = _tiktok_token_payload(body)
            if resp.status_code != 200 or not d:
                return None, _tiktok_token_error(
                    body, f"TikTok token exchange ব্যর্থ (HTTP {resp.status_code})")
            return {"access_token": d["access_token"], "refresh_token": d.get("refresh_token"),
                    "expires_in": d.get("expires_in"),
                    "refresh_expires_in": d.get("refresh_expires_in"),
                    "open_id": d.get("open_id"),
                    "scope": d.get("scope")}, None
        if platform == "youtube":
            resp = requests.post(
                "https://oauth2.googleapis.com/token",
                data={"code": code, "client_id": client_id, "client_secret": client_secret,
                      "redirect_uri": redirect_uri, "grant_type": "authorization_code"}, timeout=30)
            body = _social_http_ok(resp)
            if resp.status_code != 200 or not body.get("access_token"):
                return None, _social_error_text(body, f"YouTube token exchange ব্যর্থ (HTTP {resp.status_code})")
            return {"access_token": body["access_token"], "refresh_token": body.get("refresh_token"),
                    "expires_in": body.get("expires_in")}, None
    except Exception as exc:
        return None, "সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:200]
    return None, "এই প্ল্যাটফর্মের OAuth সমর্থিত নয়।"


def _social_fb_debug_token(token, client):
    """debug_token for a Meta token (needs the saved app id/secret).
    Returns the data dict {is_valid, expires_at, scopes, ...} or None
    when it cannot be determined. expires_at 0 = never expires."""
    client_id = str(client.get("client_id") or "").strip()
    client_secret = str(client.get("client_secret") or "").strip()
    if not (client_id and client_secret and token):
        return None
    try:
        resp = requests.get(
            _social_graph_base() + "/debug_token",
            params={"input_token": token,
                    "access_token": client_id + "|" + client_secret},
            timeout=30)
        body = _social_http_ok(resp)
        data = body.get("data") if isinstance(body, dict) else None
        if resp.status_code == 200 and isinstance(data, dict):
            return data
    except Exception:
        pass
    return None


def _social_facebook_long_lived(client, short_token):
    """Exchange a short-lived Meta user token for a ~60-day one.
    FB_TOKEN_GUARD_V1: verify the exchange really produced a
    long-lived token (expires_in / debug_token) instead of silently
    keeping the short one — a silent short token is why posting
    broke again days later. Returns
    (token, expires_in, verified_long_lived, error_text)."""
    client_id = str(client.get("client_id") or "").strip()
    client_secret = str(client.get("client_secret") or "").strip()
    if not (client_id and client_secret):
        return short_token, None, False, "Client ID/Secret বসানো নেই"
    try:
        resp = requests.get(
            "https://graph.facebook.com/" + _SOCIAL_GRAPH_VERSION + "/oauth/access_token",
            params={"grant_type": "fb_exchange_token",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "fb_exchange_token": short_token}, timeout=30)
        body = _social_http_ok(resp)
        if resp.status_code == 200 and body.get("access_token"):
            token = body["access_token"]
            expires_in = body.get("expires_in")
            try:
                long_enough = int(expires_in or 0) >= 7 * 86400
            except (TypeError, ValueError):
                long_enough = False
            if not long_enough:
                dbg = _social_fb_debug_token(token, client)
                if dbg is not None:
                    exp = dbg.get("expires_at")
                    long_enough = bool(dbg.get("is_valid")) and (
                        not exp or float(exp) - time.time() >= 7 * 86400)
                    if dbg.get("is_valid") is False:
                        return token, expires_in, False, _FB_CHECKPOINT_BN
            return token, expires_in, long_enough, (
                "" if long_enough else
                "long-lived যাচাই করা যায়নি — token short-lived হতে পারে")
        return short_token, None, False, _social_fb_wrap_error(
            _social_error_text(body, f"long-lived exchange ব্যর্থ (HTTP {resp.status_code})"))
    except Exception as exc:
        return short_token, None, False, (
            "long-lived exchange-এ সংযোগ ব্যর্থ: "
            + _social_clean_log(str(exc))[:200])


# FACEBOOK_TOKEN_PASTE_V1 — Page-token paste for Facebook.
# Why: Meta's Facebook Login for Business enforces HTTPS for OAuth
# redirect URIs (verified 2026-12-02: the app "Goince Video Post",
# App ID 3633200266853338, has all three Page permissions, but the
# plain-http loopback callback
# http://127.0.0.1:8787/admin/social/callback/facebook could not be
# saved — four saves, no error, empty after reload, Meta's own
# validator calls it invalid). The OAuth Connect button is kept, but
# token paste is the working path for this local http app. Tokens come
# from Graph API Explorer with the user's own Meta app; nothing here
# invents a token or a permission. A pasted token is validated against
# the Graph API (/me, /me/permissions, /me/accounts) and a user token
# is exchanged for a long-lived one with the saved Meta client before
# its Pages are listed, so the saved Page tokens last.
# READ_INSIGHTS_GUIDE_V1: read_insights is expected (views in
# History need it) but NOT blocking — a token without it can
# still post; paste warns plainly instead of refusing.
_SOCIAL_FB_TOKEN_PERMISSIONS = ("pages_show_list", "pages_read_engagement",
                                "pages_manage_posts", "read_insights")
_SOCIAL_FB_PASTE_TTL = 30 * 60  # pending page-picker lives 30 minutes


def _social_fb_token_permissions(token, client):
    """Granted scopes of a Meta token. Tries /me/permissions first,
    then debug_token with the saved Meta app (needs client id/secret).
    Returns (granted_set_or_None, None) — None means the scopes could
    not be determined; callers then proceed, and Test/publish surface
    a bad token loudly instead of blocking a valid one."""
    try:
        resp = requests.get(_social_graph_base() + "/me/permissions",
                            params={"access_token": token}, timeout=30)
        body = _social_http_ok(resp)
        if resp.status_code == 200 and isinstance(body.get("data"), list):
            return {str(d.get("permission") or "") for d in body["data"]
                    if isinstance(d, dict) and str(d.get("status") or "") == "granted"}, None
    except Exception:
        pass
    client_id = str(client.get("client_id") or "").strip()
    client_secret = str(client.get("client_secret") or "").strip()
    if client_id and client_secret:
        try:
            resp = requests.get(_social_graph_base() + "/debug_token",
                                params={"input_token": token,
                                        "access_token": client_id + "|" + client_secret},
                                timeout=30)
            body = _social_http_ok(resp)
            data = body.get("data") if isinstance(body, dict) else None
            if resp.status_code == 200 and isinstance(data, dict):
                scopes = data.get("scopes")
                if isinstance(scopes, list):
                    return {str(s) for s in scopes}, None
                return set(), None
        except Exception:
            pass
    return None, None


def _social_fb_paste_store(token, pages, token_kind=""):
    """Stage a validated user token + its Pages for the picker.
    Server-side temp file (chmod 600), 30-minute life; only a random
    id goes in the session cookie — the token never leaves the server."""
    paste_id = _admin_secrets.token_urlsafe(16)
    path = Path(_admin_tempfile.gettempdir()) / ("goince-social-paste-" + paste_id + ".json")
    path.write_text(_admin_json.dumps(
        {"token": token, "pages": pages, "created": time.time(),
         "token_kind": token_kind},
        ensure_ascii=False), encoding="utf-8")
    _admin_os.chmod(path, 0o600)
    return paste_id


def _social_fb_paste_load(paste_id):
    if not paste_id or any(c in str(paste_id) for c in ("/", "\\", ".")):
        return None
    path = Path(_admin_tempfile.gettempdir()) / ("goince-social-paste-" + str(paste_id) + ".json")
    try:
        data = _admin_json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    try:
        age = time.time() - float(data.get("created") or 0)
    except (TypeError, ValueError):
        return None
    if age > _SOCIAL_FB_PASTE_TTL:
        return None
    return data


def _social_fb_paste_drop(paste_id):
    if not paste_id:
        return
    try:
        (Path(_admin_tempfile.gettempdir()) / ("goince-social-paste-" + str(paste_id) + ".json")).unlink()
    except OSError:
        pass


def _social_fb_paste(token):
    """Validate a pasted Meta token; save a Page token directly, or
    stage a user token's Pages for picking. Returns (kind, payload,
    message): kind "error" (nothing saved), "pick" (payload has
    paste_id + pages [{id, name}]), or "saved" (payload is the count).
    Saved accounts use the exact OAuth format (id "facebook:<id>",
    platform, label, remote_id, access_token, expires_at None, extra
    with page_name + auth_method "token"), so the post page, Test,
    Remove and the Facebook publisher work unchanged."""
    client = _social_client("facebook")
    # 1. Whose token is this?
    try:
        resp = requests.get(_social_graph_base() + "/me",
                            params={"fields": "id,name", "access_token": token}, timeout=30)
        me = _social_http_ok(resp)
    except Exception as exc:
        return "error", None, "Facebook-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:200]
    if resp.status_code != 200 or not me.get("id"):
        return "error", None, "Token সঠিক নয়: " + _social_fb_wrap_error(
            _social_error_text(me, "Facebook token যাচাই ব্যর্থ"))[:600]
    # 2. It must be able to post — refuse (naming the gap) otherwise.
    granted, _unused = _social_fb_token_permissions(token, client)
    insights_note = ""
    if granted is not None:
        missing = [p for p in _SOCIAL_FB_TOKEN_PERMISSIONS if p not in granted]
        if "read_insights" in missing:
            insights_note = (
                " (সতর্কতা: এই token-এ read_insights অনুমতি দেখা যাচ্ছে না"
                " — পোস্ট হবে, কিন্তু History-তে views সংখ্যা আসবে না।"
                " Graph API Explorer-এ read_insights-ও টিক দিয়ে নতুন"
                " token বানিয়ে বসালে views আসবে।)")
        if "pages_manage_posts" in missing:
            return ("error", None,
                    "এই token দিয়ে পোস্ট করা যাবে না — permission নেই: " + ", ".join(missing)
                    + "। Graph API Explorer-এ token বানানোর সময় এই permission-গুলো টিক দিন, তারপর আবার বসান।")
    # 3. Long-lived first (needs the saved Meta client; otherwise the
    #    token is used as-is and the UI warns it is short-lived).
    # FB_TOKEN_GUARD_V1: exchange + verify; say plainly when the
    # token stayed short-lived and why (missing client vs failed
    # exchange are different fixes).
    # FB_TOKEN_SESSION_V1: a token minted for a different Meta app
    # than the saved Client ID can never be exchanged long-lived
    # (wrong App Secret looks identical). Name it plainly.
    app_mismatch_note = ""
    dbg = _social_fb_debug_token(token, client)
    if isinstance(dbg, dict) and dbg.get("app_id"):
        saved_app = str(client.get("client_id") or "").strip()
        if saved_app and str(dbg["app_id"]) != saved_app:
            app_mismatch_note = (
                " (সতর্কতা: এই token অন্য Meta app-এর — সেভ করা Client "
                "ID-র app থেকে token বানান, নাহলে long-lived হবে না "
                "আর session বদলালেই token মরে যাবে।)")
    long_token, _expires, long_ok, long_err = \
        _social_facebook_long_lived(client, token)
    if long_ok:
        short_lived_note = " (long-lived token যাচাই হয়েছে।)"
    elif long_err == "Client ID/Secret বসানো নেই":
        short_lived_note = (
            " (Client ID/Secret উপরে বসানো নেই বলে এই token short-lived"
            " — মেয়াদ শেষ হলে আবার বসাতে হবে।)")
    else:
        short_lived_note = (
            " (সতর্কতা: token long-lived করা যায়নি — " + long_err
            + "। মেয়াদ শেষ হলে আবার বসাতে হবে।)")
    # 4. User token (has Pages) or Page token (is a Page)?
    try:
        resp = requests.get(_social_graph_base() + "/me/accounts",
                            params={"fields": "id,name,access_token", "access_token": long_token},
                            timeout=30)
        body = _social_http_ok(resp)
    except Exception as exc:
        return "error", None, "Facebook-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:200]
    if resp.status_code == 200 and isinstance(body.get("data"), list):
        pages = [p for p in body["data"]
                 if isinstance(p, dict) and p.get("id") and p.get("access_token")]
        # FB_TOKEN_SESSION_V1: verify each Page token actually works
        # before staging it. A session-invalidated (code 190) user
        # token can still list Pages while the Page tokens are dead;
        # saving those made Test fail right after a "successful"
        # paste. Dead Page tokens are dropped, never saved.
        live_pages = []
        for p in pages:
            try:
                chk = requests.get(
                    _social_graph_base() + "/" + str(p["id"]),
                    params={"fields": "id,name",
                            "access_token": str(p["access_token"])},
                    timeout=30)
                chk_body = _social_http_ok(chk)
                if chk.status_code == 200 and str(chk_body.get("id") or "") == str(p["id"]):
                    live_pages.append(p)
            except Exception:
                pass
        if pages and not live_pages:
            return ("error", None,
                    "Page token কাজ করছে না — Facebook session বাতিল করেছে "
                    "(code 190)। facebook.com-এ login শেষ করে Graph API "
                    "Explorer-এ একদম নতুন token বানিয়ে সাথে সাথে এখানে "
                    "বসান। পুরনো token বসালে এই error-ই আসবে।")
        pages = live_pages
        if not pages:
            return ("error", None,
                    "এই অ্যাকাউন্টের কোনো Facebook Page পাওয়া যায়নি — যে Facebook অ্যাকাউন্ট "
                    "Page-এর Admin, সেই অ্যাকাউন্টের token দিন।")
        # FB_TOKEN_AUTOSAVE_V1: with exactly one Page there is nothing
        # to pick — save it immediately. The pick step was the trap:
        # pasting a fresh token then pressing Test on the still-old
        # account kept showing code 190 from the dead stored token.
        if len(pages) == 1:
            p0 = pages[0]
            extra = {"page_name": str(p0.get("name") or ""),
                     "auth_method": "token",
                     "token_kind": "long_lived" if long_ok else "short_lived"}
            pic = _social_fb_page_picture(str(p0["access_token"]), str(p0["id"]))
            if pic:
                extra["picture_url"] = pic
            _social_save_accounts(_social_load(), [{
                "id": "facebook:" + str(p0["id"]), "platform": "facebook",
                "label": str(p0.get("name") or p0["id"]),
                "remote_id": str(p0["id"]),
                "access_token": str(p0["access_token"]),
                "expires_at": None, "extra": extra}])
            saved = _social_account("facebook:" + str(p0["id"]))
            test_note = ""
            if saved:
                ok, tmsg = _social_test_account(saved, _social_load())
                test_note = " Test: " + ("✅ সংযোগ ঠিক আছে।" if ok else "❌ " + tmsg)
            return ("saved", 1,
                    f"Facebook Page যুক্ত হয়েছে: {p0.get('name') or p0['id']}।"
                    f"{short_lived_note}{app_mismatch_note}{insights_note}{test_note}")
        paste_id = _social_fb_paste_store(
            long_token, pages,
            "long_lived" if long_ok else "short_lived")
        shown = [{"id": str(p["id"]), "name": str(p.get("name") or p["id"])} for p in pages]
        return ("pick", {"paste_id": paste_id, "pages": shown},
                f"{len(pages)}টি Page পাওয়া গেছে — যেগুলো যুক্ত করতে চান টিক দিন।{short_lived_note}{app_mismatch_note}{insights_note}")
    # A Page token: /me is the Page itself.
    page_id, page_name = str(me["id"]), str(me.get("name") or me["id"])
    data = _social_load()
    # SOCIAL_FIXES_V1: store the Page picture at connect time (Test
    # re-fetches it later). A failed fetch leaves it empty — the UI
    # shows the Page's initial letter instead.
    extra = {"page_name": page_name, "auth_method": "token",
             "token_kind": "long_lived" if long_ok else "short_lived"}
    pic = _social_fb_page_picture(long_token, page_id)
    if pic:
        extra["picture_url"] = pic
    count = _social_save_accounts(data, [{
        "id": "facebook:" + page_id, "platform": "facebook",
        "label": page_name, "remote_id": page_id,
        "access_token": long_token, "expires_at": None,
        "extra": extra}])
    return ("saved", count,
            f"Facebook Page যুক্ত হয়েছে: {page_name}। Test চেপে যাচাই করুন।{short_lived_note}{app_mismatch_note}{insights_note}")


# INSTAGRAM_TOKEN_PASTE_V1 — same working path as Facebook: OAuth
# Connect cannot register the local http callback with Meta, so the
# Instagram card gets a token paste field too. A pasted Meta user (or
# Page) token is validated (/me, /me/permissions), exchanged
# long-lived with the saved Meta client, then each Page's
# instagram_business_account is resolved and saved in the exact OAuth
# account format (Page token stored, remote_id = IG id), so publish,
# Test, Remove and History work unchanged. Dead Page tokens are
# verified before saving, never stored.
_SOCIAL_IG_TOKEN_PERMISSIONS = ("instagram_basic", "instagram_content_publish",
                                "pages_show_list", "pages_read_engagement")


def _social_ig_paste(token):
    """Validate a pasted Meta token and save its linked Instagram
    Business/Creator account(s). Returns (kind, count, message):
    kind "error" (nothing saved) or "saved"."""
    client = _social_meta_client("instagram")
    try:
        resp = requests.get(_social_graph_base() + "/me",
                            params={"fields": "id,name", "access_token": token}, timeout=30)
        me = _social_http_ok(resp)
    except Exception as exc:
        return "error", 0, "Instagram-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:200]
    if resp.status_code != 200 or not me.get("id"):
        return "error", 0, "Token সঠিক নয়: " + _social_fb_wrap_error(
            _social_error_text(me, "Instagram token যাচাই ব্যর্থ"))[:600]
    granted, _unused = _social_fb_token_permissions(token, client)
    if granted is not None:
        missing = [x for x in _SOCIAL_IG_TOKEN_PERMISSIONS if x not in granted]
        if "instagram_content_publish" in missing or "instagram_basic" in missing:
            return ("error", 0,
                    "এই token দিয়ে Instagram-এ পোস্ট করা যাবে না — permission নেই: "
                    + ", ".join(missing)
                    + "। Graph API Explorer-এ token বানানোর সময় এই permission-গুলো "
                      "টিক দিন, তারপর আবার বসান।")
    long_token, _expires, long_ok, long_err = _social_facebook_long_lived(client, token)
    if long_ok:
        note = " (long-lived token যাচাই হয়েছে।)"
    elif long_err == "Client ID/Secret বসানো নেই":
        note = (" (Client ID/Secret বসানো নেই বলে এই token short-lived"
                " — মেয়াদ শেষ হলে আবার বসাতে হবে।)")
    else:
        note = (" (সতর্কতা: token long-lived করা যায়নি — " + long_err
                + "। মেয়াদ শেষ হলে আবার বসাতে হবে।)")
    # Pages + their linked Instagram account in one call.
    try:
        resp = requests.get(
            _social_graph_base() + "/me/accounts",
            params={"fields": "id,name,access_token,"
                              "instagram_business_account{id,username,profile_picture_url}",
                    "access_token": long_token}, timeout=30)
        body = _social_http_ok(resp)
    except Exception as exc:
        return "error", 0, "Instagram-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:200]
    pages = []
    if resp.status_code == 200 and isinstance(body.get("data"), list):
        pages = [x for x in body["data"] if isinstance(x, dict) and x.get("id")]
    if not pages:
        # A Page token: /me is the Page itself.
        try:
            resp = requests.get(
                _social_graph_base() + "/" + str(me["id"]),
                params={"fields": "id,name,"
                                  "instagram_business_account{id,username,profile_picture_url}",
                        "access_token": long_token}, timeout=30)
            body = _social_http_ok(resp)
        except Exception as exc:
            return "error", 0, "Instagram-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:200]
        if resp.status_code == 200 and isinstance(body, dict) and body.get("id"):
            page = dict(body)
            page["access_token"] = long_token
            pages = [page]
    if not pages:
        return ("error", 0,
                "এই অ্যাকাউন্টের কোনো Facebook Page পাওয়া যায়নি — যে Facebook "
                "অ্যাকাউন্ট Page-এর Admin, সেই অ্যাকাউন্টের token দিন।")
    new_accounts = []
    dead = 0
    for page in pages:
        ig = page.get("instagram_business_account")
        if not (isinstance(ig, dict) and ig.get("id")):
            continue
        page_token = str(page.get("access_token") or "")
        if not page_token:
            continue
        # Verify the Page token really works before saving (a
        # session-invalidated user token can still list Pages).
        try:
            chk = requests.get(
                _social_graph_base() + "/" + str(ig["id"]),
                params={"fields": "id,username", "access_token": page_token},
                timeout=30)
            chk_body = _social_http_ok(chk)
            if chk.status_code != 200 or str(chk_body.get("id") or "") != str(ig["id"]):
                dead += 1
                continue
            username = str(chk_body.get("username") or ig.get("username") or ig["id"])
        except Exception:
            dead += 1
            continue
        extra = {"page_id": str(page["id"]),
                 "page_name": str(page.get("name") or ""),
                 "auth_method": "token",
                 "token_kind": "long_lived" if long_ok else "short_lived"}
        pic = str(ig.get("profile_picture_url") or "")
        if pic.startswith("https://"):
            extra["picture_url"] = pic
        new_accounts.append({
            "id": "instagram:" + str(ig["id"]), "platform": "instagram",
            "label": "@" + username, "remote_id": str(ig["id"]),
            "access_token": page_token, "expires_at": None, "extra": extra})
    if not new_accounts:
        if dead:
            return ("error", 0,
                    "Instagram token কাজ করছে না — Facebook session বাতিল করেছে "
                    "(code 190)। facebook.com-এ login শেষ করে Graph API Explorer-এ "
                    "একদম নতুন token বানিয়ে সাথে সাথে এখানে বসান।")
        return ("error", 0,
                "কোনো Page-এর সঙ্গে Instagram Business/Creator অ্যাকাউন্ট যুক্ত নেই। "
                "Page Settings → Linked accounts থেকে Instagram যুক্ত করুন, "
                "তারপর আবার token বসান।")
    count = _social_save_accounts(_social_load(), new_accounts)
    labels = ", ".join(a["label"] for a in new_accounts)
    test_note = ""
    saved = _social_account(new_accounts[0]["id"])
    if saved:
        ok, tmsg = _social_test_account(saved, _social_load())
        test_note = " Test: " + ("✅ সংযোগ ঠিক আছে।" if ok else "❌ " + tmsg)
    return ("saved", count,
            f"Instagram যুক্ত হয়েছে: {labels}।{note}{test_note}")


def _social_refresh_token(acct, data):
    """Refresh an expired token where the API supports it. Returns
    (access_token, error). Facebook/Instagram Page tokens come from a
    long-lived user token and do not expire on their own — reconnect
    instead. Telegram bot tokens never expire."""
    platform = acct.get("platform")
    refresh = str(acct.get("refresh_token") or "").strip()
    if not refresh:
        return None, "Token-এর মেয়াদ শেষ। আবার Connect করুন (Reconnect)।"
    try:
        if platform == "youtube":
            client = _social_client("youtube")
            resp = requests.post("https://oauth2.googleapis.com/token", data={
                "client_id": str(client.get("client_id") or "").strip(),
                "client_secret": str(client.get("client_secret") or "").strip(),
                "refresh_token": refresh, "grant_type": "refresh_token"}, timeout=30)
            body = _social_http_ok(resp)
            if resp.status_code != 200 or not body.get("access_token"):
                return None, _social_error_text(body, "YouTube token refresh ব্যর্থ — আবার Connect করুন।")
            _social_update_account(data, acct["id"], {
                "access_token": body["access_token"],
                "expires_at": time.time() + int(body.get("expires_in") or 3600)})
            return body["access_token"], None
        if platform == "tiktok":
            client = _social_client("tiktok")
            resp = requests.post("https://open.tiktokapis.com/v2/oauth/token/", data={
                "client_key": str(client.get("client_id") or "").strip(),
                "client_secret": str(client.get("client_secret") or "").strip(),
                "grant_type": "refresh_token", "refresh_token": refresh}, timeout=30)
            body = _social_http_ok(resp)
            d = _tiktok_token_payload(body)
            if resp.status_code != 200 or not d:
                return None, _tiktok_token_error(
                    body, "TikTok token refresh ব্যর্থ — আবার Connect করুন।")
            _social_update_account(data, acct["id"], {
                "access_token": d["access_token"],
                "refresh_token": d.get("refresh_token") or refresh,
                "expires_at": time.time() + int(d.get("expires_in") or 86400),
                "refresh_expires_at": (time.time() + int(d["refresh_expires_in"]))
                if d.get("refresh_expires_in") else acct.get("refresh_expires_at")})
            return d["access_token"], None
    except Exception as exc:
        return None, "Token refresh-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:200]
    return None, "এই প্ল্যাটফর্মে token refresh সমর্থিত নয় — আবার Connect করুন।"


def _social_update_account(data, account_id, changes):
    for acct in data.get("accounts", []):
        if isinstance(acct, dict) and str(acct.get("id") or "") == str(account_id):
            acct.update(changes)
            _social_save(data)
            return True
    return False


def _social_access_token(acct, data):
    """Usable access token for this account, refreshing if needed."""
    token = str(acct.get("access_token") or "").strip()
    if not token:
        return None, "এই অ্যাকাউন্টে token নেই — আবার Connect করুন।"
    # SOCIAL_TEST_FIX_V1: refresh proactively when expiry is near
    # (TikTok access tokens live ~24h; card showed "1 day left").
    # A refresh failure while the old token is still valid must not
    # break the call — fall back to the current token.
    try:
        expires_at = float(acct.get("expires_at") or 0)
    except (TypeError, ValueError):
        expires_at = 0
    if expires_at and expires_at <= time.time() + 3600:
        refreshed, refresh_err = _social_refresh_token(acct, data)
        if refreshed:
            return refreshed, None
        if expires_at <= time.time():
            return None, refresh_err
    return token, None


def _social_save_accounts(data, new_accounts):
    """Add accounts, replacing any with the same id. Returns count added.
    A first-time account is stamped with added_at (server local time);
    re-saving an existing account keeps its original added_at — the
    stamp is never overwritten or invented."""
    existing = {str(a.get("id")): a for a in data.get("accounts", []) if isinstance(a, dict)}
    for acct in new_accounts:
        old = existing.get(str(acct["id"]))
        if isinstance(old, dict) and old.get("added_at"):
            acct["added_at"] = old["added_at"]
        else:
            acct.setdefault("added_at", time.time())
        existing[str(acct["id"])] = acct
    data["accounts"] = list(existing.values())
    _social_save(data)
    return len(new_accounts)


def _social_graph_base():
    return "https://graph.facebook.com/" + _SOCIAL_GRAPH_VERSION


def _social_fb_page_picture(token, page_id):
    """Profile picture URL of a Facebook Page (display only). Returns ""
    on any failure — the UI then shows the Page's initial letter
    instead, never a blank box. The URL is a Meta CDN link: it is
    stored only as a display URL and re-fetched on Test (and at
    connect time), never treated as permanent."""
    try:
        resp = requests.get(_social_graph_base() + "/" + str(page_id),
                            params={"fields": "picture", "access_token": token},
                            timeout=30)
        body = _social_http_ok(resp)
        pic = body.get("picture") if isinstance(body.get("picture"), dict) else {}
        data = pic.get("data") if isinstance(pic.get("data"), dict) else {}
        url = str(data.get("url") or "").strip()
        if resp.status_code == 200 and url.startswith("https://"):
            return url
    except Exception:
        pass
    return ""


def _social_store_picture(data, acct, url):
    """Store a fetched profile-picture URL on the account (display
    only). Empty/invalid URLs change nothing — the UI shows the
    account's initial letter instead. Never breaks connect/Test."""
    url = str(url or "").strip()
    if not url or not (url.startswith("https://")
                       or url.startswith("/admin/social/avatar/")):
        return
    try:
        extra = dict(acct.get("extra") or {})
        if extra.get("picture_url") != url:
            extra["picture_url"] = url
            _social_update_account(data, acct["id"], {"extra": extra})
    except Exception:
        pass


def _social_telegram_has_photo(bot_token, chat_id):
    """True when the Telegram channel/group has a profile photo.
    The photo itself is served through the admin avatar route — the
    bot token must never appear in a stored/displayed URL."""
    try:
        resp = requests.get(
            "https://api.telegram.org/bot" + str(bot_token) + "/getChat",
            params={"chat_id": chat_id}, timeout=30)
        body = _social_http_ok(resp)
        result = body.get("result") if isinstance(body, dict) else None
        photo = result.get("photo") if isinstance(result, dict) else None
        return bool(resp.status_code == 200 and isinstance(photo, dict)
                    and photo.get("big_file_id"))
    except Exception:
        return False


def _social_youtube_picture(snippet):
    thumbs = (snippet or {}).get("thumbnails") or {}
    for size in ("medium", "default", "high"):
        url = str((thumbs.get(size) or {}).get("url") or "").strip()
        if url.startswith("https://"):
            return url
    return ""


# -- Video inventory -----------------------------------------------------

def _social_video_info(path):
    """Width/height/duration via ffprobe; duration falls back to the
    app's ffprobe helper. duration_known=False means the length could
    not be measured (warnings are then skipped, not invented)."""
    info = {"duration": None, "width": None, "height": None, "duration_known": False}
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-show_entries", "format=duration",
             "-of", "json", str(path)], capture_output=True, text=True, timeout=20)
        if result.returncode == 0:
            parsed = json.loads(result.stdout or "{}")
            streams = parsed.get("streams") or []
            if streams:
                info["width"] = streams[0].get("width")
                info["height"] = streams[0].get("height")
            duration = (parsed.get("format") or {}).get("duration")
            if duration:
                info["duration"] = float(duration)
                info["duration_known"] = True
    except Exception:
        pass
    if not info["duration_known"]:
        try:
            info["duration"] = _probe_seconds(path)
        except Exception:
            info["duration"] = None
    return info


def _social_caption_for_job(job):
    """Caption from the user's own words only: product title + CTA scene
    text. Never invents a discount, offer or urgency claim."""
    if not isinstance(job, dict):
        return ""
    product = job.get("product") or {}
    title = str(product.get("title") or "").strip()
    cta = ""
    scenes = job.get("scenes") or []
    if isinstance(scenes, list):
        for item in reversed(scenes):
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                label, value = str(item[0] or ""), str(item[1] or "")
            elif isinstance(item, dict):
                label = str(item.get("label") or item.get("scene") or "")
                value = str(item.get("text") or item.get("caption") or "")
            else:
                continue
            if label.strip().upper() == "CTA" and value.strip():
                cta = value.strip()
                break
        if not cta:
            for item in reversed(scenes):
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    value = str(item[1] or "").strip()
                elif isinstance(item, dict):
                    value = str(item.get("text") or item.get("caption") or "").strip()
                else:
                    continue
                if value:
                    cta = value
                    break
    parts = [p for p in (title, cta) if p]
    return "\n\n".join(parts)


def _social_finished_videos():
    """Finished videos: OUT/product_ad_*.mp4 + done jobs, newest first."""
    by_name = {}
    with _AD_VIDEO_JOBS_LOCK:
        jobs = list(_AD_VIDEO_JOBS.items())
    for job_id, job in jobs:
        if not isinstance(job, dict) or str(job.get("status") or "") != "done":
            continue
        video = job.get("video")
        name = Path(str(video or "")).name if video else ""
        if name.startswith("product_ad_") and name.endswith(".mp4"):
            # SOCIAL_FIXES_V1: the job's own product photo (for the
            # YouTube thumbnail choice): selected image first, then the
            # primary image, then the first gallery image. Remote URL
            # (the shop's own image) — "" when the job has none.
            product = job.get("product") or {}
            photo = ""
            if isinstance(product, dict):
                photo = str(product.get("selected_image_url") or product.get("image") or "")
                if not photo:
                    images = product.get("images")
                    if isinstance(images, list):
                        for raw in images:
                            if str(raw or "").strip():
                                photo = str(raw).strip()
                                break
            product_url = ""
            if isinstance(product, dict):
                product_url = str(product.get("url") or product.get("source_url") or
                                  product.get("link") or "")
            by_name[name] = {"name": name, "job_id": str(job_id),
                             "title": str((job.get("product") or {}).get("title") or ""),
                             "caption": _social_caption_for_job(job),
                             "product_image_url": photo,
                             "product_url": product_url}
    try:
        files = sorted((p for p in OUT.iterdir() if p.is_file() and p.name.startswith("product_ad_")
                        and p.suffix.lower() == ".mp4"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        files = []
    rows = []
    for path in files[:30]:
        row = by_name.get(path.name, {"name": path.name, "job_id": "", "title": "", "caption": "",
                                      "product_image_url": "", "product_url": ""})
        try:
            size = path.stat().st_size
            updated = time.strftime("%Y-%m-%d %H:%M", time.localtime(path.stat().st_mtime))
        except OSError:
            size, updated = 0, ""
        rows.append({**row, "size_mb": round(size / 1048576, 2), "size_bytes": size, "updated": updated})
    return rows


def _social_fit_warnings(info, size_bytes):
    """Plain-language fit warnings per platform (never blocks posting)."""
    warnings = []
    width, height, duration = info.get("width"), info.get("height"), info.get("duration")
    vertical = bool(width and height and width / height < 0.7)
    if width and height and not vertical:
        warnings.append("ভিডিওটি খাড়া (9:16) নয় — Instagram Reels, TikTok ও YouTube Shorts-এ খাড়া ভিডিও ভালো দেখায়। Reels সাইজে নতুন করে রেন্ডার করলে ভালো হবে।")
    if info.get("duration_known") and duration is not None:
        if duration < 3:
            warnings.append("ভিডিও ৩ সেকেন্ডের কম — Instagram Reels-এ কমপক্ষে ৩ সেকেন্ড লাগে।")
        if duration > 60 and vertical:
            warnings.append("ভিডিও ৬০ সেকেন্ডের বেশি — YouTube Shorts হবে না, সাধারণ YouTube ভিডিও হিসেবে যাবে।")
        if duration > 900:
            warnings.append("ভিডিও ১৫ মিনিটের বেশি — Instagram Reels-এ যাবে না।")
    if size_bytes and size_bytes > 300 * 1024 * 1024:
        warnings.append("ফাইল ৩০০ MB-এর বেশি — Instagram Reels-এ ৩০০ MB সীমা আছে।")
    if size_bytes and size_bytes > 1024 * 1024 * 1024:
        warnings.append("ফাইল ১ GB-এর বেশি — Facebook-এ এই পেজ থেকে সরাসরি আপলোড হবে না (resumable upload এখনো নেই)।")
    return warnings


# SOCIAL_POST_FIELDS_V1 — per-platform Title/Description/Thumbnail/Tags
# on the post page. Limits verified against the providers' own docs
# (checked 2026-12-02):
# - YouTube (Data API v3 videos.insert): title ≤100 chars, description
#   ≤5000 bytes, tags ≤500 chars total (each tag ≤30 chars), no "<" or
#   ">" in title/description. Custom thumbnail via thumbnails.set; needs
#   a phone-verified channel (the API's own file limit is 50 MB, but
#   this app's form cap is 2 MB, so the upload here is capped at 2 MB).
# - TikTok (Content Posting API): post_info.title ≤2200 UTF-16 units,
#   hashtags/mentions inline; the cover is a video frame — no custom
#   thumbnail image via the API.
# - Instagram (Graph API): caption ≤2200 chars; the cover is a video
#   frame — no custom thumbnail via the API.
# - Facebook (graph-video /{page-id}/videos): description only; the
#   endpoint takes no separate title/tags (the title is derived from
#   the description's first line, as before). Custom thumbnail via the
#   `thumb` file part on the upload; if Meta rejects it, the thumbnail
#   is set right after via POST /{video-id}/thumbnails (source part,
#   is_preferred=true). A thumbnail failure never blocks the post.
# - Telegram (Bot API sendVideo): caption ≤1024 chars.
# Where a platform does not accept a field, the UI does not offer it —
# it says so in one honest line instead.
_SOCIAL_FIELD_LIMITS = {
    "youtube": {"title": 100, "description_bytes": 5000, "tags_total": 500, "tag_max": 30},
    "tiktok": {"title_utf16": 2200},
    "instagram": {"caption": 2200},
    "facebook": {"description": 5000},
    "telegram": {"caption": 1024},
}


def _social_utf16_len(text):
    """Length in UTF-16 code units (how TikTok counts; emoji count as 2)."""
    return len(str(text or "").encode("utf-16-le")) // 2


def _social_prefill_fields(caption, product_title):
    """Per-platform field defaults from the user's own words only:
    product title + CTA scene text (the shared caption). Nothing invented."""
    title = (product_title or "").strip()
    if not title and (caption or "").strip():
        title = (caption or "").strip().splitlines()[0].strip()
    return {
        "yt_title": title[:100],
        "yt_description": caption or "",
        "yt_tags": "",
        "tt_title": caption or "",
        "tt_mode": "draft",
        "ig_caption": caption or "",
        "fb_description": caption or "",
        "tg_caption": caption or "",
    }


def _social_parse_tags(raw):
    """Comma-separated tags -> list, de-duplicated, order kept."""
    out = []
    for tag in str(raw or "").split(","):
        tag = tag.strip()
        if tag and tag not in out:
            out.append(tag)
    return out


def _social_fields_from_form(form, caption, product_title):
    """Read per-platform fields; a missing field falls back to the
    prefill (shared caption). Returns (fields, error_or_None) — fields
    is always the parsed dict, so a failed submit keeps the typed values."""
    prefill = _social_prefill_fields(caption, product_title)
    fields = {}
    form = form if isinstance(form, dict) else {}
    for key, default in prefill.items():
        value = form.get(key)
        if value is None:
            fields[key] = default
        elif isinstance(value, str):
            fields[key] = value
        elif isinstance(value, (int, float)):
            fields[key] = str(value)
        else:
            # SCHEDULE_FIXES_V1: an old stored post with an odd field
            # value falls back to the caption default, never crashes.
            fields[key] = default
    # TIKTOK_DRAFT_V1: draft (inbox) is the default — unaudited
    # Direct Post is private-only. Missing/old value -> draft.
    fields["tt_mode"] = "direct" if str(fields.get("tt_mode") or "").strip() == "direct" else "draft"
    limits = _SOCIAL_FIELD_LIMITS
    yt_title = fields["yt_title"]
    if len(yt_title) > limits["youtube"]["title"]:
        return fields, f"YouTube Title ১০০ অক্ষরের বেশি হতে পারবে না (এখন {len(yt_title)} অক্ষর)।"
    if "<" in yt_title or ">" in yt_title:
        return fields, "YouTube Title-এ < বা > চিহ্ন দেওয়া যাবে না (YouTube নেয় না)।"
    yt_desc = fields["yt_description"]
    if len(yt_desc.encode("utf-8")) > limits["youtube"]["description_bytes"]:
        return fields, "YouTube Description ৫০০০ বাইটের বেশি হতে পারবে না।"
    if "<" in yt_desc or ">" in yt_desc:
        return fields, "YouTube Description-এ < বা > চিহ্ন দেওয়া যাবে না (YouTube নেয় না)।"
    tags = _social_parse_tags(fields["yt_tags"])
    if len(",".join(tags)) > limits["youtube"]["tags_total"]:
        return fields, "YouTube Tags মোট ৫০০ অক্ষরের বেশি হতে পারবে না (কমা সহ)।"
    for tag in tags:
        if len(tag) > limits["youtube"]["tag_max"]:
            return fields, f"একটি YouTube Tag ৩০ অক্ষরের বেশি হতে পারবে না: “{tag[:40]}”।"
        if "<" in tag or ">" in tag:
            return fields, "YouTube Tag-এ < বা > চিহ্ন দেওয়া যাবে না।"
    if _social_utf16_len(fields["tt_title"]) > limits["tiktok"]["title_utf16"]:
        return fields, "TikTok Title ২২০০ অক্ষরের বেশি হতে পারবে না।"
    if len(fields["ig_caption"]) > limits["instagram"]["caption"]:
        return fields, "Instagram Caption ২২০০ অক্ষরের বেশি হতে পারবে না।"
    if len(fields["fb_description"]) > limits["facebook"]["description"]:
        return fields, "Facebook Description ৫০০০ অক্ষরের বেশি হতে পারবে না।"
    if len(fields["tg_caption"]) > limits["telegram"]["caption"]:
        return fields, "Telegram Caption ১০২৪ অক্ষরের বেশি হতে পারবে না।"
    return fields, None


def _social_frame_path(video_path):
    """First frame of the video as a JPEG, cached in the system temp dir.
    Returns a Path, or None when ffmpeg is missing/fails."""
    try:
        stat = video_path.stat()
    except OSError:
        return None
    cache_dir = Path(_admin_tempfile.gettempdir()) / "goince-social-thumbs"
    key = f"{video_path.name}-{int(stat.st_mtime)}-{stat.st_size}.jpg"
    out = cache_dir / key
    if out.is_file() and out.stat().st_size > 0:
        return out
    if not shutil.which("ffmpeg"):
        return None
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", "0", "-i", str(video_path),
             "-frames:v", "1", "-q:v", "4", str(out)],
            capture_output=True, text=True, timeout=60)
        if result.returncode == 0 and out.is_file() and out.stat().st_size > 0:
            return out
    except Exception:
        return None
    return None


def _social_frame_at(video_path, ms):
    """Frame at a timestamp (milliseconds) as a JPEG, cached in the
    system temp dir. SOCIAL_FRAMEPICK_V1: the frame-picker's exact
    frame for YouTube thumbnails.set. Returns a Path, or None when
    ffmpeg is missing/fails or the timestamp is out of range."""
    try:
        ms = int(ms)
    except (TypeError, ValueError):
        return None
    if ms < 0:
        return None
    try:
        stat = video_path.stat()
    except OSError:
        return None
    cache_dir = Path(_admin_tempfile.gettempdir()) / "goince-social-thumbs"
    key = f"{video_path.name}-{int(stat.st_mtime)}-{stat.st_size}-{ms}ms.jpg"
    out = cache_dir / key
    if out.is_file() and out.stat().st_size > 0:
        return out
    if not shutil.which("ffmpeg"):
        return None
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", f"{ms / 1000:.3f}",
             "-i", str(video_path), "-frames:v", "1", "-q:v", "4", str(out)],
            capture_output=True, text=True, timeout=60)
        if result.returncode == 0 and out.is_file() and out.stat().st_size > 0:
            return out
    except Exception:
        return None
    return None


_THUMB_EXTS = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}
_THUMB_MAX_BYTES = 2 * 1024 * 1024  # app form cap (MAX_CONTENT_LENGTH)


def _social_save_thumbnail(upload):
    """Validate an uploaded thumbnail image. Returns (temp_path, error).
    The caller must delete the temp file afterwards. No file -> (None, None).
    YouTube's own limit is 50 MB, but this app's form cannot carry more
    than 2 MB, so the upload here is capped at 2 MB."""
    if not upload or not upload.filename:
        return None, None
    name = str(upload.filename or "")
    ext = Path(name).suffix.lower()
    if ext not in _THUMB_EXTS:
        return None, "Thumbnail শুধু JPG বা PNG ছবি হতে হবে।"
    raw = upload.read(_THUMB_MAX_BYTES + 1)
    if len(raw) > _THUMB_MAX_BYTES:
        return None, "Thumbnail ২ MB-এর বেশি হতে পারবে না (ছোট JPG/PNG দিন)।"
    import io
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.verify()
            if img.format not in ("JPEG", "PNG"):
                return None, "Thumbnail শুধু JPG বা PNG ছবি হতে হবে।"
    except Exception:
        return None, "Thumbnail ফাইলটি সঠিক ছবি নয়।"
    try:
        handle = _admin_tempfile.NamedTemporaryFile(prefix="goince-thumb-", suffix=ext, delete=False)
        handle.write(raw)
        handle.close()
        return Path(handle.name), None
    except OSError:
        return None, "Thumbnail সংরক্ষণ করা যায়নি।"


def _social_download_product_photo(url):
    """Download the job's product photo for a YouTube thumbnail.
    Returns (temp_path, error). Same image rules as an upload:
    JPEG/PNG, ≤2 MB. The caller must delete the temp file afterwards.
    A download failure is NOT fatal — the caller falls back to the
    video's first frame and says so in a note, never blocking the post."""
    if not url or not re.match(r"^https?://", str(url or "").strip(), re.I):
        return None, "প্রোডাক্টের ছবির লিংক পাওয়া যায়নি।"
    import io
    try:
        resp = requests.get(str(url).strip(), timeout=30, stream=True,
                            headers={"User-Agent": "GoinceVideo/1.0"})
        if resp.status_code != 200:
            return None, f"ছবি ডাউনলোড ব্যর্থ (HTTP {resp.status_code})।"
        chunks, total = [], 0
        for chunk in resp.iter_content(64 * 1024):
            if not chunk:
                continue
            total += len(chunk)
            if total > _THUMB_MAX_BYTES:
                return None, "প্রোডাক্টের ছবি ২ MB-এর বেশি।"
            chunks.append(chunk)
        raw = b"".join(chunks)
        if not raw:
            return None, "প্রোডাক্টের ছবি খালি।"
        with Image.open(io.BytesIO(raw)) as img:
            img.verify()
            fmt = img.format
            if fmt not in ("JPEG", "PNG"):
                return None, "প্রোডাক্টের ছবি JPG/PNG নয়।"
    except Exception as exc:
        return None, "প্রোডাক্টের ছবি আনা যায়নি: " + _social_clean_log(str(exc))[:200]
    try:
        ext = ".png" if fmt == "PNG" else ".jpg"
        handle = _admin_tempfile.NamedTemporaryFile(prefix="goince-thumb-photo-", suffix=ext, delete=False)
        handle.write(raw)
        handle.close()
        return Path(handle.name), None
    except OSError:
        return None, "Thumbnail সংরক্ষণ করা যায়নি।"


def _social_youtube_thumbnail(token, video_id, thumb_path):
    """Upload a custom thumbnail via thumbnails.set. Returns (ok, error).
    Needs a phone-verified channel; any failure is reported, never silent."""
    mime = _THUMB_EXTS.get(Path(thumb_path).suffix.lower(), "image/jpeg")
    try:
        raw = Path(thumb_path).read_bytes()
        resp = requests.post(
            "https://www.googleapis.com/upload/youtube/v3/thumbnails/set"
            "?uploadType=media&videoId=" + str(video_id),
            headers={"Authorization": "Bearer " + token, "Content-Type": mime},
            data=raw, timeout=120)
        body = _social_http_ok(resp)
        if resp.status_code not in (200, 201):
            return False, _social_error_text(body, f"Thumbnail বসানো ব্যর্থ (HTTP {resp.status_code})")
        return True, None
    except Exception as exc:
        return False, "Thumbnail বসাতে সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:200]


# SCHEDULE_FIXES_V1: TikTok creator-info is READ, not ignored. An
# unaudited app only gets SELF_ONLY (private) in privacy_level_options;
# sending a public level anyway fails or stays private silently. We
# send an allowed level and warn in Bangla when public is not allowed.
_TIKTOK_PRIVACY_PREFERENCE = ("PUBLIC_TO_EVERYONE", "PUBLIC",
                              "FOLLOWER_OF_CREATOR",
                              "MUTUAL_FOLLOW_FRIENDS", "SELF_ONLY")
_TIKTOK_PRIVACY_BN = {
    "PUBLIC_TO_EVERYONE": "সবার জন্য public",
    "PUBLIC": "সবার জন্য public",
    "FOLLOWER_OF_CREATOR": "শুধু follower-রা দেখতে পারবেন",
    "MUTUAL_FOLLOW_FRIENDS": "শুধু mutual friend-রা দেখতে পারবেন",
    "SELF_ONLY": "শুধু নিজে দেখতে পারবেন (private)",
}


def _tiktok_creator_info(token):
    """Creator info for this TikTok account. Returns (data, error)."""
    try:
        resp = requests.post(
            "https://open.tiktokapis.com/v2/post/publish/creator_info/query/",
            headers={"Authorization": "Bearer " + str(token or ""),
                     "Content-Type": "application/json; charset=UTF-8"},
            json={}, timeout=30)
        body = _social_http_ok(resp)
        data = body.get("data") if isinstance(body.get("data"), dict) else None
        if resp.status_code != 200 or data is None:
            return None, _social_error_text(
                body, f"TikTok creator info পাওয়া যায়নি (HTTP {resp.status_code})")
        return data, None
    except Exception as exc:
        return None, "TikTok creator info আনা যায়নি: " + _social_clean_log(str(exc))[:200]


def _tiktok_privacy_choice(options):
    """(privacy_level, warning_or_None) from creator-info options."""
    clean = [str(o).strip() for o in options or [] if str(o or "").strip()] \
        if isinstance(options, list) else []
    if not clean:
        return "PUBLIC_TO_EVERYONE", (
            "⚠️ TikTok-এ public পোস্টের অনুমতি যাচাই করা যায়নি — পোস্টের পর "
            "TikTok অ্যাপে দেখে নিন পোস্টটি public হয়েছে কিনা।")
    level = next((o for o in _TIKTOK_PRIVACY_PREFERENCE if o in clean),
                 clean[0])
    if level in ("PUBLIC_TO_EVERYONE", "PUBLIC"):
        return level, None
    return level, (
        "⚠️ TikTok অ্যাকাউন্টটি এখনো অডিট/অনুমোদিত নয় বলে public পোস্টের "
        "অপশন (PUBLIC) নেই — পোস্টটি TikTok-এ প্রাইভেট/সীমিত থাকতে পারে ("
        + _TIKTOK_PRIVACY_BN.get(level, level)
        + ")। TikTok অ্যাপে গিয়ে যাচাই করুন; অডিট হলে public পোস্ট হবে।")


def _tiktok_schedule_warning(account_ids, tt_mode="draft"):
    """Bangla warning when a chosen TikTok account cannot post public
    yet — shown at schedule time (and the publish note repeats it).
    Read-only creator-info check; never blocks scheduling."""
    if tt_mode != "direct":
        # only note when a TikTok account is actually chosen
        if not any(str((_social_account(a) or {}).get("platform") or "") == "tiktok" for a in account_ids or []):
            return ""
        return ("TikTok-এ draft যাবে — ফোনে TikTok inbox খুলে পোস্ট "
                "করলেই public হবে (২৪ ঘণ্টায় সর্বোচ্চ ৫টা অপেক্ষমাণ draft)।")
    warnings = []
    data = None
    for aid in account_ids or []:
        acct = _social_account(aid)
        if not acct or str(acct.get("platform") or "") != "tiktok":
            continue
        if data is None:
            data = _social_load()
        token, err = _social_access_token(acct, data)
        if err:
            warnings.append("⚠️ TikTok অ্যাকাউন্টের public অনুমতি যাচাই করা "
                            "যায়নি (" + str(err) + ")")
            continue
        info, info_err = _tiktok_creator_info(token)
        if info_err:
            warnings.append("⚠️ TikTok-এ public পোস্টের অনুমতি যাচাই করা "
                            "যায়নি — পোস্টের পর TikTok অ্যাপে দেখে নিন।")
            continue
        _level, warning = _tiktok_privacy_choice(
            info.get("privacy_level_options"))
        if warning and warning not in warnings:
            warnings.append(warning)
    return " ".join(warnings)


# -- Publishers: each returns (ok, post_url_or_None, error_or_None) -------

# FB_PUBLISH_VERIFY_V1 (2026-12-19, donal: "ঠিক করে দাও — publish
# যাচাইসহ"): an accepted Facebook upload is NOT a published post.
# Meta may keep processing, error out, or leave the video
# unpublished — the app used to say "পোস্ট হয়েছে" on upload accept
# alone, so a stuck video looked successful for hours while never
# appearing on the Page. Now: explicit published=true on upload,
# then poll status/permalink_url/published (bounded, ~3 minutes
# like Instagram/TikTok); only ready+published is success, an error
# status is an honest failure, and still-processing / unpublished /
# unverifiable is processing-unknown (blind retry blocked, rescue
# via history "অবস্থা যাচাই করুন" — never a re-upload).
_FB_VERIFY_ATTEMPTS = 36
_FB_VERIFY_DELAY_SECONDS = 5


def _fb_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value or "").strip().lower()
    if text in ("true", "1", "yes"):
        return True
    if text in ("false", "0", "no"):
        return False
    return None


def _fb_permalink(video_id, raw):
    """(url, is_real_permalink). Meta's permalink_url may be a path."""
    text = str(raw or "").strip()
    if text.startswith("http://") or text.startswith("https://"):
        return text, True
    if text.startswith("/"):
        return "https://www.facebook.com" + text, True
    return "https://www.facebook.com/" + str(video_id), False


def _social_facebook_video_status(token, video_id):
    """One status read. Returns (kind, info, error) where kind is
    ready / unpublished / processing / error / unknown. info carries
    url (real permalink when Meta gave one), permalink_real and the
    raw video_status. Never raises."""
    info = {"url": None, "permalink_real": False, "video_status": "",
            "published": None}
    try:
        resp = requests.get(
            _social_graph_base() + "/" + str(video_id),
            params={"fields": "status,permalink_url,published",
                    "access_token": token}, timeout=30)
        body = _social_http_ok(resp)
        if resp.status_code != 200 or not isinstance(body, dict) \
                or isinstance(body.get("error"), dict):
            return "unknown", info, _social_error_text(
                body, f"Facebook অবস্থা যাচাই ব্যর্থ (HTTP {resp.status_code})")
        status = body.get("status")
        if isinstance(status, dict):
            video_status = str(status.get("video_status")
                               or status.get("status") or "").strip().lower()
            status_error = str(status.get("error") or
                               status.get("message") or "").strip()
        else:
            video_status = str(status or "").strip().lower()
            status_error = ""
        published = _fb_bool(body.get("published"))
        url, real = _fb_permalink(video_id, body.get("permalink_url"))
        info.update({"url": url, "permalink_real": real,
                     "video_status": video_status, "published": published})
        if video_status in ("error", "failed", "failure"):
            return "error", info, (status_error or
                                   "Facebook ভিডিও প্রসেস করতে পারেনি।")
        if video_status == "ready":
            if published is True:
                return "ready", info, None
            if published is False:
                return "unpublished", info, None
            return "unknown", info, ("Facebook ভিডিও ready বলেছে, কিন্তু "
                                     "published কিনা জানায়নি।")
        # processing / uploading / transcoding / anything else: not
        # proven published yet.
        return "processing", info, None
    except Exception as exc:
        return "unknown", info, ("Facebook-এ সংযোগ ব্যর্থ: "
                                 + _social_clean_log(str(exc))[:240])


def _social_facebook_publish_existing(token, video_id):
    """Publish an already-uploaded video in place (no re-upload, no
    duplicate). Returns (ok, error)."""
    try:
        resp = requests.post(
            _social_graph_base() + "/" + str(video_id),
            data={"published": "true", "access_token": token}, timeout=60)
        body = _social_http_ok(resp)
        if resp.status_code != 200 or isinstance(body.get("error"), dict):
            return False, _social_error_text(
                body, f"Facebook publish ব্যর্থ (HTTP {resp.status_code})")
        return True, None
    except Exception as exc:
        return False, ("Facebook-এ সংযোগ ব্যর্থ: "
                       + _social_clean_log(str(exc))[:240])


def _social_facebook_verify_published(token, video_id, attempts=None,
                                      delay=None, allow_publish=True):
    """Poll until the video is proven ready+published, proven error,
    or the bounded wait runs out. A ready-but-unpublished video gets
    one in-place publish attempt, then polling continues.
    Returns (state, url, error, note): state is sent / failed /
    processing_unknown. url is Meta's real permalink when available,
    otherwise the constructed ID link with an honest note."""
    attempts = _FB_VERIFY_ATTEMPTS if attempts is None else max(1, int(attempts))
    delay = _FB_VERIFY_DELAY_SECONDS if delay is None else delay
    fallback_url, _real = _fb_permalink(video_id, "")
    last_kind, last_error, publish_error = "processing", None, None
    publish_tried = False
    url = fallback_url
    permalink_real = False
    for attempt in range(attempts):
        if attempt:
            time.sleep(delay)
        kind, info, err = _social_facebook_video_status(token, video_id)
        last_kind = kind
        if info.get("url"):
            url = info["url"]
            permalink_real = bool(info.get("permalink_real"))
        if kind == "ready":
            note = None
            if not permalink_real:
                note = ("লিংকটি Facebook-এর permalink নয় — ভিডিও ID দিয়ে "
                        "বানানো লিংক।")
            return "sent", url, None, note
        if kind == "error":
            return "failed", url, (
                "Facebook ভিডিওটি প্রকাশ করতে পারেনি: "
                + str(err or "processing error")), None
        if err:
            last_error = err
        if kind == "unpublished" and allow_publish and not publish_tried:
            publish_tried = True
            ok, perr = _social_facebook_publish_existing(token, video_id)
            if not ok:
                publish_error = perr
            # Whether the publish call was accepted or not, only a
            # later ready+published status read proves success.
            continue
    if last_kind == "unpublished":
        detail = "ভিডিওটি Facebook-এ unpublished অবস্থায় আছে"
        if publish_error:
            detail += " এবং publish করার চেষ্টা ব্যর্থ হয়েছে (" + str(publish_error) + ")"
    elif last_kind == "unknown":
        detail = "Facebook থেকে ভিডিওর অবস্থা যাচাই করা যায়নি"
        if last_error:
            detail += " (" + str(last_error) + ")"
    else:
        detail = "Facebook এখনো ভিডিও প্রসেস করছে"
    error = (detail + " (ভিডিও ID " + str(video_id) + ") — পোস্টটি Page-এ "
             "গেছে কিনা নিশ্চিত নয়। আগে Facebook Page-এ গিয়ে দেখুন; না দেখে "
             "আবার পাঠাবেন না, দুইবার পোস্ট হয়ে যেতে পারে। হিস্ট্রি থেকে "
             "“অবস্থা যাচাই করুন” চাপলে একই ভিডিও যাচাই/publish হবে, আবার "
             "আপলোড হবে না।")
    note = None
    if not permalink_real:
        note = "লিংকটি ভিডিও ID দিয়ে বানানো — Facebook-এর permalink যাচাই হয়নি।"
    return "processing_unknown", url, error, note


def _social_facebook_thumbnail_note(token, video_id, sent_ok=True,
                                    sent_error=None):
    """Honest thumbnail wording: "বসানো হয়েছে" only when Meta's
    thumbnails list shows a preferred thumbnail; otherwise the
    thumbnail was merely sent. Never raises."""
    if not sent_ok:
        return "Thumbnail বসানো যায়নি: " + str(sent_error or "")
    try:
        resp = requests.get(
            _social_graph_base() + "/" + str(video_id) + "/thumbnails",
            params={"fields": "is_preferred", "access_token": token},
            timeout=30)
        body = _social_http_ok(resp)
        rows = body.get("data") if isinstance(body, dict) else None
        if resp.status_code == 200 and isinstance(rows, list) and any(
                isinstance(r, dict) and _fb_bool(r.get("is_preferred"))
                for r in rows):
            return "থাম্বনেইল বসানো হয়েছে (Facebook-এ যাচাই করা)।"
    except Exception:
        pass
    return "থাম্বনেইল পাঠানো হয়েছে।"


def _social_facebook_video_upload(page_id, token, title, description, video_path, thumb_path=None):
    """One multipart upload to graph-video. Returns (ok, video_id, error).
    SOCIAL_FB_THUMB_V1: a custom thumbnail rides along as the `thumb`
    file part (Meta's documented field on POST /{page-id}/videos).
    A missing thumbnail file is treated as no thumbnail, never an
    error — the video still uploads with its default frame."""
    video_handle = None
    thumb_handle = None
    try:
        video_handle = open(video_path, "rb")
        files = {"source": (video_path.name, video_handle, "video/mp4")}
        if thumb_path is not None:
            thumb_handle = open(thumb_path, "rb")
            files["thumb"] = (Path(thumb_path).name, thumb_handle,
                              _THUMB_EXTS.get(Path(thumb_path).suffix.lower(), "image/jpeg"))
        resp = requests.post(
            "https://graph-video.facebook.com/" + _SOCIAL_GRAPH_VERSION + "/" + str(page_id) + "/videos",
            # FB_PUBLISH_VERIFY_V1: say publish explicitly — never rely
            # on Meta's default (the stuck-post fault).
            data={"access_token": token, "title": title,
                  "description": description, "published": "true"},
            files=files, timeout=600)
        body = _social_http_ok(resp)
        if resp.status_code != 200 or not body.get("id"):
            return False, None, _social_error_text(body, f"Facebook upload ব্যর্থ (HTTP {resp.status_code})")
        return True, str(body["id"]), None
    except Exception as exc:
        return False, None, "Facebook-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:300]
    finally:
        for handle in (video_handle, thumb_handle):
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass


def _social_facebook_thumbnail(token, video_id, thumb_path):
    """Set a custom thumbnail on a live Facebook video via
    POST /{video-id}/thumbnails (image as the `source` part,
    is_preferred=true so Facebook shows it). Returns (ok, error).
    SOCIAL_FB_THUMB_V1: fallback when the `thumb` part on the upload
    itself is rejected by Meta."""
    try:
        thumb_path = Path(thumb_path)
        if not thumb_path.is_file():
            return False, "Thumbnail ফাইল পাওয়া যায়নি।"
        mime = _THUMB_EXTS.get(thumb_path.suffix.lower(), "image/jpeg")
        with open(thumb_path, "rb") as handle:
            resp = requests.post(
                _social_graph_base() + "/" + str(video_id) + "/thumbnails",
                data={"access_token": token, "is_preferred": "true"},
                files={"source": (thumb_path.name, handle, mime)}, timeout=120)
        body = _social_http_ok(resp)
        if resp.status_code != 200 or isinstance(body.get("error"), dict):
            return False, _social_error_text(body, f"Facebook thumbnail বসানো ব্যর্থ (HTTP {resp.status_code})")
        return True, None
    except Exception as exc:
        return False, "Facebook-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:300]


def _social_stamp_test(acct, ok):
    """Stamp last_test_at/ok on the stored account (health warning).
    Best-effort: a storage hiccup never changes the outcome."""
    account_id = str((acct or {}).get("id") or "")
    if not account_id:
        return
    try:
        fresh = _social_load()
        _social_update_account(fresh, account_id, {
            "last_test_at": time.time(), "last_test_ok": bool(ok)})
    except Exception:
        pass


def _social_meta_preflight(acct, token):
    """FB_TOKEN_GUARD_V1: verify the Meta token BEFORE uploading a
    video, so a checkpoint/dead token fails in one second with Bangla
    steps instead of after a long upload with raw English. Returns an
    error string to stop the post, or None to proceed. A network
    failure does not block — the upload itself will surface it."""
    platform = str((acct or {}).get("platform") or "")
    fields = "id,name" if platform == "facebook" else "id,username"
    try:
        resp = requests.get(
            _social_graph_base() + "/" + str(acct.get("remote_id") or ""),
            params={"fields": fields, "access_token": token}, timeout=30)
        body = _social_http_ok(resp)
    except Exception:
        return None
    if resp.status_code == 200 and not (
            isinstance(body, dict) and isinstance(body.get("error"), dict)):
        _social_stamp_test(acct, True)
        return None
    raw = _social_error_text(
        body, f"Token যাচাই ব্যর্থ (HTTP {resp.status_code})")
    # Only a definite auth/permission refusal stops the post early;
    # other Graph errors also stop it (upload would fail the same
    # way), but with the friendly Bangla sentence first.
    _social_stamp_test(acct, False)
    wrapped = _social_fb_wrap_error(raw)
    if wrapped != raw:
        return wrapped
    return _social_friendly_error(raw) + " (আসল error: " + raw[:300] + ")"


def _social_publish_facebook(acct, video_path, caption, data, meta=None):
    token, err = _social_access_token(acct, data)
    if err:
        return False, None, err, None
    if video_path.stat().st_size > 1024 * 1024 * 1024:
        return False, None, "ভিডিও ১ GB-এর বেশি — Facebook resumable upload এখনো এই অ্যাপে নেই। ছোট ভিডিও বানান।", None
    # FB_TOKEN_GUARD_V1: token check before the long upload.
    preflight_err = _social_meta_preflight(acct, token)
    if preflight_err:
        return False, None, preflight_err, None
    # SOCIAL_FB_THUMB_V1: the videos endpoint takes a custom thumbnail
    # as the `thumb` file part. If Meta rejects it, the video is
    # uploaded without it and the thumbnail is set right after via
    # POST /{video-id}/thumbnails. A thumbnail failure in either path
    # is a note, never a block or a failed post.
    # SOCIAL_POST_FIELDS_V1: the videos endpoint takes no separate
    # title/tags — description only; title is the first line, as before.
    description = (meta or {}).get("description") if meta else None
    if description is None:
        description = caption or ""
    title = description.strip().splitlines()[0][:100] if description.strip() else str(acct.get("label") or "Goince video")
    thumb_path = (meta or {}).get("thumbnail_path") if meta else None
    if thumb_path is not None:
        try:
            if not Path(thumb_path).is_file():
                thumb_path = None
        except Exception:
            thumb_path = None
    ok, video_id, err = _social_facebook_video_upload(
        acct["remote_id"], token, title, description, video_path, thumb_path)
    thumb_sent = thumb_path is not None
    thumb_error = None
    if not ok:
        # Rejected because of the thumbnail? Upload again without it,
        # then set the thumbnail on the live video instead.
        if thumb_path is not None and "thumb" in str(err or "").lower():
            ok, video_id, err = _social_facebook_video_upload(
                acct["remote_id"], token, title, description, video_path, None)
            if ok:
                tok, terr = _social_facebook_thumbnail(token, video_id, thumb_path)
                thumb_sent, thumb_error = tok, terr
            else:
                return False, None, _social_fb_wrap_error(err), None
        else:
            # Checkpoint can also hit mid-upload: same Bangla steps,
            # and stamp the card so it warns before the next post.
            if _social_fb_auth_error_bn(err):
                _social_stamp_test(acct, False)
            return False, None, _social_fb_wrap_error(err), None
    # FB_PUBLISH_VERIFY_V1: upload accept is not publish. Poll the
    # video status; only ready+published is success (post-now,
    # scheduled, bulk and history retry all share this path).
    state, url, verify_err, verify_note = \
        _social_facebook_verify_published(token, video_id)
    notes = []
    if thumb_path is not None:
        if state == "sent":
            # THUMB_FIX_V1: Meta can accept the upload yet silently
            # ignore the `thumb` part (seen live: thumbnail "বসে না").
            # If no preferred thumbnail exists after publish, set it
            # via POST /{video-id}/thumbnails, then verify again.
            note = _social_facebook_thumbnail_note(
                token, video_id, thumb_sent, thumb_error)
            if "যাচাই করা" not in note:
                tok, terr = _social_facebook_thumbnail(
                    token, video_id, thumb_path)
                note = _social_facebook_thumbnail_note(
                    token, video_id, tok, terr)
            notes.append(note)
        elif thumb_sent:
            notes.append("থাম্বনেইল পাঠানো হয়েছে।")
        else:
            notes.append("Thumbnail বসানো যায়নি: " + str(thumb_error or ""))
    if verify_note:
        notes.append(verify_note)
    note = " ".join(notes) or None
    if state == "sent":
        return True, url, None, note
    return False, url, verify_err, note, state


def _social_publish_instagram(acct, video_path, caption, data, meta=None):
    token, err = _social_access_token(acct, data)
    if err:
        return False, None, err, None
    text = (meta or {}).get("caption") if meta else None
    if text is None:
        text = caption or ""
    if text and len(text) > 2200:
        return False, None, "Instagram caption ২২০০ অক্ষরের বেশি হতে পারবে না — ছোট করুন।", None
    ig_id = str(acct["remote_id"])
    # FB_TOKEN_GUARD_V1: same Meta token — check before uploading.
    preflight_err = _social_meta_preflight(acct, token)
    if preflight_err:
        return False, None, preflight_err, None
    try:
        # 1. Resumable container — Meta returns {id, uri} (rupload host).
        resp = requests.post(
            _social_graph_base() + "/" + ig_id + "/media",
            data={"media_type": "REELS", "upload_type": "resumable",
                  "caption": text, "access_token": token}, timeout=60)
        body = _social_http_ok(resp)
        if resp.status_code != 200 or not body.get("id"):
            return False, None, _social_error_text(body, f"Instagram container তৈরি ব্যর্থ (HTTP {resp.status_code})"), None
        container_id = str(body["id"])
        upload_url = str(body.get("uri") or body.get("video_upload_url") or "")
        if not upload_url:
            upload_url = ("https://rupload.facebook.com/ig-api-upload/" + _SOCIAL_GRAPH_VERSION
                          + "/" + container_id)
        # 2. Send the bytes to the rupload host.
        size = video_path.stat().st_size
        with open(video_path, "rb") as handle:
            raw = handle.read()
        sep = "&" if "?" in upload_url else "?"
        put_resp = requests.put(
            upload_url + sep + "access_token=" + token,
            data=raw, headers={"offset": "0", "file_size": str(size)}, timeout=600)
        if put_resp.status_code not in (200, 201):
            return False, None, _social_error_text(
                _social_http_ok(put_resp), f"Instagram-এ ভিডিও bytes পাঠানো ব্যর্থ (HTTP {put_resp.status_code})"), None
        # 3. Poll until Meta finishes processing the container.
        # SCHEDULE_FIXES_V1: wait longer (36 x 5s = 3 minutes) and, if
        # Meta is still processing, report processing-unknown instead
        # of "failed" — the container may still publish, so a blind
        # retry would duplicate the post.
        status = ""
        for _attempt in range(36):
            time.sleep(5)
            poll = requests.get(
                _social_graph_base() + "/" + container_id,
                params={"fields": "status_code", "access_token": token}, timeout=30)
            poll_body = _social_http_ok(poll)
            status = str(poll_body.get("status_code") or poll_body.get("status") or "")
            if status in ("FINISHED", "PUBLISHED"):
                break
            if status in ("ERROR", "EXPIRED"):
                return False, None, "Instagram ভিডিও প্রসেস করতে পারেনি: " + _social_clean_log(str(poll_body))[:300], None
        if status not in ("FINISHED", "PUBLISHED"):
            return False, None, ("Instagram এখনো ভিডিও প্রসেস করছে (container " + container_id
                                 + ") — পোস্ট গেছে কিনা নিশ্চিত নয়। আগে Instagram-এ "
                                 "গিয়ে দেখুন; না দেখে আবার পাঠাবেন না, দুইবার পোস্ট "
                                 "হয়ে যেতে পারে।"), None, "processing_unknown"
        # 4. Publish the container, then read its permalink.
        pub = requests.post(
            _social_graph_base() + "/" + ig_id + "/media_publish",
            data={"creation_id": container_id, "access_token": token}, timeout=60)
        pub_body = _social_http_ok(pub)
        if pub.status_code != 200 or not pub_body.get("id"):
            return False, None, _social_error_text(pub_body, f"Instagram publish ব্যর্থ (HTTP {pub.status_code})"), None
        media_id = str(pub_body["id"])
        try:
            got = requests.get(_social_graph_base() + "/" + media_id,
                               params={"fields": "permalink", "access_token": token}, timeout=30)
            permalink = (_social_http_ok(got) or {}).get("permalink")
            if permalink:
                return True, str(permalink), None, None
        except Exception:
            pass
        return True, "https://www.instagram.com/p/" + media_id, None, None
    except Exception as exc:
        return False, None, "Instagram-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:300], None


def _tiktok_draft_error(body, default):
    """Provider error text + the 5-pending-drafts explanation."""
    text = _social_error_text(body, default)
    blob = str(body or "")
    if "spam_risk_too_many_pending_share" in blob or "too_many_pending" in blob:
        text += (" — TikTok-এ ২৪ ঘণ্টায় সর্বোচ্চ ৫টা অপেক্ষমাণ draft "
                 "থাকতে পারে; ফোনে আগের draftগুলো পোস্ট করে তারপর আবার পাঠান।")
    return text


def _tiktok_chunk_plan(size):
    """TikTok chunk rules: <=64MB whole file one chunk (chunk_size=size);
    larger: 10MB chunks, total=floor(size/chunk), final chunk absorbs
    trailing bytes. Ceil / chunk>size => invalid_params (live 2026-12-22)."""
    if size <= 64 * 1024 * 1024:
        return size, 1
    chunk_size = 10 * 1024 * 1024
    return chunk_size, max(1, size // chunk_size)


def _tiktok_chunk_ranges(size, chunk_size, total_chunks):
    for index in range(total_chunks):
        start = index * chunk_size
        end = size if index == total_chunks - 1 else start + chunk_size
        yield start, end


def _tiktok_inbox_upload(token, video_path, size, chunk_size, total_chunks, headers):
    """TIKTOK_DRAFT_V1: POST /v2/post/publish/inbox/video/init/
    (source_info only — no post_info, so no caption/cover rides
    along; the user pastes caption on the phone), PUT chunks, poll
    status until SEND_TO_USER_INBOX. Success is a DRAFT in the
    inbox, never a published post."""
    try:
        init = requests.post(
            "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/",
            headers=headers,
            json={"source_info": {"source": "FILE_UPLOAD", "video_size": size,
                                  "chunk_size": chunk_size,
                                  "total_chunk_count": total_chunks}},
            timeout=60)
        init_body = _social_http_ok(init)
        if init.status_code != 200 or not isinstance(init_body.get("data"), dict) \
                or not init_body["data"].get("upload_url"):
            return False, None, _tiktok_draft_error(
                init_body, f"TikTok draft upload শুরু ব্যর্থ (HTTP {init.status_code})"), None
        publish_id = str(init_body["data"].get("publish_id") or "")
        upload_url = str(init_body["data"]["upload_url"])
        with open(video_path, "rb") as handle:
            raw = handle.read()
        for start, end in _tiktok_chunk_ranges(size, chunk_size, total_chunks):
            put = requests.put(
                upload_url, data=raw[start:end],
                headers={"Content-Type": "video/mp4",
                         "Content-Range": f"bytes {start}-{end - 1}/{size}"}, timeout=600)
            if put.status_code not in (200, 201, 206):
                return False, None, _tiktok_draft_error(
                    _social_http_ok(put),
                    f"TikTok-এ ভিডিও chunk পাঠানো ব্যর্থ (HTTP {put.status_code})"), None
        status = ""
        for _attempt in range(36):
            time.sleep(5)
            st = requests.post("https://open.tiktokapis.com/v2/post/publish/status/fetch/",
                               headers=headers, json={"publish_id": publish_id}, timeout=30)
            st_body = _social_http_ok(st)
            st_data = st_body.get("data") if isinstance(st_body.get("data"), dict) else {}
            status = str(st_data.get("status") or "")
            if status in ("SEND_TO_USER_INBOX", "PUBLISH_COMPLETE"):
                break
            if status == "FAILED":
                return False, None, "TikTok draft ব্যর্থ: " + _tiktok_draft_error(
                    st_body, st_data.get("fail_reason") or "FAILED")[:400], None
        if status not in ("SEND_TO_USER_INBOX", "PUBLISH_COMPLETE"):
            return False, None, ("TikTok এখনো draft প্রসেস করছে (publish " + publish_id
                                 + ") — inbox-এ গেছে কিনা নিশ্চিত নয়। ফোনে TikTok "
                                 "inbox দেখুন; না দেখে আবার পাঠাবেন না।"), None, "processing_unknown"
        return True, None, None, ("TikTok inbox-এ draft গেছে — ফোনে TikTok খুলে "
                                  "inbox notification থেকে পোস্ট করুন, তাহলেই public হবে। "
                                  "Caption ফোনে বসাতে হবে (নিচের শিরোনাম কপি করে নিন)।")
    except Exception as exc:
        return False, None, "TikTok-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:300], None


def _social_publish_tiktok(acct, video_path, caption, data, meta=None):
    token, err = _social_access_token(acct, data)
    if err:
        return False, None, err, None
    # SOCIAL_POST_FIELDS_V1: title comes from the per-platform field;
    # over-limit is an error, never a silent truncation.
    # TIKTOK_DRAFT_V1: draft = inbox upload (video.upload scope);
    # TikTok notifies the user, who posts from the phone — the only
    # public path before audit. Direct = previous behaviour.
    mode = "direct" if str((meta or {}).get("mode") or "draft") == "direct" else "draft"
    title = (meta or {}).get("title") if meta else None
    if title is None:
        title = caption or ""
    if _social_utf16_len(title) > 2200:
        return False, None, "TikTok Title ২২০০ অক্ষরের বেশি হতে পারবে না — ছোট করুন।", None
    # SOCIAL_FRAMEPICK_V1: the frame-picker's timestamp becomes the
    # TikTok cover via the real Content Posting API parameter
    # video_cover_timestamp_ms (milliseconds). Only sent when the user
    # picked a frame; a rejection surfaces as the exact provider error
    # through the init-error path below — never silently dropped.
    post_info = {"title": title, "privacy_level": "PUBLIC_TO_EVERYONE",
                 "disable_duet": False, "disable_comment": False, "disable_stitch": False}
    privacy_warning = None
    cover_ms = (meta or {}).get("cover_ms") if meta else None
    try:
        cover_ms = int(cover_ms) if cover_ms is not None else None
    except (TypeError, ValueError):
        cover_ms = None
    if cover_ms is not None and cover_ms >= 0:
        post_info["video_cover_timestamp_ms"] = cover_ms
    size = video_path.stat().st_size
    chunk_size, total_chunks = _tiktok_chunk_plan(size)
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json; charset=UTF-8"}
    try:
        if mode == "draft":
            _res = _tiktok_inbox_upload(
                token, video_path, size, chunk_size, total_chunks, headers)
            ok, url, err, note = _res[0], _res[1], _res[2], _res[3]
            if ok and cover_ms is not None:
                # THUMB_FIX_V1: inbox draft API takes no cover; say so
                # instead of silently dropping the picked frame.
                note = (note or "") + (" বাছা থাম্বনেইল ফ্রেম draft-এ যায় না — "
                                       "ফোনে পোস্ট করার সময় cover বেছে নিন।")
            return (ok, url, err, note) + tuple(_res[4:])
        # Creator info first — and READ it (SCHEDULE_FIXES_V1): the
        # allowed privacy levels and comment/duet/stitch switches come
        # from here. An unaudited app has no public option; we send an
        # allowed level and warn instead of pretending it is public.
        creator, creator_err = _tiktok_creator_info(token)
        if creator_err:
            privacy_warning = ("⚠️ TikTok-এ public পোস্টের অনুমতি যাচাই করা "
                               "যায়নি — পোস্টের পর TikTok অ্যাপে দেখে নিন "
                               "পোস্টটি public হয়েছে কিনা।")
        else:
            level, privacy_warning = _tiktok_privacy_choice(
                creator.get("privacy_level_options"))
            post_info["privacy_level"] = level
            post_info["disable_comment"] = bool(creator.get("comment_disabled"))
            post_info["disable_duet"] = bool(creator.get("duet_disabled"))
            post_info["disable_stitch"] = bool(creator.get("stitch_disabled"))
        init = requests.post(
            "https://open.tiktokapis.com/v2/post/publish/video/init/",
            headers=headers,
            json={"post_info": post_info,
                  "source_info": {"source": "FILE_UPLOAD", "video_size": size,
                                  "chunk_size": chunk_size, "total_chunk_count": total_chunks}},
            timeout=60)
        init_body = _social_http_ok(init)
        if init.status_code != 200 or not isinstance(init_body.get("data"), dict) \
                or not init_body["data"].get("upload_url"):
            return False, None, _social_error_text(init_body, f"TikTok upload শুরু ব্যর্থ (HTTP {init.status_code})"), None
        publish_id = str(init_body["data"].get("publish_id") or "")
        upload_url = str(init_body["data"]["upload_url"])
        with open(video_path, "rb") as handle:
            raw = handle.read()
        for start, end in _tiktok_chunk_ranges(size, chunk_size, total_chunks):
            put = requests.put(
                upload_url, data=raw[start:end],
                headers={"Content-Type": "video/mp4",
                         "Content-Range": f"bytes {start}-{end - 1}/{size}"}, timeout=600)
            if put.status_code not in (200, 201, 206):
                return False, None, _social_error_text(
                    _social_http_ok(put), f"TikTok-এ ভিডিও chunk পাঠানো ব্যর্থ (HTTP {put.status_code})"), None
        status = ""
        share_url = ""
        # SCHEDULE_FIXES_V1: poll up to 3 minutes (36 x 5s); still
        # processing after that is processing-unknown, not "failed".
        for _attempt in range(36):
            time.sleep(5)
            st = requests.post("https://open.tiktokapis.com/v2/post/publish/status/fetch/",
                               headers=headers, json={"publish_id": publish_id}, timeout=30)
            st_body = _social_http_ok(st)
            st_data = st_body.get("data") if isinstance(st_body.get("data"), dict) else {}
            status = str(st_data.get("status") or "")
            share_url = str(st_data.get("share_url") or "")
            if status == "PUBLISH_COMPLETE":
                break
            if status == "FAILED":
                return False, None, "TikTok পোস্ট ব্যর্থ: " + _social_error_text(st_body, st_data.get("fail_reason") or "FAILED")[:300], None
        if status != "PUBLISH_COMPLETE":
            note = privacy_warning
            return False, None, ("TikTok এখনো ভিডিও প্রসেস করছে (publish " + publish_id
                                 + ") — পোস্ট গেছে কিনা নিশ্চিত নয়, ভিডিওটি TikTok-এ "
                                 "চলে যেতে পারে। আগে TikTok-এ গিয়ে দেখুন; না দেখে "
                                 "আবার পাঠাবেন না।"), note, "processing_unknown"
        return True, (share_url or None), None, privacy_warning
    except Exception as exc:
        return False, None, "TikTok-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:300], None


def _social_publish_youtube(acct, video_path, caption, data, meta=None):
    token, err = _social_access_token(acct, data)
    if err:
        return False, None, err, None
    # SOCIAL_POST_FIELDS_V1: title/description/tags/thumbnail come from
    # the per-platform fields; the video posts even if the thumbnail
    # fails, but the exact thumbnail error is reported as a note.
    meta = meta or {}
    title = (meta.get("title") or "").strip()
    if not title:
        title = (caption or "").strip().splitlines()[0][:100] if (caption or "").strip() else str(acct.get("label") or "Goince video")
    description = meta.get("description")
    if description is None:
        description = caption or ""
    snippet = {"title": title, "description": description}
    tags = meta.get("tags") or []
    if tags:
        snippet["tags"] = tags
    size = video_path.stat().st_size
    try:
        init = requests.post(
            "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json; charset=UTF-8",
                     "X-Upload-Content-Length": str(size), "X-Upload-Content-Type": "video/mp4"},
            json={"snippet": snippet,
                  "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False}},
            timeout=60)
        session_url = init.headers.get("Location", "")
        if init.status_code not in (200, 201) or not session_url:
            return False, None, _social_error_text(
                _social_http_ok(init), f"YouTube upload শুরু ব্যর্থ (HTTP {init.status_code})"), None
        with open(video_path, "rb") as handle:
            raw = handle.read()
        put = requests.put(
            session_url, data=raw,
            headers={"Content-Length": str(size),
                     "Content-Range": f"bytes 0-{size - 1}/{size}"}, timeout=900)
        body = _social_http_ok(put)
        if put.status_code not in (200, 201) or not body.get("id"):
            return False, None, _social_error_text(body, f"YouTube upload ব্যর্থ (HTTP {put.status_code})"), None
        video_id = str(body["id"])
        video_url = "https://www.youtube.com/watch?v=" + video_id
        thumb_path = meta.get("thumbnail_path")
        if thumb_path:
            ok, thumb_err = _social_youtube_thumbnail(token, video_id, thumb_path)
            if not ok:
                return True, video_url, None, "Thumbnail বসানো যায়নি: " + str(thumb_err)
            return True, video_url, None, "Thumbnail বসানো হয়েছে।"
        return True, video_url, None, None
    except Exception as exc:
        return False, None, "YouTube-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:300], None


def _social_publish_telegram(acct, video_path, caption, data, meta=None):
    bot_token = str(acct.get("access_token") or "").strip()
    chat_id = str((acct.get("extra") or {}).get("chat_id") or "").strip()
    if not bot_token or not chat_id:
        return False, None, "Telegram bot token বা channel দেওয়া নেই — আবার Connect করুন।", None
    text = (meta or {}).get("caption") if meta else None
    if text is None:
        text = caption or ""
    if text and len(text) > 1024:
        return False, None, "Telegram caption ১০২৪ অক্ষরের বেশি হতে পারবে না — ছোট করুন।", None
    try:
        with open(video_path, "rb") as handle:
            resp = requests.post(
                "https://api.telegram.org/bot" + bot_token + "/sendVideo",
                data={"chat_id": chat_id, "caption": text},
                files={"video": (video_path.name, handle, "video/mp4")}, timeout=600)
        body = _social_http_ok(resp)
        if resp.status_code != 200 or not isinstance(body.get("result"), dict):
            return False, None, _social_error_text(body, f"Telegram পাঠানো ব্যর্থ (HTTP {resp.status_code})"), None
        message_id = body["result"].get("message_id")
        url = None
        if chat_id.startswith("@") and message_id:
            url = "https://t.me/" + chat_id[1:] + "/" + str(message_id)
        return True, url, None, None
    except Exception as exc:
        return False, None, "Telegram-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:300], None


_SOCIAL_PUBLISHERS = {
    "facebook": _social_publish_facebook,
    "instagram": _social_publish_instagram,
    "tiktok": _social_publish_tiktok,
    "youtube": _social_publish_youtube,
    "telegram": _social_publish_telegram,
}


def _social_publish_one(acct, video_path, caption, data, meta=None):
    """Publish to one account. Returns (ok, url, error, note, state) —
    note is a non-fatal remark (e.g. a YouTube thumbnail that could
    not be set, or the TikTok private-post warning); state is
    sent / failed / processing_unknown (SCHEDULE_FIXES_V1).
    meta is the per-platform field dict for this account's platform
    (or None to derive everything from the shared caption)."""
    publisher = _SOCIAL_PUBLISHERS.get(str((acct or {}).get("platform") or ""))
    if not publisher:
        return False, None, "এই প্ল্যাটফর্মে পোস্ট সমর্থিত নয়।", None, "failed"
    result = publisher(acct, video_path, caption, data, meta)
    if len(result) == 5:
        ok, url, err, note, state = result
    elif len(result) == 4:
        ok, url, err, note = result
        state = "sent" if ok else "failed"
    else:
        ok, url, err = result
        note, state = None, ("sent" if ok else "failed")
    if ok:
        state = "sent"
    elif state not in ("processing_unknown",):
        state = "failed"
    return ok, url, err, note, state


def _social_test_account_inner(acct, data):
    """Light read-only check that the stored token still works."""
    platform = str(acct.get("platform") or "")
    try:
        if platform in ("facebook", "instagram"):
            token, err = _social_access_token(acct, data)
            if err:
                return False, err
            node = str(acct["remote_id"])
            # SOCIAL_TEST_FIX_V1: profile_picture_url is an Instagram
            # field — on a Facebook Page node Graph returns (#100)
            # "Tried accessing nonexisting field". Page picture is
            # fetched best-effort separately (_social_fb_page_picture).
            fields = ("id,name,username" if platform == "facebook"
                      else "id,username,profile_picture_url")
            resp = requests.get(_social_graph_base() + "/" + node,
                                params={"fields": fields, "access_token": token}, timeout=30)
            body = _social_http_ok(resp)
            if resp.status_code != 200 or not body.get("id"):
                return False, _social_fb_wrap_error(_social_error_text(
                    body, f"Test ব্যর্থ (HTTP {resp.status_code}) — token-এর মেয়াদ শেষ হতে পারে, আবার Connect করুন।"))
            # Refresh the profile picture on every Test (CDN URLs are
            # display-only and can change). A failed picture fetch
            # never fails the Test itself.
            if platform == "facebook":
                _social_store_picture(data, acct,
                                      _social_fb_page_picture(token, node))
            else:
                _social_store_picture(
                    data, acct, str(body.get("profile_picture_url") or ""))
            return True, "সংযোগ ঠিক আছে: " + str(body.get("name") or body.get("username") or node)
        if platform == "tiktok":
            token, err = _social_access_token(acct, data)
            if err:
                return False, err
            # SOCIAL_TEST_FIX_V1: /v2/user/info/ is GET (docs:
            # developers.tiktok.com/docs/en/tiktok-api-v2-get-user-info);
            # POST returned HTTP 404 live. Fields aligned with the
            # connect callback, which worked.
            resp = requests.get(
                "https://open.tiktokapis.com/v2/user/info/?fields=open_id,display_name,avatar_url",
                headers={"Authorization": "Bearer " + token}, timeout=30)
            body = _social_http_ok(resp)
            tt_err = body.get("error") if isinstance(body, dict) else None
            tt_err_code = str(tt_err.get("code") or "") if isinstance(tt_err, dict) else ""
            if resp.status_code != 200 or (tt_err_code and tt_err_code != "ok") \
                    or not isinstance(body.get("data"), dict) \
                    or not body["data"].get("user", {}).get("display_name"):
                return False, _social_error_text(body, f"Test ব্যর্থ (HTTP {resp.status_code}) — আবার Connect করুন।")
            _social_store_picture(
                data, acct,
                str(body["data"]["user"].get("avatar_url") or ""))
            return True, "সংযোগ ঠিক আছে: " + str(body["data"]["user"]["display_name"])
        if platform == "youtube":
            token, err = _social_access_token(acct, data)
            if err:
                return False, err
            resp = requests.get("https://www.googleapis.com/youtube/v3/channels",
                                params={"part": "snippet", "mine": "true"},
                                headers={"Authorization": "Bearer " + token}, timeout=30)
            body = _social_http_ok(resp)
            if resp.status_code != 200 or not (body.get("items") or []):
                return False, _social_error_text(body, f"Test ব্যর্থ (HTTP {resp.status_code}) — আবার Connect করুন।")
            _social_store_picture(
                data, acct,
                _social_youtube_picture(body["items"][0].get("snippet")))
            return True, "সংযোগ ঠিক আছে: " + str(body["items"][0].get("snippet", {}).get("title") or "")
        if platform == "telegram":
            bot_token = str(acct.get("access_token") or "").strip()
            resp = requests.get("https://api.telegram.org/bot" + bot_token + "/getMe", timeout=30)
            body = _social_http_ok(resp)
            if resp.status_code != 200 or not isinstance(body.get("result"), dict):
                return False, _social_error_text(body, "Telegram bot token সঠিক নয়।")
            if acct.get("id") and acct.get("remote_id") and \
                    _social_telegram_has_photo(bot_token, acct["remote_id"]):
                _social_store_picture(
                    data, acct,
                    "/admin/social/avatar/" + str(acct["id"]))
            return True, "সংযোগ ঠিক আছে: @" + str(body["result"].get("username") or "")
    except Exception as exc:
        return False, "Test-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:200]
    return False, "এই প্ল্যাটফর্মের Test সমর্থিত নয়।"


def _social_test_account(acct, data):
    """SOCIAL_PRO_V1: run the read-only test and stamp last_test_at /
    last_test_ok on the stored account (health display). The stamp is
    best-effort — a storage hiccup never changes the test result."""
    ok, message = _social_test_account_inner(acct, data)
    _social_stamp_test(acct, ok)
    return ok, message



# SOCIAL_PRO_V1 (2026-12-18): caption templates + post history.
# - Templates: named caption + hashtag sets donal reuses daily
#   (.caption_templates.json, gitignored, no secrets).
# - History: every post attempt (post-now + scheduled sends) is
#   recorded (.post_history.json, gitignored, NO tokens — account ids
#   + labels + results only) so past post links / failures are
#   findable, duplicates can be warned about, and a failed post can
#   be retried explicitly.
_CAPTION_TEMPLATES_FILE = _ADMIN_ROOT / ".caption_templates.json"
_POST_HISTORY_FILE = _ADMIN_ROOT / ".post_history.json"
_SOCIAL_PRO_LOCK = threading.Lock()
_POST_HISTORY_MAX = 300


def _social_pro_load(path, key):
    data = _admin_read_json(path, {})
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        return {key: []}
    return data


def _social_pro_save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(_admin_json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    _admin_os.chmod(tmp, 0o600)
    tmp.replace(path)


def _caption_template_text(tpl):
    """Template body + hashtags as one insertable caption block."""
    body = str((tpl or {}).get("body") or "").strip()
    tags = str((tpl or {}).get("hashtags") or "").strip()
    if body and tags:
        return body + "\n\n" + tags
    return body or tags


def _caption_templates():
    return [t for t in _social_pro_load(_CAPTION_TEMPLATES_FILE, "templates")["templates"]
            if isinstance(t, dict) and t.get("id")]


def _caption_template_save(name, body, hashtags, template_id=""):
    """Create or update a caption template. Returns (tpl, error)."""
    name = str(name or "").strip()[:80]
    body = str(body or "").strip()[:4000]
    hashtags = str(hashtags or "").strip()[:1000]
    if not name:
        return None, "টেমপ্লেটের নাম দিন।"
    if not body and not hashtags:
        return None, "টেমপ্লেটের লেখা বা হ্যাশট্যাগ — কমপক্ষে একটা দিন।"
    with _SOCIAL_PRO_LOCK:
        data = _social_pro_load(_CAPTION_TEMPLATES_FILE, "templates")
        tpl = None
        if template_id:
            tpl = next((t for t in data["templates"]
                        if isinstance(t, dict) and str(t.get("id")) == str(template_id)), None)
            if tpl is None:
                return None, "টেমপ্লেটটি পাওয়া যায়নি।"
        if tpl is None:
            tpl = {"id": uuid.uuid4().hex, "created_at": time.time()}
            data["templates"].append(tpl)
        tpl.update({"name": name, "body": body, "hashtags": hashtags,
                    "updated_at": time.time()})
        _social_pro_save(_CAPTION_TEMPLATES_FILE, data)
        return dict(tpl), None


def _caption_template_delete(template_id):
    with _SOCIAL_PRO_LOCK:
        data = _social_pro_load(_CAPTION_TEMPLATES_FILE, "templates")
        before = len(data["templates"])
        data["templates"] = [t for t in data["templates"]
                             if not (isinstance(t, dict)
                                     and str(t.get("id")) == str(template_id))]
        if len(data["templates"]) == before:
            return False, "টেমপ্লেটটি পাওয়া যায়নি।"
        _social_pro_save(_CAPTION_TEMPLATES_FILE, data)
    return True, "টেমপ্লেট মুছে ফেলা হয়েছে।"


def _caption_template(template_id):
    return next((t for t in _caption_templates()
                 if str(t.get("id")) == str(template_id or "")), None)


def _post_history():
    """History entries, newest first."""
    entries = [e for e in _social_pro_load(_POST_HISTORY_FILE, "posts")["posts"]
               if isinstance(e, dict) and e.get("id")]
    return sorted(entries, key=lambda e: float(e.get("created_at") or 0), reverse=True)


# SCHEDULE_FIXES_V1 (2026-12-19): a per-account result is not just
# ok/failed. "skipped_duplicate" = already posted to that account, so
# the send was skipped on purpose (never a silent double-post).
# "processing_unknown" = the platform was still processing when we
# stopped waiting — the post may still publish, so a blind retry
# could duplicate it and is blocked until donal checks the platform.
_RESULT_STATES = ("sent", "failed", "skipped_duplicate", "processing_unknown")


def _result_state(result):
    """State of one stored/fresh result; old rows infer from ok."""
    if not isinstance(result, dict):
        return "failed"
    if result.get("ok"):
        return "sent"
    state = str(result.get("state") or "")
    if state in ("skipped_duplicate", "processing_unknown"):
        return state
    if result.get("skipped"):
        return "skipped_duplicate"
    if result.get("processing"):
        return "processing_unknown"
    return "failed"


def _retry_account_ids(results, confirm_processing=False):
    """Accounts a retry may resend to: FAILED ones only. Sent and
    skipped-duplicate accounts are never resent; processing-unknown
    accounts only after donal confirms he checked the platform."""
    out = []
    for r in results or []:
        if not isinstance(r, dict) or not r.get("account_id"):
            continue
        state = _result_state(r)
        if state == "failed" or (confirm_processing
                                 and state == "processing_unknown"):
            aid = str(r["account_id"])
            if aid not in out:
                out.append(aid)
    return out


def _processing_account_ids(results):
    return [str(r["account_id"]) for r in results or []
            if isinstance(r, dict) and r.get("account_id")
            and _result_state(r) == "processing_unknown"]


def _safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _post_history_clean_results(results):
    """Sanitised per-account results for storage (ids/labels/links
    only — never a token). Each carries updated_at so a result merged
    in by a later retry still counts at its real send time for the
    duplicate-skip check, even though the entry keeps its original
    created_at (same card, same place — RETRY_MERGE_V1)."""
    clean = []
    for r in results or []:
        if not isinstance(r, dict):
            continue
        state = _result_state(r)
        clean.append({
            "account_id": str(r.get("account_id") or ""),
            "platform": str(r.get("platform") or ""),
            "platform_key": str(r.get("platform_key") or ""),
            "label": str(r.get("label") or ""),
            "ok": state == "sent",
            "state": state,
            "url": r.get("url") or None,
            "remote_id": str(r.get("remote_id") or
                             _social_result_remote_id(
                                 str(r.get("platform_key") or ""),
                                 r.get("url"))),
            "first_comment": (r.get("first_comment")
                              if isinstance(r.get("first_comment"), dict)
                              else None),
            "note": str(r.get("note") or "") or None,
            "error": _social_clean_log(r.get("error")) if r.get("error") else None,
            "updated_at": _safe_float(r.get("updated_at"), 0.0) or time.time(),
        })
    return clean


def _post_history_counts(clean):
    return {
        "ok_count": sum(1 for r in clean if r["state"] == "sent"),
        "fail_count": sum(1 for r in clean if r["state"] == "failed"),
        "skipped_count": sum(1 for r in clean
                             if r["state"] == "skipped_duplicate"),
        "unknown_count": sum(1 for r in clean
                             if r["state"] == "processing_unknown"),
    }


def _post_history_merge(entry_id, results, error="", note="",
                        scheduled_post_id=""):
    """RETRY_MERGE_V1 (2026-12-23): a retry outcome updates the SAME
    history entry in place — where "failed" showed, "posted" now
    shows; no second entry/notification is created. Per-account
    results replace the old row for that account (order kept, new
    accounts appended), counts recomputed, created_at unchanged.
    Returns the updated entry, or None when the entry is gone (the
    caller then records a fresh entry so nothing is lost)."""
    if not entry_id:
        return None
    try:
        clean = _post_history_clean_results(results)
        with _SOCIAL_PRO_LOCK:
            data = _social_pro_load(_POST_HISTORY_FILE, "posts")
            entry = next((e for e in data["posts"]
                          if isinstance(e, dict)
                          and str(e.get("id")) == str(entry_id)), None)
            if entry is None:
                return None
            merged = [r for r in (entry.get("results") or [])
                      if isinstance(r, dict)]
            pos = {str(r.get("account_id") or ""): i
                   for i, r in enumerate(merged)}
            for r in clean:
                aid = str(r.get("account_id") or "")
                if aid and aid in pos:
                    merged[pos[aid]] = r
                else:
                    if aid:
                        pos[aid] = len(merged)
                    merged.append(r)
            entry["results"] = merged
            entry.update(_post_history_counts(merged))
            entry["attempts"] = _safe_int(entry.get("attempts"), 1) + 1
            entry["updated_at"] = time.time()
            if scheduled_post_id and not entry.get("scheduled_post_id"):
                entry["scheduled_post_id"] = str(scheduled_post_id)
            if entry["fail_count"] or entry["unknown_count"]:
                if error:
                    entry["error"] = _social_clean_log(error)
            else:
                entry["error"] = ""
            if note:
                entry["note"] = str(note)
            _social_pro_save(_POST_HISTORY_FILE, data)
            return entry
    except Exception:
        return None


def _post_history_record(video, caption, results, source="now", fields=None,
                         thumb_source="frame", cover_ms=0, product_photo_url="",
                         scheduled_post_id="", error="", first_comment=None,
                         note="", created_at=None):
    """Record one post attempt. Results are sanitised (ids/labels/links
    only — never a token). Best-effort: history must never break a post.
    SCHEDULE_FIXES_V1: tolerant of old/odd stored values, and every
    scheduled-send outcome (validation failure and crash included)
    lands here — see _schedule_send_post."""
    try:
        clean = _post_history_clean_results(results)
        fc = first_comment if isinstance(first_comment, dict) else {}
        stamp = _safe_float(created_at, 0.0) or time.time()
        entry = {
            "id": uuid.uuid4().hex, "created_at": stamp,
            "created_text": _social_datetime_text(stamp),
            "video": str(video or ""), "caption": str(caption or "")[:5000],
            "source": str(source or "now"), "results": clean,
            "fields": {str(k): str(v) for k, v in
                       (fields if isinstance(fields, dict) else {}).items()
                       if isinstance(v, (str, int, float))},
            "thumb_source": str(thumb_source or "frame"),
            "cover_ms": _safe_int(cover_ms, 0),
            "product_photo_url": str(product_photo_url or ""),
            "scheduled_post_id": str(scheduled_post_id or ""),
            "first_comment": _first_comment_clean(
                fc.get("enabled"), fc.get("text")),
            "error": _social_clean_log(error) if error else "",
            "note": str(note or ""),
            "attempts": 1,
            **_post_history_counts(clean),
        }
        with _SOCIAL_PRO_LOCK:
            data = _social_pro_load(_POST_HISTORY_FILE, "posts")
            data["posts"].append(entry)
            data["posts"] = data["posts"][-_POST_HISTORY_MAX:]
            _social_pro_save(_POST_HISTORY_FILE, data)
        return entry
    except Exception:
        return None


def _social_duplicate_posts(video, account_ids):
    """Past SUCCESSFUL posts of this exact video to any of these
    accounts — the duplicate-post warning source."""
    wanted = {str(a) for a in (account_ids or [])}
    if not video or not wanted:
        return []
    out = []
    for entry in _post_history():
        if entry.get("video") != video:
            continue
        for r in entry.get("results") or []:
            if isinstance(r, dict) and r.get("ok") \
                    and str(r.get("account_id") or "") in wanted:
                out.append({"label": r.get("label") or r.get("platform") or "",
                            "platform": r.get("platform") or "",
                            "url": r.get("url"),
                            "account_id": str(r.get("account_id") or ""),
                            "created_at": _safe_float(entry.get("created_at"), 0.0),
                            "scheduled_post_id": str(entry.get("scheduled_post_id") or ""),
                            "state": "sent",
                            "created_text": _bn_datetime_display(
                                entry.get("created_text") or ""),
                            "platform_key": str(r.get("platform_key") or
                                                str(r.get("account_id") or "").split(":", 1)[0])})
    return out


def _schedule_duplicate_skip(video, account_id, since_epoch):
    """SCHEDULE_FIXES_V1: at send time, has this exact video already
    gone to this account AFTER the post was scheduled (or after the
    original attempt a retry belongs to)? A success recorded before
    scheduling was already warned about and explicitly overridden, so
    it does not block. A processing-unknown result after scheduling
    also blocks — it may still publish. Returns the history hit or
    None; the caller skips that account with an honest note instead
    of silently double-posting."""
    if not video or not account_id:
        return None
    since = _safe_float(since_epoch, 0.0)
    for entry in _post_history():
        if entry.get("video") != video:
            continue
        for r in entry.get("results") or []:
            if not isinstance(r, dict):
                continue
            if str(r.get("account_id") or "") != str(account_id):
                continue
            # RETRY_MERGE_V1: a retry success merged into an old entry
            # counts at its real send time, not the entry's birth.
            _when = max(_safe_float(entry.get("created_at"), 0.0),
                        _safe_float(r.get("updated_at"), 0.0))
            if _when <= since:
                continue
            state = _result_state(r)
            if state in ("sent", "processing_unknown"):
                return {"label": r.get("label") or r.get("platform") or "",
                        "platform": r.get("platform") or "",
                        "url": r.get("url"), "state": state,
                        "created_text": _bn_datetime_display(
                            entry.get("created_text") or "")}
    return None


def _post_history_delete(entry_ids):
    """HISTORY_ALL_V1: delete history entries by id (record only —
    the posted video on the platform is untouched). Returns count."""
    wanted = {str(x) for x in (entry_ids or []) if str(x)}
    if not wanted:
        return 0
    with _SOCIAL_PRO_LOCK:
        data = _social_pro_load(_POST_HISTORY_FILE, "posts")
        before = len(data["posts"])
        data["posts"] = [e for e in data["posts"]
                         if not (isinstance(e, dict)
                                 and str(e.get("id")) in wanted)]
        removed = before - len(data["posts"])
        if removed:
            _social_pro_save(_POST_HISTORY_FILE, data)
    return removed


def _history_result_stats(entry, result, cache_entries):
    """Cached views/likes/comments for one result, or (None, reason).
    Never invents a number: TikTok/Telegram have no such API here."""
    platform = str(result.get("platform_key") or "")
    if result.get("state") != "sent":
        return None, ""
    if platform == "tiktok":
        return None, "TikTok draft-এর views API-তে পাওয়া যায় না"
    if platform not in ("facebook", "youtube", "instagram"):
        return None, "এই প্ল্যাটফর্মের API থেকে views আনা যায় না"
    key = str(result.get("account_id") or "") + "|" + str(result.get("url") or "")
    cached = cache_entries.get(key) or {}
    stats = cached.get("stats") if isinstance(cached.get("stats"), dict) else None
    if stats and any(v is not None for v in stats.values()):
        out = {k: _insights_number(stats.get(k))
               for k in ("views", "likes", "comments")}
        return out, (str(cached.get("error") or "")
                     if out["views"] is None else "")
    if cached.get("error"):
        return None, str(cached["error"])
    return None, "এখনো ফলাফল আনা হয়নি — উপরে ‘ফলাফল আপডেট করুন’ চাপুন"

def _post_history_retry(entry_id, confirm_processing=False):
    """Explicit retry of a history entry's FAILED accounts only, via
    the scheduled-send path (claim-before-send, background thread).
    SCHEDULE_FIXES_V1: sent / skipped-duplicate accounts are never
    resent, and a processing-unknown account is blocked until donal
    confirms he checked the platform (blind retry could duplicate).
    Returns (ok, message)."""
    entry = next((e for e in _post_history() if str(e.get("id")) == str(entry_id)), None)
    if not entry:
        return False, "হিস্ট্রির পোস্টটি পাওয়া যায়নি।"
    results = entry.get("results") if isinstance(entry.get("results"), list) else []
    failed_ids = _retry_account_ids(results, confirm_processing)
    processing_ids = _processing_account_ids(results)
    if not failed_ids:
        if processing_ids and not confirm_processing:
            return False, ("⚠️ এই পোস্টটি প্ল্যাটফর্মে প্রসেস হচ্ছে কিনা নিশ্চিত নয় — "
                           "আগে প্ল্যাটফর্মে গিয়ে দেখুন পোস্টটি গেছে কিনা। না দেখে আবার "
                           "পাঠালে দুইবার পোস্ট হয়ে যেতে পারে। প্ল্যাটফর্মে না গিয়ে থাকলে "
                           "“প্ল্যাটফর্মে দেখেছি, পোস্ট যায়নি” টিক দিয়ে আবার পাঠান।")
        return False, "এই পোস্টে ব্যর্থ কোনো অ্যাকাউন্ট নেই — আবার পাঠানোর দরকার নেই।"
    video = str(entry.get("video") or "")
    if not video or not (OUT / video).is_file():
        return False, "ভিডিও ফাইল পাওয়া যায়নি: " + video
    caption = str(entry.get("caption") or "")
    fields = entry.get("fields") if isinstance(entry.get("fields"), dict) else {}
    fields = dict(fields)
    if not fields:
        fields = _social_prefill_fields(caption, "")
    labels = {}
    for aid in failed_ids:
        acct = _social_account(aid)
        labels[aid] = str(acct.get("label") if acct else aid)
    thumb_source = str(entry.get("thumb_source") or "frame")
    if thumb_source not in ("frame", "photo", "upload", "framepick"):
        thumb_source = "frame"
    post = _schedule_create(
        video, failed_ids, caption, fields, thumb_source,
        _safe_int(entry.get("cover_ms"), 0),
        str(entry.get("product_photo_url") or ""), time.time(),
        account_labels=labels, first_comment=entry.get("first_comment"),
        duplicate_since=_safe_float(entry.get("created_at"), 0.0) or None,
        history_entry_id=str(entry.get("id") or ""))
    ok, message = _schedule_send_now(post["id"],
                                     confirm_processing=confirm_processing)
    if ok:
        message = ("শুধু ব্যর্থ অ্যাকাউন্টে আবার পাঠানো শুরু হয়েছে: "
                   + ", ".join(labels.values())
                   + " — যেগুলো আগেই পোস্ট হয়েছে সেগুলোতে আবার যাবে না। "
                   + "ফলাফল এই একই পোস্টের কার্ডেই বদলে যাবে — আলাদা নতুন "
                   + "এন্ট্রি হবে না। কিছুক্ষণ পর রিফ্রেশ করে দেখুন।")
        if processing_ids and not confirm_processing:
            message += (" প্রসেস-অনিশ্চিত অ্যাকাউন্টে পাঠানো হয়নি — আগে প্ল্যাটফর্মে "
                        "দেখে নিন।")
    return ok, message


def _post_history_fb_verify(entry_id, account_id=""):
    """FB_PUBLISH_VERIFY_V1 rescue: re-check one Facebook history
    result against Meta. Ready+unpublished publishes the SAME video
    in place (no re-upload, no duplicate); the history entry (and
    its scheduled post, when linked) is updated to the proven state.
    Also covers older entries marked "sent" before verification
    existed — exactly donal's stuck post. Returns (ok, message)."""
    entry = next((e for e in _post_history()
                  if str(e.get("id")) == str(entry_id)), None)
    if not entry:
        return False, "হিস্ট্রির পোস্টটি পাওয়া যায়নি।"
    results = entry.get("results") if isinstance(entry.get("results"), list) else []
    target = None
    for r in results:
        if not isinstance(r, dict):
            continue
        key = str(r.get("platform_key") or
                  str(r.get("account_id") or "").split(":", 1)[0])
        if key != "facebook":
            continue
        if account_id and str(r.get("account_id") or "") != str(account_id):
            continue
        if _result_state(r) not in ("sent", "processing_unknown"):
            continue
        target = r
        break
    if target is None:
        return False, "এই পোস্টে যাচাই করার মতো Facebook ফলাফল নেই।"
    acct = _social_account(str(target.get("account_id") or ""))
    if not acct:
        return False, ("Facebook অ্যাকাউন্টটি পাওয়া যায়নি — আবার Connect "
                       "করে তারপর যাচাই করুন।")
    data = _social_load()
    token, err = _social_access_token(acct, data)
    if err:
        return False, "অবস্থা যাচাই করা যায়নি: " + str(err)
    remote_id = _social_result_remote_id(
        "facebook", target.get("url"), target.get("remote_id"))
    if not remote_id:
        return False, ("ভিডিওর ID সংরক্ষিত নেই, তাই অবস্থা যাচাই করা "
                       "যায়নি।")
    # Shorter bounded wait than a fresh publish: this is a re-check,
    # and an unpublished video gets its in-place publish attempt
    # inside the verify loop.
    state, url, verify_err, verify_note = \
        _social_facebook_verify_published(token, remote_id, attempts=13)
    updated = dict(target)
    updated.update({"ok": state == "sent", "state": state, "url": url,
                    "remote_id": remote_id,
                    "error": _social_clean_log(verify_err) if verify_err else None})
    old_note = str(target.get("note") or "")
    if state == "sent" and "বানানো" in old_note and not verify_note:
        # The fallback-link label is stale once a real permalink is in.
        old_note = " ".join(s for s in old_note.split("। ")
                            if "বানানো" not in s).strip()
    notes = [n for n in (old_note, verify_note) if n]
    updated["note"] = " ".join(notes) or None
    fc_message = ""
    if state == "sent":
        fc_cfg = entry.get("first_comment") \
            if isinstance(entry.get("first_comment"), dict) else {}
        fc_state = target.get("first_comment") \
            if isinstance(target.get("first_comment"), dict) else {}
        if fc_cfg.get("enabled") and fc_state.get("status") == "deferred":
            fc_result = _social_first_comment(acct, updated, fc_cfg, data)
            updated["first_comment"] = fc_result
            fc_message = str(fc_result.get("message") or "")
            if fc_message:
                updated["note"] = ((str(updated["note"]) + " ")
                                   if updated.get("note") else "") + fc_message
    # Persist into history (reload under the lock; network work above
    # stayed outside it).
    with _SOCIAL_PRO_LOCK:
        hist = _social_pro_load(_POST_HISTORY_FILE, "posts")
        for e in hist["posts"]:
            if not isinstance(e, dict) or str(e.get("id")) != str(entry_id):
                continue
            rows = e.get("results") if isinstance(e.get("results"), list) else []
            for i, r in enumerate(rows):
                if isinstance(r, dict) and str(r.get("account_id") or "") == \
                        str(target.get("account_id") or ""):
                    rows[i] = updated
                    break
            e["results"] = rows
            e["ok_count"] = sum(1 for r in rows if _result_state(r) == "sent")
            e["fail_count"] = sum(1 for r in rows if _result_state(r) == "failed")
            e["skipped_count"] = sum(
                1 for r in rows if _result_state(r) == "skipped_duplicate")
            e["unknown_count"] = sum(
                1 for r in rows if _result_state(r) == "processing_unknown")
            break
        _social_pro_save(_POST_HISTORY_FILE, hist)
    # Keep the linked scheduled post in step, when there is one.
    scheduled_id = str(entry.get("scheduled_post_id") or "")
    if scheduled_id:
        try:
            with _SCHEDULE_LOCK:
                sched = _schedule_load()
                for post in sched.get("posts", []):
                    if not isinstance(post, dict) or \
                            str(post.get("id") or "") != scheduled_id:
                        continue
                    rows = post.get("results") \
                        if isinstance(post.get("results"), list) else []
                    for i, r in enumerate(rows):
                        if isinstance(r, dict) and \
                                str(r.get("account_id") or "") == \
                                str(target.get("account_id") or ""):
                            rows[i] = updated
                            break
                    post["results"] = rows
                    status, final_error = _schedule_status(rows, None)
                    post["status"] = status
                    post["error"] = final_error
                    _schedule_save(sched)
                    break
        except Exception:
            pass
    label = str(target.get("label") or "Facebook Page")
    if state == "sent":
        message = ("✅ যাচাই হয়েছে — “" + label + "”-এর ভিডিওটি এখন "
                   "Facebook Page-এ প্রকাশিত। আবার আপলোড করা হয়নি।")
        if fc_message:
            message += " " + fc_message
        return True, message
    if state == "failed":
        return False, ("✕ যাচাইয়ে দেখা গেছে Facebook ভিডিওটি প্রকাশ করতে "
                       "পারেনি — হিস্ট্রিতে ব্যর্থ হিসেবে চিহ্নিত করা হয়েছে। "
                       + str(verify_err or ""))
    return False, ("⚠️ এখনো নিশ্চিত নয় — " + str(verify_err or
                   "Facebook এখনো প্রসেস করছে।"))


# THUMB_CHANGE_V1 (2026-12-23, donal: "post kora video er thamnel
# change korar option daw"): change the thumbnail of an ALREADY
# POSTED Facebook video from History. Source choices mirror the post
# page: product photo / picked frame / own upload. Sets it via
# POST /{video-id}/thumbnails (is_preferred=true) and verifies via
# the thumbnails list — honest wording either way. TikTok and
# Instagram have no API to change a posted video's cover; the
# History page says so instead of offering a dead button.
def _post_history_fb_thumbnail(entry_id, account_id="", source="photo",
                               cover_ms=0, upload=None, platform="facebook"):
    """Change one posted video's thumbnail (Facebook or YouTube — the
    two platforms whose API allows it). Returns (ok, msg)."""
    entry = next((e for e in _post_history()
                  if str(e.get("id")) == str(entry_id)), None)
    if not entry:
        return False, "হিস্ট্রির পোস্টটি পাওয়া যায়নি।"
    results = entry.get("results") if isinstance(entry.get("results"), list) else []
    target = None
    for r in results:
        if not isinstance(r, dict):
            continue
        key = str(r.get("platform_key") or
                  str(r.get("account_id") or "").split(":", 1)[0])
        if key != platform:
            continue
        if account_id and str(r.get("account_id") or "") != str(account_id):
            continue
        if _result_state(r) not in ("sent", "processing_unknown"):
            continue
        target = r
        break
    if target is None:
        return False, ("এই পোস্টে থাম্বনেইল বদলানোর মতো প্রকাশিত "
                       + platform + " ভিডিও নেই।")
    acct = _social_account(str(target.get("account_id") or ""))
    if not acct:
        return False, ("অ্যাকাউন্টটি পাওয়া যায়নি — আবার Connect "
                       "করে তারপর চেষ্টা করুন।")
    remote_id = _social_result_remote_id(
        platform, target.get("url"), target.get("remote_id"))
    if not remote_id:
        return False, "ভিডিওর ID সংরক্ষিত নেই, তাই থাম্বনেইল বদলানো যায়নি।"
    source = str(source or "photo").strip()
    if source not in ("photo", "framepick", "upload"):
        return False, "থাম্বনেইলের ধরন বাছুন — প্রোডাক্টের ছবি, ভিডিওর ফ্রেম, বা নিজের ছবি।"
    thumb_path, delete_after = None, False
    try:
        if source == "photo":
            thumb_path, dl_err = _social_download_product_photo(
                str(entry.get("product_photo_url") or ""))
            if thumb_path is None:
                return False, ("প্রোডাক্টের ছবি আনা যায়নি (" + str(dl_err or "")
                               + ") — থাম্বনেইল বদলানো হয়নি। অন্য ধরন বেছে চেষ্টা করুন।")
            delete_after = True
        elif source == "framepick":
            video = str(entry.get("video") or "")
            video_path = OUT / video
            if not video or Path(video).name != video or not video_path.is_file():
                return False, ("ভিডিও ফাইল পাওয়া যায়নি (" + video
                               + ") — ফ্রেম থেকে থাম্বনেইল বানানো যাবে না। "
                               "প্রোডাক্টের ছবি বা নিজের ছবি বাছুন।")
            cover_ms = max(0, _safe_int(cover_ms, 0))
            dur = _social_video_info(video_path).get("duration")
            if dur:
                cover_ms = min(cover_ms, max(0, int(dur * 1000) - 100))
            thumb_path = _social_frame_at(video_path, cover_ms)
            if thumb_path is None:
                return False, ("বাছা ফ্রেম আনা যায়নি — থাম্বনেইল বদলানো হয়নি। "
                               "অন্য সেকেন্ড বেছে চেষ্টা করুন।")
        else:  # upload
            thumb_path, up_err = _social_save_thumbnail(upload)
            if up_err:
                return False, up_err + " থাম্বনেইল বদলানো হয়নি।"
            if thumb_path is None:
                return False, "নিজের ছবি বেছে ফাইলটি দিন — থাম্বনেইল বদলানো হয়নি।"
            delete_after = True
        data = _social_load()
        token, err = _social_access_token(acct, data)
        if err:
            return False, "থাম্বনেইল বদলানো যায়নি: " + str(err)
        if platform == "youtube":
            ok, terr = _social_youtube_thumbnail(token, remote_id, thumb_path)
            note = ("থাম্বনেইল বদলানো হয়েছে (YouTube গ্রহণ করেছে)।"
                    if ok else "থাম্বনেইল বদলানো যায়নি: " + str(terr or ""))
        else:
            ok, terr = _social_facebook_thumbnail(token, remote_id, thumb_path)
            note = _social_facebook_thumbnail_note(token, remote_id, ok, terr)
    finally:
        if delete_after and thumb_path is not None:
            try:
                Path(thumb_path).unlink()
            except OSError:
                pass
    label = str(target.get("label") or "Facebook Page")
    # Persist the honest note + chosen source on the history entry.
    with _SOCIAL_PRO_LOCK:
        hist = _social_pro_load(_POST_HISTORY_FILE, "posts")
        for e in hist["posts"]:
            if not isinstance(e, dict) or str(e.get("id")) != str(entry_id):
                continue
            rows = e.get("results") if isinstance(e.get("results"), list) else []
            for r in rows:
                if isinstance(r, dict) and str(r.get("account_id") or "") == \
                        str(target.get("account_id") or ""):
                    r["note"] = note
                    break
            e["thumb_source"] = source
            if source == "framepick":
                e["cover_ms"] = cover_ms
            break
        _social_pro_save(_POST_HISTORY_FILE, hist)
    if ok and ("যাচাই করা" in note or platform == "youtube"):
        return True, ("✅ “" + label + "”-এর পোস্ট করা ভিডিওর থাম্বনেইল "
                      "বদলানো হয়েছে। দেখতে একটু সময় লাগতে পারে।")
    if ok:
        return True, ("থাম্বনেইল পাঠানো হয়েছে “" + label + "”-এর ভিডিওতে, "
                      "কিন্তু Facebook যাচাইয়ে এখনো দেখা যাচ্ছে না — "
                      "কিছুক্ষণ পর Page-এ দেখে নিন।")
    return False, "✕ থাম্বনেইল বদলানো যায়নি: " + str(terr or note)


# SOCIAL_ADVANCED_POST_V1 (2026-12-19): advanced post composer.
# Drafts + insights cache are local user data (chmod 600, gitignored,
# no tokens). Insights are only ever provider-returned numbers; when a
# platform/permission cannot supply them the UI says so honestly.
_POST_DRAFTS_FILE = _ADMIN_ROOT / ".post_drafts.json"
_POST_INSIGHTS_FILE = _ADMIN_ROOT / ".post_insights_cache.json"
_POST_DRAFT_MAX = 20
_POST_DRAFT_FIELDS = ("yt_title", "yt_description", "yt_tags", "tt_title", "tt_mode",
                      "ig_caption", "fb_description", "tg_caption")


def _post_draft_sanitize(payload):
    payload = payload if isinstance(payload, dict) else {}
    fields_in = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}
    fields = {key: str(fields_in.get(key) or "")[:6000]
              for key in _POST_DRAFT_FIELDS}
    accounts = payload.get("accounts") if isinstance(payload.get("accounts"), list) else []
    try:
        cover_ms = max(0, int(payload.get("cover_ms") or 0))
    except (TypeError, ValueError):
        cover_ms = 0
    thumb_source = str(payload.get("thumb_source") or "frame")
    if thumb_source not in ("frame", "photo", "upload", "framepick"):
        thumb_source = "frame"
    post_mode = str(payload.get("post_mode") or "now")
    if post_mode not in ("now", "schedule"):
        post_mode = "now"
    return {
        "video": str(payload.get("video") or "")[:160],
        "caption": str(payload.get("caption") or "")[:5000],
        "accounts": [str(a)[:160] for a in accounts if str(a).strip()][:30],
        "fields": fields,
        "thumb_source": thumb_source,
        "cover_ms": cover_ms,
        "post_mode": post_mode,
        "schedule_at": str(payload.get("schedule_at") or "")[:32],
        "first_comment_enabled": bool(payload.get("first_comment_enabled")),
        "first_comment_text": str(payload.get("first_comment_text") or "")[:1000],
    }


def _post_drafts():
    rows = [d for d in _social_pro_load(_POST_DRAFTS_FILE, "drafts")["drafts"]
            if isinstance(d, dict) and d.get("id")]
    return sorted(rows, key=lambda d: float(d.get("updated_at") or 0),
                  reverse=True)


def _post_draft_save(payload, draft_id=""):
    clean = _post_draft_sanitize(payload)
    if not (clean["video"] or clean["caption"].strip() or clean["accounts"]):
        return None, "ড্রাফটে সংরক্ষণের মতো কিছু নেই।"
    with _SOCIAL_PRO_LOCK:
        data = _social_pro_load(_POST_DRAFTS_FILE, "drafts")
        draft = None
        if draft_id:
            draft = next((d for d in data["drafts"]
                          if isinstance(d, dict)
                          and str(d.get("id")) == str(draft_id)), None)
        if draft is None:
            draft = {"id": uuid.uuid4().hex, "created_at": time.time()}
            data["drafts"].append(draft)
        draft.update(clean)
        draft["updated_at"] = time.time()
        data["drafts"] = sorted(
            [d for d in data["drafts"] if isinstance(d, dict)],
            key=lambda d: float(d.get("updated_at") or 0))[-_POST_DRAFT_MAX:]
        _social_pro_save(_POST_DRAFTS_FILE, data)
        saved = dict(draft)
        saved["updated_text"] = _bn_datetime_display(
            _social_datetime_text(saved.get("updated_at")))
        saved["updated_display"] = saved["updated_text"]
        return saved, None


def _post_draft_delete(draft_id):
    with _SOCIAL_PRO_LOCK:
        data = _social_pro_load(_POST_DRAFTS_FILE, "drafts")
        before = len(data["drafts"])
        data["drafts"] = [d for d in data["drafts"]
                          if not (isinstance(d, dict)
                                  and str(d.get("id")) == str(draft_id))]
        if len(data["drafts"]) == before:
            return False, "ড্রাফটটি পাওয়া যায়নি।"
        _social_pro_save(_POST_DRAFTS_FILE, data)
    return True, "ড্রাফট মুছে ফেলা হয়েছে।"


def _post_draft(draft_id):
    return next((d for d in _post_drafts()
                 if str(d.get("id")) == str(draft_id or "")), None)


def _post_draft_display(drafts=None):
    titles = {v["name"]: str(v.get("title") or "")
              for v in _social_finished_videos()}
    public = {a["id"]: a for a in _social_public_accounts()}
    out = []
    for draft in (drafts if drafts is not None else _post_drafts()):
        row = dict(draft)
        caption = str(row.get("caption") or "").strip()
        row["title"] = (titles.get(str(row.get("video") or ""))
                        or (caption.splitlines()[0][:70] if caption else "")
                        or "নামহীন ড্রাফট")
        row["updated_display"] = _bn_datetime_display(
            _social_datetime_text(row.get("updated_at")))
        row["updated_text"] = row["updated_display"]
        row["accounts_display"] = [
            public[aid] for aid in row.get("accounts") or [] if aid in public]
        row["account_chips"] = [
            public[aid] for aid in row.get("accounts") or [] if aid in public]
        out.append(row)
    return out


def _hashtag_suggestions(title="", caption="", templates=None):
    """Deterministic suggestions from the product's own words, saved
    hashtag sets and a small shop set. No invented offer claims."""
    text = " ".join([str(title or ""), str(caption or "")]).lower()
    out, seen = [], set()

    def add(raw):
        tag = str(raw or "").strip().lstrip("#")
        tag = re.sub(r"[^\w\u0980-\u09FF]", "", tag, flags=re.UNICODE)
        if len(tag) < 2 or len(tag) > 40:
            return
        key = tag.lower()
        if key not in seen:
            seen.add(key)
            out.append("#" + tag)

    keyword_tags = (
        (("chopper", "চপার", "kitchen", "রান্নাঘর", "food", "খাবার"),
         ("রান্নাঘর", "kitchenhacks", "foodchopper")),
        (("rechargeable", "রিচার্জেবল", "electric", "ইলেকট্রিক"),
         ("rechargeable", "gadgetbd")),
        (("light", "লাইট", "led", "sensor", "সেন্সর"),
         ("ledlight", "sensorlight", "gadgetbd")),
        (("bag", "ব্যাগ", "sealer", "সিলার"), ("bagsealer", "kitchenhacks")),
        (("lunch", "লাঞ্চ", "box", "বক্স"), ("lunchbox", "kitchenhacks")),
        (("clean", "পরিষ্কার", "wash", "ধোয়া"), ("easyclean", "homehacks")),
    )
    for needles, tags in keyword_tags:
        if any(n in text for n in needles):
            for tag in tags:
                add(tag)
    stop = {"the", "and", "for", "with", "this", "that", "from", "your",
            "মাত্র", "টাকা", "অর্ডার", "করুন", "দিয়ে", "জন্য", "একটি",
            "এই", "আর", "খুব", "সহজ", "দেখুন"}
    for word in re.findall(r"[A-Za-z][A-Za-z0-9]{2,}|\u0980-\u09FF{3,}", text):
        if word.lower() not in stop:
            add(word)
        if len(out) >= 8:
            break
    for tpl in (templates if templates is not None else _caption_templates()):
        for tag in re.findall(r"#([^\s#]+)", str((tpl or {}).get("hashtags") or "")):
            add(tag)
    for tag in ("goince", "onlineshoppingbd", "cashondelivery", "ঢাকা",
                "bangladesh", "ক্যাশঅনডেলিভারি"):
        add(tag)
    return out[:12]


def _first_comment_clean(enabled, text):
    return {"enabled": bool(enabled),
            "text": str(text or "").strip()[:1000]}


def _social_result_remote_id(platform, url, remote_id=""):
    if remote_id:
        return str(remote_id)
    text = str(url or "")
    if platform == "facebook":
        m = re.search(r"facebook\.com/(?:reel/|watch/?\?v=|video\.php\?v=|[^/?#]+/(?:videos|posts)/)([A-Za-z0-9_-]{5,})", text)
        return m.group(1) if m else ""
    if platform == "youtube":
        m = re.search(r"(?:[?&]v=|youtu\.be/|/shorts/)([A-Za-z0-9_-]{6,})", text)
        return m.group(1) if m else ""
    if platform == "telegram":
        m = re.search(r"t\.me/[^/]+/(\d+)", text)
        return m.group(1) if m else ""
    return ""


def _social_first_comment(acct, result, first_comment, data):
    """Post the order-link first comment after a successful publish.
    Facebook + Telegram are supported; other platforms get an honest
    unsupported note. Returns a status dict; never raises and never
    changes the publish outcome."""
    cfg = _first_comment_clean((first_comment or {}).get("enabled"),
                               (first_comment or {}).get("text"))
    if not cfg["enabled"]:
        return {"status": "off", "message": ""}
    if not cfg["text"]:
        return {"status": "skipped",
                "message": "প্রথম কমেন্ট চালু ছিল, কিন্তু লিংক/লেখা দেওয়া হয়নি।"}
    if _result_state(result or {}) == "processing_unknown":
        # FB_PUBLISH_VERIFY_V1: never comment on a possibly
        # unpublished object. The comment is deferred honestly; the
        # history rescue posts it once publish is confirmed.
        return {"status": "deferred",
                "message": "প্রথম কমেন্ট এখনো বসানো হয়নি — পোস্ট প্রকাশ "
                           "নিশ্চিত হলে হিস্ট্রি থেকে “অবস্থা যাচাই করুন” "
                           "চাপলেই কমেন্টটি বসবে।"}
    platform = str((acct or {}).get("platform") or "")
    remote_id = _social_result_remote_id(
        platform, (result or {}).get("url"), (result or {}).get("remote_id"))
    try:
        if platform == "facebook":
            if not remote_id:
                return {"status": "failed",
                        "message": "প্রথম কমেন্ট বসানো যায়নি: পোস্টের ID পাওয়া যায়নি।"}
            token, err = _social_access_token(acct, data)
            if err:
                return {"status": "failed",
                        "message": "প্রথম কমেন্ট বসানো যায়নি (পোস্ট হয়ে গেছে): " + str(err)}
            resp = requests.post(
                _social_graph_base() + "/" + remote_id + "/comments",
                data={"message": cfg["text"], "access_token": token},
                timeout=60)
            body = _social_http_ok(resp)
            if resp.status_code != 200 or not body.get("id"):
                return {"status": "failed",
                        "message": "প্রথম কমেন্ট বসানো যায়নি (পোস্ট হয়ে গেছে): " +
                        _social_error_text(body, f"HTTP {resp.status_code}")}
            comment_id = str(body["id"])
            pin = requests.post(
                _social_graph_base() + "/" + comment_id,
                data={"is_pinned": "true", "access_token": token},
                timeout=60)
            pin_body = _social_http_ok(pin)
            if pin.status_code == 200 and not isinstance(pin_body.get("error"), dict):
                return {"status": "pinned", "comment_id": comment_id,
                        "message": "প্রথম কমেন্টে অর্ডার লিংক বসিয়ে পিন করা হয়েছে।"}
            return {"status": "posted", "comment_id": comment_id,
                    "message": "প্রথম কমেন্টে অর্ডার লিংক বসানো হয়েছে; পিন করা যায়নি: " +
                    _social_error_text(pin_body, f"HTTP {pin.status_code}")}
        if platform == "telegram":
            bot_token = str(acct.get("bot_token") or acct.get("access_token") or "")
            chat_id = str((acct.get("extra") or {}).get("chat_id") or "")
            if not bot_token or not chat_id or not remote_id:
                return {"status": "failed",
                        "message": "প্রথম কমেন্ট বসানো যায়নি: Telegram message ID পাওয়া যায়নি।"}
            resp = requests.post(
                "https://api.telegram.org/bot" + bot_token + "/sendMessage",
                data={"chat_id": chat_id, "text": cfg["text"],
                      "reply_to_message_id": remote_id}, timeout=60)
            body = _social_http_ok(resp)
            result_body = body.get("result") if isinstance(body.get("result"), dict) else {}
            if resp.status_code != 200 or not result_body.get("message_id"):
                return {"status": "failed",
                        "message": "প্রথম কমেন্ট বসানো যায়নি (পোস্ট হয়ে গেছে): " +
                        _social_error_text(body, f"HTTP {resp.status_code}")}
            comment_id = str(result_body["message_id"])
            pin = requests.post(
                "https://api.telegram.org/bot" + bot_token + "/pinChatMessage",
                data={"chat_id": chat_id, "message_id": comment_id},
                timeout=60)
            if pin.status_code == 200 and _social_http_ok(pin).get("ok"):
                return {"status": "pinned", "comment_id": comment_id,
                        "message": "প্রথম কমেন্টে অর্ডার লিংক বসিয়ে পিন করা হয়েছে।"}
            return {"status": "posted", "comment_id": comment_id,
                    "message": "প্রথম কমেন্টে অর্ডার লিংক বসানো হয়েছে; পিন করা যায়নি।"}
    except Exception as exc:
        return {"status": "failed",
                "message": "প্রথম কমেন্ট বসানো যায়নি (পোস্ট হয়ে গেছে): " +
                _social_clean_log(str(exc))[:240]}
    return {"status": "unsupported",
            "message": "এই প্ল্যাটফর্মে API দিয়ে প্রথম কমেন্ট বসানো যায় না।"}


def _insights_cache():
    data = _admin_read_json(_POST_INSIGHTS_FILE, {})
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("entries"), dict):
        data["entries"] = {}
    return data


def _insights_save(data):
    _social_pro_save(_POST_INSIGHTS_FILE, data)


def _insights_number(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _insights_parse_facebook(insights_body, object_body):
    stats = {"views": None, "likes": None, "comments": None, "shares": None}
    for row in (insights_body or {}).get("data") or []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "")
        values = row.get("values") if isinstance(row.get("values"), list) else []
        value = values[-1].get("value") if values and isinstance(values[-1], dict) else None
        if isinstance(value, dict):
            value = sum(v for v in (_insights_number(x) for x in value.values())
                        if v is not None)
        number = _insights_number(value)
        if number is None:
            continue
        if name in ("total_video_views", "post_video_views", "video_views", "blue_reels_play_count", "fb_reels_total_plays", "post_media_view"):
            stats["views"] = number
        elif "reaction" in name or "like" in name:
            stats["likes"] = number
        elif "comment" in name:
            stats["comments"] = number
        elif "share" in name:
            stats["shares"] = number
    obj = object_body if isinstance(object_body, dict) else {}
    for key, field in (("likes", "likes"), ("comments", "comments")):
        node = obj.get(field) if isinstance(obj.get(field), dict) else {}
        summary = node.get("summary") if isinstance(node.get("summary"), dict) else {}
        number = _insights_number(summary.get("total_count"))
        if number is not None:
            stats[key] = number
    shares = obj.get("shares") if isinstance(obj.get("shares"), dict) else {}
    number = _insights_number(shares.get("count"))
    if number is not None:
        stats["shares"] = number
    return stats


def _insights_parse_youtube(body):
    items = (body or {}).get("items") if isinstance(body, dict) else []
    stats = ((items[0].get("statistics") or {}) if items and isinstance(items[0], dict)
             else {})
    return {"views": _insights_number(stats.get("viewCount")),
            "likes": _insights_number(stats.get("likeCount")),
            "comments": _insights_number(stats.get("commentCount")),
            "shares": None}


def _insights_parse_instagram(body):
    stats = {"views": None, "likes": None, "comments": None, "shares": None}
    mapping = {"views": "views", "plays": "views", "reach": "views",
               "likes": "likes", "comments": "comments", "shares": "shares"}
    for row in (body or {}).get("data") or []:
        if not isinstance(row, dict):
            continue
        key = mapping.get(str(row.get("name") or ""))
        values = row.get("values") if isinstance(row.get("values"), list) else []
        value = values[-1].get("value") if values and isinstance(values[-1], dict) else None
        number = _insights_number(value)
        if key and number is not None:
            stats[key] = number
    return stats


def _insights_fetch_one(acct, result, data):
    platform = str((acct or {}).get("platform") or
                   (result or {}).get("platform_key") or "")
    remote_id = _social_result_remote_id(
        platform, (result or {}).get("url"), (result or {}).get("remote_id"))
    if platform not in ("facebook", "youtube", "instagram"):
        return None, "এই প্ল্যাটফর্মের API থেকে ভিউ/লাইক/কমেন্ট আনা যায় না।"
    if not remote_id:
        return None, "পোস্টের ID সংরক্ষিত নেই, তাই ফলাফল আনা যায়নি।"
    token, err = _social_access_token(acct, data)
    if err:
        return None, str(err)
    try:
        if platform == "facebook":
            # INSIGHTS_FIX_V1: views metric alone first.
            stats = {"views": None, "likes": None, "comments": None, "shares": None}
            errors = []
            # FB_VIEWS_FIX_V2: code 1 on total_video_views for reels.
            # Try each path alone: reel play metrics, bare
            # video_insights totals, then post-level insights.
            attempts = [
                ("/video_insights", {"metric": "total_video_views", "period": "lifetime"}),
                ("/video_insights", {"metric": "blue_reels_play_count", "period": "lifetime"}),
                ("/video_insights", {"metric": "fb_reels_total_plays", "period": "lifetime"}),
                ("/video_insights", {}),
                ("/insights", {"metric": "post_video_views"}),
                ("/insights", {"metric": "post_media_view"}),
            ]
            for suffix, extra in attempts:
                params = dict(extra); params["access_token"] = token
                resp = requests.get(_social_graph_base() + "/" + remote_id + suffix, params=params, timeout=45)
                body = _social_http_ok(resp)
                parsed = _insights_parse_facebook(body, {})
                if parsed["views"] is not None:
                    stats["views"] = parsed["views"]; break
                if isinstance(body, dict) and body.get("error"):
                    label = extra.get("metric") or "video_insights"
                    errors.append(label + ": " + _social_error_text(body, ""))
            obj_resp = requests.get(
                _social_graph_base() + "/" + remote_id,
                params={"fields": "likes.summary(true),comments.summary(true),shares",
                        "access_token": token}, timeout=45)
            obj = _social_http_ok(obj_resp)
            for k, v in _insights_parse_facebook({}, obj).items():
                if v is not None:
                    stats[k] = v
            if stats["views"] is None:
                reason = " | ".join(e for e in errors if e)[:400]
                msg = ("Facebook views পাওয়া যায়নি"
                       + (": " + reason if reason else
                          " — read_insights অনুমতি লাগতে পারে।"))
                if all(v is None for v in stats.values()):
                    return None, msg
                return stats, msg
            return stats, ""
        if platform == "youtube":
            resp = requests.post(
                "https://oauth2.googleapis.com/token",
                data={"code": code, "client_id": client_id, "client_secret": client_secret,
                      "redirect_uri": redirect_uri, "grant_type": "authorization_code"}, timeout=30)
            body = _social_http_ok(resp)
            if resp.status_code != 200 or not body.get("access_token"):
                return None, _social_error_text(body, f"YouTube token exchange ব্যর্থ (HTTP {resp.status_code})")
            return {"access_token": body["access_token"], "refresh_token": body.get("refresh_token"),
                    "expires_in": body.get("expires_in")}, None
    except Exception as exc:
        return None, "সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:200]
    return None, "এই প্ল্যাটফর্মের OAuth সমর্থিত নয়।"


def _social_fb_debug_token(token, client):
    """debug_token for a Meta token (needs the saved app id/secret).
    Returns the data dict {is_valid, expires_at, scopes, ...} or None
    when it cannot be determined. expires_at 0 = never expires."""
    client_id = str(client.get("client_id") or "").strip()
    client_secret = str(client.get("client_secret") or "").strip()
    if not (client_id and client_secret and token):
        return None
    try:
        resp = requests.get(
            _social_graph_base() + "/debug_token",
            params={"input_token": token,
                    "access_token": client_id + "|" + client_secret},
            timeout=30)
        body = _social_http_ok(resp)
        data = body.get("data") if isinstance(body, dict) else None
        if resp.status_code == 200 and isinstance(data, dict):
            return data
    except Exception:
        pass
    return None


def _social_facebook_long_lived(client, short_token):
    """Exchange a short-lived Meta user token for a ~60-day one.
    FB_TOKEN_GUARD_V1: verify the exchange really produced a
    long-lived token (expires_in / debug_token) instead of silently
    keeping the short one — a silent short token is why posting
    broke again days later. Returns
    (token, expires_in, verified_long_lived, error_text)."""
    client_id = str(client.get("client_id") or "").strip()
    client_secret = str(client.get("client_secret") or "").strip()
    if not (client_id and client_secret):
        return short_token, None, False, "Client ID/Secret বসানো নেই"
    try:
        resp = requests.get(
            "https://graph.facebook.com/" + _SOCIAL_GRAPH_VERSION + "/oauth/access_token",
            params={"grant_type": "fb_exchange_token",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "fb_exchange_token": short_token}, timeout=30)
        body = _social_http_ok(resp)
        if resp.status_code == 200 and body.get("access_token"):
            token = body["access_token"]
            expires_in = body.get("expires_in")
            try:
                long_enough = int(expires_in or 0) >= 7 * 86400
            except (TypeError, ValueError):
                long_enough = False
            if not long_enough:
                dbg = _social_fb_debug_token(token, client)
                if dbg is not None:
                    exp = dbg.get("expires_at")
                    long_enough = bool(dbg.get("is_valid")) and (
                        not exp or float(exp) - time.time() >= 7 * 86400)
                    if dbg.get("is_valid") is False:
                        return token, expires_in, False, _FB_CHECKPOINT_BN
            return token, expires_in, long_enough, (
                "" if long_enough else
                "long-lived যাচাই করা যায়নি — token short-lived হতে পারে")
        return short_token, None, False, _social_fb_wrap_error(
            _social_error_text(body, f"long-lived exchange ব্যর্থ (HTTP {resp.status_code})"))
    except Exception as exc:
        return short_token, None, False, (
            "long-lived exchange-এ সংযোগ ব্যর্থ: "
            + _social_clean_log(str(exc))[:200])


# FACEBOOK_TOKEN_PASTE_V1 — Page-token paste for Facebook.
# Why: Meta's Facebook Login for Business enforces HTTPS for OAuth
# redirect URIs (verified 2026-12-02: the app "Goince Video Post",
# App ID 3633200266853338, has all three Page permissions, but the
# plain-http loopback callback
# http://127.0.0.1:8787/admin/social/callback/facebook could not be
# saved — four saves, no error, empty after reload, Meta's own
# validator calls it invalid). The OAuth Connect button is kept, but
# token paste is the working path for this local http app. Tokens come
# from Graph API Explorer with the user's own Meta app; nothing here
# invents a token or a permission. A pasted token is validated against
# the Graph API (/me, /me/permissions, /me/accounts) and a user token
# is exchanged for a long-lived one with the saved Meta client before
# its Pages are listed, so the saved Page tokens last.
# READ_INSIGHTS_GUIDE_V1: read_insights is expected (views in
# History need it) but NOT blocking — a token without it can
# still post; paste warns plainly instead of refusing.
_SOCIAL_FB_TOKEN_PERMISSIONS = ("pages_show_list", "pages_read_engagement",
                                "pages_manage_posts", "read_insights")
_SOCIAL_FB_PASTE_TTL = 30 * 60  # pending page-picker lives 30 minutes


def _social_fb_token_permissions(token, client):
    """Granted scopes of a Meta token. Tries /me/permissions first,
    then debug_token with the saved Meta app (needs client id/secret).
    Returns (granted_set_or_None, None) — None means the scopes could
    not be determined; callers then proceed, and Test/publish surface
    a bad token loudly instead of blocking a valid one."""
    try:
        resp = requests.get(_social_graph_base() + "/me/permissions",
                            params={"access_token": token}, timeout=30)
        body = _social_http_ok(resp)
        if resp.status_code == 200 and isinstance(body.get("data"), list):
            return {str(d.get("permission") or "") for d in body["data"]
                    if isinstance(d, dict) and str(d.get("status") or "") == "granted"}, None
    except Exception:
        pass
    client_id = str(client.get("client_id") or "").strip()
    client_secret = str(client.get("client_secret") or "").strip()
    if client_id and client_secret:
        try:
            resp = requests.get(_social_graph_base() + "/debug_token",
                                params={"input_token": token,
                                        "access_token": client_id + "|" + client_secret},
                                timeout=30)
            body = _social_http_ok(resp)
            data = body.get("data") if isinstance(body, dict) else None
            if resp.status_code == 200 and isinstance(data, dict):
                scopes = data.get("scopes")
                if isinstance(scopes, list):
                    return {str(s) for s in scopes}, None
                return set(), None
        except Exception:
            pass
    return None, None


def _social_fb_paste_store(token, pages, token_kind=""):
    """Stage a validated user token + its Pages for the picker.
    Server-side temp file (chmod 600), 30-minute life; only a random
    id goes in the session cookie — the token never leaves the server."""
    paste_id = _admin_secrets.token_urlsafe(16)
    path = Path(_admin_tempfile.gettempdir()) / ("goince-social-paste-" + paste_id + ".json")
    path.write_text(_admin_json.dumps(
        {"token": token, "pages": pages, "created": time.time(),
         "token_kind": token_kind},
        ensure_ascii=False), encoding="utf-8")
    _admin_os.chmod(path, 0o600)
    return paste_id


def _social_fb_paste_load(paste_id):
    if not paste_id or any(c in str(paste_id) for c in ("/", "\\", ".")):
        return None
    path = Path(_admin_tempfile.gettempdir()) / ("goince-social-paste-" + str(paste_id) + ".json")
    try:
        data = _admin_json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    try:
        age = time.time() - float(data.get("created") or 0)
    except (TypeError, ValueError):
        return None
    if age > _SOCIAL_FB_PASTE_TTL:
        return None
    return data


def _social_fb_paste_drop(paste_id):
    if not paste_id:
        return
    try:
        (Path(_admin_tempfile.gettempdir()) / ("goince-social-paste-" + str(paste_id) + ".json")).unlink()
    except OSError:
        pass


def _social_fb_paste(token):
    """Validate a pasted Meta token; save a Page token directly, or
    stage a user token's Pages for picking. Returns (kind, payload,
    message): kind "error" (nothing saved), "pick" (payload has
    paste_id + pages [{id, name}]), or "saved" (payload is the count).
    Saved accounts use the exact OAuth format (id "facebook:<id>",
    platform, label, remote_id, access_token, expires_at None, extra
    with page_name + auth_method "token"), so the post page, Test,
    Remove and the Facebook publisher work unchanged."""
    client = _social_client("facebook")
    # 1. Whose token is this?
    try:
        resp = requests.get(_social_graph_base() + "/me",
                            params={"fields": "id,name", "access_token": token}, timeout=30)
        me = _social_http_ok(resp)
    except Exception as exc:
        return "error", None, "Facebook-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:200]
    if resp.status_code != 200 or not me.get("id"):
        return "error", None, "Token সঠিক নয়: " + _social_fb_wrap_error(
            _social_error_text(me, "Facebook token যাচাই ব্যর্থ"))[:600]
    # 2. It must be able to post — refuse (naming the gap) otherwise.
    granted, _unused = _social_fb_token_permissions(token, client)
    insights_note = ""
    if granted is not None:
        missing = [p for p in _SOCIAL_FB_TOKEN_PERMISSIONS if p not in granted]
        if "read_insights" in missing:
            insights_note = (
                " (সতর্কতা: এই token-এ read_insights অনুমতি দেখা যাচ্ছে না"
                " — পোস্ট হবে, কিন্তু History-তে views সংখ্যা আসবে না।"
                " Graph API Explorer-এ read_insights-ও টিক দিয়ে নতুন"
                " token বানিয়ে বসালে views আসবে।)")
        if "pages_manage_posts" in missing:
            return ("error", None,
                    "এই token দিয়ে পোস্ট করা যাবে না — permission নেই: " + ", ".join(missing)
                    + "। Graph API Explorer-এ token বানানোর সময় এই permission-গুলো টিক দিন, তারপর আবার বসান।")
    # 3. Long-lived first (needs the saved Meta client; otherwise the
    #    token is used as-is and the UI warns it is short-lived).
    # FB_TOKEN_GUARD_V1: exchange + verify; say plainly when the
    # token stayed short-lived and why (missing client vs failed
    # exchange are different fixes).
    # FB_TOKEN_SESSION_V1: a token minted for a different Meta app
    # than the saved Client ID can never be exchanged long-lived
    # (wrong App Secret looks identical). Name it plainly.
    app_mismatch_note = ""
    dbg = _social_fb_debug_token(token, client)
    if isinstance(dbg, dict) and dbg.get("app_id"):
        saved_app = str(client.get("client_id") or "").strip()
        if saved_app and str(dbg["app_id"]) != saved_app:
            app_mismatch_note = (
                " (সতর্কতা: এই token অন্য Meta app-এর — সেভ করা Client "
                "ID-র app থেকে token বানান, নাহলে long-lived হবে না "
                "আর session বদলালেই token মরে যাবে।)")
    long_token, _expires, long_ok, long_err = \
        _social_facebook_long_lived(client, token)
    if long_ok:
        short_lived_note = " (long-lived token যাচাই হয়েছে।)"
    elif long_err == "Client ID/Secret বসানো নেই":
        short_lived_note = (
            " (Client ID/Secret উপরে বসানো নেই বলে এই token short-lived"
            " — মেয়াদ শেষ হলে আবার বসাতে হবে।)")
    else:
        short_lived_note = (
            " (সতর্কতা: token long-lived করা যায়নি — " + long_err
            + "। মেয়াদ শেষ হলে আবার বসাতে হবে।)")
    # 4. User token (has Pages) or Page token (is a Page)?
    try:
        resp = requests.get(_social_graph_base() + "/me/accounts",
                            params={"fields": "id,name,access_token", "access_token": long_token},
                            timeout=30)
        body = _social_http_ok(resp)
    except Exception as exc:
        return "error", None, "Facebook-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:200]
    if resp.status_code == 200 and isinstance(body.get("data"), list):
        pages = [p for p in body["data"]
                 if isinstance(p, dict) and p.get("id") and p.get("access_token")]
        # FB_TOKEN_SESSION_V1: verify each Page token actually works
        # before staging it. A session-invalidated (code 190) user
        # token can still list Pages while the Page tokens are dead;
        # saving those made Test fail right after a "successful"
        # paste. Dead Page tokens are dropped, never saved.
        live_pages = []
        for p in pages:
            try:
                chk = requests.get(
                    _social_graph_base() + "/" + str(p["id"]),
                    params={"fields": "id,name",
                            "access_token": str(p["access_token"])},
                    timeout=30)
                chk_body = _social_http_ok(chk)
                if chk.status_code == 200 and str(chk_body.get("id") or "") == str(p["id"]):
                    live_pages.append(p)
            except Exception:
                pass
        if pages and not live_pages:
            return ("error", None,
                    "Page token কাজ করছে না — Facebook session বাতিল করেছে "
                    "(code 190)। facebook.com-এ login শেষ করে Graph API "
                    "Explorer-এ একদম নতুন token বানিয়ে সাথে সাথে এখানে "
                    "বসান। পুরনো token বসালে এই error-ই আসবে।")
        pages = live_pages
        if not pages:
            return ("error", None,
                    "এই অ্যাকাউন্টের কোনো Facebook Page পাওয়া যায়নি — যে Facebook অ্যাকাউন্ট "
                    "Page-এর Admin, সেই অ্যাকাউন্টের token দিন।")
        # FB_TOKEN_AUTOSAVE_V1: with exactly one Page there is nothing
        # to pick — save it immediately. The pick step was the trap:
        # pasting a fresh token then pressing Test on the still-old
        # account kept showing code 190 from the dead stored token.
        if len(pages) == 1:
            p0 = pages[0]
            extra = {"page_name": str(p0.get("name") or ""),
                     "auth_method": "token",
                     "token_kind": "long_lived" if long_ok else "short_lived"}
            pic = _social_fb_page_picture(str(p0["access_token"]), str(p0["id"]))
            if pic:
                extra["picture_url"] = pic
            _social_save_accounts(_social_load(), [{
                "id": "facebook:" + str(p0["id"]), "platform": "facebook",
                "label": str(p0.get("name") or p0["id"]),
                "remote_id": str(p0["id"]),
                "access_token": str(p0["access_token"]),
                "expires_at": None, "extra": extra}])
            saved = _social_account("facebook:" + str(p0["id"]))
            test_note = ""
            if saved:
                ok, tmsg = _social_test_account(saved, _social_load())
                test_note = " Test: " + ("✅ সংযোগ ঠিক আছে।" if ok else "❌ " + tmsg)
            return ("saved", 1,
                    f"Facebook Page যুক্ত হয়েছে: {p0.get('name') or p0['id']}।"
                    f"{short_lived_note}{app_mismatch_note}{insights_note}{test_note}")
        paste_id = _social_fb_paste_store(
            long_token, pages,
            "long_lived" if long_ok else "short_lived")
        shown = [{"id": str(p["id"]), "name": str(p.get("name") or p["id"])} for p in pages]
        return ("pick", {"paste_id": paste_id, "pages": shown},
                f"{len(pages)}টি Page পাওয়া গেছে — যেগুলো যুক্ত করতে চান টিক দিন।{short_lived_note}{app_mismatch_note}{insights_note}")
    # A Page token: /me is the Page itself.
    page_id, page_name = str(me["id"]), str(me.get("name") or me["id"])
    data = _social_load()
    # SOCIAL_FIXES_V1: store the Page picture at connect time (Test
    # re-fetches it later). A failed fetch leaves it empty — the UI
    # shows the Page's initial letter instead.
    extra = {"page_name": page_name, "auth_method": "token",
             "token_kind": "long_lived" if long_ok else "short_lived"}
    pic = _social_fb_page_picture(long_token, page_id)
    if pic:
        extra["picture_url"] = pic
    count = _social_save_accounts(data, [{
        "id": "facebook:" + page_id, "platform": "facebook",
        "label": page_name, "remote_id": page_id,
        "access_token": long_token, "expires_at": None,
        "extra": extra}])
    return ("saved", count,
            f"Facebook Page যুক্ত হয়েছে: {page_name}। Test চেপে যাচাই করুন।{short_lived_note}{app_mismatch_note}{insights_note}")


# INSTAGRAM_TOKEN_PASTE_V1 — same working path as Facebook: OAuth
# Connect cannot register the local http callback with Meta, so the
# Instagram card gets a token paste field too. A pasted Meta user (or
# Page) token is validated (/me, /me/permissions), exchanged
# long-lived with the saved Meta client, then each Page's
# instagram_business_account is resolved and saved in the exact OAuth
# account format (Page token stored, remote_id = IG id), so publish,
# Test, Remove and History work unchanged. Dead Page tokens are
# verified before saving, never stored.
_SOCIAL_IG_TOKEN_PERMISSIONS = ("instagram_basic", "instagram_content_publish",
                                "pages_show_list", "pages_read_engagement")


def _social_ig_paste(token):
    """Validate a pasted Meta token and save its linked Instagram
    Business/Creator account(s). Returns (kind, count, message):
    kind "error" (nothing saved) or "saved"."""
    client = _social_meta_client("instagram")
    try:
        resp = requests.get(_social_graph_base() + "/me",
                            params={"fields": "id,name", "access_token": token}, timeout=30)
        me = _social_http_ok(resp)
    except Exception as exc:
        return "error", 0, "Instagram-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:200]
    if resp.status_code != 200 or not me.get("id"):
        return "error", 0, "Token সঠিক নয়: " + _social_fb_wrap_error(
            _social_error_text(me, "Instagram token যাচাই ব্যর্থ"))[:600]
    granted, _unused = _social_fb_token_permissions(token, client)
    if granted is not None:
        missing = [x for x in _SOCIAL_IG_TOKEN_PERMISSIONS if x not in granted]
        if "instagram_content_publish" in missing or "instagram_basic" in missing:
            return ("error", 0,
                    "এই token দিয়ে Instagram-এ পোস্ট করা যাবে না — permission নেই: "
                    + ", ".join(missing)
                    + "। Graph API Explorer-এ token বানানোর সময় এই permission-গুলো "
                      "টিক দিন, তারপর আবার বসান।")
    long_token, _expires, long_ok, long_err = _social_facebook_long_lived(client, token)
    if long_ok:
        note = " (long-lived token যাচাই হয়েছে।)"
    elif long_err == "Client ID/Secret বসানো নেই":
        note = (" (Client ID/Secret বসানো নেই বলে এই token short-lived"
                " — মেয়াদ শেষ হলে আবার বসাতে হবে।)")
    else:
        note = (" (সতর্কতা: token long-lived করা যায়নি — " + long_err
                + "। মেয়াদ শেষ হলে আবার বসাতে হবে।)")
    # Pages + their linked Instagram account in one call.
    try:
        resp = requests.get(
            _social_graph_base() + "/me/accounts",
            params={"fields": "id,name,access_token,"
                              "instagram_business_account{id,username,profile_picture_url}",
                    "access_token": long_token}, timeout=30)
        body = _social_http_ok(resp)
    except Exception as exc:
        return "error", 0, "Instagram-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:200]
    pages = []
    if resp.status_code == 200 and isinstance(body.get("data"), list):
        pages = [x for x in body["data"] if isinstance(x, dict) and x.get("id")]
    if not pages:
        # A Page token: /me is the Page itself.
        try:
            resp = requests.get(
                _social_graph_base() + "/" + str(me["id"]),
                params={"fields": "id,name,"
                                  "instagram_business_account{id,username,profile_picture_url}",
                        "access_token": long_token}, timeout=30)
            body = _social_http_ok(resp)
        except Exception as exc:
            return "error", 0, "Instagram-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:200]
        if resp.status_code == 200 and isinstance(body, dict) and body.get("id"):
            page = dict(body)
            page["access_token"] = long_token
            pages = [page]
    if not pages:
        return ("error", 0,
                "এই অ্যাকাউন্টের কোনো Facebook Page পাওয়া যায়নি — যে Facebook "
                "অ্যাকাউন্ট Page-এর Admin, সেই অ্যাকাউন্টের token দিন।")
    new_accounts = []
    dead = 0
    for page in pages:
        ig = page.get("instagram_business_account")
        if not (isinstance(ig, dict) and ig.get("id")):
            continue
        page_token = str(page.get("access_token") or "")
        if not page_token:
            continue
        # Verify the Page token really works before saving (a
        # session-invalidated user token can still list Pages).
        try:
            chk = requests.get(
                _social_graph_base() + "/" + str(ig["id"]),
                params={"fields": "id,username", "access_token": page_token},
                timeout=30)
            chk_body = _social_http_ok(chk)
            if chk.status_code != 200 or str(chk_body.get("id") or "") != str(ig["id"]):
                dead += 1
                continue
            username = str(chk_body.get("username") or ig.get("username") or ig["id"])
        except Exception:
            dead += 1
            continue
        extra = {"page_id": str(page["id"]),
                 "page_name": str(page.get("name") or ""),
                 "auth_method": "token",
                 "token_kind": "long_lived" if long_ok else "short_lived"}
        pic = str(ig.get("profile_picture_url") or "")
        if pic.startswith("https://"):
            extra["picture_url"] = pic
        new_accounts.append({
            "id": "instagram:" + str(ig["id"]), "platform": "instagram",
            "label": "@" + username, "remote_id": str(ig["id"]),
            "access_token": page_token, "expires_at": None, "extra": extra})
    if not new_accounts:
        if dead:
            return ("error", 0,
                    "Instagram token কাজ করছে না — Facebook session বাতিল করেছে "
                    "(code 190)। facebook.com-এ login শেষ করে Graph API Explorer-এ "
                    "একদম নতুন token বানিয়ে সাথে সাথে এখানে বসান।")
        return ("error", 0,
                "কোনো Page-এর সঙ্গে Instagram Business/Creator অ্যাকাউন্ট যুক্ত নেই। "
                "Page Settings → Linked accounts থেকে Instagram যুক্ত করুন, "
                "তারপর আবার token বসান।")
    count = _social_save_accounts(_social_load(), new_accounts)
    labels = ", ".join(a["label"] for a in new_accounts)
    test_note = ""
    saved = _social_account(new_accounts[0]["id"])
    if saved:
        ok, tmsg = _social_test_account(saved, _social_load())
        test_note = " Test: " + ("✅ সংযোগ ঠিক আছে।" if ok else "❌ " + tmsg)
    return ("saved", count,
            f"Instagram যুক্ত হয়েছে: {labels}।{note}{test_note}")


def _social_refresh_token(acct, data):
    """Refresh an expired token where the API supports it. Returns
    (access_token, error). Facebook/Instagram Page tokens come from a
    long-lived user token and do not expire on their own — reconnect
    instead. Telegram bot tokens never expire."""
    platform = acct.get("platform")
    refresh = str(acct.get("refresh_token") or "").strip()
    if not refresh:
        return None, "Token-এর মেয়াদ শেষ। আবার Connect করুন (Reconnect)।"
    try:
        if platform == "youtube":
            client = _social_client("youtube")
            resp = requests.post("https://oauth2.googleapis.com/token", data={
                "client_id": str(client.get("client_id") or "").strip(),
                "client_secret": str(client.get("client_secret") or "").strip(),
                "refresh_token": refresh, "grant_type": "refresh_token"}, timeout=30)
            body = _social_http_ok(resp)
            if resp.status_code != 200 or not body.get("access_token"):
                return None, _social_error_text(body, "YouTube token refresh ব্যর্থ — আবার Connect করুন।")
            _social_update_account(data, acct["id"], {
                "access_token": body["access_token"],
                "expires_at": time.time() + int(body.get("expires_in") or 3600)})
            return body["access_token"], None
        if platform == "tiktok":
            client = _social_client("tiktok")
            resp = requests.post("https://open.tiktokapis.com/v2/oauth/token/", data={
                "client_key": str(client.get("client_id") or "").strip(),
                "client_secret": str(client.get("client_secret") or "").strip(),
                "grant_type": "refresh_token", "refresh_token": refresh}, timeout=30)
            body = _social_http_ok(resp)
            d = _tiktok_token_payload(body)
            if resp.status_code != 200 or not d:
                return None, _tiktok_token_error(
                    body, "TikTok token refresh ব্যর্থ — আবার Connect করুন।")
            _social_update_account(data, acct["id"], {
                "access_token": d["access_token"],
                "refresh_token": d.get("refresh_token") or refresh,
                "expires_at": time.time() + int(d.get("expires_in") or 86400),
                "refresh_expires_at": (time.time() + int(d["refresh_expires_in"]))
                if d.get("refresh_expires_in") else acct.get("refresh_expires_at")})
            return d["access_token"], None
    except Exception as exc:
        return None, "Token refresh-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:200]
    return None, "এই প্ল্যাটফর্মে token refresh সমর্থিত নয় — আবার Connect করুন।"


def _social_update_account(data, account_id, changes):
    for acct in data.get("accounts", []):
        if isinstance(acct, dict) and str(acct.get("id") or "") == str(account_id):
            acct.update(changes)
            _social_save(data)
            return True
    return False


def _social_access_token(acct, data):
    """Usable access token for this account, refreshing if needed."""
    token = str(acct.get("access_token") or "").strip()
    if not token:
        return None, "এই অ্যাকাউন্টে token নেই — আবার Connect করুন।"
    # SOCIAL_TEST_FIX_V1: refresh proactively when expiry is near
    # (TikTok access tokens live ~24h; card showed "1 day left").
    # A refresh failure while the old token is still valid must not
    # break the call — fall back to the current token.
    try:
        expires_at = float(acct.get("expires_at") or 0)
    except (TypeError, ValueError):
        expires_at = 0
    if expires_at and expires_at <= time.time() + 3600:
        refreshed, refresh_err = _social_refresh_token(acct, data)
        if refreshed:
            return refreshed, None
        if expires_at <= time.time():
            return None, refresh_err
    return token, None


def _social_save_accounts(data, new_accounts):
    """Add accounts, replacing any with the same id. Returns count added.
    A first-time account is stamped with added_at (server local time);
    re-saving an existing account keeps its original added_at — the
    stamp is never overwritten or invented."""
    existing = {str(a.get("id")): a for a in data.get("accounts", []) if isinstance(a, dict)}
    for acct in new_accounts:
        old = existing.get(str(acct["id"]))
        if isinstance(old, dict) and old.get("added_at"):
            acct["added_at"] = old["added_at"]
        else:
            acct.setdefault("added_at", time.time())
        existing[str(acct["id"])] = acct
    data["accounts"] = list(existing.values())
    _social_save(data)
    return len(new_accounts)


def _social_graph_base():
    return "https://graph.facebook.com/" + _SOCIAL_GRAPH_VERSION


def _social_fb_page_picture(token, page_id):
    """Profile picture URL of a Facebook Page (display only). Returns ""
    on any failure — the UI then shows the Page's initial letter
    instead, never a blank box. The URL is a Meta CDN link: it is
    stored only as a display URL and re-fetched on Test (and at
    connect time), never treated as permanent."""
    try:
        resp = requests.get(_social_graph_base() + "/" + str(page_id),
                            params={"fields": "picture", "access_token": token},
                            timeout=30)
        body = _social_http_ok(resp)
        pic = body.get("picture") if isinstance(body.get("picture"), dict) else {}
        data = pic.get("data") if isinstance(pic.get("data"), dict) else {}
        url = str(data.get("url") or "").strip()
        if resp.status_code == 200 and url.startswith("https://"):
            return url
    except Exception:
        pass
    return ""


def _social_store_picture(data, acct, url):
    """Store a fetched profile-picture URL on the account (display
    only). Empty/invalid URLs change nothing — the UI shows the
    account's initial letter instead. Never breaks connect/Test."""
    url = str(url or "").strip()
    if not url or not (url.startswith("https://")
                       or url.startswith("/admin/social/avatar/")):
        return
    try:
        extra = dict(acct.get("extra") or {})
        if extra.get("picture_url") != url:
            extra["picture_url"] = url
            _social_update_account(data, acct["id"], {"extra": extra})
    except Exception:
        pass


def _social_telegram_has_photo(bot_token, chat_id):
    """True when the Telegram channel/group has a profile photo.
    The photo itself is served through the admin avatar route — the
    bot token must never appear in a stored/displayed URL."""
    try:
        resp = requests.get(
            "https://api.telegram.org/bot" + str(bot_token) + "/getChat",
            params={"chat_id": chat_id}, timeout=30)
        body = _social_http_ok(resp)
        result = body.get("result") if isinstance(body, dict) else None
        photo = result.get("photo") if isinstance(result, dict) else None
        return bool(resp.status_code == 200 and isinstance(photo, dict)
                    and photo.get("big_file_id"))
    except Exception:
        return False


def _social_youtube_picture(snippet):
    thumbs = (snippet or {}).get("thumbnails") or {}
    for size in ("medium", "default", "high"):
        url = str((thumbs.get(size) or {}).get("url") or "").strip()
        if url.startswith("https://"):
            return url
    return ""


# -- Video inventory -----------------------------------------------------

def _social_video_info(path):
    """Width/height/duration via ffprobe; duration falls back to the
    app's ffprobe helper. duration_known=False means the length could
    not be measured (warnings are then skipped, not invented)."""
    info = {"duration": None, "width": None, "height": None, "duration_known": False}
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-show_entries", "format=duration",
             "-of", "json", str(path)], capture_output=True, text=True, timeout=20)
        if result.returncode == 0:
            parsed = json.loads(result.stdout or "{}")
            streams = parsed.get("streams") or []
            if streams:
                info["width"] = streams[0].get("width")
                info["height"] = streams[0].get("height")
            duration = (parsed.get("format") or {}).get("duration")
            if duration:
                info["duration"] = float(duration)
                info["duration_known"] = True
    except Exception:
        pass
    if not info["duration_known"]:
        try:
            info["duration"] = _probe_seconds(path)
        except Exception:
            info["duration"] = None
    return info


def _social_caption_for_job(job):
    """Caption from the user's own words only: product title + CTA scene
    text. Never invents a discount, offer or urgency claim."""
    if not isinstance(job, dict):
        return ""
    product = job.get("product") or {}
    title = str(product.get("title") or "").strip()
    cta = ""
    scenes = job.get("scenes") or []
    if isinstance(scenes, list):
        for item in reversed(scenes):
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                label, value = str(item[0] or ""), str(item[1] or "")
            elif isinstance(item, dict):
                label = str(item.get("label") or item.get("scene") or "")
                value = str(item.get("text") or item.get("caption") or "")
            else:
                continue
            if label.strip().upper() == "CTA" and value.strip():
                cta = value.strip()
                break
        if not cta:
            for item in reversed(scenes):
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    value = str(item[1] or "").strip()
                elif isinstance(item, dict):
                    value = str(item.get("text") or item.get("caption") or "").strip()
                else:
                    continue
                if value:
                    cta = value
                    break
    parts = [p for p in (title, cta) if p]
    return "\n\n".join(parts)


def _social_finished_videos():
    """Finished videos: OUT/product_ad_*.mp4 + done jobs, newest first."""
    by_name = {}
    with _AD_VIDEO_JOBS_LOCK:
        jobs = list(_AD_VIDEO_JOBS.items())
    for job_id, job in jobs:
        if not isinstance(job, dict) or str(job.get("status") or "") != "done":
            continue
        video = job.get("video")
        name = Path(str(video or "")).name if video else ""
        if name.startswith("product_ad_") and name.endswith(".mp4"):
            # SOCIAL_FIXES_V1: the job's own product photo (for the
            # YouTube thumbnail choice): selected image first, then the
            # primary image, then the first gallery image. Remote URL
            # (the shop's own image) — "" when the job has none.
            product = job.get("product") or {}
            photo = ""
            if isinstance(product, dict):
                photo = str(product.get("selected_image_url") or product.get("image") or "")
                if not photo:
                    images = product.get("images")
                    if isinstance(images, list):
                        for raw in images:
                            if str(raw or "").strip():
                                photo = str(raw).strip()
                                break
            product_url = ""
            if isinstance(product, dict):
                product_url = str(product.get("url") or product.get("source_url") or
                                  product.get("link") or "")
            by_name[name] = {"name": name, "job_id": str(job_id),
                             "title": str((job.get("product") or {}).get("title") or ""),
                             "caption": _social_caption_for_job(job),
                             "product_image_url": photo,
                             "product_url": product_url}
    try:
        files = sorted((p for p in OUT.iterdir() if p.is_file() and p.name.startswith("product_ad_")
                        and p.suffix.lower() == ".mp4"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        files = []
    rows = []
    for path in files[:30]:
        row = by_name.get(path.name, {"name": path.name, "job_id": "", "title": "", "caption": "",
                                      "product_image_url": "", "product_url": ""})
        try:
            size = path.stat().st_size
            updated = time.strftime("%Y-%m-%d %H:%M", time.localtime(path.stat().st_mtime))
        except OSError:
            size, updated = 0, ""
        rows.append({**row, "size_mb": round(size / 1048576, 2), "size_bytes": size, "updated": updated})
    return rows


def _social_fit_warnings(info, size_bytes):
    """Plain-language fit warnings per platform (never blocks posting)."""
    warnings = []
    width, height, duration = info.get("width"), info.get("height"), info.get("duration")
    vertical = bool(width and height and width / height < 0.7)
    if width and height and not vertical:
        warnings.append("ভিডিওটি খাড়া (9:16) নয় — Instagram Reels, TikTok ও YouTube Shorts-এ খাড়া ভিডিও ভালো দেখায়। Reels সাইজে নতুন করে রেন্ডার করলে ভালো হবে।")
    if info.get("duration_known") and duration is not None:
        if duration < 3:
            warnings.append("ভিডিও ৩ সেকেন্ডের কম — Instagram Reels-এ কমপক্ষে ৩ সেকেন্ড লাগে।")
        if duration > 60 and vertical:
            warnings.append("ভিডিও ৬০ সেকেন্ডের বেশি — YouTube Shorts হবে না, সাধারণ YouTube ভিডিও হিসেবে যাবে।")
        if duration > 900:
            warnings.append("ভিডিও ১৫ মিনিটের বেশি — Instagram Reels-এ যাবে না।")
    if size_bytes and size_bytes > 300 * 1024 * 1024:
        warnings.append("ফাইল ৩০০ MB-এর বেশি — Instagram Reels-এ ৩০০ MB সীমা আছে।")
    if size_bytes and size_bytes > 1024 * 1024 * 1024:
        warnings.append("ফাইল ১ GB-এর বেশি — Facebook-এ এই পেজ থেকে সরাসরি আপলোড হবে না (resumable upload এখনো নেই)।")
    return warnings


# SOCIAL_POST_FIELDS_V1 — per-platform Title/Description/Thumbnail/Tags
# on the post page. Limits verified against the providers' own docs
# (checked 2026-12-02):
# - YouTube (Data API v3 videos.insert): title ≤100 chars, description
#   ≤5000 bytes, tags ≤500 chars total (each tag ≤30 chars), no "<" or
#   ">" in title/description. Custom thumbnail via thumbnails.set; needs
#   a phone-verified channel (the API's own file limit is 50 MB, but
#   this app's form cap is 2 MB, so the upload here is capped at 2 MB).
# - TikTok (Content Posting API): post_info.title ≤2200 UTF-16 units,
#   hashtags/mentions inline; the cover is a video frame — no custom
#   thumbnail image via the API.
# - Instagram (Graph API): caption ≤2200 chars; the cover is a video
#   frame — no custom thumbnail via the API.
# - Facebook (graph-video /{page-id}/videos): description only; the
#   endpoint takes no separate title/tags (the title is derived from
#   the description's first line, as before). Custom thumbnail via the
#   `thumb` file part on the upload; if Meta rejects it, the thumbnail
#   is set right after via POST /{video-id}/thumbnails (source part,
#   is_preferred=true). A thumbnail failure never blocks the post.
# - Telegram (Bot API sendVideo): caption ≤1024 chars.
# Where a platform does not accept a field, the UI does not offer it —
# it says so in one honest line instead.
_SOCIAL_FIELD_LIMITS = {
    "youtube": {"title": 100, "description_bytes": 5000, "tags_total": 500, "tag_max": 30},
    "tiktok": {"title_utf16": 2200},
    "instagram": {"caption": 2200},
    "facebook": {"description": 5000},
    "telegram": {"caption": 1024},
}


def _social_utf16_len(text):
    """Length in UTF-16 code units (how TikTok counts; emoji count as 2)."""
    return len(str(text or "").encode("utf-16-le")) // 2


def _social_prefill_fields(caption, product_title):
    """Per-platform field defaults from the user's own words only:
    product title + CTA scene text (the shared caption). Nothing invented."""
    title = (product_title or "").strip()
    if not title and (caption or "").strip():
        title = (caption or "").strip().splitlines()[0].strip()
    return {
        "yt_title": title[:100],
        "yt_description": caption or "",
        "yt_tags": "",
        "tt_title": caption or "",
        "tt_mode": "draft",
        "ig_caption": caption or "",
        "fb_description": caption or "",
        "tg_caption": caption or "",
    }


def _social_parse_tags(raw):
    """Comma-separated tags -> list, de-duplicated, order kept."""
    out = []
    for tag in str(raw or "").split(","):
        tag = tag.strip()
        if tag and tag not in out:
            out.append(tag)
    return out


def _social_fields_from_form(form, caption, product_title):
    """Read per-platform fields; a missing field falls back to the
    prefill (shared caption). Returns (fields, error_or_None) — fields
    is always the parsed dict, so a failed submit keeps the typed values."""
    prefill = _social_prefill_fields(caption, product_title)
    fields = {}
    form = form if isinstance(form, dict) else {}
    for key, default in prefill.items():
        value = form.get(key)
        if value is None:
            fields[key] = default
        elif isinstance(value, str):
            fields[key] = value
        elif isinstance(value, (int, float)):
            fields[key] = str(value)
        else:
            # SCHEDULE_FIXES_V1: an old stored post with an odd field
            # value falls back to the caption default, never crashes.
            fields[key] = default
    # TIKTOK_DRAFT_V1: draft (inbox) is the default — unaudited
    # Direct Post is private-only. Missing/old value -> draft.
    fields["tt_mode"] = "direct" if str(fields.get("tt_mode") or "").strip() == "direct" else "draft"
    limits = _SOCIAL_FIELD_LIMITS
    yt_title = fields["yt_title"]
    if len(yt_title) > limits["youtube"]["title"]:
        return fields, f"YouTube Title ১০০ অক্ষরের বেশি হতে পারবে না (এখন {len(yt_title)} অক্ষর)।"
    if "<" in yt_title or ">" in yt_title:
        return fields, "YouTube Title-এ < বা > চিহ্ন দেওয়া যাবে না (YouTube নেয় না)।"
    yt_desc = fields["yt_description"]
    if len(yt_desc.encode("utf-8")) > limits["youtube"]["description_bytes"]:
        return fields, "YouTube Description ৫০০০ বাইটের বেশি হতে পারবে না।"
    if "<" in yt_desc or ">" in yt_desc:
        return fields, "YouTube Description-এ < বা > চিহ্ন দেওয়া যাবে না (YouTube নেয় না)।"
    tags = _social_parse_tags(fields["yt_tags"])
    if len(",".join(tags)) > limits["youtube"]["tags_total"]:
        return fields, "YouTube Tags মোট ৫০০ অক্ষরের বেশি হতে পারবে না (কমা সহ)।"
    for tag in tags:
        if len(tag) > limits["youtube"]["tag_max"]:
            return fields, f"একটি YouTube Tag ৩০ অক্ষরের বেশি হতে পারবে না: “{tag[:40]}”।"
        if "<" in tag or ">" in tag:
            return fields, "YouTube Tag-এ < বা > চিহ্ন দেওয়া যাবে না।"
    if _social_utf16_len(fields["tt_title"]) > limits["tiktok"]["title_utf16"]:
        return fields, "TikTok Title ২২০০ অক্ষরের বেশি হতে পারবে না।"
    if len(fields["ig_caption"]) > limits["instagram"]["caption"]:
        return fields, "Instagram Caption ২২০০ অক্ষরের বেশি হতে পারবে না।"
    if len(fields["fb_description"]) > limits["facebook"]["description"]:
        return fields, "Facebook Description ৫০০০ অক্ষরের বেশি হতে পারবে না।"
    if len(fields["tg_caption"]) > limits["telegram"]["caption"]:
        return fields, "Telegram Caption ১০২৪ অক্ষরের বেশি হতে পারবে না।"
    return fields, None


def _social_frame_path(video_path):
    """First frame of the video as a JPEG, cached in the system temp dir.
    Returns a Path, or None when ffmpeg is missing/fails."""
    try:
        stat = video_path.stat()
    except OSError:
        return None
    cache_dir = Path(_admin_tempfile.gettempdir()) / "goince-social-thumbs"
    key = f"{video_path.name}-{int(stat.st_mtime)}-{stat.st_size}.jpg"
    out = cache_dir / key
    if out.is_file() and out.stat().st_size > 0:
        return out
    if not shutil.which("ffmpeg"):
        return None
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", "0", "-i", str(video_path),
             "-frames:v", "1", "-q:v", "4", str(out)],
            capture_output=True, text=True, timeout=60)
        if result.returncode == 0 and out.is_file() and out.stat().st_size > 0:
            return out
    except Exception:
        return None
    return None


def _social_frame_at(video_path, ms):
    """Frame at a timestamp (milliseconds) as a JPEG, cached in the
    system temp dir. SOCIAL_FRAMEPICK_V1: the frame-picker's exact
    frame for YouTube thumbnails.set. Returns a Path, or None when
    ffmpeg is missing/fails or the timestamp is out of range."""
    try:
        ms = int(ms)
    except (TypeError, ValueError):
        return None
    if ms < 0:
        return None
    try:
        stat = video_path.stat()
    except OSError:
        return None
    cache_dir = Path(_admin_tempfile.gettempdir()) / "goince-social-thumbs"
    key = f"{video_path.name}-{int(stat.st_mtime)}-{stat.st_size}-{ms}ms.jpg"
    out = cache_dir / key
    if out.is_file() and out.stat().st_size > 0:
        return out
    if not shutil.which("ffmpeg"):
        return None
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", f"{ms / 1000:.3f}",
             "-i", str(video_path), "-frames:v", "1", "-q:v", "4", str(out)],
            capture_output=True, text=True, timeout=60)
        if result.returncode == 0 and out.is_file() and out.stat().st_size > 0:
            return out
    except Exception:
        return None
    return None


_THUMB_EXTS = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}
_THUMB_MAX_BYTES = 2 * 1024 * 1024  # app form cap (MAX_CONTENT_LENGTH)


def _social_save_thumbnail(upload):
    """Validate an uploaded thumbnail image. Returns (temp_path, error).
    The caller must delete the temp file afterwards. No file -> (None, None).
    YouTube's own limit is 50 MB, but this app's form cannot carry more
    than 2 MB, so the upload here is capped at 2 MB."""
    if not upload or not upload.filename:
        return None, None
    name = str(upload.filename or "")
    ext = Path(name).suffix.lower()
    if ext not in _THUMB_EXTS:
        return None, "Thumbnail শুধু JPG বা PNG ছবি হতে হবে।"
    raw = upload.read(_THUMB_MAX_BYTES + 1)
    if len(raw) > _THUMB_MAX_BYTES:
        return None, "Thumbnail ২ MB-এর বেশি হতে পারবে না (ছোট JPG/PNG দিন)।"
    import io
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.verify()
            if img.format not in ("JPEG", "PNG"):
                return None, "Thumbnail শুধু JPG বা PNG ছবি হতে হবে।"
    except Exception:
        return None, "Thumbnail ফাইলটি সঠিক ছবি নয়।"
    try:
        handle = _admin_tempfile.NamedTemporaryFile(prefix="goince-thumb-", suffix=ext, delete=False)
        handle.write(raw)
        handle.close()
        return Path(handle.name), None
    except OSError:
        return None, "Thumbnail সংরক্ষণ করা যায়নি।"


def _social_download_product_photo(url):
    """Download the job's product photo for a YouTube thumbnail.
    Returns (temp_path, error). Same image rules as an upload:
    JPEG/PNG, ≤2 MB. The caller must delete the temp file afterwards.
    A download failure is NOT fatal — the caller falls back to the
    video's first frame and says so in a note, never blocking the post."""
    if not url or not re.match(r"^https?://", str(url or "").strip(), re.I):
        return None, "প্রোডাক্টের ছবির লিংক পাওয়া যায়নি।"
    import io
    try:
        resp = requests.get(str(url).strip(), timeout=30, stream=True,
                            headers={"User-Agent": "GoinceVideo/1.0"})
        if resp.status_code != 200:
            return None, f"ছবি ডাউনলোড ব্যর্থ (HTTP {resp.status_code})।"
        chunks, total = [], 0
        for chunk in resp.iter_content(64 * 1024):
            if not chunk:
                continue
            total += len(chunk)
            if total > _THUMB_MAX_BYTES:
                return None, "প্রোডাক্টের ছবি ২ MB-এর বেশি।"
            chunks.append(chunk)
        raw = b"".join(chunks)
        if not raw:
            return None, "প্রোডাক্টের ছবি খালি।"
        with Image.open(io.BytesIO(raw)) as img:
            img.verify()
            fmt = img.format
            if fmt not in ("JPEG", "PNG"):
                return None, "প্রোডাক্টের ছবি JPG/PNG নয়।"
    except Exception as exc:
        return None, "প্রোডাক্টের ছবি আনা যায়নি: " + _social_clean_log(str(exc))[:200]
    try:
        ext = ".png" if fmt == "PNG" else ".jpg"
        handle = _admin_tempfile.NamedTemporaryFile(prefix="goince-thumb-photo-", suffix=ext, delete=False)
        handle.write(raw)
        handle.close()
        return Path(handle.name), None
    except OSError:
        return None, "Thumbnail সংরক্ষণ করা যায়নি।"


def _social_youtube_thumbnail(token, video_id, thumb_path):
    """Upload a custom thumbnail via thumbnails.set. Returns (ok, error).
    Needs a phone-verified channel; any failure is reported, never silent."""
    mime = _THUMB_EXTS.get(Path(thumb_path).suffix.lower(), "image/jpeg")
    try:
        raw = Path(thumb_path).read_bytes()
        resp = requests.post(
            "https://www.googleapis.com/upload/youtube/v3/thumbnails/set"
            "?uploadType=media&videoId=" + str(video_id),
            headers={"Authorization": "Bearer " + token, "Content-Type": mime},
            data=raw, timeout=120)
        body = _social_http_ok(resp)
        if resp.status_code not in (200, 201):
            return False, _social_error_text(body, f"Thumbnail বসানো ব্যর্থ (HTTP {resp.status_code})")
        return True, None
    except Exception as exc:
        return False, "Thumbnail বসাতে সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:200]


# SCHEDULE_FIXES_V1: TikTok creator-info is READ, not ignored. An
# unaudited app only gets SELF_ONLY (private) in privacy_level_options;
# sending a public level anyway fails or stays private silently. We
# send an allowed level and warn in Bangla when public is not allowed.
_TIKTOK_PRIVACY_PREFERENCE = ("PUBLIC_TO_EVERYONE", "PUBLIC",
                              "FOLLOWER_OF_CREATOR",
                              "MUTUAL_FOLLOW_FRIENDS", "SELF_ONLY")
_TIKTOK_PRIVACY_BN = {
    "PUBLIC_TO_EVERYONE": "সবার জন্য public",
    "PUBLIC": "সবার জন্য public",
    "FOLLOWER_OF_CREATOR": "শুধু follower-রা দেখতে পারবেন",
    "MUTUAL_FOLLOW_FRIENDS": "শুধু mutual friend-রা দেখতে পারবেন",
    "SELF_ONLY": "শুধু নিজে দেখতে পারবেন (private)",
}


def _tiktok_creator_info(token):
    """Creator info for this TikTok account. Returns (data, error)."""
    try:
        resp = requests.post(
            "https://open.tiktokapis.com/v2/post/publish/creator_info/query/",
            headers={"Authorization": "Bearer " + str(token or ""),
                     "Content-Type": "application/json; charset=UTF-8"},
            json={}, timeout=30)
        body = _social_http_ok(resp)
        data = body.get("data") if isinstance(body.get("data"), dict) else None
        if resp.status_code != 200 or data is None:
            return None, _social_error_text(
                body, f"TikTok creator info পাওয়া যায়নি (HTTP {resp.status_code})")
        return data, None
    except Exception as exc:
        return None, "TikTok creator info আনা যায়নি: " + _social_clean_log(str(exc))[:200]


def _tiktok_privacy_choice(options):
    """(privacy_level, warning_or_None) from creator-info options."""
    clean = [str(o).strip() for o in options or [] if str(o or "").strip()] \
        if isinstance(options, list) else []
    if not clean:
        return "PUBLIC_TO_EVERYONE", (
            "⚠️ TikTok-এ public পোস্টের অনুমতি যাচাই করা যায়নি — পোস্টের পর "
            "TikTok অ্যাপে দেখে নিন পোস্টটি public হয়েছে কিনা।")
    level = next((o for o in _TIKTOK_PRIVACY_PREFERENCE if o in clean),
                 clean[0])
    if level in ("PUBLIC_TO_EVERYONE", "PUBLIC"):
        return level, None
    return level, (
        "⚠️ TikTok অ্যাকাউন্টটি এখনো অডিট/অনুমোদিত নয় বলে public পোস্টের "
        "অপশন (PUBLIC) নেই — পোস্টটি TikTok-এ প্রাইভেট/সীমিত থাকতে পারে ("
        + _TIKTOK_PRIVACY_BN.get(level, level)
        + ")। TikTok অ্যাপে গিয়ে যাচাই করুন; অডিট হলে public পোস্ট হবে।")


def _tiktok_schedule_warning(account_ids, tt_mode="draft"):
    """Bangla warning when a chosen TikTok account cannot post public
    yet — shown at schedule time (and the publish note repeats it).
    Read-only creator-info check; never blocks scheduling."""
    if tt_mode != "direct":
        # only note when a TikTok account is actually chosen
        if not any(str((_social_account(a) or {}).get("platform") or "") == "tiktok" for a in account_ids or []):
            return ""
        return ("TikTok-এ draft যাবে — ফোনে TikTok inbox খুলে পোস্ট "
                "করলেই public হবে (২৪ ঘণ্টায় সর্বোচ্চ ৫টা অপেক্ষমাণ draft)।")
    warnings = []
    data = None
    for aid in account_ids or []:
        acct = _social_account(aid)
        if not acct or str(acct.get("platform") or "") != "tiktok":
            continue
        if data is None:
            data = _social_load()
        token, err = _social_access_token(acct, data)
        if err:
            warnings.append("⚠️ TikTok অ্যাকাউন্টের public অনুমতি যাচাই করা "
                            "যায়নি (" + str(err) + ")")
            continue
        info, info_err = _tiktok_creator_info(token)
        if info_err:
            warnings.append("⚠️ TikTok-এ public পোস্টের অনুমতি যাচাই করা "
                            "যায়নি — পোস্টের পর TikTok অ্যাপে দেখে নিন।")
            continue
        _level, warning = _tiktok_privacy_choice(
            info.get("privacy_level_options"))
        if warning and warning not in warnings:
            warnings.append(warning)
    return " ".join(warnings)


# -- Publishers: each returns (ok, post_url_or_None, error_or_None) -------

# FB_PUBLISH_VERIFY_V1 (2026-12-19, donal: "ঠিক করে দাও — publish
# যাচাইসহ"): an accepted Facebook upload is NOT a published post.
# Meta may keep processing, error out, or leave the video
# unpublished — the app used to say "পোস্ট হয়েছে" on upload accept
# alone, so a stuck video looked successful for hours while never
# appearing on the Page. Now: explicit published=true on upload,
# then poll status/permalink_url/published (bounded, ~3 minutes
# like Instagram/TikTok); only ready+published is success, an error
# status is an honest failure, and still-processing / unpublished /
# unverifiable is processing-unknown (blind retry blocked, rescue
# via history "অবস্থা যাচাই করুন" — never a re-upload).
_FB_VERIFY_ATTEMPTS = 36
_FB_VERIFY_DELAY_SECONDS = 5


def _fb_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value or "").strip().lower()
    if text in ("true", "1", "yes"):
        return True
    if text in ("false", "0", "no"):
        return False
    return None


def _fb_permalink(video_id, raw):
    """(url, is_real_permalink). Meta's permalink_url may be a path."""
    text = str(raw or "").strip()
    if text.startswith("http://") or text.startswith("https://"):
        return text, True
    if text.startswith("/"):
        return "https://www.facebook.com" + text, True
    return "https://www.facebook.com/" + str(video_id), False


def _social_facebook_video_status(token, video_id):
    """One status read. Returns (kind, info, error) where kind is
    ready / unpublished / processing / error / unknown. info carries
    url (real permalink when Meta gave one), permalink_real and the
    raw video_status. Never raises."""
    info = {"url": None, "permalink_real": False, "video_status": "",
            "published": None}
    try:
        resp = requests.get(
            _social_graph_base() + "/" + str(video_id),
            params={"fields": "status,permalink_url,published",
                    "access_token": token}, timeout=30)
        body = _social_http_ok(resp)
        if resp.status_code != 200 or not isinstance(body, dict) \
                or isinstance(body.get("error"), dict):
            return "unknown", info, _social_error_text(
                body, f"Facebook অবস্থা যাচাই ব্যর্থ (HTTP {resp.status_code})")
        status = body.get("status")
        if isinstance(status, dict):
            video_status = str(status.get("video_status")
                               or status.get("status") or "").strip().lower()
            status_error = str(status.get("error") or
                               status.get("message") or "").strip()
        else:
            video_status = str(status or "").strip().lower()
            status_error = ""
        published = _fb_bool(body.get("published"))
        url, real = _fb_permalink(video_id, body.get("permalink_url"))
        info.update({"url": url, "permalink_real": real,
                     "video_status": video_status, "published": published})
        if video_status in ("error", "failed", "failure"):
            return "error", info, (status_error or
                                   "Facebook ভিডিও প্রসেস করতে পারেনি।")
        if video_status == "ready":
            if published is True:
                return "ready", info, None
            if published is False:
                return "unpublished", info, None
            return "unknown", info, ("Facebook ভিডিও ready বলেছে, কিন্তু "
                                     "published কিনা জানায়নি।")
        # processing / uploading / transcoding / anything else: not
        # proven published yet.
        return "processing", info, None
    except Exception as exc:
        return "unknown", info, ("Facebook-এ সংযোগ ব্যর্থ: "
                                 + _social_clean_log(str(exc))[:240])


def _social_facebook_publish_existing(token, video_id):
    """Publish an already-uploaded video in place (no re-upload, no
    duplicate). Returns (ok, error)."""
    try:
        resp = requests.post(
            _social_graph_base() + "/" + str(video_id),
            data={"published": "true", "access_token": token}, timeout=60)
        body = _social_http_ok(resp)
        if resp.status_code != 200 or isinstance(body.get("error"), dict):
            return False, _social_error_text(
                body, f"Facebook publish ব্যর্থ (HTTP {resp.status_code})")
        return True, None
    except Exception as exc:
        return False, ("Facebook-এ সংযোগ ব্যর্থ: "
                       + _social_clean_log(str(exc))[:240])


def _social_facebook_verify_published(token, video_id, attempts=None,
                                      delay=None, allow_publish=True):
    """Poll until the video is proven ready+published, proven error,
    or the bounded wait runs out. A ready-but-unpublished video gets
    one in-place publish attempt, then polling continues.
    Returns (state, url, error, note): state is sent / failed /
    processing_unknown. url is Meta's real permalink when available,
    otherwise the constructed ID link with an honest note."""
    attempts = _FB_VERIFY_ATTEMPTS if attempts is None else max(1, int(attempts))
    delay = _FB_VERIFY_DELAY_SECONDS if delay is None else delay
    fallback_url, _real = _fb_permalink(video_id, "")
    last_kind, last_error, publish_error = "processing", None, None
    publish_tried = False
    url = fallback_url
    permalink_real = False
    for attempt in range(attempts):
        if attempt:
            time.sleep(delay)
        kind, info, err = _social_facebook_video_status(token, video_id)
        last_kind = kind
        if info.get("url"):
            url = info["url"]
            permalink_real = bool(info.get("permalink_real"))
        if kind == "ready":
            note = None
            if not permalink_real:
                note = ("লিংকটি Facebook-এর permalink নয় — ভিডিও ID দিয়ে "
                        "বানানো লিংক।")
            return "sent", url, None, note
        if kind == "error":
            return "failed", url, (
                "Facebook ভিডিওটি প্রকাশ করতে পারেনি: "
                + str(err or "processing error")), None
        if err:
            last_error = err
        if kind == "unpublished" and allow_publish and not publish_tried:
            publish_tried = True
            ok, perr = _social_facebook_publish_existing(token, video_id)
            if not ok:
                publish_error = perr
            # Whether the publish call was accepted or not, only a
            # later ready+published status read proves success.
            continue
    if last_kind == "unpublished":
        detail = "ভিডিওটি Facebook-এ unpublished অবস্থায় আছে"
        if publish_error:
            detail += " এবং publish করার চেষ্টা ব্যর্থ হয়েছে (" + str(publish_error) + ")"
    elif last_kind == "unknown":
        detail = "Facebook থেকে ভিডিওর অবস্থা যাচাই করা যায়নি"
        if last_error:
            detail += " (" + str(last_error) + ")"
    else:
        detail = "Facebook এখনো ভিডিও প্রসেস করছে"
    error = (detail + " (ভিডিও ID " + str(video_id) + ") — পোস্টটি Page-এ "
             "গেছে কিনা নিশ্চিত নয়। আগে Facebook Page-এ গিয়ে দেখুন; না দেখে "
             "আবার পাঠাবেন না, দুইবার পোস্ট হয়ে যেতে পারে। হিস্ট্রি থেকে "
             "“অবস্থা যাচাই করুন” চাপলে একই ভিডিও যাচাই/publish হবে, আবার "
             "আপলোড হবে না।")
    note = None
    if not permalink_real:
        note = "লিংকটি ভিডিও ID দিয়ে বানানো — Facebook-এর permalink যাচাই হয়নি।"
    return "processing_unknown", url, error, note


def _social_facebook_thumbnail_note(token, video_id, sent_ok=True,
                                    sent_error=None):
    """Honest thumbnail wording: "বসানো হয়েছে" only when Meta's
    thumbnails list shows a preferred thumbnail; otherwise the
    thumbnail was merely sent. Never raises."""
    if not sent_ok:
        return "Thumbnail বসানো যায়নি: " + str(sent_error or "")
    try:
        resp = requests.get(
            _social_graph_base() + "/" + str(video_id) + "/thumbnails",
            params={"fields": "is_preferred", "access_token": token},
            timeout=30)
        body = _social_http_ok(resp)
        rows = body.get("data") if isinstance(body, dict) else None
        if resp.status_code == 200 and isinstance(rows, list) and any(
                isinstance(r, dict) and _fb_bool(r.get("is_preferred"))
                for r in rows):
            return "থাম্বনেইল বসানো হয়েছে (Facebook-এ যাচাই করা)।"
    except Exception:
        pass
    return "থাম্বনেইল পাঠানো হয়েছে।"


def _social_facebook_video_upload(page_id, token, title, description, video_path, thumb_path=None):
    """One multipart upload to graph-video. Returns (ok, video_id, error).
    SOCIAL_FB_THUMB_V1: a custom thumbnail rides along as the `thumb`
    file part (Meta's documented field on POST /{page-id}/videos).
    A missing thumbnail file is treated as no thumbnail, never an
    error — the video still uploads with its default frame."""
    video_handle = None
    thumb_handle = None
    try:
        video_handle = open(video_path, "rb")
        files = {"source": (video_path.name, video_handle, "video/mp4")}
        if thumb_path is not None:
            thumb_handle = open(thumb_path, "rb")
            files["thumb"] = (Path(thumb_path).name, thumb_handle,
                              _THUMB_EXTS.get(Path(thumb_path).suffix.lower(), "image/jpeg"))
        resp = requests.post(
            "https://graph-video.facebook.com/" + _SOCIAL_GRAPH_VERSION + "/" + str(page_id) + "/videos",
            # FB_PUBLISH_VERIFY_V1: say publish explicitly — never rely
            # on Meta's default (the stuck-post fault).
            data={"access_token": token, "title": title,
                  "description": description, "published": "true"},
            files=files, timeout=600)
        body = _social_http_ok(resp)
        if resp.status_code != 200 or not body.get("id"):
            return False, None, _social_error_text(body, f"Facebook upload ব্যর্থ (HTTP {resp.status_code})")
        return True, str(body["id"]), None
    except Exception as exc:
        return False, None, "Facebook-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:300]
    finally:
        for handle in (video_handle, thumb_handle):
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass


def _social_facebook_thumbnail(token, video_id, thumb_path):
    """Set a custom thumbnail on a live Facebook video via
    POST /{video-id}/thumbnails (image as the `source` part,
    is_preferred=true so Facebook shows it). Returns (ok, error).
    SOCIAL_FB_THUMB_V1: fallback when the `thumb` part on the upload
    itself is rejected by Meta."""
    try:
        thumb_path = Path(thumb_path)
        if not thumb_path.is_file():
            return False, "Thumbnail ফাইল পাওয়া যায়নি।"
        mime = _THUMB_EXTS.get(thumb_path.suffix.lower(), "image/jpeg")
        with open(thumb_path, "rb") as handle:
            resp = requests.post(
                _social_graph_base() + "/" + str(video_id) + "/thumbnails",
                data={"access_token": token, "is_preferred": "true"},
                files={"source": (thumb_path.name, handle, mime)}, timeout=120)
        body = _social_http_ok(resp)
        if resp.status_code != 200 or isinstance(body.get("error"), dict):
            return False, _social_error_text(body, f"Facebook thumbnail বসানো ব্যর্থ (HTTP {resp.status_code})")
        return True, None
    except Exception as exc:
        return False, "Facebook-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:300]


def _social_stamp_test(acct, ok):
    """Stamp last_test_at/ok on the stored account (health warning).
    Best-effort: a storage hiccup never changes the outcome."""
    account_id = str((acct or {}).get("id") or "")
    if not account_id:
        return
    try:
        fresh = _social_load()
        _social_update_account(fresh, account_id, {
            "last_test_at": time.time(), "last_test_ok": bool(ok)})
    except Exception:
        pass


def _social_meta_preflight(acct, token):
    """FB_TOKEN_GUARD_V1: verify the Meta token BEFORE uploading a
    video, so a checkpoint/dead token fails in one second with Bangla
    steps instead of after a long upload with raw English. Returns an
    error string to stop the post, or None to proceed. A network
    failure does not block — the upload itself will surface it."""
    platform = str((acct or {}).get("platform") or "")
    fields = "id,name" if platform == "facebook" else "id,username"
    try:
        resp = requests.get(
            _social_graph_base() + "/" + str(acct.get("remote_id") or ""),
            params={"fields": fields, "access_token": token}, timeout=30)
        body = _social_http_ok(resp)
    except Exception:
        return None
    if resp.status_code == 200 and not (
            isinstance(body, dict) and isinstance(body.get("error"), dict)):
        _social_stamp_test(acct, True)
        return None
    raw = _social_error_text(
        body, f"Token যাচাই ব্যর্থ (HTTP {resp.status_code})")
    # Only a definite auth/permission refusal stops the post early;
    # other Graph errors also stop it (upload would fail the same
    # way), but with the friendly Bangla sentence first.
    _social_stamp_test(acct, False)
    wrapped = _social_fb_wrap_error(raw)
    if wrapped != raw:
        return wrapped
    return _social_friendly_error(raw) + " (আসল error: " + raw[:300] + ")"


def _social_publish_facebook(acct, video_path, caption, data, meta=None):
    token, err = _social_access_token(acct, data)
    if err:
        return False, None, err, None
    if video_path.stat().st_size > 1024 * 1024 * 1024:
        return False, None, "ভিডিও ১ GB-এর বেশি — Facebook resumable upload এখনো এই অ্যাপে নেই। ছোট ভিডিও বানান।", None
    # FB_TOKEN_GUARD_V1: token check before the long upload.
    preflight_err = _social_meta_preflight(acct, token)
    if preflight_err:
        return False, None, preflight_err, None
    # SOCIAL_FB_THUMB_V1: the videos endpoint takes a custom thumbnail
    # as the `thumb` file part. If Meta rejects it, the video is
    # uploaded without it and the thumbnail is set right after via
    # POST /{video-id}/thumbnails. A thumbnail failure in either path
    # is a note, never a block or a failed post.
    # SOCIAL_POST_FIELDS_V1: the videos endpoint takes no separate
    # title/tags — description only; title is the first line, as before.
    description = (meta or {}).get("description") if meta else None
    if description is None:
        description = caption or ""
    title = description.strip().splitlines()[0][:100] if description.strip() else str(acct.get("label") or "Goince video")
    thumb_path = (meta or {}).get("thumbnail_path") if meta else None
    if thumb_path is not None:
        try:
            if not Path(thumb_path).is_file():
                thumb_path = None
        except Exception:
            thumb_path = None
    ok, video_id, err = _social_facebook_video_upload(
        acct["remote_id"], token, title, description, video_path, thumb_path)
    thumb_sent = thumb_path is not None
    thumb_error = None
    if not ok:
        # Rejected because of the thumbnail? Upload again without it,
        # then set the thumbnail on the live video instead.
        if thumb_path is not None and "thumb" in str(err or "").lower():
            ok, video_id, err = _social_facebook_video_upload(
                acct["remote_id"], token, title, description, video_path, None)
            if ok:
                tok, terr = _social_facebook_thumbnail(token, video_id, thumb_path)
                thumb_sent, thumb_error = tok, terr
            else:
                return False, None, _social_fb_wrap_error(err), None
        else:
            # Checkpoint can also hit mid-upload: same Bangla steps,
            # and stamp the card so it warns before the next post.
            if _social_fb_auth_error_bn(err):
                _social_stamp_test(acct, False)
            return False, None, _social_fb_wrap_error(err), None
    # FB_PUBLISH_VERIFY_V1: upload accept is not publish. Poll the
    # video status; only ready+published is success (post-now,
    # scheduled, bulk and history retry all share this path).
    state, url, verify_err, verify_note = \
        _social_facebook_verify_published(token, video_id)
    notes = []
    if thumb_path is not None:
        if state == "sent":
            # THUMB_FIX_V1: Meta can accept the upload yet silently
            # ignore the `thumb` part (seen live: thumbnail "বসে না").
            # If no preferred thumbnail exists after publish, set it
            # via POST /{video-id}/thumbnails, then verify again.
            note = _social_facebook_thumbnail_note(
                token, video_id, thumb_sent, thumb_error)
            if "যাচাই করা" not in note:
                tok, terr = _social_facebook_thumbnail(
                    token, video_id, thumb_path)
                note = _social_facebook_thumbnail_note(
                    token, video_id, tok, terr)
            notes.append(note)
        elif thumb_sent:
            notes.append("থাম্বনেইল পাঠানো হয়েছে।")
        else:
            notes.append("Thumbnail বসানো যায়নি: " + str(thumb_error or ""))
    if verify_note:
        notes.append(verify_note)
    note = " ".join(notes) or None
    if state == "sent":
        return True, url, None, note
    return False, url, verify_err, note, state


def _social_publish_instagram(acct, video_path, caption, data, meta=None):
    token, err = _social_access_token(acct, data)
    if err:
        return False, None, err, None
    text = (meta or {}).get("caption") if meta else None
    if text is None:
        text = caption or ""
    if text and len(text) > 2200:
        return False, None, "Instagram caption ২২০০ অক্ষরের বেশি হতে পারবে না — ছোট করুন।", None
    ig_id = str(acct["remote_id"])
    # FB_TOKEN_GUARD_V1: same Meta token — check before uploading.
    preflight_err = _social_meta_preflight(acct, token)
    if preflight_err:
        return False, None, preflight_err, None
    try:
        # 1. Resumable container — Meta returns {id, uri} (rupload host).
        resp = requests.post(
            _social_graph_base() + "/" + ig_id + "/media",
            data={"media_type": "REELS", "upload_type": "resumable",
                  "caption": text, "access_token": token}, timeout=60)
        body = _social_http_ok(resp)
        if resp.status_code != 200 or not body.get("id"):
            return False, None, _social_error_text(body, f"Instagram container তৈরি ব্যর্থ (HTTP {resp.status_code})"), None
        container_id = str(body["id"])
        upload_url = str(body.get("uri") or body.get("video_upload_url") or "")
        if not upload_url:
            upload_url = ("https://rupload.facebook.com/ig-api-upload/" + _SOCIAL_GRAPH_VERSION
                          + "/" + container_id)
        # 2. Send the bytes to the rupload host.
        size = video_path.stat().st_size
        with open(video_path, "rb") as handle:
            raw = handle.read()
        sep = "&" if "?" in upload_url else "?"
        put_resp = requests.put(
            upload_url + sep + "access_token=" + token,
            data=raw, headers={"offset": "0", "file_size": str(size)}, timeout=600)
        if put_resp.status_code not in (200, 201):
            return False, None, _social_error_text(
                _social_http_ok(put_resp), f"Instagram-এ ভিডিও bytes পাঠানো ব্যর্থ (HTTP {put_resp.status_code})"), None
        # 3. Poll until Meta finishes processing the container.
        # SCHEDULE_FIXES_V1: wait longer (36 x 5s = 3 minutes) and, if
        # Meta is still processing, report processing-unknown instead
        # of "failed" — the container may still publish, so a blind
        # retry would duplicate the post.
        status = ""
        for _attempt in range(36):
            time.sleep(5)
            poll = requests.get(
                _social_graph_base() + "/" + container_id,
                params={"fields": "status_code", "access_token": token}, timeout=30)
            poll_body = _social_http_ok(poll)
            status = str(poll_body.get("status_code") or poll_body.get("status") or "")
            if status in ("FINISHED", "PUBLISHED"):
                break
            if status in ("ERROR", "EXPIRED"):
                return False, None, "Instagram ভিডিও প্রসেস করতে পারেনি: " + _social_clean_log(str(poll_body))[:300], None
        if status not in ("FINISHED", "PUBLISHED"):
            return False, None, ("Instagram এখনো ভিডিও প্রসেস করছে (container " + container_id
                                 + ") — পোস্ট গেছে কিনা নিশ্চিত নয়। আগে Instagram-এ "
                                 "গিয়ে দেখুন; না দেখে আবার পাঠাবেন না, দুইবার পোস্ট "
                                 "হয়ে যেতে পারে।"), None, "processing_unknown"
        # 4. Publish the container, then read its permalink.
        pub = requests.post(
            _social_graph_base() + "/" + ig_id + "/media_publish",
            data={"creation_id": container_id, "access_token": token}, timeout=60)
        pub_body = _social_http_ok(pub)
        if pub.status_code != 200 or not pub_body.get("id"):
            return False, None, _social_error_text(pub_body, f"Instagram publish ব্যর্থ (HTTP {pub.status_code})"), None
        media_id = str(pub_body["id"])
        try:
            got = requests.get(_social_graph_base() + "/" + media_id,
                               params={"fields": "permalink", "access_token": token}, timeout=30)
            permalink = (_social_http_ok(got) or {}).get("permalink")
            if permalink:
                return True, str(permalink), None, None
        except Exception:
            pass
        return True, "https://www.instagram.com/p/" + media_id, None, None
    except Exception as exc:
        return False, None, "Instagram-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:300], None


def _tiktok_draft_error(body, default):
    """Provider error text + the 5-pending-drafts explanation."""
    text = _social_error_text(body, default)
    blob = str(body or "")
    if "spam_risk_too_many_pending_share" in blob or "too_many_pending" in blob:
        text += (" — TikTok-এ ২৪ ঘণ্টায় সর্বোচ্চ ৫টা অপেক্ষমাণ draft "
                 "থাকতে পারে; ফোনে আগের draftগুলো পোস্ট করে তারপর আবার পাঠান।")
    return text


def _tiktok_chunk_plan(size):
    """TikTok chunk rules: <=64MB whole file one chunk (chunk_size=size);
    larger: 10MB chunks, total=floor(size/chunk), final chunk absorbs
    trailing bytes. Ceil / chunk>size => invalid_params (live 2026-12-22)."""
    if size <= 64 * 1024 * 1024:
        return size, 1
    chunk_size = 10 * 1024 * 1024
    return chunk_size, max(1, size // chunk_size)


def _tiktok_chunk_ranges(size, chunk_size, total_chunks):
    for index in range(total_chunks):
        start = index * chunk_size
        end = size if index == total_chunks - 1 else start + chunk_size
        yield start, end


def _tiktok_inbox_upload(token, video_path, size, chunk_size, total_chunks, headers):
    """TIKTOK_DRAFT_V1: POST /v2/post/publish/inbox/video/init/
    (source_info only — no post_info, so no caption/cover rides
    along; the user pastes caption on the phone), PUT chunks, poll
    status until SEND_TO_USER_INBOX. Success is a DRAFT in the
    inbox, never a published post."""
    try:
        init = requests.post(
            "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/",
            headers=headers,
            json={"source_info": {"source": "FILE_UPLOAD", "video_size": size,
                                  "chunk_size": chunk_size,
                                  "total_chunk_count": total_chunks}},
            timeout=60)
        init_body = _social_http_ok(init)
        if init.status_code != 200 or not isinstance(init_body.get("data"), dict) \
                or not init_body["data"].get("upload_url"):
            return False, None, _tiktok_draft_error(
                init_body, f"TikTok draft upload শুরু ব্যর্থ (HTTP {init.status_code})"), None
        publish_id = str(init_body["data"].get("publish_id") or "")
        upload_url = str(init_body["data"]["upload_url"])
        with open(video_path, "rb") as handle:
            raw = handle.read()
        for start, end in _tiktok_chunk_ranges(size, chunk_size, total_chunks):
            put = requests.put(
                upload_url, data=raw[start:end],
                headers={"Content-Type": "video/mp4",
                         "Content-Range": f"bytes {start}-{end - 1}/{size}"}, timeout=600)
            if put.status_code not in (200, 201, 206):
                return False, None, _tiktok_draft_error(
                    _social_http_ok(put),
                    f"TikTok-এ ভিডিও chunk পাঠানো ব্যর্থ (HTTP {put.status_code})"), None
        status = ""
        for _attempt in range(36):
            time.sleep(5)
            st = requests.post("https://open.tiktokapis.com/v2/post/publish/status/fetch/",
                               headers=headers, json={"publish_id": publish_id}, timeout=30)
            st_body = _social_http_ok(st)
            st_data = st_body.get("data") if isinstance(st_body.get("data"), dict) else {}
            status = str(st_data.get("status") or "")
            if status in ("SEND_TO_USER_INBOX", "PUBLISH_COMPLETE"):
                break
            if status == "FAILED":
                return False, None, "TikTok draft ব্যর্থ: " + _tiktok_draft_error(
                    st_body, st_data.get("fail_reason") or "FAILED")[:400], None
        if status not in ("SEND_TO_USER_INBOX", "PUBLISH_COMPLETE"):
            return False, None, ("TikTok এখনো draft প্রসেস করছে (publish " + publish_id
                                 + ") — inbox-এ গেছে কিনা নিশ্চিত নয়। ফোনে TikTok "
                                 "inbox দেখুন; না দেখে আবার পাঠাবেন না।"), None, "processing_unknown"
        return True, None, None, ("TikTok inbox-এ draft গেছে — ফোনে TikTok খুলে "
                                  "inbox notification থেকে পোস্ট করুন, তাহলেই public হবে। "
                                  "Caption ফোনে বসাতে হবে (নিচের শিরোনাম কপি করে নিন)।")
    except Exception as exc:
        return False, None, "TikTok-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:300], None


def _social_publish_tiktok(acct, video_path, caption, data, meta=None):
    token, err = _social_access_token(acct, data)
    if err:
        return False, None, err, None
    # SOCIAL_POST_FIELDS_V1: title comes from the per-platform field;
    # over-limit is an error, never a silent truncation.
    # TIKTOK_DRAFT_V1: draft = inbox upload (video.upload scope);
    # TikTok notifies the user, who posts from the phone — the only
    # public path before audit. Direct = previous behaviour.
    mode = "direct" if str((meta or {}).get("mode") or "draft") == "direct" else "draft"
    title = (meta or {}).get("title") if meta else None
    if title is None:
        title = caption or ""
    if _social_utf16_len(title) > 2200:
        return False, None, "TikTok Title ২২০০ অক্ষরের বেশি হতে পারবে না — ছোট করুন।", None
    # SOCIAL_FRAMEPICK_V1: the frame-picker's timestamp becomes the
    # TikTok cover via the real Content Posting API parameter
    # video_cover_timestamp_ms (milliseconds). Only sent when the user
    # picked a frame; a rejection surfaces as the exact provider error
    # through the init-error path below — never silently dropped.
    post_info = {"title": title, "privacy_level": "PUBLIC_TO_EVERYONE",
                 "disable_duet": False, "disable_comment": False, "disable_stitch": False}
    privacy_warning = None
    cover_ms = (meta or {}).get("cover_ms") if meta else None
    try:
        cover_ms = int(cover_ms) if cover_ms is not None else None
    except (TypeError, ValueError):
        cover_ms = None
    if cover_ms is not None and cover_ms >= 0:
        post_info["video_cover_timestamp_ms"] = cover_ms
    size = video_path.stat().st_size
    chunk_size, total_chunks = _tiktok_chunk_plan(size)
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json; charset=UTF-8"}
    try:
        if mode == "draft":
            _res = _tiktok_inbox_upload(
                token, video_path, size, chunk_size, total_chunks, headers)
            ok, url, err, note = _res[0], _res[1], _res[2], _res[3]
            if ok and cover_ms is not None:
                # THUMB_FIX_V1: inbox draft API takes no cover; say so
                # instead of silently dropping the picked frame.
                note = (note or "") + (" বাছা থাম্বনেইল ফ্রেম draft-এ যায় না — "
                                       "ফোনে পোস্ট করার সময় cover বেছে নিন।")
            return (ok, url, err, note) + tuple(_res[4:])
        # Creator info first — and READ it (SCHEDULE_FIXES_V1): the
        # allowed privacy levels and comment/duet/stitch switches come
        # from here. An unaudited app has no public option; we send an
        # allowed level and warn instead of pretending it is public.
        creator, creator_err = _tiktok_creator_info(token)
        if creator_err:
            privacy_warning = ("⚠️ TikTok-এ public পোস্টের অনুমতি যাচাই করা "
                               "যায়নি — পোস্টের পর TikTok অ্যাপে দেখে নিন "
                               "পোস্টটি public হয়েছে কিনা।")
        else:
            level, privacy_warning = _tiktok_privacy_choice(
                creator.get("privacy_level_options"))
            post_info["privacy_level"] = level
            post_info["disable_comment"] = bool(creator.get("comment_disabled"))
            post_info["disable_duet"] = bool(creator.get("duet_disabled"))
            post_info["disable_stitch"] = bool(creator.get("stitch_disabled"))
        init = requests.post(
            "https://open.tiktokapis.com/v2/post/publish/video/init/",
            headers=headers,
            json={"post_info": post_info,
                  "source_info": {"source": "FILE_UPLOAD", "video_size": size,
                                  "chunk_size": chunk_size, "total_chunk_count": total_chunks}},
            timeout=60)
        init_body = _social_http_ok(init)
        if init.status_code != 200 or not isinstance(init_body.get("data"), dict) \
                or not init_body["data"].get("upload_url"):
            return False, None, _social_error_text(init_body, f"TikTok upload শুরু ব্যর্থ (HTTP {init.status_code})"), None
        publish_id = str(init_body["data"].get("publish_id") or "")
        upload_url = str(init_body["data"]["upload_url"])
        with open(video_path, "rb") as handle:
            raw = handle.read()
        for start, end in _tiktok_chunk_ranges(size, chunk_size, total_chunks):
            put = requests.put(
                upload_url, data=raw[start:end],
                headers={"Content-Type": "video/mp4",
                         "Content-Range": f"bytes {start}-{end - 1}/{size}"}, timeout=600)
            if put.status_code not in (200, 201, 206):
                return False, None, _social_error_text(
                    _social_http_ok(put), f"TikTok-এ ভিডিও chunk পাঠানো ব্যর্থ (HTTP {put.status_code})"), None
        status = ""
        share_url = ""
        # SCHEDULE_FIXES_V1: poll up to 3 minutes (36 x 5s); still
        # processing after that is processing-unknown, not "failed".
        for _attempt in range(36):
            time.sleep(5)
            st = requests.post("https://open.tiktokapis.com/v2/post/publish/status/fetch/",
                               headers=headers, json={"publish_id": publish_id}, timeout=30)
            st_body = _social_http_ok(st)
            st_data = st_body.get("data") if isinstance(st_body.get("data"), dict) else {}
            status = str(st_data.get("status") or "")
            share_url = str(st_data.get("share_url") or "")
            if status == "PUBLISH_COMPLETE":
                break
            if status == "FAILED":
                return False, None, "TikTok পোস্ট ব্যর্থ: " + _social_error_text(st_body, st_data.get("fail_reason") or "FAILED")[:300], None
        if status != "PUBLISH_COMPLETE":
            note = privacy_warning
            return False, None, ("TikTok এখনো ভিডিও প্রসেস করছে (publish " + publish_id
                                 + ") — পোস্ট গেছে কিনা নিশ্চিত নয়, ভিডিওটি TikTok-এ "
                                 "চলে যেতে পারে। আগে TikTok-এ গিয়ে দেখুন; না দেখে "
                                 "আবার পাঠাবেন না।"), note, "processing_unknown"
        return True, (share_url or None), None, privacy_warning
    except Exception as exc:
        return False, None, "TikTok-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:300], None


def _social_publish_youtube(acct, video_path, caption, data, meta=None):
    token, err = _social_access_token(acct, data)
    if err:
        return False, None, err, None
    # SOCIAL_POST_FIELDS_V1: title/description/tags/thumbnail come from
    # the per-platform fields; the video posts even if the thumbnail
    # fails, but the exact thumbnail error is reported as a note.
    meta = meta or {}
    title = (meta.get("title") or "").strip()
    if not title:
        title = (caption or "").strip().splitlines()[0][:100] if (caption or "").strip() else str(acct.get("label") or "Goince video")
    description = meta.get("description")
    if description is None:
        description = caption or ""
    snippet = {"title": title, "description": description}
    tags = meta.get("tags") or []
    if tags:
        snippet["tags"] = tags
    size = video_path.stat().st_size
    try:
        init = requests.post(
            "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json; charset=UTF-8",
                     "X-Upload-Content-Length": str(size), "X-Upload-Content-Type": "video/mp4"},
            json={"snippet": snippet,
                  "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False}},
            timeout=60)
        session_url = init.headers.get("Location", "")
        if init.status_code not in (200, 201) or not session_url:
            return False, None, _social_error_text(
                _social_http_ok(init), f"YouTube upload শুরু ব্যর্থ (HTTP {init.status_code})"), None
        with open(video_path, "rb") as handle:
            raw = handle.read()
        put = requests.put(
            session_url, data=raw,
            headers={"Content-Length": str(size),
                     "Content-Range": f"bytes 0-{size - 1}/{size}"}, timeout=900)
        body = _social_http_ok(put)
        if put.status_code not in (200, 201) or not body.get("id"):
            return False, None, _social_error_text(body, f"YouTube upload ব্যর্থ (HTTP {put.status_code})"), None
        video_id = str(body["id"])
        video_url = "https://www.youtube.com/watch?v=" + video_id
        thumb_path = meta.get("thumbnail_path")
        if thumb_path:
            ok, thumb_err = _social_youtube_thumbnail(token, video_id, thumb_path)
            if not ok:
                return True, video_url, None, "Thumbnail বসানো যায়নি: " + str(thumb_err)
            return True, video_url, None, "Thumbnail বসানো হয়েছে।"
        return True, video_url, None, None
    except Exception as exc:
        return False, None, "YouTube-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:300], None


def _social_publish_telegram(acct, video_path, caption, data, meta=None):
    bot_token = str(acct.get("access_token") or "").strip()
    chat_id = str((acct.get("extra") or {}).get("chat_id") or "").strip()
    if not bot_token or not chat_id:
        return False, None, "Telegram bot token বা channel দেওয়া নেই — আবার Connect করুন।", None
    text = (meta or {}).get("caption") if meta else None
    if text is None:
        text = caption or ""
    if text and len(text) > 1024:
        return False, None, "Telegram caption ১০২৪ অক্ষরের বেশি হতে পারবে না — ছোট করুন।", None
    try:
        with open(video_path, "rb") as handle:
            resp = requests.post(
                "https://api.telegram.org/bot" + bot_token + "/sendVideo",
                data={"chat_id": chat_id, "caption": text},
                files={"video": (video_path.name, handle, "video/mp4")}, timeout=600)
        body = _social_http_ok(resp)
        if resp.status_code != 200 or not isinstance(body.get("result"), dict):
            return False, None, _social_error_text(body, f"Telegram পাঠানো ব্যর্থ (HTTP {resp.status_code})"), None
        message_id = body["result"].get("message_id")
        url = None
        if chat_id.startswith("@") and message_id:
            url = "https://t.me/" + chat_id[1:] + "/" + str(message_id)
        return True, url, None, None
    except Exception as exc:
        return False, None, "Telegram-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:300], None


_SOCIAL_PUBLISHERS = {
    "facebook": _social_publish_facebook,
    "instagram": _social_publish_instagram,
    "tiktok": _social_publish_tiktok,
    "youtube": _social_publish_youtube,
    "telegram": _social_publish_telegram,
}


def _social_publish_one(acct, video_path, caption, data, meta=None):
    """Publish to one account. Returns (ok, url, error, note, state) —
    note is a non-fatal remark (e.g. a YouTube thumbnail that could
    not be set, or the TikTok private-post warning); state is
    sent / failed / processing_unknown (SCHEDULE_FIXES_V1).
    meta is the per-platform field dict for this account's platform
    (or None to derive everything from the shared caption)."""
    publisher = _SOCIAL_PUBLISHERS.get(str((acct or {}).get("platform") or ""))
    if not publisher:
        return False, None, "এই প্ল্যাটফর্মে পোস্ট সমর্থিত নয়।", None, "failed"
    result = publisher(acct, video_path, caption, data, meta)
    if len(result) == 5:
        ok, url, err, note, state = result
    elif len(result) == 4:
        ok, url, err, note = result
        state = "sent" if ok else "failed"
    else:
        ok, url, err = result
        note, state = None, ("sent" if ok else "failed")
    if ok:
        state = "sent"
    elif state not in ("processing_unknown",):
        state = "failed"
    return ok, url, err, note, state


def _social_test_account_inner(acct, data):
    """Light read-only check that the stored token still works."""
    platform = str(acct.get("platform") or "")
    try:
        if platform in ("facebook", "instagram"):
            token, err = _social_access_token(acct, data)
            if err:
                return False, err
            node = str(acct["remote_id"])
            # SOCIAL_TEST_FIX_V1: profile_picture_url is an Instagram
            # field — on a Facebook Page node Graph returns (#100)
            # "Tried accessing nonexisting field". Page picture is
            # fetched best-effort separately (_social_fb_page_picture).
            fields = ("id,name,username" if platform == "facebook"
                      else "id,username,profile_picture_url")
            resp = requests.get(_social_graph_base() + "/" + node,
                                params={"fields": fields, "access_token": token}, timeout=30)
            body = _social_http_ok(resp)
            if resp.status_code != 200 or not body.get("id"):
                return False, _social_fb_wrap_error(_social_error_text(
                    body, f"Test ব্যর্থ (HTTP {resp.status_code}) — token-এর মেয়াদ শেষ হতে পারে, আবার Connect করুন।"))
            # Refresh the profile picture on every Test (CDN URLs are
            # display-only and can change). A failed picture fetch
            # never fails the Test itself.
            if platform == "facebook":
                _social_store_picture(data, acct,
                                      _social_fb_page_picture(token, node))
            else:
                _social_store_picture(
                    data, acct, str(body.get("profile_picture_url") or ""))
            return True, "সংযোগ ঠিক আছে: " + str(body.get("name") or body.get("username") or node)
        if platform == "tiktok":
            token, err = _social_access_token(acct, data)
            if err:
                return False, err
            # SOCIAL_TEST_FIX_V1: /v2/user/info/ is GET (docs:
            # developers.tiktok.com/docs/en/tiktok-api-v2-get-user-info);
            # POST returned HTTP 404 live. Fields aligned with the
            # connect callback, which worked.
            resp = requests.get(
                "https://open.tiktokapis.com/v2/user/info/?fields=open_id,display_name,avatar_url",
                headers={"Authorization": "Bearer " + token}, timeout=30)
            body = _social_http_ok(resp)
            tt_err = body.get("error") if isinstance(body, dict) else None
            tt_err_code = str(tt_err.get("code") or "") if isinstance(tt_err, dict) else ""
            if resp.status_code != 200 or (tt_err_code and tt_err_code != "ok") \
                    or not isinstance(body.get("data"), dict) \
                    or not body["data"].get("user", {}).get("display_name"):
                return False, _social_error_text(body, f"Test ব্যর্থ (HTTP {resp.status_code}) — আবার Connect করুন।")
            _social_store_picture(
                data, acct,
                str(body["data"]["user"].get("avatar_url") or ""))
            return True, "সংযোগ ঠিক আছে: " + str(body["data"]["user"]["display_name"])
        if platform == "youtube":
            token, err = _social_access_token(acct, data)
            if err:
                return False, err
            resp = requests.get("https://www.googleapis.com/youtube/v3/channels",
                                params={"part": "snippet", "mine": "true"},
                                headers={"Authorization": "Bearer " + token}, timeout=30)
            body = _social_http_ok(resp)
            if resp.status_code != 200 or not (body.get("items") or []):
                return False, _social_error_text(body, f"Test ব্যর্থ (HTTP {resp.status_code}) — আবার Connect করুন।")
            _social_store_picture(
                data, acct,
                _social_youtube_picture(body["items"][0].get("snippet")))
            return True, "সংযোগ ঠিক আছে: " + str(body["items"][0].get("snippet", {}).get("title") or "")
        if platform == "telegram":
            bot_token = str(acct.get("access_token") or "").strip()
            resp = requests.get("https://api.telegram.org/bot" + bot_token + "/getMe", timeout=30)
            body = _social_http_ok(resp)
            if resp.status_code != 200 or not isinstance(body.get("result"), dict):
                return False, _social_error_text(body, "Telegram bot token সঠিক নয়।")
            if acct.get("id") and acct.get("remote_id") and \
                    _social_telegram_has_photo(bot_token, acct["remote_id"]):
                _social_store_picture(
                    data, acct,
                    "/admin/social/avatar/" + str(acct["id"]))
            return True, "সংযোগ ঠিক আছে: @" + str(body["result"].get("username") or "")
    except Exception as exc:
        return False, "Test-এ সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:200]
    return False, "এই প্ল্যাটফর্মের Test সমর্থিত নয়।"


def _social_test_account(acct, data):
    """SOCIAL_PRO_V1: run the read-only test and stamp last_test_at /
    last_test_ok on the stored account (health display). The stamp is
    best-effort — a storage hiccup never changes the test result."""
    ok, message = _social_test_account_inner(acct, data)
    _social_stamp_test(acct, ok)
    return ok, message



# SOCIAL_PRO_V1 (2026-12-18): caption templates + post history.
# - Templates: named caption + hashtag sets donal reuses daily
#   (.caption_templates.json, gitignored, no secrets).
# - History: every post attempt (post-now + scheduled sends) is
#   recorded (.post_history.json, gitignored, NO tokens — account ids
#   + labels + results only) so past post links / failures are
#   findable, duplicates can be warned about, and a failed post can
#   be retried explicitly.
_CAPTION_TEMPLATES_FILE = _ADMIN_ROOT / ".caption_templates.json"
_POST_HISTORY_FILE = _ADMIN_ROOT / ".post_history.json"
_SOCIAL_PRO_LOCK = threading.Lock()
_POST_HISTORY_MAX = 300


def _social_pro_load(path, key):
    data = _admin_read_json(path, {})
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        return {key: []}
    return data


def _social_pro_save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(_admin_json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    _admin_os.chmod(tmp, 0o600)
    tmp.replace(path)


def _caption_template_text(tpl):
    """Template body + hashtags as one insertable caption block."""
    body = str((tpl or {}).get("body") or "").strip()
    tags = str((tpl or {}).get("hashtags") or "").strip()
    if body and tags:
        return body + "\n\n" + tags
    return body or tags


def _caption_templates():
    return [t for t in _social_pro_load(_CAPTION_TEMPLATES_FILE, "templates")["templates"]
            if isinstance(t, dict) and t.get("id")]


def _caption_template_save(name, body, hashtags, template_id=""):
    """Create or update a caption template. Returns (tpl, error)."""
    name = str(name or "").strip()[:80]
    body = str(body or "").strip()[:4000]
    hashtags = str(hashtags or "").strip()[:1000]
    if not name:
        return None, "টেমপ্লেটের নাম দিন।"
    if not body and not hashtags:
        return None, "টেমপ্লেটের লেখা বা হ্যাশট্যাগ — কমপক্ষে একটা দিন।"
    with _SOCIAL_PRO_LOCK:
        data = _social_pro_load(_CAPTION_TEMPLATES_FILE, "templates")
        tpl = None
        if template_id:
            tpl = next((t for t in data["templates"]
                        if isinstance(t, dict) and str(t.get("id")) == str(template_id)), None)
            if tpl is None:
                return None, "টেমপ্লেটটি পাওয়া যায়নি।"
        if tpl is None:
            tpl = {"id": uuid.uuid4().hex, "created_at": time.time()}
            data["templates"].append(tpl)
        tpl.update({"name": name, "body": body, "hashtags": hashtags,
                    "updated_at": time.time()})
        _social_pro_save(_CAPTION_TEMPLATES_FILE, data)
        return dict(tpl), None


def _caption_template_delete(template_id):
    with _SOCIAL_PRO_LOCK:
        data = _social_pro_load(_CAPTION_TEMPLATES_FILE, "templates")
        before = len(data["templates"])
        data["templates"] = [t for t in data["templates"]
                             if not (isinstance(t, dict)
                                     and str(t.get("id")) == str(template_id))]
        if len(data["templates"]) == before:
            return False, "টেমপ্লেটটি পাওয়া যায়নি।"
        _social_pro_save(_CAPTION_TEMPLATES_FILE, data)
    return True, "টেমপ্লেট মুছে ফেলা হয়েছে।"


def _caption_template(template_id):
    return next((t for t in _caption_templates()
                 if str(t.get("id")) == str(template_id or "")), None)


def _post_history():
    """History entries, newest first."""
    entries = [e for e in _social_pro_load(_POST_HISTORY_FILE, "posts")["posts"]
               if isinstance(e, dict) and e.get("id")]
    return sorted(entries, key=lambda e: float(e.get("created_at") or 0), reverse=True)


# SCHEDULE_FIXES_V1 (2026-12-19): a per-account result is not just
# ok/failed. "skipped_duplicate" = already posted to that account, so
# the send was skipped on purpose (never a silent double-post).
# "processing_unknown" = the platform was still processing when we
# stopped waiting — the post may still publish, so a blind retry
# could duplicate it and is blocked until donal checks the platform.
_RESULT_STATES = ("sent", "failed", "skipped_duplicate", "processing_unknown")


def _result_state(result):
    """State of one stored/fresh result; old rows infer from ok."""
    if not isinstance(result, dict):
        return "failed"
    if result.get("ok"):
        return "sent"
    state = str(result.get("state") or "")
    if state in ("skipped_duplicate", "processing_unknown"):
        return state
    if result.get("skipped"):
        return "skipped_duplicate"
    if result.get("processing"):
        return "processing_unknown"
    return "failed"


def _retry_account_ids(results, confirm_processing=False):
    """Accounts a retry may resend to: FAILED ones only. Sent and
    skipped-duplicate accounts are never resent; processing-unknown
    accounts only after donal confirms he checked the platform."""
    out = []
    for r in results or []:
        if not isinstance(r, dict) or not r.get("account_id"):
            continue
        state = _result_state(r)
        if state == "failed" or (confirm_processing
                                 and state == "processing_unknown"):
            aid = str(r["account_id"])
            if aid not in out:
                out.append(aid)
    return out


def _processing_account_ids(results):
    return [str(r["account_id"]) for r in results or []
            if isinstance(r, dict) and r.get("account_id")
            and _result_state(r) == "processing_unknown"]


def _safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _post_history_clean_results(results):
    """Sanitised per-account results for storage (ids/labels/links
    only — never a token). Each carries updated_at so a result merged
    in by a later retry still counts at its real send time for the
    duplicate-skip check, even though the entry keeps its original
    created_at (same card, same place — RETRY_MERGE_V1)."""
    clean = []
    for r in results or []:
        if not isinstance(r, dict):
            continue
        state = _result_state(r)
        clean.append({
            "account_id": str(r.get("account_id") or ""),
            "platform": str(r.get("platform") or ""),
            "platform_key": str(r.get("platform_key") or ""),
            "label": str(r.get("label") or ""),
            "ok": state == "sent",
            "state": state,
            "url": r.get("url") or None,
            "remote_id": str(r.get("remote_id") or
                             _social_result_remote_id(
                                 str(r.get("platform_key") or ""),
                                 r.get("url"))),
            "first_comment": (r.get("first_comment")
                              if isinstance(r.get("first_comment"), dict)
                              else None),
            "note": str(r.get("note") or "") or None,
            "error": _social_clean_log(r.get("error")) if r.get("error") else None,
            "updated_at": _safe_float(r.get("updated_at"), 0.0) or time.time(),
        })
    return clean


def _post_history_counts(clean):
    return {
        "ok_count": sum(1 for r in clean if r["state"] == "sent"),
        "fail_count": sum(1 for r in clean if r["state"] == "failed"),
        "skipped_count": sum(1 for r in clean
                             if r["state"] == "skipped_duplicate"),
        "unknown_count": sum(1 for r in clean
                             if r["state"] == "processing_unknown"),
    }


def _post_history_merge(entry_id, results, error="", note="",
                        scheduled_post_id=""):
    """RETRY_MERGE_V1 (2026-12-23): a retry outcome updates the SAME
    history entry in place — where "failed" showed, "posted" now
    shows; no second entry/notification is created. Per-account
    results replace the old row for that account (order kept, new
    accounts appended), counts recomputed, created_at unchanged.
    Returns the updated entry, or None when the entry is gone (the
    caller then records a fresh entry so nothing is lost)."""
    if not entry_id:
        return None
    try:
        clean = _post_history_clean_results(results)
        with _SOCIAL_PRO_LOCK:
            data = _social_pro_load(_POST_HISTORY_FILE, "posts")
            entry = next((e for e in data["posts"]
                          if isinstance(e, dict)
                          and str(e.get("id")) == str(entry_id)), None)
            if entry is None:
                return None
            merged = [r for r in (entry.get("results") or [])
                      if isinstance(r, dict)]
            pos = {str(r.get("account_id") or ""): i
                   for i, r in enumerate(merged)}
            for r in clean:
                aid = str(r.get("account_id") or "")
                if aid and aid in pos:
                    merged[pos[aid]] = r
                else:
                    if aid:
                        pos[aid] = len(merged)
                    merged.append(r)
            entry["results"] = merged
            entry.update(_post_history_counts(merged))
            entry["attempts"] = _safe_int(entry.get("attempts"), 1) + 1
            entry["updated_at"] = time.time()
            if scheduled_post_id and not entry.get("scheduled_post_id"):
                entry["scheduled_post_id"] = str(scheduled_post_id)
            if entry["fail_count"] or entry["unknown_count"]:
                if error:
                    entry["error"] = _social_clean_log(error)
            else:
                entry["error"] = ""
            if note:
                entry["note"] = str(note)
            _social_pro_save(_POST_HISTORY_FILE, data)
            return entry
    except Exception:
        return None


def _post_history_record(video, caption, results, source="now", fields=None,
                         thumb_source="frame", cover_ms=0, product_photo_url="",
                         scheduled_post_id="", error="", first_comment=None,
                         note="", created_at=None):
    """Record one post attempt. Results are sanitised (ids/labels/links
    only — never a token). Best-effort: history must never break a post.
    SCHEDULE_FIXES_V1: tolerant of old/odd stored values, and every
    scheduled-send outcome (validation failure and crash included)
    lands here — see _schedule_send_post."""
    try:
        clean = _post_history_clean_results(results)
        fc = first_comment if isinstance(first_comment, dict) else {}
        stamp = _safe_float(created_at, 0.0) or time.time()
        entry = {
            "id": uuid.uuid4().hex, "created_at": stamp,
            "created_text": _social_datetime_text(stamp),
            "video": str(video or ""), "caption": str(caption or "")[:5000],
            "source": str(source or "now"), "results": clean,
            "fields": {str(k): str(v) for k, v in
                       (fields if isinstance(fields, dict) else {}).items()
                       if isinstance(v, (str, int, float))},
            "thumb_source": str(thumb_source or "frame"),
            "cover_ms": _safe_int(cover_ms, 0),
            "product_photo_url": str(product_photo_url or ""),
            "scheduled_post_id": str(scheduled_post_id or ""),
            "first_comment": _first_comment_clean(
                fc.get("enabled"), fc.get("text")),
            "error": _social_clean_log(error) if error else "",
            "note": str(note or ""),
            "attempts": 1,
            **_post_history_counts(clean),
        }
        with _SOCIAL_PRO_LOCK:
            data = _social_pro_load(_POST_HISTORY_FILE, "posts")
            data["posts"].append(entry)
            data["posts"] = data["posts"][-_POST_HISTORY_MAX:]
            _social_pro_save(_POST_HISTORY_FILE, data)
        return entry
    except Exception:
        return None


def _social_duplicate_posts(video, account_ids):
    """Past SUCCESSFUL posts of this exact video to any of these
    accounts — the duplicate-post warning source."""
    wanted = {str(a) for a in (account_ids or [])}
    if not video or not wanted:
        return []
    out = []
    for entry in _post_history():
        if entry.get("video") != video:
            continue
        for r in entry.get("results") or []:
            if isinstance(r, dict) and r.get("ok") \
                    and str(r.get("account_id") or "") in wanted:
                out.append({"label": r.get("label") or r.get("platform") or "",
                            "platform": r.get("platform") or "",
                            "url": r.get("url"),
                            "account_id": str(r.get("account_id") or ""),
                            "created_at": _safe_float(entry.get("created_at"), 0.0),
                            "scheduled_post_id": str(entry.get("scheduled_post_id") or ""),
                            "state": "sent",
                            "created_text": _bn_datetime_display(
                                entry.get("created_text") or ""),
                            "platform_key": str(r.get("platform_key") or
                                                str(r.get("account_id") or "").split(":", 1)[0])})
    return out


def _schedule_duplicate_skip(video, account_id, since_epoch):
    """SCHEDULE_FIXES_V1: at send time, has this exact video already
    gone to this account AFTER the post was scheduled (or after the
    original attempt a retry belongs to)? A success recorded before
    scheduling was already warned about and explicitly overridden, so
    it does not block. A processing-unknown result after scheduling
    also blocks — it may still publish. Returns the history hit or
    None; the caller skips that account with an honest note instead
    of silently double-posting."""
    if not video or not account_id:
        return None
    since = _safe_float(since_epoch, 0.0)
    for entry in _post_history():
        if entry.get("video") != video:
            continue
        for r in entry.get("results") or []:
            if not isinstance(r, dict):
                continue
            if str(r.get("account_id") or "") != str(account_id):
                continue
            # RETRY_MERGE_V1: a retry success merged into an old entry
            # counts at its real send time, not the entry's birth.
            _when = max(_safe_float(entry.get("created_at"), 0.0),
                        _safe_float(r.get("updated_at"), 0.0))
            if _when <= since:
                continue
            state = _result_state(r)
            if state in ("sent", "processing_unknown"):
                return {"label": r.get("label") or r.get("platform") or "",
                        "platform": r.get("platform") or "",
                        "url": r.get("url"), "state": state,
                        "created_text": _bn_datetime_display(
                            entry.get("created_text") or "")}
    return None


def _post_history_delete(entry_ids):
    """HISTORY_ALL_V1: delete history entries by id (record only —
    the posted video on the platform is untouched). Returns count."""
    wanted = {str(x) for x in (entry_ids or []) if str(x)}
    if not wanted:
        return 0
    with _SOCIAL_PRO_LOCK:
        data = _social_pro_load(_POST_HISTORY_FILE, "posts")
        before = len(data["posts"])
        data["posts"] = [e for e in data["posts"]
                         if not (isinstance(e, dict)
                                 and str(e.get("id")) in wanted)]
        removed = before - len(data["posts"])
        if removed:
            _social_pro_save(_POST_HISTORY_FILE, data)
    return removed


def _history_result_stats(entry, result, cache_entries):
    """Cached views/likes/comments for one result, or (None, reason).
    Never invents a number: TikTok/Telegram have no such API here."""
    platform = str(result.get("platform_key") or "")
    if result.get("state") != "sent":
        return None, ""
    if platform == "tiktok":
        return None, "TikTok draft-এর views API-তে পাওয়া যায় না"
    if platform not in ("facebook", "youtube", "instagram"):
        return None, "এই প্ল্যাটফর্মের API থেকে views আনা যায় না"
    key = str(result.get("account_id") or "") + "|" + str(result.get("url") or "")
    cached = cache_entries.get(key) or {}
    stats = cached.get("stats") if isinstance(cached.get("stats"), dict) else None
    if stats and any(v is not None for v in stats.values()):
        out = {k: _insights_number(stats.get(k))
               for k in ("views", "likes", "comments")}
        return out, (str(cached.get("error") or "")
                     if out["views"] is None else "")
    if cached.get("error"):
        return None, str(cached["error"])
    return None, "এখনো ফলাফল আনা হয়নি — উপরে ‘ফলাফল আপডেট করুন’ চাপুন"

def _post_history_retry(entry_id, confirm_processing=False):
    """Explicit retry of a history entry's FAILED accounts only, via
    the scheduled-send path (claim-before-send, background thread).
    SCHEDULE_FIXES_V1: sent / skipped-duplicate accounts are never
    resent, and a processing-unknown account is blocked until donal
    confirms he checked the platform (blind retry could duplicate).
    Returns (ok, message)."""
    entry = next((e for e in _post_history() if str(e.get("id")) == str(entry_id)), None)
    if not entry:
        return False, "হিস্ট্রির পোস্টটি পাওয়া যায়নি।"
    results = entry.get("results") if isinstance(entry.get("results"), list) else []
    failed_ids = _retry_account_ids(results, confirm_processing)
    processing_ids = _processing_account_ids(results)
    if not failed_ids:
        if processing_ids and not confirm_processing:
            return False, ("⚠️ এই পোস্টটি প্ল্যাটফর্মে প্রসেস হচ্ছে কিনা নিশ্চিত নয় — "
                           "আগে প্ল্যাটফর্মে গিয়ে দেখুন পোস্টটি গেছে কিনা। না দেখে আবার "
                           "পাঠালে দুইবার পোস্ট হয়ে যেতে পারে। প্ল্যাটফর্মে না গিয়ে থাকলে "
                           "“প্ল্যাটফর্মে দেখেছি, পোস্ট যায়নি” টিক দিয়ে আবার পাঠান।")
        return False, "এই পোস্টে ব্যর্থ কোনো অ্যাকাউন্ট নেই — আবার পাঠানোর দরকার নেই।"
    video = str(entry.get("video") or "")
    if not video or not (OUT / video).is_file():
        return False, "ভিডিও ফাইল পাওয়া যায়নি: " + video
    caption = str(entry.get("caption") or "")
    fields = entry.get("fields") if isinstance(entry.get("fields"), dict) else {}
    fields = dict(fields)
    if not fields:
        fields = _social_prefill_fields(caption, "")
    labels = {}
    for aid in failed_ids:
        acct = _social_account(aid)
        labels[aid] = str(acct.get("label") if acct else aid)
    thumb_source = str(entry.get("thumb_source") or "frame")
    if thumb_source not in ("frame", "photo", "upload", "framepick"):
        thumb_source = "frame"
    post = _schedule_create(
        video, failed_ids, caption, fields, thumb_source,
        _safe_int(entry.get("cover_ms"), 0),
        str(entry.get("product_photo_url") or ""), time.time(),
        account_labels=labels, first_comment=entry.get("first_comment"),
        duplicate_since=_safe_float(entry.get("created_at"), 0.0) or None,
        history_entry_id=str(entry.get("id") or ""))
    ok, message = _schedule_send_now(post["id"],
                                     confirm_processing=confirm_processing)
    if ok:
        message = ("শুধু ব্যর্থ অ্যাকাউন্টে আবার পাঠানো শুরু হয়েছে: "
                   + ", ".join(labels.values())
                   + " — যেগুলো আগেই পোস্ট হয়েছে সেগুলোতে আবার যাবে না। "
                   + "ফলাফল এই একই পোস্টের কার্ডেই বদলে যাবে — আলাদা নতুন "
                   + "এন্ট্রি হবে না। কিছুক্ষণ পর রিফ্রেশ করে দেখুন।")
        if processing_ids and not confirm_processing:
            message += (" প্রসেস-অনিশ্চিত অ্যাকাউন্টে পাঠানো হয়নি — আগে প্ল্যাটফর্মে "
                        "দেখে নিন।")
    return ok, message


def _post_history_fb_verify(entry_id, account_id=""):
    """FB_PUBLISH_VERIFY_V1 rescue: re-check one Facebook history
    result against Meta. Ready+unpublished publishes the SAME video
    in place (no re-upload, no duplicate); the history entry (and
    its scheduled post, when linked) is updated to the proven state.
    Also covers older entries marked "sent" before verification
    existed — exactly donal's stuck post. Returns (ok, message)."""
    entry = next((e for e in _post_history()
                  if str(e.get("id")) == str(entry_id)), None)
    if not entry:
        return False, "হিস্ট্রির পোস্টটি পাওয়া যায়নি।"
    results = entry.get("results") if isinstance(entry.get("results"), list) else []
    target = None
    for r in results:
        if not isinstance(r, dict):
            continue
        key = str(r.get("platform_key") or
                  str(r.get("account_id") or "").split(":", 1)[0])
        if key != "facebook":
            continue
        if account_id and str(r.get("account_id") or "") != str(account_id):
            continue
        if _result_state(r) not in ("sent", "processing_unknown"):
            continue
        target = r
        break
    if target is None:
        return False, "এই পোস্টে যাচাই করার মতো Facebook ফলাফল নেই।"
    acct = _social_account(str(target.get("account_id") or ""))
    if not acct:
        return False, ("Facebook অ্যাকাউন্টটি পাওয়া যায়নি — আবার Connect "
                       "করে তারপর যাচাই করুন।")
    data = _social_load()
    token, err = _social_access_token(acct, data)
    if err:
        return False, "অবস্থা যাচাই করা যায়নি: " + str(err)
    remote_id = _social_result_remote_id(
        "facebook", target.get("url"), target.get("remote_id"))
    if not remote_id:
        return False, ("ভিডিওর ID সংরক্ষিত নেই, তাই অবস্থা যাচাই করা "
                       "যায়নি।")
    # Shorter bounded wait than a fresh publish: this is a re-check,
    # and an unpublished video gets its in-place publish attempt
    # inside the verify loop.
    state, url, verify_err, verify_note = \
        _social_facebook_verify_published(token, remote_id, attempts=13)
    updated = dict(target)
    updated.update({"ok": state == "sent", "state": state, "url": url,
                    "remote_id": remote_id,
                    "error": _social_clean_log(verify_err) if verify_err else None})
    old_note = str(target.get("note") or "")
    if state == "sent" and "বানানো" in old_note and not verify_note:
        # The fallback-link label is stale once a real permalink is in.
        old_note = " ".join(s for s in old_note.split("। ")
                            if "বানানো" not in s).strip()
    notes = [n for n in (old_note, verify_note) if n]
    updated["note"] = " ".join(notes) or None
    fc_message = ""
    if state == "sent":
        fc_cfg = entry.get("first_comment") \
            if isinstance(entry.get("first_comment"), dict) else {}
        fc_state = target.get("first_comment") \
            if isinstance(target.get("first_comment"), dict) else {}
        if fc_cfg.get("enabled") and fc_state.get("status") == "deferred":
            fc_result = _social_first_comment(acct, updated, fc_cfg, data)
            updated["first_comment"] = fc_result
            fc_message = str(fc_result.get("message") or "")
            if fc_message:
                updated["note"] = ((str(updated["note"]) + " ")
                                   if updated.get("note") else "") + fc_message
    # Persist into history (reload under the lock; network work above
    # stayed outside it).
    with _SOCIAL_PRO_LOCK:
        hist = _social_pro_load(_POST_HISTORY_FILE, "posts")
        for e in hist["posts"]:
            if not isinstance(e, dict) or str(e.get("id")) != str(entry_id):
                continue
            rows = e.get("results") if isinstance(e.get("results"), list) else []
            for i, r in enumerate(rows):
                if isinstance(r, dict) and str(r.get("account_id") or "") == \
                        str(target.get("account_id") or ""):
                    rows[i] = updated
                    break
            e["results"] = rows
            e["ok_count"] = sum(1 for r in rows if _result_state(r) == "sent")
            e["fail_count"] = sum(1 for r in rows if _result_state(r) == "failed")
            e["skipped_count"] = sum(
                1 for r in rows if _result_state(r) == "skipped_duplicate")
            e["unknown_count"] = sum(
                1 for r in rows if _result_state(r) == "processing_unknown")
            break
        _social_pro_save(_POST_HISTORY_FILE, hist)
    # Keep the linked scheduled post in step, when there is one.
    scheduled_id = str(entry.get("scheduled_post_id") or "")
    if scheduled_id:
        try:
            with _SCHEDULE_LOCK:
                sched = _schedule_load()
                for post in sched.get("posts", []):
                    if not isinstance(post, dict) or \
                            str(post.get("id") or "") != scheduled_id:
                        continue
                    rows = post.get("results") \
                        if isinstance(post.get("results"), list) else []
                    for i, r in enumerate(rows):
                        if isinstance(r, dict) and \
                                str(r.get("account_id") or "") == \
                                str(target.get("account_id") or ""):
                            rows[i] = updated
                            break
                    post["results"] = rows
                    status, final_error = _schedule_status(rows, None)
                    post["status"] = status
                    post["error"] = final_error
                    _schedule_save(sched)
                    break
        except Exception:
            pass
    label = str(target.get("label") or "Facebook Page")
    if state == "sent":
        message = ("✅ যাচাই হয়েছে — “" + label + "”-এর ভিডিওটি এখন "
                   "Facebook Page-এ প্রকাশিত। আবার আপলোড করা হয়নি।")
        if fc_message:
            message += " " + fc_message
        return True, message
    if state == "failed":
        return False, ("✕ যাচাইয়ে দেখা গেছে Facebook ভিডিওটি প্রকাশ করতে "
                       "পারেনি — হিস্ট্রিতে ব্যর্থ হিসেবে চিহ্নিত করা হয়েছে। "
                       + str(verify_err or ""))
    return False, ("⚠️ এখনো নিশ্চিত নয় — " + str(verify_err or
                   "Facebook এখনো প্রসেস করছে।"))


# THUMB_CHANGE_V1 (2026-12-23, donal: "post kora video er thamnel
# change korar option daw"): change the thumbnail of an ALREADY
# POSTED Facebook video from History. Source choices mirror the post
# page: product photo / picked frame / own upload. Sets it via
# POST /{video-id}/thumbnails (is_preferred=true) and verifies via
# the thumbnails list — honest wording either way. TikTok and
# Instagram have no API to change a posted video's cover; the
# History page says so instead of offering a dead button.
def _post_history_fb_thumbnail(entry_id, account_id="", source="photo",
                               cover_ms=0, upload=None, platform="facebook"):
    """Change one posted video's thumbnail (Facebook or YouTube — the
    two platforms whose API allows it). Returns (ok, msg)."""
    entry = next((e for e in _post_history()
                  if str(e.get("id")) == str(entry_id)), None)
    if not entry:
        return False, "হিস্ট্রির পোস্টটি পাওয়া যায়নি।"
    results = entry.get("results") if isinstance(entry.get("results"), list) else []
    target = None
    for r in results:
        if not isinstance(r, dict):
            continue
        key = str(r.get("platform_key") or
                  str(r.get("account_id") or "").split(":", 1)[0])
        if key != platform:
            continue
        if account_id and str(r.get("account_id") or "") != str(account_id):
            continue
        if _result_state(r) not in ("sent", "processing_unknown"):
            continue
        target = r
        break
    if target is None:
        return False, ("এই পোস্টে থাম্বনেইল বদলানোর মতো প্রকাশিত "
                       + platform + " ভিডিও নেই।")
    acct = _social_account(str(target.get("account_id") or ""))
    if not acct:
        return False, ("অ্যাকাউন্টটি পাওয়া যায়নি — আবার Connect "
                       "করে তারপর চেষ্টা করুন।")
    remote_id = _social_result_remote_id(
        platform, target.get("url"), target.get("remote_id"))
    if not remote_id:
        return False, "ভিডিওর ID সংরক্ষিত নেই, তাই থাম্বনেইল বদলানো যায়নি।"
    source = str(source or "photo").strip()
    if source not in ("photo", "framepick", "upload"):
        return False, "থাম্বনেইলের ধরন বাছুন — প্রোডাক্টের ছবি, ভিডিওর ফ্রেম, বা নিজের ছবি।"
    thumb_path, delete_after = None, False
    try:
        if source == "photo":
            thumb_path, dl_err = _social_download_product_photo(
                str(entry.get("product_photo_url") or ""))
            if thumb_path is None:
                return False, ("প্রোডাক্টের ছবি আনা যায়নি (" + str(dl_err or "")
                               + ") — থাম্বনেইল বদলানো হয়নি। অন্য ধরন বেছে চেষ্টা করুন।")
            delete_after = True
        elif source == "framepick":
            video = str(entry.get("video") or "")
            video_path = OUT / video
            if not video or Path(video).name != video or not video_path.is_file():
                return False, ("ভিডিও ফাইল পাওয়া যায়নি (" + video
                               + ") — ফ্রেম থেকে থাম্বনেইল বানানো যাবে না। "
                               "প্রোডাক্টের ছবি বা নিজের ছবি বাছুন।")
            cover_ms = max(0, _safe_int(cover_ms, 0))
            dur = _social_video_info(video_path).get("duration")
            if dur:
                cover_ms = min(cover_ms, max(0, int(dur * 1000) - 100))
            thumb_path = _social_frame_at(video_path, cover_ms)
            if thumb_path is None:
                return False, ("বাছা ফ্রেম আনা যায়নি — থাম্বনেইল বদলানো হয়নি। "
                               "অন্য সেকেন্ড বেছে চেষ্টা করুন।")
        else:  # upload
            thumb_path, up_err = _social_save_thumbnail(upload)
            if up_err:
                return False, up_err + " থাম্বনেইল বদলানো হয়নি।"
            if thumb_path is None:
                return False, "নিজের ছবি বেছে ফাইলটি দিন — থাম্বনেইল বদলানো হয়নি।"
            delete_after = True
        data = _social_load()
        token, err = _social_access_token(acct, data)
        if err:
            return False, "থাম্বনেইল বদলানো যায়নি: " + str(err)
        if platform == "youtube":
            ok, terr = _social_youtube_thumbnail(token, remote_id, thumb_path)
            note = ("থাম্বনেইল বদলানো হয়েছে (YouTube গ্রহণ করেছে)।"
                    if ok else "থাম্বনেইল বদলানো যায়নি: " + str(terr or ""))
        else:
            ok, terr = _social_facebook_thumbnail(token, remote_id, thumb_path)
            note = _social_facebook_thumbnail_note(token, remote_id, ok, terr)
    finally:
        if delete_after and thumb_path is not None:
            try:
                Path(thumb_path).unlink()
            except OSError:
                pass
    label = str(target.get("label") or "Facebook Page")
    # Persist the honest note + chosen source on the history entry.
    with _SOCIAL_PRO_LOCK:
        hist = _social_pro_load(_POST_HISTORY_FILE, "posts")
        for e in hist["posts"]:
            if not isinstance(e, dict) or str(e.get("id")) != str(entry_id):
                continue
            rows = e.get("results") if isinstance(e.get("results"), list) else []
            for r in rows:
                if isinstance(r, dict) and str(r.get("account_id") or "") == \
                        str(target.get("account_id") or ""):
                    r["note"] = note
                    break
            e["thumb_source"] = source
            if source == "framepick":
                e["cover_ms"] = cover_ms
            break
        _social_pro_save(_POST_HISTORY_FILE, hist)
    if ok and ("যাচাই করা" in note or platform == "youtube"):
        return True, ("✅ “" + label + "”-এর পোস্ট করা ভিডিওর থাম্বনেইল "
                      "বদলানো হয়েছে। দেখতে একটু সময় লাগতে পারে।")
    if ok:
        return True, ("থাম্বনেইল পাঠানো হয়েছে “" + label + "”-এর ভিডিওতে, "
                      "কিন্তু Facebook যাচাইয়ে এখনো দেখা যাচ্ছে না — "
                      "কিছুক্ষণ পর Page-এ দেখে নিন।")
    return False, "✕ থাম্বনেইল বদলানো যায়নি: " + str(terr or note)


# SOCIAL_ADVANCED_POST_V1 (2026-12-19): advanced post composer.
# Drafts + insights cache are local user data (chmod 600, gitignored,
# no tokens). Insights are only ever provider-returned numbers; when a
# platform/permission cannot supply them the UI says so honestly.
_POST_DRAFTS_FILE = _ADMIN_ROOT / ".post_drafts.json"
_POST_INSIGHTS_FILE = _ADMIN_ROOT / ".post_insights_cache.json"
_POST_DRAFT_MAX = 20
_POST_DRAFT_FIELDS = ("yt_title", "yt_description", "yt_tags", "tt_title", "tt_mode",
                      "ig_caption", "fb_description", "tg_caption")


def _post_draft_sanitize(payload):
    payload = payload if isinstance(payload, dict) else {}
    fields_in = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}
    fields = {key: str(fields_in.get(key) or "")[:6000]
              for key in _POST_DRAFT_FIELDS}
    accounts = payload.get("accounts") if isinstance(payload.get("accounts"), list) else []
    try:
        cover_ms = max(0, int(payload.get("cover_ms") or 0))
    except (TypeError, ValueError):
        cover_ms = 0
    thumb_source = str(payload.get("thumb_source") or "frame")
    if thumb_source not in ("frame", "photo", "upload", "framepick"):
        thumb_source = "frame"
    post_mode = str(payload.get("post_mode") or "now")
    if post_mode not in ("now", "schedule"):
        post_mode = "now"
    return {
        "video": str(payload.get("video") or "")[:160],
        "caption": str(payload.get("caption") or "")[:5000],
        "accounts": [str(a)[:160] for a in accounts if str(a).strip()][:30],
        "fields": fields,
        "thumb_source": thumb_source,
        "cover_ms": cover_ms,
        "post_mode": post_mode,
        "schedule_at": str(payload.get("schedule_at") or "")[:32],
        "first_comment_enabled": bool(payload.get("first_comment_enabled")),
        "first_comment_text": str(payload.get("first_comment_text") or "")[:1000],
    }


def _post_drafts():
    rows = [d for d in _social_pro_load(_POST_DRAFTS_FILE, "drafts")["drafts"]
            if isinstance(d, dict) and d.get("id")]
    return sorted(rows, key=lambda d: float(d.get("updated_at") or 0),
                  reverse=True)


def _post_draft_save(payload, draft_id=""):
    clean = _post_draft_sanitize(payload)
    if not (clean["video"] or clean["caption"].strip() or clean["accounts"]):
        return None, "ড্রাফটে সংরক্ষণের মতো কিছু নেই।"
    with _SOCIAL_PRO_LOCK:
        data = _social_pro_load(_POST_DRAFTS_FILE, "drafts")
        draft = None
        if draft_id:
            draft = next((d for d in data["drafts"]
                          if isinstance(d, dict)
                          and str(d.get("id")) == str(draft_id)), None)
        if draft is None:
            draft = {"id": uuid.uuid4().hex, "created_at": time.time()}
            data["drafts"].append(draft)
        draft.update(clean)
        draft["updated_at"] = time.time()
        data["drafts"] = sorted(
            [d for d in data["drafts"] if isinstance(d, dict)],
            key=lambda d: float(d.get("updated_at") or 0))[-_POST_DRAFT_MAX:]
        _social_pro_save(_POST_DRAFTS_FILE, data)
        saved = dict(draft)
        saved["updated_text"] = _bn_datetime_display(
            _social_datetime_text(saved.get("updated_at")))
        saved["updated_display"] = saved["updated_text"]
        return saved, None


def _post_draft_delete(draft_id):
    with _SOCIAL_PRO_LOCK:
        data = _social_pro_load(_POST_DRAFTS_FILE, "drafts")
        before = len(data["drafts"])
        data["drafts"] = [d for d in data["drafts"]
                          if not (isinstance(d, dict)
                                  and str(d.get("id")) == str(draft_id))]
        if len(data["drafts"]) == before:
            return False, "ড্রাফটটি পাওয়া যায়নি।"
        _social_pro_save(_POST_DRAFTS_FILE, data)
    return True, "ড্রাফট মুছে ফেলা হয়েছে।"


def _post_draft(draft_id):
    return next((d for d in _post_drafts()
                 if str(d.get("id")) == str(draft_id or "")), None)


def _post_draft_display(drafts=None):
    titles = {v["name"]: str(v.get("title") or "")
              for v in _social_finished_videos()}
    public = {a["id"]: a for a in _social_public_accounts()}
    out = []
    for draft in (drafts if drafts is not None else _post_drafts()):
        row = dict(draft)
        caption = str(row.get("caption") or "").strip()
        row["title"] = (titles.get(str(row.get("video") or ""))
                        or (caption.splitlines()[0][:70] if caption else "")
                        or "নামহীন ড্রাফট")
        row["updated_display"] = _bn_datetime_display(
            _social_datetime_text(row.get("updated_at")))
        row["updated_text"] = row["updated_display"]
        row["accounts_display"] = [
            public[aid] for aid in row.get("accounts") or [] if aid in public]
        row["account_chips"] = [
            public[aid] for aid in row.get("accounts") or [] if aid in public]
        out.append(row)
    return out


def _hashtag_suggestions(title="", caption="", templates=None):
    """Deterministic suggestions from the product's own words, saved
    hashtag sets and a small shop set. No invented offer claims."""
    text = " ".join([str(title or ""), str(caption or "")]).lower()
    out, seen = [], set()

    def add(raw):
        tag = str(raw or "").strip().lstrip("#")
        tag = re.sub(r"[^\w\u0980-\u09FF]", "", tag, flags=re.UNICODE)
        if len(tag) < 2 or len(tag) > 40:
            return
        key = tag.lower()
        if key not in seen:
            seen.add(key)
            out.append("#" + tag)

    keyword_tags = (
        (("chopper", "চপার", "kitchen", "রান্নাঘর", "food", "খাবার"),
         ("রান্নাঘর", "kitchenhacks", "foodchopper")),
        (("rechargeable", "রিচার্জেবল", "electric", "ইলেকট্রিক"),
         ("rechargeable", "gadgetbd")),
        (("light", "লাইট", "led", "sensor", "সেন্সর"),
         ("ledlight", "sensorlight", "gadgetbd")),
        (("bag", "ব্যাগ", "sealer", "সিলার"), ("bagsealer", "kitchenhacks")),
        (("lunch", "লাঞ্চ", "box", "বক্স"), ("lunchbox", "kitchenhacks")),
        (("clean", "পরিষ্কার", "wash", "ধোয়া"), ("easyclean", "homehacks")),
    )
    for needles, tags in keyword_tags:
        if any(n in text for n in needles):
            for tag in tags:
                add(tag)
    stop = {"the", "and", "for", "with", "this", "that", "from", "your",
            "মাত্র", "টাকা", "অর্ডার", "করুন", "দিয়ে", "জন্য", "একটি",
            "এই", "আর", "খুব", "সহজ", "দেখুন"}
    for word in re.findall(r"[A-Za-z][A-Za-z0-9]{2,}|\u0980-\u09FF{3,}", text):
        if word.lower() not in stop:
            add(word)
        if len(out) >= 8:
            break
    for tpl in (templates if templates is not None else _caption_templates()):
        for tag in re.findall(r"#([^\s#]+)", str((tpl or {}).get("hashtags") or "")):
            add(tag)
    for tag in ("goince", "onlineshoppingbd", "cashondelivery", "ঢাকা",
                "bangladesh", "ক্যাশঅনডেলিভারি"):
        add(tag)
    return out[:12]


def _first_comment_clean(enabled, text):
    return {"enabled": bool(enabled),
            "text": str(text or "").strip()[:1000]}


def _social_result_remote_id(platform, url, remote_id=""):
    if remote_id:
        return str(remote_id)
    text = str(url or "")
    if platform == "facebook":
        m = re.search(r"facebook\.com/(?:reel/|watch/?\?v=|video\.php\?v=|[^/?#]+/(?:videos|posts)/)([A-Za-z0-9_-]{5,})", text)
        return m.group(1) if m else ""
    if platform == "youtube":
        m = re.search(r"(?:[?&]v=|youtu\.be/|/shorts/)([A-Za-z0-9_-]{6,})", text)
        return m.group(1) if m else ""
    if platform == "telegram":
        m = re.search(r"t\.me/[^/]+/(\d+)", text)
        return m.group(1) if m else ""
    return ""


def _social_first_comment(acct, result, first_comment, data):
    """Post the order-link first comment after a successful publish.
    Facebook + Telegram are supported; other platforms get an honest
    unsupported note. Returns a status dict; never raises and never
    changes the publish outcome."""
    cfg = _first_comment_clean((first_comment or {}).get("enabled"),
                               (first_comment or {}).get("text"))
    if not cfg["enabled"]:
        return {"status": "off", "message": ""}
    if not cfg["text"]:
        return {"status": "skipped",
                "message": "প্রথম কমেন্ট চালু ছিল, কিন্তু লিংক/লেখা দেওয়া হয়নি।"}
    if _result_state(result or {}) == "processing_unknown":
        # FB_PUBLISH_VERIFY_V1: never comment on a possibly
        # unpublished object. The comment is deferred honestly; the
        # history rescue posts it once publish is confirmed.
        return {"status": "deferred",
                "message": "প্রথম কমেন্ট এখনো বসানো হয়নি — পোস্ট প্রকাশ "
                           "নিশ্চিত হলে হিস্ট্রি থেকে “অবস্থা যাচাই করুন” "
                           "চাপলেই কমেন্টটি বসবে।"}
    platform = str((acct or {}).get("platform") or "")
    remote_id = _social_result_remote_id(
        platform, (result or {}).get("url"), (result or {}).get("remote_id"))
    try:
        if platform == "facebook":
            if not remote_id:
                return {"status": "failed",
                        "message": "প্রথম কমেন্ট বসানো যায়নি: পোস্টের ID পাওয়া যায়নি।"}
            token, err = _social_access_token(acct, data)
            if err:
                return {"status": "failed",
                        "message": "প্রথম কমেন্ট বসানো যায়নি (পোস্ট হয়ে গেছে): " + str(err)}
            resp = requests.post(
                _social_graph_base() + "/" + remote_id + "/comments",
                data={"message": cfg["text"], "access_token": token},
                timeout=60)
            body = _social_http_ok(resp)
            if resp.status_code != 200 or not body.get("id"):
                return {"status": "failed",
                        "message": "প্রথম কমেন্ট বসানো যায়নি (পোস্ট হয়ে গেছে): " +
                        _social_error_text(body, f"HTTP {resp.status_code}")}
            comment_id = str(body["id"])
            pin = requests.post(
                _social_graph_base() + "/" + comment_id,
                data={"is_pinned": "true", "access_token": token},
                timeout=60)
            pin_body = _social_http_ok(pin)
            if pin.status_code == 200 and not isinstance(pin_body.get("error"), dict):
                return {"status": "pinned", "comment_id": comment_id,
                        "message": "প্রথম কমেন্টে অর্ডার লিংক বসিয়ে পিন করা হয়েছে।"}
            return {"status": "posted", "comment_id": comment_id,
                    "message": "প্রথম কমেন্টে অর্ডার লিংক বসানো হয়েছে; পিন করা যায়নি: " +
                    _social_error_text(pin_body, f"HTTP {pin.status_code}")}
        if platform == "telegram":
            bot_token = str(acct.get("bot_token") or acct.get("access_token") or "")
            chat_id = str((acct.get("extra") or {}).get("chat_id") or "")
            if not bot_token or not chat_id or not remote_id:
                return {"status": "failed",
                        "message": "প্রথম কমেন্ট বসানো যায়নি: Telegram message ID পাওয়া যায়নি।"}
            resp = requests.post(
                "https://api.telegram.org/bot" + bot_token + "/sendMessage",
                data={"chat_id": chat_id, "text": cfg["text"],
                      "reply_to_message_id": remote_id}, timeout=60)
            body = _social_http_ok(resp)
            result_body = body.get("result") if isinstance(body.get("result"), dict) else {}
            if resp.status_code != 200 or not result_body.get("message_id"):
                return {"status": "failed",
                        "message": "প্রথম কমেন্ট বসানো যায়নি (পোস্ট হয়ে গেছে): " +
                        _social_error_text(body, f"HTTP {resp.status_code}")}
            comment_id = str(result_body["message_id"])
            pin = requests.post(
                "https://api.telegram.org/bot" + bot_token + "/pinChatMessage",
                data={"chat_id": chat_id, "message_id": comment_id},
                timeout=60)
            if pin.status_code == 200 and _social_http_ok(pin).get("ok"):
                return {"status": "pinned", "comment_id": comment_id,
                        "message": "প্রথম কমেন্টে অর্ডার লিংক বসিয়ে পিন করা হয়েছে।"}
            return {"status": "posted", "comment_id": comment_id,
                    "message": "প্রথম কমেন্টে অর্ডার লিংক বসানো হয়েছে; পিন করা যায়নি।"}
    except Exception as exc:
        return {"status": "failed",
                "message": "প্রথম কমেন্ট বসানো যায়নি (পোস্ট হয়ে গেছে): " +
                _social_clean_log(str(exc))[:240]}
    return {"status": "unsupported",
            "message": "এই প্ল্যাটফর্মে API দিয়ে প্রথম কমেন্ট বসানো যায় না।"}


def _insights_cache():
    data = _admin_read_json(_POST_INSIGHTS_FILE, {})
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("entries"), dict):
        data["entries"] = {}
    return data


def _insights_save(data):
    _social_pro_save(_POST_INSIGHTS_FILE, data)


def _insights_number(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _insights_parse_facebook(insights_body, object_body):
    stats = {"views": None, "likes": None, "comments": None, "shares": None}
    for row in (insights_body or {}).get("data") or []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "")
        values = row.get("values") if isinstance(row.get("values"), list) else []
        value = values[-1].get("value") if values and isinstance(values[-1], dict) else None
        if isinstance(value, dict):
            value = sum(v for v in (_insights_number(x) for x in value.values())
                        if v is not None)
        number = _insights_number(value)
        if number is None:
            continue
        if name in ("total_video_views", "post_video_views", "video_views", "blue_reels_play_count", "fb_reels_total_plays", "post_media_view"):
            stats["views"] = number
        elif "reaction" in name or "like" in name:
            stats["likes"] = number
        elif "comment" in name:
            stats["comments"] = number
        elif "share" in name:
            stats["shares"] = number
    obj = object_body if isinstance(object_body, dict) else {}
    for key, field in (("likes", "likes"), ("comments", "comments")):
        node = obj.get(field) if isinstance(obj.get(field), dict) else {}
        summary = node.get("summary") if isinstance(node.get("summary"), dict) else {}
        number = _insights_number(summary.get("total_count"))
        if number is not None:
            stats[key] = number
    shares = obj.get("shares") if isinstance(obj.get("shares"), dict) else {}
    number = _insights_number(shares.get("count"))
    if number is not None:
        stats["shares"] = number
    return stats


def _insights_parse_youtube(body):
    items = (body or {}).get("items") if isinstance(body, dict) else []
    stats = ((items[0].get("statistics") or {}) if items and isinstance(items[0], dict)
             else {})
    return {"views": _insights_number(stats.get("viewCount")),
            "likes": _insights_number(stats.get("likeCount")),
            "comments": _insights_number(stats.get("commentCount")),
            "shares": None}


def _insights_parse_instagram(body):
    stats = {"views": None, "likes": None, "comments": None, "shares": None}
    mapping = {"views": "views", "plays": "views", "reach": "views",
               "likes": "likes", "comments": "comments", "shares": "shares"}
    for row in (body or {}).get("data") or []:
        if not isinstance(row, dict):
            continue
        key = mapping.get(str(row.get("name") or ""))
        values = row.get("values") if isinstance(row.get("values"), list) else []
        value = values[-1].get("value") if values and isinstance(values[-1], dict) else None
        number = _insights_number(value)
        if key and number is not None:
            stats[key] = number
    return stats


def _insights_fetch_one(acct, result, data):
    platform = str((acct or {}).get("platform") or
                   (result or {}).get("platform_key") or "")
    remote_id = _social_result_remote_id(
        platform, (result or {}).get("url"), (result or {}).get("remote_id"))
    if platform not in ("facebook", "youtube", "instagram"):
        return None, "এই প্ল্যাটফর্মের API থেকে ভিউ/লাইক/কমেন্ট আনা যায় না।"
    if not remote_id:
        return None, "পোস্টের ID সংরক্ষিত নেই, তাই ফলাফল আনা যায়নি।"
    token, err = _social_access_token(acct, data)
    if err:
        return None, str(err)
    try:
        if platform == "facebook":
            stats = {"views": None, "likes": None, "comments": None, "shares": None}
            errors = []
            # FB_VIEWS_FIX_V2: code 1 on total_video_views for reels.
            # Try each path alone: reel play metrics, bare
            # video_insights totals, then post-level insights.
            attempts = [
                ("/video_insights", {"metric": "total_video_views", "period": "lifetime"}),
                ("/video_insights", {"metric": "blue_reels_play_count", "period": "lifetime"}),
                ("/video_insights", {"metric": "fb_reels_total_plays", "period": "lifetime"}),
                ("/video_insights", {}),
                ("/insights", {"metric": "post_video_views"}),
                ("/insights", {"metric": "post_media_view"}),
            ]
            for suffix, extra in attempts:
                params = dict(extra); params["access_token"] = token
                resp = requests.get(_social_graph_base() + "/" + remote_id + suffix, params=params, timeout=45)
                body = _social_http_ok(resp)
                parsed = _insights_parse_facebook(body, {})
                if parsed["views"] is not None:
                    stats["views"] = parsed["views"]; break
                if isinstance(body, dict) and body.get("error"):
                    label = extra.get("metric") or "video_insights"
                    errors.append(label + ": " + _social_error_text(body, ""))
            obj_resp = requests.get(_social_graph_base() + "/" + remote_id, params={"fields": "likes.summary(true),comments.summary(true),shares", "access_token": token}, timeout=45)
            obj = _social_http_ok(obj_resp)
            for k, v in _insights_parse_facebook({}, obj).items():
                if v is not None: stats[k] = v
            if stats["views"] is None:
                reason = " | ".join(e for e in errors if e)[:400]
                msg = ("Facebook views পাওয়া যায়নি" + (": " + reason if reason else " — read_insights অনুমতি লাগতে পারে।"))
                if all(v is None for v in stats.values()): return None, msg
                return stats, msg
            return stats, ""
        if platform == "youtube":
            resp = requests.get(
                "https://www.googleapis.com/youtube/v3/videos",
                params={"part": "statistics", "id": remote_id},
                headers={"Authorization": "Bearer " + token}, timeout=45)
            body = _social_http_ok(resp)
            stats = _insights_parse_youtube(body)
            if resp.status_code != 200 or all(v is None for v in stats.values()):
                return None, _social_error_text(
                    body, "YouTube থেকে ফলাফল পাওয়া যায়নি।")
            return stats, ""
        resp = requests.get(
            _social_graph_base() + "/" + remote_id + "/insights",
            params={"metric": "views,likes,comments,shares",
                    "access_token": token}, timeout=45)
        body = _social_http_ok(resp)
        stats = _insights_parse_instagram(body)
        if resp.status_code != 200 or all(v is None for v in stats.values()):
            return None, _social_error_text(
                body, "Instagram থেকে ফলাফল পাওয়া যায়নি — insights অনুমতি লাগতে পারে।")
        return stats, ""
    except Exception as exc:
        return None, "ফলাফল আনতে সংযোগ ব্যর্থ: " + _social_clean_log(str(exc))[:240]


_INSIGHTS_AUTO_LOCK = threading.Lock()
_INSIGHTS_AUTO_RUNNING = {"on": False}


def _insights_maybe_auto_refresh(max_age=6 * 3600):
    """INSIGHTS_FIX_V1: background refresh when cache missing/stale."""
    try:
        updated_at = float(_insights_cache().get("updated_at") or 0)
    except (TypeError, ValueError):
        updated_at = 0
    if updated_at and time.time() - updated_at < max_age:
        return False
    with _INSIGHTS_AUTO_LOCK:
        if _INSIGHTS_AUTO_RUNNING["on"]:
            return False
        _INSIGHTS_AUTO_RUNNING["on"] = True

    def _run():
        try:
            _insights_refresh()
        except Exception:
            pass
        finally:
            with _INSIGHTS_AUTO_LOCK:
                _INSIGHTS_AUTO_RUNNING["on"] = False
    threading.Thread(target=_run, daemon=True).start()
    return True


def _insights_refresh(limit=30):
    """Refresh cached stats for recent successful history posts.
    Returns (updated, unavailable, message). Never invents a number."""
    data = _social_load()
    cache = _insights_cache()
    entries = cache["entries"]
    updated = unavailable = seen = 0
    titles = {v["name"]: str(v.get("title") or "")
              for v in _social_finished_videos()}
    for entry in _post_history():
        for result in entry.get("results") or []:
            if seen >= limit:
                break
            if not result.get("ok"):
                continue
            seen += 1
            account_id = str(result.get("account_id") or "")
            url = str(result.get("url") or "")
            key = account_id + "|" + url
            acct = _social_account(account_id)
            if not acct:
                stats, error = None, "অ্যাকাউন্টটি আর যুক্ত নেই।"
            else:
                stats, error = _insights_fetch_one(acct, result, data)
            entries[key] = {
                "account_id": account_id,
                "platform": str(result.get("platform_key") or
                                (acct or {}).get("platform") or ""),
                "label": str(result.get("label") or ""),
                "url": url,
                "remote_id": _social_result_remote_id(
                    str(result.get("platform_key") or ""), url,
                    result.get("remote_id")),
                "video": str(entry.get("video") or ""),
                "title": titles.get(str(entry.get("video") or ""), ""),
                "created_at": float(entry.get("created_at") or 0),
                "stats": stats,
                "error": (("তথ্য পাওয়া যায়নি: " + _social_clean_log(error))
                          if error else ""),
                "fetched_at": time.time(),
            }
            if stats:
                updated += 1
            else:
                unavailable += 1
        if seen >= limit:
            break
    cache["updated_at"] = time.time()
    _insights_save(cache)
    if not seen:
        message = "ফলাফল দেখার মতো সফল পোস্ট এখনো হিস্ট্রিতে নেই।"
    elif updated:
        message = "%sটি পোস্টের ফলাফল আপডেট হয়েছে।" % _bn_digits(updated)
        if unavailable:
            message += " %sটির তথ্য পাওয়া যায়নি।" % _bn_digits(unavailable)
    else:
        message = "কোনো পোস্টের ফলাফল পাওয়া যায়নি — প্ল্যাটফর্মের অনুমতি বা পোস্ট ID দেখুন।"
    return updated, unavailable, message


def _advanced_epoch(now=None):
    if now is None:
        return time.time()
    if hasattr(now, "timestamp"):
        return float(now.timestamp())
    return float(now)


def _insights_summary(now=None):
    now = _advanced_epoch(now)
    cache = _insights_cache()
    entries = [e for e in cache.get("entries", {}).values()
               if isinstance(e, dict)]
    known = [e for e in entries if isinstance(e.get("stats"), dict)
             and any(v is not None for v in e["stats"].values())]
    totals = {key: None for key in ("views", "likes", "comments", "shares")}
    for entry in known:
        for key in totals:
            value = _insights_number((entry.get("stats") or {}).get(key))
            if value is not None:
                totals[key] = (totals[key] or 0) + value
    today = _sched_dt.datetime.fromtimestamp(now, tz=_SCHEDULED_TZ).date()
    daily = []
    for offset in range(6, -1, -1):
        day = today - _sched_dt.timedelta(days=offset)
        views = None
        for entry in known:
            created = float(entry.get("created_at") or 0)
            if not created:
                continue
            entry_day = _sched_dt.datetime.fromtimestamp(
                created, tz=_SCHEDULED_TZ).date()
            if entry_day == day:
                value = _insights_number((entry.get("stats") or {}).get("views"))
                if value is not None:
                    views = (views or 0) + value
        daily.append({"label": _BANGLA_WEEKDAYS[day.weekday()],
                      "date_text": "%s %s" % (_bn_digits(day.day),
                                              _BN_MONTHS[day.month - 1]),
                      "views": views,
                      "views_bn": _bn_digits(views) if views is not None else "—",
                      "height": 4, "percent": 4})
    max_views = max([d["views"] or 0 for d in daily] or [0])
    for row in daily:
        if max_views and row["views"] is not None:
            row["height"] = max(6, round(row["views"] * 100 / max_views))
            row["percent"] = row["height"]
    recent = []
    public = {a["id"]: a for a in _social_public_accounts()}
    finished = _social_finished_videos()
    titles = {v["name"]: str(v.get("title") or "") for v in finished}
    thumbs = {v["name"]: str(v.get("product_image_url") or "")
              for v in finished}
    for entry in _post_history()[:12]:
        for result in entry.get("results") or []:
            if not result.get("ok"):
                continue
            key = str(result.get("account_id") or "") + "|" + str(result.get("url") or "")
            cached = cache.get("entries", {}).get(key) or {}
            stats = cached.get("stats") if isinstance(cached.get("stats"), dict) else {}
            acct = public.get(str(result.get("account_id") or "")) or {}
            recent.append({
                "title": titles.get(str(entry.get("video") or "")) or
                         str(entry.get("video") or "ভিডিও"),
                "video": str(entry.get("video") or ""),
                "platform": str(result.get("platform_key") or ""),
                "platform_label": str(result.get("platform") or ""),
                "label": str(result.get("label") or ""),
                "picture_url": acct.get("picture_url", ""),
                "url": result.get("url"),
                "created_at": float(entry.get("created_at") or 0),
                "created_display": _bn_datetime_display(entry.get("created_text")),
                "created_text": _bn_datetime_display(entry.get("created_text")),
                "thumb": thumbs.get(str(entry.get("video") or ""), ""),
                "stats": ({"views": _insights_number(stats.get("views")),
                           "likes": _insights_number(stats.get("likes")),
                           "comments": _insights_number(stats.get("comments"))}
                          if stats else None),
                "views": _insights_number(stats.get("views")),
                "likes": _insights_number(stats.get("likes")),
                "comments": _insights_number(stats.get("comments")),
                "error": str(cached.get("error") or ""),
                "best": False,
            })
            if len(recent) >= 8:
                break
        if len(recent) >= 8:
            break
    best_views = max([r["views"] or 0 for r in recent] or [0])
    if best_views:
        for row in recent:
            if row["views"] == best_views:
                row["best"] = True
                break
    return {
        "has_data": bool(known),
        "totals": totals,
        "totals_bn": {k: (_bn_digits(v) if v is not None else "—")
                      for k, v in totals.items()},
        "daily": daily,
        "recent": recent,
        "best": next((r for r in recent if r.get("best")), None),
        "updated_at": cache.get("updated_at"),
        "updated_text": (_bn_datetime_display(
            _social_datetime_text(cache.get("updated_at")))
            if cache.get("updated_at") else ""),
        "updated_display": (_bn_datetime_display(
            _social_datetime_text(cache.get("updated_at")))
            if cache.get("updated_at") else ""),
        "known_count": len(known),
    }


def _best_time_suggestion(now=None):
    now = _advanced_epoch(now)
    hours = list(range(9, 24))
    activity = [18, 28, 42, 38, 45, 52, 60, 68, 76, 84, 90, 96, 100, 72, 42]
    source = "general"
    weighted = {hour: 0 for hour in hours}
    points = 0
    for entry in _insights_cache().get("entries", {}).values():
        if not isinstance(entry, dict):
            continue
        views = _insights_number((entry.get("stats") or {}).get("views"))
        created = float(entry.get("created_at") or 0)
        if views is None or views <= 0 or not created:
            continue
        hour = _sched_dt.datetime.fromtimestamp(created, tz=_SCHEDULED_TZ).hour
        if hour in weighted:
            weighted[hour] += views
            points += 1
    if points >= 3 and max(weighted.values() or [0]) > 0:
        peak_value = max(weighted.values())
        activity = [max(4, round(weighted[h] * 100 / peak_value))
                    for h in hours]
        source = "history"
    peak_hour = hours[activity.index(max(activity))]
    chart = []
    for hour, value in zip(hours, activity):
        chart.append({"hour": hour, "value": value,
                      "label": _bn_time_text(hour, 0),
                      "short_label": _bn_digits(hour % 12 or 12),
                      "peak": hour == peak_hour})
    now_dt = _sched_dt.datetime.fromtimestamp(now, tz=_SCHEDULED_TZ)
    slots = []

    def add_slot(dt, note):
        if dt.timestamp() <= now:
            dt += _sched_dt.timedelta(days=1)
        slots.append({
            "value": dt.strftime("%Y-%m-%dT%H:%M"),
            "label": "%s, %s" % (_schedule_day_label(dt.timestamp(), now),
                                 _bn_time_text(dt.hour, dt.minute)),
            "note": note,
        })

    add_slot(now_dt.replace(hour=peak_hour, minute=0, second=0, microsecond=0),
             "সবচেয়ে ভালো" if source == "history" else "সাধারণ পরামর্শ")
    tomorrow = now_dt + _sched_dt.timedelta(days=1)
    add_slot(tomorrow.replace(hour=max(9, peak_hour - 1), minute=30,
                              second=0, microsecond=0), "ভালো")
    friday = now_dt + _sched_dt.timedelta(
        days=(4 - now_dt.weekday()) % 7)
    add_slot(friday.replace(hour=min(23, peak_hour), minute=30,
                            second=0, microsecond=0), "ছুটির দিন")
    return {
        "source": source,
        "source_text": ("আপনার পোস্টের ফলাফল থেকে হিসাব করা"
                        if source == "history" else
                        "সাধারণ পরামর্শ: রাত ৮–১০টা — নিজের পোস্টের ফলাফল জমলে হিসাব বদলাবে"),
        "peak_hour": peak_hour,
        "peak_label": _bn_time_text(peak_hour, 0),
        "chart": chart,
        "bars": [{"hour": row["hour"], "percent": row["value"],
                  "label": row["label"], "peak": row["peak"]}
                 for row in chart],
        "slots": slots,
    }


def _post_calendar(now=None):
    now = _advanced_epoch(now)
    today = _sched_dt.datetime.fromtimestamp(now, tz=_SCHEDULED_TZ).date()
    posts = [p for p in _schedule_load().get("posts", [])
             if isinstance(p, dict) and p.get("status") == "scheduled"]
    public = {a["id"]: a for a in _social_public_accounts()}
    finished = _social_finished_videos()
    titles = {v["name"]: str(v.get("title") or "") for v in finished}
    thumbs = {v["name"]: str(v.get("product_image_url") or "")
              for v in finished}
    days = []
    for offset in range(7):
        day = today + _sched_dt.timedelta(days=offset)
        rows = []
        for post in sorted(posts, key=lambda p: float(p.get("scheduled_at") or 0)):
            when = _sched_dt.datetime.fromtimestamp(
                float(post.get("scheduled_at") or 0), tz=_SCHEDULED_TZ)
            if when.date() != day:
                continue
            stored = post.get("account_labels") \
                if isinstance(post.get("account_labels"), dict) else {}
            chips = []
            for aid in post.get("account_ids") or []:
                acct = public.get(aid)
                if acct:
                    chips.append(acct)
                else:
                    chips.append({
                        "id": aid, "label": stored.get(aid) or aid,
                        "platform": str(aid).split(":", 1)[0]
                        if ":" in str(aid) else "",
                        "picture_url": ""})
            rows.append({
                "id": str(post.get("id") or ""),
                "video": str(post.get("video") or ""),
                "title": titles.get(str(post.get("video") or "")) or
                         str(post.get("video") or "ভিডিও"),
                "time_text": _bn_time_text(when.hour, when.minute),
                "thumb": str(post.get("product_photo_url") or
                             thumbs.get(str(post.get("video") or ""), "")),
                "accounts": chips,
            })
        days.append({
            "date": day.isoformat(),
            "weekday": _BANGLA_WEEKDAYS[day.weekday()],
            "day_label": _schedule_day_label(
                _sched_dt.datetime(day.year, day.month, day.day, 12,
                                   tzinfo=_SCHEDULED_TZ).timestamp(), now),
            "date_text": "%s %s" % (_bn_digits(day.day),
                                    _BN_MONTHS[day.month - 1]),
            "today": offset == 0,
            "posts": rows,
            "add_url": "/admin/social/post?schedule_date=" + day.isoformat(),
        })
    return days



# -- Scheduled posting (in-app only) -------------------------------------
# SOCIAL_SCHEDULE_V1 (2026-12-03): a video can be scheduled for a date +
# time (Asia/Dhaka). The schedule lives ONLY in this app — it is NOT
# the platform's own scheduled post (Facebook/YouTube native scheduling
# is never used). A background thread inside this same Flask process
# wakes every 60 seconds and sends due posts through the exact same
# _social_publish_one() code path as "post now". Honest limits:
# - the app (and the PC) must be RUNNING at the scheduled time; if it
#   was off, the post goes out as soon as the app starts again, marked
#   "late" (দেরিতে পাঠানো) — never silently dropped;
# - a post is claimed (status -> "sending") BEFORE any upload starts,
#   so the scheduler tick and a manual "send now" can never both send
#   it; a crash mid-send leaves status "sending", which the next tick
#   turns into "failed" with an explicit "check the platform first"
#   note — a retry is always explicit, never automatic;
# - tokens are NEVER stored here: posts reference saved accounts by id
#   only, so a removed/disconnected account fails with a clear Bengali
#   message naming the account, and the post stays failed (not deleted).
# Storage: .scheduled_posts.json (chmod 600, gitignored, like
# .social_accounts.json). An uploaded thumbnail is copied to
# .scheduled_thumbs/<id>.<ext> at schedule time (the request's temp
# file would be gone by send time); frame/photo thumbnails are resolved
# again at send time, exactly like "post now".
from zoneinfo import ZoneInfo as _sched_ZoneInfo
import datetime as _sched_dt

_SCHEDULED_FILE = _ADMIN_ROOT / ".scheduled_posts.json"
_SCHEDULED_THUMB_DIR = _ADMIN_ROOT / ".scheduled_thumbs"
_SCHEDULED_TZ = _sched_ZoneInfo("Asia/Dhaka")
_SCHEDULE_LATE_AFTER = 300      # >5 min past due when claimed -> late
_SCHEDULE_STUCK_AFTER = 1800    # "sending" older than 30 min -> failed (uncertain)
_SCHEDULE_MAX_AHEAD_DAYS = 365
_SCHEDULE_TICK_SECONDS = 60
_SCHEDULE_OVERDUE_GAP_SECONDS = 180  # overdue burst spacing: 3 minutes
# SCHEDULE_FIXES_V1: app off for days -> overdue posts are spaced
# 3 minutes apart instead of firing back-to-back; never dropped.
_SCHEDULE_LOCK = threading.Lock()
_SCHEDULE_WORKER_STARTED = False


def _schedule_load():
    data = _admin_read_json(_SCHEDULED_FILE, {})
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("posts"), list):
        data["posts"] = []
    # FULL_SWEEP_V1: old/partial records must never crash the page.
    posts = []
    for post in data["posts"]:
        if not isinstance(post, dict):
            continue
        post.setdefault("id", "")
        post.setdefault("status", "scheduled")
        post.setdefault("video", "")
        post.setdefault("caption", "")
        post.setdefault("title", "")
        post.setdefault("note", "")
        post.setdefault("error", "")
        try:
            post["scheduled_at"] = float(post.get("scheduled_at") or 0)
        except (TypeError, ValueError):
            post["scheduled_at"] = 0
        if not post.get("scheduled_at_text"):
            post["scheduled_at_text"] = _schedule_dhaka_text(
                post.get("scheduled_at"))
        posts.append(post)
    data["posts"] = posts
    return data


def _schedule_save(data):
    tmp = _SCHEDULED_FILE.with_suffix(".tmp")
    tmp.write_text(_admin_json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _admin_os.chmod(tmp, 0o600)
    tmp.replace(_SCHEDULED_FILE)


def _schedule_update(post_id, changes):
    """Apply changes to one stored post (under the schedule lock).
    Returns the updated post dict, or None when not found."""
    with _SCHEDULE_LOCK:
        data = _schedule_load()
        for post in data.get("posts", []):
            if isinstance(post, dict) and str(post.get("id") or "") == str(post_id or ""):
                post.update(changes)
                _schedule_save(data)
                return post
    return None


def _schedule_parse_dhaka(value):
    """'YYYY-MM-DDTHH:MM' (the browser datetime-local value, the user's
    own Dhaka time) -> (epoch_utc, error_or_None)."""
    text = str(value or "").strip()
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})", text)
    if not m:
        return None, "সময় সঠিকভাবে দিন (তারিখ ও সময়)।"
    try:
        year, month, day, hour, minute = (int(x) for x in m.groups())
        dt = _sched_dt.datetime(year, month, day, hour, minute, tzinfo=_SCHEDULED_TZ)
        epoch = dt.timestamp()
    except ValueError:
        return None, "সময় সঠিক নয় — তারিখ ও সময় আবার দেখুন।"
    now = time.time()
    if epoch <= now:
        return None, "অতীতের সময়ে সময়সূচি করা যাবে না — ভবিষ্যতের সময় দিন।"
    if epoch > now + _SCHEDULE_MAX_AHEAD_DAYS * 86400:
        return None, "সর্বোচ্চ %d দিন পরের সময় দেওয়া যাবে।" % _SCHEDULE_MAX_AHEAD_DAYS
    return epoch, None


def _schedule_dhaka_text(epoch):
    """Epoch -> 'YYYY-MM-DD HH:MM' in Asia/Dhaka, for display."""
    try:
        dt = _sched_dt.datetime.fromtimestamp(float(epoch), tz=_SCHEDULED_TZ)
        return dt.strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _schedule_create(video, account_ids, caption, fields, thumb_source, cover_ms,
                     product_photo_url, scheduled_at, thumb_file_path=None, post_id=None,
                     account_labels=None, first_comment=None, duplicate_since=None,
                     history_entry_id=""):
    """Store a new scheduled post. NEVER stores a token — account ids
    only. The accounts' display labels are stored too, so a post still
    names its accounts even if one is removed before send time.
    duplicate_since: send-time duplicate check ignores successes
    recorded at/before this moment (they were warned about and
    overridden at creation); defaults to creation time. A history
    retry passes the original attempt time. Returns the stored post."""
    now = time.time()
    if isinstance(account_ids, str):
        account_ids = [account_ids]
    fc = first_comment if isinstance(first_comment, dict) else {}
    thumb_source = str(thumb_source or "frame")
    if thumb_source not in ("frame", "photo", "upload", "framepick"):
        thumb_source = "frame"
    post = {
        "id": str(post_id or uuid.uuid4().hex),
        "video": str(video or ""),
        "account_ids": [str(a) for a in (account_ids or []) if str(a or "").strip()],
        "account_labels": dict(account_labels) if isinstance(account_labels, dict) else {},
        "caption": str(caption or ""),
        "fields": dict(fields) if isinstance(fields, dict) else {},
        "thumb_source": thumb_source,
        "cover_ms": _safe_int(cover_ms, 0),
        "product_photo_url": str(product_photo_url or ""),
        "thumb_file": str(thumb_file_path or ""),
        "scheduled_at": _safe_float(scheduled_at, now),
        "scheduled_at_text": _schedule_dhaka_text(scheduled_at),
        "status": "scheduled",
        "late": False,
        "attempt": 0,
        "created_at": now,
        "duplicate_since": (_safe_float(duplicate_since, 0.0) or now),
        # RETRY_MERGE_V1: the history entry this send belongs to.
        # Empty on a first send (its entry is created then and the id
        # stored back); set on a retry so the outcome merges into
        # that same entry instead of creating a second one.
        "history_entry_id": str(history_entry_id or ""),
        "retry_only_ids": [],
        "uncertain": False,
        "confirm_processing": False,
        "claimed_at": None,
        "sent_at": None,
        "results": [],
        "error": "",
        "note": "",
        "first_comment": _first_comment_clean(
            fc.get("enabled"), fc.get("text")),
    }
    with _SCHEDULE_LOCK:
        data = _schedule_load()
        data["posts"].append(post)
        _schedule_save(data)
    return post


def _schedule_store_upload_thumb(post_id, temp_path):
    """Copy a validated upload thumbnail into .scheduled_thumbs so it
    survives until send time. Returns the stored path (str) or ''."""
    try:
        src = Path(str(temp_path))
        if not src.is_file():
            return ""
        ext = src.suffix.lower()
        if ext not in (".jpg", ".jpeg", ".png"):
            return ""
        _SCHEDULED_THUMB_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(_SCHEDULED_THUMB_DIR, 0o700)
        except OSError:
            pass
        dest = _SCHEDULED_THUMB_DIR / (str(post_id) + ext)
        shutil.copyfile(src, dest)
        os.chmod(dest, 0o600)
        return str(dest)
    except OSError:
        return ""


def _social_meta_for_post(fields, thumb_path, cover_ms, thumb_source,
                          caption="", product_title=""):
    """Per-platform field dict for _social_publish_one — the same shape
    the post page builds for 'post now'. Used by both paths so a
    scheduled post sends exactly what 'post now' would have sent.
    SCHEDULE_FIXES_V1: tolerant of an old stored post whose fields are
    missing keys (or missing entirely) — caption defaults fill in
    instead of a KeyError crash with no history record."""
    defaults = _social_prefill_fields(str(caption or ""),
                                      str(product_title or ""))
    clean = {}
    stored = fields if isinstance(fields, dict) else {}
    for key, default in defaults.items():
        value = stored.get(key)
        if isinstance(value, str):
            clean[key] = value
        elif isinstance(value, (int, float)):
            clean[key] = str(value)
        else:
            clean[key] = default
    return {
        "youtube": {"title": clean["yt_title"],
                    "description": clean["yt_description"],
                    "tags": _social_parse_tags(clean["yt_tags"]),
                    "thumbnail_path": thumb_path},
        "tiktok": {"title": clean["tt_title"],
                   "mode": "direct" if clean.get("tt_mode") == "direct" else "draft",
                   # SOCIAL_FRAMEPICK_V1: the picked frame's timestamp is
                   # the TikTok cover; None for the other sources.
                   "cover_ms": _safe_int(cover_ms, 0)
                   if thumb_source == "framepick" else None},
        "instagram": {"caption": clean["ig_caption"]},
        "facebook": {"description": clean["fb_description"],
                     # SOCIAL_FB_THUMB_V1: the picked thumbnail
                     # (framepick / product photo / upload) rides to
                     # Facebook as the `thumb` part; None means the
                     # default first frame.
                     "thumbnail_path": thumb_path},
        "telegram": {"caption": clean["tg_caption"]},
    }


def _schedule_validate(post, product_title=""):
    """Re-run the post page's validation on a stored post, at send
    time. Returns (error_or_None, normalized_fields) — the caller
    MUST send the normalized fields (SCHEDULE_FIXES_V1: the old code
    discarded them and read stored keys directly, so an old post
    missing a key crashed the send with no history record). Missing
    fields fall back to caption defaults; real limit breaches still
    fail honestly."""
    post = post if isinstance(post, dict) else {}
    caption = post.get("caption")
    caption = caption if isinstance(caption, str) else str(caption or "")
    fields, field_error = _social_fields_from_form(
        post.get("fields") if isinstance(post.get("fields"), dict) else {},
        caption, product_title)
    video = str(post.get("video") or "")
    if not video or Path(video).name != video or not video.startswith("product_ad_") \
            or not video.endswith(".mp4"):
        return "ভিডিও ফাইল পাওয়া যায়নি: " + video, fields
    if not (OUT / video).is_file():
        return "ভিডিও ফাইল পাওয়া যায়নি: " + video, fields
    account_ids = post.get("account_ids")
    if isinstance(account_ids, str):
        account_ids = [account_ids]
    if not account_ids:
        return "কোনো অ্যাকাউন্ট নির্বাচন করা নেই।", fields
    if len(caption) > 5000:
        return "Caption ৫০০০ অক্ষরের বেশি হতে পারবে না।", fields
    if field_error:
        return field_error, fields
    return None, fields


def _schedule_resolve_thumb(post, video_path):
    """Resolve the thumbnail EXACTLY like 'post now' does, at send
    time (SCHEDULE_FIXES_V1 alignment). Returns
    (thumb_path_or_None, note, delete_after):
    - first frame choice: NO thumbnail is sent — the platform picks
      the video's first frame itself (same as post-now);
    - product photo: the downloaded photo, or on failure NO
      thumbnail with an honest note (same as post-now);
    - upload: the stored file, or on a missing file NO thumbnail
      with an honest note;
    - framepick: the picked frame, or on failure the extracted first
      frame with a note (same as post-now).
    delete_after is True only for a downloaded product photo (a temp
    file the caller owns); the frame cache and the stored upload
    thumbnail must NOT be deleted."""
    post = post if isinstance(post, dict) else {}
    source = str(post.get("thumb_source") or "frame")
    if source == "upload":
        stored = str(post.get("thumb_file") or "")
        if stored and Path(stored).is_file():
            return Path(stored), "", False
        return None, ("আপলোড করা থাম্বনেইল পাওয়া যায়নি — থাম্বনেইল পাঠানো হবে না, "
                      "প্ল্যাটফর্ম ভিডিওর প্রথম ফ্রেম নেবে।"), False
    if source == "photo":
        thumb_path, dl_err = _social_download_product_photo(
            str(post.get("product_photo_url") or ""))
        if thumb_path is not None:
            return thumb_path, "", True
        return None, ("প্রোডাক্টের ছবি আনা যায়নি (" + str(dl_err or "")
                      + ") — থাম্বনেইল পাঠানো হবে না, প্ল্যাটফর্ম ভিডিওর "
                      "প্রথম ফ্রেম নেবে।"), False
    if source == "framepick":
        thumb_path = _social_frame_at(video_path, _safe_int(post.get("cover_ms"), 0))
        if thumb_path is not None:
            return thumb_path, "", False
        return _social_frame_path(video_path), \
            "বাছা ফ্রেম আনা যায়নি — ভিডিওর প্রথম ফ্রেম ব্যবহার হবে।", False
    return None, "", False


def _schedule_status(results, error):
    """Final (status, error_text) from merged per-account results."""
    if error:
        return "failed", error
    if not results:
        return "failed", "কোনো অ্যাকাউন্টে পাঠানো যায়নি।"
    states = [_result_state(r) for r in results]
    sent = states.count("sent")
    failed = states.count("failed")
    skipped = states.count("skipped_duplicate")
    processing = states.count("processing_unknown")
    if sent == len(results):
        return "sent", ""
    if skipped == len(results):
        return "skipped", ("আগেই পোস্ট করা হয়েছে বলে পাঠানো হয়নি — "
                           "ডুপ্লিকেট এড়ানো হয়েছে।")
    if processing and not sent and not failed:
        return "processing", ("প্ল্যাটফর্মে প্রসেস হচ্ছে — পোস্ট গেছে কিনা "
                              "নিশ্চিত নয়। প্ল্যাটফর্মে দেখে তারপর সিদ্ধান্ত "
                              "নিন; না দেখে আবার পাঠাবেন না।")
    if sent and not failed and not processing:
        return "sent", ""
    if sent:
        text = "%d/%dটি প্ল্যাটফর্মে পোস্ট হয়েছে।" % (sent, len(results))
        if processing:
            text += (" কিছু অ্যাকাউন্টে প্রসেস চলছে কিনা নিশ্চিত নয় — "
                     "প্ল্যাটফর্মে দেখে নিন, না দেখে আবার পাঠাবেন না।")
        return "partial", text
    if len(results) == 1 and failed == 1 and results[0].get("error"):
        return "failed", str(results[0]["error"])
    text = "কোনো প্ল্যাটফর্মেই পোস্ট হয়নি।"
    if processing:
        text += (" কিছু অ্যাকাউন্টে প্রসেস চলছে কিনা নিশ্চিত নয় — "
                 "প্ল্যাটফর্মে দেখে নিন।")
    return "failed", text


def _schedule_send_post(post):
    """Send one claimed post (status must already be 'sending').
    Re-validates (honouring the normalized fields), resolves the
    thumbnail exactly like post-now, skips accounts this video was
    already posted to after scheduling (no silent double-post),
    publishes through _social_publish_one per account, and stores the
    final status + per-account results. A retry (retry_only_ids)
    resends ONLY to the failed accounts and merges the earlier
    successes back in. Never raises, and EVERY outcome — success,
    failure, validation error, crash — lands in history: a first
    send records its entry, a retry merges into that SAME entry
    (RETRY_MERGE_V1, no second entry). Returns the updated post."""
    post = post if isinstance(post, dict) else {}
    post_id = str(post.get("id") or "")
    video = str(post.get("video") or "")
    caption = post.get("caption")
    caption = caption if isinstance(caption, str) else str(caption or "")
    account_ids = post.get("account_ids")
    if isinstance(account_ids, str):
        account_ids = [account_ids]
    account_ids = [str(a) for a in (account_ids or []) if str(a or "").strip()]
    retry_only = post.get("retry_only_ids")
    retry_only = [str(a) for a in retry_only if str(a or "").strip()] \
        if isinstance(retry_only, list) else []
    send_ids = [a for a in retry_only if a in account_ids] or list(account_ids)
    previous = [r for r in (post.get("results") or [])
                if isinstance(r, dict)] \
        if isinstance(post.get("results"), list) else []
    attempt_results = []
    note = ""
    error = None
    fields = {}
    try:
        data = _social_load()
        video_path = OUT / video
        product_title = ""
        match = next((v for v in _social_finished_videos()
                      if v["name"] == video), None)
        if match:
            product_title = match.get("title", "")
        error, fields = _schedule_validate(post, product_title)
        if not error:
            thumb_path, note, delete_after = _schedule_resolve_thumb(post, video_path)
            try:
                meta = _social_meta_for_post(
                    fields, thumb_path, _safe_int(post.get("cover_ms"), 0),
                    str(post.get("thumb_source") or "frame"),
                    caption=caption, product_title=product_title)
                stored_labels = post.get("account_labels") \
                    if isinstance(post.get("account_labels"), dict) else {}
                since = _safe_float(post.get("duplicate_since"), 0.0) \
                    or _safe_float(post.get("created_at"), 0.0)
                fc = post.get("first_comment") \
                    if isinstance(post.get("first_comment"), dict) else {}
                for account_id in send_ids:
                    acct = _social_account(account_id)
                    if acct:
                        label = str(acct.get("label") or account_id)
                    else:
                        label = str(stored_labels.get(account_id) or account_id)
                    platform_key = str(acct.get("platform") or "") if acct else ""
                    platform_label = _SOCIAL_PLATFORMS.get(
                        platform_key, {}).get("label", "")
                    if not acct:
                        attempt_results.append({
                            "account_id": account_id,
                            "platform_key": platform_key,
                            "platform": platform_label, "label": label,
                            "ok": False, "state": "failed", "url": None,
                            "note": None,
                            "error": "অ্যাকাউন্ট পাওয়া যায়নি (“" + label +
                                     "”) — আবার Connect করুন।"})
                        continue
                    dup = _schedule_duplicate_skip(video, account_id, since)
                    if dup and dup["state"] == "processing_unknown" \
                            and post.get("confirm_processing"):
                        # Donal checked the platform and confirmed the
                        # earlier post did not go — this explicit retry
                        # may proceed. A recorded SUCCESS still skips.
                        dup = None
                    if dup:
                        if dup["state"] == "processing_unknown":
                            dup_note = ("আগের পোস্টটি এই অ্যাকাউন্টে প্রসেস হচ্ছে "
                                        "কিনা নিশ্চিত নয় — ডুপ্লিকেট এড়াতে "
                                        "পাঠানো হয়নি। প্ল্যাটফর্মে দেখে নিন।")
                        else:
                            dup_note = ("এই ভিডিওটি আগেই এই অ্যাকাউন্টে পোস্ট করা "
                                        "হয়েছে"
                                        + (" (" + dup["created_text"] + ")"
                                           if dup["created_text"] else "")
                                        + " — ডুপ্লিকেট এড়াতে পাঠানো হয়নি।")
                        attempt_results.append({
                            "account_id": account_id,
                            "platform_key": platform_key,
                            "platform": platform_label, "label": label,
                            "ok": False, "state": "skipped_duplicate",
                            "url": dup.get("url"), "note": dup_note,
                            "error": None})
                        continue
                    ok, url, err, pub_note, state = _social_publish_one(
                        acct, video_path, caption, data, meta.get(platform_key))
                    result = {"account_id": account_id,
                              "platform_key": platform_key,
                              "platform": platform_label, "label": label,
                              "ok": bool(ok), "state": state, "url": url,
                              "note": pub_note,
                              "remote_id": _social_result_remote_id(
                                  platform_key, url),
                              "error": _social_clean_log(err) if err else None}
                    if (ok or state == "processing_unknown") and fc.get("enabled"):
                        fc_result = _social_first_comment(acct, result, fc, data)
                        result["first_comment"] = fc_result
                        if fc_result.get("message"):
                            result["note"] = ((str(pub_note) + " ")
                                              if pub_note else "") \
                                + fc_result["message"]
                    attempt_results.append(result)
            finally:
                if delete_after and thumb_path:
                    try:
                        Path(thumb_path).unlink()
                    except OSError:
                        pass
    except Exception as exc:
        # A crash inside the send itself (not a provider error) must
        # never lose the post or its history record.
        error = "পাঠাতে গিয়ে সমস্যা: " + _social_clean_log(str(exc))[:200]
    # Merge: accounts not resent keep their earlier result, so a
    # partial retry that fixes the failed account reads as fully sent
    # and the earlier success link is never lost.
    by_id = {str(r.get("account_id") or ""): r for r in previous}
    for r in attempt_results:
        by_id[str(r.get("account_id") or "")] = r
    merged = [by_id[a] for a in account_ids if a in by_id]
    for r in attempt_results:
        if r not in merged:
            merged.append(r)
    status, final_error = _schedule_status(merged, error)
    late_note = ""
    if post.get("late"):
        late_note = "দেরিতে পাঠানো হয়েছে (শিডিউল করা সময় পার হয়ে গিয়েছিল)।"
    history_note = " ".join(x for x in (note, late_note) if x)
    changes = {"status": status, "results": merged, "error": final_error,
               "sent_at": time.time(), "note": note,
               "retry_only_ids": [], "uncertain": False,
               "confirm_processing": False}
    updated = _schedule_update(post_id, changes)
    # RETRY_MERGE_V1: a retry (history_entry_id set) merges into the
    # SAME entry — failed becomes posted in place, no new entry. A
    # first send records its entry and stores the id back on the
    # scheduled post, so its own later retry merges too. If the
    # entry was deleted meanwhile, fall back to a fresh record so
    # the outcome is never lost.
    _entry_id = str(post.get("history_entry_id") or "")
    if not _entry_id and post_id and previous:
        # Older scheduled posts (before RETRY_MERGE_V1) carry no entry
        # id — find the entry their first send recorded, by the
        # scheduled_post_id stamped on it, and merge there.
        _found = next((e for e in _post_history()
                       if str(e.get("scheduled_post_id") or "") == post_id),
                      None)
        if _found:
            _entry_id = str(_found.get("id") or "")
    _merged_entry = _post_history_merge(
        _entry_id, attempt_results,
        error=final_error if error else "", note=history_note,
        scheduled_post_id=post_id) if _entry_id else None
    if _merged_entry is None:
        _entry = _post_history_record(
            video, caption, attempt_results,
            source="scheduled",
            fields=fields if fields else (
                post.get("fields") if isinstance(post.get("fields"), dict) else {}),
            thumb_source=str(post.get("thumb_source") or "frame"),
            cover_ms=_safe_int(post.get("cover_ms"), 0),
            product_photo_url=str(post.get("product_photo_url") or ""),
            scheduled_post_id=post_id,
            error=final_error if error else "",
            first_comment=post.get("first_comment"),
            note=history_note)
        if _entry and post_id:
            _schedule_update(post_id,
                             {"history_entry_id": str(_entry.get("id") or "")})
    return updated or {**post, **changes}


def _schedule_tick(now=None):
    """One scheduler pass: recover stuck sends, claim due posts, send
    them. Safe to call from the worker thread or a test. Returns the
    list of posts that were sent in this pass.

    SCHEDULE_FIXES_V1 late burst: when the app was off and several
    posts are overdue, only the earliest goes now; the rest are
    spaced _SCHEDULE_OVERDUE_GAP_SECONDS (3 minutes) apart, stay
    scheduled, are marked late with an honest note, and are never
    dropped. Posts that merely came due together (app running) still
    go together as donal scheduled them."""
    now = float(now if now is not None else time.time())
    # 1. Recover sends interrupted by a crash / app stop. They are NOT
    #    retried automatically: the provider may already have the
    #    video, so the user must check the platform first and confirm
    #    before a retry (uncertain flag blocks a blind retry).
    recovered = []
    with _SCHEDULE_LOCK:
        data = _schedule_load()
        changed = False
        for post in data.get("posts", []):
            if not isinstance(post, dict):
                continue
            if post.get("status") == "sending" and post.get("claimed_at"):
                stuck_for = now - _safe_float(post.get("claimed_at"), now)
                if stuck_for > _SCHEDULE_STUCK_AFTER:
                    post["status"] = "failed"
                    post["uncertain"] = True
                    post["error"] = ("পাঠানোর সময় অ্যাপ বন্ধ হয়ে গিয়েছিল বা আটকে গিয়েছিল — "
                                     "প্ল্যাটফর্মে পোস্ট গেছে কিনা যাচাই করে তারপর Retry চাপুন।")
                    post["sent_at"] = now
                    changed = True
                    recovered.append(dict(post))
        if changed:
            _schedule_save(data)
    for post in recovered:
        # RETRY_MERGE_V1: same rule — merge into the entry this post
        # already belongs to; only record fresh when there is none.
        _eid = str(post.get("history_entry_id") or "")
        _res = post.get("results") if isinstance(post.get("results"), list) else []
        if not (_eid and _post_history_merge(
                _eid, _res, error=str(post.get("error") or ""),
                scheduled_post_id=str(post.get("id") or ""))):
            _entry = _post_history_record(
                str(post.get("video") or ""), str(post.get("caption") or ""),
                _res,
                source="scheduled",
                fields=post.get("fields") if isinstance(post.get("fields"), dict) else {},
                thumb_source=str(post.get("thumb_source") or "frame"),
                cover_ms=_safe_int(post.get("cover_ms"), 0),
                product_photo_url=str(post.get("product_photo_url") or ""),
                scheduled_post_id=str(post.get("id") or ""),
                error=str(post.get("error") or ""),
                first_comment=post.get("first_comment"))
            if _entry and post.get("id"):
                _schedule_update(str(post["id"]),
                                 {"history_entry_id": str(_entry.get("id") or "")})
    # 2. Claim due posts (status flip under the lock, BEFORE any upload
    #    starts — this is what makes double-send impossible), spacing
    #    an overdue burst instead of firing everything back-to-back.
    claimed = []
    with _SCHEDULE_LOCK:
        data = _schedule_load()
        due = []
        for post in data.get("posts", []):
            if not isinstance(post, dict):
                continue
            if post.get("status") != "scheduled":
                continue
            due_at = _safe_float(post.get("scheduled_at"), 0.0)
            if due_at <= now:
                due.append((due_at, post))
        due.sort(key=lambda item: item[0])
        changed = False
        burst = len(due) > 1 and (now - due[0][0] > _SCHEDULE_LATE_AFTER)
        for index, (due_at, post) in enumerate(due):
            if burst and index > 0:
                new_at = now + _SCHEDULE_OVERDUE_GAP_SECONDS * index
                if not post.get("original_scheduled_at"):
                    post["original_scheduled_at"] = due_at
                    post["original_scheduled_at_text"] = \
                        _schedule_dhaka_text(due_at)
                post["scheduled_at"] = new_at
                post["scheduled_at_text"] = _schedule_dhaka_text(new_at)
                post["late"] = True
                post["note"] = (
                    "অ্যাপ বন্ধ থাকায় দেরি হয়েছে — একসাথে সব পোস্ট না পাঠিয়ে "
                    + _bn_digits(_SCHEDULE_OVERDUE_GAP_SECONDS // 60)
                    + " মিনিট পরপর পাঠানো হবে। এই পোস্টটি দেরিতে পাঠানো হবে "
                    "(আগের সময়: "
                    + str(post.get("original_scheduled_at_text") or "")
                    + "; নতুন সময়: " + post["scheduled_at_text"]
                    + " ঢাকা সময়)।")
                changed = True
                continue
            post["status"] = "sending"
            post["claimed_at"] = now
            post["attempt"] = _safe_int(post.get("attempt"), 0) + 1
            post["late"] = bool(post.get("late")) or \
                bool(now - due_at > _SCHEDULE_LATE_AFTER)
            post["retry_only_ids"] = []
            post["confirm_processing"] = False
            changed = True
            claimed.append(dict(post))
        if changed:
            _schedule_save(data)
    # 3. Send the claimed posts (outside the lock — uploads take
    #    minutes; the claim already protects against double-send).
    sent = []
    for post in claimed:
        sent.append(_schedule_send_post(post))
    return sent


def _schedule_edit_caption(post_id, caption):
    """Edit a scheduled post's caption (not only its time). Per-platform
    fields that still equal the OLD caption follow the new one; fields
    donal customised separately are left alone."""
    caption = str(caption or "")
    if len(caption) > 5000:
        return False, "Caption ৫০০০ অক্ষরের বেশি হতে পারবে না।"
    with _SCHEDULE_LOCK:
        data = _schedule_load()
        for post in data.get("posts", []):
            if isinstance(post, dict) and str(post.get("id") or "") == str(post_id or ""):
                if post.get("status") != "scheduled":
                    return False, "শুধু সময়সূচি করা পোস্টের ক্যাপশন বদলানো যায়।"
                old = str(post.get("caption") or "")
                fields = dict(post.get("fields") or {})
                for key in ("yt_description", "tt_title", "ig_caption",
                            "fb_description", "tg_caption"):
                    if str(fields.get(key) or "") == old:
                        fields[key] = caption
                post["caption"] = caption
                post["fields"] = fields
                _schedule_save(data)
                return True, "ক্যাপশন বদলানো হয়েছে।"
    return False, "পোস্টটি পাওয়া যায়নি।"


def _schedule_delete_done(post_id):
    """Delete a finished scheduled post from the list (sent / partial /
    failed / cancelled / skipped). Upcoming, sending and processing
    posts can never be deleted here — cancel or wait instead, so a
    post can never vanish while it may still publish."""
    with _SCHEDULE_LOCK:
        data = _schedule_load()
        posts = data.get("posts", [])
        for post in posts:
            if isinstance(post, dict) and str(post.get("id") or "") == str(post_id or ""):
                if post.get("status") not in ("sent", "partial", "failed",
                                              "cancelled", "skipped"):
                    return False, "অপেক্ষায় থাকা বা পাঠানো হচ্ছে এমন পোস্ট মোছা যাবে না — আগে বাতিল করুন।"
                posts.remove(post)
                _schedule_save(data)
                return True, "পোস্টটি তালিকা থেকে মোছা হয়েছে।"
    return False, "পোস্টটি পাওয়া যায়নি।"


def _schedule_relative_text(epoch, now=None):
    """'আর কতক্ষণ পরে' in Bangla for a future epoch."""
    now = float(now if now is not None else time.time())
    diff = float(epoch or 0) - now
    if diff <= 0:
        return "সময় হয়ে গেছে"
    mins = int(diff // 60)
    if mins < 1:
        return "আর ১ মিনিটের মধ্যে"
    if mins < 60:
        return "আর %s মিনিট পরে" % _bn_digits(mins)
    hours, rem = divmod(mins, 60)
    if hours < 24:
        return ("আর %s ঘণ্টা %s মিনিট পরে" % (_bn_digits(hours), _bn_digits(rem))
                if rem else "আর %s ঘণ্টা পরে" % _bn_digits(hours))
    days, rem_h = divmod(hours, 24)
    return ("আর %s দিন %s ঘণ্টা পরে" % (_bn_digits(days), _bn_digits(rem_h))
            if rem_h else "আর %s দিন পরে" % _bn_digits(days))


_BANGLA_WEEKDAYS = ("সোমবার", "মঙ্গলবার", "বুধবার", "বৃহস্পতিবার",
                    "শুক্রবার", "শনিবার", "রবিবার")


def _schedule_day_label(epoch, now=None):
    now = float(now if now is not None else time.time())
    day = _sched_dt.datetime.fromtimestamp(float(epoch), tz=_SCHEDULED_TZ).date()
    today = _sched_dt.datetime.fromtimestamp(now, tz=_SCHEDULED_TZ).date()
    delta = (day - today).days
    if delta == 0:
        return "আজ"
    if delta == 1:
        return "আগামীকাল"
    return "%s, %s %s" % (_BANGLA_WEEKDAYS[day.weekday()],
                          _bn_digits(day.day), _BN_MONTHS[day.month - 1])


def _bulk_first_comment(enabled, text, product_url):
    """First comment for one bulk-scheduled video. The remembered
    wording may carry a {link} placeholder (same wording the post
    page remembers); each video gets ITS OWN product link where
    known, otherwise the wording alone. Empty text + known link
    uses the same default wording as the post page."""
    if not enabled:
        return _first_comment_clean(False, "")
    text = str(text or "").strip()[:1000]
    url = str(product_url or "").strip()
    if "{link}" in text:
        text = text.replace("{link}", url)
        text = re.sub(r"[ \t]{2,}", " ", text).strip()
    elif url and url not in text:
        text = (text + " " + url) if text else \
            ("অর্ডার করুন: " + url + " — ক্যাশ অন ডেলিভারি")
    return _first_comment_clean(True, text)


def _schedule_bulk_create(videos, account_ids, caption, template_id,
                          start_date, time_text,
                          first_comment_enabled=False,
                          first_comment_text="", thumb_source="frame",
                          confirm_duplicate=False, tt_mode="draft"):
    """Weekly bulk schedule: up to 7 videos, one per day from
    start_date at time_text (Dhaka). A caption template, when chosen,
    applies to every post. SCHEDULE_FIXES_V1: first-comment wording
    (per-product link where known) and thumbnail choice (first frame
    / product photo) apply to all, per-platform fields are generated
    per video, and a video already posted to a chosen account warns
    first — nothing is created until donal ticks the override.
    Returns (created_posts, error)."""
    videos = [str(v or "").strip() for v in (videos or []) if str(v or "").strip()]
    account_ids = [str(a) for a in (account_ids or []) if str(a).strip()]
    if not videos:
        return [], "কমপক্ষে একটি ভিডিও বাছুন।"
    if len(videos) > 7:
        return [], "একবারে সর্বোচ্চ ৭টি ভিডিও শিডিউল করা যাবে।"
    if not account_ids:
        return [], "কমপক্ষে একটি connected অ্যাকাউন্ট নির্বাচন করুন।"
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", str(start_date or "").strip())
    t = re.fullmatch(r"(\d{2}):(\d{2})", str(time_text or "21:00").strip() or "21:00")
    if not m or not t:
        return [], "শুরুর তারিখ ও সময় সঠিকভাবে দিন।"
    try:
        first = _sched_dt.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                                   int(t.group(1)), int(t.group(2)),
                                   tzinfo=_SCHEDULED_TZ)
    except ValueError:
        return [], "তারিখ বা সময় সঠিক নয়।"
    if first.timestamp() <= time.time():
        return [], "প্রথম পোস্টের সময় অতীতে — ভবিষ্যতের তারিখ/সময় দিন (যেমন আজ রাত ৯টা পার হয়ে গেলে আগামীকাল থেকে শুরু করুন)।"
    for video in videos:
        if Path(video).name != video or not video.startswith("product_ad_") \
                or not video.endswith(".mp4") or not (OUT / video).is_file():
            return [], "ভিডিও ফাইল পাওয়া যায়নি: " + video
    tpl = _caption_template(template_id) if template_id else None
    if template_id and tpl is None:
        return [], "ক্যাপশন টেমপ্লেটটি পাওয়া যায়নি।"
    base_caption = str(caption or "").strip()
    if tpl:
        tpl_text = _caption_template_text(tpl)
        final_caption = (base_caption + "\n\n" + tpl_text) if base_caption else tpl_text
    else:
        final_caption = base_caption
    if len(final_caption) > 5000:
        return [], "Caption ৫০০০ অক্ষরের বেশি হতে পারবে না।"
    thumb_source = str(thumb_source or "frame")
    if thumb_source not in ("frame", "photo"):
        thumb_source = "frame"
    info = {v["name"]: v for v in _social_finished_videos()}
    if not confirm_duplicate:
        warnings = []
        for video in videos:
            for dup in _social_duplicate_posts(video, account_ids):
                title = str(info.get(video, {}).get("title") or video)
                warnings.append(title + " — " + str(dup.get("platform") or "")
                                + " " + str(dup.get("label") or "")
                                + (" (" + dup["created_text"] + ")"
                                   if dup.get("created_text") else ""))
        if warnings:
            return [], ("⚠️ ডুপ্লিকেট পোস্টের সতর্কতা — এই ভিডিও আগেই পোস্ট "
                        "করা হয়েছে: " + "; ".join(warnings)
                        + "। তবুও শিডিউল করতে চাইলে নিচের “তবুও শিডিউল করুন” "
                        "টিক দিয়ে আবার চাপুন।")
    labels = {}
    for aid in account_ids:
        acct = _social_account(aid)
        labels[aid] = str(acct.get("label") if acct else aid)
    created = []
    for i, video in enumerate(videos):
        when = first + _sched_dt.timedelta(days=i)
        row = info.get(video, {})
        fields = _social_prefill_fields(final_caption,
                                        str(row.get("title") or ""))
        fields["tt_mode"] = "direct" if tt_mode == "direct" else "draft"
        created.append(_schedule_create(
            video, account_ids, final_caption, fields, thumb_source, 0,
            str(row.get("product_image_url") or ""), when.timestamp(),
            account_labels=labels,
            first_comment=_bulk_first_comment(
                first_comment_enabled, first_comment_text,
                row.get("product_url"))))
    return created, None


def _schedule_cancel(post_id):
    """Cancel a scheduled post (only while it is still scheduled).
    Returns (ok, message)."""
    with _SCHEDULE_LOCK:
        data = _schedule_load()
        for post in data.get("posts", []):
            if isinstance(post, dict) and str(post.get("id") or "") == str(post_id or ""):
                if post.get("status") != "scheduled":
                    return False, "শুধু সময়সূচি করা পোস্টই বাতিল করা যায়।"
                post["status"] = "cancelled"
                _schedule_save(data)
                return True, "সময়সূচি বাতিল হয়েছে।"
    return False, "পোস্টটি পাওয়া যায়নি।"


def _schedule_edit_time(post_id, value):
    """Change the time of a scheduled post. Returns (ok, message)."""
    epoch, error = _schedule_parse_dhaka(value)
    if error:
        return False, error
    with _SCHEDULE_LOCK:
        data = _schedule_load()
        for post in data.get("posts", []):
            if isinstance(post, dict) and str(post.get("id") or "") == str(post_id):
                if post.get("status") != "scheduled":
                    return False, "শুধু সময়সূচি করা পোস্টের সময় বদলানো যায়।"
                post["scheduled_at"] = epoch
                post["scheduled_at_text"] = _schedule_dhaka_text(epoch)
                _schedule_save(data)
                return True, "সময় বদলানো হয়েছে — নতুন সময়: " + \
                    post["scheduled_at_text"] + " (ঢাকা সময়)।"
    return False, "পোস্টটি পাওয়া যায়নি।"


def _schedule_send_now(post_id, confirm_processing=False):
    """Claim a scheduled/failed/partial post for an immediate manual
    send and run it in a background thread (an upload can take minutes
    — the browser must not wait). SCHEDULE_FIXES_V1: a retry resends
    ONLY to the failed accounts (sent / skipped-duplicate accounts
    are never resent); a processing-unknown or crash-uncertain post
    is blocked until donal confirms he checked the platform.
    Returns (ok, message)."""
    with _SCHEDULE_LOCK:
        data = _schedule_load()
        post = next((p for p in data.get("posts", [])
                     if isinstance(p, dict) and str(p.get("id") or "") == str(post_id or "")), None)
        if not post:
            return False, "পোস্টটি পাওয়া যায়নি।"
        if post.get("status") == "sending":
            return False, "এই পোস্টটি ইতিমধ্যে পাঠানো হচ্ছে।"
        if post.get("status") == "skipped":
            return False, ("এই ভিডিওটি আগেই পোস্ট করা হয়েছে বলে পাঠানো হয়নি — "
                           "আবার পাঠালে ডুপ্লিকেট হবে। সত্যিই আবার পোস্ট করতে "
                           "চাইলে পোস্ট পেজ থেকে নতুন করে পোস্ট করুন।")
        if post.get("status") not in ("scheduled", "failed", "partial",
                                      "processing"):
            return False, "এই অবস্থায় পোস্টটি আর পাঠানো যাবে না।"
        results = post.get("results") if isinstance(post.get("results"), list) else []
        retry_only = []
        retry_labels = []
        if post.get("status") in ("failed", "partial", "processing"):
            processing_ids = _processing_account_ids(results)
            if (post.get("uncertain")
                    or (processing_ids and not _retry_account_ids(results))) \
                    and not confirm_processing:
                return False, ("⚠️ এই পোস্টটি প্ল্যাটফর্মে গেছে কিনা নিশ্চিত নয় — "
                               "আগে প্ল্যাটফর্মে গিয়ে দেখুন। না দেখে আবার পাঠালে "
                               "দুইবার পোস্ট হয়ে যেতে পারে। প্ল্যাটফর্মে না গিয়ে "
                               "থাকলে “প্ল্যাটফর্মে দেখেছি, পোস্ট যায়নি” টিক দিয়ে "
                               "আবার পাঠান।")
            retry_only = _retry_account_ids(results, confirm_processing)
            if results and not retry_only:
                return False, ("এই পোস্টে ব্যর্থ কোনো অ্যাকাউন্ট নেই — যেগুলো "
                               "পোস্ট হয়েছে সেগুলোতে আবার পাঠানো হবে না।")
            stored_labels = post.get("account_labels") \
                if isinstance(post.get("account_labels"), dict) else {}
            for aid in retry_only:
                acct = _social_account(aid)
                retry_labels.append(str(acct.get("label") if acct
                                        else stored_labels.get(aid) or aid))
        post["status"] = "sending"
        post["claimed_at"] = time.time()
        post["attempt"] = _safe_int(post.get("attempt"), 0) + 1
        post["late"] = False
        post["retry_only_ids"] = retry_only
        post["confirm_processing"] = bool(confirm_processing)
        _schedule_save(data)
        snapshot = dict(post)
    threading.Thread(target=_schedule_send_post, args=(snapshot,), daemon=True).start()
    if retry_labels:
        return True, ("শুধু ব্যর্থ অ্যাকাউন্টে আবার পাঠানো শুরু হয়েছে: "
                      + ", ".join(retry_labels)
                      + " — যেগুলো আগেই পোস্ট হয়েছে সেগুলোতে আবার যাবে না। "
                      + "কিছুক্ষণ পর এই পেজ রিফ্রেশ করে ফলাফল দেখুন।")
    return True, "পাঠানো শুরু হয়েছে — কিছুক্ষণ পর এই পেজ রিফ্রেশ করে ফলাফল দেখুন।"


def _schedule_worker():
    """Background loop: one tick at startup (catches posts whose time
    passed while the app was off — they go out late, never dropped),
    then one tick every minute."""
    try:
        _schedule_tick()
    except Exception:
        pass
    while True:
        time.sleep(_SCHEDULE_TICK_SECONDS)
        try:
            _schedule_tick()
        except Exception:
            # The scheduler must never die on one bad post.
            continue


def _schedule_start_worker():
    """Start the scheduler thread once (called from __main__ only —
    never on import, so tests and other imports stay quiet)."""
    global _SCHEDULE_WORKER_STARTED
    if _SCHEDULE_WORKER_STARTED:
        return
    _SCHEDULE_WORKER_STARTED = True
    threading.Thread(target=_schedule_worker, daemon=True).start()


# LOOP_LIVE_V1 (2026-12-03): loop a finished video as a LIVE broadcast
# (RTMP) to Facebook / YouTube / TikTok / Instagram / any custom RTMP
# destination — from this app, with an on/off switch.
#
# WHAT IS REAL (researched 2026-12-03 — do not re-decide from memory):
# - Facebook Page: Live Producer (facebook.com/live/producer) gives a
#   server URL + stream key; a persistent key can be turned on there.
#   BUT Facebook's own Live Policies say all pre-recorded content in a
#   broadcast must be clearly marked as pre-recorded, and Live "should
#   not be used to broadcast looping videos" — a continuous loop does
#   NOT belong on Facebook. The Facebook path is built because donal
#   asked for it, but the UI carries that warning in Bengali and the
#   pre-recorded label is ON by default. Never present a loop as
#   happening-now.
# - YouTube: Studio gives a persistent stream key
#   (rtmp://a.rtmp.youtube.com/live2/). BUT donal's Goince channel
#   (@Goince1) was REMOVED by YouTube on 2026-10-10 (Circumvention
#   policy) and the appeal (submitted 2026-12-03) is still awaiting a
#   reply — so YouTube live CANNOT start right now. The YouTube path
#   is built (key + URL fields) so it works the moment the channel is
#   restored, but starting is refused in code until he ticks "আমার
#   চ্যানেল ফিরে এসেছে" on the page.
# - TikTok: RTMP is real via TikTok LIVE Producer
#   (livecenter.tiktok.com/producer) — a fresh server URL + stream key
#   for EVERY broadcast, expiring after inactivity (generate it shortly
#   before going live). Needs LIVE access (18+, 1,000 followers in the
#   app; LIVE Studio opens at 50 followers on a 30+ day-old account in
#   most regions). TikTok's LIVE guidelines say previously recorded
#   content is not recommended and creators should be present on
#   screen — warned in the UI. (This supersedes the AUDIT §34 line
#   that said TikTok offers no plain API — that was written before
#   this research.)
# - Instagram: RTMP is real via Instagram Live Producer — Professional
#   account (Creator/Business), public, 1,000+ followers. Fresh URL +
#   key per session (rtmps://live-upload.instagram.com:443/rtmp/);
#   the key expires when the Live Producer window closes, so the tab
#   must stay open, and he must click "Go live" on Instagram after
#   the encoder connects. Roughly a 1-hour cap per live.
# - Custom RTMP: any RTMP(S) URL + key (e.g. Twitch
#   rtmp://live.twitch.tv/app/) — same engine, no special-casing.
# - One live session at a time, one destination (multi-destination is
#   a later build, not this one).
# - Engine: the app's own FFmpeg — `ffmpeg -re -stream_loop -1 -i
#   <video> -vf scale/pad/drawtext -c:v libx264 -c:a aac -f flv
#   <rtmp-url>/<key>`. Re-encoded (never stream-copy) so a loop
#   restarts cleanly. The pre-recorded label is burned in with
#   drawtext: English "Recorded video" — FFmpeg drawtext cannot shape
#   Bengali conjuncts, so a Bangla label would render broken; the
#   Bengali wording lives in the page (title reminder) instead.
# - Honest limits (stated in the UI, not hidden): the app AND the PC
#   must stay running while live — stopping the app or closing the PC
#   ends the stream (a clean shutdown kills the FFmpeg child; a crash
#   leaves the session marked "ended — app restarted", and the worker
#   tries to kill the orphaned FFmpeg process group by its stored PID
#   on the next start). A stream key is a secret: stored in
#   .live_keys.json (chmod 600, gitignored), masked on screen, never
#   in logs or errors (see _live_clean_log).
import signal as _live_signal
import atexit as _live_atexit
from collections import deque as _live_deque

_LIVE_FILE = _ADMIN_ROOT / ".live_keys.json"
_LIVE_SESSIONS_FILE = _ADMIN_ROOT / ".live_sessions.json"
_LIVE_TICK_SECONDS = 5
_LIVE_LOG_LINES = 200
_LIVE_PROMOTE_AFTER = 10      # "starting" -> "live" once ffmpeg survives this long
_LIVE_STOP_WAIT = 8           # seconds after SIGTERM before SIGKILL
_LIVE_LABEL_TEXT = "Recorded video"
_LIVE_LABEL_FONT = "Montserrat[wght].ttf"
_LIVE_MAX_HISTORY = 20

_LIVE_DESTINATIONS = {
    "facebook": {
        "label": "Facebook Page",
        "default_rtmp": "rtmps://live-api-s.facebook.com:443/rtmp/",
        "persistent_key": True,
        "key_note": "Live Producer-এ “Use persistent stream key” চালু করলে একই key বারবার চলবে।",
        "guide": [
            "facebook.com/live/producer খুলুন → Goince Page বাছুন",
            "“Streaming software” বাছুন → Server URL + Stream Key কপি করুন",
            "নিচে URL আর Key বসিয়ে সংরক্ষণ করুন",
        ],
        "warning": "⚠️ Facebook-এর নিয়ম: আগে থেকে বানানো ভিডিওতে “pre-recorded” লেখা বাধ্যতামূলক, আর লুপ ভিডিও লাইভে চালাতে তারা মানা করেছে। লুপ চালালে পেজের ক্ষতি হতে পারে — দায়িত্ব আপনার।",
    },
    "youtube": {
        "label": "YouTube",
        "default_rtmp": "rtmp://a.rtmp.youtube.com/live2/",
        "persistent_key": True,
        "key_note": "YouTube Studio → Go live → Stream → Stream key কপি করুন।",
        "guide": [
            "YouTube Studio → Create → Go live → Stream",
            "Stream key কপি করুন (কাউকে দেখাবেন না)",
            "নিচে URL আর Key বসিয়ে সংরক্ষণ করুন",
        ],
        "warning": "⛔ Goince চ্যানেলটি (2026-10-10) YouTube সরিয়ে দিয়েছে — আপিলের উত্তর এখনো আসেনি। চ্যানেল ফিরে না আসা পর্যন্ত YouTube লাইভ চালু হবে না।",
    },
    "tiktok": {
        "label": "TikTok",
        "default_rtmp": "",
        "persistent_key": False,
        "key_note": "প্রতিটি লাইভের জন্য নতুন Server URL + Key — আগের key কাজ করবে না, মেয়াদ শেষ হয়ে যায়।",
        "guide": [
            "livecenter.tiktok.com/producer খুলুন → নতুন LIVE বানান",
            "সেই LIVE-এর Settings থেকে Server URL + Stream Key কপি করুন",
            "লাইভ শুরুর ঠিক আগে নিচের “এই লাইভের Key” ঘরে বসান (সংরক্ষণ হবে না)",
        ],
        "warning": "⚠️ TikTok-এর LIVE নিয়মে আগে থেকে বানানো ভিডিও চালাতে মানা করা আছে — আসল মানুষ পর্দায় থাকতে বলে। LIVE চালাতে ১৮+ বয়স ও ১,০০০ ফলোয়ার লাগে।",
    },
    "instagram": {
        "label": "Instagram",
        "default_rtmp": "rtmps://live-upload.instagram.com:443/rtmp/",
        "persistent_key": False,
        "key_note": "প্রতিটি লাইভের জন্য নতুন Key — Live Producer-এর ট্যাব বন্ধ করলেই Key মারা যায়।",
        "guide": [
            "instagram.com → Create (+) → Live video (Professional অ্যাকাউন্ট, Public, ১,০০০+ ফলোয়ার)",
            "Title দিয়ে Next → Stream URL + Stream Key কপি করুন",
            "লাইভ শুরুর ঠিক আগে নিচের “এই লাইভের Key” ঘরে বসান — Instagram-এর ট্যাবটি লাইভ শেষ না হওয়া পর্যন্ত খোলা রাখুন, তারপর সেখানে “Go live” চাপুন",
        ],
        "warning": "⚠️ Instagram লাইভ সাধারণত প্রায় ১ ঘণ্টায় শেষ হয়; Key প্রতি সেশনে নতুন হয়।",
    },
    "custom": {
        "label": "অন্য RTMP (Custom)",
        "default_rtmp": "",
        "persistent_key": True,
        "key_note": "যেকোনো RTMP(S) সার্ভার — যেমন Twitch: rtmp://live.twitch.tv/app/",
        "guide": [
            "প্ল্যাটফর্মের Live/Stream সেটিংস থেকে Server URL + Stream Key নিন",
            "নিচে দুটোই বসিয়ে সংরক্ষণ করুন",
        ],
        "warning": "",
    },
}
_LIVE_DURATIONS = {
    0: "বন্ধ না করা পর্যন্ত (নিজে বন্ধ করবেন)",
    30: "৩০ মিনিট পর নিজে বন্ধ হবে",
    60: "১ ঘণ্টা পর নিজে বন্ধ হবে",
    120: "২ ঘণ্টা পর নিজে বন্ধ হবে",
}


def _live_load_keys():
    data = _admin_read_json(_LIVE_FILE, {})
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("destinations"), dict):
        data["destinations"] = {}
    return data


def _live_save_keys(data):
    tmp = _LIVE_FILE.with_suffix(".tmp")
    tmp.write_text(_admin_json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _admin_os.chmod(tmp, 0o600)
    tmp.replace(_LIVE_FILE)


def _live_destination_saved(destination):
    """(rtmp_url, stream_key) saved for a destination — (\"\", \"\") when none."""
    data = _live_load_keys()
    entry = data.get("destinations", {}).get(destination)
    if not isinstance(entry, dict):
        return "", ""
    return str(entry.get("rtmp_url") or "").strip(), str(entry.get("stream_key") or "").strip()


def _live_load_sessions():
    data = _admin_read_json(_LIVE_SESSIONS_FILE, {})
    if not isinstance(data, dict) or not isinstance(data.get("sessions"), list):
        return []
    return [s for s in data.get("sessions", []) if isinstance(s, dict)]


def _live_save_sessions(sessions):
    tmp = _LIVE_SESSIONS_FILE.with_suffix(".tmp")
    tmp.write_text(_admin_json.dumps(
        {"sessions": sessions[:_LIVE_MAX_HISTORY]}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    _admin_os.chmod(tmp, 0o600)
    tmp.replace(_LIVE_SESSIONS_FILE)


def _live_record_session(entry):
    """Upsert one session in the history file (same id replaces the
    older row — one live session is one row, not a new row per
    status change)."""
    sessions = _live_load_sessions()
    entry = dict(entry)
    for i, old in enumerate(sessions):
        if str(old.get("id") or "") == str(entry.get("id") or "") and entry.get("id"):
            sessions[i] = entry
            break
    else:
        sessions.insert(0, entry)
    _live_save_sessions(sessions)


def _live_clean_log(text):
    """Strip every stored stream key / full RTMP URL out of a string
    (FFmpeg logs, errors, status). The server part without a key is
    not secret, but the full URL always carries the key — hide it all."""
    text = str(text or "")
    try:
        data = _live_load_keys()
        secrets = []
        for entry in data.get("destinations", {}).values():
            if isinstance(entry, dict):
                secrets.append(str(entry.get("stream_key") or ""))
                url = str(entry.get("rtmp_url") or "").strip()
                if url:
                    secrets.append(url)
        for secret in secrets:
            if secret and len(secret) >= 4:
                text = text.replace(secret, "[REDACTED]")
    except Exception:
        pass
    text = re.sub(r"(?i)rtmps?://[^\s'\"<>]+", "[RTMP]", text)
    return text


def _live_join_rtmp(base, key):
    """Server URL + stream key -> the full RTMP URL ffmpeg connects to."""
    base = str(base or "").strip().rstrip("/")
    key = str(key or "").strip()
    if not base or not key:
        return ""
    return base + "/" + key


def _live_filter(label_on):
    """The -vf filter: shrink to at most 720x1280 (never upscale),
    pad to exactly 720x1280, yuv420p — plus the burned-in
    pre-recorded label when on. The font filename holds [wght],
    which FFmpeg reads as filter syntax — escape the brackets."""
    vf = ("scale=720:1280:force_original_aspect_ratio=decrease,"
          "pad=720:1280:(ow-iw)/2:(oh-ih)/2,format=yuv420p")
    if label_on:
        font_path = str(ASSETS / "fonts" / _LIVE_LABEL_FONT)
        font_path = font_path.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
        vf += (",drawtext=fontfile=" + font_path +
               ":text='" + _LIVE_LABEL_TEXT + "'"
               ":fontcolor=white:fontsize=30:box=1:boxcolor=black@0.55"
               ":boxborderw=14:x=(w-text_w)/2:y=h-140")
    return vf


def _live_build_command(video_path, rtmp_url, label_on, duration_seconds=0):
    """The exact FFmpeg command that loops the video into the live
    stream. -re reads in real time; -stream_loop -1 loops forever;
    -t (only with a chosen duration) stops it; re-encode to H.264 +
    AAC so every loop restarts cleanly."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "info",
           "-re", "-stream_loop", "-1", "-i", str(video_path),
           "-vf", _live_filter(label_on),
           "-c:v", "libx264", "-preset", "veryfast", "-b:v", "2500k",
           "-maxrate", "3000k", "-bufsize", "6000k", "-g", "60", "-r", "30",
           "-c:a", "aac", "-b:a", "128k", "-ar", "44100"]
    if duration_seconds and int(duration_seconds) > 0:
        cmd += ["-t", str(int(duration_seconds))]
    cmd += ["-f", "flv", rtmp_url]
    return cmd


def _live_redacted_command(cmd):
    """The command as shown to the user / logs: the RTMP URL (which
    carries the stream key) is never printed."""
    out = []
    for part in cmd:
        if str(part).startswith(("rtmp://", "rtmps://")):
            out.append("[RTMP — key লুকানো আছে]")
        else:
            out.append(str(part))
    return " ".join(out)

# -- live session state (in memory; the FFmpeg child lives here) --------
_LIVE_LOCK = threading.Lock()
_LIVE_STATE = {
    "status": "off",            # off | starting | live | stopping | failed | stopped
    "session": None,            # the running session record (dict) or None
    "proc": None,               # subprocess.Popen or None
    "log": _live_deque(maxlen=_LIVE_LOG_LINES),
    "reader": None,
    "stop_requested": False,
    "last_error": "",
    # SOCIAL_PRO_V1: auto-reconnect context (memory only — contains the
    # stream key inside restart_url, so it is NEVER exposed/logged).
    "restart": None,
    "reconnect_attempts": 0,
    "reconnect_at": None,
}
_LIVE_WORKER_STARTED = False


def _live_reset_state():
    """Test helper: drop the in-memory live state (never kills a real
    process — tests stop it first via _live_stop)."""
    with _LIVE_LOCK:
        _LIVE_STATE.update({"status": "off", "session": None, "proc": None,
                            "reader": None, "stop_requested": False, "last_error": "",
                            "restart": None, "reconnect_attempts": 0,
                            "reconnect_at": None})
        _LIVE_STATE["log"].clear()
    _live_multi_reset_state()


def _live_terminate_proc(proc):
    """Stop an FFmpeg child for real: SIGTERM to its whole process
    group, wait, then SIGKILL. Returns True when the process is gone."""
    if proc is None:
        return True
    try:
        _admin_os.killpg(proc.pid, _live_signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=_LIVE_STOP_WAIT)
        return True
    except Exception:
        pass
    try:
        _admin_os.killpg(proc.pid, _live_signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=5)
        return True
    except Exception:
        return proc.poll() is not None


def _live_close_proc_streams(proc):
    """Close a dead child's pipes (an unclosed stderr would leak a
    file descriptor on every stream — and trip ResourceWarnings)."""
    if proc is None:
        return
    for stream in (getattr(proc, "stderr", None), getattr(proc, "stdout", None)):
        try:
            if stream is not None:
                stream.close()
        except Exception:
            pass


def _live_reader(proc):
    """Drain ffmpeg's stderr into the in-memory log tail (a child with
    a full pipe would block forever — never let that happen)."""
    try:
        stream = proc.stderr
        if stream is None:
            return
        for line in stream:
            with _LIVE_LOCK:
                _LIVE_STATE["log"].append(_live_clean_log(line.rstrip("\n")))
    except Exception:
        pass


def _live_start(video_name, destination, duration_minutes=0, label_on=True, session_key="", auto_reconnect=False):
    """Start looping a finished video as a live stream. Returns
    (ok, message). The key never appears in the message or the log."""
    destination = str(destination or "").strip()
    if destination not in _LIVE_DESTINATIONS:
        return False, "সঠিক গন্তব্য নির্বাচন করুন।"
    try:
        duration_minutes = int(duration_minutes or 0)
    except (TypeError, ValueError):
        duration_minutes = 0
    if duration_minutes not in _LIVE_DURATIONS:
        duration_minutes = 0
    video_name = str(video_name or "").strip()
    if not video_name or Path(video_name).name != video_name \
            or not video_name.startswith("product_ad_") or not video_name.endswith(".mp4"):
        return False, "সঠিক তৈরি ভিডিও নির্বাচন করুন।"
    video_path = OUT / video_name
    if not video_path.is_file():
        return False, "ভিডিও ফাইল পাওয়া যায়নি: " + video_name
    with _LIVE_LOCK:
        if _LIVE_STATE["status"] in ("starting", "live"):
            return False, "একটি লাইভ ইতিমধ্যে চলছে — আগে সেটি বন্ধ করুন।"
    if _live_multi_active_dests():
        return False, "মাল্টি লাইভ ইতিমধ্যে চলছে — আগে সেটি বন্ধ করুন।"
    meta = _LIVE_DESTINATIONS[destination]
    keys = _live_load_keys()
    if destination == "youtube" and not keys.get("youtube_restored"):
        return False, ("YouTube লাইভ চালু করা যাবে না — Goince চ্যানেলটি 2026-10-10 তারিখে "
                       "YouTube সরিয়ে দিয়েছে, আপিলের উত্তর এখনো আসেনি। চ্যানেল ফিরে এলে "
                       "নিচের “আমার চ্যানেল ফিরে এসেছে” টিক দিয়ে লাইভ চালু করুন।")
    saved_url, saved_key = _live_destination_saved(destination)
    key = str(session_key or "").strip() or saved_key
    if not key:
        return False, (meta["label"] + " — Stream Key পাওয়া যায়নি। নিচে “" + meta["label"] +
                       "” কার্ডে Key বসিয়ে সংরক্ষণ করুন, অথবা এই লাইভের Key ঘরে বসান।")
    rtmp_url = saved_url or meta.get("default_rtmp") or ""
    if not rtmp_url:
        return False, (meta["label"] + " — Server URL পাওয়া যায়নি। লাইভ শুরুর আগে "
                       "প্ল্যাটফর্ম থেকে Server URL + Key কপি করে বসান।")
    full_url = _live_join_rtmp(rtmp_url, key)
    if not full_url:
        return False, meta["label"] + " — Server URL বা Key সঠিক নয়।"
    info = _social_video_info(video_path)
    duration_seconds = int(duration_minutes) * 60 if duration_minutes else 0
    cmd = _live_build_command(video_path, full_url, bool(label_on), duration_seconds)
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                text=True, bufsize=1, start_new_session=True)
    except Exception as exc:
        return False, "FFmpeg চালু করা যায়নি: " + _live_clean_log(str(exc))
    now = time.time()
    session = {
        "id": uuid.uuid4().hex, "video": video_name, "destination": destination,
        "destination_label": meta["label"], "started_at": now,
        "started_at_text": _schedule_dhaka_text(now),
        "duration_minutes": duration_minutes, "label_on": bool(label_on),
        "auto_reconnect": bool(auto_reconnect), "reconnect_attempts": 0,
        "status": "starting", "pid": proc.pid, "video_duration": info.get("duration"),
        "ended_at": None, "end_note": "", "error": "",
    }
    with _LIVE_LOCK:
        _LIVE_STATE.update({"status": "starting", "session": dict(session), "proc": proc,
                            "stop_requested": False, "last_error": "",
                            "reconnect_attempts": 0, "reconnect_at": None,
                            "restart": {"video_path": str(video_path),
                                        "full_url": full_url,
                                        "label_on": bool(label_on),
                                        "deadline": (now + duration_seconds) if duration_seconds else None}
                            if auto_reconnect else None})
        _LIVE_STATE["log"].clear()
        reader = threading.Thread(target=_live_reader, args=(proc,), daemon=True)
        _LIVE_STATE["reader"] = reader
    reader.start()
    _live_record_session(session)
    return True, ("লাইভ চালু হচ্ছে… “" + meta["label"] + "”-এ সংযোগ যাচাই হচ্ছে — "
                  "কয়েক সেকেন্ড পর রিফ্রেশ করে দেখুন LIVE হয়েছে কিনা।")


def _live_stop():
    """Stop the running live stream (one click): terminate the FFmpeg
    process group and verify it is actually gone. Returns (ok, message)."""
    with _LIVE_LOCK:
        if _LIVE_STATE["status"] not in ("starting", "live"):
            return False, "এখন কোনো লাইভ চলছে না।"
        proc = _LIVE_STATE["proc"]
        session = dict(_LIVE_STATE["session"] or {})
        _LIVE_STATE["status"] = "stopping"
        _LIVE_STATE["stop_requested"] = True
    gone = _live_terminate_proc(proc)
    _live_close_proc_streams(proc)
    now = time.time()
    note = "আপনি বন্ধ করেছেন।" if gone else "বন্ধ করতে বলা হয়েছে, কিন্তু FFmpeg প্রসেসটি এখনো চলছে কিনা যাচাই করুন।"
    with _LIVE_LOCK:
        _LIVE_STATE.update({"status": "stopped", "proc": None, "reader": None,
                            "stop_requested": False, "restart": None,
                            "reconnect_at": None})
        if _LIVE_STATE["session"]:
            _LIVE_STATE["session"]["status"] = "stopped"
            _LIVE_STATE["session"]["ended_at"] = now
            _LIVE_STATE["session"]["end_note"] = note
    if session:
        session["status"] = "stopped"
        session["ended_at"] = now
        session["end_note"] = note
        _live_record_session(session)
    return gone, ("লাইভ বন্ধ হয়েছে। " + note) if gone else note


def _live_estimated_loops(session, now=None):
    """How many times the video has looped so far — estimated from
    elapsed time / video length (FFmpeg does not report a loop count).
    Returns (loops, known_bool)."""
    if not session:
        return 0, False
    try:
        duration = float(session.get("video_duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    if duration <= 0:
        return 0, False
    now = float(now if now is not None else time.time())
    elapsed = max(0.0, now - float(session.get("started_at") or now))
    return int(elapsed // duration), True


def _live_monitor_tick(now=None):
    """One monitor pass (worker thread, every few seconds): promote
    \"starting\" to \"live\" once FFmpeg survives 10s; mark a crashed
    FFmpeg as failed with the (redacted) log tail; note an auto-stop.
    Safe to call from tests. Returns the current status."""
    now = float(now if now is not None else time.time())
    with _LIVE_LOCK:
        status = _LIVE_STATE["status"]
        proc = _LIVE_STATE["proc"]
        session = _LIVE_STATE["session"]
        stop_requested = _LIVE_STATE["stop_requested"]
        if status not in ("starting", "live") or proc is None or not session:
            return status
        rc = proc.poll()
        started_at = float(session.get("started_at") or now)
        if rc is None:
            if status == "starting" and now - started_at >= _LIVE_PROMOTE_AFTER:
                _LIVE_STATE["status"] = "live"
                session["status"] = "live"
                return "live"
            return status
        # FFmpeg exited on its own.
        # SOCIAL_PRO_V1: optional auto-reconnect (max 3 attempts, 10s
        # apart) using the in-memory restart context. The session/key
        # may have ended on the platform — after 3 failures it gives
        # up honestly and marks failed, never loops forever.
        restart = _LIVE_STATE.get("restart")
        attempts = int(_LIVE_STATE.get("reconnect_attempts") or 0)
        deadline = (restart or {}).get("deadline")
        if (not stop_requested and restart and attempts < 3
                and not (deadline and now >= deadline)
                and not (session.get("duration_minutes")
                         and now - started_at >= int(session["duration_minutes"]) * 60)):
            reconnect_at = _LIVE_STATE.get("reconnect_at")
            if reconnect_at is None:
                _live_close_proc_streams(proc)
                _LIVE_STATE["proc"] = None
                _LIVE_STATE["reader"] = None
                _LIVE_STATE["reconnect_at"] = now + 10
                _LIVE_STATE["status"] = "starting"
                session["status"] = "starting"
                session["end_note"] = "সংযোগ ছিন্ন হয়েছে — আবার যুক্ত করার চেষ্টা হবে…"
                return "starting"
            if now < reconnect_at:
                return status
            remaining = int(deadline - now) if deadline else 0
            cmd = _live_build_command(Path(restart["video_path"]),
                                      restart["full_url"],
                                      bool(restart.get("label_on")), remaining)
            try:
                new_proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                            stderr=subprocess.PIPE, text=True,
                                            bufsize=1, start_new_session=True)
            except Exception:
                new_proc = None
            if new_proc is not None:
                _LIVE_STATE["proc"] = new_proc
                _LIVE_STATE["reconnect_attempts"] = attempts + 1
                _LIVE_STATE["reconnect_at"] = None
                _LIVE_STATE["status"] = "starting"
                session["status"] = "starting"
                session["reconnect_attempts"] = attempts + 1
                session["pid"] = new_proc.pid
                session["end_note"] = "সংযোগ ছিন্ন হয়েছিল — আবার যুক্ত করা হয়েছে (%d বার)।" % (attempts + 1)
                reader = threading.Thread(target=_live_reader, args=(new_proc,), daemon=True)
                _LIVE_STATE["reader"] = reader
                reader.start()
                _live_record_session(dict(session))
                return "starting"
            _LIVE_STATE["reconnect_attempts"] = attempts + 1
            _LIVE_STATE["reconnect_at"] = now + 10
            return status
        log_tail = list(_LIVE_STATE["log"])[-8:]
        _live_close_proc_streams(proc)
        _LIVE_STATE["proc"] = None
        _LIVE_STATE["reader"] = None
        ended = dict(session)
        ended["ended_at"] = now
        if stop_requested:
            _LIVE_STATE["status"] = "stopped"
            ended["status"] = "stopped"
            ended["end_note"] = "আপনি বন্ধ করেছেন।"
        elif session.get("duration_minutes"):
            _LIVE_STATE["status"] = "stopped"
            ended["status"] = "stopped"
            ended["end_note"] = ("সময় শেষ হয়েছে (" +
                                 _LIVE_DURATIONS.get(session["duration_minutes"], "") +
                                 ") — লাইভ নিজে থেকে বন্ধ হয়েছে।")
        else:
            _LIVE_STATE["status"] = "failed"
            _LIVE_STATE["last_error"] = ("FFmpeg হঠাৎ বন্ধ হয়ে গেছে (কোড " + str(rc) +
                                         ") — নিচের লগ দেখুন, Key/URL ঠিক আছে কিনা যাচাই করুন।")
            ended["status"] = "failed"
            ended["error"] = _LIVE_STATE["last_error"]
            ended["end_note"] = "FFmpeg নিজে থেকে বন্ধ হয়ে গেছে।"
        _LIVE_STATE["session"] = ended
        _live_record_session(ended)
        return _LIVE_STATE["status"]


def _live_reconcile_after_restart():
    """On app start: a session that was live when the app stopped is
    dead to us now — try to kill its orphaned FFmpeg process group by
    the stored PID (a clean shutdown already kills it; a crash does
    not), and mark the session ended so the page never shows a stale
    LIVE. Best effort; the platform's own \"End live\" is the fallback."""
    sessions = _live_load_sessions()
    changed = False
    for entry in sessions:
        if entry.get("status") not in ("live", "starting"):
            continue
        pid = entry.get("pid")
        killed = False
        if pid:
            try:
                _admin_os.killpg(int(pid), _live_signal.SIGTERM)
                killed = True
            except Exception:
                killed = False
        entry["status"] = "ended"
        entry["ended_at"] = time.time()
        entry["end_note"] = ("অ্যাপ বন্ধ হয়েছিল — লাইভটি শেষ হয়েছে কিনা প্ল্যাটফর্মে "
                             "গিয়ে যাচাই করুন।" +
                             (" পুরনো FFmpeg প্রসেসটি বন্ধ করে দেওয়া হয়েছে।" if killed else ""))
        changed = True
    if changed:
        _live_save_sessions(sessions)


def _live_worker():
    """Background loop: watch the FFmpeg child every few seconds.
    Never dies on one bad tick."""
    try:
        _live_reconcile_after_restart()
    except Exception:
        pass
    while True:
        time.sleep(_LIVE_TICK_SECONDS)
        try:
            _live_monitor_tick()
            _live_multi_monitor_tick()
        except Exception:
            continue


def _live_start_worker():
    """Start the live monitor thread once (called from __main__ only —
    never on import, so tests stay quiet). Also registers a clean
    shutdown hook so CTRL+C kills the FFmpeg child with the app."""
    global _LIVE_WORKER_STARTED
    if _LIVE_WORKER_STARTED:
        return
    _LIVE_WORKER_STARTED = True
    _live_atexit.register(_live_stop_on_exit)
    threading.Thread(target=_live_worker, daemon=True).start()


def _live_stop_on_exit():
    """atexit: a clean app shutdown must not leave a live stream
    running as an orphan."""
    try:
        with _LIVE_LOCK:
            proc = _LIVE_STATE["proc"]
        if proc is not None and proc.poll() is None:
            _live_terminate_proc(proc)
        for dest in _live_multi_active_dests():
            _live_multi_stop_one(dest)
    except Exception:
        pass


def _live_status():
    """Public status for the page — never contains a key or a full
    RTMP URL (only the destination label + masked key)."""
    with _LIVE_LOCK:
        status = _LIVE_STATE["status"]
        session = dict(_LIVE_STATE["session"] or {})
        log_tail = [_live_clean_log(line) for line in list(_LIVE_STATE["log"])[-12:]]
        last_error = _LIVE_STATE["last_error"]
    now = time.time()
    loops, loops_known = _live_estimated_loops(session, now)
    elapsed = 0
    if session.get("started_at"):
        end = session.get("ended_at") or now
        elapsed = max(0, int(end - float(session["started_at"])))
    dest = session.get("destination") or ""
    _url, key = _live_destination_saved(dest) if dest else ("", "")
    with _LIVE_LOCK:
        reconnect_attempts = int(_LIVE_STATE.get("reconnect_attempts") or 0)
        reconnecting = _LIVE_STATE.get("reconnect_at") is not None
    if status == "live":
        connection_text = "সংযোগ ঠিক আছে"
    elif reconnecting:
        connection_text = "সংযোগ ছিন্ন — আবার যুক্ত করার চেষ্টা হচ্ছে…"
    elif status == "starting":
        connection_text = "সংযোগ যাচাই হচ্ছে…"
    elif status == "failed":
        connection_text = "সংযোগ ব্যর্থ হয়েছে"
    else:
        connection_text = "বন্ধ আছে"
    return {
        "status": status, "session": session, "log_tail": log_tail,
        "last_error": last_error, "elapsed_seconds": elapsed,
        "elapsed_text": "%02d:%02d:%02d" % (elapsed // 3600, (elapsed % 3600) // 60, elapsed % 60),
        "connection_text": connection_text,
        "reconnect_attempts": reconnect_attempts,
        "loops": loops, "loops_known": loops_known,
        "key_masked": _social_mask(key) if key else "—",
    }


def _live_history():
    """Past live sessions, newest first (from the sessions file)."""
    return _live_load_sessions()[:10]



# -- MULTI_LIVE_V1 (2026-12-20): one video live on many destinations --
# Donal approved the demo ("এইভাবেই বানিয়ে দাও"): multi-select
# destinations, per-destination status, unified Facebook + YouTube
# comments, reply to all or one. Design choices:
# - One FFmpeg process PER destination (not one tee fan-out): a
#   destination failing/dropping never kills the others, stop-one and
#   restart-one are exact, and each keeps the existing auto-reconnect
#   (max 3, 10s apart). Cost: one encode per destination + upload
#   bandwidth per destination (~4-6 Mbps each) — warned in the UI.
# - Comments: Facebook live video comments (Graph API) + YouTube live
#   chat (liveChatMessages) only. TikTok/Instagram have no comment API
#   — the UI says so honestly; their viewer/like numbers stay "—".
# - Reply: Facebook POST /{live-video-id}/comments (+ pin attempt);
#   YouTube liveChatMessages.insert (needs the youtube.force-ssl
#   scope — added to the connect scope for future reconnects; an old
#   token without it gets an honest per-target failure, never a fake
#   "sent"). YouTube has no pin API for chat messages here.
# - Discovery: the running live is found via the connected account
#   (FB: /{page-id}/live_videos status LIVE; YT: liveBroadcasts
#   active). If it cannot be found, comments show an honest error.
# - Stream keys: same storage/masking/redaction as single live.
_LIVE_QUICK_FILE = _ADMIN_ROOT / ".live_quick_replies.json"
_LIVE_COMMENT_PLATFORMS = ("facebook", "youtube")
_LIVE_COMMENT_POLL_SECONDS = 8
_LIVE_QUICK_DEFAULTS = [
    "দাম জানতে ইনবক্স করুন",
    "ক্যাশ অন ডেলিভারি আছে",
    "অর্ডার লিংক কমেন্টে",
]
_LIVE_MULTI = {
    "status": "off",            # off | live | stopped | failed
    "group_id": "",
    "video": "",
    "started_at": None,
    "duration_minutes": 0,
    "label_on": True,
    "auto_reconnect": True,
    "dests": {},                # dest -> per-destination state dict
    "comments": [],             # merged FB+YT comments, newest first
    "comment_state": {"fb_live_id": "", "yt_chat_id": "", "yt_video_id": "",
                      "yt_page_token": "", "last_poll": 0.0, "errors": {}},
    "last_reply": "",
}


def _live_multi_reset_state():
    """Test helper: drop multi-live state (never kills a real process —
    tests stop it first via _live_multi_stop_all)."""
    with _LIVE_LOCK:
        _LIVE_MULTI.update({
            "status": "off", "group_id": "", "video": "",
            "started_at": None, "duration_minutes": 0, "label_on": True,
            "auto_reconnect": True, "dests": {}, "comments": [],
            "comment_state": {"fb_live_id": "", "yt_chat_id": "",
                              "yt_video_id": "", "yt_page_token": "",
                              "last_poll": 0.0, "errors": {}},
            "last_reply": "",
        })


def _live_multi_active_dests():
    """Destination keys currently starting/live in multi mode."""
    with _LIVE_LOCK:
        return [d for d, s in _LIVE_MULTI["dests"].items()
                if s.get("status") in ("starting", "live")]


def _live_any_active():
    with _LIVE_LOCK:
        single = _LIVE_STATE["status"] in ("starting", "live")
    return single or bool(_live_multi_active_dests())


def _live_validate_video(video_name):
    """(video_path, error) — same rules as single live."""
    video_name = str(video_name or "").strip()
    if not video_name or Path(video_name).name != video_name \
            or not video_name.startswith("product_ad_") \
            or not video_name.endswith(".mp4"):
        return None, "সঠিক তৈরি ভিডিও নির্বাচন করুন।"
    video_path = OUT / video_name
    if not video_path.is_file():
        return None, "ভিডিও ফাইল পাওয়া যায়নি: " + video_name
    return video_path, ""


def _live_destination_full_url(destination, session_key="", session_url=""):
    """(full_rtmp_url, error) for one destination, honouring the
    YouTube channel gate. The full URL carries the key — memory only,
    never logged/shown (see _live_clean_log)."""
    destination = str(destination or "").strip()
    if destination not in _LIVE_DESTINATIONS:
        return "", "সঠিক গন্তব্য নির্বাচন করুন।"
    meta = _LIVE_DESTINATIONS[destination]
    keys = _live_load_keys()
    if destination == "youtube" and not keys.get("youtube_restored"):
        return "", ("YouTube লাইভ চালু করা যাবে না — Goince চ্যানেলটি "
                    "2026-10-10 তারিখে YouTube সরিয়ে দিয়েছে। চ্যানেল ফিরে "
                    "এলে “আমার চ্যানেল ফিরে এসেছে” টিক দিয়ে চালু করুন।")
    saved_url, saved_key = _live_destination_saved(destination)
    key = str(session_key or "").strip() or saved_key
    if not key:
        return "", (meta["label"] + " — Stream Key পাওয়া যায়নি। কার্ডে "
                    "এই লাইভের Key বসান, অথবা নিচে সংরক্ষণ করুন।")
    rtmp_url = str(session_url or "").strip() or saved_url \
        or meta.get("default_rtmp") or ""
    if rtmp_url and not rtmp_url.startswith(("rtmp://", "rtmps://")):
        return "", meta["label"] + " — Server URL সঠিক নয় (rtmp:// বা rtmps:// দিয়ে শুরু হতে হবে)।"
    if not rtmp_url:
        return "", (meta["label"] + " — Server URL পাওয়া যায়নি। লাইভ "
                    "শুরুর আগে প্ল্যাটফর্ম থেকে Server URL + Key বসান।")
    full_url = _live_join_rtmp(rtmp_url, key)
    if not full_url:
        return "", meta["label"] + " — Server URL বা Key সঠিক নয়।"
    return full_url, ""


def _live_multi_reader(destination, proc):
    """Drain one destination's ffmpeg stderr into its own log tail."""
    try:
        stream = proc.stderr
        if stream is None:
            return
        for line in stream:
            with _LIVE_LOCK:
                state = _LIVE_MULTI["dests"].get(destination)
                if state is not None:
                    state["log"].append(_live_clean_log(line.rstrip("\n")))
    except Exception:
        pass


def _live_multi_spawn(destination, state, remaining_seconds=0):
    """Spawn (or respawn) one destination's FFmpeg. Returns True when
    the process started. Caller holds no lock."""
    cmd = _live_build_command(Path(state["restart"]["video_path"]),
                              state["restart"]["full_url"],
                              bool(state.get("label_on")),
                              int(remaining_seconds or 0))
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True,
                                bufsize=1, start_new_session=True)
    except Exception as exc:
        with _LIVE_LOCK:
            state["status"] = "failed"
            state["error"] = "FFmpeg চালু করা যায়নি: " + _live_clean_log(str(exc))
        return False
    reader = threading.Thread(target=_live_multi_reader,
                              args=(destination, proc), daemon=True)
    with _LIVE_LOCK:
        state["proc"] = proc
        state["reader"] = reader
        state["status"] = "starting"
        state["spawned_at"] = time.time()
        if state.get("session"):
            state["session"]["status"] = "starting"
            state["session"]["pid"] = proc.pid
    reader.start()
    return True


def _live_multi_start(video_name, destinations, duration_minutes=0,
                      label_on=True, session_keys=None, session_urls=None,
                      auto_reconnect=True):
    """Start the same video live on every selected destination at
    once. Returns (ok, message, results) where results maps each
    destination to (ok, message). A destination that fails validation
    or spawn never blocks the others."""
    session_keys = session_keys or {}
    session_urls = session_urls or {}
    try:
        duration_minutes = int(duration_minutes or 0)
    except (TypeError, ValueError):
        duration_minutes = 0
    if duration_minutes not in _LIVE_DURATIONS:
        duration_minutes = 0
    video_path, error = _live_validate_video(video_name)
    if error:
        return False, error, {}
    dests = []
    for dest in destinations or []:
        dest = str(dest or "").strip()
        if dest in _LIVE_DESTINATIONS and dest not in dests:
            dests.append(dest)
    if not dests:
        return False, "কমপক্ষে একটা গন্তব্যে টিক দিন — কোথায় লাইভ যাবে বাছুন।", {}
    with _LIVE_LOCK:
        single_busy = _LIVE_STATE["status"] in ("starting", "live")
    if single_busy or _live_multi_active_dests():
        return False, "একটি লাইভ ইতিমধ্যে চলছে — আগে সেটি বন্ধ করুন।", {}
    info = _social_video_info(video_path)
    duration_seconds = int(duration_minutes) * 60 if duration_minutes else 0
    now = time.time()
    group_id = uuid.uuid4().hex
    results = {}
    started = []
    with _LIVE_LOCK:
        _LIVE_MULTI.update({
            "status": "live", "group_id": group_id, "video": video_name,
            "started_at": now, "duration_minutes": duration_minutes,
            "label_on": bool(label_on),
            "auto_reconnect": bool(auto_reconnect),
            "dests": {}, "comments": [], "last_reply": "",
            "comment_state": {"fb_live_id": "", "yt_chat_id": "",
                              "yt_video_id": "", "yt_page_token": "",
                              "last_poll": 0.0, "errors": {}},
        })
    for dest in dests:
        meta = _LIVE_DESTINATIONS[dest]
        full_url, error = _live_destination_full_url(
            dest, session_keys.get(dest, ""), session_urls.get(dest, ""))
        session = {
            "id": uuid.uuid4().hex, "group_id": group_id,
            "video": video_name, "destination": dest,
            "destination_label": meta["label"], "started_at": now,
            "started_at_text": _schedule_dhaka_text(now),
            "duration_minutes": duration_minutes,
            "label_on": bool(label_on),
            "auto_reconnect": bool(auto_reconnect),
            "reconnect_attempts": 0, "status": "starting", "pid": None,
            "video_duration": info.get("duration"),
            "ended_at": None, "end_note": "", "error": "", "multi": True,
        }
        state = {
            "destination": dest, "status": "starting", "proc": None,
            "reader": None, "log": _live_deque(maxlen=_LIVE_LOG_LINES),
            "session": session, "label_on": bool(label_on),
            "stop_requested": False, "error": "", "spawned_at": now,
            "reconnect_attempts": 0, "reconnect_at": None,
            "stats": {"viewers": None, "likes": None, "comments": None},
            "restart": {"video_path": str(video_path), "full_url": full_url,
                        "label_on": bool(label_on),
                        "deadline": (now + duration_seconds)
                        if duration_seconds else None}
            if full_url else None,
        }
        with _LIVE_LOCK:
            _LIVE_MULTI["dests"][dest] = state
        if error:
            with _LIVE_LOCK:
                state["status"] = "failed"
                state["error"] = error
                session["status"] = "failed"
                session["error"] = error
                session["ended_at"] = now
            _live_record_session(dict(session))
            results[dest] = (False, error)
            continue
        if _live_multi_spawn(dest, state, duration_seconds):
            _live_record_session(dict(session))
            results[dest] = (True, meta["label"] + " চালু হচ্ছে…")
            started.append(dest)
        else:
            with _LIVE_LOCK:
                session["status"] = "failed"
                session["error"] = state["error"]
                session["ended_at"] = time.time()
            _live_record_session(dict(session))
            results[dest] = (False, state["error"])
    if not started:
        with _LIVE_LOCK:
            _LIVE_MULTI["status"] = "failed"
        failed = " ".join(msg for _ok, msg in results.values())
        return False, "কোনো জায়গাতেই লাইভ চালু হয়নি। " + failed, results
    labels = ", ".join(_LIVE_DESTINATIONS[d]["label"] for d in started)
    message = (str(len(started)) + " জায়গায় লাইভ চালু হচ্ছে: " + labels +
               " — কয়েক সেকেন্ড পর নিচে অবস্থা দেখুন।")
    failed_labels = [_LIVE_DESTINATIONS[d]["label"]
                     for d, (ok, _m) in results.items() if not ok]
    if failed_labels:
        message += (" চালু হয়নি: " + ", ".join(failed_labels) +
                    " — কারণ কার্ডে লেখা আছে, বাকিগুলো চলছে।")
    return True, message, results


def _live_multi_finish_dest(destination, status, note, error=""):
    """Mark one destination ended + record its history row."""
    now = time.time()
    with _LIVE_LOCK:
        state = _LIVE_MULTI["dests"].get(destination)
        if state is None:
            return
        state["status"] = status
        state["proc"] = None
        state["reader"] = None
        state["reconnect_at"] = None
        if error:
            state["error"] = error
        session = dict(state.get("session") or {})
        session["status"] = status
        session["ended_at"] = now
        session["end_note"] = note
        if error:
            session["error"] = error
        state["session"] = session
        if not any(s.get("status") in ("starting", "live")
                   for s in _LIVE_MULTI["dests"].values()):
            _LIVE_MULTI["status"] = "failed" if status == "failed" \
                and _LIVE_MULTI["status"] == "live" else "stopped"
    if session:
        _live_record_session(session)


def _live_multi_stop_one(destination):
    """Stop only one destination; the others keep streaming."""
    destination = str(destination or "").strip()
    with _LIVE_LOCK:
        state = _LIVE_MULTI["dests"].get(destination)
        if state is None or state.get("status") not in ("starting", "live"):
            return False, "এই গন্তব্যে এখন লাইভ চলছে না।"
        proc = state.get("proc")
        state["stop_requested"] = True
        state["status"] = "stopping"
    gone = _live_terminate_proc(proc)
    _live_close_proc_streams(proc)
    label = _LIVE_DESTINATIONS.get(destination, {}).get("label", destination)
    note = "আপনি শুধু এই গন্তব্যটি বন্ধ করেছেন।" if gone else \
        "বন্ধ করতে বলা হয়েছে, কিন্তু FFmpeg প্রসেসটি এখনো চলছে কিনা যাচাই করুন।"
    _live_multi_finish_dest(destination, "stopped", note)
    return gone, label + " লাইভ বন্ধ হয়েছে। বাকিগুলো চলছে।" if gone else note


def _live_multi_stop_all():
    """Stop every running destination. Returns (ok, message)."""
    active = _live_multi_active_dests()
    if not active:
        return False, "এখন কোনো মাল্টি লাইভ চলছে না।"
    all_gone = True
    for dest in active:
        ok, _msg = _live_multi_stop_one(dest)
        all_gone = all_gone and ok
    with _LIVE_LOCK:
        _LIVE_MULTI["status"] = "stopped"
    return all_gone, ("সব লাইভ বন্ধ হয়েছে।" if all_gone else
                      "বন্ধ করতে বলা হয়েছে — কোনো প্রসেস চলছে কিনা যাচাই করুন।")


def _live_multi_restart_block(destination, state):
    """Reason restart-one cannot run right now, or "" when it can.
    Mirrors the real gates so the page can disable the button with
    the reason instead of letting the owner click into a failure:
    YouTube channel gate, no session/saved Stream Key or Server URL,
    or the group's chosen duration already over."""
    if state.get("status") in ("starting", "live"):
        return "এই গন্তব্যে লাইভ ইতিমধ্যে চলছে।"
    if destination == "youtube" and not _live_load_keys().get(
            "youtube_restored"):
        return ("YouTube চ্যানেল ফিরে আসেনি — “আমার চ্যানেল ফিরে "
                "এসেছে” টিক না দিলে আবার চালু করা যাবে না।")
    restart = state.get("restart") or {}
    if not restart.get("full_url"):
        _full, error = _live_destination_full_url(destination)
        if error:
            return ("আবার চালু করা যাবে না — আগে নিচে Stream Key "
                    "সংরক্ষণ করুন।")
    deadline = restart.get("deadline")
    if deadline and time.time() >= deadline:
        return "লাইভের নির্ধারিত সময় শেষ — নতুন করে লাইভ চালু করুন।"
    return ""


def _live_multi_clear():
    """Clear a finished multi-live dashboard (all destinations
    stopped/failed) so the page returns to the setup form only.
    Refused while anything is still live."""
    if _live_multi_active_dests():
        return False, "লাইভ চলছে — আগে সব লাইভ বন্ধ করুন।"
    _live_multi_reset_state()
    return True, "আগের লাইভের অবস্থা মুছে ফেলা হয়েছে — নতুন লাইভ সাজান।"


def _live_multi_restart_one(destination):
    """Restart one failed/stopped destination from its in-memory
    context (same key). The others are untouched."""
    destination = str(destination or "").strip()
    with _LIVE_LOCK:
        state = _LIVE_MULTI["dests"].get(destination)
        if state is None:
            return False, "এই গন্তব্যের কোনো লাইভ সেশন নেই।"
        if state.get("status") in ("starting", "live"):
            return False, "এই গন্তব্যে লাইভ ইতিমধ্যে চলছে।"
        restart = state.get("restart")
        duration_minutes = int(_LIVE_MULTI.get("duration_minutes") or 0)
        started_at = float(_LIVE_MULTI.get("started_at") or time.time())
    block = _live_multi_restart_block(destination, state)
    if block:
        return False, block
    if not restart or not restart.get("full_url"):
        # No session key (e.g. first start failed for a missing key):
        # rebuild from the key saved since then, same video/duration.
        full_url, error = _live_destination_full_url(destination)
        if error:
            return False, error
        video_path, error = _live_validate_video(
            _LIVE_MULTI.get("video") or "")
        if error:
            return False, error
        deadline = (started_at + duration_minutes * 60
                    if duration_minutes else None)
        restart = {"video_path": str(video_path), "full_url": full_url,
                   "label_on": bool(state.get("label_on", True)),
                   "deadline": deadline}
        with _LIVE_LOCK:
            state["restart"] = restart
    deadline = restart.get("deadline")
    remaining = int(deadline - time.time()) if deadline else 0
    if deadline and remaining <= 0:
        return False, "লাইভের নির্ধারিত সময় শেষ — নতুন করে লাইভ চালু করুন।"
    with _LIVE_LOCK:
        state["stop_requested"] = False
        state["error"] = ""
        state["reconnect_attempts"] = 0
        state["reconnect_at"] = None
        if state.get("session"):
            state["session"]["status"] = "starting"
            state["session"]["ended_at"] = None
            state["session"]["end_note"] = "আবার চালু করা হয়েছে।"
        _LIVE_MULTI["status"] = "live"
        if not any(s.get("status") in ("starting", "live")
                   for d, s in _LIVE_MULTI["dests"].items()
                   if d != destination):
            # Reviving from all-stopped: the clock starts again
            # from zero instead of counting the stopped gap.
            _LIVE_MULTI["started_at"] = time.time()
    if _live_multi_spawn(destination, state, remaining):
        _live_record_session(dict(state.get("session") or {}))
        label = _LIVE_DESTINATIONS.get(destination, {}).get("label", destination)
        return True, label + " আবার চালু হচ্ছে…"
    _live_multi_finish_dest(destination, "failed",
                            "আবার চালু করা যায়নি।", state.get("error", ""))
    return False, state.get("error") or "আবার চালু করা যায়নি।"


def _live_multi_monitor_tick(now=None):
    """One monitor pass over every destination: promote starting->live,
    auto-reconnect a dropped destination (max 3, 10s apart, others
    untouched), mark crashed/auto-stopped honestly."""
    now = float(now if now is not None else time.time())
    with _LIVE_LOCK:
        dests = list(_LIVE_MULTI["dests"].items())
        duration_minutes = int(_LIVE_MULTI.get("duration_minutes") or 0)
        group_started = float(_LIVE_MULTI.get("started_at") or now)
        auto_reconnect = bool(_LIVE_MULTI.get("auto_reconnect"))
    for dest, state in dests:
        with _LIVE_LOCK:
            status = state.get("status")
            proc = state.get("proc")
            spawned_at = float(state.get("spawned_at") or now)
            stop_requested = bool(state.get("stop_requested"))
        if status not in ("starting", "live"):
            continue
        if proc is None:
            # Waiting for the reconnect moment.
            reconnect_at = state.get("reconnect_at")
            if reconnect_at is None or now < reconnect_at:
                continue
            restart = state.get("restart") or {}
            deadline = restart.get("deadline")
            remaining = int(deadline - now) if deadline else 0
            if _live_multi_spawn(dest, state, remaining):
                with _LIVE_LOCK:
                    state["reconnect_attempts"] = \
                        int(state.get("reconnect_attempts") or 0) + 1
                    state["reconnect_at"] = None
                    if state.get("session"):
                        state["session"]["reconnect_attempts"] = \
                            state["reconnect_attempts"]
                        state["session"]["end_note"] = (
                            "সংযোগ ছিন্ন হয়েছিল — আবার যুক্ত করা হয়েছে (%d বার)।"
                            % state["reconnect_attempts"])
                _live_record_session(dict(state.get("session") or {}))
            else:
                with _LIVE_LOCK:
                    state["reconnect_attempts"] = \
                        int(state.get("reconnect_attempts") or 0) + 1
                    state["reconnect_at"] = now + 10
            continue
        rc = proc.poll()
        if rc is None:
            if status == "starting" and now - spawned_at >= _LIVE_PROMOTE_AFTER:
                with _LIVE_LOCK:
                    state["status"] = "live"
                    if state.get("session"):
                        state["session"]["status"] = "live"
            continue
        # This destination's FFmpeg exited on its own.
        _live_close_proc_streams(proc)
        attempts = int(state.get("reconnect_attempts") or 0)
        restart = state.get("restart")
        deadline = (restart or {}).get("deadline")
        time_up = bool(duration_minutes
                       and now - group_started >= duration_minutes * 60)
        if (not stop_requested and auto_reconnect and restart
                and attempts < 3 and not time_up
                and not (deadline and now >= deadline)):
            with _LIVE_LOCK:
                state["proc"] = None
                state["reader"] = None
                state["status"] = "starting"
                state["reconnect_at"] = now + 10
                if state.get("session"):
                    state["session"]["status"] = "starting"
                    state["session"]["end_note"] = \
                        "সংযোগ ছিন্ন হয়েছে — আবার যুক্ত করার চেষ্টা হবে…"
            continue
        if stop_requested:
            _live_multi_finish_dest(dest, "stopped", "আপনি বন্ধ করেছেন।")
        elif time_up or (deadline and now >= deadline):
            _live_multi_finish_dest(
                dest, "stopped",
                "সময় শেষ হয়েছে (" +
                _LIVE_DURATIONS.get(duration_minutes, "") +
                ") — লাইভ নিজে থেকে বন্ধ হয়েছে।")
        else:
            error = ("FFmpeg হঠাৎ বন্ধ হয়ে গেছে (কোড " + str(rc) +
                     ") — Key/URL ঠিক আছে কিনা যাচাই করুন। "
                     "বাকি গন্তব্যের লাইভ চলছে।")
            _live_multi_finish_dest(dest, "failed",
                                    "FFmpeg নিজে থেকে বন্ধ হয়ে গেছে।", error)
    with _LIVE_LOCK:
        return _LIVE_MULTI["status"]


def _live_multi_status():
    """Public multi-live status — no key, no full RTMP URL."""
    now = time.time()
    with _LIVE_LOCK:
        status = _LIVE_MULTI["status"]
        started_at = _LIVE_MULTI.get("started_at")
        video = _LIVE_MULTI.get("video") or ""
        duration_minutes = int(_LIVE_MULTI.get("duration_minutes") or 0)
        last_reply = _LIVE_MULTI.get("last_reply") or ""
        rows = []
        for dest, state in _LIVE_MULTI["dests"].items():
            session = dict(state.get("session") or {})
            stats = dict(state.get("stats") or {})
            rows.append({
                "destination": dest,
                "label": _LIVE_DESTINATIONS.get(dest, {}).get("label", dest),
                "status": state.get("status") or "off",
                "error": state.get("error") or "",
                "end_note": session.get("end_note") or "",
                "reconnect_attempts": int(state.get("reconnect_attempts") or 0),
                "reconnecting": state.get("reconnect_at") is not None,
                "viewers": stats.get("viewers"),
                "likes": stats.get("likes"),
                "comments": stats.get("comments"),
                "log_tail": [_live_clean_log(line)
                             for line in list(state.get("log") or [])[-6:]],
                "can_restart": state.get("status") in ("failed", "stopped")
                and not _live_multi_restart_block(dest, state),
                "restart_reason": _live_multi_restart_block(dest, state)
                if state.get("status") in ("failed", "stopped") else "",
            })
    active = [r for r in rows if r["status"] in ("starting", "live")]
    # The clock only runs while something is actually live; once
    # every destination has stopped/failed it resets to 00:00:00
    # instead of counting up next to a "বন্ধ" badge.
    elapsed = max(0, int(now - float(started_at))) \
        if started_at and active else 0
    if active and all(r["status"] == "live" for r in active):
        health = "সংযোগ ভালো"
    elif any(r["reconnecting"] for r in rows):
        health = "একটা সংযোগ ছিন্ন — আবার যুক্ত করার চেষ্টা হচ্ছে…"
    elif active:
        health = "সংযোগ যাচাই হচ্ছে…"
    elif rows:
        # No second "বন্ধ আছে" next to the stopped badge — one
        # status, said once.
        health = ""
    else:
        health = ""
    return {
        "status": status, "video": video,
        "duration_minutes": duration_minutes,
        "elapsed_seconds": elapsed,
        "elapsed_text": "%02d:%02d:%02d" % (elapsed // 3600,
                                            (elapsed % 3600) // 60,
                                            elapsed % 60),
        "health_text": health, "dests": rows,
        "active_count": len(active), "last_reply": last_reply,
    }


def _live_quick_replies():
    data = _admin_read_json(_LIVE_QUICK_FILE, {})
    replies = data.get("replies") if isinstance(data, dict) else None
    if not isinstance(replies, list):
        return list(_LIVE_QUICK_DEFAULTS)
    out = [str(r).strip()[:200] for r in replies if str(r or "").strip()]
    return out[:12] or list(_LIVE_QUICK_DEFAULTS)


def _live_save_quick_replies(replies):
    out = [str(r).strip()[:200] for r in (replies or [])
           if str(r or "").strip()][:12]
    tmp = _LIVE_QUICK_FILE.with_suffix(".tmp")
    tmp.write_text(_admin_json.dumps({"replies": out}, ensure_ascii=False,
                                     indent=2) + "\n", encoding="utf-8")
    _admin_os.chmod(tmp, 0o600)
    tmp.replace(_LIVE_QUICK_FILE)
    return out


# -- live comments (Facebook + YouTube) --------------------------------
def _live_comment_targets():
    """Comment-capable platforms live right now (multi or single)."""
    targets = [d for d in _live_multi_active_dests()
               if d in _LIVE_COMMENT_PLATFORMS]
    with _LIVE_LOCK:
        single_dest = (_LIVE_STATE.get("session") or {}).get("destination")
        single_active = _LIVE_STATE["status"] in ("starting", "live")
    if single_active and single_dest in _LIVE_COMMENT_PLATFORMS \
            and single_dest not in targets:
        targets.append(single_dest)
    return targets


def _live_parse_time(value):
    try:
        text = str(value or "").strip().replace("Z", "+00:00")
        return _sched_dt.datetime.fromisoformat(text).timestamp()
    except Exception:
        return 0.0


def _live_parse_fb_comments(body):
    out = []
    for row in (body or {}).get("data") or []:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        author = row.get("from") if isinstance(row.get("from"), dict) else {}
        picture = ""
        pic = author.get("picture") if isinstance(author.get("picture"), dict) else {}
        pic_data = pic.get("data") if isinstance(pic.get("data"), dict) else {}
        picture = str(pic_data.get("url") or "")
        out.append({
            "id": "facebook:" + str(row["id"]), "platform": "facebook",
            "author": str(author.get("name") or "Facebook দর্শক"),
            "picture_url": picture,
            "text": str(row.get("message") or ""),
            "likes": _insights_number(row.get("like_count")),
            "created_at": _live_parse_time(row.get("created_time")),
        })
    return out


def _live_parse_yt_comments(body):
    out = []
    for item in (body or {}).get("items") or []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        snippet = item.get("snippet") if isinstance(item.get("snippet"), dict) else {}
        details = snippet.get("textMessageDetails") \
            if isinstance(snippet.get("textMessageDetails"), dict) else {}
        author = item.get("authorDetails") \
            if isinstance(item.get("authorDetails"), dict) else {}
        out.append({
            "id": "youtube:" + str(item["id"]), "platform": "youtube",
            "author": str(author.get("displayName") or "YouTube দর্শক"),
            "picture_url": str(author.get("profileImageUrl") or ""),
            "text": str(details.get("messageText")
                        or snippet.get("displayMessage") or ""),
            "likes": None,
            "created_at": _live_parse_time(snippet.get("publishedAt")),
        })
    return out


def _live_merge_comments(existing, new_rows):
    """Merge + dedupe by platform:id, newest first, cap 200."""
    by_id = {c["id"]: c for c in (existing or []) if isinstance(c, dict)}
    for row in new_rows or []:
        if isinstance(row, dict) and row.get("id"):
            by_id[row["id"]] = row
    merged = sorted(by_id.values(),
                    key=lambda c: float(c.get("created_at") or 0),
                    reverse=True)
    return merged[:200]


def _live_fb_discover(acct, data):
    """Find the Page's currently-live video. Returns (live_id, error)."""
    token, err = _social_access_token(acct, data)
    if err:
        return "", str(err)
    page_id = str(acct.get("remote_id") or "")
    if not page_id:
        return "", "Facebook Page যুক্ত নেই — সোশ্যাল মিডিয়া পেজ থেকে যুক্ত করুন।"
    try:
        resp = requests.get(
            _social_graph_base() + "/" + page_id + "/live_videos",
            params={"fields": "id,status,permalink_url,creation_time",
                    "access_token": token}, timeout=20)
        body = _social_http_ok(resp)
    except Exception as exc:
        return "", "Facebook লাইভ খুঁজতে সংযোগ ব্যর্থ: " + \
            _social_clean_log(str(exc))[:200]
    if resp.status_code != 200:
        return "", _social_error_text(
            body, "Facebook লাইভের তথ্য পাওয়া যায়নি — অনুমতি লাগতে পারে।")
    live_rows = [r for r in (body.get("data") or [])
                 if isinstance(r, dict)
                 and str(r.get("status") or "").upper() == "LIVE"]
    if not live_rows:
        return "", ("Facebook-এ এখনো LIVE ভিডিও পাওয়া যায়নি — লাইভ "
                    "শুরু হতে একটু সময় লাগতে পারে, অথবা Live Producer-এ "
                    "Go Live চাপা বাকি আছে।")
    live_rows.sort(key=lambda r: _live_parse_time(r.get("creation_time")),
                   reverse=True)
    return str(live_rows[0].get("id") or ""), ""


def _live_yt_discover(acct, data):
    """Find the active YouTube broadcast. Returns (chat_id, video_id, error)."""
    token, err = _social_access_token(acct, data)
    if err:
        return "", "", str(err)
    try:
        resp = requests.get(
            "https://www.googleapis.com/youtube/v3/liveBroadcasts",
            params={"part": "snippet,status", "broadcastStatus": "active",
                    "mine": "true"},
            headers={"Authorization": "Bearer " + token}, timeout=20)
        body = _social_http_ok(resp)
    except Exception as exc:
        return "", "", "YouTube লাইভ খুঁজতে সংযোগ ব্যর্থ: " + \
            _social_clean_log(str(exc))[:200]
    if resp.status_code != 200:
        return "", "", _social_error_text(
            body, "YouTube লাইভের তথ্য পাওয়া যায়নি — অনুমতি লাগতে পারে।")
    for item in body.get("items") or []:
        snippet = item.get("snippet") if isinstance(item, dict) else {}
        chat_id = str((snippet or {}).get("liveChatId") or "")
        if chat_id:
            return chat_id, str(item.get("id") or ""), ""
    return "", "", ("YouTube-এ এখনো active লাইভ পাওয়া যায়নি — লাইভ "
                    "শুরু হতে একটু সময় লাগতে পারে।")


def _live_poll_comments(force=False):
    """Poll FB + YT comments/stats for live destinations (throttled).
    Returns the public comments payload. Never invents a number."""
    targets = _live_comment_targets()
    now = time.time()
    with _LIVE_LOCK:
        state = _LIVE_MULTI["comment_state"]
        fresh = now - float(state.get("last_poll") or 0) \
            < _LIVE_COMMENT_POLL_SECONDS
    if targets and (force or not fresh):
        data = _social_load()
        errors = {}
        new_rows = []
        if "facebook" in targets:
            acct = next(iter(_social_accounts("facebook")), None)
            if not acct:
                errors["facebook"] = ("Facebook Page যুক্ত নেই — কমেন্ট "
                                      "দেখতে সোশ্যাল মিডিয়া পেজ থেকে যুক্ত করুন।")
            else:
                with _LIVE_LOCK:
                    live_id = _LIVE_MULTI["comment_state"].get("fb_live_id") or ""
                if not live_id:
                    live_id, error = _live_fb_discover(acct, data)
                    if error:
                        errors["facebook"] = error
                    else:
                        with _LIVE_LOCK:
                            _LIVE_MULTI["comment_state"]["fb_live_id"] = live_id
                if live_id:
                    token, err = _social_access_token(acct, data)
                    if err:
                        errors["facebook"] = str(err)
                    else:
                        try:
                            resp = requests.get(
                                _social_graph_base() + "/" + live_id + "/comments",
                                params={"fields": "id,message,from{id,name,picture},created_time,like_count",
                                        "order": "reverse_chronological",
                                        "limit": "50",
                                        "access_token": token}, timeout=20)
                            body = _social_http_ok(resp)
                            if resp.status_code != 200:
                                errors["facebook"] = _social_error_text(
                                    body, "Facebook কমেন্ট আনা যায়নি — অনুমতি লাগতে পারে।")
                                with _LIVE_LOCK:
                                    _LIVE_MULTI["comment_state"]["fb_live_id"] = ""
                            else:
                                new_rows += _live_parse_fb_comments(body)
                            stats_resp = requests.get(
                                _social_graph_base() + "/" + live_id,
                                params={"fields": "live_views,likes.summary(true),comments.summary(true)",
                                        "access_token": token}, timeout=20)
                            stats_body = _social_http_ok(stats_resp)
                            if stats_resp.status_code == 200:
                                likes = (stats_body.get("likes") or {}).get("summary") or {}
                                comments = (stats_body.get("comments") or {}).get("summary") or {}
                                _live_set_dest_stats("facebook", {
                                    "viewers": _insights_number(stats_body.get("live_views")),
                                    "likes": _insights_number(likes.get("total_count")),
                                    "comments": _insights_number(comments.get("total_count")),
                                })
                        except Exception as exc:
                            errors["facebook"] = ("Facebook কমেন্ট আনতে "
                                                  "সংযোগ ব্যর্থ: " +
                                                  _social_clean_log(str(exc))[:200])
        if "youtube" in targets:
            acct = next(iter(_social_accounts("youtube")), None)
            if not acct:
                errors["youtube"] = ("YouTube অ্যাকাউন্ট যুক্ত নেই — কমেন্ট "
                                     "দেখতে সোশ্যাল মিডিয়া পেজ থেকে যুক্ত করুন।")
            else:
                with _LIVE_LOCK:
                    chat_id = _LIVE_MULTI["comment_state"].get("yt_chat_id") or ""
                    video_id = _LIVE_MULTI["comment_state"].get("yt_video_id") or ""
                    page_token = _LIVE_MULTI["comment_state"].get("yt_page_token") or ""
                if not chat_id:
                    chat_id, video_id, error = _live_yt_discover(acct, data)
                    if error:
                        errors["youtube"] = error
                    else:
                        with _LIVE_LOCK:
                            _LIVE_MULTI["comment_state"]["yt_chat_id"] = chat_id
                            _LIVE_MULTI["comment_state"]["yt_video_id"] = video_id
                if chat_id:
                    token, err = _social_access_token(acct, data)
                    if err:
                        errors["youtube"] = str(err)
                    else:
                        try:
                            params = {"liveChatId": chat_id,
                                      "part": "snippet,authorDetails",
                                      "maxResults": "200"}
                            if page_token:
                                params["pageToken"] = page_token
                            resp = requests.get(
                                "https://www.googleapis.com/youtube/v3/liveChat/messages",
                                params=params,
                                headers={"Authorization": "Bearer " + token},
                                timeout=20)
                            body = _social_http_ok(resp)
                            if resp.status_code != 200:
                                errors["youtube"] = _social_error_text(
                                    body, "YouTube কমেন্ট আনা যায়নি — অনুমতি লাগতে পারে।")
                                with _LIVE_LOCK:
                                    _LIVE_MULTI["comment_state"]["yt_chat_id"] = ""
                                    _LIVE_MULTI["comment_state"]["yt_page_token"] = ""
                            else:
                                new_rows += _live_parse_yt_comments(body)
                                with _LIVE_LOCK:
                                    _LIVE_MULTI["comment_state"]["yt_page_token"] = \
                                        str(body.get("nextPageToken") or page_token)
                            if video_id:
                                stats_resp = requests.get(
                                    "https://www.googleapis.com/youtube/v3/videos",
                                    params={"part": "liveStreamingDetails,statistics",
                                            "id": video_id},
                                    headers={"Authorization": "Bearer " + token},
                                    timeout=20)
                                stats_body = _social_http_ok(stats_resp)
                                items = stats_body.get("items") or []
                                if stats_resp.status_code == 200 and items:
                                    details = items[0].get("liveStreamingDetails") or {}
                                    statistics = items[0].get("statistics") or {}
                                    _live_set_dest_stats("youtube", {
                                        "viewers": _insights_number(details.get("concurrentViewers")),
                                        "likes": _insights_number(statistics.get("likeCount")),
                                        "comments": None,
                                    })
                        except Exception as exc:
                            errors["youtube"] = ("YouTube কমেন্ট আনতে "
                                                 "সংযোগ ব্যর্থ: " +
                                                 _social_clean_log(str(exc))[:200])
        with _LIVE_LOCK:
            _LIVE_MULTI["comments"] = _live_merge_comments(
                _LIVE_MULTI["comments"], new_rows)
            _LIVE_MULTI["comment_state"]["errors"] = errors
            _LIVE_MULTI["comment_state"]["last_poll"] = now
    with _LIVE_LOCK:
        comments = [dict(c) for c in _LIVE_MULTI["comments"]]
        errors = dict(_LIVE_MULTI["comment_state"].get("errors") or {})
    counts = {"all": len(comments),
              "facebook": sum(1 for c in comments if c["platform"] == "facebook"),
              "youtube": sum(1 for c in comments if c["platform"] == "youtube")}
    return {"comments": comments, "counts": counts, "errors": errors,
            "targets": targets}


def _live_set_dest_stats(destination, stats):
    with _LIVE_LOCK:
        state = _LIVE_MULTI["dests"].get(destination)
        if state is not None:
            current = dict(state.get("stats") or {})
            for key, value in (stats or {}).items():
                if value is not None:
                    current[key] = value
            state["stats"] = current


def _live_reply(target, text, pin=False):
    """Send a reply to all / Facebook only / YouTube only.
    Returns (ok, message, results) — per-target honest outcomes."""
    text = str(text or "").strip()[:1000]
    if not text:
        return False, "উত্তরের লেখা দিন।", []
    target = str(target or "all").strip()
    live_targets = _live_comment_targets()
    if target == "all":
        wanted = [p for p in _LIVE_COMMENT_PLATFORMS if p in live_targets]
    elif target in _LIVE_COMMENT_PLATFORMS:
        wanted = [target] if target in live_targets else []
    else:
        return False, "সঠিক জায়গা বাছুন — সবগুলোতে, Facebook, বা YouTube।", []
    if not wanted:
        return False, ("এখন Facebook/YouTube লাইভ চলছে না — উত্তর "
                       "পাঠানোর জায়গা নেই। TikTok/Instagram-এ কমেন্ট "
                       "API নেই।"), []
    # Make sure discovery has run so ids exist.
    _live_poll_comments(force=True)
    data = _social_load()
    results = []
    for platform in wanted:
        label = "Facebook" if platform == "facebook" else "YouTube"
        acct = next(iter(_social_accounts(platform)), None)
        if not acct:
            results.append({"platform": platform, "ok": False,
                            "message": label + " অ্যাকাউন্ট যুক্ত নেই।"})
            continue
        token, err = _social_access_token(acct, data)
        if err:
            results.append({"platform": platform, "ok": False,
                            "message": label + ": " + str(err)})
            continue
        try:
            if platform == "facebook":
                with _LIVE_LOCK:
                    live_id = _LIVE_MULTI["comment_state"].get("fb_live_id") or ""
                if not live_id:
                    results.append({"platform": platform, "ok": False,
                                    "message": "Facebook LIVE ভিডিও এখনো "
                                               "পাওয়া যায়নি — একটু পরে আবার চেষ্টা করুন।"})
                    continue
                resp = requests.post(
                    _social_graph_base() + "/" + live_id + "/comments",
                    data={"message": text, "access_token": token}, timeout=30)
                body = _social_http_ok(resp)
                if resp.status_code != 200 or not body.get("id"):
                    results.append({"platform": platform, "ok": False,
                                    "message": label + " উত্তর যায়নি: " +
                                    _social_error_text(body, f"HTTP {resp.status_code}")})
                    continue
                message = label + " উত্তর গেছে।"
                if pin:
                    pin_resp = requests.post(
                        _social_graph_base() + "/" + str(body["id"]),
                        data={"is_pinned": "true", "access_token": token},
                        timeout=30)
                    pin_body = _social_http_ok(pin_resp)
                    if pin_resp.status_code == 200 \
                            and not isinstance(pin_body.get("error"), dict):
                        message = label + " উত্তর গেছে ও পিন হয়েছে।"
                    else:
                        message = (label + " উত্তর গেছে; পিন করা যায়নি: " +
                                   _social_error_text(pin_body, f"HTTP {pin_resp.status_code}"))
                results.append({"platform": platform, "ok": True,
                                "message": message})
            else:
                with _LIVE_LOCK:
                    chat_id = _LIVE_MULTI["comment_state"].get("yt_chat_id") or ""
                if not chat_id:
                    results.append({"platform": platform, "ok": False,
                                    "message": "YouTube লাইভ চ্যাট এখনো "
                                               "পাওয়া যায়নি — একটু পরে আবার চেষ্টা করুন।"})
                    continue
                resp = requests.post(
                    "https://www.googleapis.com/youtube/v3/liveChat/messages",
                    params={"part": "snippet"},
                    json={"snippet": {
                        "liveChatId": chat_id, "type": "textMessageEvent",
                        "textMessageDetails": {"messageText": text}}},
                    headers={"Authorization": "Bearer " + token}, timeout=30)
                body = _social_http_ok(resp)
                if resp.status_code not in (200, 201) or not body.get("id"):
                    results.append({"platform": platform, "ok": False,
                                    "message": label + " উত্তর যায়নি: " +
                                    _social_error_text(body, f"HTTP {resp.status_code}") +
                                    " (YouTube উত্তরে বাড়তি অনুমতি লাগতে "
                                    "পারে — আবার Connect করে দেখুন।)"})
                    continue
                message = label + " উত্তর গেছে।"
                if pin:
                    message += " YouTube চ্যাটে API দিয়ে পিন করা যায় না।"
                results.append({"platform": platform, "ok": True,
                                "message": message})
        except Exception as exc:
            results.append({"platform": platform, "ok": False,
                            "message": label + " উত্তর যায়নি: " +
                            _social_clean_log(str(exc))[:200]})
    ok = any(r["ok"] for r in results)
    message = " ".join(r["message"] for r in results)
    with _LIVE_LOCK:
        _LIVE_MULTI["last_reply"] = message
    if ok:
        _live_poll_comments(force=True)
    return ok, message, results


# -- Routes: loop live -----------------------------------------------
@app.route("/admin/social/live", methods=["GET", "POST"])
def _admin_social_live_page():
    """LOOP_LIVE_V1: loop a finished video as a live stream. Admin
    only; every action is CSRF-checked. Stream keys are secrets —
    masked on screen, never logged, never in the repo."""
    denied = _admin_page_allowed()
    if denied:
        return denied
    message = ""
    if request.method == "POST":
        if not _admin_csrf_ok():
            abort(400)
        action = request.form.get("action", "").strip()
        keys = _live_load_keys()
        if action == "save_key":
            dest = request.form.get("destination", "").strip()
            if dest not in _LIVE_DESTINATIONS:
                message = "সঠিক গন্তব্য নির্বাচন করুন।"
            else:
                rtmp_url = request.form.get("rtmp_url", "").strip()
                stream_key = request.form.get("stream_key", "").strip()
                if not stream_key:
                    message = "Stream Key দিন — Key ছাড়া লাইভ চালু হবে না।"
                elif rtmp_url and not rtmp_url.startswith(("rtmp://", "rtmps://")):
                    message = "Server URL সঠিক নয় — rtmp:// বা rtmps:// দিয়ে শুরু হতে হবে।"
                else:
                    entry = keys.setdefault("destinations", {}).setdefault(dest, {})
                    if rtmp_url:
                        entry["rtmp_url"] = rtmp_url
                    elif not entry.get("rtmp_url"):
                        entry["rtmp_url"] = _LIVE_DESTINATIONS[dest].get("default_rtmp") or ""
                    entry["stream_key"] = stream_key
                    entry["updated_at"] = time.time()
                    _live_save_keys(keys)
                    message = (_LIVE_DESTINATIONS[dest]["label"] +
                               " — Stream Key সংরক্ষণ হয়েছে (Key কখনো দেখানো হবে না)।")
        elif action == "remove_key":
            dest = request.form.get("destination", "").strip()
            if dest in keys.get("destinations", {}):
                del keys["destinations"][dest]
                _live_save_keys(keys)
                message = "Key মুছে ফেলা হয়েছে — আবার লাইভ করতে নতুন Key বসাতে হবে।"
            else:
                message = "এই গন্তব্যের কোনো Key সংরক্ষিত নেই।"
        elif action == "set_youtube_restored":
            keys["youtube_restored"] = request.form.get("youtube_restored") == "1"
            _live_save_keys(keys)
            message = ("YouTube চ্যানেল ফিরে এসেছে বলে চিহ্নিত হয়েছে — এখন YouTube লাইভ "
                       "চালু করা যাবে।" if keys["youtube_restored"] else
                       "YouTube আবার বন্ধ হিসেবে চিহ্নিত হয়েছে — চ্যানেল ফিরে না আসা পর্যন্ত "
                       "YouTube লাইভ চালু হবে না।")
        elif action == "start":
            try:
                duration = int(request.form.get("duration", "0") or 0)
            except (TypeError, ValueError):
                duration = 0
            _ok, message = _live_start(
                request.form.get("video", ""),
                request.form.get("destination", ""),
                duration,
                request.form.get("label_on") == "1",
                request.form.get("session_key", ""),
                request.form.get("auto_reconnect") == "1")
        elif action == "stop":
            _ok, message = _live_stop()
        elif action == "start_multi":
            try:
                duration = int(request.form.get("duration", "0") or 0)
            except (TypeError, ValueError):
                duration = 0
            dests = request.form.getlist("destinations")
            session_keys = {d: request.form.get("session_key_" + d, "")
                            for d in _LIVE_DESTINATIONS}
            session_urls = {d: request.form.get("session_url_" + d, "")
                            for d in _LIVE_DESTINATIONS}
            _ok, message, _results = _live_multi_start(
                request.form.get("video", ""), dests, duration,
                request.form.get("label_on") == "1",
                session_keys, session_urls,
                request.form.get("auto_reconnect") == "1")
        elif action == "stop_multi":
            _ok, message = _live_multi_stop_all()
        elif action == "stop_one":
            _ok, message = _live_multi_stop_one(
                request.form.get("destination", ""))
        elif action == "clear_multi":
            _ok, message = _live_multi_clear()
        elif action == "restart_one":
            _ok, message = _live_multi_restart_one(
                request.form.get("destination", ""))
        elif action == "save_quick_replies":
            lines = request.form.get("quick_replies", "").splitlines()
            saved = _live_save_quick_replies(lines)
            message = ("দ্রুত উত্তরের লেখা সংরক্ষণ হয়েছে (" +
                       str(len(saved)) + "টি)।")
        else:
            message = "সঠিক কাজ নির্বাচন করুন।"
    videos = _social_finished_videos()
    keys = _live_load_keys()
    destinations = []
    for key, meta in _LIVE_DESTINATIONS.items():
        saved_url, saved_key = _live_destination_saved(key)
        destinations.append({
            "key": key, "label": meta["label"],
            "default_rtmp": meta.get("default_rtmp") or "",
            "persistent_key": meta.get("persistent_key"),
            "key_note": meta.get("key_note") or "",
            "guide": meta.get("guide") or [],
            "warning": meta.get("warning") or "",
            "saved_url": saved_url or meta.get("default_rtmp") or "",
            "saved_key_masked": _social_mask(saved_key) if saved_key else "—",
            "has_key": bool(saved_key),
        })
    accounts_by_platform = {}
    for acct in _social_public_accounts():
        accounts_by_platform.setdefault(acct["platform"], acct)
    for dest in destinations:
        acct = accounts_by_platform.get(dest["key"]) or {}
        dest["account_label"] = acct.get("label") or ""
        dest["account_picture"] = acct.get("picture_url") or ""
    titles = {v["name"]: str(v.get("title") or "") for v in videos}
    live_history = _live_history()
    for sess in live_history:
        sess["title"] = titles.get(str(sess.get("video") or ""), "")
        sess["started_display"] = _bn_datetime_display(
            sess.get("started_at_text") or "")
    state = _live_status()
    if isinstance(state.get("session"), dict) and state["session"].get("video"):
        state["session"]["title"] = titles.get(
            str(state["session"].get("video") or ""), "")
        state["session"]["started_display"] = _bn_datetime_display(
            state["session"].get("started_at_text") or "")
    return render_template(
        "admin_social_live.html", csrf=_admin_csrf(), message=message,
        videos=videos, destinations=destinations,
        durations=_LIVE_DURATIONS, state=state,
        history=live_history,
        youtube_restored=bool(keys.get("youtube_restored")),
        multi=_live_multi_status(),
        quick_replies=_live_quick_replies(),
        comment_targets=_live_comment_targets(),
    )


@app.route("/admin/social/live/status.json", methods=["GET"])
def _admin_social_live_status():
    """Live status for the page's clock/poll — no key, no RTMP URL."""
    denied = _admin_page_allowed()
    if denied:
        return denied
    state = _live_status()
    return jsonify({
        "status": state["status"], "elapsed_seconds": state["elapsed_seconds"],
        "elapsed_text": state["elapsed_text"],
        "connection_text": state["connection_text"],
        "reconnect_attempts": state["reconnect_attempts"],
        "loops": state["loops"], "loops_known": state["loops_known"],
        "last_error": state["last_error"],
        "multi": _live_multi_status(),
    })


@app.route("/admin/social/live/comments.json", methods=["GET"])
def _admin_social_live_comments():
    """Merged Facebook + YouTube live comments (polled, throttled).
    Admin only; no token/key in the payload."""
    denied = _admin_page_allowed()
    if denied:
        return denied
    payload = _live_poll_comments()
    payload["multi"] = _live_multi_status()
    return jsonify(payload)


@app.route("/admin/social/live/reply", methods=["POST"])
def _admin_social_live_reply():
    """Send a live reply to all / Facebook / YouTube. CSRF-checked;
    per-target honest results, never a fake sent."""
    denied = _admin_page_allowed()
    if denied:
        return denied
    if not _admin_csrf_ok():
        abort(400)
    ok, message, results = _live_reply(
        request.form.get("target", "all"),
        request.form.get("text", ""),
        request.form.get("pin") == "1")
    return jsonify({"ok": ok, "message": message, "results": results})


# -- Routes ---------------------------------------------------------------
# SOCIAL_DESIGN_V1: the two social pages (admin_social.html,
# admin_social_post.html) are a professional redesign — platform cards
# with brand-colour accents, and a two-column composer with a sticky
# phone-frame preview. Design only: every route, field, id, limit and
# behaviour below is unchanged.
# SOCIAL_FIXES_V1: selected-video preview, thumbnail source choice
# (frame / product photo / upload), Facebook Page picture, and the
# goince-admin skin (floating cards, light shadow, gold accent).
# SOCIAL_FRAMEPICK_V1: frame-picker thumbnail (scrubber + 3 suggested
# frames, YouTube exact frame + TikTok video_cover_timestamp_ms) and a
# real playing video inside every per-platform preview tab.

# SOCIAL_SAAS_UI_V1 (2026-12-20, donal picked Variant 3 SaaS Dashboard
# layout, kept in the current Midnight Neon UI): the /admin/social stat
# strip + meta rows are computed from real local records only — connected
# accounts, post history, scheduled posts. A number with no data behind
# it is shown as ০ with an honest sub-line, and a sparkline is drawn only
# when the underlying series actually exists. Nothing is invented.
def _spark_points(values, width=96, height=32):
    """SVG polyline points for a small real series; '' when there is no
    series worth drawing (empty, or all zeros)."""
    vals = [float(v or 0) for v in (values or [])]
    if len(vals) < 2 or max(vals) <= 0:
        return ""
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    pts = []
    for i, v in enumerate(vals):
        x = width * i / (len(vals) - 1)
        y = height - 4 - (v - lo) * (height - 10) / span
        pts.append("%.1f,%.1f" % (x, y))
    return " ".join(pts)


def _bn_relative_day_text(epoch, now=None):
    """Epoch -> 'আজ' / 'গতকাল' / '৩ দিন আগে' / Bangla date (Dhaka)."""
    epoch = _safe_float(epoch, 0.0)
    if not epoch:
        return ""
    now = float(now if now is not None else time.time())
    day = _sched_dt.datetime.fromtimestamp(epoch, tz=_SCHEDULED_TZ).date()
    today = _sched_dt.datetime.fromtimestamp(now, tz=_SCHEDULED_TZ).date()
    delta = (today - day).days
    if delta <= 0:
        return "আজ"
    if delta == 1:
        return "গতকাল"
    if delta < 30:
        return "%s দিন আগে" % _bn_digits(delta)
    return _bn_date_parts(day.year, day.month, day.day)


def _social_dashboard_stats(connected, scheduled_posts, history, now=None):
    now = float(now if now is not None else time.time())
    today_dt = _sched_dt.datetime.fromtimestamp(now, tz=_SCHEDULED_TZ)
    today = today_dt.date()
    week_start = (today_dt - _sched_dt.timedelta(
        days=today_dt.weekday())).replace(hour=0, minute=0, second=0,
                                           microsecond=0)
    week_end = week_start + _sched_dt.timedelta(days=7)
    prev_start = week_start - _sched_dt.timedelta(days=7)

    def _day(epoch):
        return _sched_dt.datetime.fromtimestamp(
            float(epoch), tz=_SCHEDULED_TZ).date()

    # -- connected accounts -------------------------------------------
    added_known = [a for a in connected if a.get("added_at")]
    added_month = sum(
        1 for a in added_known
        if _day(a["added_at"]).year == today.year
        and _day(a["added_at"]).month == today.month)
    platforms_active = len({a.get("platform") for a in connected
                            if a.get("platform")})
    if added_month:
        connected_sub = "▲ এই মাসে %sটি যুক্ত হয়েছে" % _bn_digits(added_month)
    elif connected:
        connected_sub = "%sটি প্ল্যাটফর্ম সক্রিয়" % _bn_digits(platforms_active)
    else:
        connected_sub = "নিচ থেকে প্রথম অ্যাকাউন্ট যুক্ত করুন"
    connected_series = []
    if added_known:
        base = len(connected) - sum(
            1 for a in added_known
            if _day(a["added_at"]) > today - _sched_dt.timedelta(days=7))
        for offset in range(6, -1, -1):
            day = today - _sched_dt.timedelta(days=offset)
            connected_series.append(base + sum(
                1 for a in added_known if _day(a["added_at"]) <= day
                and _day(a["added_at"]) > today - _sched_dt.timedelta(days=7)))

    # -- posts this week (successful per-account results) -------------
    def _sent_results(start_ts, end_ts):
        total = 0
        for entry in history or []:
            stamp = _safe_float(entry.get("created_at"), 0.0)
            if not stamp or not (start_ts <= stamp < end_ts):
                continue
            total += sum(1 for r in entry.get("results") or []
                         if isinstance(r, dict) and _result_state(r) == "sent")
        return total

    posts_week = _sent_results(week_start.timestamp(), week_end.timestamp())
    posts_prev = _sent_results(prev_start.timestamp(), week_start.timestamp())
    if not history:
        posts_sub = "এখনো পোস্ট হিস্ট্রি নেই"
    elif posts_week > posts_prev:
        posts_sub = "▲ আগের সপ্তাহের চেয়ে %sটি বেশি" % _bn_digits(
            posts_week - posts_prev)
    elif posts_week < posts_prev:
        posts_sub = "▼ আগের সপ্তাহের চেয়ে %sটি কম" % _bn_digits(
            posts_prev - posts_week)
    else:
        posts_sub = "আগের সপ্তাহের সমান"
    posts_series = []
    for offset in range(6, -1, -1):
        day = today - _sched_dt.timedelta(days=offset)
        start = _sched_dt.datetime(day.year, day.month, day.day,
                                   tzinfo=_SCHEDULED_TZ).timestamp()
        posts_series.append(_sent_results(start, start + 86400))

    # -- scheduled waiting ---------------------------------------------
    waiting = [p for p in (scheduled_posts or [])
               if isinstance(p, dict) and p.get("status") == "scheduled"]
    waiting.sort(key=lambda p: _safe_float(p.get("scheduled_at"), 0.0))
    if waiting:
        nxt = waiting[0]
        nxt_at = _safe_float(nxt.get("scheduled_at"), 0.0)
        nxt_label = _schedule_day_label(nxt_at, now) if nxt_at else ""
        nxt_time = ""
        if nxt_at:
            dt = _sched_dt.datetime.fromtimestamp(nxt_at, tz=_SCHEDULED_TZ)
            nxt_time = _bn_time_text(dt.hour, dt.minute)
            if nxt_time.endswith(":০০"):
                nxt_time = nxt_time[:-3] + "টা"
        scheduled_sub = "পরেরটা %s %s" % (nxt_label, nxt_time)
        scheduled_sub = scheduled_sub.strip()
    else:
        scheduled_sub = "কিছু অপেক্ষায় নেই"
    scheduled_series = []
    for offset in range(7):
        day = today + _sched_dt.timedelta(days=offset)
        scheduled_series.append(sum(
            1 for p in waiting
            if _safe_float(p.get("scheduled_at"), 0.0)
            and _day(p["scheduled_at"]) == day))

    # -- warnings --------------------------------------------------------
    warnings = []
    for a in connected:
        reason = ""
        if a.get("expired"):
            reason = "টোকেনের মেয়াদ শেষ"
        elif a.get("last_test_ok") is False:
            reason = "শেষ টেস্ট ব্যর্থ"
        elif a.get("expires_days") is not None and a["expires_days"] <= 7:
            reason = "টোকেন %s দিন বাকি" % _bn_digits(
                max(1, a["expires_days"]))
        elif a.get("expiry_warning"):
            reason = ("টেস্ট করা হয়নি" if "টেস্ট করা হয়নি" in a["expiry_warning"]
                      else "যাচাই দরকার")
        if reason:
            warnings.append({"label": a.get("label") or "",
                             "platform": a.get("platform") or "",
                             "reason": reason})
    if warnings:
        warning_sub = "%s · %s" % (warnings[0]["label"], warnings[0]["reason"])
        if len(warnings) > 1:
            warning_sub += " (+আরও %sটি)" % _bn_digits(len(warnings) - 1)
    elif connected:
        warning_sub = "সব অ্যাকাউন্ট ঠিক আছে"
    else:
        warning_sub = "অ্যাকাউন্ট যুক্ত হলে এখানে দেখাবে"

    # -- last successful post per account --------------------------------
    last_post = {}
    for entry in history or []:
        stamp = _safe_float(entry.get("created_at"), 0.0)
        if not stamp:
            continue
        for r in entry.get("results") or []:
            if not isinstance(r, dict) or _result_state(r) != "sent":
                continue
            aid = str(r.get("account_id") or "")
            if aid and stamp > last_post.get(aid, 0):
                last_post[aid] = stamp
    last_post_text = {aid: _bn_relative_day_text(ts, now)
                      for aid, ts in last_post.items()}

    return {
        "connected": len(connected),
        "connected_bn": _bn_digits(len(connected)),
        "connected_sub": connected_sub,
        "connected_spark": _spark_points(connected_series),
        "platforms_active": platforms_active,
        "posts_week": posts_week,
        "posts_week_bn": _bn_digits(posts_week),
        "posts_sub": posts_sub,
        "posts_spark": _spark_points(posts_series) if history else "",
        "scheduled": len(waiting),
        "scheduled_bn": _bn_digits(len(waiting)),
        "scheduled_sub": scheduled_sub,
        "scheduled_spark": _spark_points(scheduled_series),
        "warnings": len(warnings),
        "warnings_bn": _bn_digits(len(warnings)),
        "warning_sub": warning_sub,
        "warning_labels": warnings,
        "last_post_text": last_post_text,
        "has_history": bool(history),
    }


@app.route("/admin/social", methods=["GET", "POST"])
def _admin_social_page():
    denied = _admin_page_allowed()
    if denied:
        return denied
    message = session.pop("_admin_flash_message", "")
    data = _social_load()
    # SOCIAL_REMOVE_SAFETY_V1: after a removal, this carries the platform
    # whose connect form the flash's "আবার যুক্ত করুন" button jumps to.
    readd = None
    # FACEBOOK_TOKEN_PASTE_V1: pages staged for picking after a pasted
    # user token was validated (rendered inside the Facebook card).
    fb_paste_pages = None
    if request.method == "POST":
        if not _admin_csrf_ok():
            abort(400)
        action = request.form.get("action", "")
        if action == "save_client":
            platform = request.form.get("platform", "").strip()
            client_id = request.form.get("client_id", "").strip()
            client_secret = request.form.get("client_secret", "").strip()
            if platform not in ("facebook", "instagram", "tiktok", "youtube"):
                message = "সঠিক প্ল্যাটফর্ম নির্বাচন করুন।"
            elif not client_id or not client_secret:
                message = "Client ID ও Client Secret — দুটিই দিতে হবে।"
            elif len(client_id) > 512 or len(client_secret) > 4096:
                message = "Client ID / Secret অস্বাভাবিক দীর্ঘ।"
            else:
                data.setdefault("clients", {})[platform] = {"client_id": client_id, "client_secret": client_secret}
                _social_save(data)
                message = _SOCIAL_PLATFORMS[platform]["label"] + "-এর Client ID/Secret সংরক্ষণ হয়েছে। এখন Connect চাপুন।"
        elif action == "save_telegram":
            bot_token = request.form.get("bot_token", "").strip()
            chat_id = request.form.get("chat_id", "").strip()
            if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,}", bot_token or ""):
                message = "সঠিক Telegram bot token দিন (BotFather যেটা দিয়েছে, যেমন 123456:ABC… )।"
            elif not chat_id or len(chat_id) > 100:
                message = "Channel/Group-এর username (@channel) বা chat ID দিন।"
            else:
                data = _social_load()
                ok, test_msg = _social_test_account(
                    {"platform": "telegram", "access_token": bot_token}, data)
                if not ok:
                    message = "Telegram bot যাচাই ব্যর্থ: " + test_msg
                else:
                    tg_extra = {"chat_id": chat_id}
                    if _social_telegram_has_photo(bot_token, chat_id):
                        tg_extra["picture_url"] = \
                            "/admin/social/avatar/telegram:" + chat_id
                    _social_save_accounts(data, [{
                        "id": "telegram:" + chat_id, "platform": "telegram",
                        "label": "Telegram " + chat_id, "remote_id": chat_id,
                        "access_token": bot_token, "expires_at": None,
                        "extra": tg_extra}])
                    message = "Telegram সংযোগ হয়েছে (" + test_msg + ")। Bot-কে channel-এ Admin বানাতে ভুলবেন না।"
        elif action == "remove_account":
            # SOCIAL_REMOVE_SAFETY_V1: Remove deletes ONLY this account
            # row (its token). The saved Client ID/Secret is untouched,
            # so re-adding needs just the token step / Connect again —
            # the flash below says exactly that, with a button to the
            # form. Verified 2026-12-02 against _social_load/_social_save.
            account_id = request.form.get("account_id", "").strip()
            removed = _social_account(account_id)
            before = len(data.get("accounts", []))
            data["accounts"] = [a for a in data.get("accounts", [])
                                if isinstance(a, dict) and str(a.get("id") or "") != account_id]
            if len(data["accounts"]) == before:
                message = "অ্যাকাউন্ট পাওয়া যায়নি।"
            else:
                _social_save(data)
                platform = str(removed.get("platform") or "") if removed else ""
                label = str(removed.get("label") or removed.get("remote_id") or account_id) if removed else account_id
                clients = data.get("clients", {}) if isinstance(data.get("clients"), dict) else {}
                saved_client = clients.get(platform, {}) if platform else {}
                client_saved = bool(str(saved_client.get("client_id") or "").strip()
                                    and str(saved_client.get("client_secret") or "").strip())
                if platform == "facebook":
                    if client_saved:
                        message = (f"“{label}” মুছে ফেলা হয়েছে। Client ID/Secret বসানোই আছে — "
                                   "নিচে 'Token দিয়ে যুক্ত করুন'-এ নতুন token বসালেই আবার যুক্ত হবে।")
                    else:
                        message = (f"“{label}” মুছে ফেলা হয়েছে। "
                                   "আবার যুক্ত করতে নিচে 'Token দিয়ে যুক্ত করুন'-এ নতুন token বসান।")
                elif platform == "instagram":
                    message = (f"“{label}” মুছে ফেলা হয়েছে। "
                               "আবার যুক্ত করতে নিচে 'Token দিয়ে যুক্ত করুন'-এ নতুন token বসান।")
                elif platform in ("tiktok", "youtube"):
                    if client_saved:
                        message = (f"“{label}” মুছে ফেলা হয়েছে। Client ID/Secret বসানোই আছে — "
                                   "Connect চাপলেই আবার যুক্ত হবে।")
                    else:
                        message = (f"“{label}” মুছে ফেলা হয়েছে। "
                                   "আবার যুক্ত করতে Client ID/Secret বসিয়ে Connect চাপুন।")
                elif platform == "telegram":
                    message = (f"“{label}” মুছে ফেলা হয়েছে। "
                               "আবার যুক্ত করতে নিচে bot token ও channel আবার বসান।")
                else:
                    message = f"“{label}” মুছে ফেলা হয়েছে। আবার Connect করলে নতুন করে যোগ হবে।"
                readd = {"platform": platform or "facebook",
                         "anchor": _social_readd_anchor(platform or "facebook")}
        elif action == "remove_client":
            platform = request.form.get("platform", "").strip()
            if platform in data.get("clients", {}):
                data["clients"].pop(platform, None)
                _social_save(data)
                message = (_SOCIAL_PLATFORMS.get(platform, {}).get("label", platform)
                           + "-এর Client ID/Secret মুছে ফেলা হয়েছে। যুক্ত করা অ্যাকাউন্টগুলো থাকবে — "
                             "আবার Connect করতে হলে Client ID/Secret আবার বসাতে হবে।")
                readd = {"platform": platform, "anchor": "platform-" + platform}
            else:
                message = "এই প্ল্যাটফর্মের Client বসানো নেই।"
        elif action == "paste_facebook_token":
            # FACEBOOK_TOKEN_PASTE_V1: validate a pasted Meta token.
            token = request.form.get("fb_token", "").strip()
            if not token:
                message = "Facebook token দিন — Graph API Explorer থেকে নেওয়া token এখানে বসান।"
            elif len(token) > 4096:
                message = "Token অস্বাভাবিক দীর্ঘ।"
            else:
                kind, payload, msg = _social_fb_paste(token)
                message = msg
                if kind == "pick":
                    session["_social_fb_paste"] = payload["paste_id"]
                    fb_paste_pages = payload["pages"]
                elif kind == "saved":
                    session.pop("_social_fb_paste", None)
        elif action == "paste_instagram_token":
            # INSTAGRAM_TOKEN_PASTE_V1: validate a pasted Meta token,
            # resolve instagram_business_account, save + auto-Test.
            token = "".join(request.form.get("ig_token", "").split())
            if not token:
                message = "Instagram token দিন — Graph API Explorer থেকে নেওয়া token এখানে বসান।"
            elif len(token) > 4096:
                message = "Token অস্বাভাবিক দীর্ঘ।"
            else:
                _kind, _count, message = _social_ig_paste(token)
        elif action == "save_pasted_pages":
            # FACEBOOK_TOKEN_PASTE_V1: save the picked Pages from the
            # staged token (server-side temp file, deleted after use).
            paste_id = str(session.get("_social_fb_paste") or "")
            pending = _social_fb_paste_load(paste_id)
            if not pending:
                message = "Page বাছাইয়ের তথ্য মেয়াদোত্তীর্ণ হয়েছে — আবার token বসিয়ে যাচাই করুন।"
            else:
                chosen = set(request.form.getlist("page_ids") or [])
                pages = [p for p in pending.get("pages", [])
                         if isinstance(p, dict) and str(p.get("id") or "") in chosen
                         and p.get("access_token")]
                if not pages:
                    message = "কমপক্ষে একটি Page টিক দিন।"
                    fb_paste_pages = [{"id": str(p["id"]), "name": str(p.get("name") or p["id"])}
                                      for p in pending.get("pages", []) if isinstance(p, dict)]
                else:
                    data = _social_load()
                    # SOCIAL_FIXES_V1: store each Page's picture at
                    # connect time (Test re-fetches it later). A failed
                    # fetch leaves it empty — the UI shows the Page's
                    # initial letter instead.
                    new_accounts = []
                    for p in pages:
                        page_id = str(p["id"])
                        extra = {"page_name": str(p.get("name") or ""), "auth_method": "token",
                                 "token_kind": str(pending.get("token_kind") or "")}
                        pic = _social_fb_page_picture(str(p["access_token"]), page_id)
                        if pic:
                            extra["picture_url"] = pic
                        new_accounts.append({
                            "id": "facebook:" + page_id, "platform": "facebook",
                            "label": str(p.get("name") or p["id"]), "remote_id": page_id,
                            "access_token": str(p["access_token"]), "expires_at": None,
                            "extra": extra})
                    count = _social_save_accounts(data, new_accounts)
                    _social_fb_paste_drop(paste_id)
                    session.pop("_social_fb_paste", None)
                    # FB_TOKEN_SESSION_V1: the short-lived warning
                    # used to vanish at this final step, and Test
                    # then failed on a token the user thought was
                    # fresh. Keep the warning and auto-Test now.
                    message = f"{count}টি Facebook Page যুক্ত হয়েছে।"
                    if str(pending.get("token_kind") or "") == "short_lived":
                        message += (" সতর্কতা: token long-lived হয়নি "
                                    "(Client ID/Secret মিলছে কিনা দেখুন) — "
                                    "Facebook session বদলালেই আবার "
                                    "code 190 আসতে পারে।")
                    saved_acct = _social_account(new_accounts[0]["id"])
                    if saved_acct:
                        ok, test_msg = _social_test_account(saved_acct, _social_load())
                        message += (" Test: " + ("✅ সংযোগ ঠিক আছে।" if ok
                                                  else "❌ " + test_msg))
        elif action == "test_account":
            account_id = request.form.get("account_id", "").strip()
            acct = _social_account(account_id)
            if not acct:
                message = "অ্যাকাউন্ট পাওয়া যায়নি।"
            else:
                ok, test_msg = _social_test_account(acct, data)
                message = ("✅ " if ok else "❌ ") + _SOCIAL_PLATFORMS.get(
                    str(acct.get("platform") or ""), {}).get("label", "") + ": " + test_msg
        else:
            abort(400)
        data = _social_load()
    # FACEBOOK_TOKEN_PASTE_V1: keep the picker visible on a fresh load
    # while the staged token is still valid (30 minutes).
    if not fb_paste_pages:
        paste_id = str(session.get("_social_fb_paste") or "")
        if paste_id:
            pending = _social_fb_paste_load(paste_id)
            if pending:
                fb_paste_pages = [{"id": str(p["id"]), "name": str(p.get("name") or p["id"])}
                                  for p in pending.get("pages", []) if isinstance(p, dict)]
            else:
                session.pop("_social_fb_paste", None)
    platforms = []
    for key, meta in _SOCIAL_PLATFORMS.items():
        # Instagram shares the Meta app: show the client that Connect
        # will actually use, not only an Instagram-specific entry.
        client = _social_meta_client(key) if meta["kind"] == "oauth" else {}
        platforms.append({
            "key": key, "label": meta["label"], "kind": meta["kind"],
            "accounts": _social_public_accounts(key),
            "readd_hint": _SOCIAL_READD_HINT.get(key, ""),
            "client_configured": bool(str(client.get("client_id") or "").strip()
                                      and str(client.get("client_secret") or "").strip()),
            "masked_client_id": _social_mask(client.get("client_id") or ""),
            "redirect_uri": _social_redirect_uri(key) if meta["kind"] == "oauth" else "",
        })
    connected = _social_public_accounts()
    # SOCIAL_SAAS_UI_V1: real stat strip + last-post meta rows.
    dashboard = _social_dashboard_stats(
        connected, _schedule_load().get("posts", []), _post_history())
    for _acct in connected:
        _acct["last_post_text"] = dashboard["last_post_text"].get(
            _acct["id"], "")
    for _plat in platforms:
        for _acct in _plat["accounts"]:
            _acct["last_post_text"] = dashboard["last_post_text"].get(
                _acct["id"], "")
    return render_template(
        "admin_social.html", csrf=_admin_csrf(), message=message,
        platforms=platforms, dashboard=dashboard,
        manual_only=[{"key": k, "name": _SOCIAL_MANUAL_NAMES.get(k, k),
                      "line": v} for k, v in _SOCIAL_MANUAL_ONLY.items()],
        fb_paste_pages=fb_paste_pages, readd=readd,
        connected=connected, videos=_social_finished_videos(),
        scheduled_count=dashboard["scheduled"],
    )


@app.route("/admin/social/connect/<platform>", methods=["GET"])
def _social_connect(platform):
    denied = _admin_page_allowed()
    if denied:
        return denied
    if platform not in _SOCIAL_PLATFORMS or _SOCIAL_PLATFORMS[platform]["kind"] != "oauth":
        abort(404)
    client = _social_meta_client(platform)
    if not str(client.get("client_id") or "").strip() or not str(client.get("client_secret") or "").strip():
        session["_admin_flash_message"] = "আগে " + _SOCIAL_PLATFORMS[platform]["label"] + "-এর Client ID ও Secret সংরক্ষণ করুন, তারপর Connect চাপুন।"
        return redirect(url_for("_admin_social_page"))
    state = _admin_secrets.token_urlsafe(24)
    # TIKTOK_PKCE_V1: fresh verifier per connect attempt, kept only in
    # the session until the callback exchanges the code.
    code_verifier = _tiktok_pkce_pair()[0] if platform == "tiktok" else ""
    session["_social_oauth_state"] = {"platform": platform, "state": state,
                                      "code_verifier": code_verifier}
    return redirect(_social_auth_url(platform, client, state, code_verifier))


@app.route("/admin/social/callback/<platform>", methods=["GET"])
def _social_callback(platform):
    denied = _admin_page_allowed()
    if denied:
        return denied
    if platform not in _SOCIAL_PLATFORMS or _SOCIAL_PLATFORMS[platform]["kind"] != "oauth":
        abort(404)
    saved_state = session.pop("_social_oauth_state", {}) or {}
    if not isinstance(saved_state, dict) or saved_state.get("platform") != platform \
            or not saved_state.get("state") \
            or saved_state.get("state") != request.args.get("state", ""):
        session["_admin_flash_message"] = "OAuth যাচাই ব্যর্থ (state মেলেনি) — আবার Connect চাপুন।"
        return redirect(url_for("_admin_social_page"))
    provider_error = request.args.get("error_description") or request.args.get("error") or ""
    if provider_error:
        session["_admin_flash_message"] = "Connect বাতিল/ব্যর্থ: " + provider_error[:300]
        return redirect(url_for("_admin_social_page"))
    code = request.args.get("code", "")
    if not code:
        session["_admin_flash_message"] = "Provider থেকে কোনো code আসেনি — আবার Connect চাপুন।"
        return redirect(url_for("_admin_social_page"))
    client = _social_meta_client(platform)
    tokens, err = _social_exchange_code(
        platform, client, code,
        code_verifier=str(saved_state.get("code_verifier") or ""))
    if err:
        session["_admin_flash_message"] = "Token নেওয়া যায়নি: " + _social_clean_log(err)[:300]
        return redirect(url_for("_admin_social_page"))
    data = _social_load()
    try:
        if platform in ("facebook", "instagram"):
            user_token = str(tokens["access_token"])
            long_token, expires_in, long_ok, _long_err = \
                _social_facebook_long_lived(client, user_token)
            resp = requests.get(_social_graph_base() + "/me/accounts",
                                params={"fields": "id,name,access_token", "access_token": long_token},
                                timeout=30)
            body = _social_http_ok(resp)
            pages = body.get("data") if isinstance(body.get("data"), list) else []
            if resp.status_code != 200 or not pages:
                session["_admin_flash_message"] = "কোনো Facebook Page পাওয়া যায়নি: " + _social_error_text(body, "Page list খালি")[:300]
                return redirect(url_for("_admin_social_page"))
            new_accounts = []
            for page in pages:
                if not isinstance(page, dict) or not page.get("id"):
                    continue
                page_token = str(page.get("access_token") or "")
                if platform == "facebook":
                    # SOCIAL_FIXES_V1: store the Page picture at connect
                    # time (Test re-fetches it later). A failed fetch
                    # leaves picture_url empty — the UI shows the
                    # Page's initial letter instead.
                    extra = {"page_name": str(page.get("name") or ""),
                             "token_kind": "long_lived" if long_ok else "short_lived"}
                    pic = _social_fb_page_picture(page_token, str(page["id"]))
                    if pic:
                        extra["picture_url"] = pic
                    new_accounts.append({
                        "id": "facebook:" + str(page["id"]), "platform": "facebook",
                        "label": str(page.get("name") or page["id"]), "remote_id": str(page["id"]),
                        "access_token": page_token, "expires_at": None,
                        "extra": extra})
                else:
                    ig_resp = requests.get(
                        _social_graph_base() + "/" + str(page["id"]),
                        params={"fields": "instagram_business_account{id,username,profile_picture_url}",
                                "access_token": page_token}, timeout=30)
                    ig_body = _social_http_ok(ig_resp)
                    ig_acct = ig_body.get("instagram_business_account") if isinstance(ig_body, dict) else None
                    if isinstance(ig_acct, dict) and ig_acct.get("id"):
                        ig_extra = {"page_id": str(page["id"]),
                                    "page_name": str(page.get("name") or "")}
                        ig_pic = str(ig_acct.get("profile_picture_url") or "")
                        if ig_pic.startswith("https://"):
                            ig_extra["picture_url"] = ig_pic
                        new_accounts.append({
                            "id": "instagram:" + str(ig_acct["id"]), "platform": "instagram",
                            "label": "@" + str(ig_acct.get("username") or ig_acct["id"]),
                            "remote_id": str(ig_acct["id"]), "access_token": page_token,
                            "expires_at": None,
                            "extra": ig_extra})
            if not new_accounts:
                session["_admin_flash_message"] = ("Instagram: কোনো Page-এর সঙ্গে Business/Creator Instagram অ্যাকাউন্ট "
                                                   "যুক্ত নেই। Page Settings → Linked accounts থেকে Instagram যুক্ত করুন।")
            else:
                count = _social_save_accounts(data, new_accounts)
                session["_admin_flash_message"] = f"{_SOCIAL_PLATFORMS[platform]['label']}: {count}টি অ্যাকাউন্ট যুক্ত হয়েছে।"
        elif platform == "tiktok":
            token = str(tokens["access_token"])
            resp = requests.get(
                "https://open.tiktokapis.com/v2/user/info/?fields=open_id,display_name,avatar_url",
                headers={"Authorization": "Bearer " + token}, timeout=30)
            body = _social_http_ok(resp)
            user = body.get("data", {}).get("user", {}) if isinstance(body.get("data"), dict) else {}
            open_id = str(tokens.get("open_id") or user.get("open_id") or "tiktok")
            tt_extra = {}
            tt_pic = str(user.get("avatar_url") or "")
            if tt_pic.startswith("https://"):
                tt_extra["picture_url"] = tt_pic
            _social_save_accounts(data, [{
                "id": "tiktok:" + open_id, "platform": "tiktok",
                "label": str(user.get("display_name") or open_id), "remote_id": open_id,
                "access_token": token, "refresh_token": tokens.get("refresh_token"),
                "expires_at": time.time() + int(tokens.get("expires_in") or 86400),
                "refresh_expires_at": (time.time() + int(tokens["refresh_expires_in"]))
                if tokens.get("refresh_expires_in") else None,
                "extra": tt_extra}])
            session["_admin_flash_message"] = "TikTok অ্যাকাউন্ট যুক্ত হয়েছে।"
        elif platform == "youtube":
            token = str(tokens["access_token"])
            resp = requests.get("https://www.googleapis.com/youtube/v3/channels",
                                params={"part": "snippet", "mine": "true"},
                                headers={"Authorization": "Bearer " + token}, timeout=30)
            body = _social_http_ok(resp)
            items = body.get("items") if isinstance(body.get("items"), list) else []
            if resp.status_code != 200 or not items:
                session["_admin_flash_message"] = "YouTube channel পাওয়া যায়নি: " + _social_error_text(body, "channel list খালি")[:300]
                return redirect(url_for("_admin_social_page"))
            new_accounts = []
            for item in items:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                yt_extra = {}
                yt_pic = _social_youtube_picture(item.get("snippet"))
                if yt_pic:
                    yt_extra["picture_url"] = yt_pic
                new_accounts.append({
                    "id": "youtube:" + str(item["id"]), "platform": "youtube",
                    "label": str(item.get("snippet", {}).get("title") or item["id"]),
                    "remote_id": str(item["id"]), "access_token": token,
                    "refresh_token": tokens.get("refresh_token"),
                    "expires_at": time.time() + int(tokens.get("expires_in") or 3600),
                    "extra": yt_extra})
            count = _social_save_accounts(data, new_accounts)
            session["_admin_flash_message"] = f"YouTube: {count}টি channel যুক্ত হয়েছে।"
    except Exception as exc:
        session["_admin_flash_message"] = "Connect-এর পর অ্যাকাউন্ট পড়া যায়নি: " + _social_clean_log(str(exc))[:300]
    return redirect(url_for("_admin_social_page"))


@app.route("/admin/social/avatar/<path:account_id>", methods=["GET"])
def _social_avatar(account_id):
    """Telegram channel/group profile photo, proxied server-side:
    Telegram file URLs embed the bot token, so the token is used
    here only and never reaches the browser. Admin only."""
    denied = _admin_page_allowed()
    if denied:
        return denied
    acct = _social_account(account_id)
    if not acct or acct.get("platform") != "telegram":
        abort(404)
    bot_token = str(acct.get("access_token") or "")
    chat_id = str(acct.get("remote_id") or "")
    try:
        resp = requests.get(
            "https://api.telegram.org/bot" + bot_token + "/getChat",
            params={"chat_id": chat_id}, timeout=30)
        body = _social_http_ok(resp)
        photo = ((body.get("result") or {}).get("photo") or {})
        file_id = str(photo.get("big_file_id") or "")
        if not file_id:
            abort(404)
        resp = requests.get(
            "https://api.telegram.org/bot" + bot_token + "/getFile",
            params={"file_id": file_id}, timeout=30)
        body = _social_http_ok(resp)
        file_path = str((body.get("result") or {}).get("file_path") or "")
        if not file_path or ".." in file_path:
            abort(404)
        img = requests.get(
            "https://api.telegram.org/file/bot" + bot_token + "/" + file_path,
            timeout=30)
        if img.status_code != 200 or not img.content:
            abort(404)
        return Response(
            img.content,
            mimetype=img.headers.get("Content-Type") or "image/jpeg",
            headers={"Cache-Control": "private, max-age=3600"})
    except Exception:
        abort(404)


@app.route("/admin/social/post", methods=["GET", "POST"])
def _admin_social_post_page():
    denied = _admin_page_allowed()
    if denied:
        return denied
    videos = _social_finished_videos()
    accounts = _social_public_accounts()
    # SOCIAL_POST_FIELDS_V1: accounts grouped by platform for selection;
    # a platform with no account shows a "connect first" link instead.
    platforms = [
        {"key": key, "label": meta["label"], "accounts": _social_public_accounts(key)}
        for key, meta in _SOCIAL_PLATFORMS.items()
    ]
    message = ""
    results = None
    selected_name = ""
    selected_job_id = ""
    caption = ""
    video_info = None
    warnings = []
    fields = None
    thumb_url = ""
    thumb_path = None
    # SOCIAL_FIXES_V1: thumbnail source choice (frame / product photo /
    # upload) + the selected video's size for the preview line.
    # SOCIAL_FRAMEPICK_V1: "framepick" — a frame the user picked from
    # the video itself (scrubber / suggested frames); its timestamp in
    # milliseconds goes to YouTube (exact frame via thumbnails.set) and
    # TikTok (video_cover_timestamp_ms). The extracted frame itself
    # also goes to Facebook as the `thumb` part (SOCIAL_FB_THUMB_V1).
    thumb_source = "frame"
    cover_ms = 0
    # SOCIAL_SCHEDULE_V1: "now" / "schedule" + the picked Dhaka time;
    # the POST branch overwrites both, the template keeps them on a
    # failed submit so the user does not lose the chosen mode/time.
    post_mode = "now"
    schedule_at_raw = ""
    selected_accounts = []
    duplicate_warning = []
    product_photo_url = ""
    product_photo_available = False
    selected_size = ""
    product_url = ""
    first_comment = {"enabled": True, "text": ""}
    current_draft_id = ""
    draft_fields = None
    result_entry_id = ""
    retry_labels = []
    processing_labels = []
    try:
        if request.method == "GET":
            selected_job_id = request.args.get("job_id", "").strip()
            selected_name = request.args.get("video", "").strip()
            if selected_job_id and re.fullmatch(r"[a-f0-9]{32}", selected_job_id):
                with _AD_VIDEO_JOBS_LOCK:
                    job = _AD_VIDEO_JOBS.get(selected_job_id)
                if isinstance(job, dict):
                    caption = _social_caption_for_job(job)
                    video_name = Path(str(job.get("video") or "")).name
                    if video_name:
                        selected_name = video_name
            draft = _post_draft(request.args.get("draft", ""))
            if draft:
                current_draft_id = str(draft.get("id") or "")
                selected_name = str(draft.get("video") or selected_name)
                caption = str(draft.get("caption") or "")
                selected_accounts = list(draft.get("accounts") or [])
                draft_fields = dict(draft.get("fields") or {})
                thumb_source = str(draft.get("thumb_source") or "frame")
                cover_ms = int(draft.get("cover_ms") or 0)
                post_mode = str(draft.get("post_mode") or "now")
                schedule_at_raw = str(draft.get("schedule_at") or "")
                first_comment = _first_comment_clean(
                    draft.get("first_comment_enabled"),
                    draft.get("first_comment_text"))
            schedule_date = request.args.get("schedule_date", "").strip()
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", schedule_date):
                post_mode = "schedule"
                schedule_at_raw = schedule_date + "T21:00"
            if request.args.get("insights"):
                message = session.pop("_admin_flash_message", "")
            _retry_entry = request.args.get("retry_entry", "").strip()
            if _retry_entry:
                # RESULT_RETRY_V1: back from a result-card retry — show
                # the same results + outcome, no History hunt.
                message = session.pop("_admin_flash_message", "") or message
                _entry = next((e for e in _post_history()
                               if str(e.get("id")) == _retry_entry), None)
                if _entry:
                    result_entry_id = _retry_entry
                    selected_name = str(_entry.get("video") or selected_name)
                    caption = str(_entry.get("caption") or caption)
                    results = _entry.get("results") or []
                    _lbl = {str(r.get("account_id") or ""): str(r.get("label") or r.get("platform") or "")
                            for r in results if isinstance(r, dict)}
                    retry_labels = [_lbl.get(a, a) for a in _retry_account_ids(results)]
                    processing_labels = [_lbl.get(a, a) for a in _processing_account_ids(results)]
            if selected_name:
                match = next((v for v in videos if v["name"] == selected_name), None)
                if match and match.get("caption") and not draft:
                    caption = match["caption"]
                if match:
                    product_photo_url = str(match.get("product_image_url") or "")
                    product_photo_available = bool(product_photo_url)
                    selected_size = str(match.get("size_mb", ""))
                    product_url = str(match.get("product_url") or "")
            if product_url and not first_comment["text"]:
                first_comment["text"] = "অর্ডার করুন: " + product_url + " — ক্যাশ অন ডেলিভারি"
        else:
            if not _admin_csrf_ok():
                abort(400)
            selected_name = request.form.get("video", "").strip()
            caption = request.form.get("caption", "")
            chosen = request.form.getlist("accounts")
            selected_accounts = list(chosen)
            product_title = ""
            match = next((v for v in videos if v["name"] == selected_name), None)
            if match:
                product_title = match.get("title", "")
                product_photo_url = str(match.get("product_image_url") or "")
                product_photo_available = bool(product_photo_url)
                selected_size = str(match.get("size_mb", ""))
                product_url = str(match.get("product_url") or "")
            current_draft_id = request.form.get("draft_id", "").strip()
            first_comment = _first_comment_clean(
                request.form.get("first_comment_enabled") == "1",
                request.form.get("first_comment_text", ""))
            # SOCIAL_FIXES_V1: which thumbnail source the user picked
            # (frame = video's first frame, photo = the job's product
            # photo, upload = their own JPG/PNG). Unknown value -> frame.
            # An attached file is an explicit choice too: if the form
            # carries a file while the source is still the default
            # frame, treat it as an upload (the pre-choice behaviour).
            thumb_source = (request.form.get("thumb_source") or "frame").strip()
            if thumb_source not in ("frame", "photo", "upload", "framepick"):
                thumb_source = "frame"
            if thumb_source == "frame":
                _thumb_upload = request.files.get("thumb_file")
                if _thumb_upload and str(_thumb_upload.filename or "").strip():
                    thumb_source = "upload"
            # SOCIAL_FRAMEPICK_V1: the picked frame's timestamp (ms).
            # Unknown / negative values become 0 (first frame); a value
            # past the video's end is clamped to just before the end
            # when the duration is known, so ffmpeg and TikTok get a
            # frame that exists.
            try:
                cover_ms = int((request.form.get("cover_ms") or "0").strip())
            except (TypeError, ValueError):
                cover_ms = 0
            if cover_ms < 0:
                cover_ms = 0
            if thumb_source == "framepick" and (OUT / selected_name).is_file():
                _dur = _social_video_info(OUT / selected_name).get("duration")
                if _dur:
                    _max_ms = max(0, int(_dur * 1000) - 100)
                    if cover_ms > _max_ms:
                        cover_ms = _max_ms
            fields, field_error = _social_fields_from_form(request.form, caption, product_title)
            # SOCIAL_SCHEDULE_V1: "now" posts immediately (as before);
            # "schedule" stores the post for the app's own scheduler.
            post_mode = (request.form.get("post_mode") or "now").strip()
            if post_mode not in ("now", "schedule"):
                post_mode = "now"
            schedule_at_raw = request.form.get("schedule_at", "")
            if not selected_name or Path(selected_name).name != selected_name \
                    or not selected_name.startswith("product_ad_") or not selected_name.endswith(".mp4"):
                message = "সঠিক তৈরি ভিডিও নির্বাচন করুন।"
            elif not (OUT / selected_name).is_file():
                message = "ভিডিও ফাইল পাওয়া যায়নি: " + selected_name
            elif not chosen:
                message = "কমপক্ষে একটি connected অ্যাকাউন্ট নির্বাচন করুন।"
            elif len(caption) > 5000:
                message = "Caption ৫০০০ অক্ষরের বেশি হতে পারবে না।"
            elif field_error:
                message = field_error
            elif _social_duplicate_posts(selected_name, chosen) \
                    and request.form.get("confirm_duplicate") != "1":
                duplicate_warning = _social_duplicate_posts(selected_name, chosen)
                message = ("⚠️ এই ভিডিওটি আগেই পোস্ট করা হয়েছে: " + "; ".join(
                    (d["platform"] + " — " + d["label"] +
                     (" (" + d["created_text"] + ")" if d["created_text"] else ""))
                    for d in duplicate_warning)
                    + "। তবুও আবার পোস্ট করতে চাইলে নিচের “তবুও পোস্ট করুন” টিক দিয়ে আবার চাপুন।")
            elif post_mode == "schedule":
                # SOCIAL_SCHEDULE_V1: store the post for the app's own
                # scheduler instead of posting now. The same validation
                # above already passed (video, accounts, caption,
                # per-platform limits). An uploaded thumbnail is
                # validated here and copied to persistent storage —
                # the request's temp file would be gone by send time.
                scheduled_at, sched_error = _schedule_parse_dhaka(schedule_at_raw)
                if sched_error:
                    message = sched_error
                else:
                    thumb_path, thumb_error = None, None
                    if thumb_source == "upload":
                        thumb_path, thumb_error = _social_save_thumbnail(request.files.get("thumb_file"))
                    if thumb_error:
                        message = thumb_error
                    else:
                        post_id = uuid.uuid4().hex
                        stored_thumb = ""
                        if thumb_source == "upload" and thumb_path:
                            stored_thumb = _schedule_store_upload_thumb(post_id, thumb_path)
                        _labels = {}
                        for _aid in chosen:
                            _acct = _social_account(_aid)
                            _labels[_aid] = str(_acct.get("label") if _acct else _aid)
                        post = _schedule_create(
                            selected_name, chosen, caption, fields, thumb_source,
                            cover_ms, product_photo_url, scheduled_at,
                            thumb_file_path=stored_thumb, post_id=post_id,
                            account_labels=_labels,
                            first_comment=first_comment)
                        message = ("✅ সময়সূচি করা হয়েছে — " + post["scheduled_at_text"] +
                                   " (ঢাকা সময়)-এ এই অ্যাপ নিজে পোস্ট করবে। ওই সময় অ্যাপটি "
                                   "চালু থাকতে হবে।")
                        _tt_warn = _tiktok_schedule_warning(chosen, fields.get("tt_mode", "draft"))
                        if _tt_warn:
                            message += " " + _tt_warn
            else:
                # SOCIAL_FIXES_V1: thumbnail by the chosen source. An
                # invalid upload still blocks (as before); a product
                # photo that cannot be fetched falls back to the video's
                # first frame with a note — it never blocks the post.
                # SOCIAL_FRAMEPICK_V1: the picked frame is extracted
                # with ffmpeg at the chosen timestamp; if it cannot be
                # extracted, the first frame is used instead, with a
                # note — never a block.
                thumb_path, thumb_error, thumb_note = None, None, ""
                if thumb_source == "upload":
                    thumb_path, thumb_error = _social_save_thumbnail(request.files.get("thumb_file"))
                elif thumb_source == "photo":
                    thumb_path, dl_err = _social_download_product_photo(product_photo_url)
                    if dl_err:
                        thumb_note = ("প্রোডাক্টের ছবি আনা যায়নি (" + dl_err
                                      + ") — ভিডিওর প্রথম ফ্রেম ব্যবহার হবে।")
                elif thumb_source == "framepick":
                    thumb_path = _social_frame_at(OUT / selected_name, cover_ms)
                    if thumb_path is None:
                        thumb_path = _social_frame_path(OUT / selected_name)
                        thumb_note = "বাছা ফ্রেম আনা যায়নি — ভিডিওর প্রথম ফ্রেম ব্যবহার হবে।"
                if thumb_error:
                    message = thumb_error
                else:
                    data = _social_load()
                    results = []
                    video_path = OUT / selected_name
                    # SOCIAL_SCHEDULE_V1: one shared builder for the
                    # per-platform fields, so "post now" and a
                    # scheduled send build exactly the same payload.
                    meta_by_platform = _social_meta_for_post(
                        fields, thumb_path, cover_ms, thumb_source)
                    for account_id in chosen:
                        acct = _social_account(account_id)
                        label = str(acct.get("label") if acct else account_id)
                        platform_key = str(acct.get("platform") or "") if acct else ""
                        platform_label = _SOCIAL_PLATFORMS.get(platform_key, {}).get("label", "")
                        if not acct:
                            results.append({"account_id": str(account_id),
                                            "platform_key": platform_key,
                                            "platform": platform_label, "label": label,
                                            "ok": False, "state": "failed",
                                            "url": None, "note": None,
                                            "error": "অ্যাকাউন্ট পাওয়া যায়নি — আবার Connect করুন।"})
                            continue
                        ok, url, err, note, state = _social_publish_one(
                            acct, video_path, caption, data, meta_by_platform.get(platform_key))
                        result = {"account_id": str(account_id),
                                  "platform_key": platform_key,
                                  "platform": platform_label, "label": label,
                                  "ok": bool(ok), "state": state, "url": url,
                                  "note": note,
                                  "remote_id": _social_result_remote_id(platform_key, url),
                                  "error": _social_clean_log(err) if err else None}
                        if (ok or state == "processing_unknown") and first_comment["enabled"]:
                            fc = _social_first_comment(
                                acct, result, first_comment, data)
                            result["first_comment"] = fc
                            if fc.get("message"):
                                result["note"] = ((str(note) + " ") if note else "") + fc["message"]
                        results.append(result)
                    _entry = _post_history_record(
                        selected_name, caption, results, source="now",
                        fields=fields, thumb_source=thumb_source,
                        cover_ms=cover_ms, product_photo_url=product_photo_url,
                        first_comment=first_comment, note=thumb_note)
                    if _entry:
                        result_entry_id = str(_entry.get("id") or "")
                        _lbl = {str(r.get("account_id") or ""): str(r.get("label") or r.get("platform") or "")
                                for r in results if isinstance(r, dict)}
                        retry_labels = [_lbl.get(a, a) for a in _retry_account_ids(results)]
                        processing_labels = [_lbl.get(a, a) for a in _processing_account_ids(results)]
                    if current_draft_id and any(r.get("ok") for r in results):
                        _post_draft_delete(current_draft_id)
                        current_draft_id = ""
                    succeeded = sum(1 for r in results if r["ok"])
                    unknown = sum(1 for r in results
                                  if r.get("state") == "processing_unknown")
                    message = f"{succeeded}/{len(results)}টি প্ল্যাটফর্মে পোস্ট হয়েছে।" if succeeded else "কোনো প্ল্যাটফর্মেই পোস্ট হয়নি — নিচে প্রতিটির আসল error দেখুন।"
                    if unknown:
                        message += (" কিছু অ্যাকাউন্টে প্রসেস চলছে কিনা নিশ্চিত নয় — "
                                    "প্ল্যাটফর্মে দেখে নিন, না দেখে আবার পাঠাবেন না।")
                    if thumb_note:
                        message += " " + thumb_note
        if fields is None:
            product_title = ""
            match = next((v for v in videos if v["name"] == selected_name), None)
            if match:
                product_title = match.get("title", "")
                product_url = product_url or str(match.get("product_url") or "")
            fields = _social_prefill_fields(caption, product_title)
            if draft_fields:
                for key in _POST_DRAFT_FIELDS:
                    if draft_fields.get(key):
                        fields[key] = str(draft_fields[key])
            if product_url and not first_comment["text"]:
                first_comment["text"] = "অর্ডার করুন: " + product_url + " — ক্যাশ অন ডেলিভারি"
        if selected_name and (OUT / selected_name).is_file():
            video_info = _social_video_info(OUT / selected_name)
            size_bytes = next((v["size_bytes"] for v in videos if v["name"] == selected_name), 0)
            warnings = _social_fit_warnings(video_info, size_bytes)
            thumb_url = url_for("_social_frame", video_name=selected_name)
        return render_template(
            "admin_social_post.html", csrf=_admin_csrf(), message=message,
            videos=videos, accounts=accounts, platforms=platforms,
            selected_video=selected_name, selected_job_id=selected_job_id,
            caption=caption, fields=fields, thumb_url=thumb_url,
            video_info=video_info, warnings=warnings,
            results=_social_enrich_results(results) if results else results,
            result_entry_id=result_entry_id, retry_labels=retry_labels,
            processing_labels=processing_labels,
            thumb_source=thumb_source, product_photo_url=product_photo_url,
            product_photo_available=product_photo_available,
            selected_size=selected_size, cover_ms=cover_ms,
            post_mode=post_mode, schedule_at_raw=schedule_at_raw,
            selected_accounts=selected_accounts,
            duplicate_warning=duplicate_warning,
            caption_templates=_caption_templates(),
            product_url=product_url,
            first_comment=first_comment,
            current_draft_id=current_draft_id,
            post_drafts=_post_draft_display(),
            hashtag_suggestions=_hashtag_suggestions(
                next((v.get("title", "") for v in videos
                      if v["name"] == selected_name), ""), caption),
            best_time=_best_time_suggestion(),
            insights=_insights_summary(),
            post_calendar=_post_calendar(),
            scheduled_count=len([p for p in _schedule_load().get("posts", [])
                               if isinstance(p, dict) and p.get("status") == "scheduled"]),
        )
    finally:
        if thumb_path:
            try:
                Path(thumb_path).unlink()
            except OSError:
                pass


@app.route("/admin/social/frame/<video_name>", methods=["GET"])
def _social_frame(video_name):
    """First frame of a finished video as a JPEG (post-page thumbnail /
    preview). Admin only; the name is strictly validated."""
    denied = _admin_page_allowed()
    if denied:
        return denied
    if not re.fullmatch(r"product_ad_[a-f0-9]{32}\.mp4", video_name or ""):
        abort(404)
    path = OUT / video_name
    if not path.is_file():
        abort(404)
    frame = _social_frame_path(path)
    if frame is None:
        abort(404)
    return Response(frame.read_bytes(), mimetype="image/jpeg",
                    headers={"Cache-Control": "private, max-age=3600"})



@app.route("/admin/social/scheduled", methods=["GET", "POST"])
def _admin_social_scheduled_page():
    """SOCIAL_SCHEDULE_V1: list of scheduled / sent / failed /
    cancelled posts, with Cancel + Edit-time + Send-now (Retry).
    Admin only; every action is CSRF-checked."""
    denied = _admin_page_allowed()
    if denied:
        return denied
    message = ""
    # Bulk form state is preserved across a duplicate warning so donal
    # only ticks the override and presses again (SCHEDULE_FIXES_V1).
    bulk_state = {"videos": [], "accounts": [], "caption": "",
                  "template": "", "start_date": "", "time": "21:00",
                  "first_comment_enabled": True, "first_comment_text": "",
                  "thumb_source": "frame", "duplicate_warning": False, "tt_mode": "draft"}
    if request.method == "POST":
        if not _admin_csrf_ok():
            abort(400)
        action = request.form.get("action", "")
        post_id = request.form.get("post_id", "").strip()
        if action == "cancel":
            _ok, message = _schedule_cancel(post_id)
        elif action == "send_now":
            _ok, message = _schedule_send_now(
                post_id,
                confirm_processing=request.form.get("confirm_processing") == "1")
        elif action == "edit_time":
            _ok, message = _schedule_edit_time(post_id, request.form.get("schedule_at", ""))
        elif action == "edit_caption":
            _ok, message = _schedule_edit_caption(post_id, request.form.get("caption", ""))
        elif action == "delete_done":
            _ok, message = _schedule_delete_done(post_id)
        elif action == "bulk_schedule":
            bulk_state = {
                "videos": request.form.getlist("bulk_videos"),
                "accounts": request.form.getlist("bulk_accounts"),
                "caption": request.form.get("bulk_caption", ""),
                "template": request.form.get("bulk_template", ""),
                "start_date": request.form.get("bulk_start_date", ""),
                "time": request.form.get("bulk_time", "21:00"),
                "first_comment_enabled":
                    request.form.get("bulk_first_comment_enabled") == "1",
                "first_comment_text":
                    request.form.get("bulk_first_comment_text", ""),
                "thumb_source": request.form.get("bulk_thumb_source", "frame"),
                "tt_mode": "direct" if request.form.get("bulk_tt_mode") == "direct" else "draft",
                "duplicate_warning": False,
            }
            created, bulk_error = _schedule_bulk_create(
                bulk_state["videos"], bulk_state["accounts"],
                bulk_state["caption"], bulk_state["template"],
                bulk_state["start_date"], bulk_state["time"],
                first_comment_enabled=bulk_state["first_comment_enabled"],
                first_comment_text=bulk_state["first_comment_text"],
                thumb_source=bulk_state["thumb_source"],
                confirm_duplicate=request.form.get("confirm_bulk_duplicate") == "1",
                tt_mode=bulk_state["tt_mode"])
            if bulk_error:
                message = bulk_error
                bulk_state["duplicate_warning"] = \
                    bulk_error.startswith("⚠️ ডুপ্লিকেট")
            else:
                message = ("✅ %dটি পোস্ট শিডিউল হয়েছে — %s থেকে প্রতিদিন %s-এ (ঢাকা সময়) "
                           "একটা করে যাবে। ওই সময় অ্যাপ চালু থাকতে হবে।"
                           % (len(created), created[0]["scheduled_at_text"][:10],
                              created[0]["scheduled_at_text"][11:]))
                _tt_warn = _tiktok_schedule_warning(bulk_state["accounts"], bulk_state["tt_mode"])
                if _tt_warn:
                    message += " " + _tt_warn
                bulk_state["videos"] = []
                bulk_state["accounts"] = []
        else:
            message = "সঠিক কাজ নির্বাচন করুন।"
    data = _schedule_load()
    posts = [p for p in data.get("posts", []) if isinstance(p, dict)]
    upcoming = sorted([p for p in posts if p.get("status") == "scheduled"],
                      key=lambda p: float(p.get("scheduled_at") or 0))
    done = sorted([p for p in posts if p.get("status") != "scheduled"],
                  key=lambda p: float(p.get("sent_at") or p.get("created_at") or 0),
                  reverse=True)
    account_labels = {a["id"]: a for a in _social_public_accounts()}
    # Display accounts: the live account (label + platform + picture)
    # when it still exists, else the label stored at schedule time
    # with the platform inferred from the account id.
    titles = {v["name"]: str(v.get("title") or "")
              for v in _social_finished_videos()}
    for post in posts:
        stored = post.get("account_labels") if isinstance(post.get("account_labels"), dict) else {}
        display = []
        chips = []
        for aid in post.get("account_ids") or []:
            acct = account_labels.get(aid)
            if acct:
                display.append(acct.get("label") or aid)
                chips.append(acct)
            else:
                label = stored.get(aid) or aid
                display.append(label)
                chips.append({
                    "id": aid, "label": label,
                    "platform": str(aid).split(":", 1)[0] if ":" in str(aid) else "",
                    "picture_url": ""})
        post["account_labels_display"] = display
        post["account_chips"] = chips
        post["title"] = titles.get(str(post.get("video") or ""), "")
        post["scheduled_display"] = _bn_datetime_display(
            post.get("scheduled_at_text") or "")
        post["results_display"] = _social_enrich_results(post.get("results"))
        post["error_bn"] = _social_friendly_error(post.get("error"))
        _results = post.get("results") if isinstance(post.get("results"), list) else []
        _label_by_id = {str(r.get("account_id") or ""): str(r.get("label") or r.get("account_id") or "")
                        for r in _results if isinstance(r, dict)}
        post["retry_labels"] = [_label_by_id.get(a, a)
                                for a in _retry_account_ids(_results)]
        post["retry_count"] = len(post["retry_labels"])
        post["succeeded_labels"] = [str(r.get("label") or "")
                                    for r in _results
                                    if isinstance(r, dict)
                                    and _result_state(r) == "sent"]
        post["processing_labels"] = [_label_by_id.get(a, a)
                                     for a in _processing_account_ids(_results)]
        post["skipped_labels"] = [str(r.get("label") or "")
                                  for r in _results
                                  if isinstance(r, dict)
                                  and _result_state(r) == "skipped_duplicate"]
    now = time.time()
    for post in upcoming:
        post["relative_text"] = _schedule_relative_text(post.get("scheduled_at"), now)
        post["day_label"] = _schedule_day_label(post.get("scheduled_at"), now)
    grouped = []
    for post in upcoming:
        if not grouped or grouped[-1]["day_label"] != post["day_label"]:
            grouped.append({"day_label": post["day_label"], "posts": []})
        grouped[-1]["posts"].append(post)
    # Week strip: next 7 Dhaka days with counts.
    today = _sched_dt.datetime.fromtimestamp(now, tz=_SCHEDULED_TZ).date()
    week = []
    for i in range(7):
        day = today + _sched_dt.timedelta(days=i)
        day_posts = [p for p in upcoming
                      if _sched_dt.datetime.fromtimestamp(
                          float(p.get("scheduled_at") or 0), tz=_SCHEDULED_TZ).date() == day]
        week.append({"label": _schedule_day_label(
                        _sched_dt.datetime(day.year, day.month, day.day, 12,
                                           tzinfo=_SCHEDULED_TZ).timestamp(), now),
                     "weekday": _BANGLA_WEEKDAYS[day.weekday()],
                     "date_text": "%s %s" % (_bn_digits(day.day),
                                             _BN_MONTHS[day.month - 1]),
                     "is_today": i == 0,
                     "count": len(day_posts),
                     "count_bn": _bn_digits(len(day_posts)),
                     "times": [_bn_time_text(
                         int(str(p.get("scheduled_at_text") or "00:00")[11:13] or 0),
                         int(str(p.get("scheduled_at_text") or "00:00")[14:16] or 0))
                         for p in day_posts
                         if len(str(p.get("scheduled_at_text") or "")) >= 16]})
    # DEMO1_UI_V1: honest stat cards from the same posts data.
    # "এই সপ্তাহে পাঠানো" counts sent/partial posts whose sent_at falls
    # in the current Dhaka calendar week (Mon-Sun); posts without a
    # recorded sent_at are never invented into the count.
    _today_dt = _sched_dt.datetime.fromtimestamp(now, tz=_SCHEDULED_TZ)
    _week_start = (_today_dt - _sched_dt.timedelta(
        days=_today_dt.weekday())).replace(hour=0, minute=0, second=0,
                                           microsecond=0)
    _week_end = _week_start + _sched_dt.timedelta(days=7)
    _sent_this_week = 0
    for _p in posts:
        if _p.get("status") not in ("sent", "partial"):
            continue
        try:
            _sent_at = float(_p.get("sent_at") or 0)
        except (TypeError, ValueError):
            _sent_at = 0
        if _sent_at and _week_start.timestamp() <= _sent_at < _week_end.timestamp():
            _sent_this_week += 1
    _failed_posts = [p for p in posts if p.get("status") in
                     ("failed", "partial", "processing")]
    _sent_posts = [p for p in posts if p.get("status") in ("sent", "partial")]
    if upcoming:
        _next = upcoming[0]
        _next_text = str(_next.get("scheduled_at_text") or "")
        _next_time = ""
        if len(_next_text) >= 16:
            try:
                _next_time = _bn_time_text(int(_next_text[11:13]),
                                           int(_next_text[14:16]))
            except ValueError:
                _next_time = ""
            if _next_time.endswith(":০০"):
                _next_time = _next_time[:-3] + "টা"
        _next_label = (_next.get("day_label") or "") + (
            " " + _next_time if _next_time else "")
    else:
        _next_label = "কিছু নেই"
    scheduled_stats = {
        "waiting": len(upcoming),
        "waiting_bn": _bn_digits(len(upcoming)),
        "next_label": _next_label.strip(),
        "sent_week": _sent_this_week,
        "sent_week_bn": _bn_digits(_sent_this_week),
        "failed": len(_failed_posts),
        "failed_bn": _bn_digits(len(_failed_posts)),
        "sent": len(_sent_posts),
        "sent_bn": _bn_digits(len(_sent_posts)),
        "all": len(posts),
        "all_bn": _bn_digits(len(posts)),
    }
    return render_template(
        "admin_social_scheduled.html", csrf=_admin_csrf(), message=message,
        scheduled_stats=scheduled_stats,
        upcoming=upcoming, grouped_upcoming=grouped, week=week,
        done=done, accounts=account_labels,
        videos=_social_finished_videos(),
        public_accounts=_social_public_accounts(),
        caption_templates=_caption_templates(),
        bulk_default_date=(today + _sched_dt.timedelta(days=1)).isoformat(),
        bulk_min_date=today.isoformat(),
        schedule_min_text=_sched_dt.datetime.fromtimestamp(
            now, tz=_SCHEDULED_TZ).strftime("%Y-%m-%dT%H:%M"),
        bulk_state=bulk_state,
    )


def _history_csv_response():
    """HISTORY_ALL_V1: CSV export of post history with cached stats."""
    import csv as _csv
    import io as _io
    cache_entries = _insights_cache().get("entries", {})
    buf = _io.StringIO()
    writer = _csv.writer(buf)
    writer.writerow(["date", "title", "video", "caption", "platform",
                     "account", "status", "url", "views", "likes",
                     "comments", "error"])
    titles = {v["name"]: str(v.get("title") or "")
              for v in _social_finished_videos()}
    for entry in _post_history():
        for result in _social_enrich_results(entry.get("results")):
            stats, _reason = _history_result_stats(entry, result,
                                                   cache_entries)
            writer.writerow([
                entry.get("created_text") or "",
                titles.get(str(entry.get("video") or ""), ""),
                entry.get("video") or "", entry.get("caption") or "",
                result.get("platform") or "", result.get("label") or "",
                result.get("state") or "", result.get("url") or "",
                "" if not stats or stats["views"] is None else stats["views"],
                "" if not stats or stats["likes"] is None else stats["likes"],
                "" if not stats or stats["comments"] is None
                else stats["comments"],
                result.get("error") or entry.get("error") or ""])
    return Response(
        "\ufeff" + buf.getvalue(), mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 "attachment; filename=goince-post-history.csv"})


@app.route("/admin/social/history", methods=["GET", "POST"])
def _admin_social_history_page():
    """SOCIAL_PRO_V1: past post attempts — links, failures, retry."""
    denied = _admin_page_allowed()
    if denied:
        return denied
    message = ""
    if request.method == "GET":
        _insights_maybe_auto_refresh()
    if request.method == "GET" and request.args.get("export") == "csv":
        return _history_csv_response()
    if request.method == "POST":
        if not _admin_csrf_ok():
            abort(400)
        if request.form.get("action") == "delete":
            _n = _post_history_delete([request.form.get("entry_id", "")])
            message = ("হিস্ট্রি থেকে মুছে ফেলা হয়েছে। প্ল্যাটফর্মে পোস্ট করা "
                       "ভিডিওটি মুছেনি।" if _n else "ওই পোস্টটি পাওয়া যায়নি।")
        elif request.form.get("action") == "bulk_delete":
            _n = _post_history_delete(request.form.getlist("entry_ids"))
            message = ("%sটি হিস্ট্রি মুছে ফেলা হয়েছে। প্ল্যাটফর্মের ভিডিও "
                       "মুছেনি।" % _bn_digits(_n) if _n
                       else "আগে পোস্ট বেছে নিন।")
        elif request.form.get("action") == "bulk_retry":
            _ids = request.form.getlist("entry_ids")
            _done = _skipped = 0
            for _eid in _ids:
                _ok, _msg = _post_history_retry(_eid)
                if _ok:
                    _done += 1
                else:
                    _skipped += 1
            message = ("বাছা পোস্টগুলোর ব্যর্থ platform-এ আবার পাঠানো "
                       "হয়েছে: %sটি।" % _bn_digits(_done)
                       if _done else
                       "বাছা পোস্টগুলোতে আবার পাঠানোর মতো ব্যর্থ platform নেই।")
            if _done and _skipped:
                message += " %sটিতে ব্যর্থ কিছু ছিল না।" % _bn_digits(_skipped)
        elif request.form.get("action") == "refresh_insights":
            _u, _un, message = _insights_refresh()
        elif request.form.get("action") == "retry":
            _ok, message = _post_history_retry(
                request.form.get("entry_id", ""),
                confirm_processing=request.form.get("confirm_processing") == "1")
            if request.form.get("return_to") == "post":
                session["_admin_flash_message"] = message
                return redirect(url_for("_admin_social_post_page",
                                        retry_entry=request.form.get("entry_id", "")))
        elif request.form.get("action") == "fb_thumbnail":
            # THUMB_CHANGE_V1: change a posted FB video's thumbnail.
            try:
                _cover_ms = int(float(request.form.get("cover_seconds") or 0) * 1000)
            except (TypeError, ValueError):
                _cover_ms = 0
            _acct_id = request.form.get("account_id", "")
            _plat = _acct_id.split(":", 1)[0]
            if _plat not in ("facebook", "youtube"):
                _ok, message = False, ("এই প্ল্যাটফর্মে API দিয়ে পোস্ট করা "
                                       "ভিডিওর থাম্বনেইল বদলানো যায় না।")
            else:
                _ok, message = _post_history_fb_thumbnail(
                    request.form.get("entry_id", ""), _acct_id,
                    source=request.form.get("thumb_source", "photo"),
                    cover_ms=max(0, _cover_ms),
                    upload=request.files.get("thumb_file"),
                    platform=_plat)
        elif request.form.get("action") == "fb_verify":
            # FB_PUBLISH_VERIFY_V1: rescue/re-check a Facebook video
            # in place — same video, never a re-upload.
            _ok, message = _post_history_fb_verify(
                request.form.get("entry_id", ""),
                request.form.get("account_id", ""))
        else:
            message = "সঠিক কাজ নির্বাচন করুন।"
    titles = {v["name"]: str(v.get("title") or "")
              for v in _social_finished_videos()}
    history = _post_history()
    # HISTORY_PRO_V1: friendly title (never the raw product_ad_<hash>
    # filename as the headline), one-glance status, day grouping and
    # honest totals for the stat strip. Display only.
    _today = time.strftime("%Y-%m-%d")
    _yday = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
    stats = {"total": len(history), "sent": 0, "failed": 0, "unknown": 0}
    for entry in history:
        entry["title"] = titles.get(str(entry.get("video") or ""), "")
        _cap_first = str(entry.get("caption") or "").strip().splitlines()
        entry["display_title"] = (
            entry["title"]
            or (_cap_first[0][:70] + ("…" if len(_cap_first[0]) > 70 else "")
                if _cap_first and _cap_first[0].strip() else "")
            or "ভিডিও পোস্ট")
        entry["created_display"] = _bn_datetime_display(
            entry.get("created_text") or "")
        _day = str(entry.get("created_text") or "")[:10]
        entry["day_label"] = ("আজ" if _day == _today else
                              "গতকাল" if _day == _yday else
                              _bn_datetime_display(_day))
        entry["results_display"] = _social_enrich_results(entry.get("results"))
        entry["error_bn"] = _social_friendly_error(entry.get("error"))
        _results = entry.get("results") if isinstance(entry.get("results"), list) else []
        _states = [_result_state(r) for r in _results if isinstance(r, dict)]
        entry["ok_n"] = _states.count("sent")
        entry["fail_n"] = _states.count("failed")
        entry["unknown_n"] = _states.count("processing_unknown")
        stats["sent"] += entry["ok_n"]
        stats["failed"] += entry["fail_n"]
        stats["unknown"] += entry["unknown_n"]
        if entry["fail_n"] and entry["ok_n"]:
            entry["status_key"], entry["status_label"] = "partial", "আংশিক ব্যর্থ"
        elif entry["fail_n"] or (entry.get("error") and not _states):
            entry["status_key"], entry["status_label"] = "failed", "ব্যর্থ"
        elif entry["unknown_n"]:
            entry["status_key"], entry["status_label"] = "unknown", "নিশ্চিত নয়"
        elif entry["ok_n"]:
            entry["status_key"], entry["status_label"] = "sent", "সফল"
        else:
            entry["status_key"], entry["status_label"] = "failed", "ব্যর্থ"
        _label_by_id = {str(r.get("account_id") or ""): str(r.get("label") or r.get("account_id") or "")
                        for r in _results if isinstance(r, dict)}
        entry["retry_labels"] = [_label_by_id.get(a, a)
                                 for a in _retry_account_ids(_results)]
        entry["retry_count"] = len(entry["retry_labels"])
        entry["processing_labels"] = [_label_by_id.get(a, a)
                                      for a in _processing_account_ids(_results)]
    # HISTORY_ALL_V1: cached views/likes/comments per result, entry
    # totals, best post, platform totals, attention summary. Numbers
    # only from the insights cache — missing stays None ("—").
    _cache_entries = _insights_cache().get("entries", {})
    _plat_totals = {}
    _attention = {"failed": 0, "tt_draft": 0, "unknown": 0}
    for entry in history:
        entry["created_epoch"] = _safe_float(entry.get("created_at"), 0.0)
        entry["platforms_csv"] = ",".join(sorted({
            str(r.get("platform_key") or "")
            for r in entry["results_display"] if r.get("platform_key")}))
        _tot = {"views": None, "likes": None, "comments": None}
        for r in entry["results_display"]:
            _st, _reason = _history_result_stats(entry, r, _cache_entries)
            r["stats"] = _st
            r["stats_reason"] = _reason
            if _st:
                for _k in _tot:
                    if _st[_k] is not None:
                        _tot[_k] = (_tot[_k] or 0) + _st[_k]
            _pk = str(r.get("platform_key") or "")
            if _pk:
                _pt = _plat_totals.setdefault(_pk, {
                    "key": _pk, "label": r.get("platform") or _pk,
                    "posts": 0, "views": None, "reason": ""})
                if _reason and not _pt["reason"]:
                    _pt["reason"] = _reason
                if r.get("state") == "sent":
                    _pt["posts"] += 1
                if _st and _st["views"] is not None:
                    _pt["views"] = (_pt["views"] or 0) + _st["views"]
        entry["views_total"] = _tot["views"]
        entry["likes_total"] = _tot["likes"]
        entry["comments_total"] = _tot["comments"]
        entry["is_best"] = False
        if entry["status_key"] in ("failed", "partial"):
            _attention["failed"] += 1
        if entry["unknown_n"]:
            _attention["unknown"] += 1
        _fields = entry.get("fields") if isinstance(entry.get("fields"), dict) else {}
        if any(r.get("platform_key") == "tiktok"
               and r.get("state") == "sent" for r in entry["results_display"]) \
                and str(_fields.get("tt_mode") or "draft") != "direct":
            _attention["tt_draft"] += 1
    _best_views = max([e["views_total"] or 0 for e in history] or [0])
    if _best_views:
        for entry in history:
            if entry["views_total"] == _best_views:
                entry["is_best"] = True
                break
    _attempts = stats["sent"] + stats["failed"] + stats["unknown"]
    stats["success_rate"] = (round(stats["sent"] * 100 / _attempts)
                             if _attempts else None)
    _summary = _insights_summary()
    _best3 = sorted([e for e in history if e["views_total"] is not None],
                    key=lambda e: e["views_total"], reverse=True)[:3]
    return render_template(
        "admin_social_history.html", csrf=_admin_csrf(), message=message,
        history=history, stats=stats, summary=_summary,
        platform_totals=sorted(_plat_totals.values(),
                               key=lambda x: x["posts"], reverse=True),
        attention=_attention, best3=_best3)


@app.route("/admin/social/templates", methods=["POST"])
def _admin_social_templates():
    """SOCIAL_PRO_V1: caption-template CRUD (fetch from the post page;
    form posts also work and redirect back)."""
    denied = _admin_page_allowed()
    if denied:
        return denied
    if not _admin_csrf_ok():
        abort(400)
    action = request.form.get("action", "")
    if action == "save":
        tpl, error = _caption_template_save(
            request.form.get("name", ""), request.form.get("body", ""),
            request.form.get("hashtags", ""), request.form.get("template_id", ""))
        ok, message = (tpl is not None), (error or "টেমপ্লেট সংরক্ষণ হয়েছে।")
    elif action == "delete":
        ok, message = _caption_template_delete(request.form.get("template_id", ""))
    else:
        ok, message = False, "সঠিক কাজ নির্বাচন করুন।"
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify({"ok": bool(ok), "message": message,
                               "templates": _caption_templates()})
    session["_admin_flash_message"] = message
    return redirect(url_for("_admin_social_post_page"))


@app.route("/admin/social/post/drafts", methods=["POST"])
def _admin_social_post_drafts():
    """SOCIAL_ADVANCED_POST_V1: composer draft autosave/resume/delete."""
    denied = _admin_page_allowed()
    if denied:
        return denied
    if not _admin_csrf_ok():
        abort(400)
    action = request.form.get("action", "save")
    if action == "delete":
        ok, message = _post_draft_delete(request.form.get("draft_id", ""))
        return jsonify({"ok": bool(ok), "message": message,
                        "drafts": _post_draft_display()})
    raw = request.form.get("payload", "")
    try:
        payload = _admin_json.loads(raw) if raw else {}
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    draft, error = _post_draft_save(
        payload, request.form.get("draft_id", ""))
    return jsonify({"ok": draft is not None,
                    "message": error or "ড্রাফট সেভ হয়েছে।",
                    "draft": draft,
                    "drafts": _post_draft_display()})


@app.route("/admin/social/post/insights/refresh", methods=["POST"])
def _admin_social_insights_refresh():
    """SOCIAL_ADVANCED_POST_V1: refresh provider-returned post stats."""
    denied = _admin_page_allowed()
    if denied:
        return denied
    if not _admin_csrf_ok():
        abort(400)
    _updated, _unavailable, message = _insights_refresh()
    session["_admin_flash_message"] = message
    return redirect(url_for("_admin_social_post_page", insights="1") + "#results")


@app.route("/admin/video-settings", methods=["GET"])
def _admin_video_settings_page():
    denied = _admin_page_allowed()
    if denied:
        return denied
    ctx = _admin_page_context()
    ctx["model_rows"] = [x for x in ctx["model_rows"] if x["name"] in (
        "VIDEO_FPS", "BGM_VOLUME")]
    return render_template("admin_video_settings.html", **ctx)

@app.route("/admin/backup", methods=["GET", "POST"])
def _admin_backup_page():
    denied = _admin_page_allowed()
    if denied:
        return denied
    message = session.pop("_admin_flash_message", "")
    if request.method == "POST":
        if not _admin_csrf_ok():
            abort(400)
        action = request.form.get("action", "")
        if action == "create_backup":
            _ADMIN_BACKUP_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
            made = []
            for path, label in ((_ADMIN_SETTINGS_FILE, "settings"), (_ADMIN_KEYS_FILE, "api_keys"),
                                (_API_USAGE_FILE, "api_usage"), (_API_QUOTA_FILE, "api_quotas")):
                before = set(_ADMIN_BACKUP_DIR.glob(label + "-*.json"))
                _admin_backup_local(path, label)
                after = set(_ADMIN_BACKUP_DIR.glob(label + "-*.json"))
                if after - before:
                    made.append(label)
            message = "Backup created: " + (", ".join(made) if made else "No existing configuration files to back up.")
        elif action == "restore_backup":
            filename = request.form.get("backup_file", "")
            match = re.fullmatch(r"(settings|api_keys|api_usage|api_quotas)-(\d{8}-\d{6}(?:-\d{6})?)\.json", filename)
            path = (_ADMIN_BACKUP_DIR / filename).resolve()
            if not match or path.parent != _ADMIN_BACKUP_DIR.resolve() or not path.is_file():
                message = "Invalid backup selection."
            else:
                label = match.group(1)
                try:
                    data = _admin_json.loads(path.read_text(encoding="utf-8"))
                    if label == "settings":
                        if not isinstance(data, dict) or not isinstance(data.get("models", {}), dict):
                            raise ValueError("Invalid settings backup.")
                        _admin_backup_local(_ADMIN_SETTINGS_FILE, "settings")
                        _ADMIN_SETTINGS_FILE.write_text(_admin_json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                        _admin_os.chmod(_ADMIN_SETTINGS_FILE, 0o600)
                        _load_admin_settings()
                    elif label == "api_keys":
                        if not isinstance(data, dict):
                            raise ValueError("Invalid key backup.")
                        _admin_backup_local(_ADMIN_KEYS_FILE, "api_keys")
                        _ADMIN_KEYS_FILE.write_text(_admin_json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                        _admin_os.chmod(_ADMIN_KEYS_FILE, 0o600)
                        _load_admin_api_keys()


                    elif label == "api_usage":
                        if not isinstance(data, dict) or not isinstance(data.get("providers", {}), dict):
                            raise ValueError("Invalid usage backup.")
                        _admin_backup_local(_API_USAGE_FILE, "api_usage")
                        _API_USAGE_FILE.write_text(_admin_json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                        _admin_os.chmod(_API_USAGE_FILE, 0o600)
                    elif label == "api_quotas":
                        if not isinstance(data, dict) or not all(isinstance(data.get(k, {}), dict) for k in ("limits", "cooldowns", "rate_windows", "snapshots")):
                            raise ValueError("Invalid API quota backup.")
                        _admin_backup_local(_API_QUOTA_FILE, "api_quotas")
                        _API_QUOTA_FILE.write_text(_admin_json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                        _admin_os.chmod(_API_QUOTA_FILE, 0o600)
                    message = f"Restored {label} backup."
                except Exception as exc:
                    message = "Restore failed: " + str(exc)[:250]
        else:
            abort(400)
    backups = []
    if _ADMIN_BACKUP_DIR.is_dir():
        for item in sorted(_ADMIN_BACKUP_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:100]:
            if re.fullmatch(r"(settings|api_keys|api_usage|api_quotas)-\d{8}-\d{6}(?:-\d{6})?\.json", item.name):
                backups.append({"name": item.name, "size_kb": round(item.stat().st_size / 1024, 1),
                                "updated": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(item.stat().st_mtime))})
    ctx = _admin_page_context()
    ctx.update(message=message, backups=backups)
    return render_template("admin_backup.html", **ctx)

@app.route("/admin/security", methods=["GET"])
def _admin_security_page():
    denied = _admin_page_allowed()
    if denied:
        return denied
    return render_template("admin_security.html", **_admin_page_context())




# ADMIN_VOICE_PREVIEW_V1
_ADMIN_PREVIEW_DIR = _ADMIN_ROOT / ".admin_voice_previews"
_ADMIN_PREVIEW_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
os.chmod(_ADMIN_PREVIEW_DIR, 0o700)

# DEMO1_UI_V1: generate-page voice choices -> preview providers.
# auto / Edge gender choices preview with Edge; Gemini slots preview
# with that same slot. The voice-settings page keeps sending
# edge / gemini..gemini8 exactly as before.
_DEMO1_VOICE_PREVIEW_MAP = {
    "auto": "edge", "auto_male": "edge",
    "edge_female": "edge", "edge_male": "edge", "edge": "edge",
}
_DEMO1_VOICE_PREVIEW_MAP.update({p: p for p in GEMINI_VOICE_PROVIDERS})


def _demo1_wants_json():
    return (request.form.get("ajax") == "1"
            or request.form.get("format") == "json"
            or request.headers.get("X-Requested-With") == "XMLHttpRequest"
            or "application/json" in (request.headers.get("Accept") or ""))


@app.route("/admin/voice-preview", methods=["POST"])
def _admin_voice_preview():
    wants_json = _demo1_wants_json()
    if not _admin_logged_in():
        if wants_json:
            return jsonify({"ok": False, "error": "আগে লগইন করুন।"}), 401
        return redirect(url_for("_admin_login"))
    if not _admin_csrf_ok():
        if wants_json:
            return jsonify({"ok": False,
                            "error": "নিরাপত্তা যাচাই ব্যর্থ — পেজ রিফ্রেশ করে আবার চেষ্টা করুন।"}), 400
        abort(400)
    raw_provider = (request.form.get("preview_provider", "")
                    or request.form.get("voice_provider", "")).strip().lower()
    provider = _DEMO1_VOICE_PREVIEW_MAP.get(raw_provider, "")
    text = (request.form.get("preview_text", "")
            or request.form.get("text", "")).strip()
    if wants_json and not text:
        text = "আসসালামু আলাইকুম, Goince-এ স্বাগতম।"
    allowed = ("edge",) + GEMINI_VOICE_PROVIDERS
    if provider not in allowed:
        if wants_json:
            return jsonify({"ok": False,
                            "error": "Voice provider সঠিকভাবে নির্বাচন করুন।"}), 400
        session["_admin_flash_message"] = "Voice provider সঠিকভাবে নির্বাচন করুন।"
        return redirect(url_for("_admin_voice_settings"))
    if not text or len(text) > 700:
        if wants_json:
            return jsonify({"ok": False,
                            "error": "Voice preview-এর text ১–৭০০ অক্ষরের মধ্যে দিন।"}), 400
        session["_admin_flash_message"] = "Voice preview-এর text ১–৭০০ অক্ষরের মধ্যে দিন।"
        return redirect(url_for("_admin_voice_settings"))
    filename = _admin_secrets.token_hex(16) + ".mp3"
    out = _ADMIN_PREVIEW_DIR / filename
    try:
        _load_app_env()
        _tts_call(provider, text, str(out))
        if not out.is_file() or out.stat().st_size < 100:
            raise RuntimeError("অডিও ফাইল সঠিকভাবে তৈরি হয়নি।")
        os.chmod(out, 0o600)
        # Keep the preview directory bounded.
        for old in sorted(_ADMIN_PREVIEW_DIR.glob("*.mp3"), key=lambda x: x.stat().st_mtime, reverse=True)[20:]:
            old.unlink(missing_ok=True)
        session["_admin_voice_preview"] = filename
        session["_admin_flash_message"] = f"{provider.upper()} voice preview তৈরি হয়েছে।"
        if wants_json:
            return jsonify({
                "ok": True, "provider": provider,
                "requested_provider": raw_provider,
                "audio_url": url_for("_admin_voice_preview_file",
                                     filename=filename),
            })
    except Exception as exc:
        out.unlink(missing_ok=True)
        _err = "Voice preview failed: " + _admin_clean_log(f"{type(exc).__name__}: {exc}")[:300]
        if wants_json:
            return jsonify({"ok": False, "provider": provider,
                            "error": _err}), 502
        session["_admin_flash_message"] = _err
    return redirect(url_for("_admin_voice_settings"))

@app.route("/admin/voice-preview/<filename>", methods=["GET"])
def _admin_voice_preview_file(filename):
    if not _admin_logged_in():
        abort(403)
    if not re.fullmatch(r"[a-f0-9]{32}\.mp3", filename):
        abort(404)
    path = _ADMIN_PREVIEW_DIR / filename
    if not path.is_file():
        abort(404)
    response = send_from_directory(_ADMIN_PREVIEW_DIR, filename, mimetype="audio/mpeg", max_age=0)
    response.headers["Cache-Control"] = "no-store"
    return response




def _api_quota_status_signature(rows):
    """Compact change detector for live admin polling; contains no secrets."""
    parts = []
    for row in rows:
        parts.append("{}:{}:{}:{}".format(
            row.get("id", ""), row.get("provider_status", "unknown"),
            row.get("alert_level", "none"), row.get("provider_used_percent", "")))
    return "|".join(parts)


# ADMIN_USAGE_DASHBOARD_V1
@app.route("/admin/usage", methods=["GET", "POST"])
def _admin_usage_page():
    if not _admin_logged_in():
        return redirect(url_for("_admin_login"))
    message = session.pop("_admin_flash_message", "")
    if request.method == "POST":
        if not _admin_csrf_ok():
            abort(400)
        action = request.form.get("action", "")
        if action == "reset_usage":
            _admin_backup_local(_API_USAGE_FILE, "api_usage")
            try:
                usage_data = json.loads(_API_USAGE_FILE.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                usage_data = {}
            if not isinstance(usage_data, dict): usage_data = {}
            # Reset lifetime aggregate counters only; preserve timestamped quota history/guards.
            usage_data["providers"] = {}
            usage_data["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            _API_USAGE_FILE.write_text(json.dumps(usage_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.chmod(_API_USAGE_FILE, 0o600)
            message = "Lifetime usage totals reset হয়েছে। Daily/monthly quota history অক্ষত আছে।"
        elif action == "save_quotas":
            state = _api_quota_load()
            limits = state.setdefault("limits", {})
            bad = None
            for provider in _API_QUOTA_PROVIDERS:
                row_id = provider["id"]
                form_id = row_id.replace(":", "_")
                values = {}
                for field in ("daily_characters", "monthly_characters", "daily_requests", "monthly_requests"):
                    raw = request.form.get(f"limit_{form_id}_{field}", "0").strip()
                    try:
                        number = int(raw or "0")
                        if number < 0 or number > 10**12: raise ValueError()
                    except ValueError:
                        bad = f"{provider['label']}: {field} must be an integer from 0 to 1000000000000."
                        break
                    values[field] = number
                if bad: break
                limits[row_id] = values
            if bad:
                message = bad
            else:
                _api_quota_save(state)
                message = "Daily/monthly app guard limits saved. Limits apply to future calls from this app."
        elif action == "save_quota_alerts":
            raw = request.form.get("alert_threshold_percent", "80").strip()
            try:
                threshold = int(raw)
                if threshold < 50 or threshold > 99:
                    raise ValueError()
            except ValueError:
                message = "Alert threshold 50 থেকে 99 শতাংশের মধ্যে integer হতে হবে।"
            else:
                state = _api_quota_load()
                state["alert_threshold_percent"] = threshold
                _api_quota_save(state)
                message = f"Quota warning threshold {threshold}% saved."
        elif action == "refresh_provider_quotas":
            try:
                messages = _api_quota_refresh_live()
                message = "Provider quota refresh complete: " + "; ".join(messages)
            except Exception as exc:
                message = "Provider quota refresh failed: " + _api_quota_clean_error(f"{type(exc).__name__}: {exc}")
        else:
            abort(400)
    quota_rows = _api_quota_dashboard_rows()
    state = _api_quota_load()
    try:
        alert_threshold = int(state.get("alert_threshold_percent", 80))
    except (TypeError, ValueError):
        alert_threshold = 80
    if alert_threshold < 50 or alert_threshold > 99:
        alert_threshold = 80
    quota_alerts = [row for row in quota_rows if row.get("alert_level") in ("warning", "critical")]
    return render_template("admin_usage.html", csrf=_admin_csrf(), message=message,
                           usage=_api_usage_summary(), quota_rows=quota_rows,
                           quota_alerts=quota_alerts, alert_threshold=alert_threshold,
                           quota_signature=_api_quota_status_signature(quota_rows),
                           quota_state=state, now_ts=int(time.time()))


@app.route("/admin/usage/status.json", methods=["GET"])
def _admin_usage_status_json():
    """Admin-only polling endpoint. Refreshes provider usage endpoints (not generation APIs)."""
    if not _admin_logged_in():
        return jsonify({"error": "authentication_required"}), 401
    try:
        _api_quota_refresh_live()
        rows = _api_quota_dashboard_rows()
        alerts = [{"id": row["id"], "label": row["label"], "level": row["alert_level"],
                   "status": row["provider_status"], "message": row["alert_message"]}
                  for row in rows if row.get("alert_level") in ("warning", "critical")]
        return jsonify({"ok": True, "signature": _api_quota_status_signature(rows),
                        "alerts": alerts, "checked_at": int(time.time())}), 200
    except Exception as exc:
        return jsonify({"ok": False, "error": _api_quota_clean_error(f"{type(exc).__name__}: {exc}")}), 502



# ADMIN_BATCH_GENERATOR_V1
# BATCH_VISUAL_PROMPT_V1: visual instructions are kept separate from spoken scenes.
# ADMIN_BATCH_SCENE_MOTION_V1
def _admin_batch_worker(specs):
    for _job_pos, (job_id, url, voice, edited_scenes, visual_prompt, motion_scenes, visual_directions, video_size, edge_voice, variation, supplier_clip, supplier_clip_placement) in enumerate(specs):
        _ad_video_job_update(job_id, status="running", progress=1, stage="Queue থেকে কাজ শুরু হয়েছে…")
        # VARIATION_V1: each job in the batch gets its own seed (base + position),
        # so the videos in one batch all look different from each other.
        _job_variation = dict(variation) if isinstance(variation, dict) else {"mode": "auto"}
        if _job_variation.get("mode") == "auto" and _job_variation.get("seed"):
            try:
                _job_variation["seed"] = int(_job_variation["seed"]) + _job_pos
            except (TypeError, ValueError):
                pass
        _ad_video_worker(
            job_id, url,
            voice_provider=voice,
            edited_scenes=edited_scenes,
            visual_prompt=visual_prompt,
            motion_scenes=motion_scenes,
            visual_directions=visual_directions,
            video_size=video_size,
            edge_voice=edge_voice,
            variation=_job_variation,
            supplier_clip=supplier_clip,
            supplier_clip_placement=supplier_clip_placement,
        )

@app.route("/admin/batch", methods=["GET", "POST"])
def _admin_batch_page():
    if not _admin_logged_in():
        return redirect(url_for("_admin_login"))
    message = session.pop("_admin_flash_message", "")
    if request.method == "POST":
        if not _admin_csrf_ok():
            abort(400)
        urls = [x.strip() for x in request.form.get("urls", "").splitlines() if x.strip()]
        # SINGLE_VOICE_SELECTOR_V1: one selector value carries both
        # provider and Edge gender; old separate fields still work.
        voice, edge_voice = _resolve_voice_selection(
            request.form.get("voice_provider", "auto"),
            request.form.get("edge_voice"),
        ) or ("auto", "female")
        # BATCH_GENERATE_DESIGN_V1: same size + voice choice as /admin/generate.
        video_size = str(request.form.get("video_size") or "reels").strip().lower()
        if video_size not in VIDEO_SIZE_PRESETS:
            video_size = "reels"
        # VARIATION_V1: one variation request for the whole batch; each job
        # gets its own seed (base + position) in _admin_batch_worker.
        _batch_variation = _parse_variation_request({
            "mode": request.form.get("variation_mode"),
            "strength": request.form.get("variation_strength"),
            "seed": request.form.get("variation_seed"),
            "vary_voice": request.form.get("vary_voice") == "on",
            "vary_bgm": request.form.get("vary_bgm") == "on",
            "bgm_enabled": request.form.get("bgm_enabled") == "on",
            "subtitles_enabled": request.form.get("subtitles_enabled") == "on",
            "motion_enabled": _form_motion_enabled(request.form),
            "photo_interval": request.form.get("photo_interval"),
        })
        # BATCH_VISUAL_REMOVED_V1: the batch visual-prompt / scene-visual
        # inputs were removed from the form — under default settings they
        # only fed AI-image prompts, so
        # they changed nothing in the video. The API still accepts
        # visual_directions for when those features are enabled.
        visual_prompt = ""
        visual_directions = {"global": "", "scenes": []}

        # Four scene-specific motion instructions, shared by every product in this batch.
        # MOTION_EFFECTS_ALL_V1: every preset in the table is valid.
        allowed_motion_presets = set(_KEN_BURNS_PRESETS)
        motion_scenes = []
        for motion_index in range(1, 5):
            preset = str(request.form.get(f"motion_preset_{motion_index}") or "default").strip().lower()
            if preset not in allowed_motion_presets:
                preset = "default"
            motion_scenes.append({"preset": preset, "custom": ""})

        # SUPPLIER_CLIP_V1: one uploaded clip shared by the whole batch
        # (same product demo in every video), or none.
        _batch_clip = None
        _batch_clip_error = ""
        _batch_clip_id = clean(request.form.get("supplier_clip_id") or "")
        if _batch_clip_id:
            _clip_path = _supplier_clip_path(_batch_clip_id)
            if _clip_path is None:
                _batch_clip_error = "সাপ্লায়ার ক্লিপটি পাওয়া যায়নি — আবার আপলোড করুন।"
            else:
                _batch_clip = str(_clip_path)
        elif request.files.get("supplier_clip_file") and \
                request.files["supplier_clip_file"].filename:
            _clip_info, _clip_error = _supplier_clip_save_upload(
                request.files["supplier_clip_file"])
            if _clip_error:
                _batch_clip_error = _clip_error
            else:
                _batch_clip = _clip_info["path"]
        _batch_clip_placement = _supplier_clip_placement(
            request.form.get("supplier_clip_placement"))

        labels = ["HOOK", "PRODUCT", "DETAILS", "PRICE", "CTA"]
        raw_scenes = [
            {"label": label, "text": (request.form.get("scene_" + label) or "").strip()}
            for label in labels
        ]
        try:
            # BATCH_FIVE_SCENES_V1: same rule as /admin/generate — all
            # five manual scenes, never a silently shortened video.
            edited_scenes = _validate_script_scenes(
                json.dumps({"scenes": raw_scenes}, ensure_ascii=False),
                require_all=True)
        except Exception as exc:
            edited_scenes = None
            message = "নিজের স্ক্রিপ্ট ঠিক করুন: " + str(exc)[:220]
        if edited_scenes is None:
            pass
        elif _batch_clip_error:
            message = _batch_clip_error
        elif not urls or len(urls) > 10:
            message = "একবারে ১–১০টি product URL দিন।"
        else:
            specs=[]
            error=""
            # BATCH_DEDUPE_URLS_V1: the same product twice in one batch
            # would make two near-identical videos back to back.
            _seen_urls = set()
            _unique_urls = []
            for _u in urls:
                if _u not in _seen_urls:
                    _seen_urls.add(_u)
                    _unique_urls.append(_u)
            _dup_count = len(urls) - len(_unique_urls)
            urls = _unique_urls
            for url in urls:
                if not re.match(r"^https?://", url, re.I):
                    error=f"Invalid URL: {url[:120]}"; break
                try:
                    _check_public_url(url)
                except ValueError as exc:
                    error=str(exc); break
                job_id=uuid.uuid4().hex; now=time.time()
                specs.append((
                    job_id, url, voice, edited_scenes,
                    visual_prompt, motion_scenes, visual_directions,
                    video_size, edge_voice, _batch_variation,
                    _batch_clip, _batch_clip_placement,
                ))
            if error:
                message="Batch শুরু হয়নি: "+error[:240]
            else:
                with _AD_VIDEO_JOBS_LOCK:
                    for job_id,url,voice_choice,edited_scenes,visual_prompt,motion_scenes,visual_directions,video_size,edge_voice,variation,_clip,_clip_placement in specs:
                        _AD_VIDEO_JOBS[job_id]={"status":"queued","progress":0,"stage":"Batch queue-তে অপেক্ষা করছে…",
                            "created_at":now,"updated_at":now,"voice_provider":voice_choice,
                            "product":{"url":url}}
                    _persist_jobs_locked()
                threading.Thread(target=_admin_batch_worker,args=(specs,),daemon=True).start()
                message=f"Batch queue-তে {len(specs)}টি video job যোগ হয়েছে। Jobs & Logs-এ status দেখুন।"
                if _dup_count:
                    message += f" একই লিংক {_dup_count}বার ছিল — একবারই নেওয়া হয়েছে।"
    # BATCH_FORM_PRESERVE_V1: an error must not wipe the typed links /
    # script / settings. The redirect carries only the message, so the
    # submitted form rides in the session for one render.
    _batch_form_state = {}
    if request.method == "POST":
        _batch_form_state = {
            k: request.form.get(k, "") for k in (
                "urls", "video_size", "voice_provider",
                "scene_HOOK", "scene_PRODUCT", "scene_DETAILS",
                "scene_PRICE", "scene_CTA",
                "motion_preset_1", "motion_preset_2",
                "motion_preset_3", "motion_preset_4",
                "variation_strength", "variation_mode", "variation_seed",
                "photo_interval", "supplier_clip_placement")}
        for _k in ("vary_voice", "vary_bgm", "bgm_enabled",
                   "subtitles_enabled"):
            _batch_form_state[_k] = request.form.get(_k) == "on"
        _batch_form_state["motion_enabled"] = _form_motion_enabled(request.form)
        if message.startswith("Batch queue"):
            session.pop("_batch_form_state", None)
            _batch_form_state = {}
        else:
            session["_batch_form_state"] = _batch_form_state
    else:
        _batch_form_state = session.pop("_batch_form_state", {}) or {}
    with _AD_VIDEO_JOBS_LOCK:
        latest=[dict(_job_summary(jid,job), job_id=jid) for jid,job in sorted(_AD_VIDEO_JOBS.items(),key=lambda pair:pair[1].get("updated_at",0),reverse=True)[:30]]
    if request.method == "POST" and not request.args.get("ok"):
        from urllib.parse import quote
        return redirect(url_for("_admin_batch_page") + "?ok=1&msg=" + quote(message))
    
    message = request.args.get("msg", message)
    if request.method == "POST" and not request.args.get("ok"):
        from urllib.parse import quote
        return redirect(url_for("_admin_batch_page") + "?ok=1&msg=" + quote(message))
    
    message = request.args.get("msg", message)
    from flask import make_response
    resp = make_response(render_template("admin_batch.html",csrf=_admin_csrf(),message=message,jobs=latest,form_state=_batch_form_state,bgm_track_count=len(_collect_bgm_tracks())))
    # ব্রাউজার যাতে রিফ্রেশে পুরনো POST ডাটা না পাঠায়
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp

# ADMIN_VIDEO_LIBRARY_V2
_SCRIPT_LIBRARY_DIR = BASE / "script_library"
_LIBRARY_ALLOWED_EXTENSIONS = {
    "video": {".mp4"},
    "audio": {".mp3", ".wav", ".m4a", ".ogg"},
    "image": {".png", ".jpg", ".jpeg", ".webp"},
    "text": {".txt"},
}

def _admin_library_rows():
    rows = []
    totals = {"files": 0, "videos": 0, "bytes": 0, "scripts": 0}
    labels = {  # FULL_SWEEP_V1: Bangla labels like the rest of admin
        "video": "ভিডিও", "audio": "অডিও", "image": "ছবি",
        "text": "লেখা / ভয়েসের লেখা", "script": "সংরক্ষিত স্ক্রিপ্ট",
    }

    for kind, extensions in _LIBRARY_ALLOWED_EXTENSIONS.items():
        try:
            paths = sorted(
                (x for x in OUT.iterdir() if x.is_file() and x.suffix.lower() in extensions),
                key=lambda x: x.stat().st_mtime, reverse=True
            )
        except OSError:
            paths = []

        for path in paths:
            try:
                st = path.stat()
                name = path.name
                if Path(name).name != name:
                    continue
                rows.append({
                    "name": name, "kind": kind, "label": labels[kind],
                    "size": st.st_size, "size_mb": round(st.st_size / 1048576, 2),
                    "updated": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
                    "url": url_for("output_file", filename=name),
                })
                totals["files"] += 1
                totals["bytes"] += st.st_size
                if kind == "video":
                    totals["videos"] += 1
            except OSError:
                continue

    try:
        _SCRIPT_LIBRARY_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        scripts = sorted(
            (x for x in _SCRIPT_LIBRARY_DIR.iterdir()
             if x.is_file() and x.suffix.lower() == ".txt"),
            key=lambda x: x.stat().st_mtime, reverse=True
        )
    except OSError:
        scripts = []

    for path in scripts:
        try:
            st = path.stat()
            rows.append({
                "name": path.name, "kind": "script", "label": labels["script"],
                "size": st.st_size, "size_mb": round(st.st_size / 1048576, 2),
                "updated": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
                "url": url_for("_admin_library_script_file", filename=path.name),
                "content": path.read_text(encoding="utf-8", errors="replace")[:12000],
            })
            totals["files"] += 1
            totals["scripts"] += 1
            totals["bytes"] += st.st_size
        except OSError:
            continue

    rows.sort(key=lambda x: x["updated"], reverse=True)
    totals["size_mb"] = round(totals["bytes"] / 1048576, 2)
    return rows, totals


@app.route("/api/product-preview", methods=["GET"])
def _api_product_preview():
    """DEMO1_UI_V1: title/image/price for the generate-page live
    preview. Admin-only (global login guard + explicit check),
    http/https public URLs only, honest JSON errors, no secrets."""
    if not _admin_logged_in():
        return jsonify({"ok": False, "error": "আগে লগইন করুন।"}), 401
    url = clean(request.args.get("url") or "")
    if not url:
        return jsonify({"ok": False,
                        "error": "আগে প্রোডাক্ট লিংক দিন।"}), 400
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return jsonify({"ok": False,
                        "error": "সঠিক http:// বা https:// প্রোডাক্ট URL দিন।"}), 400
    try:
        _check_public_url(url)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)[:300]}), 400
    try:
        product = fetch_product(url)
    except Exception as exc:
        return jsonify({"ok": False,
                        "error": "প্রোডাক্টের তথ্য আনা যায়নি: "
                                 + str(exc)[:200]}), 502
    if not isinstance(product, dict):
        return jsonify({"ok": False,
                        "error": "প্রোডাক্টের তথ্য আনা যায়নি।"}), 502
    images = [str(u) for u in (product.get("images") or [])
              if isinstance(u, str) and u.strip()][:8]
    image = str(product.get("image") or "").strip()
    if image and image not in images:
        images.insert(0, image)
    if not image and images:
        image = images[0]
    title = clean(str(product.get("title") or ""))[:300]
    price = clean(str(product.get("price") or ""))[:120]
    if not title and not image:
        return jsonify({"ok": False, "url": url, "title": "",
                        "image": "", "images": [], "price": price,
                        "error": "এই লিংক থেকে প্রোডাক্টের নাম বা ছবি পাওয়া যায়নি।"}), 404
    return jsonify({"ok": True, "url": url, "title": title,
                    "image": image, "images": images, "price": price})


@app.route("/api/product-video-count", methods=["GET"])
def _api_product_video_count():
    """PRODUCT_VIDEO_COUNT_V1: how many videos exist for this link."""
    url = clean(request.args.get("url") or "")
    info = _product_video_info(url)
    return jsonify({"ok": True, "url": url, **info})


@app.route("/admin/library", methods=["GET"])
def _admin_library_page():
    denied = _admin_page_allowed()
    if denied:
        return denied
    files, totals = _admin_library_rows()
    return render_template(
        "admin_library.html", csrf=_admin_csrf(),
        message=session.pop("_admin_flash_message", ""),
        files=files, totals=totals,
        product_counts=_product_video_counts(),
    )


@app.route("/admin/library/script/<path:filename>", methods=["GET"])
def _admin_library_script_file(filename):
    denied = _admin_page_allowed()
    if denied:
        return denied
    if not re.fullmatch(r"script_[A-Za-z0-9_-]{1,100}\.txt", filename):
        abort(404)
    return send_from_directory(_SCRIPT_LIBRARY_DIR, filename, as_attachment=True)


@app.route("/admin/library/script/save", methods=["POST"])
def _admin_library_script_save():
    denied = _admin_page_allowed()
    if denied:
        return denied
    if not _admin_csrf_ok():
        abort(400)

    job_id = request.form.get("job_id", "").strip()
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        abort(400)

    with _AD_VIDEO_JOBS_LOCK:
        job = _AD_VIDEO_JOBS.get(job_id)
        if not isinstance(job, dict):
            abort(404)
        scenes = job.get("scenes") or []
        product = job.get("product") or {}
        title = str(product.get("title") or "Product Script")[:160]

    if not isinstance(scenes, list) or not scenes:
        session["_admin_flash_message"] = "এই Job-এ সংরক্ষণের মতো Script পাওয়া যায়নি।"
        return redirect(url_for("_admin_jobs_page"))

    lines = [title, "=" * min(len(title), 80), ""]
    for item in scenes:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            label, value = item[0], item[1]
        elif isinstance(item, dict):
            label = item.get("label", item.get("scene", "SCENE"))
            value = item.get("text", item.get("caption", ""))
        else:
            continue
        value = str(value or "").strip()
        if value:
            lines.extend([str(label).upper(), value, ""])

    content = "\n".join(lines).strip() + "\n"
    if len(content) < 10 or len(content) > 20000:
        session["_admin_flash_message"] = "Script-এর আকার গ্রহণযোগ্য নয়।"
        return redirect(url_for("_admin_jobs_page"))

    try:
        _SCRIPT_LIBRARY_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        filename = "script_" + job_id + ".txt"
        target = _SCRIPT_LIBRARY_DIR / filename
        tmp = target.with_suffix(".tmp")
        tmp.write_text(content, encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(target)
        session["_admin_flash_message"] = "Script Library-তে সংরক্ষণ হয়েছে: " + title
    except OSError as exc:
        session["_admin_flash_message"] = "Script save failed: " + str(exc)[:150]

    return redirect(url_for("_admin_jobs_page"))


def _admin_library_delete_one(kind, name):
    if not re.fullmatch(r"[A-Za-z0-9_. -]{1,180}", name) or Path(name).name != name:
        return False

    if kind == "script":
        if not re.fullmatch(r"script_[A-Za-z0-9_-]{1,100}\.txt", name):
            return False
        base = _SCRIPT_LIBRARY_DIR.resolve()
        target = (_SCRIPT_LIBRARY_DIR / name).resolve()
        allowed = {".txt"}
    else:
        allowed = _LIBRARY_ALLOWED_EXTENSIONS.get(kind)
        if not allowed:
            return False
        base = OUT.resolve()
        target = (OUT / name).resolve()

    if target.parent != base or target.suffix.lower() not in allowed or not target.is_file():
        return False
    target.unlink()
    return True


@app.route("/admin/library/bulk-delete", methods=["POST"])
def _admin_library_bulk_delete():
    denied = _admin_page_allowed()
    if denied:
        return denied
    if not _admin_csrf_ok():
        abort(400)

    items = request.form.getlist("items")
    if not items or len(items) > 250:
        session["_admin_flash_message"] = "Delete করার জন্য ফাইল নির্বাচন করো।"
        return redirect(url_for("_admin_library_page"))

    deleted = 0
    failed = 0
    for item in items:
        if "|" not in item:
            failed += 1
            continue
        kind, name = item.split("|", 1)
        try:
            if _admin_library_delete_one(kind, name):
                deleted += 1
            else:
                failed += 1
        except OSError:
            failed += 1

    session["_admin_flash_message"] = f"{deleted}টি ফাইল Delete হয়েছে।" + (f" {failed}টি করা যায়নি।" if failed else "")
    return redirect(url_for("_admin_library_page"))


# BGM_ADMIN_V1: manage background music from the admin panel — upload /
# list / delete tracks in assets/bgm/, the same folder
# _collect_bgm_tracks() reads. No new config files, no secrets. The global
# admin wall (before_request) already gates this page to a logged-in admin.
_BGM_ALLOWED_EXTS = {".mp3", ".wav", ".m4a", ".ogg"}
_BGM_MAX_BYTES = 50 * 1024 * 1024
_BGM_LEGACY_NAMES = ("background.mp3", "background.wav", "background.m4a",
                     "background.ogg", "music.mp3", "music.wav", "music.m4a",
                     "music.ogg")


def _bgm_dir():
    return Path(__file__).resolve().parent / "assets" / "bgm"


def _bgm_duration(path):
    """mm:ss via ffprobe, or '' when it cannot be read (never blocks)."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=15)
        seconds = float((result.stdout or "").strip())
        if seconds <= 0:
            return ""
        return f"{int(seconds // 60)}:{int(seconds % 60):02d}"
    except Exception:
        return ""


def _bgm_size_text(size):
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    return f"{max(1, size // 1024)} KB"


def _bgm_rows():
    """Tracks in assets/bgm/ first (deletable), then legacy root files
    (read-only). Each row: name / size text / duration / legacy flag."""
    rows = []
    bgm_dir = _bgm_dir()
    if bgm_dir.is_dir():
        for p in sorted(bgm_dir.iterdir()):
            if p.is_file() and p.suffix.lower() in _BGM_ALLOWED_EXTS:
                rows.append({"name": p.name, "size": _bgm_size_text(p.stat().st_size),
                             "duration": _bgm_duration(p), "legacy": False})
    assets_dir = Path(__file__).resolve().parent / "assets"
    for name in _BGM_LEGACY_NAMES:
        p = assets_dir / name
        if p.is_file():
            rows.append({"name": name, "size": _bgm_size_text(p.stat().st_size),
                         "duration": _bgm_duration(p), "legacy": True})
    return rows


def _bgm_save_upload(upload):
    """Validate + save an uploaded track. Returns (saved_name, error)."""
    if not upload or not upload.filename:
        return None, "গানের ফাইল বাছুন।"
    from werkzeug.utils import secure_filename
    name = secure_filename(str(upload.filename or ""))
    ext = Path(name).suffix.lower()
    if not name or ext not in _BGM_ALLOWED_EXTS:
        return None, "শুধু MP3, WAV, M4A বা OGG গান দেওয়া যাবে।"
    raw = upload.read(_BGM_MAX_BYTES + 1)
    if len(raw) > _BGM_MAX_BYTES:
        return None, "ফাইল ৫০ MB-এর বেশি হতে পারবে না (ছোট গান দিন)।"
    bgm_dir = _bgm_dir()
    bgm_dir.mkdir(parents=True, exist_ok=True)
    target = bgm_dir / name
    if target.exists():
        stem, suffix = target.stem, target.suffix
        n = 2
        while (bgm_dir / f"{stem}-{n}{suffix}").exists():
            n += 1
        target = bgm_dir / f"{stem}-{n}{suffix}"
    try:
        target.write_bytes(raw)
        os.chmod(target, 0o644)
    except OSError:
        return None, "গান সংরক্ষণ করা যায়নি।"
    return target.name, None


def _bgm_delete_track(name):
    """Delete one assets/bgm/ track. Returns (True, '') or (False, error).
    Only a plain file name directly inside assets/bgm/ with an audio
    extension — never anything else."""
    if not name or name != Path(name).name:
        return False, "সঠিক গানের নাম দিন।"
    if Path(name).suffix.lower() not in _BGM_ALLOWED_EXTS:
        return False, "শুধু গানের ফাইল মোছা যাবে।"
    bgm_dir = _bgm_dir()
    try:
        target = (bgm_dir / name).resolve()
        base = bgm_dir.resolve()
    except OSError:
        return False, "গানটি পাওয়া যায়নি।"
    if target.parent != base or not target.is_file():
        return False, "গানটি পাওয়া যায়নি।"
    try:
        target.unlink()
    except OSError:
        return False, "গানটি মোছা যায়নি।"
    return True, ""


@app.route("/admin/bgm", methods=["GET", "POST"])
def _admin_bgm_page():
    denied = _admin_page_allowed()
    if denied:
        return denied
    if request.method == "POST":
        if not _admin_csrf_ok():
            abort(400)
        action = str(request.form.get("action") or "")
        if action == "upload":
            saved, error = _bgm_save_upload(request.files.get("bgm_file"))
            session["_admin_flash_message"] = (
                f"“{saved}” যোগ হয়েছে।" if saved
                else (error or "গান যোগ করা যায়নি।"))
        elif action == "delete":
            name = str(request.form.get("name") or "")
            ok, error = _bgm_delete_track(name)
            session["_admin_flash_message"] = (
                f"“{name}” মুছে ফেলা হয়েছে।" if ok
                else (error or "মুছে ফেলা যায়নি।"))
        else:
            session["_admin_flash_message"] = "অজানা কাজ।"
        return redirect(url_for("_admin_bgm_page"))
    return render_template(
        "admin_bgm.html", csrf=_admin_csrf(),
        message=session.pop("_admin_flash_message", ""),
        tracks=_bgm_rows(),
    )



# LOGO_ADMIN_V1: change/remove the frame logo from the admin panel,
# same pattern as /admin/bgm. Upload writes assets/logo_custom.png
# (renderer prefers it over the shipped assets/logo.png); Remove
# deletes the custom file and writes assets/logo_disabled so no logo
# is stamped. The global admin wall gates these routes.
def _logo_save_upload(upload):
    """Validate + save an uploaded logo. Returns (True, '')/(False, error)."""
    if not upload or not upload.filename:
        return False, "লোগোর PNG ফাইল বাছুন।"
    from werkzeug.utils import secure_filename
    name = secure_filename(str(upload.filename or ""))
    if not name or Path(name).suffix.lower() != ".png":
        return False, "শুধু PNG লোগো দেওয়া যাবে।"
    raw = upload.read(_LOGO_MAX_BYTES + 1)
    if len(raw) > _LOGO_MAX_BYTES:
        return False, "লোগো ৫ MB-এর বেশি হতে পারবে না।"
    try:
        import io
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as opened:
            if opened.format != "PNG":
                return False, "ফাইলটি আসল PNG ছবি নয়।"
            opened.verify()
        with Image.open(io.BytesIO(raw)) as opened:
            if not (64 <= opened.width <= 4096
                    and 64 <= opened.height <= 4096):
                return False, "লোগোর মাপ ৬৪×৬৪ থেকে ৪০৯৬×৪০৯৬-এর মধ্যে হতে হবে।"
            prepared = _prepare_logo_image(opened.copy())
    except Exception:
        return False, "ফাইলটি আসল PNG ছবি নয়।"
    assets = _logo_dir()
    try:
        assets.mkdir(parents=True, exist_ok=True)
        prepared.save(assets / "logo_custom.png", format="PNG")
        os.chmod(assets / "logo_custom.png", 0o644)
        (assets / "logo_disabled").unlink(missing_ok=True)
    except OSError:
        return False, "লোগো সংরক্ষণ করা যায়নি।"
    return True, ""


def _logo_remove():
    """Remove the stamped logo (custom deleted + disabled marker)."""
    assets = _logo_dir()
    try:
        assets.mkdir(parents=True, exist_ok=True)
        (assets / "logo_custom.png").unlink(missing_ok=True)
        (assets / "logo_disabled").write_text("removed\n", encoding="utf-8")
    except OSError:
        return False, "লোগো মোছা যায়নি।"
    return True, ""


@app.route("/admin/logo", methods=["GET", "POST"])
def _admin_logo_page():
    denied = _admin_page_allowed()
    if denied:
        return denied
    if request.method == "POST":
        if not _admin_csrf_ok():
            abort(400)
        action = str(request.form.get("action") or "")
        if action == "upload":
            ok, error = _logo_save_upload(request.files.get("logo_file"))
            session["_admin_flash_message"] = (
                "নতুন লোগো যোগ হয়েছে — এখন থেকে প্রতিটা ফ্রেমে এই লোগো বসবে।"
                if ok else (error or "লোগো যোগ করা যায়নি।"))
        elif action == "remove":
            ok, error = _logo_remove()
            session["_admin_flash_message"] = (
                "লোগো মুছে ফেলা হয়েছে — এখন কোনো লোগো বসবে না।"
                if ok else (error or "লোগো মোছা যায়নি।"))
        else:
            session["_admin_flash_message"] = "অজানা কাজ।"
        return redirect(url_for("_admin_logo_page"))
    current = _logo_current_path()
    return render_template(
        "admin_logo.html", csrf=_admin_csrf(),
        message=session.pop("_admin_flash_message", ""),
        has_logo=current is not None,
        logo_version=int(current.stat().st_mtime) if current else 0,
        is_custom=bool(current and current.name == "logo_custom.png"),
    )


@app.route("/admin/logo/image")
def _admin_logo_image():
    denied = _admin_page_allowed()
    if denied:
        return denied
    current = _logo_current_path()
    if current is None:
        abort(404)
    return send_from_directory(current.parent, current.name,
                               mimetype="image/png", max_age=0)


if __name__ == "__main__":
    print("\\nAI Product Video Studio: http://127.0.0.1:8787")
    # SOCIAL_SCHEDULE_V1: the in-app scheduler thread (posts
    # scheduled for a time go out from here — no external service).
    _schedule_start_worker()
    # LOOP_LIVE_V1: the live monitor thread (watches the FFmpeg child).
    _live_start_worker()
    app.run(host="127.0.0.1", port=8787, debug=False)