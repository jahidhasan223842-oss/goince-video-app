#!/usr/bin/env python3
"""ব্যবহার: python3 debug_images.py "https://আপনার-সাইট/প্রোডাক্ট-পেজ"
কোন কোন ছবি, কেন নেওয়া হলো তা দেখায়। লিংক ভুল বা পেজ না পড়া গেলে কারণ জানায়।
নিজের লোকাল সাইট হলে: AD_ALLOW_PRIVATE_URLS=1 python3 debug_images.py "http://192.168.x.x:3000/..."
"""
import sys
import app

if len(sys.argv) < 2:
    sys.exit('লিংক দিন: python3 debug_images.py "https://..."')
url = sys.argv[1].strip()
try:
    app._check_public_url(url)
except ValueError as exc:
    sys.exit("লিংকটি গ্রহণযোগ্য নয়: " + str(exc))
try:
    response = app._safe_get(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/125 Safari/537.36"}, timeout=(6, 18))
    print(f"পেজ পড়া গেছে: HTTP {response.status_code}, {len(response.text)} অক্ষর")
    response.raise_for_status()
except Exception as exc:
    sys.exit("পেজ পড়া যায়নি: " + str(exc)[:200])
urls = app._collect_product_image_urls(url)
info = getattr(app._collect_product_image_urls, "last_debug", [])
print(f"মোট {len(urls)}টি ছবি পাওয়া গেছে (ভিডিওতে সর্বোচ্চ ১০টি যায়):")
for i, d in enumerate(info[:20], 1):
    print(f"{i:>2}. [{d['score']:>3}] {d['why']}\n    {d['url']}")
