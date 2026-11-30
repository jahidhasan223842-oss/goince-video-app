#!/usr/bin/env python3
"""ভয়েস সেবাগুলোর অবস্থা দেখায়। কোনো কী বা গোপন তথ্য ছাপা হয় না, তাই আউটপুট নিশ্চিন্তে পাঠানো যায়।
ব্যবহার: python3 voice_check.py
"""
import datetime, os
import requests
import app

app._load_script_api_env()


def has(name):
    v = (os.getenv(name) or "").strip()
    return f"আছে ({len(v)} অক্ষর)" if v else "নেই"


now = datetime.datetime.now(datetime.timezone.utc)
print("সার্ভারের সময় (UTC):", now.strftime("%Y-%m-%d %H:%M:%S"),
      " <- ফোনের UTC সময়ের সাথে মেলান; ৫ মিনিটের বেশি ফারাক থাকলে edge-tts ৪০৩ দিতে পারে")
try:
    from importlib.metadata import version
    print("edge-tts সংস্করণ:", version("edge-tts"))
except Exception:
    print("edge-tts: ইনস্টল নেই")
print("GEMINI_API_KEY:", has("GEMINI_API_KEY"))
print("ELEVENLABS_API_KEY:", has("ELEVENLABS_API_KEY"))
vid = (os.getenv("ELEVENLABS_VOICE_ID") or "").strip()
print("ELEVENLABS_VOICE_ID:", (f"{vid} ({len(vid)} অক্ষর; ElevenLabs-এর ভয়েস আইডি সাধারণত ২০ অক্ষরের)" if vid else "সেট নেই (স্বয়ংক্রিয় বাছাই)"))
print("AD_TTS_ORDER (.env):", (os.getenv("AD_TTS_ORDER") or "সেট নেই (ডিফল্ট)"))
print("এখন ব্যবহৃত ক্রম:", app._tts_order())

key = (os.getenv("ELEVENLABS_API_KEY") or "").strip()
if key:
    H = {"xi-api-key": key}
    print("\n--- ElevenLabs ---")
    try:
        r = requests.get("https://api.elevenlabs.io/v1/user/subscription", headers=H, timeout=20)
        if r.status_code == 200:
            j = r.json()
            print("প্ল্যান:", j.get("tier"), "| ব্যবহৃত/সীমা:", j.get("character_count"), "/", j.get("character_limit"))
        else:
            print("প্ল্যানের তথ্য পাওয়া যায়নি: HTTP", r.status_code, r.text[:120])
    except Exception as exc:
        print("প্ল্যান চেক ব্যর্থ:", exc)
    try:
        r = requests.get("https://api.elevenlabs.io/v1/voices", headers=H, timeout=20)
        print("ভয়েস তালিকা: HTTP", r.status_code)
        voices = r.json().get("voices") or []
        for v in voices[:25]:
            print(f"  {v.get('voice_id')}  | {v.get('name')} | {v.get('category')}")
        if len(voices) > 25:
            print(f"  ... আরও {len(voices) - 25}টি")
    except Exception as exc:
        print("ভয়েস তালিকা ব্যর্থ:", exc)
