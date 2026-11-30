#!/usr/bin/env python3
"""Safe opt-in AI product-scene upgrade for AI Product Video Studio.

Run from the project directory with: python3 upgrade_ai_video_studio_v1.py
Creates a timestamped app.py backup before changing anything.
AI image generation is OFF unless AD_AI_SCENE_MODE=gemini is explicitly set.
"""
from pathlib import Path
from datetime import datetime
import re, shutil, sys

ROOT = Path.cwd()
APP = ROOT / 'app.py'
if not APP.is_file():
    print('ERROR: app.py পাওয়া যায়নি। আগে চালাও: cd /mnt/data3/Ai-Video')
    sys.exit(2)
source = APP.read_text(encoding='utf-8')
if 'AI_AD_SCENE_GENERATION_V1' in source:
    print('এই upgrade ইতিমধ্যে app.py-তে আছে; কোনো পরিবর্তন করা হয়নি।')
    sys.exit(0)

backup = ROOT / f"app.py.before-ai-scene-{datetime.now().strftime('%Y%m%d-%H%M%S')}.backup"

helper = r'''# AI_AD_SCENE_GENERATION_V1: optional Gemini reference-image-to-ad-scene generation.
def _generate_gemini_ad_scene_image_v1(product, scene_label, caption, reference_image, output_path, scene_index):
    """Generate a clean lifestyle/hero still using the product image as visual reference.

    This is image generation, not true image-to-video. It is explicitly opt-in because
    image-generation models may incur charges and availability/quotas vary by account.
    """
    import base64
    import io
    from PIL import Image, ImageOps

    _load_script_api_env()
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
    prompt = (
        'Create one photorealistic commercial advertising photograph in vertical 9:16 composition. '
        'Use the attached product photo as the strict visual reference. Keep the product identity, '
        'silhouette, dimensions, visible buttons/parts, colors, logo and packaging as faithful as possible. '
        'Do not invent extra accessories, certifications, performance claims, labels or text. '
        'Do not render any typography, subtitles, watermarks or UI. Natural realistic lighting, '
        'credible materials, commercial photography, detailed but uncluttered scene. '
        'The product must remain clearly visible and be the main subject. If the product use is not '
        'obvious from the reference, create a tasteful hero/product-display scene rather than inventing use. '
        f'Product title from source page: {title}. Scene purpose: {label}. '
        f'Context only (do not write this as text in image): {caption_context}. '
        'Generate a new environment/composition, not a collage or a screenshot. '
        'Output image only, portrait 9:16.'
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


def _render_ai_scene_with_caption_v1(product, scenes, index, ai_image_path, filepath):
    """Add restrained, legible Bengali caption/CTA over an AI-generated portrait scene."""
    from PIL import Image, ImageDraw
    image = Image.open(ai_image_path).convert('RGBA')
    image = ImageOps.fit(image, (720, 1280), method=Image.Resampling.LANCZOS)
    # Gradient-like dark panel keeps the photo dominant while protecting caption contrast.
    panel = Image.new('RGBA', image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(panel)
    draw.rectangle((0, 955, 720, 1280), fill=(0, 0, 0, 172))
    image = Image.alpha_composite(image, panel).convert('RGB')
    draw = ImageDraw.Draw(image)
    label, caption = scenes[index]
    title = clean(str(product.get('title') or ''))
    if len(title) > 62:
        title = title[:59].rsplit(' ', 1)[0] + '…'
    caption = clean(str(caption or ''))
    if len(caption) > 110:
        caption = caption[:107].rsplit(' ', 1)[0] + '…'
    if title:
        _ad_text(draw, title, 360, 982, load_font(23, True, 'bn'), (255,255,255), 650, max_lines=2, gap=4, align='center')
    _ad_text(draw, caption, 360, 1040 if title else 1000, load_font(18, True, 'bn'), (242,242,242), 650, max_lines=3, gap=5, align='center')
    draw.rounded_rectangle((230, 1187, 490, 1238), radius=18, fill=(255,255,255))
    _ad_text(draw, 'অর্ডার / বিস্তারিত', 360, 1200, load_font(18, True, 'bn'), (15,15,15), 240, max_lines=1, gap=2, align='center')
    image.save(filepath, format='PNG', optimize=True)


'''

marker = 'def make_video(p, scenes, voice_provider="auto"):'
if marker not in source:
    print('ERROR: make_video() marker পাওয়া যায়নি; কোনো পরিবর্তন করা হয়নি।')
    sys.exit(3)
source = source.replace(marker, helper + marker, 1)

old = '''        still = work / f"scene_{i:02d}.png"
        scene_product_img = (product_images[i] if i < len(product_images) else product_images[i % len(product_images)]) if product_images else None
        _render_ad_scene(p, scenes, i, scene_product_img, still)
        clip = work / f"clip_{i:02d}.mp4"
'''
new = '''        still = work / f"scene_{i:02d}.png"
        scene_product_img = (product_images[i] if i < len(product_images) else product_images[i % len(product_images)]) if product_images else None
        ai_scene_enabled = (os.getenv('AD_AI_SCENE_MODE') or 'off').strip().lower() == 'gemini'
        ai_scene_created = False
        if ai_scene_enabled:
            try:
                _ad_video_progress_current(46 + int(42 * i / max(1, len(scenes))), f"AI বিজ্ঞাপনের দৃশ্য তৈরি হচ্ছে: {i+1}/{len(scenes)}…")
                _generate_gemini_ad_scene_image_v1(p, label, caption, scene_product_img, still, i)
                _render_ai_scene_with_caption_v1(p, scenes, i, still, still.with_name(still.stem + '_captioned.png'))
                captioned = still.with_name(still.stem + '_captioned.png')
                captioned.replace(still)
                ai_scene_created = True
            except Exception as ai_exc:
                print('AI scene generation failed; using existing renderer:', str(ai_exc)[:300])
        if not ai_scene_created:
            _render_ad_scene(p, scenes, i, scene_product_img, still)
        clip = work / f"clip_{i:02d}.mp4"
'''
if old not in source:
    print('ERROR: video scene render block match হয়নি; কোনো পরিবর্তন করা হয়নি।')
    sys.exit(4)
source = source.replace(old, new, 1)

# Add a Bing RSS fallback when DuckDuckGo is blocked or returns no usable sources.
route_marker = '''                if sources:
                    research_notes.append("বাইরের সার্চে পাওয়া ফলাফলগুলো যাচাই করার সূত্র; সার্চ snippet-কে নিশ্চিত পণ্যের বৈশিষ্ট্য হিসেবে ধরা হয়নি।")
'''
route_fallback = '''                if not sources and query:
                    try:
                        import xml.etree.ElementTree as ET
                        bing = requests.get(
                            "https://www.bing.com/search", params={"format": "rss", "q": query[:350]},
                            headers={**HEADERS, "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"},
                            timeout=10,
                        )
                        bing.raise_for_status()
                        root = ET.fromstring(bing.content)
                        seen_bing = {str(item.get("url") or "") for item in sources}
                        for entry in root.findall(".//item"):
                            label = clean(entry.findtext("title") or "")
                            href = clean(entry.findtext("link") or "")
                            summary = clean(entry.findtext("description") or "")
                            parsed = urlparse(href)
                            if parsed.scheme not in ("http", "https") or not parsed.netloc or not label or href in seen_bing:
                                continue
                            sources.append({"title": label[:240], "url": href[:1000], "snippet": summary[:600], "kind": "web_search_lead"})
                            seen_bing.add(href)
                            if len(sources) >= 6:
                                break
                        if sources:
                            research_notes.append("DuckDuckGo ফল না পাওয়ায় Bing RSS fallback ব্যবহার করা হয়েছে; ফলাফলগুলো যাচাইয়ের সূত্র মাত্র।")
                    except Exception as bing_exc:
                        research_notes.append("Bing fallback-ও পাওয়া যায়নি: " + str(bing_exc)[:120])
                if sources:
                    research_notes.append("বাইরের সার্চে পাওয়া ফলাফলগুলো যাচাই করার সূত্র; সার্চ snippet-কে নিশ্চিত পণ্যের বৈশিষ্ট্য হিসেবে ধরা হয়নি।")
'''
if route_marker in source:
    source = source.replace(route_marker, route_fallback, 1)
else:
    print('WARNING: product research route-এ Bing fallback marker পাওয়া যায়নি; scene generation patch হবে, research fallback বাদ থাকবে।')

shutil.copy2(APP, backup)
APP.write_text(source, encoding='utf-8')
print('SUCCESS: AI scene upgrade যোগ করা হয়েছে।')
print(f'Backup: {backup.name}')
print('AI scene mode এখন OFF (কোনো image API call হবে না), নিরাপত্তার জন্য।')
print('ঐচ্ছিকভাবে .env-এ AD_AI_SCENE_MODE=gemini যোগ করলে প্রতি scene-এ Gemini image-generation API call হবে; এর জন্য টাকা লাগতে পারে।')
