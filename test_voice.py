#!/usr/bin/env python3
"""ব্যবহার: python3 test_voice.py gemini|elevenlabs|edge ["বাংলা ও English লেখা"]
একটা ভয়েস সেবা আলাদাভাবে পরীক্ষা করে output/voice_test_<সেবা>.mp3 বানায়।"""
import os, sys
import app
app._load_script_api_env()
name = (sys.argv[1] if len(sys.argv) > 1 else '').lower()
keys = {'gemini': 'GEMINI_API_KEY', 'elevenlabs': 'ELEVENLABS_API_KEY'}
if name not in ('gemini', 'elevenlabs', 'edge'):
    sys.exit('ব্যবহার: python3 test_voice.py gemini|elevenlabs|edge "লেখা"')
if name in keys and not os.getenv(keys[name], '').strip():
    sys.exit(f'{keys[name]} সেট করা নেই (.env ফাইলে দিন)')
text = sys.argv[2] if len(sys.argv) > 2 else 'MLSM-202 Portable Electric Sewing Machine। ঘরে বসেই সহজে সেলাই করুন, দাম মাত্র ১২৫০ টাকা। আজই অর্ডার করুন।'
out = app.OUT / f'voice_test_{name}.mp3'
try:
    app._tts_call(name, text, out)
except Exception as exc:
    sys.exit(f'ব্যর্থ: {exc}')
print(f'সফল: {out}  ({app._probe_seconds(out):.1f} সেকেন্ড, {out.stat().st_size // 1024} KB)')
print('ফাইলটা প্লেয়ারে চালিয়ে শুনে নিন।')
