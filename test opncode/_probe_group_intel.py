#!/usr/bin/env python3
"""TEMP read-only probe: validate rich group collection for one group."""
import asyncio, os, sys, json
from datetime import datetime, timezone, timedelta
from pathlib import Path
from dotenv import load_dotenv
from pymongo import MongoClient
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.channels import GetFullChannelRequest, GetParticipantsRequest
from telethon.tl.functions.messages import GetFullChatRequest, SearchRequest
from telethon.tl.types import Chat, ChannelParticipantsAdmins, ChannelParticipantsRecent, InputMessagesFilterUrl

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
load_dotenv()
BASE = Path(__file__).resolve().parent
PHONE = "916391943968"
CID = -1001882254820

async def main():
    db = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)["telegram_bot_db"]
    doc = db["source_accounts"].find_one({"phone": PHONE})
    sess = doc.get("session_string") or doc.get("session")
    c = TelegramClient(StringSession(sess), int(os.environ["API_ID"]), os.environ["API_HASH"])
    await asyncio.wait_for(c.connect(), timeout=30)
    me = await c.get_me()
    print("me", me.id, me.first_name)
    ent = await asyncio.wait_for(c.get_entity(CID), timeout=30)
    print("entity", type(ent).__name__, "title", getattr(ent, "title", None), "megagroup", getattr(ent, "megagroup", None), "broadcast", getattr(ent, "broadcast", None), "creator", getattr(ent, "creator", None), "admin", getattr(ent, "admin_rights", None) is not None, "participants", getattr(ent, "participants_count", None), "username", getattr(ent, "username", None))
    full = await asyncio.wait_for(c(GetFullChannelRequest(ent)), timeout=30)
    fc = full.full_chat
    print("full", "about", getattr(fc, "about", None), "participants", getattr(fc, "participants_count", None), "admins", getattr(fc, "admins_count", None), "online", getattr(fc, "online_count", None), "pinned", getattr(fc, "pinned_msg_id", None), "invite", getattr(getattr(fc, "exported_invite", None), "link", None))
    try:
        admins = await asyncio.wait_for(c(GetParticipantsRequest(ent, ChannelParticipantsAdmins(), 0, 50, hash=0)), timeout=30)
        print("admins", len(admins.participants), [type(p).__name__ for p in admins.participants[:5]])
    except Exception as e:
        print("admins err", type(e).__name__, str(e)[:100])
    try:
        parts = await asyncio.wait_for(c(GetParticipantsRequest(ent, ChannelParticipantsRecent(), 0, 100, hash=0)), timeout=30)
        print("participants sample", len(parts.participants), "total", getattr(parts, "count", None))
    except Exception as e:
        print("parts err", type(e).__name__, str(e)[:100])
    now = datetime.now(timezone.utc)
    msgs = []
    async for m in c.iter_messages(ent, limit=100):
        msgs.append(m)
    print("messages", len(msgs), "last", msgs[0].date if msgs else None)
    links = set()
    for m in msgs:
        t = getattr(m, "message", None) or ""
        import re
        for x in re.findall(r"(?:https?://)?t\.me/(?:joinchat/|\+)?[A-Za-z0-9_\-]+", t):
            links.add(x)
    print("links in messages", list(links)[:10])
    if getattr(fc, "pinned_msg_id", None):
        try:
            pm = await c.get_messages(ent, ids=fc.pinned_msg_id)
            print("pinned", (getattr(pm, "message", "") or "")[:300])
        except Exception as e:
            print("pinned err", type(e).__name__, str(e)[:100])
    photo = BASE / "group_intel" / "photos"
    photo.mkdir(parents=True, exist_ok=True)
    try:
        p = await c.download_profile_photo(ent, file=str(photo / f"{CID}.jpg"))
        print("photo", p)
    except Exception as e:
        print("photo err", type(e).__name__, str(e)[:100])
    await c.disconnect()

asyncio.run(main())
