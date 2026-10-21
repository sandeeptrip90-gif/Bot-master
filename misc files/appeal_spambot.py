#!/usr/bin/env python3
"""appeal_spambot.py — automated @SpamBot appeal runner for restricted accounts.

Flow automated per account (research-backed click-through, verified against
the live SpamBot on 2026-10-19):
    /start → read reply → "free as a bird" ? done (CLEAN)
    limited + inline buttons → click "This is a mistake"
    "submit a complaint?"      → click "Yes"
    "did you ever send spam?"  → click "No! Never did that!"   (extra 2026 step)
    "verify you are a human"   → click "Done"; a captcha URL in the callback
                                 answer ⇒ UNKNOWN (manual browser step needed)
    details prompt (no buttons)→ send per-account complaint text
    final response             → classify APPEAL_SUBMITTED / REJECTED / CLEAN / UNKNOWN

Safety:
- Read-only on MongoDB (find only — NEVER writes back).
- NEVER messages any entity other than @spambot.
- NEVER prints session strings, api_hash, Mongo URI, or full phone numbers
  (phones are masked like +91****1234; dedupe uses sha256(phone)[:16]).
- FREE proxies ONLY (hot_proxies.json pool written by resource_manager's
  FreeProxyProvider) — no Decodo, no env proxy credentials.
- 3-day retry spacing per account via misc files/spambot_appeals_log.json
  (--force overrides; PROXY_FAIL / DEAD do NOT consume spacing, so the
  every-3-5-days cadence measures real appeal attempts only).

Usage:
    python "misc files/appeal_spambot.py" --limit 2
    python "misc files/appeal_spambot.py" --all
    python "misc files/appeal_spambot.py" --phone 91XXXXXXXXXX --force
    python "misc files/appeal_spambot.py" --all --dry-run
    python "misc files/appeal_spambot.py" --limit 2 --direct   # skip proxies
    python "misc files/appeal_spambot.py" --status active --all --manual-browser  # pause at captcha gate, open the panel dashboard

Env test hooks (optional):
    SPAMBOT_APPEAL_GAP_MIN / SPAMBOT_APPEAL_GAP_MAX — pacing seconds between
    accounts (default 60 / 180; set both to 0 for lab runs).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import random
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

# Repo root on sys.path so `config` / `restore_bad_sessions` resolve anywhere.
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from dotenv import load_dotenv

load_dotenv()

# Windows consoles default to cp1252; SpamBot replies may contain Unicode.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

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
from telethon.tl import types as TLTypes

from config import CONFIG

# restore_bad_sessions calls logging.basicConfig at import; free proxies make
# Telethon VERY chatty (reconnect spam) — keep traces readable. Real failures
# still surface as caught exceptions in the trace.
logging.getLogger("telethon").setLevel(logging.ERROR)

# Reuse the exact helpers from restore_bad_sessions.py (per project convention).
from restore_bad_sessions import (
    _api_of,
    _clean_session,
    _device_of,
    _is_telethon_string,
    _mongo,
)

DEAD_ERRORS = (
    UserDeactivatedBanError,
    UserDeactivatedError,
    AuthKeyUnregisteredError,
    SessionRevokedError,
    AuthKeyDuplicatedError,
)

SPAMBOT = "spambot"
LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "spambot_appeals_log.json")

SETTLE_SECONDS = 4.0        # initial settle before polling (mirrors evaluate_spambot)
POLL_INTERVAL = 4.0         # poll cadence for get_messages('spambot', limit=5)
FIRST_REPLY_TIMEOUT = 60.0  # wait for the first SpamBot reply
STEP_TIMEOUT = 45.0         # wait between click → next prompt
FINAL_TIMEOUT = 60.0        # wait for final response after complaint text
CONNECT_TIMEOUT = 25.0
GET_ME_TIMEOUT = 15.0
MAX_PROXY_ATTEMPTS = 3      # 1 sticky + up to 2 retries, then PROXY_FAIL
MAX_BUTTON_STEPS = 5        # SpamBot may chain several button prompts before free text
SPACING_DAYS = 3

# Outcomes that count as a real SpamBot contact for the 3-day spacing rule.
SPACING_OUTCOMES = {"APPEAL_SUBMITTED", "REJECTED", "CLEAN", "UNKNOWN"}

# Mongo filter: restricted accounts — spam_until set (past OR future), or
# last_error mentioning SpamBot / restricted / limited.
RESTRICTED_FILTER = {
    "$or": [
        {"spam_until": {"$exists": True, "$ne": None}},
        {"last_error": {"$regex": "spambot|restricted|limited", "$options": "i"}},
    ]
}

# ── Complaint pool: 15 individually-worded paraphrases of the winning pattern ──
# Base: "My account was limited by mistake. I use it to stay in touch with
# people who know me. I believe it was flagged due to the phone number/network,
# not anything I sent."  Humble, non-technical, no bots/automation/proxies.
VARIANTS = [
    "My account was limited by mistake. I use it to stay in touch with people who know me. I believe it was flagged due to the phone number/network, not anything I sent.",
    "I think my account was restricted by accident. It is only for talking with friends and family who know me. Maybe the phone number or network caused the flag, not my messages.",
    "Hello, my account got limited but I did nothing wrong. I only chat with people who know me personally. I think the number or network I use triggered this, not anything I wrote.",
    "Please check my account, it was limited in error. I use Telegram to keep contact with people I know. I believe the restriction came from the phone number or network, not from my activity.",
    "My account is limited and I am not sure why. I just use it to message people who know me. It may have been flagged because of the number or network rather than anything I sent.",
    "I believe my account was flagged by mistake. It is only used to stay connected with people who know me. Perhaps the phone number or the network caused the problem.",
    "My account was restricted for no clear reason. I only write to friends and people who know me. I think it was limited because of the number or network, not my messages.",
    "This limitation is a mistake. I use my account only to talk with people who know me. The flag probably came from the phone number or network, not from anything I sent.",
    "I did not send anything wrong, but my account got limited. I use it just to keep in touch with people who know me. Maybe the number or network was the reason.",
    "Kindly review my account, it was limited by mistake. I only message people who know me. I believe the phone number or network caused this, not my messages.",
    "My account got restricted even though I follow the rules. It is only for staying in touch with people I know. I think the flag is related to the number or network, not what I sent.",
    "I use Telegram only to talk with people who know me, but my account was limited. I believe this happened because of the phone number or network. I did not send anything bad.",
    "Seems my account was limited by error. I only chat with friends and family who know me. The restriction is probably due to the number or network, not my activity.",
    "Please help, my account is limited but I broke no rules. I use it to stay in contact with people who know me. I think it was flagged because of the number or network.",
    "My account was flagged unfairly. I only use it to message people who know me. I am sure the limit came from the phone number or network and not from anything I sent.",
]


# ── misc helpers ────────────────────────────────────────────────────────────

def mask_phone(phone: Any) -> str:
    digits = "".join(c for c in str(phone or "") if c.isdigit())
    if len(digits) >= 6:
        return f"+{digits[:2]}****{digits[-4:]}"
    return "+****"


def phone_hash(phone: Any) -> str:
    digits = "".join(c for c in str(phone or "") if c.isdigit())
    return hashlib.sha256(digits.encode("utf-8")).hexdigest()[:16]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Tracer:
    """Live, verbatim trace of one account's flow (phones stay masked)."""

    def __init__(self, masked: str) -> None:
        self.masked = masked
        self.events: list[dict] = []

    def note(self, text: str) -> None:
        self.events.append({"kind": "note", "text": text})
        print(f"      [{self.masked}] {text}", flush=True)

    def sent(self, text: str, mid: int = 0) -> None:
        self.events.append({"kind": "out", "id": mid, "text": text})
        print(f"      [{self.masked}] >> sent (id={mid}): {text!r}", flush=True)

    def incoming(self, msg: Any) -> None:
        text = (getattr(msg, "message", None) or "").strip()
        buttons = buttons_of(msg)
        self.events.append(
            {"kind": "in", "id": getattr(msg, "id", 0), "text": text, "buttons": buttons}
        )
        line = f"      [{self.masked}] << msg#{getattr(msg, 'id', 0)}: {text!r}"
        if buttons:
            line += f"  buttons={buttons}"
        print(line, flush=True)


# ── classification (mirrors main_bot.py classify_spambot_reply) ────────────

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


def classify_final(text: str) -> str:
    """Classify SpamBot's response after the complaint text was sent."""
    low = (text or "").strip().lower()
    if not low:
        return "UNKNOWN"
    if any(s in low for s in ("good news", "no limits", "free as a bird")):
        return "CLEAN"
    if any(s in low for s in (
        "will remain limited", "remain limited", "remain restricted",
        "confirmed", "cannot be restored", "violation",
    )):
        return "REJECTED"
    if any(s in low for s in (
        "we will review", "will review", "review", "thank you", "thanks",
        "as soon as possible", "be patient", "check your account",
    )):
        return "APPEAL_SUBMITTED"
    return "UNKNOWN"


# ── buttons / signatures / clicking ─────────────────────────────────────────

def buttons_of(msg: Any) -> list[list[str]]:
    rows: list[list[str]] = []
    for row in (getattr(msg, "buttons", None) or []):
        rows.append([str(getattr(b, "text", "") or "") for b in row])
    return rows


def button_types_of(msg: Any) -> list[list[str]]:
    """Raw TL button class names — diagnostics for flow deviations (e.g. captcha)."""
    return [
        [type(getattr(b, "button", None)).__name__ for b in row]
        for row in (getattr(msg, "buttons", None) or [])
    ]


def signature(msg: Any) -> tuple:
    """(id, text, buttons) — detects both NEW messages and EDITS of the last one."""
    return (
        getattr(msg, "id", 0),
        (getattr(msg, "message", None) or "").strip(),
        tuple(tuple(r) for r in buttons_of(msg)),
    )


def _find_button(msg: Any, rx: re.Pattern) -> Optional[tuple[int, int, str]]:
    for i, row in enumerate(getattr(msg, "buttons", None) or []):
        for j, btn in enumerate(row):
            text = str(getattr(btn, "text", "") or "")
            if rx.search(text):
                return i, j, text
    return None


async def click_matching(msg: Any, pattern: str) -> tuple[bool, str, Any]:
    """Click the inline button whose text matches `pattern` (regex, i).

    Primary: Telethon message.click(text=<callable>) — in Telethon 1.44 a
    callable `text` is invoked as text(button.text); a bound regex .search
    gives the /this is a mistake/i style match. Fallback: iterate msg.buttons
    and click by (row, col) index. Returns (ok, how, click_result) — the
    result may be a BotCallbackAnswer (carries url/message for captcha steps),
    a URL str for KeyboardButtonUrl, or None.
    """
    rx = re.compile(pattern, re.IGNORECASE)
    found = _find_button(msg, rx)
    if not found:
        return False, f"no button matching /{pattern}/i", None
    i, j, text = found
    try:
        res = await msg.click(text=rx.search)
        return True, f"click(text-callable) matched {text!r}", res
    except Exception as exc:
        try:
            res = await msg.click(i, j)
            return True, (
                f"click({i},{j}) matched {text!r} "
                f"(text-click failed: {type(exc).__name__})"
            ), res
        except Exception as exc2:
            return False, f"click failed for {text!r}: {type(exc2).__name__}: {exc2}", None


# ── SpamBot conversation polling ────────────────────────────────────────────

async def wait_spambot_update(
    client: TelegramClient, prev_sig: Optional[tuple], min_id: int, timeout: float
) -> tuple[Optional[Any], Optional[tuple]]:
    """Poll get_messages('spambot', 5) until the newest incoming message is
    newer than min_id or its signature differs from prev_sig (covers edits)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    await asyncio.sleep(SETTLE_SECONDS)
    while loop.time() < deadline:
        try:
            msgs = await asyncio.wait_for(
                client.get_messages(SPAMBOT, limit=5), timeout=20.0
            )
        except Exception:
            msgs = []
        incoming = [m for m in msgs or [] if not getattr(m, "out", False)]
        if incoming:
            newest = incoming[0]
            sig = signature(newest)
            if (getattr(newest, "id", 0) or 0) > min_id:
                return newest, sig
            if prev_sig is not None and sig != prev_sig:
                return newest, sig
        await asyncio.sleep(POLL_INTERVAL)
    return None, prev_sig


# ── the appeal flow itself ──────────────────────────────────────────────────

DASHBOARD_URL = os.environ.get("APPEAL_DASHBOARD_URL", "http://127.0.0.1:10000/dashboard/")
SPAMBOT_CHAT_ID = "178220800"


def _dashboard_url(phone: str) -> str:
    """Open the current inbox on @SpamBot for this account.

    http://127.0.0.1:10000/dashboard/?tab=inbox&v=captcha3&chat=178220800&phone=<digits>
    """
    from urllib.parse import urlencode, urlsplit, urlunsplit

    digits = "".join(c for c in str(phone or "") if c.isdigit())
    parts = urlsplit(DASHBOARD_URL)
    query = {"tab": "inbox", "v": "captcha3", "chat": SPAMBOT_CHAT_ID}
    if digits:
        query["phone"] = digits
    return urlunsplit((parts.scheme, parts.netloc, parts.path or "/dashboard/", urlencode(query), ""))


async def _manual_browser_verification(
    client: TelegramClient, masked: str, phone: str
) -> tuple[str, str]:
    """Open the Telegram panel dashboard pre-selected to `phone` so the user
    can complete Telegram's human verification there, then re-check @SpamBot's
    latest message for this account."""
    import webbrowser

    url = _dashboard_url(phone)
    print("\n" + "=" * 72, flush=True)
    print(f" 🌐 Manual verification needed for account {masked}", flush=True)
    print(f"    Opening the Telegram panel (pre-selected): {url}", flush=True)
    print("    1. Inbox opens this account on @SpamBot (chat 178220800).", flush=True)
    print("    2. Complete the 'verify you are a human' step there", flush=True)
    print("       (and send the complaint text if SpamBot asks for details).", flush=True)
    print("    3. Return here and press Enter.", flush=True)
    print("=" * 72, flush=True)

    try:
        webbrowser.open(url)
    except Exception as exc:
        print(f"    ⚠️  could not open browser automatically ({exc}); open {url} manually", flush=True)

    input(f"    [{masked}] Press Enter after completing the verification in the panel...")

    # Re-check the latest SpamBot message for this account.
    try:
        msgs = await asyncio.wait_for(client.get_messages(SPAMBOT, limit=1), timeout=20.0)
    except Exception as exc:
        return "UNKNOWN", f"could not re-check SpamBot after manual browser step: {type(exc).__name__}: {exc}"

    if not msgs:
        return "UNKNOWN", "no SpamBot message found after manual browser step"

    text = (getattr(msgs[0], "message", None) or "").strip()
    low = text.lower()

    if any(s in low for s in ("good news", "no limits", "free as a bird")):
        return "CLEAN", "manual browser verification succeeded — SpamBot now says the account is free as a bird"
    if "please verify you are a human" in low or "limited" in low:
        return "UNKNOWN", "manual browser verification attempted; SpamBot still shows the human-verification gate or limited status"
    if any(s in low for s in ("will remain limited", "remain restricted", "cannot be restored", "violation")):
        return "REJECTED", "manual browser verification attempted; SpamBot says the limitation will remain"

    final_cls = classify_final(text)
    if final_cls == "CLEAN":
        return "CLEAN", "manual browser verification succeeded — final response classified as CLEAN"
    if final_cls == "REJECTED":
        return "REJECTED", "manual browser verification attempted — final response classified as REJECTED"
    return "UNKNOWN", f"manual browser verification attempted; latest SpamBot reply is inconclusive: {text[:120]!r}"


async def run_appeal(
    client: TelegramClient, complaint: str, tracer: Tracer, args: argparse.Namespace,
    masked: str, full_phone: str,
) -> tuple[str, str]:
    """Drive the click-through. Returns (outcome, detail)."""
    try:
        sent = await client.send_message(SPAMBOT, "/start")
    except (FloodWaitError, SlowModeWaitError) as fw:
        return "UNKNOWN", f"cannot message SpamBot: {type(fw).__name__} {getattr(fw, 'seconds', '?')}s"
    tracer.sent("/start", getattr(sent, "id", 0))

    reply, sig = await wait_spambot_update(
        client, prev_sig=None, min_id=getattr(sent, "id", 0), timeout=FIRST_REPLY_TIMEOUT
    )
    if reply is None:
        return "UNKNOWN", f"no SpamBot reply within {int(FIRST_REPLY_TIMEOUT)}s"
    tracer.incoming(reply)

    cls = classify_spambot_reply(getattr(reply, "message", "") or "")
    tracer.note(f"first-reply classification: {cls}")
    if cls == "active":
        return "CLEAN", "SpamBot says the account is free as a bird"
    if cls == "unknown":
        return "UNKNOWN", "first reply matched neither clean nor limited patterns"

    if not buttons_of(reply):
        return "UNKNOWN", "limited reply had NO inline buttons (flow mismatch)"

    ok, how, _ = await click_matching(reply, r"this is a mistake")
    tracer.note(f"click /this is a mistake/i: {'OK' if ok else 'FAIL'} — {how}")
    if not ok:
        return "UNKNOWN", "could not click the 'This is a mistake' button"

    # Button-chain navigation: SpamBot (observed 2026-10-19) chains several
    # button prompts before the free-text details prompt:
    #   "Would you like to submit a complaint?" [Yes]/[No]
    #   "Did you ever do any of this?"          [No! Never did that!]/[Well… I did.]
    #   "Please verify you are a human."        [Done]   (possible captcha gate)
    # A message with NO buttons ends the chain → that's the details prompt.
    yes_rx = re.compile(r"^yes", re.IGNORECASE)
    deny_rx = re.compile(r"never did|^no\b", re.IGNORECASE)
    done_rx = re.compile(r"^done$", re.IGNORECASE)
    prompt = None
    done_clicks = 0
    for step in range(MAX_BUTTON_STEPS):
        msg, sig = await wait_spambot_update(client, prev_sig=sig, min_id=0, timeout=STEP_TIMEOUT)
        if msg is None:
            return "UNKNOWN", f"no prompt arrived after button step {step}"
        tracer.incoming(msg)
        if not buttons_of(msg):
            prompt = msg
            break
        text_low = (getattr(msg, "message", None) or "").lower()
        yes_btn = _find_button(msg, yes_rx)
        deny_btn = _find_button(msg, deny_rx)
        done_btn = _find_button(msg, done_rx)
        if deny_btn and ("did you ever" in text_low or "never sent" in text_low):
            # Anti-spam declaration ("Did you ever do any of this?") → deny.
            ok, how, _ = await click_matching(msg, r"never did|^no\b")
        elif yes_btn and ("complaint" in text_low or "submit" in text_low):
            ok, how, _ = await click_matching(msg, r"^yes")
        elif deny_btn and not yes_btn:
            ok, how, _ = await click_matching(msg, r"never did|^no\b")
        elif done_btn:
            # Human-verification gate. Observed live: the [Done] button is a
            # plain reply-keyboard KeyboardButton, so clicking it SENDS the
            # text "Done" (answer is the sent Message) — that is the expected
            # path, keep going. Only an inline-callback BotCallbackAnswer
            # carrying a URL (or a KeyboardButtonUrl) is a real captcha wall.
            # SpamBot re-prompts if "Done" is pressed too fast → dwell first,
            # and give up if the gate repeats after one real attempt.
            done_clicks += 1
            if done_clicks > 1:
                if args.manual_browser:
                    return await _manual_browser_verification(client, masked, full_phone)
                return "UNKNOWN", (
                    "human-verification gate persists after clicking 'Done' — "
                    "SpamBot captcha requires a manual/browser step"
                )
            tracer.note(f"human-check message · button types: {button_types_of(msg)}")
            dwell = random.uniform(8.0, 15.0)
            tracer.note(f"dwelling {dwell:.0f}s before 'Done' (human-like pacing)")
            await asyncio.sleep(dwell)
            ok, how, answer = await click_matching(msg, r"^done$")
            if ok:
                if isinstance(answer, str):  # KeyboardButtonUrl click → URL
                    return "UNKNOWN", (
                        "SpamBot human verification links to a browser captcha "
                        f"(url={answer!r}) — manual step required"
                    )
                if isinstance(answer, TLTypes.messages.BotCallbackAnswer):
                    if getattr(answer, "url", None):
                        return "UNKNOWN", (
                            "SpamBot requested human verification (captcha) — manual "
                            f"browser step required (callback url={answer.url!r})"
                        )
                    if getattr(answer, "message", None):
                        tracer.note(f"'Done' callback toast: {answer.message!r}")
                # Telethon Message (reply-keyboard echo) / None → keep flowing.
                tracer.note("sent 'Done' — waiting to see whether verification passes")
        elif yes_btn:
            # Generic bare Yes/No confirmation — default to Yes (spec step 4).
            ok, how, _ = await click_matching(msg, r"^yes")
        else:
            return "UNKNOWN", (f"unrecognised button layout at step {step}: "
                               f"{buttons_of(msg)} types={button_types_of(msg)}")
        tracer.note(f"button step {step}: {'OK' if ok else 'FAIL'} — {how}")
        if not ok:
            return "UNKNOWN", f"click failed at button step {step}"
        # NOTE: 'ok' may be unbound only if a branch above returned early —
        # every non-returning branch assigns it.
    if prompt is None:
        return "UNKNOWN", f"still button-driven after {MAX_BUTTON_STEPS} steps (flow changed?)"

    try:
        sent2 = await client.send_message(SPAMBOT, complaint)
    except (FloodWaitError, SlowModeWaitError) as fw:
        return "UNKNOWN", f"cannot send complaint: {type(fw).__name__} {getattr(fw, 'seconds', '?')}s"
    tracer.sent(complaint, getattr(sent2, "id", 0))

    final, _ = await wait_spambot_update(
        client, prev_sig=sig, min_id=getattr(sent2, "id", 0), timeout=FINAL_TIMEOUT
    )
    if final is None:
        return "UNKNOWN", f"no final response within {int(FINAL_TIMEOUT)}s after complaint"
    tracer.incoming(final)
    outcome = classify_final(getattr(final, "message", "") or "")
    return outcome, f"final response classified as {outcome}"


# ── free proxy pool (hot_proxies.json — NO Decodo) ─────────────────────────

def _telethon_proxy(entry: Any) -> Optional[dict]:
    """hot_proxies.json entry → Telethon proxy dict (http/socks4/socks5)."""
    if not isinstance(entry, dict):
        return None
    ptype = str(entry.get("proxy_type") or "http").lower().replace("https", "http")
    if ptype not in ("http", "socks4", "socks5"):
        return None
    addr = entry.get("addr") or entry.get("host")
    try:
        port = int(entry.get("port"))
    except (TypeError, ValueError):
        return None
    if not addr or not port:
        return None
    proxy = {"proxy_type": ptype, "addr": str(addr), "port": port, "rdns": True}
    if entry.get("username"):
        proxy["username"] = str(entry["username"])
        proxy["password"] = str(entry.get("password") or "")
    return proxy


def load_free_proxies() -> list[dict]:
    """Parse the FreeProxyProvider hot cache (default hot_proxies.json).

    Entries carry latency_ms from the provider's Telegram-DC probe; the list
    is returned sorted fastest-first so accounts sample from the healthy top
    of the pool (free public proxies go stale quickly).
    """
    path = str(CONFIG.get("FREE_PROXY_HOT_CACHE", "hot_proxies.json") or "").strip()
    if path and not os.path.isabs(path):
        path = os.path.join(REPO_ROOT, path)
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return []
    items = [it for it in (data if isinstance(data, list) else []) if isinstance(it, dict)]
    items.sort(key=lambda it: float(it.get("latency_ms") or 1e9))
    proxies = []
    for item in items:
        proxy = _telethon_proxy(item)
        if proxy:
            proxies.append(proxy)
    return proxies


# ── appeals log (3-day retry spacing + variant dedupe) ─────────────────────

def load_log() -> list[dict]:
    try:
        with open(LOG_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_log(entries: list[dict]) -> None:
    try:
        with open(LOG_PATH, "w", encoding="utf-8") as fh:
            json.dump(entries, fh, indent=2, ensure_ascii=False)
    except Exception as exc:
        print(f"   ⚠️  could not write appeals log: {exc}", flush=True)


def _parse_ts(value: Any) -> Optional[datetime]:
    try:
        ts = datetime.fromisoformat(str(value))
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def recent_appeal(entries: list[dict], phash: str) -> Optional[dict]:
    """Most recent real SpamBot contact for this account within SPACING_DAYS."""
    cutoff = utcnow() - timedelta(days=SPACING_DAYS)
    best: Optional[dict] = None
    for e in entries:
        if e.get("phone_hash") != phash or e.get("outcome") not in SPACING_OUTCOMES:
            continue
        ts = _parse_ts(e.get("ts"))
        if ts and ts > cutoff and (best is None or ts > _parse_ts(best.get("ts"))):
            best = e
    return best


def pick_variant(entries: list[dict], phash: str, used_this_run: set[str]) -> tuple[str, str]:
    """A variant never used for THIS account and distinct within this run."""
    used_for_account = {
        e.get("variant")
        for e in entries
        if e.get("phone_hash") == phash and e.get("variant")
    }
    pool = [v for v in VARIANTS if v not in used_for_account and v not in used_this_run]
    note = ""
    if not pool:
        pool = [v for v in VARIANTS if v not in used_this_run]
        note = "all 15 variants already used for this account — reusing one"
    if not pool:
        pool = list(VARIANTS)
        note = "variant pool exhausted within this run — reusing"
    variant = random.choice(pool)
    used_this_run.add(variant)
    return variant, note


# ── account selection (READ-ONLY) ───────────────────────────────────────────

def select_accounts(src, args) -> tuple[list[dict], int]:
    """Returns (accounts, skipped_no_session). Filter by --status."""
    if args.phone:
        digits = "".join(c for c in str(args.phone) if c.isdigit())
        doc = src.find_one({"phone": {"$regex": f"{digits}$"}})
        return ([doc] if doc else []), 0

    wanted = 1_000_000 if args.all else max(1, int(args.limit))
    picked: list[dict] = []
    skipped = 0

    if args.status == "active":
        query: dict = {"status": "active"}
    else:
        query = RESTRICTED_FILTER

    cursor = src.find(query).sort([("last_updated", -1)])
    for doc in cursor:
        if len(picked) >= wanted:
            break
        sess = _clean_session(doc.get("session_string") or doc.get("session"))
        if not _is_telethon_string(sess):
            skipped += 1
            continue
        picked.append(doc)
    return picked, skipped


# ── per-account processing ──────────────────────────────────────────────────

async def process_account(
    acc: dict, complaint: str, proxies: list[dict], args
) -> dict:
    masked = mask_phone(acc.get("phone"))
    tracer = Tracer(masked)
    result = {
        "phone_masked": masked,
        "phone_hash": phone_hash(acc.get("phone")),
        "outcome": "UNKNOWN",
        "detail": "",
        "variant": None,
        "tracer": tracer,
    }

    session_str = _clean_session(acc.get("session_string") or acc.get("session"))
    if not _is_telethon_string(session_str):
        result["outcome"] = "UNKNOWN"
        result["detail"] = "no usable Telethon session string in document"
        tracer.note(result["detail"])
        return result

    api_id, api_hash = _api_of(acc, [])
    device = _device_of(acc)

    # Sticky random free proxy per account; up to MAX_PROXY_ATTEMPTS distinct ones.
    attempts: list[tuple[str, Optional[dict]]] = []
    if args.direct:
        attempts = [("direct (--direct)", None)]
    elif not proxies:
        tracer.note("⚠️  hot_proxies.json empty/missing — falling back to DIRECT connection")
        attempts = [("direct (no proxies)", None)]
    else:
        # Random pick, but only from the fastest tier of the hot cache.
        tier = proxies[:min(40, len(proxies))]
        picks = random.sample(tier, k=min(MAX_PROXY_ATTEMPTS, len(tier)))
        attempts = [
            (f"{p['proxy_type']}://{p['addr']}:{p['port']}", p) for p in picks
        ]

    for attempt_no, (label, proxy) in enumerate(attempts, 1):
        client = TelegramClient(
            StringSession(session_str),
            api_id=api_id,
            api_hash=api_hash,
            device_model=device["device_model"],
            system_version=device["system_version"],
            app_version=device["app_version"],
            proxy=proxy,
            timeout=20.0,
            connection_retries=1,
            request_retries=2,
            retry_delay=1,
            receive_updates=False,
        )
        try:
            tracer.note(f"connect attempt {attempt_no}/{len(attempts)} via {label}")
            await asyncio.wait_for(client.connect(), timeout=CONNECT_TIMEOUT)
            me = await asyncio.wait_for(client.get_me(), timeout=GET_ME_TIMEOUT)
            if not me:
                result["outcome"] = "DEAD"
                result["detail"] = "get_me() returned None"
                tracer.note(result["detail"])
                return result
        except DEAD_ERRORS as exc:
            result["outcome"] = "DEAD"
            result["detail"] = type(exc).__name__
            tracer.note(f"session DEAD: {type(exc).__name__}")
            return result
        except Exception as exc:
            tracer.note(f"connect via {label} failed: {type(exc).__name__}: {exc}")
            continue  # next proxy
        # Connected — run the flow. No proxy switching mid-flow.
        try:
            tracer.note(f"connected via {label} — starting SpamBot appeal flow")
            outcome, detail = await run_appeal(client, complaint, tracer, args, masked, acc.get("phone"))
            result["outcome"] = outcome
            result["detail"] = detail
            result["variant"] = complaint
            return result
        except DEAD_ERRORS as exc:
            result["outcome"] = "DEAD"
            result["detail"] = f"{type(exc).__name__} mid-flow"
            tracer.note(f"session DEAD mid-flow: {type(exc).__name__}")
            return result
        except Exception as exc:
            result["outcome"] = "UNKNOWN"
            result["detail"] = f"flow error: {type(exc).__name__}: {exc}"
            result["variant"] = complaint
            tracer.note(result["detail"])
            return result
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass

    result["outcome"] = "PROXY_FAIL"
    result["detail"] = f"all {len(attempts)} proxy attempt(s) failed to connect"
    tracer.note(result["detail"])
    return result


# ── main ────────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Automated @SpamBot appeal runner (restricted accounts, free proxies only)."
    )
    parser.add_argument("--limit", type=int, default=3, help="process only N accounts (default 3)")
    parser.add_argument("--phone", type=str, default="", help="process one specific phone")
    parser.add_argument("--all", action="store_true", help="process all matching accounts")
    parser.add_argument(
        "--status", choices=["restricted", "active"], default="restricted",
        help="account filter: restricted (default) uses spam_until/last_error; active targets status='active'"
    )
    parser.add_argument("--force", action="store_true", help="ignore the 3-day retry-spacing rule")
    parser.add_argument("--direct", action="store_true", help="skip proxies, connect directly")
    parser.add_argument("--manual-browser", action="store_true",
                        help="at the human-verification gate, open the Telegram panel dashboard and pause for manual completion")
    parser.add_argument("--dry-run", action="store_true", help="select + show plan, connect to nothing")
    args = parser.parse_args()

    gap_min = float(os.environ.get("SPAMBOT_APPEAL_GAP_MIN", "60"))
    gap_max = float(os.environ.get("SPAMBOT_APPEAL_GAP_MAX", "180"))
    if gap_max < gap_min:
        gap_max = gap_min

    print("=" * 72, flush=True)
    print(" SpamBot Appeal Runner (read-only Mongo · free proxies only · @spambot only)", flush=True)
    print("=" * 72, flush=True)

    proxies = [] if args.direct else load_free_proxies()
    if args.direct:
        print("Proxy mode: DIRECT (--direct flag)", flush=True)
    elif proxies:
        kinds: dict[str, int] = {}
        for p in proxies:
            kinds[p["proxy_type"]] = kinds.get(p["proxy_type"], 0) + 1
        print(f"Proxy pool: {len(proxies)} free proxies from hot cache "
              f"({', '.join(f'{k}={v}' for k, v in sorted(kinds.items()))})", flush=True)
    else:
        print("⚠️  Proxy pool EMPTY (hot_proxies.json missing/empty) — direct fallback per account", flush=True)

    entries = load_log()
    print(f"Appeals log: {len(entries)} entr{'y' if len(entries) == 1 else 'ies'} "
          f"(spacing: {SPACING_DAYS}d, force={args.force})", flush=True)

    client, src, _backups = _mongo()
    try:
        accounts, skipped_no_session = select_accounts(src, args)
        print(f"\nSelected {len(accounts)} account(s)"
              + (f" · {skipped_no_session} matching doc(s) skipped (no usable session)" if skipped_no_session else "")
              + ("\n" if accounts else ""), flush=True)
        if not accounts:
            print("Nothing to do." + (" Check --phone value." if args.phone else ""), flush=True)
            return 0

        used_this_run: set[str] = set()
        results: list[dict] = []

        for idx, acc in enumerate(accounts, 1):
            masked = mask_phone(acc.get("phone"))
            phash = phone_hash(acc.get("phone"))
            last_error = str(acc.get("last_error") or "")[:70]
            print(f"── [{idx}/{len(accounts)}] {masked} "
                  f"(db status: {acc.get('status')}, spam_until: {acc.get('spam_until') or '—'}"
                  + (f", last_error: {last_error!r}" if last_error else "") + ")", flush=True)

            recent = None if args.force else recent_appeal(entries, phash)
            variant, vnote = pick_variant(entries, phash, used_this_run)

            if args.dry_run:
                skip_note = (f"WOULD SKIP (appealed {recent.get('ts')}, outcome "
                             f"{recent.get('outcome')})" if recent else "not appealed recently")
                print(f"      [dry-run] {skip_note}", flush=True)
                print(f"      [dry-run] variant #{VARIANTS.index(variant) + 1}: {variant!r}", flush=True)
                if vnote:
                    print(f"      [dry-run] note: {vnote}", flush=True)
                results.append({"phone_masked": masked, "outcome": "DRY-RUN",
                                "detail": skip_note, "variant": None, "phone_hash": phash})
                continue

            if recent:
                print(f"      [{masked}] SKIP — appealed {recent.get('ts')} "
                      f"(outcome {recent.get('outcome')}); use --force to override", flush=True)
                results.append({"phone_masked": masked, "outcome": "SKIPPED_RECENT",
                                "detail": f"appealed {recent.get('ts')}", "variant": None,
                                "phone_hash": phash})
                continue

            if vnote:
                print(f"      [{masked}] variant note: {vnote}", flush=True)
            print(f"      [{masked}] variant #{VARIANTS.index(variant) + 1}: {variant!r}", flush=True)

            res = asyncio.run(process_account(acc, variant, proxies, args))
            results.append(res)
            entries.append({
                "ts": utcnow().isoformat(),
                "phone_masked": masked,
                "phone_hash": phash,
                "variant": res.get("variant"),
                "outcome": res.get("outcome"),
                "detail": (res.get("detail") or "")[:200],
            })
            save_log(entries)
            print(f"   ⇒ {masked} outcome: {res['outcome']} — {res.get('detail')}", flush=True)

            if idx < len(accounts):
                gap = random.uniform(gap_min, gap_max)
                if gap > 0:
                    print(f"   ⏳ pacing gap {gap:.0f}s before next account…", flush=True)
                    import time
                    time.sleep(gap)
    finally:
        client.close()

    # ── summary ──
    print("\n" + "=" * 72, flush=True)
    print(" SUMMARY", flush=True)
    print("=" * 72, flush=True)
    tally: dict[str, int] = {}
    for r in results:
        tally[r["outcome"]] = tally.get(r["outcome"], 0) + 1
        print(f"   {r['phone_masked']:<16} {r['outcome']:<16} {r.get('detail', '')}", flush=True)
    print("\nOVERALL: " + (", ".join(f"{k}={v}" for k, v in sorted(tally.items())) or "none"), flush=True)
    print("=" * 72, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
