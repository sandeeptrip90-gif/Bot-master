#!/usr/bin/env python3
"""TEMP / READ-ONLY: who currently owns/admins MATRIMALL group -1001577448306?"""
import os, sys, asyncio
from dotenv import load_dotenv
from pymongo import MongoClient
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.channels import GetParticipantRequest, GetFullChannelRequest

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
load_dotenv()
CID = -1001577448306
CANDIDATES = ["919305422838", "919320727524", "918827501419", "917500118993"]
db = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)["telegram_bot_db"]

async def main():
    for phone in CANDIDATES:
        d = db["source_accounts"].find_one({"phone": phone}, {"_id": 0, "session_string": 1, "session": 1})
        if not d:
            print(phone, "no session"); continue
        c = TelegramClient(StringSession(d.get("session_string") or d.get("session")), int(os.environ["API_ID"]), os.environ["API_HASH"])
        try:
            await asyncio.wait_for(c.connect(), timeout=25)
            me = await c.get_me()
            ent = await asyncio.wait_for(c.get_entity(CID), timeout=20)
            participants = None
            try:
                full = await asyncio.wait_for(c(GetFullChannelRequest(ent)), timeout=20)
                participants = getattr(full.full_chat, "participants_count", None)
            except Exception:
                pass
            part = None
            try:
                p = await asyncio.wait_for(c(GetParticipantRequest(ent, me)), timeout=20)
                part = type(p.participant).__name__
            except Exception as e:
                part = type(e).__name__ + ": " + str(e)[:80]
            print(phone, "me", me.id, "entity_creator", getattr(ent, "creator", None),
                  "entity_admin", getattr(ent, "admin_rights", None) is not None,
                  "participant", part, "members", participants, "title", getattr(ent, "title", None))
        except Exception as e:
            print(phone, "ERROR", type(e).__name__, str(e)[:120])
        finally:
            await c.disconnect()
asyncio.run(main())
