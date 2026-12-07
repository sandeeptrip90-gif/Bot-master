#!/usr/bin/env python3
"""TEMP: restore 2FA password 2580 on the one owner account that lost it."""
import os, sys, asyncio
from dotenv import load_dotenv
from pymongo import MongoClient
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.account import GetPasswordRequest

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
load_dotenv()
PWD = "2580"
db = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)["telegram_bot_db"]
d = db["source_accounts"].find_one({"phone": "918830353523"}, {"_id": 0, "session_string": 1, "session": 1})

async def main():
    c = TelegramClient(StringSession(d.get("session_string") or d.get("session")), int(os.environ["API_ID"]), os.environ["API_HASH"])
    try:
        await asyncio.wait_for(c.connect(), timeout=25)
        pw = await c(GetPasswordRequest())
        if not getattr(pw, "has_password", False):
            await c.edit_2fa(new_password=PWD, hint="owner")
        check = await c(GetPasswordRequest())
        print("has_password after:", getattr(check, "has_password", None))
    finally:
        await c.disconnect()

asyncio.run(main())
