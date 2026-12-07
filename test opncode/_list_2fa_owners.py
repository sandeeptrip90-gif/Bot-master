#!/usr/bin/env python3
"""TEMP / READ-ONLY: list phones that have any 2FA password stored (values masked)."""
import os, sys, re
from dotenv import load_dotenv
from pymongo import MongoClient

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
load_dotenv()
db = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)["telegram_bot_db"]

OWNERS = {"918830353523","917500118993","918052693523","918329399978","918329490849",
          "917906325431","916268415591","917751081299","917028753987","918294648706",
          "918827501419","919198168397","919305422838","919565150782","919587276977",
          "919720900480","919735397175","919777903643","919838586586","919897517528"}

for col_name in ("source_accounts", "session_backups"):
    print(f"=== {col_name} ===")
    for d in db[col_name].find({}, {"_id": 0, "phone": 1, "2fa_password": 1, "password_2fa": 1, "status": 1}):
        v = d.get("2fa_password") or d.get("password_2fa")
        if not v:
            continue
        s = str(v)
        shape = "hex" if re.fullmatch(r"[0-9a-fA-F]+", s) else ("alnum" if s.isalnum() else "mixed")
        print(f"  phone={d.get('phone')} status={d.get('status')} len={len(s)} shape={shape} OWNER={'YES' if str(d.get('phone')) in OWNERS else ''}")
