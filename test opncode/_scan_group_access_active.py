#!/usr/bin/env python3
"""TEMP / READ-ONLY: scan all 153 active accounts for owner/admin group access.

Reuses audit.p2_collect.collect_managed_chat_links with no invite exports.
Produces scan_group_access.json + scan_group_access_dashboard.html.
"""
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from pymongo import MongoClient
from telethon import TelegramClient
from telethon.sessions import StringSession

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

load_dotenv()
BASE = Path(__file__).resolve().parent
OUT_JSON = BASE / "scan_group_access.json"
OUT_HTML = BASE / "scan_group_access_dashboard.html"
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]

sys.path.insert(0, str(BASE))
from audit.p2_collect import collect_managed_chat_links  # noqa: E402
from telethon.tl.functions.channels import GetFullChannelRequest  # noqa: E402
from telethon.tl.functions.messages import GetFullChatRequest  # noqa: E402
from telethon.tl.types import Chat  # noqa: E402


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def norm_phone(p):
    p = str(p or "").strip().lstrip("+")
    if p.startswith("0") and len(p) == 11:
        return "91" + p[1:]
    return p if len(p) == 10 else p


async def connect_with_retry(client, attempts=4):
    last = None
    for i in range(attempts):
        try:
            await asyncio.wait_for(client.connect(), timeout=25)
            return
        except Exception as e:
            last = e
            await asyncio.sleep(2 * (i + 1))
    raise last


async def accurate_participants(client, chat_id):
    """Live accurate count; best-effort with retry."""
    last = None
    for i in range(3):
        try:
            ent = await asyncio.wait_for(client.get_entity(chat_id), timeout=20)
            if isinstance(ent, Chat):
                full = await asyncio.wait_for(client(GetFullChatRequest(int(chat_id))), timeout=20)
                return len(getattr(full.full_chat.participants, "participants", []) or [])
            full = await asyncio.wait_for(client(GetFullChannelRequest(ent)), timeout=20)
            return int(getattr(full.full_chat, "participants_count", 0) or 0)
        except Exception as e:
            last = e
            await asyncio.sleep(1 + i)
    raise last


async def scan_account(doc):
    phone = norm_phone(doc.get("phone"))
    sess = doc.get("session_string") or doc.get("session")
    row = {
        "phone": phone,
        "name": doc.get("first_name"),
        "username": doc.get("username"),
        "status": doc.get("status"),
        "has_session": bool(sess),
        "ok": False,
        "error": "",
        "owned_groups": [],
        "admin_groups": [],
        "owned_groups_count": 0,
        "admin_groups_count": 0,
        "owned_members_total": 0,
        "admin_members_total": 0,
        "scanned_at": now(),
    }
    if not sess:
        row["error"] = "no session string"
        return row
    client = TelegramClient(StringSession(sess), API_ID, API_HASH)
    try:
        await connect_with_retry(client)
        me = await client.get_me()
        if me is None:
            raise RuntimeError("get_me returned None (session not authorized)")
        row["name"] = getattr(me, "first_name", row["name"])
        row["username"] = getattr(me, "username", row["username"])
        row["user_id"] = me.id
        dialogs = []
        async for d in client.iter_dialogs(limit=None):
            dialogs.append(d)
        managed = await collect_managed_chat_links(client, dialogs, me.id, export_invites=False)
        owned = managed["owned_group_links"]
        admin = managed["admin_group_links"]

        async def enrich(entries):
            for e in entries:
                try:
                    e["participants"] = await accurate_participants(client, e["chat_id"])
                except Exception:
                    pass
            return entries

        owned = await enrich(owned)
        admin = await enrich(admin)
        row["owned_groups"] = owned
        row["admin_groups"] = admin
        row["owned_groups_count"] = len(owned)
        row["admin_groups_count"] = len(admin)
        row["owned_members_total"] = sum(int(e.get("participants") or 0) for e in owned)
        row["admin_members_total"] = sum(int(e.get("participants") or 0) for e in admin)
        row["owned_channels"] = managed.get("owned_channel_links", [])
        row["admin_channels"] = managed.get("admin_channel_links", [])
        row["ok"] = True
        await asyncio.sleep(0.5)
    except Exception as e:
        row["error"] = f"{type(e).__name__}: {str(e)[:160]}"
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
    return row


def save(state):
    tmp = OUT_JSON.with_suffix(".json.tmp")
    payload = json.dumps(state, ensure_ascii=False, indent=2)
    for attempt in range(5):
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, OUT_JSON)
            return
        except PermissionError:
            time.sleep(0.2 * (attempt + 1))


async def main():
    db = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)["telegram_bot_db"]
    docs = list(db["source_accounts"].find(
        {"status": "active"},
        {"_id": 0, "phone": 1, "first_name": 1, "username": 1, "status": 1,
         "session_string": 1, "session": 1},
    ))
    total = len(docs)
    print(f"Active accounts: {total}", flush=True)
    state = {"started": now(), "total": total, "done": 0, "ok": 0, "failed": 0,
             "active_total": total, "accounts": []}
    save(state)

    # Pass 1
    for i, doc in enumerate(docs, 1):
        row = await scan_account(doc)
        state["accounts"].append(row)
        state["done"] += 1
        state["ok"] += 1 if row["ok"] else 0
        state["failed"] += 0 if row["ok"] else 1
        print(f"[{i}/{total}] {row['phone']} ok={row['ok']} owned={row['owned_groups_count']} "
              f"admin={row['admin_groups_count']} err={row['error'][:80]}", flush=True)
        save(state)
        await asyncio.sleep(1.0)

    # Pass 2: retry failed accounts once
    failed = [a for a in state["accounts"] if not a["ok"]]
    if failed:
        print(f"Retrying {len(failed)} failed accounts...", flush=True)
        for a in failed:
            doc = next((d for d in docs if norm_phone(d.get("phone")) == a["phone"]), None)
            if not doc:
                continue
            row = await scan_account(doc)
            idx = next(j for j, x in enumerate(state["accounts"]) if x["phone"] == a["phone"])
            if row["ok"]:
                state["accounts"][idx] = row
            else:
                state["accounts"][idx]["error"] = row["error"]
            save(state)
            await asyncio.sleep(1.5)
        state["ok"] = sum(1 for a in state["accounts"] if a["ok"])
        state["failed"] = sum(1 for a in state["accounts"] if not a["ok"])
        save(state)

    # summary of accounts with access
    with_access = [a for a in state["accounts"] if a["ok"] and (a["owned_groups_count"] or a["admin_groups_count"])]
    state["accounts_with_access"] = len(with_access)
    state["finished"] = now()
    save(state)
    print(json.dumps({k: state[k] for k in ("total", "ok", "failed", "accounts_with_access", "finished")}), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
