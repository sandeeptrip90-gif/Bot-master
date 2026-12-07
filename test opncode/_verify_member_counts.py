#!/usr/bin/env python3
"""TEMP / READ-ONLY: live re-verification of owned group member counts."""
import os, sys, asyncio, json
from dotenv import load_dotenv
from pymongo import MongoClient
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.functions.messages import GetFullChatRequest

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
load_dotenv()
db = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)["telegram_bot_db"]

def norm(p):
    p = str(p or "").strip().lstrip("+")
    return ("91" + p[1:]) if p.startswith("0") and len(p) == 11 else (p if len(p) == 10 else p)

sessions = {norm(d.get("phone")): d for d in db["source_accounts"].find(
    {}, {"_id": 0, "phone": 1, "session_string": 1, "session": 1})}

groups, seen = [], set()
for o in db["audit_accounts"].find({"owned_groups": {"$gt": 0}}, {"_id": 0, "phone": 1, "first_name": 1, "owned_group_links": 1}):
    ph = norm(o.get("phone"))
    for l in o.get("owned_group_links") or []:
        cid = l.get("chat_id")
        if cid and str(cid) not in seen:
            seen.add(str(cid))
            groups.append({"chat_id": cid, "title": l.get("title"), "stored": int(l.get("participants") or 0),
                           "owner": ph, "name": o.get("first_name")})

async def connect(c):
    last = None
    for i in range(4):
        try:
            await asyncio.wait_for(c.connect(), timeout=25)
            return
        except Exception as e:
            last = e
            await asyncio.sleep(2 * (i + 1))
    raise last

async def count_for(client, cid):
    ent = await asyncio.wait_for(client.get_entity(cid), timeout=20)
    n = int(getattr(ent, "participants_count", 0) or 0)
    if type(ent).__name__ == "Channel":
        try:
            full = await asyncio.wait_for(client(GetFullChannelRequest(ent)), timeout=20)
            n = int(getattr(full.full_chat, "participants_count", 0) or 0)
        except Exception:
            pass
    elif not n:
        try:
            full = await asyncio.wait_for(client(GetFullChatRequest(ent.id)), timeout=20)
            n = len(getattr(full.full_chat.participants, "participants", []) or [])
        except Exception:
            pass
    return n, type(ent).__name__

async def main():
    results = []
    for i, g in enumerate(groups, 1):
        doc = sessions.get(g["owner"])
        if not doc:
            results.append({**g, "live": None, "kind": "no session"}); continue
        c = TelegramClient(StringSession(doc.get("session_string") or doc.get("session")), int(os.environ["API_ID"]), os.environ["API_HASH"])
        try:
            await connect(c)
            n, kind = await count_for(c, g["chat_id"])
            results.append({**g, "live": n, "kind": kind})
        except Exception as e:
            results.append({**g, "live": None, "kind": f"{type(e).__name__}: {str(e)[:60]}"})
        finally:
            try: await c.disconnect()
            except Exception: pass
        await asyncio.sleep(0.4)

    ok = [r for r in results if r["live"] is not None]
    big = [r for r in ok if r["live"] >= 2000]
    print(f"Checked {len(groups)} groups; live counts obtained for {len(ok)}")
    print(f"\nGROUPS WITH 2000+ MEMBERS: {len(big)}")
    for r in sorted(big, key=lambda x: -x["live"]):
        print(f"  {r['live']:6d} | owner {r['owner']} ({r['name']}) | chat {r['chat_id']} | {r['title']}")
    print("\nTOP 20 BY LIVE COUNT:")
    for r in sorted(ok, key=lambda x: -x["live"])[:20]:
        print(f"  {r['live']:6d} (stored {r['stored']:5d}) | {r['owner']} | {r['title'][:55]}")
    print("\nFAILED TO CHECK:", len(results) - len(ok))
    for r in results:
        if r["live"] is None:
            print(f"  {r['chat_id']} | {r['owner']} | {r['kind']}")

asyncio.run(main())
