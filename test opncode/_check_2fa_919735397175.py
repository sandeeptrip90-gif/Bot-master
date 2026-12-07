#!/usr/bin/env python3
"""TEMP / READ-ONLY: inspect 2FA storage for +919735397175. Never prints secret values."""
import os, sys, re
from dotenv import load_dotenv
from pymongo import MongoClient
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
load_dotenv()
PHONE = "919735397175"
db = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)["telegram_bot_db"]
for col_name in ("source_accounts", "session_backups", "audit_accounts", "audit_sessions", "suite_settings", "otps"):
    col = db[col_name]
    docs = list(col.find({"phone": {"$in": [PHONE, "+" + PHONE]}}, {"_id": 0}).limit(5))
    print(f"=== {col_name}: {len(docs)} docs ===")
    for d in docs:
        secret_like = {}
        for k, v in d.items():
            if re.search(r"2fa|pass|secret|code", k, re.I):
                secret_like[k] = (None if v in (None, "", False) else ("<non-empty len %d>" % len(str(v))))
        print("keys:", sorted(d.keys()))
        print("secret-like:", secret_like)
