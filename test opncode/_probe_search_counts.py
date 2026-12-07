#!/usr/bin/env python3
"""TEMP read-only: test exact message counts by date with messages.Search."""
import asyncio, os, sys
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv
from pymongo import MongoClient
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.messages import SearchRequest
from telethon.tl.types import InputMessagesFilterEmpty

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
load_dotenv()
PHONE = "916391943968"
CID = -1001882254820

async def main():
    db = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)["telegram_bot_db"]
    doc = db["source_accounts"].find_one({"phone": PHONE})
    c = TelegramClient(StringSession(doc.get("session_string") or doc.get("session")), int(os.environ["API_ID"]), os.environ["API_HASH"])
    await asyncio.wait_for(c.connect(), timeout=30)
    ent = await c.get_entity(CID)
    now = datetime.now(timezone.utc)
    for label, days in (("24h", 1), ("7d", 7), ("30d", 30)):
        try:
            res = await asyncio.wait_for(c(SearchRequest(
                peer=ent, q="", filter=InputMessagesFilterEmpty(),
                min_date=now - timedelta(days=days), max_date=now,
                offset_id=0, add_offset=0, limit=1, max_id=0, min_id=0, hash=0,
            )), timeout=30)
            print(label, type(res).__name__, "count", getattr(res, "count", None), "msgs", len(getattr(res, "messages", []) or []))
        except Exception as e:
            print(label, "ERR", type(e).__name__, str(e)[:160])
    await c.disconnect()

asyncio.run(main())
