#!/usr/bin/env python3
"""TEMP: filter owned/admin groups, rank accounts & groups by members, add live activity for top groups."""
import asyncio
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path

from dotenv import load_dotenv
from pymongo import MongoClient
from telethon import TelegramClient
from telethon.sessions import StringSession

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

load_dotenv()
BASE = Path(__file__).resolve().parent
OUT_JSON = BASE / "scan_group_access_ranked.json"
OUT_HTML = BASE / "scan_group_access_ranked.html"
TOP_ACTIVE = 200

def norm(p):
    p = str(p or "").strip().lstrip("+")
    return ("91" + p[1:]) if p.startswith("0") and len(p) == 11 else (p if len(p) == 10 else p)

def esc(s):
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))

data = json.loads((BASE / "scan_group_access.json").read_text(encoding="utf-8"))

accounts = []
for a in data["accounts"]:
    if not a.get("ok"):
        continue
    owned = a.get("owned_groups_count", 0)
    admin = a.get("admin_groups_count", 0)
    if not (owned or admin):
        continue
    accounts.append({
        "phone": a.get("phone"),
        "name": a.get("name"),
        "username": a.get("username"),
        "owned_groups_count": owned,
        "admin_groups_count": admin,
        "owned_members_total": a.get("owned_members_total", 0),
        "admin_members_total": a.get("admin_members_total", 0),
        "total_members": a.get("owned_members_total", 0) + a.get("admin_members_total", 0),
        "total_groups": owned + admin,
    })
accounts.sort(key=lambda x: (-x["total_members"], -x["total_groups"], x["phone"] or ""))
for i, a in enumerate(accounts, 1):
    a["rank"] = i

# Dedupe groups by chat_id.
groups_by_id = {}
for a in data["accounts"]:
    if not a.get("ok"):
        continue
    for role_key, role in (("owned_groups", "owner"), ("admin_groups", "admin")):
        for g in a.get(role_key) or []:
            cid = str(g.get("chat_id"))
            if not cid:
                continue
            row = groups_by_id.setdefault(cid, {
                "chat_id": g.get("chat_id"),
                "title": g.get("title"),
                "link": g.get("link"),
                "username": g.get("username"),
                "participants": int(g.get("participants") or 0),
                "participants_known": bool(g.get("participants_known", True)),
                "accounts": [],
            })
            row["accounts"].append({
                "phone": a.get("phone"), "name": a.get("name"), "role": role,
            })
            # Keep the best known count.
            if int(g.get("participants") or 0) >= row["participants"]:
                row["participants"] = int(g.get("participants") or 0)

groups = list(groups_by_id.values())
for g in groups:
    owners = [x for x in g["accounts"] if x["role"] == "owner"]
    g["owner_accounts"] = owners
    g["admin_accounts"] = [x for x in g["accounts"] if x["role"] == "admin"]
    primary = owners[0] if owners else (g["accounts"][0] if g["accounts"] else {})
    g["account_phone"] = primary.get("phone")
    g["account_name"] = primary.get("name")
    g["role"] = primary.get("role") or ("owner" if owners else "admin")
groups.sort(key=lambda x: (-x["participants"], str(x.get("title") or "")))
for i, g in enumerate(groups, 1):
    g["rank"] = i

# Sessions for activity checks.
db = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)["telegram_bot_db"]
sessions = {norm(d.get("phone")): d for d in db["source_accounts"].find({}, {"_id": 0, "phone": 1, "session_string": 1, "session": 1})}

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

async def activity_for(group):
    phone = group.get("account_phone")
    doc = sessions.get(norm(phone))
    if not doc or not (doc.get("session_string") or doc.get("session")):
        return {"active_note": "no session"}
    c = TelegramClient(StringSession(doc.get("session_string") or doc.get("session")), int(os.environ["API_ID"]), os.environ["API_HASH"])
    try:
        await connect_with_retry(c)
        ent = await asyncio.wait_for(c.get_entity(group["chat_id"]), timeout=20)
        now = datetime.now(timezone.utc)
        sample = 0
        outgoing = 0
        recent_24h = 0
        recent_7d = 0
        recent_30d = 0
        media = 0
        last_date = None
        async for msg in c.iter_messages(ent, limit=100):
            sample += 1
            if getattr(msg, "out", False):
                outgoing += 1
            if getattr(msg, "media", None) is not None:
                media += 1
            d = getattr(msg, "date", None)
            if d is not None:
                if d.tzinfo is None:
                    d = d.replace(tzinfo=timezone.utc)
                if last_date is None or d > last_date:
                    last_date = d
                age = now - d
                if age <= timedelta(hours=24):
                    recent_24h += 1
                if age <= timedelta(days=7):
                    recent_7d += 1
                if age <= timedelta(days=30):
                    recent_30d += 1
        # total messages (may be large)
        try:
            total_list = await c.get_messages(ent, 0)
            messages_total = int(getattr(total_list, "total", 0) or 0)
        except Exception:
            messages_total = None
        return {
            "messages_total": messages_total,
            "active_sample_count": sample,
            "active_outgoing": outgoing,
            "active_media": media,
            "active_recent_24h": recent_24h,
            "active_recent_7d": recent_7d,
            "active_recent_30d": recent_30d,
            "last_message_at": last_date.isoformat() if last_date else None,
            "active_score": recent_7d * 10 + recent_24h * 5 + sample,
            "active_note": "ok",
        }
    except Exception as e:
        return {"active_note": f"{type(e).__name__}: {str(e)[:100]}"}
    finally:
        try:
            await c.disconnect()
        except Exception:
            pass

async def main():
    # Activity only for top largest groups; others marked not checked (honest).
    for i, g in enumerate(groups):
        if i < TOP_ACTIVE:
            info = await activity_for(g)
            g.update(info)
            await asyncio.sleep(0.3)
        else:
            g["active_note"] = "not_checked"
    # Active ranking among checked groups.
    checked = [g for g in groups if g.get("active_note") == "ok"]
    checked.sort(key=lambda x: (-(x.get("active_recent_7d", 0)), -(x.get("active_sample_count", 0)), -(x.get("participants", 0))))
    for i, g in enumerate(checked, 1):
        g["active_rank"] = i
    groups.sort(key=lambda x: (-x["participants"], str(x.get("title") or "")))

    payload = {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": "scan_group_access.json + live activity for top groups",
        "filtered": "owned_groups + admin_groups; failed/no-access accounts removed; duplicate chat_id removed",
        "accounts": accounts,
        "groups": groups,
        "active_checked": len(checked),
        "most_active_group": checked[0] if checked else None,
        "account_with_most_members": accounts[0] if accounts else None,
    }
    OUT_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # Simple HTML report.
    rows = "".join(
        f"<tr><td>{g['rank']}</td><td><b>{esc(g['title'])}</b><br><span>{esc(g.get('account_phone'))} {esc(g.get('account_name'))}</span></td>"
        f"<td>{g['participants']}</td><td>{esc(g.get('role'))}</td><td>{g.get('active_recent_7d','-')}</td><td>{g.get('active_sample_count','-')}</td>"
        f"<td>{esc(g.get('active_note'))}</td><td>{esc(g.get('link'))}</td></tr>"
        for g in groups
    )
    arows = "".join(
        f"<tr><td>{a['rank']}</td><td>+{esc(a['phone'])}</td><td>{esc(a['name'])}</td><td>{a['total_members']}</td>"
        f"<td>{a['owned_groups_count']}</td><td>{a['owned_members_total']}</td><td>{a['admin_groups_count']}</td><td>{a['admin_members_total']}</td></tr>"
        for a in accounts
    )
    html = f"""<!DOCTYPE html><html><head><meta charset=utf-8><title>Ranked members + active</title>
<style>body{{background:#0d1117;color:#e6edf3;font:14px system-ui;padding:24px}}table{{border-collapse:collapse;width:100%;margin:16px 0;background:#161b22}}th,td{{padding:8px;border-bottom:1px solid #21262d;text-align:left;vertical-align:top}}th{{color:#8b949e;font-size:12px}}td span{{color:#8b949e;font-size:11px}}h1{{font-size:20px}}</style></head><body>
<h1>Accounts with access, ranked by total members</h1><table><tr><th>#</th><th>Account</th><th>Name</th><th>Total members</th><th>Owned groups</th><th>Owned members</th><th>Admin groups</th><th>Admin members</th></tr>{arows}</table>
<h1>Groups, ranked by members (deduped)</h1><table><tr><th>#</th><th>Group + account</th><th>Members</th><th>Role</th><th>Active 7d (sample)</th><th>Sample</th><th>Active note</th><th>Link</th></tr>{rows}</table></body></html>"""
    OUT_HTML.write_text(html, encoding="utf-8")

    print("account_with_most_members:", json.dumps(payload["account_with_most_members"], ensure_ascii=False))
    print("most_active_group:", json.dumps(payload["most_active_group"], ensure_ascii=False)[:800])
    print("accounts:", len(accounts), "groups:", len(groups), "active_checked:", len(checked))
    print("json:", OUT_JSON, "html:", OUT_HTML)

asyncio.run(main())
