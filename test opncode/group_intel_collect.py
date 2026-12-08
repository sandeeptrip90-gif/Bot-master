#!/usr/bin/env python3
"""Group intelligence collector for the running main_bot.py account pool.

Read-only by default.  It uses the same MongoDB ``source_accounts`` sessions as
the already-running ``main_bot.py`` process, so no second bot is started.

What it collects
----------------
* Every active account (default: ``status=active``) and every group dialog.
* Owner/admin managed groups only for the deep report; member-only groups are
  counted so the scope is honest.
* Group title, description/about, profile photo, type, creation date, member
  count, admin count, online count, pinned message.
* Which of our accounts are present and their role (owner/admin/member).
* Activity: 24h / 7d / 30d sampled messages, unique senders, media mix, last
  message, total messages.
* Links: public username, exported invite, pinned message, description, recent
  history, and a Telegram URL search.  If still missing and the account has
  rights, one invite is exported (disable with ``--no-export``).
* Category, risk flags, quality score, sample messages, member sample (when
  Telegram allows it), and filtering suggestions.

Outputs
-------
``group_intel/discovery.json``       account + managed-group discovery
``group_intel/checkpoint.jsonl``      resumable enriched group rows
``group_intel/groups.json``           final machine-readable report
``group_intel/report.html``           standalone copy
``frontend/dist/group_intel.html``    live report served by the running bot
``frontend/dist/group_intel_photos/`` profile photos for the HTML report

Run::

    python group_intel_collect.py --fresh
    python group_intel_collect.py --skip-discovery --max-groups 5
    python group_intel_collect.py --source scan --max-groups 2
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import os
import re
import sys
import time
import traceback
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from dotenv import load_dotenv
from pymongo import MongoClient
from telethon import TelegramClient
from telethon.errors import (
    ChannelPrivateError,
    ChatAdminRequiredError,
    FloodWaitError,
    FrozenMethodInvalidError,
    UserNotParticipantError,
)
from telethon.sessions import StringSession
from telethon.tl.functions.channels import GetFullChannelRequest, GetParticipantsRequest
from telethon.tl.functions.messages import (
    ExportChatInviteRequest,
    GetFullChatRequest,
    SearchRequest,
)
from telethon.tl.types import (
    ChannelParticipantsAdmins,
    ChannelParticipantsRecent,
    Chat,
    InputMessagesFilterEmpty,
    InputMessagesFilterUrl,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

load_dotenv()

BASE = Path(__file__).resolve().parent
OUT_DIR = BASE / "group_intel"
PHOTO_DIR = BASE / "frontend" / "dist" / "group_intel_photos"
REPORT_PATH = BASE / "frontend" / "dist" / "group_intel.html"
STANDALONE_REPORT = OUT_DIR / "report.html"
DISCOVERY_PATH = OUT_DIR / "discovery.json"
DISCOVERY_CHECKPOINT = OUT_DIR / "discovery_accounts.jsonl"
CHECKPOINT_PATH = OUT_DIR / "checkpoint.jsonl"
GROUPS_JSON = OUT_DIR / "groups.json"
PROGRESS_JSON = OUT_DIR / "progress.json"
ERRORS_JSONL = OUT_DIR / "errors.jsonl"

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
MONGODB_URI = os.environ["MONGODB_URI"]
DB_NAME = "telegram_bot_db"

ALLOW_EXPORT = True
MESSAGE_SAMPLE = 300
LINK_SEARCH_LIMIT = 100
PARTICIPANT_SAMPLE = 60
DEFAULT_WORKERS = 4
DEFAULT_DISCOVERY_WORKERS = 4

LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/(?:joinchat/|\+)?[A-Za-z0-9_\-]+",
    re.IGNORECASE,
)

CATEGORY_RULES: Dict[str, List[str]] = {
    "Crypto/Investment": [
        "crypto", "bitcoin", "btc", "usdt", "trading", "trade", "trader", "forex",
        "investment", "invest", "binance", "blockchain", "wallet", "mining", "token",
        "coin", "p2p", "exchange", "profit", "fund", "gcv", "pi network", "web3",
        "nft", "defi", "staking", "airdrop", "signal", "signals",
    ],
    "Payment/UPI": [
        "payment", "pay", "upi", "bank", "withdrawal", "deposit", "recharge",
        "payout", "gpay", "google pay", "phonepe", "paytm", "settlement",
        "merchant", "cash", "neft", "imps", "rtgs", "transaction", "success team",
    ],
    "Earning/Jobs": [
        "job", "hiring", "work", "salary", "earning", "income", "part time",
        "freelance", "task", "commission", "referral", "bonus", "loot",
        "giveaway", "vacancy", "recruitment", "typing", "data entry",
    ],
    "Betting/Gambling": [
        "bet", "betting", "casino", "lottery", "jackpot", "prediction", "win",
        "vip win", "satta", "matka", "teen patti", "rummy", "fantasy", "odds",
    ],
    "Deals/Giveaways": [
        "free", "loot", "offer", "coupon", "discount", "deal", "giveaway",
        "winner", "prize", "redeem", "cashback", "sale", "gift",
    ],
    "Entertainment/Sports": [
        "football", "cricket", "sports", "movie", "song", "music", "video",
        "gaming", "game", "pubg", "free fire", "comedy", "meme", "anime",
        "chelsea", "match", "live", "stream", "web series",
    ],
    "Education": [
        "study", "exam", "course", "learning", "tutorial", "class", "student",
        "university", "school", "education", "notes", "upsc", "ssc", "bank exam",
    ],
    "Marketplace": [
        "buy", "sell", "shop", "store", "product", "order", "market", "reseller",
        "wholesale", "retail", "delivery", "shipping", "cod",
    ],
    "News/Media": [
        "news", "update", "alert", "breaking", "media", "press", "headline",
        "journal", "reporter",
    ],
    "Tech/Software": [
        "tech", "software", "app", "tool", "hacking", "code", "developer", "ai",
        "bot", "script", "android", "windows", "apk", "mod",
    ],
    "Matrimony/Social": [
        "matrimony", "matrimall", "marriage", "rishta", "shaadi", "wedding",
        "social",
    ],
    "Dating/Adult": [
        "dating", "adult", "sex", "porn", "nude", "hot", "bf", "gf", "hookup",
        "escort", "xxx", "18+",
    ],
    "Religion/Spirituality": [
        "bhagwan", "god", "temple", "islam", "quran", "bible", "prayer",
        "spiritual", "mantra", "bhakti", "satsang", "church", "mosque",
    ],
}

RISK_HIGH = [
    "guaranteed", "double your money", "double money", "daily profit",
    "fixed return", "risk free", "no risk", "minimum deposit", "withdrawal",
    "loan", "otp", "kyc", "aadhar", "pan card", "bank account", "upi id",
    "customer care", "refund", "blocked", "urgent", "limited slots",
    "pay to join", "registration fee", "joining fee", "investment plan",
    "trading signal", "sure shot", "jackpot", "casino", "betting", "adult",
    "sex", "porn", "nude", "hack", "crack", "mod apk",
]
RISK_MEDIUM = [
    "crypto", "usdt", "forex", "trading", "profit", "earn", "income", "bonus",
    "referral", "commission", "task", "part time", "work from home",
    "investment", "deposit", "withdrawal", "prediction", "vip",
]


def _kw_regex(keyword: str) -> re.Pattern:
    """Whole-word keyword matcher.

    Plain ``str.count`` matches inside unrelated words ("hot" in "photo",
    "win" in "window"), which badly skews categories.  The lookarounds make
    every keyword match only as a standalone word/phrase.
    """
    return re.compile(
        r"(?<![a-z0-9])" + re.escape(keyword.lower()) + r"(?![a-z0-9])",
        re.IGNORECASE,
    )


CATEGORY_PATTERNS: Dict[str, List[Tuple[str, "re.Pattern[str]"]]] = {
    category: [(keyword, _kw_regex(keyword)) for keyword in keywords]
    for category, keywords in CATEGORY_RULES.items()
}
RISK_HIGH_PATTERNS = [(keyword, _kw_regex(keyword)) for keyword in RISK_HIGH]
RISK_MEDIUM_PATTERNS = [(keyword, _kw_regex(keyword)) for keyword in RISK_MEDIUM]
SENSITIVE_CATEGORIES = {"Dating/Adult", "Betting/Gambling"}

TAB_CSS = """
:root{--bg:#0b1020;--panel:#121a2e;--panel2:#18233c;--line:#263454;--text:#e8eefc;--muted:#94a3b8;--accent:#38bdf8;--green:#34d399;--amber:#fbbf24;--red:#fb7185;--purple:#a78bfa}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(1200px 600px at 20% -10%,#172554 0%,var(--bg) 55%);color:var(--text);font:14px/1.45 Inter,Segoe UI,system-ui,sans-serif;padding:22px}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.wrap{max-width:1500px;margin:0 auto}
h1{font-size:26px;margin:0 0 4px}h2{font-size:19px;margin:26px 0 10px}h3{font-size:15px;margin:18px 0 8px}
.sub{color:var(--muted);font-size:13px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:16px 0}
.card{background:linear-gradient(180deg,var(--panel2),var(--panel));border:1px solid var(--line);border-radius:12px;padding:12px}
.card .k{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.08em}.card .v{font-size:22px;font-weight:700;margin-top:4px}
.badge{display:inline-block;border:1px solid var(--line);border-radius:999px;padding:2px 8px;font-size:11px;color:var(--muted);background:#0f172a;margin:1px 2px 1px 0}
.badge.green{color:var(--green);border-color:#14532d}.badge.amber{color:var(--amber);border-color:#78350f}.badge.red{color:var(--red);border-color:#7f1d1d}.badge.purple{color:var(--purple);border-color:#4c1d95}.badge.blue{color:var(--accent);border-color:#0c4a6e}
.toolbar{display:flex;flex-wrap:wrap;gap:8px;align-items:end;background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:12px;margin:12px 0}
.toolbar label{display:flex;flex-direction:column;gap:4px;color:var(--muted);font-size:11px}
input,select,button{background:#0f172a;color:var(--text);border:1px solid var(--line);border-radius:8px;padding:7px 9px;font:inherit}
input[type=number]{width:100px}button{cursor:pointer}button.primary{background:#0369a1;border-color:#0284c7;color:white}button.ghost{background:transparent}
.tabs{display:flex;gap:6px;flex-wrap:wrap;margin:18px 0 10px}.tabs button{border-radius:999px;padding:7px 14px}.tabs button.active{background:#0c4a6e;border-color:#0284c7;color:#e0f2fe}
.tab{display:none}.tab.active{display:block}
table{width:100%;border-collapse:collapse;background:var(--panel);border:1px solid var(--line);border-radius:12px;overflow:hidden}
th,td{padding:9px 10px;border-bottom:1px solid var(--line);vertical-align:top;text-align:left}th{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.06em;background:#0f172a;position:sticky;top:0;z-index:1}
tr:hover td{background:#14203a}
.title-cell{min-width:280px}.title{font-weight:700;font-size:14px}.small{font-size:11px;color:var(--muted)}
.photo{width:44px;height:44px;border-radius:10px;object-fit:cover;background:#1e293b;border:1px solid var(--line);flex:none}
.photo-wrap{display:flex;gap:10px;align-items:center}.fallback{width:44px;height:44px;border-radius:10px;display:flex;align-items:center;justify-content:center;background:#1e293b;border:1px solid var(--line);font-weight:700;color:var(--muted);flex:none}
details{margin-top:6px}summary{cursor:pointer;color:var(--accent);font-size:12px}
.detail-grid{display:grid;grid-template-columns:1.2fr 1fr;gap:14px;margin:10px 0;padding:12px;background:#0f172a;border:1px solid var(--line);border-radius:10px}
@media(max-width:900px){.detail-grid{grid-template-columns:1fr}}
.msg{border-left:2px solid #334155;padding:4px 0 4px 8px;margin:5px 0;font-size:12px}.msg .meta{color:var(--muted);font-size:10px}
.msg .text{white-space:pre-wrap;word-break:break-word}
.kv{display:grid;grid-template-columns:120px 1fr;gap:4px 10px;font-size:12px}.kv .k{color:var(--muted)}
.progress{height:12px;background:#0f172a;border:1px solid var(--line);border-radius:999px;overflow:hidden;margin:12px 0}.progress > div{height:100%;background:linear-gradient(90deg,#0ea5e9,#22d3ee);width:0}
.section{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px;margin:12px 0}
ul{margin:6px 0 6px 20px;padding:0}li{margin:3px 0}
.error{color:var(--red)}.ok{color:var(--green)}.muted{color:var(--muted)}
.pill-row{display:flex;gap:6px;flex-wrap:wrap;margin:4px 0}
.accounts-toggle{padding:3px 9px;font-size:11px;border-radius:999px;color:var(--accent);border-color:#0c4a6e}
.accounts-box{max-height:180px;overflow:auto;padding:6px;background:#0f172a;border:1px solid var(--line);border-radius:8px;margin-top:6px}
.category-card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:12px;margin:8px 0}
.category-card .top{display:flex;justify-content:space-between;gap:10px;align-items:center}
.category-card .name{font-weight:700}
.hidden{display:none!important}
"""


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return now_utc().isoformat(timespec="seconds")


def local_dt(value: Any, short: bool = False) -> str:
    """Render an ISO timestamp as a readable local date-time, e.g. 2026-12-08 03:17:48 IST."""
    if not value:
        return "-"
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().strftime("%Y-%m-%d %H:%M" if short else "%Y-%m-%d %H:%M:%S %Z")
    except (ValueError, TypeError):
        return str(value)


def norm_phone(value: Any) -> str:
    p = str(value or "").strip().lstrip("+")
    if p.startswith("0") and len(p) == 11:
        return "91" + p[1:]
    return p


def esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    for attempt in range(6):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.15 * (attempt + 1))
    # last resort
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def append_jsonl(path: Path, row: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def load_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if not path.exists():
        return rows
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    return rows


def iso(value: Any) -> Optional[str]:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat(timespec="seconds")
    return None


def parse_dt(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None
    return None


def text_of(message: Any) -> str:
    return str(getattr(message, "message", None) or "")


def message_media_kind(message: Any) -> Optional[str]:
    media = getattr(message, "media", None)
    if media is None:
        return None
    name = type(media).__name__
    if name == "MessageMediaWebPage":
        return "webpage"
    if name == "MessageMediaPhoto":
        return "photo"
    if name == "MessageMediaDocument":
        doc = getattr(media, "document", None)
        mime = str(getattr(doc, "mime_type", "") or "")
        if "video" in mime:
            return "video"
        if "audio" in mime or "voice" in mime:
            return "voice"
        return "document"
    if name == "MessageMediaGeo":
        return "location"
    return name.replace("MessageMedia", "").lower() or "media"


def extract_links(text: str) -> List[str]:
    found: List[str] = []
    for match in LINK_RE.finditer(text or ""):
        link = match.group(0).strip().rstrip(".,;)]}>\"'")
        if link.startswith("t.me/") or link.startswith("telegram.me/"):
            link = "https://" + link
        if "telegram.me/" in link:
            link = link.replace("telegram.me/", "t.me/")
        if not link.startswith("http"):
            link = "https://" + link
        if link.count("/") >= 3 and link not in found:
            found.append(link)
    return found


def is_invite_link(link: str) -> bool:
    return "/+" in link or "/joinchat/" in link


def safe_filename(value: Any) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value))


def human_int(value: Any) -> str:
    try:
        n = int(value or 0)
    except Exception:
        return "-"
    return f"{n:,}"


# ---------------------------------------------------------------------------
# Mongo / Telegram connection
# ---------------------------------------------------------------------------

DB = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=15000)[DB_NAME]


def find_account_doc(phone: str) -> Optional[Dict[str, Any]]:
    phone = norm_phone(phone)
    return DB["source_accounts"].find_one(
        {"phone": {"$in": [phone, "+" + phone]}},
        {
            "_id": 0, "phone": 1, "first_name": 1, "username": 1, "status": 1,
            "session_string": 1, "session": 1, "has_2fa": 1, "last_error": 1,
        },
    )


async def connect_account(phone: str) -> Tuple[TelegramClient, Any]:
    doc = find_account_doc(phone)
    if not doc:
        raise RuntimeError(f"account {phone} not found in source_accounts")
    sess = doc.get("session_string") or doc.get("session")
    if not sess:
        raise RuntimeError(f"account {phone} has no session")
    client = TelegramClient(
        StringSession(sess),
        API_ID,
        API_HASH,
        connection_retries=2,
        retry_delay=1,
        timeout=35,
        request_retries=2,
    )
    try:
        await asyncio.wait_for(client.connect(), timeout=35)
        me = await asyncio.wait_for(client.get_me(), timeout=25)
        if me is None:
            raise RuntimeError("get_me returned None (session not authorized)")
        return client, me
    except Exception:
        try:
            await client.disconnect()
        except Exception:
            pass
        raise


async def safe_call(fn, *, timeout: float = 45.0, retries: int = 2, label: str = ""):
    last: Optional[BaseException] = None
    for attempt in range(retries + 1):
        try:
            return await asyncio.wait_for(fn(), timeout=timeout)
        except FloodWaitError as exc:
            last = exc
            wait = min(int(getattr(exc, "seconds", 5) or 5), 180)
            print(f"  flood wait {wait}s {label}", flush=True)
            await asyncio.sleep(wait)
        except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
            last = exc
            if attempt >= retries:
                break
            await asyncio.sleep(1.5 * (attempt + 1))
        except (FrozenMethodInvalidError, ChatAdminRequiredError, ChannelPrivateError,
                UserNotParticipantError):
            raise
        except Exception as exc:
            last = exc
            if attempt >= retries:
                break
            await asyncio.sleep(1.0 * (attempt + 1))
    if last:
        raise last
    raise RuntimeError(f"safe_call failed {label}")


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------

def dialog_group_row(dialog: Any, me_id: int) -> Optional[Dict[str, Any]]:
    entity = getattr(dialog, "entity", None)
    chat_id = getattr(dialog, "id", None)
    if entity is None or chat_id is None:
        return None
    if chat_id == me_id or chat_id == 777000:
        return None
    if getattr(entity, "bot", False):
        return None

    is_basic = isinstance(entity, Chat)
    is_megagroup = bool(getattr(entity, "megagroup", False))
    is_broadcast = bool(getattr(entity, "broadcast", False))
    is_group = is_basic or (is_megagroup and not is_broadcast)
    if not is_group:
        return None

    if getattr(entity, "left", False):
        return None
    if getattr(entity, "deactivated", False):
        return None
    if getattr(entity, "migrated_to", None) is not None:
        return None

    creator = bool(getattr(entity, "creator", False))
    rights = getattr(entity, "admin_rights", None)
    is_admin = rights is not None and not creator
    role = "owner" if creator else ("admin" if is_admin else "member")

    return {
        "chat_id": chat_id,
        "entity_id": getattr(entity, "id", None),
        "title": getattr(entity, "title", None) or getattr(dialog, "name", None) or "",
        "username": getattr(entity, "username", None),
        "participants": getattr(entity, "participants_count", None),
        "megagroup": is_megagroup,
        "broadcast": is_broadcast,
        "creator": creator,
        "admin": is_admin,
        "role": role,
        "admin_rights": bool(rights is not None),
        "date": iso(getattr(entity, "date", None)),
    }


async def discover_account(doc: Dict[str, Any], sem: asyncio.Semaphore,
                            state: Dict[str, Any], state_lock: asyncio.Lock) -> Dict[str, Any]:
    phone = norm_phone(doc.get("phone"))
    async with sem:
        row: Dict[str, Any] = {
            "phone": phone,
            "status": doc.get("status"),
            "ok": False,
            "error": "",
            "name": None,
            "username": None,
            "user_id": None,
            "dialogs_total": 0,
            "groups_total": 0,
            "managed_total": 0,
            "member_only_total": 0,
            "channels_total": 0,
            "groups": [],
            "folder_errors": [],
            "scanned_at": now_iso(),
        }
        client = None
        try:
            client, me = await connect_account(phone)
            row["name"] = getattr(me, "first_name", None)
            row["username"] = getattr(me, "username", None)
            row["user_id"] = me.id
            seen: set = set()
            groups: List[Dict[str, Any]] = []
            for folder in (0, 1):
                try:
                    async for dialog in client.iter_dialogs(
                        limit=None, folder=folder, ignore_migrated=True
                    ):
                        chat_id = getattr(dialog, "id", None)
                        if chat_id in seen:
                            continue
                        seen.add(chat_id)
                        item = dialog_group_row(dialog, me.id)
                        if item:
                            groups.append(item)
                except Exception as exc:
                    row["folder_errors"].append(
                        f"folder={folder}: {type(exc).__name__}: {str(exc)[:120]}"
                    )
            row["dialogs_total"] = len(seen)
            row["groups"] = groups
            row["groups_total"] = len(groups)
            row["managed_total"] = sum(1 for g in groups if g["role"] in ("owner", "admin"))
            row["member_only_total"] = sum(1 for g in groups if g["role"] == "member")
            row["channels_total"] = sum(1 for g in groups if g["broadcast"])
            row["ok"] = True
        except Exception as exc:
            row["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        finally:
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:
                    pass

        async with state_lock:
            append_jsonl(DISCOVERY_CHECKPOINT, row)
            state["done"] = int(state.get("done", 0)) + 1
            state["ok"] = int(state.get("ok", 0)) + (1 if row["ok"] else 0)
            state["failed"] = int(state.get("failed", 0)) + (0 if row["ok"] else 1)
            state["managed"] = int(state.get("managed", 0)) + int(row["managed_total"])
            state["member_only"] = int(state.get("member_only", 0)) + int(row["member_only_total"])
            state["recent"].insert(0, {
                "phone": phone,
                "name": row.get("name"),
                "ok": row["ok"],
                "groups": row["groups_total"],
                "managed": row["managed_total"],
                "member_only": row["member_only_total"],
                "error": row["error"][:100],
            })
            state["recent"] = state["recent"][:18]
            state["current"] = phone
            state["updated"] = now_iso()
            write_json_atomic(PROGRESS_JSON, state)
            render_progress_html(state)
            print(
                f"[discovery {state['done']}/{state['total']}] {phone} "
                f"ok={row['ok']} groups={row['groups_total']} managed={row['managed_total']} "
                f"member={row['member_only_total']} err={row['error'][:70]}",
                flush=True,
            )
        return row


def merge_discovery(rows: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    accounts: List[Dict[str, Any]] = []
    presence: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    seeds: Dict[str, Dict[str, Any]] = {}

    for row in rows:
        accounts.append({
            "phone": row.get("phone"),
            "name": row.get("name"),
            "username": row.get("username"),
            "status": row.get("status"),
            "ok": bool(row.get("ok")),
            "error": row.get("error") or "",
            "dialogs_total": int(row.get("dialogs_total") or 0),
            "groups_total": int(row.get("groups_total") or 0),
            "managed_total": int(row.get("managed_total") or 0),
            "member_only_total": int(row.get("member_only_total") or 0),
            "channels_total": int(row.get("channels_total") or 0),
        })
        for group in row.get("groups") or []:
            cid = str(group.get("chat_id"))
            if not cid:
                continue
            presence[cid].append({
                "phone": row.get("phone"),
                "name": row.get("name"),
                "username": row.get("username"),
                "role": group.get("role"),
                "participants": group.get("participants"),
            })
            if group.get("role") not in ("owner", "admin"):
                continue
            seed = seeds.get(cid)
            if seed is None:
                seed = {
                    "chat_id": group.get("chat_id"),
                    "entity_id": group.get("entity_id"),
                    "title": group.get("title") or "",
                    "username": group.get("username"),
                    "participants": group.get("participants"),
                    "megagroup": bool(group.get("megagroup")),
                    "creator": bool(group.get("creator")),
                    "admin": bool(group.get("admin")),
                    "date": group.get("date"),
                    "owner_phones": set(),
                    "admin_phones": set(),
                    "candidate_phones": [],
                }
                seeds[cid] = seed
            if group.get("role") == "owner":
                seed["owner_phones"].add(row.get("phone"))
            elif group.get("role") == "admin":
                seed["admin_phones"].add(row.get("phone"))
            if group.get("title") and not seed.get("title"):
                seed["title"] = group.get("title")
            if group.get("username") and not seed.get("username"):
                seed["username"] = group.get("username")
            if group.get("participants") is not None:
                try:
                    seed["participants"] = max(
                        int(seed.get("participants") or 0), int(group.get("participants") or 0)
                    )
                except Exception:
                    pass
            if group.get("date") and not seed.get("date"):
                seed["date"] = group.get("date")

    for cid, seed in seeds.items():
        accounts_here = presence.get(cid, [])
        seed["accounts"] = accounts_here
        seed["owner_accounts"] = [a for a in accounts_here if a.get("role") == "owner"]
        seed["admin_accounts"] = [a for a in accounts_here if a.get("role") == "admin"]
        seed["member_accounts"] = [a for a in accounts_here if a.get("role") == "member"]
        candidates: List[str] = []
        for group in (seed["owner_accounts"], seed["admin_accounts"]):
            for account in group:
                phone = account.get("phone")
                if phone and phone not in candidates:
                    candidates.append(phone)
        seed["candidate_phones"] = candidates
        seed["owner_phones"] = sorted(seed["owner_phones"])
        seed["admin_phones"] = sorted(seed["admin_phones"])
        seed["role"] = "owner" if seed["owner_accounts"] else "admin"

    return accounts, seeds


def seeds_from_scan() -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    data = load_json(BASE / "scan_group_access.json", {})
    accounts = []
    presence: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    seeds: Dict[str, Dict[str, Any]] = {}
    for account in data.get("accounts") or []:
        phone = norm_phone(account.get("phone"))
        accounts.append({
            "phone": phone,
            "name": account.get("name"),
            "username": account.get("username"),
            "status": account.get("status"),
            "ok": bool(account.get("ok")),
            "error": account.get("error") or "",
            "dialogs_total": 0,
            "groups_total": (account.get("owned_groups_count") or 0) + (account.get("admin_groups_count") or 0),
            "managed_total": (account.get("owned_groups_count") or 0) + (account.get("admin_groups_count") or 0),
            "member_only_total": 0,
            "channels_total": 0,
        })
        for role_key, role in (("owned_groups", "owner"), ("admin_groups", "admin")):
            for group in account.get(role_key) or []:
                cid = str(group.get("chat_id"))
                if not cid:
                    continue
                presence[cid].append({
                    "phone": phone,
                    "name": account.get("name"),
                    "username": account.get("username"),
                    "role": role,
                    "participants": group.get("participants"),
                })
                seed = seeds.setdefault(cid, {
                    "chat_id": group.get("chat_id"),
                    "entity_id": None,
                    "title": group.get("title") or "",
                    "username": group.get("username"),
                    "participants": group.get("participants"),
                    "megagroup": True,
                    "creator": role == "owner",
                    "admin": role == "admin",
                    "date": None,
                    "owner_phones": set(),
                    "admin_phones": set(),
                    "candidate_phones": [],
                })
                if role == "owner":
                    seed["owner_phones"].add(phone)
                else:
                    seed["admin_phones"].add(phone)
                if group.get("title") and not seed.get("title"):
                    seed["title"] = group.get("title")
                if group.get("username") and not seed.get("username"):
                    seed["username"] = group.get("username")
                if group.get("participants") is not None:
                    try:
                        seed["participants"] = max(
                            int(seed.get("participants") or 0), int(group.get("participants") or 0)
                        )
                    except Exception:
                        pass
    for cid, seed in seeds.items():
        accounts_here = presence.get(cid, [])
        seed["accounts"] = accounts_here
        seed["owner_accounts"] = [a for a in accounts_here if a.get("role") == "owner"]
        seed["admin_accounts"] = [a for a in accounts_here if a.get("role") == "admin"]
        seed["member_accounts"] = [a for a in accounts_here if a.get("role") == "member"]
        candidates: List[str] = []
        for group in (seed["owner_accounts"], seed["admin_accounts"]):
            for account in group:
                phone = account.get("phone")
                if phone and phone not in candidates:
                    candidates.append(phone)
        seed["candidate_phones"] = candidates
        seed["owner_phones"] = sorted(seed["owner_phones"])
        seed["admin_phones"] = sorted(seed["admin_phones"])
        seed["role"] = "owner" if seed["owner_accounts"] else "admin"
    return accounts, seeds


# ---------------------------------------------------------------------------
# enrichment
# ---------------------------------------------------------------------------

CLIENTS: Dict[str, Tuple[TelegramClient, Any]] = {}
CLIENT_LOCKS: Dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
PHONE_LOCKS: Dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
CHECKPOINT_LOCK = asyncio.Lock()
PROGRESS_LOCK = asyncio.Lock()


async def get_client(phone: str) -> Tuple[TelegramClient, Any]:
    phone = norm_phone(phone)
    async with CLIENT_LOCKS[phone]:
        cached = CLIENTS.get(phone)
        if cached:
            client, me = cached
            if client.is_connected():
                return client, me
            try:
                await client.disconnect()
            except Exception:
                pass
        client, me = await connect_account(phone)
        CLIENTS[phone] = (client, me)
        return client, me


async def close_clients() -> None:
    for phone, (client, _) in list(CLIENTS.items()):
        try:
            await client.disconnect()
        except Exception:
            pass
        CLIENTS.pop(phone, None)


def classify_group(title: str, about: str, messages: List[str]) -> Dict[str, Any]:
    title_l = (title or "").lower()
    about_l = (about or "").lower()
    msgs_l = "\n".join(messages[:80]).lower()
    scores: Dict[str, float] = {}
    matched: Dict[str, List[str]] = {}
    title_scores: Dict[str, float] = {}
    about_scores: Dict[str, float] = {}
    for category, patterns in CATEGORY_PATTERNS.items():
        score = 0.0
        title_score = 0.0
        about_score = 0.0
        hits: List[str] = []
        for keyword, pattern in patterns:
            c_title = len(pattern.findall(title_l))
            c_about = len(pattern.findall(about_l))
            c_msgs = len(pattern.findall(msgs_l))
            if c_title or c_about or c_msgs:
                # A title is deliberate; chat chatter is not.  This stops
                # "payment success" spam from overriding "CHELSEA FOOTBALL".
                score += c_title * 12 + c_about * 4 + c_msgs * 0.4
                title_score += c_title * 12
                about_score += c_about * 4
                hits.append(keyword)
        if score:
            scores[category] = score
            title_scores[category] = title_score
            about_scores[category] = about_score
            matched[category] = hits[:8]
    if not scores:
        return {
            "category": "Other",
            "category_confidence": 0.0,
            "category_scores": {},
            "matched_keywords": [],
        }
    scope = (
        [c for c in scores if title_scores.get(c)]
        or [c for c in scores if about_scores.get(c)]
        or list(scores)
    )
    best = max(scope, key=scores.get)
    # Sensitive categories need strong evidence (a title hit or two about
    # hits).  A stray word in chat chatter should not reclassify a group.
    if best in SENSITIVE_CATEGORIES and scores[best] < 12:
        alternatives = {k: v for k, v in scores.items() if k not in SENSITIVE_CATEGORIES}
        if alternatives:
            best = max(alternatives, key=alternatives.get)
        else:
            return {
                "category": "Other",
                "category_confidence": 0.0,
                "category_scores": {k: round(v, 2) for k, v in sorted(scores.items(), key=lambda x: -x[1])[:6]},
                "matched_keywords": [],
            }
    total = sum(scores.values()) or 1.0
    return {
        "category": best,
        "category_confidence": round(scores[best] / total, 3),
        "category_scores": {k: round(v, 2) for k, v in sorted(scores.items(), key=lambda x: -x[1])[:6]},
        "matched_keywords": matched.get(best, []),
    }


def risk_of(title: str, about: str, messages: List[str]) -> Dict[str, Any]:
    text = f"{title}\n{about}\n" + "\n".join(messages[:120])
    low = text.lower()
    high_hits = [k for k, pattern in RISK_HIGH_PATTERNS if pattern.search(low)]
    medium_hits = [k for k, pattern in RISK_MEDIUM_PATTERNS if pattern.search(low)]
    if high_hits:
        level = "high"
    elif len(medium_hits) >= 2:
        level = "medium"
    else:
        level = "low"
    score = min(100, len(high_hits) * 18 + len(medium_hits) * 4)
    return {
        "risk_level": level,
        "risk_score": score,
        "risk_reasons": list(dict.fromkeys(high_hits + medium_hits))[:8],
    }


def activity_of(messages: List[Any], total_messages: Optional[int], now: datetime) -> Dict[str, Any]:
    msgs_24h = msgs_7d = msgs_30d = 0
    unique_7d: set = set()
    media = 0
    text_msgs = 0
    links = 0
    last_date: Optional[datetime] = None
    first_date: Optional[datetime] = None
    for message in messages:
        date = parse_dt(getattr(message, "date", None))
        if date is None:
            continue
        age = now - date
        if age <= timedelta(hours=24):
            msgs_24h += 1
        if age <= timedelta(days=7):
            msgs_7d += 1
            sender_id = getattr(message, "sender_id", None)
            if sender_id:
                unique_7d.add(sender_id)
        if age <= timedelta(days=30):
            msgs_30d += 1
        if last_date is None or date > last_date:
            last_date = date
        if first_date is None or date < first_date:
            first_date = date
        kind = message_media_kind(message)
        if kind and kind != "webpage":
            media += 1
        if text_of(message):
            text_msgs += 1
        if "t.me/" in text_of(message):
            links += 1
    last_days = None
    if last_date:
        last_days = max(0.0, (now - last_date).total_seconds() / 86400.0)
    capped = len(messages) >= MESSAGE_SAMPLE and msgs_7d >= MESSAGE_SAMPLE
    score = (
        min(msgs_7d, 600) * 1.0
        + min(msgs_24h, 200) * 2.0
        + min(len(unique_7d), 120) * 1.5
        + min(media, 150) * 0.5
        + (30.0 - min(last_days, 30.0)) * 2.0 if last_days is not None else 0.0
    )
    return {
        "messages_24h": msgs_24h,
        "messages_7d": msgs_7d,
        "messages_30d": msgs_30d,
        "unique_senders_7d": len(unique_7d),
        "media_messages": media,
        "text_messages": text_msgs,
        "link_messages": links,
        "messages_total": total_messages,
        "sample_count": len(messages),
        "activity_capped": capped,
        "last_message_at": iso(last_date),
        "first_message_at": iso(first_date),
        "last_message_days": round(last_days, 2) if last_days is not None else None,
        "activity_score": round(score, 2),
    }


def user_name(user: Any) -> str:
    if user is None:
        return ""
    if getattr(user, "title", None):
        return str(user.title)
    parts = [getattr(user, "first_name", None), getattr(user, "last_name", None)]
    return " ".join(str(p) for p in parts if p).strip()


def participant_rows(participants: Iterable[Any], users: Dict[int, Any], limit: int = 50) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for participant in participants:
        user_id = getattr(participant, "user_id", None)
        if not user_id:
            continue
        user = users.get(user_id)
        role = "member"
        ptype = type(participant).__name__
        if "Creator" in ptype:
            role = "owner"
        elif "Admin" in ptype:
            role = "admin"
        rows.append({
            "user_id": user_id,
            "name": user_name(user) or f"user {user_id}",
            "username": getattr(user, "username", None) if user else None,
            "bot": bool(getattr(user, "bot", False)) if user else False,
            "premium": bool(getattr(user, "premium", False)) if user else False,
            "role": role,
        })
        if len(rows) >= limit:
            break
    return rows


async def enrich_group(seed: Dict[str, Any], phone: str) -> Optional[Dict[str, Any]]:
    chat_id = seed["chat_id"]
    client, me = await get_client(phone)
    entity = await safe_call(lambda: client.get_entity(chat_id), label=f"entity {chat_id}")

    is_basic = isinstance(entity, Chat)
    is_megagroup = bool(getattr(entity, "megagroup", False))
    is_broadcast = bool(getattr(entity, "broadcast", False))
    if is_broadcast or not (is_basic or is_megagroup):
        return None
    if getattr(entity, "left", False) or getattr(entity, "deactivated", False):
        return None
    if getattr(entity, "migrated_to", None) is not None:
        return None

    full = None
    if is_basic:
        full = await safe_call(
            lambda: client(GetFullChatRequest(chat_id=int(getattr(entity, "id", chat_id)))),
            label=f"fullchat {chat_id}",
        )
    else:
        full = await safe_call(
            lambda: client(GetFullChannelRequest(channel=entity)),
            label=f"fullchannel {chat_id}",
        )

    fc = getattr(full, "full_chat", None)
    users: Dict[int, Any] = {}
    for user in getattr(full, "users", None) or []:
        uid = getattr(user, "id", None)
        if uid:
            users[uid] = user

    about = str(getattr(fc, "about", None) or "")
    participants_count = getattr(fc, "participants_count", None)
    if participants_count is None:
        participants_count = getattr(entity, "participants_count", None)
    if participants_count is None:
        participants_count = seed.get("participants")
    admins_count = getattr(fc, "admins_count", None)
    online_count = getattr(fc, "online_count", None)
    pinned_msg_id = getattr(fc, "pinned_msg_id", None)
    exported_invite = getattr(getattr(fc, "exported_invite", None), "link", None)

    photo_path = None
    PHOTO_DIR.mkdir(parents=True, exist_ok=True)
    target = PHOTO_DIR / f"{safe_filename(chat_id)}.jpg"
    try:
        downloaded = await safe_call(
            lambda: client.download_profile_photo(entity, file=str(target)),
            timeout=60, retries=1, label=f"photo {chat_id}",
        )
        if downloaded and target.exists() and target.stat().st_size > 0:
            photo_path = f"group_intel_photos/{target.name}"
    except Exception:
        photo_path = None

    messages: List[Any] = []
    messages_error = ""
    try:
        async def collect_messages():
            result = []
            async for message in client.iter_messages(entity, limit=MESSAGE_SAMPLE):
                result.append(message)
            return result
        messages = await asyncio.wait_for(collect_messages(), timeout=120)
    except Exception as exc:
        messages = []
        messages_error = f"{type(exc).__name__}: {str(exc)[:120]}"

    total_messages = None
    try:
        total_obj = await safe_call(
            lambda: client.get_messages(entity, limit=0), timeout=45, retries=1,
            label=f"total {chat_id}",
        )
        total_messages = int(getattr(total_obj, "total", 0) or 0)
    except Exception:
        total_messages = None

    pinned_text = ""
    if pinned_msg_id:
        try:
            pinned = await safe_call(
                lambda: client.get_messages(entity, ids=pinned_msg_id),
                timeout=35, retries=1, label=f"pinned {chat_id}",
            )
            if isinstance(pinned, list):
                pinned = pinned[0] if pinned else None
            pinned_text = text_of(pinned)
        except Exception:
            pinned_text = ""

    link_texts: List[str] = [about, pinned_text]
    for message in messages:
        link_texts.append(text_of(message))

    # History search catches links older than the recent sample.
    try:
        found = await safe_call(
            lambda: client(SearchRequest(
                peer=entity, q="t.me", filter=InputMessagesFilterEmpty(),
                min_date=None, max_date=None, offset_id=0, add_offset=0,
                limit=LINK_SEARCH_LIMIT, max_id=0, min_id=0, hash=0,
            )),
            timeout=45, retries=1, label=f"search-tme {chat_id}",
        )
        for message in getattr(found, "messages", None) or []:
            link_texts.append(text_of(message))
    except Exception:
        pass
    try:
        found = await safe_call(
            lambda: client(SearchRequest(
                peer=entity, q="", filter=InputMessagesFilterUrl(),
                min_date=None, max_date=None, offset_id=0, add_offset=0,
                limit=LINK_SEARCH_LIMIT, max_id=0, min_id=0, hash=0,
            )),
            timeout=45, retries=1, label=f"search-url {chat_id}",
        )
        for message in getattr(found, "messages", None) or []:
            link_texts.append(text_of(message))
    except Exception:
        pass

    links: List[str] = []
    if seed.get("username") or getattr(entity, "username", None):
        username = str(getattr(entity, "username", None) or seed.get("username") or "").lstrip("@")
        if username:
            links.append(f"https://t.me/{username}")
    if exported_invite:
        links.append(str(exported_invite))
    for text in link_texts:
        links.extend(extract_links(text))
    # stable de-dupe
    links = list(dict.fromkeys(links))
    links = [link for link in links if link.rstrip("/").count("/") >= 3]

    if not links and ALLOW_EXPORT and (seed.get("role") == "owner" or seed.get("role") == "admin"):
        try:
            invite = await safe_call(
                lambda: client(ExportChatInviteRequest(peer=entity)),
                timeout=45, retries=1, label=f"export {chat_id}",
            )
            link = getattr(invite, "link", None)
            if link:
                links.append(str(link))
        except Exception:
            pass

    primary_link = None
    link_source = None
    public_link = None
    username = str(getattr(entity, "username", None) or seed.get("username") or "").lstrip("@")
    if username:
        public_link = f"https://t.me/{username}"
    if public_link:
        primary_link, link_source = public_link, "public_username"
    else:
        invite_links = [link for link in links if is_invite_link(link)]
        if invite_links:
            primary_link, link_source = invite_links[0], "invite_link"
        elif links:
            primary_link, link_source = links[0], "history_link"

    # Member sample.  Frozen accounts can still read counts but not participants.
    member_sample: List[Dict[str, Any]] = []
    admin_sample: List[Dict[str, Any]] = []
    members_visible = False
    members_error = ""
    if is_basic:
        chat_participants = getattr(getattr(fc, "participants", None), "participants", None)
        if isinstance(chat_participants, list):
            member_sample = participant_rows(chat_participants, users, PARTICIPANT_SAMPLE)
            members_visible = bool(member_sample)
    else:
        try:
            res = await safe_call(
                lambda: client(GetParticipantsRequest(
                    entity, ChannelParticipantsRecent(), 0, PARTICIPANT_SAMPLE, hash=0,
                )),
                timeout=50, retries=1, label=f"participants {chat_id}",
            )
            for user in getattr(res, "users", None) or []:
                uid = getattr(user, "id", None)
                if uid:
                    users[uid] = user
            member_sample = participant_rows(getattr(res, "participants", None) or [], users, PARTICIPANT_SAMPLE)
            members_visible = bool(member_sample)
        except Exception as exc:
            members_error = f"{type(exc).__name__}: {str(exc)[:120]}"
        try:
            res = await safe_call(
                lambda: client(GetParticipantsRequest(
                    entity, ChannelParticipantsAdmins(), 0, 100, hash=0,
                )),
                timeout=50, retries=1, label=f"admins {chat_id}",
            )
            for user in getattr(res, "users", None) or []:
                uid = getattr(user, "id", None)
                if uid:
                    users[uid] = user
            admin_sample = participant_rows(getattr(res, "participants", None) or [], users, 100)
        except Exception:
            admin_sample = []

    now = now_utc()
    activity = activity_of(messages, total_messages, now)
    sample_texts = [text_of(m) for m in messages if text_of(m)]
    category = classify_group(
        str(getattr(entity, "title", None) or seed.get("title") or ""),
        about,
        sample_texts,
    )
    risk = risk_of(
        str(getattr(entity, "title", None) or seed.get("title") or ""),
        about,
        sample_texts,
    )

    media_breakdown = Counter()
    sender_counts: Counter = Counter()
    sample_messages: List[Dict[str, Any]] = []
    for message in messages[:120]:
        kind = message_media_kind(message)
        if kind:
            media_breakdown[kind] += 1
        sender_id = getattr(message, "sender_id", None)
        sender = users.get(sender_id) if sender_id else None
        name = user_name(sender) or (str(sender_id) if sender_id else "unknown")
        if sender_id:
            sender_counts[name] += 1
        text = text_of(message)
        if text and len(sample_messages) < 12:
            sample_messages.append({
                "date": iso(getattr(message, "date", None)),
                "sender": name,
                "text": text[:500],
                "media": kind,
                "views": getattr(message, "views", None),
                "link": (extract_links(text) or [None])[0],
            })

    top_senders = [{"name": name, "messages": count} for name, count in sender_counts.most_common(10)]
    members = int(participants_count or 0)
    last_days = activity.get("last_message_days")
    role = "owner" if seed.get("owner_accounts") else "admin"

    quality = 0.0
    quality += min(float(activity.get("activity_score") or 0) / 12.0, 40.0)
    quality += min(members / 120.0, 25.0)
    quality += 10.0 if primary_link else 0.0
    quality += 10.0 if role == "owner" else 5.0
    if risk["risk_level"] == "high":
        quality -= 22.0
    elif risk["risk_level"] == "medium":
        quality -= 8.0
    quality = max(0.0, min(100.0, round(quality, 1)))

    title = str(getattr(entity, "title", None) or seed.get("title") or f"group {chat_id}")
    summary = (
        f"{category['category']} group with {members:,} members and "
        f"{activity.get('messages_7d', 0)} sampled messages in the last 7 days "
        f"from {activity.get('unique_senders_7d', 0)} senders. "
        f"{'Active' if (last_days is not None and last_days <= 7) else 'Dormant' if last_days is not None else 'No activity data'}"
        f"; {'link available' if primary_link else 'link missing'}."
    )
    if about:
        summary += f" About: {about[:220]}"

    suggestions: List[str] = []
    if not primary_link:
        suggestions.append("No t.me link could be found; exclude from outreach until a link is supplied.")
    if members < 20:
        suggestions.append("Very small group (<20 members); low reach, keep only if strategically important.")
    if last_days is None:
        suggestions.append("No message dates were readable; verify the group is still alive before using it.")
    elif last_days > 30:
        suggestions.append("No messages in 30+ days; classify as dormant and exclude from active campaigns.")
    elif last_days > 7:
        suggestions.append("No messages in the last 7 days; keep in a secondary/low-priority list.")
    if risk["risk_level"] == "high":
        suggestions.append("High-risk wording detected; exclude unless the operator is verified/trusted.")
    if category["category"] in ("Dating/Adult", "Betting/Gambling"):
        suggestions.append("Sensitive category; exclude from brand-safe or mainstream outreach.")
    if role == "admin" and not seed.get("owner_accounts"):
        suggestions.append("Access is admin-only (not owner); ownership can change, so verify before relying on it.")
    if not members_visible:
        suggestions.append("Member list is not readable for this account; only the member count is reliable.")
    if activity.get("activity_capped"):
        suggestions.append("Activity is sample-capped at 300 recent messages; rank may understate very busy groups.")

    return {
        "ok": True,
        "chat_id": chat_id,
        "entity_id": getattr(entity, "id", None),
        "title": title,
        "username": getattr(entity, "username", None) or seed.get("username"),
        "type": "basic_group" if is_basic else "megagroup",
        "megagroup": is_megagroup,
        "broadcast": is_broadcast,
        "created_at": iso(getattr(entity, "date", None)),
        "description": about,
        "photo": photo_path,
        "members": members,
        "members_known": participants_count is not None,
        "admins_count": admins_count,
        "online_count": online_count,
        "pinned_message": pinned_text[:800],
        "members_visible": members_visible,
        "members_error": members_error,
        "member_sample": member_sample,
        "admin_sample": admin_sample,
        "role": role,
        "owner_accounts": seed.get("owner_accounts") or [],
        "admin_accounts": seed.get("admin_accounts") or [],
        "member_accounts": seed.get("member_accounts") or [],
        "accounts": seed.get("accounts") or [],
        "link": primary_link,
        "link_source": link_source,
        "links": links[:25],
        "link_missing": not bool(primary_link),
        "activity": activity,
        "messages_error": messages_error,
        "category": category["category"],
        "category_confidence": category["category_confidence"],
        "category_scores": category["category_scores"],
        "matched_keywords": category["matched_keywords"],
        "risk_level": risk["risk_level"],
        "risk_score": risk["risk_score"],
        "risk_reasons": risk["risk_reasons"],
        "quality_score": quality,
        "summary": summary,
        "suggestions": suggestions,
        "top_senders": top_senders,
        "media_breakdown": dict(media_breakdown),
        "sample_messages": sample_messages,
        "collected_by": phone,
        "collected_at": now_iso(),
    }


async def enrichment_worker(queue: asyncio.Queue, state: Dict[str, Any],
                             state_lock: asyncio.Lock) -> None:
    while True:
        seed = await queue.get()
        if seed is None:
            queue.task_done()
            return
        chat_id = seed.get("chat_id")
        title = seed.get("title") or str(chat_id)
        row: Optional[Dict[str, Any]] = None
        last_error = ""
        try:
            for phone in seed.get("candidate_phones") or []:
                try:
                    async with PHONE_LOCKS[phone]:
                        row = await enrich_group(seed, phone)
                    if row is not None:
                        break
                except Exception as exc:
                    last_error = f"{type(exc).__name__}: {str(exc)[:180]}"
                    continue
            if row is None:
                row = {
                    "ok": False,
                    "chat_id": chat_id,
                    "title": title,
                    "error": last_error or "not a live group / no readable candidate account",
                    "seed": {
                        "accounts": seed.get("accounts"),
                        "owner_accounts": seed.get("owner_accounts"),
                        "admin_accounts": seed.get("admin_accounts"),
                        "candidate_phones": seed.get("candidate_phones"),
                    },
                    "collected_at": now_iso(),
                }
                append_jsonl(ERRORS_JSONL, row)
        except Exception as exc:
            row = {
                "ok": False,
                "chat_id": chat_id,
                "title": title,
                "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                "trace": traceback.format_exc()[-1000:],
                "collected_at": now_iso(),
            }
            append_jsonl(ERRORS_JSONL, row)
        finally:
            async with CHECKPOINT_LOCK:
                append_jsonl(CHECKPOINT_PATH, row)
            async with state_lock:
                state["done"] = int(state.get("done", 0)) + 1
                if row and row.get("ok"):
                    state["ok"] = int(state.get("ok", 0)) + 1
                    state["active"] = int(state.get("active", 0)) + (1 if (row.get("activity", {}).get("last_message_days") is not None and row["activity"]["last_message_days"] <= 7) else 0)
                    state["with_link"] = int(state.get("with_link", 0)) + (0 if row.get("link_missing") else 1)
                    state["members"] = int(state.get("members", 0)) + int(row.get("members") or 0)
                    state["recent"].insert(0, {
                        "title": row.get("title"),
                        "members": row.get("members"),
                        "category": row.get("category"),
                        "msgs_7d": row.get("activity", {}).get("messages_7d"),
                        "link": bool(row.get("link")),
                        "risk": row.get("risk_level"),
                        "photo": row.get("photo"),
                    })
                else:
                    state["failed"] = int(state.get("failed", 0)) + 1
                    state["recent"].insert(0, {
                        "title": title,
                        "members": 0,
                        "category": "error",
                        "msgs_7d": 0,
                        "link": False,
                        "risk": "error",
                        "photo": None,
                    })
                state["recent"] = state["recent"][:20]
                state["current"] = title
                state["updated"] = now_iso()
                write_json_atomic(PROGRESS_JSON, state)
                if state["done"] % 2 == 0 or state["done"] == state["total"]:
                    render_progress_html(state)
                print(
                    f"[enrich {state['done']}/{state['total']}] {title[:70]} "
                    f"ok={bool(row and row.get('ok'))} members={row.get('members') if row else '-'} "
                    f"msgs7={row.get('activity', {}).get('messages_7d') if row else '-'} "
                    f"link={bool(row and row.get('link'))} err={(row or {}).get('error', '')[:60]}",
                    flush=True,
                )
            await asyncio.sleep(0.5)
            queue.task_done()


# ---------------------------------------------------------------------------
# progress + final HTML
# ---------------------------------------------------------------------------

def progress_bar(done: int, total: int) -> str:
    pct = 0 if not total else min(100, round(done * 100 / total))
    return (
        f'<div class="progress"><div style="width:{pct}%"></div></div>'
        f'<div class="small">{done:,} / {total:,} ({pct}%)</div>'
    )


def render_progress_html(state: Dict[str, Any]) -> None:
    phase = state.get("phase", "working")
    total = int(state.get("total") or 0)
    done = int(state.get("done") or 0)
    recent = state.get("recent") or []
    rows = "".join(
        f"<tr><td>{esc(r.get('title') or r.get('phone'))}</td>"
        f"<td>{human_int(r.get('members'))}</td>"
        f"<td>{esc(r.get('category'))}</td>"
        f"<td>{human_int(r.get('msgs_7d'))}</td>"
        f"<td>{'yes' if r.get('link') else '<span class=error>no</span>'}</td>"
        f"<td>{esc(r.get('risk'))}</td>"
        f"<td>{esc(r.get('error'))}</td></tr>"
        for r in recent
    )
    cards = "".join(
        f'<div class="card"><div class="k">{esc(k)}</div><div class="v">{esc(v)}</div></div>'
        for k, v in (
            ("Phase", phase),
            ("Done", f"{done:,}"),
            ("Total", f"{total:,}"),
            ("OK", f"{state.get('ok', 0):,}"),
            ("Failed", f"{state.get('failed', 0):,}"),
            ("Active 7d", f"{state.get('active', 0):,}"),
            ("With link", f"{state.get('with_link', 0):,}"),
            ("Members", f"{state.get('members', 0):,}"),
        )
    )
    html_doc = f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<meta http-equiv="refresh" content="6">
<title>Group intelligence — live</title><style>{TAB_CSS}</style></head>
<body><div class="wrap">
<h1>Group intelligence — live progress</h1>
<div class="sub">Running against the existing <b>main_bot.py</b> account pool · read-only · {esc(state.get('updated'))}</div>
<div class="cards">{cards}</div>
{progress_bar(done, total)}
<div class="section"><div class="k small">Current</div><div style="font-size:18px;font-weight:700">{esc(state.get('current') or 'starting…')}</div>
<div class="small">Started {esc(state.get('started'))} · Elapsed {esc(state.get('elapsed'))}</div></div>
<h2>Recent work</h2>
<table><thead><tr><th>Group / account</th><th>Members</th><th>Category</th><th>7d msgs</th><th>Link</th><th>Risk</th><th>Error</th></tr></thead><tbody>{rows or '<tr><td colspan=7 class=muted>Waiting for first result…</td></tr>'}</tbody></table>
<p class="small">This page refreshes every 6 seconds. The final report replaces it when the run completes.</p>
</div></body></html>"""
    try:
        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        REPORT_PATH.write_text(html_doc, encoding="utf-8")
        STANDALONE_REPORT.write_text(html_doc, encoding="utf-8")
    except Exception:
        pass


def export_report_json() -> None:
    """Copy groups.json next to the served HTML so the page can link to it."""
    try:
        dest = REPORT_PATH.parent / "group_intel.json"
        dest.write_text(GROUPS_JSON.read_text(encoding="utf-8"), encoding="utf-8")
    except Exception:
        pass


def render_final_html(groups: List[Dict[str, Any]], accounts: List[Dict[str, Any]],
                      stats: Dict[str, Any]) -> None:
    ok_groups = [g for g in groups if g.get("ok")]
    errors = [g for g in groups if not g.get("ok")]
    ok_groups.sort(key=lambda g: (-(g.get("activity", {}).get("activity_score") or 0), -(g.get("members") or 0)))
    for index, group in enumerate(ok_groups, 1):
        group["activity_rank"] = index
    by_members = sorted(ok_groups, key=lambda g: (-(g.get("members") or 0), -(g.get("activity", {}).get("activity_score") or 0)))
    for index, group in enumerate(by_members, 1):
        group["members_rank"] = index

    category_counts: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for group in ok_groups:
        category_counts[group.get("category") or "Other"].append(group)
    category_rows = []
    for category, items in sorted(category_counts.items(), key=lambda x: -len(x[1])):
        members = sum(int(g.get("members") or 0) for g in items)
        active = sum(1 for g in items if (g.get("activity", {}).get("last_message_days") is not None and g["activity"]["last_message_days"] <= 7))
        with_link = sum(1 for g in items if g.get("link"))
        top = sorted(items, key=lambda g: -(g.get("activity", {}).get("activity_score") or 0))[:3]
        item_rows = "".join(
            f'<tr><td>{esc(g.get("title"))}</td><td>{human_int(g.get("members"))}</td>'
            f'<td>{human_int((g.get("activity") or {}).get("messages_7d"))}</td>'
            f'<td>{"yes" if g.get("link") else "<span class=error>no</span>"}</td></tr>'
            for g in sorted(items, key=lambda g: (-(g.get("activity", {}).get("activity_score") or 0), -(g.get("members") or 0)))
        )
        category_rows.append(
            f'<div class="category-card"><div class="top"><div><div class="name">{esc(category)}</div>'
            f'<div class="small">{len(items)} groups · {human_int(members)} members · {active} active in 7d · {with_link} with link</div></div>'
            f'<button class="ghost" onclick="setCategoryFilter({esc(json.dumps(category))})">Filter ranked list</button></div>'
            f'<div class="small" style="margin-top:8px">Top: {esc(", ".join(g.get("title") or "" for g in top))}</div>'
            f'<details><summary>All {len(items)} groups</summary>'
            f'<table><thead><tr><th>Group</th><th>Members</th><th>7d msgs</th><th>Link</th></tr></thead>'
            f'<tbody>{item_rows}</tbody></table></details></div>'
        )

    total_members = sum(int(g.get("members") or 0) for g in ok_groups)
    active_7d = sum(1 for g in ok_groups if (g.get("activity", {}).get("last_message_days") is not None and g["activity"]["last_message_days"] <= 7))
    with_link = sum(1 for g in ok_groups if g.get("link"))
    high_risk = sum(1 for g in ok_groups if g.get("risk_level") == "high")
    dup_titles = sum(1 for g in ok_groups if g.get("duplicate_title_group"))
    recommended = [
        g for g in ok_groups
        if g.get("link")
        and (g.get("activity", {}).get("last_message_days") is not None and g["activity"]["last_message_days"] <= 7)
        and int(g.get("activity", {}).get("messages_7d") or 0) >= 20
        and int(g.get("members") or 0) >= 50
        and g.get("risk_level") != "high"
        and g.get("category") not in ("Dating/Adult", "Betting/Gambling")
    ]

    account_rows = []
    for account in sorted(accounts, key=lambda a: (-(a.get("managed_total") or 0), a.get("phone") or "")):
        account_groups = [g for g in ok_groups if any(a.get("phone") == account.get("phone") for a in (g.get("accounts") or []))]
        members = sum(int(g.get("members") or 0) for g in account_groups)
        active = sum(1 for g in account_groups if (g.get("activity", {}).get("last_message_days") is not None and g["activity"]["last_message_days"] <= 7))
        account_rows.append(
            f"<tr><td>+{esc(account.get('phone'))}</td><td>{esc(account.get('name'))}</td>"
            f"<td>{account.get('managed_total', 0)}</td><td>{len(account_groups)}</td>"
            f"<td>{human_int(members)}</td><td>{active}</td>"
            f"<td>{'ok' if account.get('ok') else '<span class=error>' + esc(account.get('error')) + '</span>'}</td></tr>"
        )

    group_rows = []
    for group in ok_groups:
        activity = group.get("activity") or {}
        accounts_here = group.get("accounts") or []
        account_badges = "".join(
            f'<span class="badge {"purple" if a.get("role") == "owner" else "blue" if a.get("role") == "admin" else ""}">'
            f'+{esc(a.get("phone"))} {esc(a.get("role"))}</span>'
            for a in accounts_here[:8]
        )
        if len(accounts_here) > 8:
            account_badges += f'<span class="badge">+{len(accounts_here) - 8} more</span>'
        link_html = (
            f'<a href="{esc(group.get("link"))}" target="_blank" rel="noopener">open link</a>'
            if group.get("link") else '<span class="error">MISSING</span>'
        )
        risk_class = {"high": "red", "medium": "amber", "low": "green"}.get(group.get("risk_level"), "")
        dup_badge = '<span class="badge amber">dup title</span>' if group.get("duplicate_title_group") else ""
        photo = group.get("photo")
        photo_html = (
            f'<img class="photo" src="{esc(photo)}" onerror="this.style.display=\'none\';this.nextElementSibling.style.display=\'flex\'">'
            f'<div class="fallback" style="display:none">{esc((group.get("title") or "?")[:2].upper())}</div>'
            if photo else
            f'<div class="fallback">{esc((group.get("title") or "?")[:2].upper())}</div>'
        )
        details = f"""
        <details>
          <summary>Details · {esc(group.get('category'))} · quality {group.get('quality_score')}/100</summary>
          <div class="detail-grid">
            <div>
              <div class="kv">
                <div class="k">Chat ID</div><div>{esc(group.get('chat_id'))}</div>
                <div class="k">Type</div><div>{esc(group.get('type'))}</div>
                <div class="k">Created</div><div>{esc(group.get('created_at') or '-')}</div>
                <div class="k">Members</div><div>{human_int(group.get('members'))}{' (known)' if group.get('members_known') else ' (estimated)'}</div>
                <div class="k">Admins</div><div>{human_int(group.get('admins_count'))}</div>
                <div class="k">Online</div><div>{human_int(group.get('online_count'))}</div>
                <div class="k">Total messages</div><div>{human_int(activity.get('messages_total'))}</div>
                <div class="k">Sample</div><div>{human_int(activity.get('sample_count'))}{' (capped)' if activity.get('activity_capped') else ''}</div>
                <div class="k">Last message</div><div>{esc(local_dt(activity.get('last_message_at')))}</div>
                <div class="k">Risk</div><div>{esc(group.get('risk_level'))} {esc(', '.join(group.get('risk_reasons') or []))}</div>
                <div class="k">Links found</div><div>{len(group.get('links') or [])}</div>
              </div>
              {'<div class="small error">Message sample failed: ' + esc(group.get('messages_error')) + '</div>' if group.get('messages_error') else ''}
              <h3>Description / about</h3>
              <div class="small" style="white-space:pre-wrap">{esc(group.get('description') or 'No description returned.')}</div>
              <h3>Pinned message</h3>
              <div class="small" style="white-space:pre-wrap">{esc(group.get('pinned_message') or 'No pinned message returned.')}</div>
              <h3>Links</h3>
              <div class="small">{''.join(f'<div><a href="{esc(l)}" target="_blank" rel="noopener">{esc(l)}</a></div>' for l in (group.get('links') or [])[:12]) or 'No t.me link found.'}</div>
              <h3>Suggestions</h3>
              <ul>{''.join(f'<li>{esc(s)}</li>' for s in (group.get('suggestions') or [])) or '<li>No specific issue detected.</li>'}</ul>
            </div>
            <div>
              <h3>Top senders (sample)</h3>
              <div class="small">{', '.join(f"{esc(s.get('name'))} ({s.get('messages')})" for s in (group.get('top_senders') or [])) or 'No sender data.'}</div>
              <h3>Media mix</h3>
              <div class="small">{esc(', '.join(f"{k}: {v}" for k, v in (group.get('media_breakdown') or {}).items())) or 'No media.'}</div>
              <h3>Member sample</h3>
              <div class="small">{'Visible (' + str(len(group.get('member_sample') or [])) + ' sampled' + (', via +' + esc(group.get('members_sample_by')) if group.get('members_sample_by') else '') + ')' if group.get('members_visible') else 'Not visible for this account: ' + esc(group.get('members_error') or 'unknown')}</div>
              <div class="small">{''.join(f"<div>{esc(m.get('name'))} {('<span class=badge>@' + esc(m.get('username')) + '</span>') if m.get('username') else ''} {('<span class=badge purple>owner</span>') if m.get('role') == 'owner' else ('<span class=badge blue>admin</span>') if m.get('role') == 'admin' else ''}</div>" for m in (group.get('member_sample') or [])[:12])}</div>
              <h3>Recent messages</h3>
              {''.join(f'<div class="msg"><div class="meta">{esc(m.get("date"))} · {esc(m.get("sender"))} {("· " + esc(m.get("media"))) if m.get("media") else ""}</div><div class="text">{esc(m.get("text"))}</div></div>' for m in (group.get('sample_messages') or [])[:8]) or '<div class="small">No readable messages.</div>'}
            </div>
          </div>
        </details>
        """
        group_rows.append(
            f'<tr class="group-row" data-title="{esc((group.get("title") or "").lower())}" '
            f'data-category="{esc(group.get("category"))}" data-role="{esc(group.get("role"))}" '
            f'data-members="{int(group.get("members") or 0)}" '
            f'data-activity="{float(activity.get("activity_score") or 0)}" '
            f'data-msgs7="{int(activity.get("messages_7d") or 0)}" '
            f'data-last-days="{activity.get("last_message_days") if activity.get("last_message_days") is not None else 9999}" '
            f'data-link="{1 if group.get("link") else 0}" data-risk="{esc(group.get("risk_level"))}" '
            f'data-dup="{1 if group.get("duplicate_title_group") else 0}">'
            f'<td>{group.get("activity_rank")}</td>'
            f'<td class="title-cell"><div class="photo-wrap">{photo_html}<div><div class="title">{esc(group.get("title"))}</div>'
            f'<div class="small">{esc(group.get("category"))} · quality {group.get("quality_score")}/100 · <span class="badge {risk_class}">{esc(group.get("risk_level"))} risk</span> {dup_badge}</div>'
            f'<div class="pill-row">{account_badges or "<span class=small>no account data</span>"}</div></div></div>{details}</td>'
            f'<td>{human_int(group.get("members"))}<div class="small">rank {group.get("members_rank")}</div></td>'
            f'<td>{human_int(activity.get("messages_24h"))}<div class="small">24h</div></td>'
            f'<td>{human_int(activity.get("messages_7d"))}<div class="small">7d · {human_int(activity.get("unique_senders_7d"))} senders</div></td>'
            f'<td>{human_int(activity.get("messages_30d"))}<div class="small">30d</div></td>'
            f'<td>{esc(local_dt(activity.get("last_message_at"), short=True))}<div class="small">{activity.get("last_message_days") if activity.get("last_message_days") is not None else "-"} days ago</div></td>'
            f'<td>{link_html}<div class="small">{esc(group.get("link_source") or "")}</div></td>'
            f'</tr>'
        )

    error_rows = "".join(
        f"<tr><td>{esc(g.get('title'))}</td><td>{esc(g.get('chat_id'))}</td><td class='error'>{esc(g.get('error'))}</td></tr>"
        for g in errors
    )

    # ---- shared groups: same group joined by several of our accounts ----
    shared = []
    for group in ok_groups:
        accs = group.get("accounts") or []
        if accs:
            shared.append((len(accs), group, accs))
    shared.sort(key=lambda item: (-item[0], -(item[1].get("members") or 0)))
    multi_account = sum(1 for n, _, _ in shared if n >= 2)
    role_order = {"owner": 0, "admin": 1, "member": 2}
    shared_rows = []
    for shared_rank, (n, group, accs) in enumerate(shared, 1):
        people = sorted(accs, key=lambda a: (role_order.get(a.get("role"), 3), str(a.get("phone"))))
        phone_badges = "".join(
            f'<span class="badge {("purple" if a.get("role") == "owner" else "blue" if a.get("role") == "admin" else "")}">'
            f'+{esc(a.get("phone"))} {esc(a.get("role") or "member")}</span>'
            for a in people
        )
        link = group.get("link")
        link_html = f'<a href="{esc(link)}" target="_blank" rel="noopener">open link</a>' if link else '<span class="error">MISSING</span>'
        activity = group.get("activity") or {}
        shared_rows.append(
            f'<tr class="shared-row" data-title="{esc((group.get("title") or "").lower())}" data-count="{n}" data-link="{1 if link else 0}">'
            f'<td>{shared_rank}</td>'
            f'<td class="title-cell"><div class="title">{esc(group.get("title"))}</div>'
            f'<div class="small">{esc(group.get("category"))} · {human_int(group.get("members"))} members · id {esc(group.get("chat_id"))}</div></td>'
            f'<td><b>{n}</b><div class="small">account{"s" if n != 1 else ""}</div></td>'
            f'<td><button class="ghost accounts-toggle" data-count="{n} account{"s" if n != 1 else ""}" onclick="toggleAccounts(this)">{n} account{"s" if n != 1 else ""} · show phone numbers</button>'
            f'<div class="pill-row accounts-box" style="display:none">{phone_badges}</div></td>'
            f'<td>{link_html}</td>'
            f'<td>{esc(local_dt(activity.get("last_message_at"), short=True))}</td>'
            f'</tr>'
        )

    summary_cards = "".join(
        f'<div class="card"><div class="k">{esc(k)}</div><div class="v">{esc(v)}</div></div>'
        for k, v in (
            ("Accounts scanned", f"{stats.get('accounts_ok', 0):,}/{stats.get('accounts_total', 0):,}"),
            ("Groups", f"{len(ok_groups):,}"),
            ("Active in 7d", f"{active_7d:,}"),
            ("With link", f"{with_link:,}"),
            ("Total members (sum)", f"{total_members:,}"),
            ("Recommended", f"{len(recommended):,}"),
            ("Multi-account groups", f"{multi_account:,}"),
            ("High risk", f"{high_risk:,}"),
            ("Dup titles", f"{dup_titles:,}"),
            ("Errors", f"{len(errors):,}"),
        )
    )

    html_doc = f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<title>Group intelligence - all active groups</title><style>{TAB_CSS}</style></head>
<body><div class="wrap">
<h1>Group intelligence — all active groups</h1>
<div class="sub">Generated {esc(local_dt(now_iso()))} · source: existing <b>main_bot.py</b> Mongo sessions · read-only · {stats.get('accounts_ok', 0)}/{stats.get('accounts_total', 0)} accounts verified · {len(ok_groups)} deduped groups · <a href="group_intel.json" download>Download data (JSON)</a></div>
<div class="cards">{summary_cards}</div>
<div class="tabs">
  <button class="active" data-tab="overview" onclick="showTab('overview',this)">Overview</button>
  <button data-tab="ranked" onclick="showTab('ranked',this)">Ranked groups</button>
  <button data-tab="shared" onclick="showTab('shared',this)">Shared groups</button>
  <button data-tab="categories" onclick="showTab('categories',this)">By category</button>
  <button data-tab="accounts" onclick="showTab('accounts',this)">Accounts</button>
  <button data-tab="suggestions" onclick="showTab('suggestions',this)">Filter suggestions</button>
  <button data-tab="errors" onclick="showTab('errors',this)">Errors</button>
</div>

<div id="tab-overview" class="tab active">
  <div class="section"><h2>What this report contains</h2>
  <p class="small">Every active group is included. <b>Owner/admin (managed) groups</b> are deeply enriched (description, photo, pinned message, member sample, 300-message activity, links); <b>member-only groups</b> are listed with title, size and link when known, flagged <i>member-only</i>, without activity sampling. Subscriber/broadcast channels, stale/left/migrated groups and duplicate chat IDs are excluded. Member counts come from the full chat object; the member list is shown only when Telegram allows it. Activity is sampled from the most recent 300 messages; very busy groups are marked sample-capped.</p>
  <div class="pill-row">{''.join(f'<span class="badge blue">{esc(k)} {v}</span>' for k, v in sorted(stats.get('category_counts', {}).items(), key=lambda x: -x[1]))}</div></div>
  <div class="section"><h2>Top 10 by activity</h2><ol>{''.join(f'<li>{esc(g.get("title"))} — score {g.get("activity", {}).get("activity_score")}, {g.get("activity", {}).get("messages_7d")} msgs/7d, {human_int(g.get("members"))} members</li>' for g in ok_groups[:10])}</ol></div>
  <div class="section"><h2>Top 10 by members</h2><ol>{''.join(f'<li>{esc(g.get("title"))} — {human_int(g.get("members"))} members, {esc(g.get("category"))}</li>' for g in by_members[:10])}</ol></div>
</div>

<div id="tab-ranked" class="tab">
  <div class="toolbar">
    <label>Search<input id="f-search" placeholder="title, description, account" oninput="applyFilters()"></label>
    <label>Category<select id="f-category" onchange="applyFilters()"><option value="">All</option>{''.join(f'<option>{esc(c)}</option>' for c in sorted(category_counts))}</select></label>
    <label>Role<select id="f-role" onchange="applyFilters()"><option value="">All</option><option value="owner">Owner</option><option value="admin">Admin only</option><option value="member">Member-only</option></select></label>
    <label>Active<select id="f-active" onchange="applyFilters()"><option value="">Any</option><option value="7">Last 7 days</option><option value="30">Last 30 days</option></select></label>
    <label>Risk<select id="f-risk" onchange="applyFilters()"><option value="">Any</option><option value="not-high">Low + medium</option><option value="low">Low</option><option value="medium">Medium</option><option value="high">High</option></select></label>
    <label>Min members<input id="f-members" type="number" min="0" value="0" oninput="applyFilters()"></label>
    <label>Min activity<input id="f-activity" type="number" min="0" value="0" oninput="applyFilters()"></label>
    <label>Min 7d msgs<input id="f-msgs7" type="number" min="0" value="0" oninput="applyFilters()"></label>
    <label><span>Link</span><input id="f-link" type="checkbox" onchange="applyFilters()"></label>
    <label><span>Brand-safe</span><input id="f-brand" type="checkbox" onchange="applyFilters()"></label>
    <button class="primary" onclick="applyRecommended()">Recommended shortlist</button>
    <button class="ghost" onclick="resetFilters()">Reset</button>
    <div class="small" id="visible-count"></div>
  </div>
  <table><thead><tr><th>#</th><th>Group / our accounts</th><th>Members</th><th>24h</th><th>7d</th><th>30d</th><th>Last message</th><th>Link</th></tr></thead>
  <tbody id="group-body">{''.join(group_rows)}</tbody></table>
</div>

<div id="tab-shared" class="tab">
  <div class="section"><h2>Shared groups — same group joined by multiple accounts</h2>
  <p class="small">Every group ranked by how many of our accounts are inside it. Phone numbers show each account's role (owner / admin / member). {multi_account} groups have 2+ accounts; the rest have 1.</p></div>
  <div class="toolbar">
    <label>Search<input id="s-search" placeholder="title or phone" oninput="applySharedFilters()"></label>
    <label>Min accounts<input id="s-min" type="number" min="1" value="1" oninput="applySharedFilters()"></label>
    <label><span>Link only</span><input id="s-link" type="checkbox" onchange="applySharedFilters()"></label>
    <div class="small" id="shared-count"></div>
  </div>
  <table><thead><tr><th>#</th><th>Group</th><th>Our accounts</th><th>Phone numbers / roles</th><th>Link</th><th>Last message</th></tr></thead>
  <tbody id="shared-body">{''.join(shared_rows)}</tbody></table>
</div>

<div id="tab-categories" class="tab"><h2>Category breakdown</h2>{''.join(category_rows)}</div>

<div id="tab-accounts" class="tab"><h2>Accounts</h2>
<table><thead><tr><th>Phone</th><th>Name</th><th>Managed groups</th><th>Groups in report</th><th>Members reached</th><th>Active 7d</th><th>Status</th></tr></thead><tbody>{''.join(account_rows)}</tbody></table></div>

<div id="tab-suggestions" class="tab">
  <div class="section"><h2>Recommended filtering rules</h2>
  <ol>
    <li><b>Require a working t.me link.</b> The report already tries public username, exported invite, pinned message, description, recent history and a URL search; groups with no link are marked MISSING.</li>
    <li><b>Keep active groups only.</b> Use <code>last message ≤ 7 days</code> and <code>≥ 20 sampled messages / 7 days</code>. This removes dormant groups and low-signal groups.</li>
    <li><b>Minimum audience.</b> Use <code>≥ 50 members</code> for real reach; keep 20–49 member groups only if they are strategic or owner-controlled.</li>
    <li><b>Prefer owner access.</b> Owner groups survive admin removals; admin-only groups can lose access. Filter <code>role=owner</code> for long-term assets.</li>
    <li><b>Exclude high-risk categories.</b> Remove <code>Dating/Adult</code>, <code>Betting/Gambling</code> and high-risk financial wording unless the operator is verified.</li>
    <li><b>De-duplicate by chat ID and title.</b> The report de-dupes chat IDs; also review repeated titles (for example several "Triveni pay" / "ANSH payment" variants) to avoid contacting the same audience twice.</li>
    <li><b>Use quality score ≥ 60.</b> Quality combines activity, members, link availability, owner/admin role and risk penalty.</li>
    <li><b>Member list caveat.</b> Some accounts are frozen for participant listing; the member count is still accurate from the full chat object, but the sample list is not available.</li>
  </ol>
  <p class="small">The "Recommended shortlist" button applies rules 1–5 with a 50-member and 20-message threshold. It currently matches <b>{len(recommended)}</b> groups. <b>{dup_titles}</b> group titles are duplicated after normalization; they are flagged in the ranked list so the same audience is not contacted twice.</p>
  </div>
</div>

<div id="tab-errors" class="tab"><h2>Errors / skipped groups</h2>
<table><thead><tr><th>Group</th><th>Chat ID</th><th>Error</th></tr></thead><tbody>{error_rows or '<tr><td colspan=3 class=muted>No group errors.</td></tr>'}</tbody></table></div>

<p class="small">Report generated by <code>group_intel_collect.py</code>. Read-only collection; one optional invite export per group only when no link existed and the account had rights.</p>
</div>
<script>
function showTab(name, btn) {{
  document.querySelectorAll('.tab').forEach(el => el.classList.remove('active'));
  document.querySelectorAll('.tabs button').forEach(el => el.classList.remove('active'));
  document.getElementById('tab-' + name).classList.add('active');
  if (btn) btn.classList.add('active');
}}
function applyFilters() {{
  const q = (document.getElementById('f-search').value || '').toLowerCase();
  const cat = document.getElementById('f-category').value;
  const role = document.getElementById('f-role').value;
  const active = document.getElementById('f-active').value;
  const risk = document.getElementById('f-risk').value;
  const minMembers = parseInt(document.getElementById('f-members').value || '0', 10);
  const minActivity = parseFloat(document.getElementById('f-activity').value || '0');
  const minMsgs7 = parseInt(document.getElementById('f-msgs7').value || '0', 10);
  const needLink = document.getElementById('f-link').checked;
  const brandSafe = document.getElementById('f-brand').checked;
  let visible = 0;
  document.querySelectorAll('#group-body tr.group-row').forEach(row => {{
    const ok =
      (!q || row.dataset.title.includes(q) || row.textContent.toLowerCase().includes(q)) &&
      (!cat || row.dataset.category === cat) &&
      (!role || (role === 'owner' ? row.dataset.role === 'owner' : role === 'admin' ? row.dataset.role === 'admin' : row.dataset.role === role)) &&
      (!active || parseFloat(row.dataset.lastDays) <= parseFloat(active)) &&
      (!risk || (risk === 'not-high' ? row.dataset.risk !== 'high' : row.dataset.risk === risk)) &&
      (parseInt(row.dataset.members, 10) >= minMembers) &&
      (parseFloat(row.dataset.activity) >= minActivity) &&
      (parseInt(row.dataset.msgs7, 10) >= minMsgs7) &&
      (!needLink || row.dataset.link === '1') &&
      (!brandSafe || (row.dataset.risk !== 'high' && row.dataset.category !== 'Dating/Adult' && row.dataset.category !== 'Betting/Gambling'));
    row.style.display = ok ? '' : 'none';
    if (ok) visible++;
  }});
  document.getElementById('visible-count').textContent = visible + ' visible';
}}
function resetFilters() {{
  ['f-search','f-members','f-activity','f-msgs7'].forEach(id => document.getElementById(id).value = id === 'f-search' ? '' : '0');
  ['f-category','f-role','f-active','f-risk'].forEach(id => document.getElementById(id).value = '');
  document.getElementById('f-link').checked = false;
  document.getElementById('f-brand').checked = false;
  applyFilters();
}}
function applyRecommended() {{
  resetFilters();
  document.getElementById('f-link').checked = true;
  document.getElementById('f-active').value = '7';
  document.getElementById('f-members').value = '50';
  document.getElementById('f-activity').value = '0';
  document.getElementById('f-msgs7').value = '20';
  document.getElementById('f-risk').value = 'not-high';
  document.getElementById('f-category').value = '';
  document.getElementById('f-brand').checked = true;
  applyFilters();
  showTab('ranked', document.querySelector('[data-tab=ranked]'));
}}
function setCategoryFilter(cat) {{
  showTab('ranked', document.querySelector('[data-tab=ranked]'));
  document.getElementById('f-category').value = cat;
  applyFilters();
}}
function applySharedFilters() {{
  const q = (document.getElementById('s-search').value || '').toLowerCase();
  const min = parseInt(document.getElementById('s-min').value || '1', 10);
  const linkOnly = document.getElementById('s-link').checked;
  let visible = 0;
  document.querySelectorAll('#shared-body tr.shared-row').forEach(row => {{
    const ok = (!q || row.dataset.title.includes(q) || row.textContent.toLowerCase().includes(q))
      && parseInt(row.dataset.count, 10) >= min
      && (!linkOnly || row.dataset.link === '1');
    row.style.display = ok ? '' : 'none';
    if (ok) visible++;
  }});
  document.getElementById('shared-count').textContent = visible + ' visible';
}}
applyFilters();
applySharedFilters();
function toggleAccounts(btn) {{
  const box = btn.nextElementSibling;
  const hidden = box.style.display === 'none';
  box.style.display = hidden ? 'flex' : 'none';
  btn.textContent = btn.dataset.count + (hidden ? ' · hide phone numbers' : ' · show phone numbers');
}}
</script>
</body></html>"""
    try:
        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        REPORT_PATH.write_text(html_doc, encoding="utf-8")
        STANDALONE_REPORT.write_text(html_doc, encoding="utf-8")
    except Exception:
        traceback.print_exc()


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

async def run_discovery(args) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    if args.skip_discovery and DISCOVERY_PATH.exists():
        data = load_json(DISCOVERY_PATH, {})
        return data.get("accounts", []), {str(k): v for k, v in (data.get("seeds") or {}).items()}
    if args.source == "scan":
        accounts, seeds = seeds_from_scan()
        write_json_atomic(DISCOVERY_PATH, {"generated": now_iso(), "source": "scan_group_access.json", "accounts": accounts, "seeds": seeds})
        return accounts, seeds

    docs = list(DB["source_accounts"].find(
        {"status": "active"},
        {"_id": 0, "phone": 1, "status": 1, "session_string": 1, "session": 1},
    ))
    docs = [d for d in docs if norm_phone(d.get("phone"))]
    done_phones = {row.get("phone") for row in load_jsonl(DISCOVERY_CHECKPOINT)} if not args.fresh else set()
    if args.fresh:
        for path in (DISCOVERY_CHECKPOINT, CHECKPOINT_PATH, ERRORS_JSONL):
            try:
                path.unlink()
            except FileNotFoundError:
                pass

    pending = [d for d in docs if norm_phone(d.get("phone")) not in done_phones]
    state = {
        "phase": "discovery",
        "started": now_iso(),
        "updated": now_iso(),
        "total": len(docs),
        "done": len(done_phones),
        "ok": 0,
        "failed": 0,
        "managed": 0,
        "member_only": 0,
        "current": "",
        "recent": [],
        "elapsed": "",
    }
    write_json_atomic(PROGRESS_JSON, state)
    render_progress_html(state)
    print(f"Discovery: {len(pending)} pending / {len(docs)} active accounts", flush=True)

    sem = asyncio.Semaphore(max(1, args.discovery_workers))
    lock = asyncio.Lock()
    tasks = [asyncio.create_task(discover_account(doc, sem, state, lock)) for doc in pending]
    if tasks:
        await asyncio.gather(*tasks)

    rows = load_jsonl(DISCOVERY_CHECKPOINT)
    # keep latest row per phone
    by_phone = {}
    for row in rows:
        by_phone[row.get("phone")] = row
    rows = list(by_phone.values())
    accounts, seeds = merge_discovery(rows)
    write_json_atomic(DISCOVERY_PATH, {
        "generated": now_iso(),
        "source": "live discovery",
        "accounts": accounts,
        "seeds": seeds,
        "stats": {
            "accounts_total": len(accounts),
            "accounts_ok": sum(1 for a in accounts if a.get("ok")),
            "managed_groups": len(seeds),
            "member_only_total": sum(int(a.get("member_only_total") or 0) for a in accounts),
        },
    })
    print(f"Discovery done: {len(accounts)} accounts, {len(seeds)} managed groups", flush=True)
    return accounts, seeds


async def run_enrichment(args, accounts: List[Dict[str, Any]], seeds: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    if args.fresh:
        try:
            CHECKPOINT_PATH.unlink()
        except FileNotFoundError:
            pass
    completed = {str(row.get("chat_id")) for row in load_jsonl(CHECKPOINT_PATH) if row.get("ok")}
    pending = [seed for cid, seed in seeds.items() if str(cid) not in completed]
    if args.max_groups:
        pending = pending[: args.max_groups]

    state = {
        "phase": "enrichment",
        "started": now_iso(),
        "updated": now_iso(),
        "total": len(pending),
        "done": 0,
        "ok": 0,
        "failed": 0,
        "active": 0,
        "with_link": 0,
        "members": 0,
        "current": "",
        "recent": [],
        "elapsed": "",
    }
    write_json_atomic(PROGRESS_JSON, state)
    render_progress_html(state)
    print(f"Enrichment: {len(pending)} groups pending ({len(completed)} already done)", flush=True)

    queue: asyncio.Queue = asyncio.Queue()
    for seed in pending:
        queue.put_nowait(seed)
    workers = [asyncio.create_task(enrichment_worker(queue, state, PROGRESS_LOCK))
               for _ in range(max(1, args.workers))]
    await queue.join()
    for _ in workers:
        queue.put_nowait(None)
    await asyncio.gather(*workers)
    await close_clients()

    rows = load_jsonl(CHECKPOINT_PATH)
    # latest row per chat id wins
    by_id = {}
    for row in rows:
        by_id[str(row.get("chat_id"))] = row
    final = list(by_id.values())
    # include seeds that were never enriched because max_groups
    if args.max_groups:
        final = [row for row in final if str(row.get("chat_id")) in {str(s.get("chat_id")) for s in pending}]
    write_json_atomic(GROUPS_JSON, {
        "generated": now_iso(),
        "accounts": accounts,
        "groups": final,
    })
    export_report_json()
    render_final_html(final, accounts, {
        "accounts_total": len(accounts),
        "accounts_ok": sum(1 for a in accounts if a.get("ok")),
        "category_counts": dict(Counter(g.get("category") or "Other" for g in final if g.get("ok"))),
    })
    print(f"Enrichment done: {sum(1 for g in final if g.get('ok'))} ok, {sum(1 for g in final if not g.get('ok'))} errors", flush=True)
    return final


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Collect group intelligence from the main_bot account pool.")
    parser.add_argument("--fresh", action="store_true", help="clear discovery/enrichment checkpoints")
    parser.add_argument("--skip-discovery", action="store_true", help="reuse group_intel/discovery.json")
    parser.add_argument("--source", choices=["live", "scan"], default="live",
                        help="live discovery (default) or reuse scan_group_access.json seeds")
    parser.add_argument("--max-groups", type=int, default=0, help="limit enrichment to N groups (testing)")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="enrichment workers")
    parser.add_argument("--discovery-workers", type=int, default=DEFAULT_DISCOVERY_WORKERS,
                        help="account discovery workers")
    parser.add_argument("--no-export", action="store_true", help="never export a new invite link")
    return parser.parse_args()


async def main_async() -> None:
    global ALLOW_EXPORT
    args = parse_args()
    if args.no_export:
        ALLOW_EXPORT = False
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    PHOTO_DIR.mkdir(parents=True, exist_ok=True)

    started = time.monotonic()
    accounts, seeds = await run_discovery(args)
    final = await run_enrichment(args, accounts, seeds)
    elapsed = round(time.monotonic() - started, 1)
    print(f"Finished in {elapsed}s. Report: {REPORT_PATH}", flush=True)


def main() -> None:
    asyncio.run(main_async())


if __name__ == "__main__":
    main()
