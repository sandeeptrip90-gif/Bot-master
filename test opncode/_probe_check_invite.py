#!/usr/bin/env python3
"""TEMP read-only: validate an invite link without joining."""
import asyncio, os, sys
from dotenv import load_dotenv
from pymongo import MongoClient
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.messages import CheckChatInviteRequest

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
load_dotenv()
PHONE = "916391943968"
LINK = "https://t.me/+Qv2p0w48dy81NDFl"

async def main():
    db = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)["telegram_bot_db"]
    doc = db["source_accounts"].find_one({"phone": PHONE})
    c = TelegramClient(StringSession(doc.get("session_string") or doc.get("session")), int(os.environ["API_ID"]), os.environ["API_HASH"])
    await asyncio.wait_for(c.connect(), timeout=30)
    try:
        res = await asyncio.wait_for(c(CheckChatInviteRequest(LINK)), timeout=30)
        print(type(res).__name__)
        for attr in ("title", "participants_count", "about", "photo", "chat", "channel"):
            print(attr, getattr(res, attr, None))
    except Exception as e:
        print("ERR", type(e).__name__, str(e)[:300])
    await c.disconnect()

asyncio.run(main())
