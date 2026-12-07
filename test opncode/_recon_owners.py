#!/usr/bin/env python3
"""TEMP / READ-ONLY recon: live 2FA state, target contact status, and current ownership
for all unique owner accounts from audit_accounts. No state changes."""
import os, sys, asyncio, json
from dotenv import load_dotenv
from pymongo import MongoClient
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.account import GetPasswordRequest
from telethon.tl.functions.contacts import GetContactsRequest

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
load_dotenv()
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
TARGET = "919320727524"
TARGET_UID = None

db = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)["telegram_bot_db"]
src, aud = db["source_accounts"], db["audit_accounts"]

def norm(p):
    p = str(p or "").strip().lstrip("+")
    return ("91" + p[1:]) if p.startswith("0") and len(p) == 11 else (p if len(p) != 10 else "91" + p)

owners = {}
for o in aud.find({"owned_groups": {"$gt": 0}}, {"_id": 0, "phone": 1, "first_name": 1, "owned_group_links": 1}):
    owners.setdefault(norm(o.get("phone")), o)

src_by_phone = {norm(d.get("phone")): d for d in src.find({}, {"_id": 0, "phone": 1, "session_string": 1, "session": 1, "status": 1})}
target_doc = src_by_phone.get(TARGET, {})

async def check(phone, doc):
    d = src_by_phone.get(phone, {})
    sess = d.get("session_string") or d.get("session")
    out = {"phone": phone, "name": doc.get("first_name"), "db_status": d.get("status"), "groups": len(doc.get("owned_group_links") or [])}
    if not sess:
        out["error"] = "no session"
        return out
    client = TelegramClient(StringSession(sess), API_ID, API_HASH)
    try:
        await asyncio.wait_for(client.connect(), timeout=25)
        me = await client.get_me()
        out["me_id"] = me.id
        pw = await client(GetPasswordRequest())
        out["has_password"] = bool(getattr(pw, "has_password", None))
        contacts = await client(GetContactsRequest(hash=0))
        users = {u.id: u for u in getattr(contacts, "users", [])}
        t = next((u for u in users.values() if getattr(u, "phone", "") in (TARGET, "+" + TARGET)), None)
        out["target_is_contact"] = bool(t)
        out["target_mutual"] = bool(t and getattr(t, "mutual_contact", False))
        still_owner = 0
        for link in (doc.get("owned_group_links") or [])[:5]:  # sample first 5 for speed
            cid = link.get("chat_id")
            if not cid:
                continue
            try:
                ent = await asyncio.wait_for(client.get_entity(cid), timeout=12)
                if getattr(ent, "creator", False):
                    still_owner += 1
            except Exception as e:
                pass
            await asyncio.sleep(0.3)
        out["sampled_still_owner"] = still_owner
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {str(e)[:120]}"
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
    return out

async def main():
    print(f"TARGET doc status: {target_doc.get('status')}, session_len={len(target_doc.get('session_string') or '')}")
    for phone, doc in owners.items():
        r = await check(phone, doc)
        print(json.dumps(r, ensure_ascii=True))
        await asyncio.sleep(1.0)

asyncio.run(main())
