#!/usr/bin/env python3
"""TEMP read-only: test searching chat history for t.me links."""
import asyncio, os, sys, re
from dotenv import load_dotenv
from pymongo import MongoClient
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.messages import SearchRequest
from telethon.tl.types import InputMessagesFilterEmpty, InputMessagesFilterUrl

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
    for q, filt in (("t.me", InputMessagesFilterEmpty()), ("", InputMessagesFilterUrl())):
        try:
            res = await asyncio.wait_for(c(SearchRequest(
                peer=ent, q=q, filter=filt,
                min_date=None, max_date=None, offset_id=0, add_offset=0,
                limit=100, max_id=0, min_id=0, hash=0,
            )), timeout=30)
            print("q", q, "filter", type(filt).__name__, "type", type(res).__name__, "count", getattr(res, "count", None), "msgs", len(getattr(res, "messages", []) or []))
            links = set()
            for m in getattr(res, "messages", []) or []:
                t = getattr(m, "message", None) or ""
                for x in re.findall(r"(?:https?://)?t\.me/(?:joinchat/|\+)?[A-Za-z0-9_\-]+", t):
                    links.add(x)
            print("links", list(links)[:20])
        except Exception as e:
            print("q", q, "ERR", type(e).__name__, str(e)[:160])
    await c.disconnect()

asyncio.run(main())
