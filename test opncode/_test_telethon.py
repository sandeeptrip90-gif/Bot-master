#!/usr/bin/env python3
"""TEMP / READ-ONLY: verify Telethon sessions can connect and check 2FA state live."""
import os, sys, asyncio
from dotenv import load_dotenv
from pymongo import MongoClient
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.account import GetPasswordRequest

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
load_dotenv()
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]

db = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)["telegram_bot_db"]
src = db["source_accounts"]

def get_doc(phone):
    return src.find_one({"phone": {"$in": [phone, "+" + phone]}}, {"_id": 0, "phone": 1, "session_string": 1, "session": 1, "status": 1})

async def check(phone):
    d = get_doc(phone)
    if not d:
        print(f"{phone}: no DB record")
        return
    sess = d.get("session_string") or d.get("session")
    print(f"{phone}: db_status={d.get('status')} session_len={len(sess or '')}")
    client = TelegramClient(StringSession(sess), API_ID, API_HASH)
    try:
        await asyncio.wait_for(client.connect(), timeout=25)
        me = await client.get_me()
        pw = await client(GetPasswordRequest())
        print(f"{phone}: OK me_id={me.id} name={me.first_name!r} has_password={getattr(pw, 'has_password', None)}")
    except Exception as e:
        print(f"{phone}: FAIL {type(e).__name__}: {str(e)[:200]}")
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass

async def main():
    for phone in ["919320727524", "918830353523"]:
        await check(phone)

asyncio.run(main())
