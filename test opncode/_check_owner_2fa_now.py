#!/usr/bin/env python3
"""TEMP / READ-ONLY: live 2FA status of all owner accounts right now."""
import os, sys, asyncio, json
from dotenv import load_dotenv
from pymongo import MongoClient
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.account import GetPasswordRequest

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
load_dotenv()
db = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)["telegram_bot_db"]
OWNERS = {"918830353523","917500118993","918052693523","918329399978","918329490849",
          "917906325431","916268415591","917751081299","917028753987","918294648706",
          "918827501419","919198168397","919305422838","919565150782","919587276977",
          "919720900480","919735397175","919777903643","919838586586","919897517528"}

async def main():
    for ph in sorted(OWNERS):
        d = db["source_accounts"].find_one({"phone": ph}, {"_id": 0, "session_string": 1, "session": 1})
        if not d:
            print(ph, "no doc"); continue
        c = TelegramClient(StringSession(d.get("session_string") or d.get("session")), int(os.environ["API_ID"]), os.environ["API_HASH"])
        try:
            await asyncio.wait_for(c.connect(), timeout=20)
            pw = await c(GetPasswordRequest())
            print(ph, "has_password=", getattr(pw, "has_password", None),
                  "algo=", type(getattr(pw, "current_algo", None)).__name__)
        except Exception as e:
            print(ph, "ERR", type(e).__name__, str(e)[:80])
        finally:
            await c.disconnect()
        await asyncio.sleep(0.3)
asyncio.run(main())
