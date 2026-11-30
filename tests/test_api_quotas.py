#!/usr/bin/env python3
"""Offline behavioural tests for local API quota guards; no provider calls/secrets."""
import ast
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
source = (ROOT / "app.py").read_text(encoding="utf-8")
tree = ast.parse(source)
needed_functions = {
    "_record_api_usage", "_api_quota_load", "_api_quota_save",
    "_api_quota_parse_duration", "_api_quota_next_local_day",
    "_api_quota_next_local_month", "_api_quota_next_utc_reset",
    "_api_quota_next_pacific_midnight", "_api_quota_events",
    "_api_quota_window_counts", "_api_quota_clean_error",
    "_api_quota_guard", "_api_quota_handle_response", "_api_quota_handle_response_unlocked",
    "_api_quota_dashboard_rows", "_api_quota_extract_metrics", "_api_quota_status_signature",
}
body = []
for node in tree.body:
    if isinstance(node, ast.ClassDef) and node.name == "_APIQuotaBlocked":
        body.append(node)
    elif isinstance(node, ast.FunctionDef) and node.name in needed_functions:
        body.append(node)
    elif isinstance(node, ast.Assign) and any(
        isinstance(target, ast.Name) and target.id == "_API_QUOTA_PROVIDERS"
        for target in node.targets
    ):
        body.append(node)
missing = needed_functions - {
    n.name for n in body if isinstance(n, ast.FunctionDef)
}
if missing:
    raise SystemExit("FAIL missing quota implementation: " + ", ".join(sorted(missing)))

class NS(dict):
    __getattr__ = dict.__getitem__

with tempfile.TemporaryDirectory(prefix="api-quota-test-") as td:
    t = Path(td)
    env = NS(
        json=json, os=os, re=re, threading=threading, time=time, Path=Path,
        _API_USAGE_FILE=t / ".api_usage.json",
        _API_USAGE_LOCK=threading.Lock(),
        _API_QUOTA_FILE=t / ".api_quotas.json",
        _API_QUOTA_LOCK=threading.RLock(),
    )
    exec(compile(ast.Module(body=body, type_ignores=[]), str(ROOT / "app.py"), "exec"), env)

    def ok(condition, text):
        if not condition:
            raise SystemExit("FAIL: " + text)
        print("PASS:", text)

    # Local cap uses per-provider timestamped events.
    env["_record_api_usage"]("gemini", "script", 9, True, 0.1)
    state = env["_api_quota_load"]()
    state["limits"]["script:gemini"] = {
        "daily_characters": 10, "monthly_characters": 100,
        "daily_requests": 5, "monthly_requests": 50,
    }
    env["_api_quota_save"](state)
    try:
        env["_api_quota_guard"]("gemini", "script", 2)
    except env["_APIQuotaBlocked"]:
        blocked = True
    else:
        blocked = False
    ok(blocked, "local daily character cap blocks the next over-cap request")

    row = next(r for r in env["_api_quota_dashboard_rows"]() if r["id"] == "script:gemini")
    ok(row["daily_chars"] == 9 and row["daily_char_remaining"] == 1,
       "dashboard reports daily observed characters and remaining local cap")

    class Response:
        def __init__(self, status_code, headers=None, text=""):
            self.status_code = status_code
            self.headers = headers or {}
            self.text = text

    env["_api_quota_handle_response"]("cerebras", "script", Response(429, text="rate limit"))
    cool = env["_api_quota_load"]()["cooldowns"].get("script:cerebras", {})
    ok(cool.get("until", 0) > time.time() and "estimated" in cool.get("source", ""),
       "429 without reset headers records a clearly estimated cooldown")
    try:
        env["_api_quota_guard"]("cerebras", "script", 1)
    except env["_APIQuotaBlocked"]:
        blocked = True
    else:
        blocked = False
    ok(blocked, "active 429 cooldown blocks another request")
    row = next(r for r in env["_api_quota_dashboard_rows"]() if r["id"] == "script:cerebras")
    ok(row["cooldown_until"] is not None and row["provider_reset_at"] is None,
       "estimated internal retry cooldown is not misrepresented as an official provider reset")

    env["_api_quota_handle_response"]("cerebras", "script", Response(200))
    ok("script:cerebras" not in env["_api_quota_load"]()["cooldowns"],
       "successful response clears transient cooldown")

    before = time.time()
    env["_api_quota_handle_response"]("groq", "script", Response(429, {"Retry-After": "12"}, "slow down"))
    groq = env["_api_quota_load"]()["cooldowns"]["script:groq"]
    ok(10 <= groq["until"] - before <= 13 and groq["source"] == "Retry-After response header",
       "Retry-After header becomes a reset countdown")

    # Provider-reported metrics from normal completion response headers are parsed without API calls.
    metrics = env["_api_quota_extract_metrics"]({
        "x-ratelimit-limit-requests": "100", "x-ratelimit-remaining-requests": "20",
        "x-ratelimit-reset-requests": "2h", "x-ratelimit-limit-tokens": "10000",
        "x-ratelimit-remaining-tokens": "5000", "x-ratelimit-reset-tokens": "30s"
    }, time.time())
    ok(len(metrics) == 2 and metrics[0]["used_percent"] == 80.0 and metrics[1]["remaining"] == 5000.0,
       "official rate headers normalize daily requests and token windows")

    env["_api_quota_handle_response"]("groq", "script", Response(200, {
        "x-ratelimit-limit-requests": "100", "x-ratelimit-remaining-requests": "10",
        "x-ratelimit-reset-requests": "1h"
    }))
    snap = env["_api_quota_load"]()["snapshots"]["script:groq"]
    ok(snap["status"] == "ok" and snap["metrics"][0]["remaining"] == 10.0,
       "last Groq response persists provider-reported remaining limit")

    env["_api_quota_handle_response"]("gemini", "script", Response(429, text='{"error":{"message":"Daily quota exceeded"}}'))
    state = env["_api_quota_load"]()
    ok(state["snapshots"]["script:gemini"]["status"] == "quota_exhausted" and
       state["cooldowns"]["script:gemini"]["quota_state"] == "quota_exhausted",
       "daily quota error is explicitly marked as exhausted")

    # Alerts distinguish provider-declared usage from app-local caps.
    state = env["_api_quota_load"]()
    state["snapshots"]["voice:elevenlabs"] = {
        "status": "ok", "source": "ElevenLabs subscription API",
        "used_chars": 800, "limit_chars": 1000
    }
    state["alert_threshold_percent"] = 80
    env["_api_quota_save"](state)
    row = next(r for r in env["_api_quota_dashboard_rows"]() if r["id"] == "voice:elevenlabs")
    ok(row["alert_level"] == "warning" and row["provider_used_percent"] == 80.0,
       "provider usage at alert threshold produces a warning")
    state = env["_api_quota_load"]()
    state["snapshots"]["voice:elevenlabs"]["used_chars"] = 1000
    env["_api_quota_save"](state)
    row = next(r for r in env["_api_quota_dashboard_rows"]() if r["id"] == "voice:elevenlabs")
    ok(row["provider_status"] == "quota_exhausted" and row["alert_level"] == "critical",
       "provider-reported 100% usage is shown as limit exhausted")

print("PASS: API quota behavioural tests completed without external requests")
