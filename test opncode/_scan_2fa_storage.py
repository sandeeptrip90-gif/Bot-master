#!/usr/bin/env python3
"""TEMP / READ-ONLY: scan all Mongo collections + local files for any 2FA password storage."""
import os, sys, json, glob
from dotenv import load_dotenv
from pymongo import MongoClient

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
load_dotenv()
client = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)
db = client["telegram_bot_db"]

OWNERS = {"918830353523","917500118993","918052693523","918329399978","918329490849",
          "917906325431","916268415591","917751081299","917028753987","918294648706",
          "918827501419","919198168397","919305422838","919565150782","919587276977",
          "919720900480","919735397175","919777903643","919838586586","919897517528"}

print("=== Local files matching 2fa/password/session ===")
for pat in ("*2fa*", "*password*", "*session*"):
    for f in glob.glob(pat):
        print(" ", f, os.path.getsize(f) if os.path.isfile(f) else "<dir>")

for col_name in db.list_collection_names():
    col = db[col_name]
    # Find docs where any field name mentions 2fa/pass and has a non-empty value
    pipeline = [
        {"$project": {"_id": 0, "phone": 1, "account_id": 1, "status": 1,
                      "hits": {"$objectToArray": "$$ROOT"}}},
        {"$unwind": "$hits"},
        {"$match": {"$expr": {"$regexMatch": {"input": "$hits.k", "regex": "2fa|pass", "options": "i"}}}},
    ]
    hits = {}
    try:
        for d in col.aggregate(pipeline, allowDiskUse=True):
            k, v = d.get("hits", {}).get("k"), d.get("hits", {}).get("v")
            if v in (None, "", False, 0, [], {}):
                continue
            kind = type(v).__name__
            length = len(str(v)) if not isinstance(v, (dict, list)) else len(v)
            phone = str(d.get("phone") or d.get("account_id") or "")
            hits.setdefault(k, {"count": 0, "example_phone": phone, "kind": kind, "len": length})
            hits[k]["count"] += 1
    except Exception as e:
        print(f"  {col_name}: aggregate error {type(e).__name__}: {str(e)[:100]}")
        continue
    if hits:
        print(f"\n=== {col_name} ===")
        for k, v in hits.items():
            owner_hit = "OWNER" if any(o in v.get("example_phone","") for o in OWNERS) else ""
            print(f"  {k}: count={v['count']} sample_phone={v['example_phone']} type={v['kind']} len={v['len']} {owner_hit}")

client.close()
