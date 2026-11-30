#!/usr/bin/env python3
"""অপ্রয়োজনীয় ফাইল পরিষ্কার। মোছে না: একটা _trash_<সময়> ফোল্ডারে সরিয়ে রাখে, তাই ফেরানো যায়।
ডিফল্টে (বিকল্প ছাড়া) শুধু তালিকা দেখায়, কিছুই সরায় না। সত্যি সরাতে শেষে --apply দিন।
কী সরে (শুধু এই পাঁচ ধরন; আর কোনো ফাইল ছোঁয়া হয় না):
  ১) __pycache__ ও .pyc
  ২) বসে-যাওয়া ফিক্স-স্ক্রিপ্ট (fix1, fix3, fix4, fix5, fix6, fix7, fix7a, fix8; যেটা এখনো বসেনি সেটা থাকে)
  ৩) backup_archive: সবচেয়ে নতুন N-টা বাদে বাকিগুলো
  ৪) output: সবচেয়ে নতুন N-টা ভিডিও এবং শেষ D দিনে বদলানো ফাইল বাদে বাকি
  ৫) job_state: D দিনের পুরনো ফাইল
কখনো ছোঁয়া হয় না: app.py, requirements.txt, run.sh, .env, templates, static, assets, .venv, debug_images.py, fix2_clean_zip.py ইত্যাদি।
ব্যবহার: python3 cleanup_files.py /mnt/data3/Ai-Video [--apply] [--keep-videos 5] [--keep-days 2] [--keep-backups 5] [--force]
"""
import argparse, ast, shutil, socket, sys, time
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("root", nargs="?", default=".")
ap.add_argument("--apply", action="store_true")
ap.add_argument("--force", action="store_true")
ap.add_argument("--keep-videos", type=int, default=5)
ap.add_argument("--keep-days", type=float, default=2)
ap.add_argument("--keep-backups", type=int, default=5)
args = ap.parse_args()

root = Path(args.root).resolve()
if not (root / "app.py").is_file():
    sys.exit(f"app.py পাওয়া যায়নি: {root} (ভুল ফোল্ডার?)")
SKIP_DIRS = {".venv", "venv", ".git"}
now = time.time()
age_limit = args.keep_days * 86400

def is_skipped(p):
    rel = p.relative_to(root).parts
    return any(part in SKIP_DIRS or part.startswith("_trash_") for part in rel)

def files_in(sub):
    d = root / sub
    if not d.is_dir():
        return []
    return [p for p in d.rglob("*") if p.is_file() and not is_skipped(p) and p.name != ".gitkeep"]

src = (root / "app.py").read_text(encoding="utf-8")
tree = ast.parse(src)

def no_dups():
    names = [n.name for n in tree.body if isinstance(n, ast.FunctionDef)]
    return all(names.count(x) == 1 for x in set(names) if x != "fetch_product")

def no_dead():
    for fn in tree.body:
        if isinstance(fn, ast.FunctionDef):
            for i, st in enumerate(fn.body):
                if isinstance(st, (ast.Return, ast.Raise)) and i + 1 < len(fn.body):
                    return False
    return True

APPLIED = {
    "fix1_edge_tts.py": lambda: "import edge_tts  # noqa: F401" in src,
    "fix3_remove_duplicates.py": no_dups,
    "fix4_blur_background.py": lambda: "AD_BACKGROUND_BLUR_V1" in src,
    "fix5_url_safety.py": lambda: "URL_SAFETY_V1" in src,
    "fix6_remove_dead_code.py": no_dead,
    "fix7_only_main_product.py": lambda: "ONLY_MAIN_PRODUCT_IMAGES_V1" in src,
    "fix7a_primary_image_guard.py": lambda: "PRIMARY_IMAGE_GUARD_V1" in src,
    "fix8_remove_unused_functions.py": lambda: not any(f"def {n}(" in src for n in
        ("wrap_words", "_ad_gradient", "_ad_product_card", "_render_multi_product_gallery_scene", "_download_ad_product_image")),
}

plan = {}   # বিভাগ -> [Path]
kept_notes = []

# ১) cache
cache = []
for p in root.rglob("__pycache__"):
    if p.is_dir() and not is_skipped(p):
        cache.append(p)
for p in root.rglob("*.pyc"):
    if p.is_file() and not is_skipped(p) and not any(c in p.parents for c in cache):
        cache.append(p)
plan["১) cache (__pycache__, .pyc)"] = cache

# ২) বসে-যাওয়া ফিক্স-স্ক্রিপ্ট
scripts = []
for name, check in APPLIED.items():
    p = root / name
    if p.is_file():
        if check():
            scripts.append(p)
        else:
            kept_notes.append(f"{name}: এখনো বসেনি, তাই রাখা হলো")
plan["২) বসে-যাওয়া ফিক্স-স্ক্রিপ্ট"] = scripts

# ৩) backup_archive
backups = sorted(files_in("backup_archive"), key=lambda p: p.stat().st_mtime, reverse=True)
plan[f"৩) backup_archive (নতুন {args.keep_backups}টি বাদে)"] = backups[args.keep_backups:]

# ৪) output
outs = files_in("output")
vids = sorted([p for p in outs if p.suffix.lower() == ".mp4"], key=lambda p: p.stat().st_mtime, reverse=True)
keep_vids = set(vids[:args.keep_videos])
plan[f"৪) output (নতুন {args.keep_videos}টি ভিডিও ও শেষ {args.keep_days:g} দিনের ফাইল বাদে)"] = [
    p for p in outs if p not in keep_vids and now - p.stat().st_mtime > age_limit]

# ৫) job_state
plan[f"৫) job_state ({args.keep_days:g} দিনের পুরনো)"] = [p for p in files_in("job_state") if now - p.stat().st_mtime > age_limit]

def size_of(p):
    if p.is_dir():
        return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
    return p.stat().st_size

def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024

total_n, total_b = 0, 0
print(f"প্রজেক্ট: {root}\n")
for title, items in plan.items():
    b = sum(size_of(p) for p in items)
    total_n += len(items); total_b += b
    print(f"{title}: {len(items)}টি, {human(b)}")
    for p in sorted(items)[:4]:
        print("     ", p.relative_to(root))
    if len(items) > 4:
        print(f"      ... আরও {len(items) - 4}টি")
for note in kept_notes:
    print("রাখা হলো —", note)
print(f"\nমোট সরবে: {total_n}টি, {human(total_b)}")
if vids:
    print("রাখা হবে (নতুন ভিডিও):", ", ".join(p.name for p in vids[:args.keep_videos]))

if total_n == 0:
    print("কিছু সরানোর নেই।")
    sys.exit(0)
if not args.apply:
    print("\nএটা শুধু তালিকা ছিল, কিছু সরানো হয়নি। সত্যি সরাতে একই কমান্ডের শেষে --apply দিন।")
    sys.exit(0)

if not args.force:
    s = socket.socket()
    s.settimeout(0.5)
    try:
        s.connect(("127.0.0.1", 8787))
        sys.exit("সার্ভার (পোর্ট ৮৭৮৭) চালু আছে। আগে সার্ভার বন্ধ করুন (Ctrl+C), তারপর আবার চালান। (জোর করতে: --force)")
    except OSError:
        pass
    finally:
        s.close()

trash = root / f"_trash_{time.strftime('%Y%m%d-%H%M%S')}"
moved = 0
for title, items in plan.items():
    for p in items:
        if not p.exists():
            continue
        dest = trash / p.relative_to(root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(p), str(dest))
        moved += 1
print(f"\nসম্পন্ন: {moved}টি সরানো হয়েছে → {trash}")
print("সার্ভার চালিয়ে সব ঠিক চলছে দেখে নিন। তারপর স্থায়ীভাবে মুছতে:  rm -rf " + str(root / "_trash_*"))
print("কিছু ফেরাতে: ওই ফোল্ডার থেকে ফাইল আগের জায়গায় (একই সাব-ফোল্ডারে) mv করে দিন।")
