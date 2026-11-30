#!/usr/bin/env python3
"""Safely upgrade the existing Ai-Video make_script() to include free web-search context."""
from pathlib import Path
import ast
import datetime
import shutil
import sys

HELPER = r'''
# FREE_PRODUCT_RESEARCH_CONTEXT_V1: free search results are leads, not verified product facts.
def _free_product_research_context_v1(title, description=""):
    """Return a few public search snippets; never treat them as verified product specifications."""
    try:
        import ipaddress
        import socket
        from bs4 import BeautifulSoup
        from urllib.parse import urlparse

        query = " ".join(str(x or "").strip() for x in (title, str(description or "")[:180]) if str(x or "").strip())
        if not query:
            return {"query": "", "sources": [], "note": "সার্চের জন্য পর্যাপ্ত তথ্য নেই।"}

        headers = {
            **HEADERS,
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        }
        response = requests.get(
            "https://html.duckduckgo.com/html/", params={"q": query[:350]},
            headers=headers, timeout=8, allow_redirects=True,
        )
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")
        results, seen = [], set()

        for item in soup.select(".result"):
            link = item.select_one("a.result__a")
            snippet_node = item.select_one(".result__snippet")
            if not link:
                continue
            href = str(link.get("href") or "").strip()
            label = clean(link.get_text(" ", strip=True))
            snippet = clean(snippet_node.get_text(" ", strip=True)) if snippet_node else ""
            parsed = urlparse(href)
            if parsed.scheme not in ("http", "https") or not parsed.hostname or not label:
                continue
            host = parsed.hostname.lower().rstrip(".")
            if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
                continue
            try:
                addresses = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
                if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
                    continue
            except Exception:
                continue
            if href in seen:
                continue
            seen.add(href)
            results.append({"title": label[:180], "url": href[:700], "snippet": snippet[:360], "kind": "unverified_web_search_lead"})
            if len(results) >= 4:
                break

        return {
            "query": query[:350], "sources": results,
            "note": "এগুলো বাইরের সার্চের সম্ভাব্য সূত্র; পেজ খুলে তথ্য যাচাই করা হয়নি। এগুলো থেকে পণ্যের ফিচার, দাম, মান, স্টক, ওয়ারেন্টি বা ফলাফলের দাবি করা যাবে না।",
        }
    except Exception as exc:
        return {"query": str(title or "")[:350], "sources": [], "note": "ফ্রি ওয়েব সার্চ পাওয়া যায়নি: " + str(exc)[:120]}

'''


def main():
    if len(sys.argv) != 2:
        print("ব্যবহার: python3 upgrade_free_product_research.py /mnt/data3/Ai-Video")
        return 2
    root = Path(sys.argv[1]).expanduser().resolve()
    app = root / "app.py"
    if not app.is_file():
        print(f"ERROR: app.py পাওয়া যায়নি: {app}")
        return 2
    source = app.read_text(encoding="utf-8")
    if "FREE_PRODUCT_RESEARCH_CONTEXT_V1" in source:
        print("এই আপগ্রেডটি আগে থেকেই আছে; কোনো পরিবর্তন করা হয়নি।")
        return 0

    markers = [
        'def make_script(p, script_provider="auto"):',
        '"source_domain": domain or None,\n    }',
        '"কঠোর নিয়ম: PRODUCT_FACTS-এর বাইরে কোনো তথ্য নয়।',
    ]
    missing = [m for m in markers if m not in source]
    if missing:
        print("ERROR: app.py-এর গঠন প্রত্যাশিত কোডের সঙ্গে মেলেনি। কোনো পরিবর্তন করা হয়নি।")
        print("যে marker পাওয়া যায়নি:", missing)
        return 3

    source = source.replace('def make_script(p, script_provider="auto"):', HELPER + '\ndef make_script(p, script_provider="auto"):', 1)
    source = source.replace(
        '"source_domain": domain or None,\n    }',
        '"source_domain": domain or None,\n'
        '        "external_research_leads": _free_product_research_context_v1(title, desc),\n'
        '    }', 1,
    )
    old_rule = '"কঠোর নিয়ম: PRODUCT_FACTS-এর বাইরে কোনো তথ্য নয়।'
    new_rule = (
        '"কঠোর নিয়ম: পণ্যের নিশ্চিত দাবি শুধু title, price_as_seen_on_page এবং '
        'description_as_seen_on_page থেকে করবে। external_research_leads হলো যাচাই না করা সার্চ সূত্র; '
        'সেগুলো থেকে পণ্যের বৈশিষ্ট্য, দাম, গুণমান, স্টক, ওয়ারেন্টি, ডেলিভারি, স্বাস্থ্য-উপকার বা ফলাফল দাবি করবে না। '
        'সার্চ সূত্র কেবল সম্ভাব্য বাজার-প্রেক্ষাপট বুঝতে ব্যবহার করা যাবে। PRODUCT_FACTS-এর বাইরে কোনো তথ্য নয়।'
    )
    source = source.replace(old_rule, new_rule, 1)
    if '"external_research_leads": _free_product_research_context_v1(title, desc)' not in source:
        print("ERROR: প্রয়োজনীয় পরিবর্তন তৈরি হয়নি; কোনো ফাইল লেখা হয়নি.")
        return 4
    try:
        ast.parse(source, filename=str(app))
    except SyntaxError as exc:
        print(f"ERROR: syntax পরীক্ষা ব্যর্থ: {exc}; মূল app.py অপরিবর্তিত।")
        return 5

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = app.with_name(f"app.py.before-free-research-{stamp}.backup")
    shutil.copy2(app, backup)
    temp = app.with_name("app.py.free-research.tmp")
    try:
        temp.write_text(source, encoding="utf-8")
        ast.parse(temp.read_text(encoding="utf-8"), filename=str(temp))
        temp.replace(app)
    except Exception as exc:
        if temp.exists():
            temp.unlink()
        print(f"ERROR: ফাইল প্রতিস্থাপন ব্যর্থ: {exc}; ব্যাকআপ আছে: {backup}")
        return 6

    print("SUCCESS: Free web-research context যুক্ত হয়েছে।")
    print("Backup:", backup)
    print("এখন চালাও:")
    print(f"  cd {root}")
    print("  .venv/bin/python -m py_compile app.py")
    print("তারপর চলমান সার্ভার বন্ধ করে ./run.sh দিয়ে আবার চালু করো।")
    print("নোট: সার্চ ব্যর্থ/ব্লক হলে ভিডিও তৈরি বন্ধ হবে না; সার্চ ফল যাচাইকৃত পণ্যের তথ্য নয়।")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
