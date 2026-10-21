#!/usr/bin/env python3
"""probe_spambot_severity.py — READ-ONLY SpamBot severity probe.

Picks 3 accounts from MongoDB `source_accounts` (2 active + 1 spam-related,
when available), connects each with its own session string + device metadata
through a Decodo sticky proxy (direct fallback), asks @SpamBot "/start" and
classifies the reply with the exact `classify_spambot_reply` logic from
main_bot.py.

Safety:
- NEVER writes to MongoDB.
- NEVER prints session strings, api_hash, proxy or Mongo credentials.
- Phones are masked (+91****1234).

Run:  python "misc files/probe_spambot_severity.py"
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
from typing import Any, Optional

# Repo root on sys.path so `config` resolves when run from anywhere.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv

load_dotenv()

# Windows consoles default to cp1252; SpamBot replies may contain Unicode.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from pymongo import MongoClient
from telethon import TelegramClient
from telethon.errors import (
    AuthKeyDuplicatedError,
    AuthKeyUnregisteredError,
    FloodWaitError,
    SessionRevokedError,
    SlowModeWaitError,
    UserDeactivatedBanError,
    UserDeactivatedError,
)
from telethon.sessions import StringSession

from config import CONFIG, MONGODB_SETTINGS, MONGO_CFG

DEAD_ERRORS = (
    UserDeactivatedBanError,
    UserDeactivatedError,
    AuthKeyUnregisteredError,
    SessionRevokedError,
    AuthKeyDuplicatedError,
)

SPAMBOT = "spambot"
POLL_INTERVAL = 5.0
POLL_WINDOW = 45.0


# ── helpers mirrored from restore_bad_sessions.py ─────────────────────────

def _clean_session(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8", errors="ignore")
        except Exception:
            return ""
    text = str(raw).strip()
    if not text or text.lower() in ("none", "null", "nil"):
        return ""
    if (text.startswith('"') and text.endswith('"')) or (
        text.startswith("'") and text.endswith("'")
    ):
        text = text[1:-1].strip()
    if text.startswith("b'") and text.endswith("'"):
        text = text[2:-1].strip()
    if text.startswith('b"') and text.endswith('"'):
        text = text[2:-1].strip()
    return text


def _looks_like_reason_text(text: str) -> bool:
    low = text.lower().strip()
    if any(low.startswith(p) for p in ("account terminated", "you're banned from sending", "the channel specified is private")):
        return True
    if " " in text[:24] and len(text) <= 120:
        return True
    return False


def _is_telethon_string(session_str: str) -> bool:
    if not session_str or len(session_str) < 80:
        return False
    if _looks_like_reason_text(session_str):
        return False
    try:
        StringSession(session_str)
        return True
    except Exception:
        return False


def _decodo_proxy(sticky: str) -> Optional[dict]:
    user = os.environ.get("DECODO_USERNAME") or os.environ.get("PROXY_USERNAME") or ""
    pwd = os.environ.get("DECODO_PASSWORD") or os.environ.get("PROXY_PASSWORD") or ""
    host = os.environ.get("DECODO_HOST", "dc.decodo.com")
    port = int(os.environ.get("DECODO_PORT", "10001"))
    if not user or not pwd:
        return None
    tag = "".join(c for c in sticky if c.isalnum())[-12:] or "probe"
    return {
        "proxy_type": "socks5",
        "addr": host,
        "port": port,
        "username": f"user-{user}-session-{tag}",
        "password": pwd,
        "rdns": True,
    }


def _device_of(account: dict) -> dict:
    meta = account.get("device_metadata") or {}
    return {
        "device_model": meta.get("device_model") or account.get("device_model") or "PC 64bit",
        "system_version": meta.get("system_version") or account.get("system_version") or "Windows 11",
        "app_version": meta.get("app_version") or account.get("app_version") or "4.8.4",
    }


def _api_of(account: dict) -> tuple[int, str]:
    api_id = account.get("api_id") or CONFIG.get("API_ID") or 0
    api_hash = account.get("api_hash") or CONFIG.get("API_HASH") or ""
    return int(api_id), str(api_hash)


# ── classification mirrored EXACTLY from main_bot.py:361 ──────────────────

def classify_spambot_reply(reply: str) -> str:
    """Parse @SpamBot text. active | spam_block | spam_block_perm | unknown."""
    text = (reply or "").strip()
    if not text:
        return "unknown"
    low = text.lower()
    if any(s in low for s in ("good news", "no limits", "free as a bird")):
        return "active"
    if re.search(r"until\s+\S", text, re.I) or "limited until" in low:
        return "spam_block"
    if any(s in low for s in ("limited", "restricted", "cannot", "sorry")):
        return "spam_block_perm"
    return "unknown"


SEVERITY = {
    "active": "CLEAN",
    "spam_block": "TEMP-LIMITED",
    "spam_block_perm": "RESTRICTED",
    "unknown": "UNKNOWN",
    "dead": "DEAD",
}


# ── misc ───────────────────────────────────────────────────────────────────

def mask_phone(phone: Any) -> str:
    digits = "".join(c for c in str(phone or "") if c.isdigit())
    if len(digits) >= 6:
        return f"+{digits[:2]}****{digits[-4:]}"
    return "+****"


def _mongo():
    uri = MONGODB_SETTINGS.get("MONGO_URI") or ""
    if not uri:
        raise SystemExit("FATAL: MONGO_URI is not set (check .env).")
    kwargs = dict(MONGODB_SETTINGS.get("MONGO_KWARGS") or {})
    kwargs.update({
        "maxPoolSize": 5,
        "minPoolSize": 0,
        "serverSelectionTimeoutMS": MONGO_CFG.server_selection_timeout_ms,
        "connectTimeoutMS": MONGO_CFG.connect_timeout_ms,
        "socketTimeoutMS": 20000,
    })
    client = MongoClient(uri, **kwargs)
    client.admin.command("ping")
    db = client[MONGODB_SETTINGS["SOURCE_DB_NAME"]]
    return client, db[MONGODB_SETTINGS["SOURCE_ACCOUNTS_COLLECTION"]]


def pick_accounts(src) -> list[dict]:
    """2 active + 1 spam-related (if any). Fill from recent others if short."""
    picked: list[dict] = []
    seen: set = set()

    def add(doc: Optional[dict]) -> None:
        if doc and doc.get("_id") not in seen:
            seen.add(doc.get("_id"))
            picked.append(doc)

    # 1 spam-related: spam_until set, or last_error mentions SpamBot
    spam_doc = src.find_one(
        {"$or": [
            {"spam_until": {"$exists": True, "$ne": None}},
            {"last_error": {"$regex": "spambot", "$options": "i"}},
        ]},
        sort=[("last_updated", -1)],
    )
    add(spam_doc)

    # 2 most recently active
    for doc in src.find({"status": "active"}).sort([("last_updated", -1), ("last_checked_time", -1)]).limit(2):
        add(doc)

    # Fill up to 3 from most recently updated of any status
    if len(picked) < 3:
        for doc in src.find({}).sort([("last_updated", -1)]).limit(10):
            if len(picked) >= 3:
                break
            add(doc)

    return picked[:3]


# ── per-account probe ──────────────────────────────────────────────────────

async def probe_account(acc: dict) -> dict:
    phone_digits = "".join(c for c in str(acc.get("phone") or "") if c.isdigit())
    result = {
        "phone": mask_phone(acc.get("phone")),
        "db_status": str(acc.get("status") or ""),
        "spam_until": str(acc.get("spam_until") or ""),
        "alive": None,
        "via": "",
        "reply": "",
        "classification": "unknown",
        "severity": "UNKNOWN",
        "note": "",
    }

    session_str = _clean_session(acc.get("session_string") or acc.get("session"))
    if not _is_telethon_string(session_str):
        result["severity"] = "UNKNOWN"
        result["note"] = "no usable Telethon session string in document"
        return result

    api_id, api_hash = _api_of(acc)
    device = _device_of(acc)
    proxy = _decodo_proxy(phone_digits)

    last_exc: Optional[Exception] = None
    for label, use_proxy in (("proxy", proxy), ("direct", None)):
        if label == "proxy" and use_proxy is None:
            continue  # no Decodo creds -> straight to direct
        client = TelegramClient(
            StringSession(session_str),
            api_id=api_id,
            api_hash=api_hash,
            device_model=device["device_model"],
            system_version=device["system_version"],
            app_version=device["app_version"],
            proxy=use_proxy,
            timeout=20.0,
            connection_retries=2,
            request_retries=2,
            retry_delay=1,
            receive_updates=False,
        )
        try:
            await asyncio.wait_for(client.connect(), timeout=25.0)
            me = await asyncio.wait_for(client.get_me(), timeout=20.0)
            if not me:
                result["severity"] = "DEAD"
                result["note"] = "get_me() returned None"
                return result
            result["alive"] = True
            result["via"] = label

            # ── SpamBot exchange (mirrors evaluate_spambot in main_bot.py) ──
            try:
                sent = await asyncio.wait_for(
                    client.send_message(SPAMBOT, "/start"), timeout=20.0
                )
            except (FloodWaitError, SlowModeWaitError) as fw:
                result["classification"] = "spam_block"
                result["severity"] = "TEMP-LIMITED"
                result["note"] = f"cannot even message SpamBot: {type(fw).__name__} {getattr(fw, 'seconds', '?')}s"
                return result
            except Exception as exc:
                result["note"] = f"send to SpamBot failed: {type(exc).__name__}"
                return result

            loop = asyncio.get_running_loop()
            deadline = loop.time() + POLL_WINDOW
            reply = ""
            await asyncio.sleep(4)  # same initial settle as evaluate_spambot
            while loop.time() < deadline and not reply:
                try:
                    msgs = await asyncio.wait_for(
                        client.get_messages(SPAMBOT, limit=3), timeout=20.0
                    )
                except Exception:
                    msgs = []
                for m in msgs or []:
                    if getattr(m, "out", False):
                        continue
                    if sent and getattr(m, "id", 0) <= getattr(sent, "id", 0):
                        continue  # only replies NEWER than our /start
                    text = (getattr(m, "message", None) or "").strip()
                    if text:
                        reply = text
                        break
                if not reply:
                    await asyncio.sleep(POLL_INTERVAL)

            result["reply"] = reply
            result["classification"] = classify_spambot_reply(reply)
            result["severity"] = SEVERITY.get(result["classification"], "UNKNOWN")
            if not reply:
                result["note"] = f"no SpamBot reply within {int(POLL_WINDOW)}s"
            return result

        except DEAD_ERRORS as exc:
            result["alive"] = False
            result["severity"] = "DEAD"
            result["classification"] = "dead"
            result["note"] = f"{type(exc).__name__}"
            return result
        except Exception as exc:
            last_exc = exc
            if label == "proxy":
                continue  # fall back to direct
            result["note"] = f"connect failed (proxy+direct): {type(exc).__name__}"
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass

    if last_exc:
        result["note"] = f"connect failed: {type(last_exc).__name__}"
    return result


# ── main ───────────────────────────────────────────────────────────────────

async def _run(src) -> list[dict]:
    results = []
    accounts = pick_accounts(src)
    print(f"\nSelected {len(accounts)} account(s) to probe.\n")
    for i, acc in enumerate(accounts, 1):
        print(f"── Probing [{i}/{len(accounts)}] {mask_phone(acc.get('phone'))} "
              f"(db status: {acc.get('status')}) …")
        r = await probe_account(acc)
        results.append(r)
    return results


def main() -> int:
    print("=" * 70)
    print(" SpamBot Severity Probe (read-only, 3 accounts)")
    print("=" * 70)

    client, src = _mongo()
    try:
        # 1) status census
        print("\nAccount counts by status:")
        pipeline = [
            {"$group": {"_id": {"$ifNull": ["$status", "<missing>"]}, "n": {"$sum": 1}}},
            {"$sort": {"n": -1}},
        ]
        total = 0
        for row in src.aggregate(pipeline):
            print(f"   {str(row['_id']):<22} {row['n']}")
            total += row["n"]
        print(f"   {'TOTAL':<22} {total}")

        results = asyncio.run(_run(src))
    finally:
        client.close()

    # ── report ──
    print("\n" + "=" * 70)
    print(" PER-ACCOUNT REPORT")
    print("=" * 70)
    for i, r in enumerate(results, 1):
        print(f"\n[{i}] {r['phone']}   (db status: {r['db_status']}"
              + (f", spam_until: {r['spam_until']}" if r["spam_until"] not in ("", "None") else "")
              + ")")
        print(f"    session alive : {'YES' if r['alive'] else ('NO' if r['alive'] is False else 'n/a')}"
              + (f" (via {r['via']})" if r["via"] else ""))
        if r["reply"]:
            print(f"    SpamBot reply : \"{r['reply']}\"")
        else:
            print(f"    SpamBot reply : <none>")
        print(f"    classification: {r['classification']}")
        print(f"    SEVERITY      : {r['severity']}")
        if r["note"]:
            print(f"    note          : {r['note']}")

    tally = {}
    for r in results:
        tally[r["severity"]] = tally.get(r["severity"], 0) + 1
    print("\n" + "=" * 70)
    print(" OVERALL:", ", ".join(f"{k}={v}" for k, v in sorted(tally.items())) or "no accounts probed")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    sys.exit(main())
