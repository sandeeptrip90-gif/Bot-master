#!/usr/bin/env python3
"""TEMP / READ-ONLY: accurate participant counts via full-channel/full-chat."""
import os, sys, asyncio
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
CASES = [
    (-1001577448306, "919305422838", "MATRIMALL 715"),
    (-1001194910858, "918329490849", "Alc coin 120"),
    (-1003336198453, "917500118993", "CRYPTO 427"),
    (-1002254648501, "919198168397", "btccoreteam 106"),
    (-1002083172621, "918294648706", "CHELSEA 61"),
    (-1002287212145, "919897517528", "Colling private 5"),
]

async def main():
    for cid, ph, label in CASES:
        d = db["source_accounts"].find_one({"phone": ph}, {"_id": 0, "session_string": 1, "session": 1})
        c = TelegramClient(StringSession(d.get("session_string") or d.get("session")), int(os.environ["API_ID"]), os.environ["API_HASH"])
        try:
            await asyncio.wait_for(c.connect(), timeout=25)
            ent = await asyncio.wait_for(c.get_entity(cid), timeout=20)
            line = [label, ph, str(cid), type(ent).__name__, "entity_count=" + str(getattr(ent, "participants_count", None))]
            try:
                if type(ent).__name__ == "Channel":
                    full = await asyncio.wait_for(c(GetFullChannelRequest(ent)), timeout=20)
                    line.append("full_count=" + str(getattr(full.full_chat, "participants_count", None)))
                else:
                    full = await asyncio.wait_for(c(GetFullChatRequest(ent.id)), timeout=20)
                    line.append("full_participants=" + str(len(getattr(full.full_chat.participants, "participants", []) or [])))
            except Exception as e:
                line.append("full_err=" + type(e).__name__ + ":" + str(e)[:60])
            print(" | ".join(line))
        except Exception as e:
            print(label, "ERROR", type(e).__name__, str(e)[:100])
        finally:
            await c.disconnect()
asyncio.run(main())
