#!/usr/bin/env python3
"""Offline smoke checks for AI Product Video Studio; does not call providers or inspect secrets."""
from pathlib import Path
import ast
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app.py"
TEMPLATES = ROOT / "templates"

result = subprocess.run([sys.executable, "-m", "py_compile", str(APP)], capture_output=True, text=True)
if result.returncode:
    print(result.stderr)
    raise SystemExit("FAIL: app.py syntax check")

source = APP.read_text(encoding="utf-8")
tree = ast.parse(source)
functions = {node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
required_functions = {
    "make_video", "_record_api_usage", "_api_quota_guard", "_api_quota_dashboard_rows", "_api_quota_extract_metrics", "_api_quota_status_signature", "_api_quota_refresh_live", "_admin_usage_status_json", "_admin_voice_preview",
    "_admin_usage_page", "_admin_library_page",
    "_admin_batch_page", "_admin_api_test_page", "_admin_backup_page",
    "_admin_security_page", "_admin_control_center",
    "_resolve_variation", "_ken_burns_exprs", "_collect_bgm_tracks",
}
missing = sorted(required_functions - functions)
if missing:
    raise SystemExit("FAIL: missing backend features: " + ", ".join(missing))

required_templates = {
    "admin_base.html", "admin_control.html", "admin_panel.html",
    "admin_voice.html", "admin_api_test.html", "admin_usage.html", "admin_jobs.html",
    "admin_video_settings.html", "admin_library.html", "admin_batch.html",
    "admin_backup.html", "admin_security.html", "admin_login.html", "index.html",
    "admin_social.html", "admin_social_post.html", "admin_social_scheduled.html",
    "admin_social_live.html", "admin_bgm.html", "admin_logo.html",
}
missing_templates = sorted(name for name in required_templates if not (TEMPLATES / name).is_file())
if missing_templates:
    raise SystemExit("FAIL: missing templates: " + ", ".join(missing_templates))

try:
    from jinja2 import Environment, FileSystemLoader
except ImportError:
    print("NOTE: Jinja2 not installed; template compilation skipped. Install requirements.txt and rerun.")
else:
    env = Environment(loader=FileSystemLoader(str(TEMPLATES)))
    for template in sorted(TEMPLATES.glob("*.html")):
        env.get_template(template.name)

required_markers = [
    "API_USAGE_TRACKING_V1", "API_QUOTA_TRACKING_V1", "API_QUOTA_MONITOR_V3", "ADMIN_VOICE_PREVIEW_V1", "ADMIN_VIDEO_LIBRARY_V2",
    "ADMIN_BATCH_GENERATOR_V1",
    "VIDEO_FPS", "_admin_backup_local",
    "VIDEO_SIZE_PRESETS", "EDGE_BANGLA_VOICES",
    "BUNDLED_FONTS_V1", "WORKDIR_CLEANUP_V1", "MANUAL_ONLY_V1",
    "CANVAS_PROPORTIONAL_LAYOUT_V1",
    "PLAIN_POST_SIZE_V1", "MOTION_PRESET_TO_KEN_BURNS_V1",
    "OVERLAY_SCALE_FIX_V1", "STRICT_SCENES_API_V1", "NARRATION_FAIL_LOUD_V1",
    "PRO_FRAME_PRICE_BADGE_V1", "GEMINI_VOICE_SLOTS_V1", "GEMINI_CHAIN_FIRST_V1",
    "MOTION_LABELS_HONEST_V1", "LIGHT_CAPTION_PANEL_V1",
    "VARIATION_V1", "VARIATION_END_CARD_V1", "VARIATION_XFADE_V1",
    "FRAME_FILL_LIGHT_BG_V1", "CAPTION_AUTOFIT_V1", "END_CARD_COD_V1",
    "PRICE_BADGE_ANCHOR_V1", "GEMINI_SELECTION_AUDIT_V1",
    "SINGLE_VOICE_SELECTOR_V1", "MOTION_EFFECTS_ALL_V1",
    "VOICE_PROVIDERS_REMOVED_V1", "MOTION_OFF_V1", "MOTION_PRESET_FIX_V1",
    "SOCIAL_MEDIA_POSTING_V1", "SOCIAL_POST_FIELDS_V1",
    "FACEBOOK_TOKEN_PASTE_V1", "SOCIAL_REMOVE_SAFETY_V1",
    "SOCIAL_DESIGN_V1", "SOCIAL_FIXES_V1", "SOCIAL_FRAMEPICK_V1",
    "SOCIAL_FB_THUMB_V1", "FRAME_REEL_V1", "SOCIAL_SCHEDULE_V1", "LOOP_LIVE_V1",
    "BGM_TOGGLE_V1", "BGM_ADMIN_V1", "CLOUDFLARE_WORKERS_AI_INTEGRATION_V1",
    "FB_REELS_FORMAT_V1", "GALLERY_SCENES_V1", "PROFESSIONAL_TRANSITIONS_V1",
    "LOGO_STAMP_V1", "LOGO_ADMIN_V1", "GALLERY_ALL_PHOTOS_V1", "PHOTO_INTERVAL_V1", "PHOTO_CYCLE_V1", "PHOTO_SHUFFLE_V1",
    "NO_TITLE_TEXT_V1",
]
missing_markers = [item for item in required_markers if item not in source]
if missing_markers:
    raise SystemExit("FAIL: feature marker missing: " + ", ".join(missing_markers))

print("PASS: Python syntax")
print("PASS: required backend feature functions")
print("PASS: required UI templates")
print("PASS: Jinja template compilation (when Jinja2 is installed)")
print("PASS: expected feature markers")
print("No network/API request was made by this test.")
