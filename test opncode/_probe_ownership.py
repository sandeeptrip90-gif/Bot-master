#!/usr/bin/env python3
"""TEMP / READ-ONLY probe: inspect Mongo for owner accounts, 2FA fields, target account."""
import os, json, sys
from collections import defaultdict
from dotenv import load_dotenv
from pymongo import MongoClient

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

load_dotenv()
uri = os.environ.get("MONGODB_URI", "")
client = MongoClient(uri, serverSelectionTimeoutMS=15000)
try:
    client.admin.command("ping")
except Exception as e:
    print("MONGO PING FAIL:", type(e).__name__, str(e)[:200])
    sys.exit(1)

db = client["telegram_bot_db"]
src = db["source_accounts"]
aud = db["audit_accounts"]

owners = list(aud.find({"owned_groups": {"$gt": 0}}, {
    "_id": 0, "phone": 1, "first_name": 1, "owned_groups": 1,
    "owned_group_links": 1, "has_2fa": 1, "account_id": 1,
}))
print(f"OWNER ACCOUNTS: {len(owners)}")

# Phone normalization: DB phone may be with or without country code 91
def norm(p):
    p = str(p or "").strip().lstrip("+")
    if p.startswith("0") and len(p) == 11:
        p = "91" + p[1:]
    if len(p) == 10:
        p = "91" + p
    return p

src_by_phone = {}
for d in src.find({}, {"_id": 0, "phone": 1, "status": 1, "session_string": 1, "2fa_password": 1, "password_2fa": 1, "has_2fa": 1}):
    src_by_phone[norm(d.get("phone"))] = d

# Dedupe groups by chat_id (fallback to link)
groups = {}
dupe_accounts = defaultdict(list)
for o in owners:
    phone = norm(o.get("phone"))
    s = src_by_phone.get(phone, {})
    p2 = s.get("2fa_password") or s.get("password_2fa")
    print(json.dumps({
        "phone": o.get("phone"),
        "name": o.get("first_name"),
        "owned_groups": o.get("owned_groups"),
        "links": len(o.get("owned_group_links") or []),
        "audit_has_2fa": o.get("has_2fa"),
        "src_status": s.get("status"),
        "src_session_len": len(s.get("session_string") or ""),
        "src_2fa_present": bool(p2),
        "src_2fa_len": len(str(p2)) if p2 else 0,
    }, ensure_ascii=True))
    for link in o.get("owned_group_links") or []:
        key = str(link.get("chat_id") or link.get("link") or "")
        if not key:
            continue
        if key in groups:
            dupe_accounts[key].append(phone)
        else:
            groups[key] = {
                "chat_id": link.get("chat_id"),
                "title": link.get("title"),
                "link": link.get("link"),
                "username": link.get("username"),
                "from_phone": phone,
                "participants": link.get("participants"),
            }

print(f"\nUNIQUE GROUPS (dedupe by chat_id): {len(groups)}")
print("DUPLICATED GROUPS:", {k: v for k, v in dupe_accounts.items() if v})
for i, g in enumerate(groups.values(), 1):
    print(json.dumps({"i": i, **g}, ensure_ascii=True))

# Target account verification
target = "919320727524"
t = src_by_phone.get(target)
print("\nTARGET ACCOUNT:", target)
if not t:
    print("  NOT FOUND")
else:
    print(json.dumps({
        "status": t.get("status"),
        "session_len": len(t.get("session_string") or ""),
        "has_2fa": t.get("has_2fa"),
        "2fa_present": bool(t.get("2fa_password") or t.get("password_2fa")),
    }))
taud = aud.find_one({"phone": {"$in": [target, "9320727524", "+919320727524"]}}, {"_id": 0, "phone": 1, "first_name": 1, "username": 1, "groups_total": 1, "owned_groups": 1})
print("TARGET in audit_accounts:", json.dumps(taud, ensure_ascii=True) if taud else "NOT FOUND")

client.close()
