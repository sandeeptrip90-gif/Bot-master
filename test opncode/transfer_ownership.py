#!/usr/bin/env python3
"""
TEMPORARY automation: transfer ownership of every "owner of group" from the
audit list to +919320727524.

Modes:
  python transfer_ownership.py --mode test   # 2 groups only (default)
  python transfer_ownership.py --mode all    # all unique owner groups

Progress is written to transfer_progress.json for transfer_dashboard.html.
No password or session string is ever printed or written to the progress file.
"""
import argparse
import asyncio
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

from dotenv import load_dotenv
from pymongo import MongoClient
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import FloodWaitError, UserAlreadyParticipantError
from telethon.password import compute_check
from telethon.tl.functions.account import GetPasswordRequest
from telethon.tl.functions.auth import CheckPasswordRequest
from telethon.tl.functions.channels import EditAdminRequest, GetParticipantRequest
from telethon.tl.functions.contacts import ImportContactsRequest
from telethon.tl.functions.messages import (
    EditChatAdminRequest, EditChatCreatorRequest, ExportChatInviteRequest,
)
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest
from telethon.tl.types import (
    ChatAdminRights, InputCheckPasswordEmpty, InputPhoneContact,
    ChatParticipantCreator,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

load_dotenv()
BASE = Path(__file__).resolve().parent
PROGRESS = BASE / "transfer_progress.json"
LOG = BASE / "transfer_log.jsonl"
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
TARGET = "919320727524"
TARGET_PHONE = "+" + TARGET
NEW_2FA_PASSWORD = "2580"
# Accounts whose existing 2FA password is not in the DB and is not 2580.
UNKNOWN_PASSWORD_PHONES = {"919198168397", "919735397175"}
OWNER_ADMIN_RANK = "Owner Transfer"
COOLDOWN_FILE = BASE / "transfer_cooldown.json"
RUNTIME_SECRETS = BASE / "twofa_runtime.json"
SETUP_LOG = BASE / "twofa_setup.json"
REVERT_LOG = BASE / "twofa_revert.json"

FULL_RIGHTS = ChatAdminRights(
    change_info=True, post_messages=True, edit_messages=True,
    delete_messages=True, ban_users=True, invite_users=True,
    pin_messages=True, add_admins=True, manage_call=True,
    other=True, manage_topics=True, post_stories=True,
    edit_stories=True, delete_stories=True,
)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def norm_phone(p):
    p = str(p or "").strip().lstrip("+")
    if p.startswith("0") and len(p) == 11:
        return "91" + p[1:]
    return p if len(p) == 10 else p


class Progress:
    def __init__(self, mode):
        self.data = {
            "started": now(), "finished": None, "mode": mode,
            "retry_after": None,
            "total": 0, "done": 0, "ok": 0, "failed": 0, "skipped": 0,
            "groups": [],
        }

    def add(self, group):
        self.data["groups"].append(group)
        self.data["total"] = len(self.data["groups"])
        self.save()

    def update(self, chat_id, **kw):
        for g in self.data["groups"]:
            if str(g["chat_id"]) == str(chat_id):
                g.update(kw)
                g["updated"] = now()
                break
        self.save()

    def bump(self, field):
        self.data[field] = self.data.get(field, 0) + 1
        self.save()

    def save(self):
        tmp = PROGRESS.with_suffix(".json.tmp")
        payload = json.dumps(self.data, ensure_ascii=False, indent=2)
        for attempt in range(5):
            try:
                tmp.write_text(payload, encoding="utf-8")
                os.replace(tmp, PROGRESS)
                return
            except PermissionError:
                time.sleep(0.2 * (attempt + 1))

    def finish(self):
        self.data["finished"] = now()
        self.save()


def log_event(event, **kw):
    with LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now(), "event": event, **kw}, ensure_ascii=False) + "\n")


def load_accounts_and_groups(mode):
    """Read the scrape/audit list and dedupe groups by chat_id."""
    db = MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=15000)["telegram_bot_db"]
    owners = {}
    for o in db["audit_accounts"].find(
        {"owned_groups": {"$gt": 0}},
        {"_id": 0, "phone": 1, "first_name": 1, "owned_group_links": 1},
    ):
        owners.setdefault(norm_phone(o.get("phone")), o)

    sessions = {}
    passwords = {}
    for d in db["source_accounts"].find(
        {}, {"_id": 0, "phone": 1, "session_string": 1, "session": 1,
             "status": 1, "2fa_password": 1, "password_2fa": 1}
    ):
        ph = norm_phone(d.get("phone"))
        sessions[ph] = d
        p2 = d.get("2fa_password") or d.get("password_2fa")
        if p2:
            passwords[ph] = str(p2)

    # Passwords set by --setup are kept locally and take precedence for the
    # accounts whose 2FA was just enabled (DB still has no value for them).
    if RUNTIME_SECRETS.exists():
        try:
            passwords.update(json.loads(RUNTIME_SECRETS.read_text(encoding="utf-8")))
        except Exception:
            pass

    groups = []
    seen = set()
    for phone, doc in owners.items():
        for link in doc.get("owned_group_links") or []:
            cid = link.get("chat_id")
            if not cid or str(cid) in seen:
                continue
            seen.add(str(cid))
            groups.append({
                "chat_id": cid,
                "title": link.get("title") or str(cid),
                "link": link.get("link"),
                "username": link.get("username"),
                "owner_phone": phone,
                "owner_name": doc.get("first_name"),
                "has_2fa_password": phone in passwords,
            })

    if mode == "test":
        # One 2FA-enabled group (Raj, stored password works) and one no-2FA group.
        wanted = {-5179302841, -871249563}  # Kkikkm (Vilas) + G (Raj)
        groups = [g for g in groups if int(g["chat_id"]) in wanted]
    if mode == "all":
        # Skipped per user: their 2FA password is unavailable, so transfer is blocked.
        groups = [g for g in groups if g["owner_phone"] not in UNKNOWN_PASSWORD_PHONES]
    db.client.close()
    return groups, sessions, passwords


async def setup_2fa(sessions):
    """Enable Telegram cloud password on every owner account that lacks one."""
    results = []
    runtime = {}
    if RUNTIME_SECRETS.exists():
        try:
            runtime = json.loads(RUNTIME_SECRETS.read_text(encoding="utf-8"))
        except Exception:
            runtime = {}
    for phone, doc in sessions.items():
        sess = doc.get("session_string") or doc.get("session")
        if not sess:
            continue
        row = {"phone": phone, "result": "", "error": ""}
        client = TelegramClient(StringSession(sess), API_ID, API_HASH)
        try:
            await asyncio.wait_for(client.connect(), timeout=25)
            pw = await client(GetPasswordRequest())
            if getattr(pw, "has_password", False):
                # Verify whether the shared password also unlocks this account.
                try:
                    await client(CheckPasswordRequest(compute_check(pw, NEW_2FA_PASSWORD)))
                    runtime[phone] = NEW_2FA_PASSWORD
                    row["result"] = "already_enabled_shared_password_ok"
                except Exception:
                    row["result"] = "already_enabled_password_unknown"
            else:
                # May take minutes: Telegram generates new SRP primes.
                await client.edit_2fa(new_password=NEW_2FA_PASSWORD, hint="owner")
                check = await client(GetPasswordRequest())
                if not getattr(check, "has_password", False):
                    raise RuntimeError("password was not accepted")
                runtime[phone] = NEW_2FA_PASSWORD
                row["result"] = "password_set"
        except Exception as e:
            row["error"] = f"{type(e).__name__}: {str(e)[:160]}"
            row["result"] = "failed"
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
        results.append(row)
        print(json.dumps(row), flush=True)
        log_event("setup_2fa", **row)
    RUNTIME_SECRETS.write_text(json.dumps(runtime, ensure_ascii=False, indent=2), encoding="utf-8")
    SETUP_LOG.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    new_retry = (datetime.now(timezone.utc) + timedelta(hours=24, minutes=10)).isoformat(timespec="seconds")
    retry_after = new_retry
    if COOLDOWN_FILE.exists():
        try:
            old_retry = json.loads(COOLDOWN_FILE.read_text(encoding="utf-8")).get("retry_after")
            if old_retry and datetime.fromisoformat(old_retry) > datetime.fromisoformat(retry_after):
                retry_after = old_retry
        except Exception:
            pass
    COOLDOWN_FILE.write_text(json.dumps({
        "set_at": now(), "retry_after": retry_after,
        "password": NEW_2FA_PASSWORD,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"2FA setup done. Transfers allowed after {retry_after}")
    return retry_after


async def revert_nonowner_2fa(sessions, owner_phones):
    """Remove the 2FA password we added to accounts that are not group owners."""
    runtime = {}
    if RUNTIME_SECRETS.exists():
        try:
            runtime = json.loads(RUNTIME_SECRETS.read_text(encoding="utf-8"))
        except Exception:
            runtime = {}
    results = []
    for phone in list(runtime):
        if phone in owner_phones:
            continue
        doc = sessions.get(phone)
        if not doc or not (doc.get("session_string") or doc.get("session")):
            continue
        row = {"phone": phone, "result": "", "error": ""}
        client = TelegramClient(StringSession(doc.get("session_string") or doc.get("session")), API_ID, API_HASH)
        try:
            await asyncio.wait_for(client.connect(), timeout=25)
            pw = await client(GetPasswordRequest())
            if not getattr(pw, "has_password", False):
                row["result"] = "no_password_already"
            else:
                # Only remove a password we know is ours.
                await client(CheckPasswordRequest(compute_check(pw, NEW_2FA_PASSWORD)))
                await client.edit_2fa(current_password=NEW_2FA_PASSWORD)
                check = await client(GetPasswordRequest())
                if getattr(check, "has_password", False):
                    raise RuntimeError("password still present after removal")
                row["result"] = "removed"
                runtime.pop(phone, None)
        except Exception as e:
            row["error"] = f"{type(e).__name__}: {str(e)[:160]}"
            row["result"] = "failed"
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
        results.append(row)
        print(json.dumps(row), flush=True)
        log_event("revert_2fa", **row)
    RUNTIME_SECRETS.write_text(json.dumps(runtime, ensure_ascii=False, indent=2), encoding="utf-8")
    REVERT_LOG.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(dict(__import__("collections").Counter(r["result"] for r in results))))


async def connect_with_retry(client, attempts=4):
    """Connect with short backoff — transient network drops caused most failures."""
    last = None
    for i in range(attempts):
        try:
            await asyncio.wait_for(client.connect(), timeout=25)
            return
        except Exception as e:
            last = e
            if i < attempts - 1:
                await asyncio.sleep(2 * (i + 1))
    raise last


def error_kind(result):
    return str(result or "").split(":", 1)[0].strip()


async def resolve_input_contact(client, phone, label):
    """Import a phone as contact and return its InputUser (with access_hash)."""
    result = await client(ImportContactsRequest([
        InputPhoneContact(client_id=0, phone=phone, first_name=label, last_name="")
    ]))
    users = list(getattr(result, "users", []) or [])
    if not users:
        raise RuntimeError(f"could not resolve contact {phone}")
    return users[0]


async def join_target(target_client, owner_client, group, target_user):
    """Make sure the target account is a participant of the group."""
    entity = await owner_client.get_entity(group["chat_id"])
    try:
        await owner_client(GetParticipantRequest(entity, target_user))
        return "already_member"
    except Exception:
        pass

    link = group.get("link")
    if link and "/+" in str(link):
        token = str(link).split("+", 1)[1].rstrip("/")
        try:
            await target_client(ImportChatInviteRequest(token))
            return "joined_via_invite"
        except UserAlreadyParticipantError:
            return "already_member"
    if group.get("username"):
        try:
            await target_client(JoinChannelRequest(group["username"]))
            return "joined_via_username"
        except UserAlreadyParticipantError:
            return "already_member"
    try:
        exported = await owner_client(ExportChatInviteRequest(entity))
        token = getattr(exported, "link", "") or ""
        if "+joinchat/" in token:
            token = token.split("+joinchat/", 1)[1]
        elif "/+" in token:
            token = token.split("/+", 1)[1]
        if token:
            await target_client(ImportChatInviteRequest(token))
            return "joined_via_exported_invite"
    except UserAlreadyParticipantError:
        return "already_member"
    except Exception as e:
        # Joining is preferable but not always possible (old/deleted peers).
        # Continue to the transfer attempt rather than skipping the group.
        return f"join_failed_skipped:{type(e).__name__}"
    return "join_failed_skipped:no_route"


async def transfer_one(group, session_doc, password, target_client, progress):
    cid = str(group["chat_id"])
    owner_phone = group["owner_phone"]
    progress.update(cid, status="running", owner_phone=owner_phone,
                    owner_name=group.get("owner_name"), title=group.get("title"),
                    has_2fa_password=bool(password))
    owner_client = TelegramClient(
        StringSession(session_doc.get("session_string") or session_doc.get("session")),
        API_ID, API_HASH,
    )
    steps = {}
    try:
        await connect_with_retry(owner_client)
        me = await owner_client.get_me()
        progress.update(cid, step=f"connected owner {owner_phone}", me_id=me.id)

        # 1) mutual contacts (both sides) — Telegram rejects transfers to non-mutual contacts.
        owner_user = await resolve_input_contact(owner_client, TARGET_PHONE, "Target")
        await resolve_input_contact(target_client, "+91" + owner_phone, "Owner " + owner_phone)
        steps["contacts"] = "ok"

        # 2) target joins the group.
        steps["join"] = await join_target(target_client, owner_client, group, owner_user)
        progress.update(cid, step="target joined", steps=steps)

        # 3) promote target to admin (basic groups use the legacy messages method).
        entity = await owner_client.get_entity(group["chat_id"])
        if type(entity).__name__ == "Channel":
            await owner_client(EditAdminRequest(
                channel=entity, user_id=owner_user,
                admin_rights=FULL_RIGHTS, rank=OWNER_ADMIN_RANK,
            ))
            steps["admin"] = "full_rights"
        else:
            await owner_client(EditChatAdminRequest(
                chat_id=entity.id, user_id=owner_user, is_admin=True,
            ))
            steps["admin"] = "basic_group_admin"
        progress.update(cid, step="target promoted to admin", steps=steps)
        await asyncio.sleep(random.uniform(1.5, 3.0))

        # 4) transfer ownership (2FA SRP if available, otherwise empty password).
        if password:
            pw_info = await owner_client(GetPasswordRequest())
            srp = compute_check(pw_info, password)
            steps["password"] = "srp_from_db"
        else:
            srp = InputCheckPasswordEmpty()
            steps["password"] = "none_in_db"
        await owner_client(EditChatCreatorRequest(
            peer=await owner_client.get_entity(group["chat_id"]),
            user_id=owner_user, password=srp,
        ))
        steps["transfer"] = "accepted"
        progress.update(cid, step="transfer accepted, verifying", steps=steps)

        # 5) verify from both sides (the old owner and the new owner).
        await asyncio.sleep(2)
        entity = await owner_client.get_entity(group["chat_id"])
        target_entity = await target_client.get_entity(group["chat_id"])
        old_still_creator = bool(getattr(entity, "creator", False))
        target_is_creator = bool(getattr(target_entity, "creator", False))
        if old_still_creator or not target_is_creator:
            raise RuntimeError(
                f"verification failed: owner_creator={old_still_creator}, target_creator={target_is_creator}"
            )
        steps["verify"] = "ok"
        progress.update(cid, status="ok", result="ownership transferred", step="done", steps=steps)
        progress.bump("ok")
        log_event("ok", chat_id=cid, owner_phone=owner_phone)
    except FloodWaitError as e:
        wait = min(int(e.seconds) + 2, 3600)
        msg = f"FloodWait {wait}s"
        progress.update(cid, status="failed", result=msg, step="rate limited")
        progress.bump("failed")
        log_event("flood", chat_id=cid, seconds=wait)
        await asyncio.sleep(wait)
    except Exception as e:
        msg = f"{type(e).__name__}: {str(e)[:200]}"
        progress.update(cid, status="failed", result=msg, step="error", steps=steps)
        progress.bump("failed")
        log_event("failed", chat_id=cid, owner_phone=owner_phone, error=msg)
    finally:
        try:
            await owner_client.disconnect()
        except Exception:
            pass
        progress.bump("done")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["test", "all", "retry"], default="test")
    ap.add_argument("--setup", action="store_true", help="enable 2FA password on owner accounts")
    ap.add_argument("--revert-nonowners", action="store_true", help="remove 2FA from non-owner accounts we changed")
    ap.add_argument("--wait", action="store_true", help="wait for Telegram cooldown before transferring")
    ap.add_argument("--force", action="store_true", help="ignore cooldown and attempt transfers now")
    args = ap.parse_args()

    load_mode = "all" if args.mode == "retry" else args.mode
    groups, sessions, passwords = load_accounts_and_groups(load_mode)
    owner_phones = {g["owner_phone"] for g in groups}
    if args.setup:
        await setup_2fa({p: d for p, d in sessions.items() if p in owner_phones})
        return
    if args.revert_nonowners:
        await revert_nonowner_2fa(sessions, owner_phones)
        return

    progress = Progress(args.mode)
    if args.mode == "retry":
        old = json.loads(PROGRESS.read_text(encoding="utf-8"))
        progress.data = old
        for k in ("done", "ok", "failed", "skipped"):
            progress.data[k] = 0
        progress.data["finished"] = None
        progress.data["mode"] = "retry"
        progress.save()
        old_by_id = {str(g["chat_id"]): g for g in old.get("groups", [])}
        groups = [g for g in groups if (
            str(g["chat_id"]) in old_by_id
            and old_by_id[str(g["chat_id"])].get("status") == "failed"
            and (error_kind(old_by_id[str(g["chat_id"])].get("result")) == "ConnectionError"
                 or error_kind(old_by_id[str(g["chat_id"])].get("result")).startswith("FloodWait")
                 or error_kind(old_by_id[str(g["chat_id"])].get("result")) == "RuntimeError")
        )]
        retry_after = None
        print(f"Retrying {len(groups)} recoverable group(s)")
    else:
        if COOLDOWN_FILE.exists():
            progress.data["retry_after"] = json.loads(COOLDOWN_FILE.read_text(encoding="utf-8")).get("retry_after")
            progress.save()
        retry_after = progress.data.get("retry_after")
    # Resume support: keep groups already transferred in a previous run.
    if args.mode in ("all", "retry") and PROGRESS.exists():
        try:
            old = json.loads(PROGRESS.read_text(encoding="utf-8"))
            done_ids = {str(g["chat_id"]) for g in old.get("groups", []) if g.get("status") == "ok"}
        except Exception:
            done_ids = set()
    else:
        done_ids = set()

    if args.mode == "retry":
        done_ids = set()
    else:
        for g in groups:
            progress.add({
                "chat_id": g["chat_id"], "title": g["title"],
                "link": g.get("link"), "owner_phone": g["owner_phone"],
                "owner_name": g.get("owner_name"), "status": "queued",
                "step": "queued", "steps": {}, "result": "",
                "has_2fa_password": g["has_2fa_password"], "updated": now(),
            })
    if done_ids:
        for g in progress.data["groups"]:
            if str(g["chat_id"]) in done_ids:
                g.update({"status": "ok", "step": "done (previous run)", "result": "ownership transferred"})
                progress.bump("ok")
                progress.bump("done")
    print(f"Loaded {len(groups)} group(s) in {args.mode} mode. Progress -> {PROGRESS}")

    if retry_after and args.wait:
        while datetime.now(timezone.utc) < datetime.fromisoformat(retry_after):
            remaining = (datetime.fromisoformat(retry_after) - datetime.now(timezone.utc)).total_seconds()
            print(f"Waiting for Telegram cooldown: {int(remaining)}s left", flush=True)
            await asyncio.sleep(min(300, max(5, remaining)))
    elif retry_after and not args.force and datetime.now(timezone.utc) < datetime.fromisoformat(retry_after):
        raise SystemExit(f"Telegram cooldown active until {retry_after}; re-run with --wait or --force")

    target_session = sessions.get(TARGET)
    if not target_session:
        raise SystemExit(f"Target {TARGET} has no session in source_accounts")
    target_client = TelegramClient(
        StringSession(target_session.get("session_string") or target_session.get("session")),
        API_ID, API_HASH,
    )
    await connect_with_retry(target_client)
    try:
        me = await target_client.get_me()
        print(f"Target account: id={me.id}, name={me.first_name!r}")
        for i, g in enumerate(groups, 1):
            if g["owner_phone"] in UNKNOWN_PASSWORD_PHONES:
                progress.update(g["chat_id"], status="blocked", step="2FA password unknown",
                                result="Need the existing 2FA password for this account")
                progress.bump("skipped")
                progress.bump("done")
                continue
            doc = sessions.get(g["owner_phone"])
            if not doc or not (doc.get("session_string") or doc.get("session")):
                progress.update(g["chat_id"], status="skipped", result="no session", step="skipped")
                progress.bump("skipped")
                progress.bump("done")
                continue
            print(f"[{i}/{len(groups)}] {g['title']} <- {g['owner_phone']}")
            await transfer_one(g, doc, passwords.get(g["owner_phone"]), target_client, progress)
            # Flood limits: wait out the exact delay and retry once.
            current = next((x for x in progress.data["groups"] if str(x["chat_id"]) == str(g["chat_id"])), {})
            m = re.search(r"FloodWait\s+(\d+)s", str(current.get("result", "")))
            if m:
                wait_s = min(int(m.group(1)) + 5, 3600)
                print(f"  flood limit: waiting {wait_s}s then retrying", flush=True)
                await asyncio.sleep(wait_s)
                await transfer_one(g, doc, passwords.get(g["owner_phone"]), target_client, progress)
            await asyncio.sleep(random.uniform(2.0, 4.0))
    finally:
        await target_client.disconnect()
        progress.finish()
    print(json.dumps({k: progress.data[k] for k in ("total", "done", "ok", "failed", "skipped")}))


if __name__ == "__main__":
    asyncio.run(main())
