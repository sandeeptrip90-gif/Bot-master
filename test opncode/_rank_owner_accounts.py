#!/usr/bin/env python3
"""TEMP: rank owner accounts by largest owned group member count."""
import json, sys, collections
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
d = json.load(open("transfer_progress.json", encoding="utf-8"))
by = collections.defaultdict(lambda: {"name": "", "groups": [], "max": 0, "total": 0})
# participants are in audit_accounts, not in progress; fetch from Mongo
import os
from dotenv import load_dotenv
from pymongo import MongoClient
load_dotenv()
db = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)["telegram_bot_db"]
parts = {}
for o in db["audit_accounts"].find({"owned_groups": {"$gt": 0}}, {"_id": 0, "phone": 1, "owned_group_links": 1}):
    for l in o.get("owned_group_links") or []:
        if l.get("chat_id"):
            parts[str(l["chat_id"])] = int(l.get("participants") or 0)

for g in d["groups"]:
    ph = g["owner_phone"]
    row = by[ph]
    row["name"] = g.get("owner_name") or ""
    n = parts.get(str(g["chat_id"]), 0)
    row["groups"].append((g["title"], n))
    row["max"] = max(row["max"], n)
    row["total"] += n

print("ACCOUNTS WITH LARGE MEMBER BASE (largest group >= 100 members)")
print("phone | name | largest group members | total members | groups")
for ph, row in sorted(by.items(), key=lambda x: -x[1]["max"]):
    if row["max"] >= 100:
        print(f"{ph} | {row['name']} | {row['max']} | {row['total']} | {len(row['groups'])}")
        for title, n in sorted(row["groups"], key=lambda x: -x[1])[:3]:
            print(f"    - {title[:60]} ({n})")
print("\nALL OWNERS BY LARGEST GROUP:")
for ph, row in sorted(by.items(), key=lambda x: -x[1]["max"]):
    print(f"{ph} | {row['name']} | max={row['max']} | total={row['total']} | groups={len(row['groups'])}")
