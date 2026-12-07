#!/usr/bin/env python3
"""TEMP / READ-ONLY: hunt every DB field/file for a 2FA secret for two phones."""
import os, sys, json, re, glob
from dotenv import load_dotenv
from pymongo import MongoClient

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
load_dotenv()
PHONES = ["919198168397", "919735397175", "9119198168397", "911919735397175"]
db = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)["telegram_bot_db"]

print("=== collections scan ===")
for col_name in db.list_collection_names():
    col = db[col_name]
    for ph in PHONES:
        for field in ("phone", "account_id", "user_id", "phone_number"):
            docs = list(col.find({field: {"$in": [ph, "+" + ph]}}, {"_id": 0}).limit(3))
            if docs:
                print(f"{col_name} field={field} phone={ph} docs={len(docs)}")
                for d in docs:
                    keys = sorted(d.keys())
                    secret_keys = [k for k in keys if re.search(r"pass|2fa|secret|code|otp", k, re.I)]
                    print("  keys:", keys)
                    print("  secret-like values:", {k: ("<len %d>" % len(str(d[k]))) if d[k] else d[k] for k in secret_keys})

print("=== local files scan for phone numbers ===")
for path in glob.glob("**/*", recursive=True):
    if not os.path.isfile(path) or path.startswith((".git", "__pycache__")):
        continue
    if path.endswith((".pyc", ".mp3", ".exe", ".jpg", ".png")):
        continue
    try:
        text = open(path, encoding="utf-8", errors="ignore").read()
    except Exception:
        continue
    for ph in PHONES[:2]:
        if ph in text:
            idx = text.find(ph)
            snippet = text[max(0, idx - 200): idx + 300].replace("\n", " ")
            print(f"{path} [{ph}]: ...{snippet}...")
