#!/usr/bin/env python3
"""TEMP / READ-ONLY: check whether one group actually changed creator."""
import os, sys, asyncio
from dotenv import load_dotenv
from pymongo import MongoClient
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.channels import GetParticipantRequest

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
load_dotenv()
db = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)["telegram_bot_db"]
CID = -4528681640

def doc(phone):
    return db["source_accounts"].find_one({"phone": phone}, {"_id": 0, "session_string": 1, "session": 1})

async def main():
    for phone in ["917028753987", "919320727524"]:
        d = doc(phone)
        c = TelegramClient(StringSession(d.get("session_string") or d.get("session")), int(os.environ["API_ID"]), os.environ["API_HASH"])
        try:
            await asyncio.wait_for(c.connect(), timeout=25)
            ent = await c.get_entity(CID)
            print(phone, "entity", type(ent).__name__, "creator=", getattr(ent, "creator", None), "title=", getattr(ent, "title", None))
            for uid in [5145967828, 7284798491]:  # sample known ids; target id below
                pass
            try:
                me = await c.get_me()
                p = await c(GetParticipantRequest(ent, me))
                print(phone, "me participant:", type(p.participant).__name__)
            except Exception as e:
                print(phone, "participant check failed:", type(e).__name__, str(e)[:100])
        except Exception as e:
            print(phone, "ERROR", type(e).__name__, str(e)[:120])
        finally:
            await c.disconnect()
asyncio.run(main())
