#!/usr/bin/env python3
"""TEMP / READ-ONLY: verify the one stored 2FA value actually unlocks its account."""
import os, sys, asyncio
from dotenv import load_dotenv
from pymongo import MongoClient
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.account import GetPasswordRequest
from telethon.tl.functions.auth import CheckPasswordRequest
from telethon.password import compute_check

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
load_dotenv()
db = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)["telegram_bot_db"]
d = db["source_accounts"].find_one({"phone": "919565150782"}, {"_id": 0})
print("fields with 'pass':", [k for k in (d or {}) if "pass" in k.lower()])
if not d:
    sys.exit(0)
pwd = d.get("2fa_password") or d.get("password_2fa")
print("value type:", type(pwd).__name__, "length:", len(str(pwd)) if pwd else 0)
sess = d.get("session_string") or d.get("session")

async def main():
    c = TelegramClient(StringSession(sess), int(os.environ["API_ID"]), os.environ["API_HASH"])
    try:
        await asyncio.wait_for(c.connect(), timeout=25)
        info = await c(GetPasswordRequest())
        print("account has_password:", getattr(info, "has_password", None))
        try:
            srp = compute_check(info, str(pwd))
            await c(CheckPasswordRequest(srp))
            print("STORED 2FA PASSWORD: VALID")
        except Exception as e:
            print("STORED 2FA PASSWORD: INVALID ->", type(e).__name__, str(e)[:120])
    finally:
        await c.disconnect()

asyncio.run(main())
