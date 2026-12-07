#!/usr/bin/env python3
"""TEMP / READ-ONLY: inspect account.Password shape for a 2FA account."""
import os, sys, asyncio
from dotenv import load_dotenv
from pymongo import MongoClient
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.account import GetPasswordRequest

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
load_dotenv()
db = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)["telegram_bot_db"]

async def check(phone):
    d = db["source_accounts"].find_one({"phone": phone}, {"_id": 0, "session_string": 1, "session": 1})
    c = TelegramClient(StringSession(d.get("session_string") or d.get("session")), int(os.environ["API_ID"]), os.environ["API_HASH"])
    try:
        await asyncio.wait_for(c.connect(), timeout=25)
        pw = await c(GetPasswordRequest())
        print(phone, "has_password=", getattr(pw, "has_password", None),
              "current_algo=", type(getattr(pw, "current_algo", None)).__name__,
              "new_algo=", type(getattr(pw, "new_algo", None)).__name__,
              "srp_id=", getattr(pw, "srp_id", None),
              "srp_B_len=", len(getattr(pw, "current_algo", None).B or b"") if getattr(pw, "current_algo", None) and hasattr(pw.current_algo, "B") else "-")
    except Exception as e:
        print(phone, "ERROR", type(e).__name__, str(e)[:120])
    finally:
        await c.disconnect()

asyncio.run(check("918830353523"))
