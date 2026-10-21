#!/usr/bin/env python3
"""Telegram Console workspaces on the web dashboard.

Mirrors the /start panel: Accounts, Extraction, Campaigns, Monitoring, Search, Analytics.
Engines are imported lazily from main_bot so this module can load with web_console.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field
from telethon.errors import FloodWaitError, SessionPasswordNeededError

from database import is_module_rest_active, is_spam_park_active

logger = logging.getLogger("WebConsoleSuite")


class PhoneBody(BaseModel):
    phone: str = ""


class LoginBody(BaseModel):
    phone: str = ""


class VerifyBody(BaseModel):
    phone: str = ""
    code: str = ""


class Verify2FABody(BaseModel):
    phone: str = ""
    password: str = ""


class ProxyBody(BaseModel):
    provider: str = "decodo"


class AuditorBody(BaseModel):
    paused: bool = False


class ScrapeBody(BaseModel):
    mode: str = "all"
    target: str = ""
    phone: str = ""


class AddMembersBody(BaseModel):
    target: str = ""
    workers: Optional[int] = Field(default=None, ge=1, le=200)
    directfall: bool = False


class VoiceBody(BaseModel):
    target: str = ""
    count: Optional[int] = Field(default=None, ge=1, le=200)


class DmBody(BaseModel):
    message: str = ""
    limit: int = Field(default=50, ge=1, le=5000)
    all_groups: bool = False
    group: str = ""
    target: str = ""


class ToggleBody(BaseModel):
    enabled: bool = False


class ProxyModuleBody(BaseModel):
    module: str = ""
    action: str = "decodo"


class FloodBody(BaseModel):
    target: str = ""


_web_live = {"on": False, "bar": "", "at": 0.0, "task": None}


def _ok(message: str, **extra) -> dict:
    return {"status": "success", "message": message, **extra}


def _err(reason: str, **extra) -> dict:
    return {"status": "error", "reason": str(reason)[:400], **extra}


def _mb():
    running = sys.modules.get("__main__")
    running_file = os.path.basename(str(getattr(running, "__file__", "") or "")).lower()
    if running_file == "main_bot.py" and hasattr(running, "proxy_lease_manager"):
        return running
    import main_bot as mb
    return mb


def _digits(phone: str) -> str:
    return "".join(c for c in str(phone or "") if c.isdigit())


def _otp_view(doc: Optional[dict]) -> Optional[dict]:
    if not doc:
        return None
    date = doc.get("date_received") or doc.get("timestamp")
    if hasattr(date, "isoformat"):
        date = date.isoformat()
    return {
        "sender": doc.get("sender") or "",
        "timestamp": doc.get("timestamp") or 0,
        "date_received": str(date or ""),
        "message": doc.get("message") or "message received",
    }


def _account_flags(acc: dict) -> dict:
    status = str(acc.get("status") or "pending").lower()
    spam = is_spam_park_active(acc)
    adder = is_module_rest_active(acc, "adder")
    dm = is_module_rest_active(acc, "dmsender")
    today = False
    stamp = acc.get("authenticated_at") or acc.get("timestamp") or acc.get("last_updated")
    start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    if isinstance(stamp, datetime):
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        today = stamp >= start
    return {
        "spam_bot": spam,
        "adder_spam": adder,
        "dm_spam": dm,
        "today": today,
        "pending": status in {"pending", "twofa_required"},
        "revoked": status in {"revoked", "banned", "deactivated", "invalid"},
    }


def _account_view(record: dict, mb) -> dict:
    flags = _account_flags(record)
    session = mb.safe_session_str(record) or ""
    return {
        "phone": _digits(record.get("phone")),
        "first_name": record.get("first_name") or "",
        "username": record.get("username") or "",
        "status": str(record.get("status") or "pending").lower(),
        "device_model": record.get("device_model") or "",
        "system_version": record.get("system_version") or "",
        "app_version": record.get("app_version") or "",
        "last_error": record.get("revocation_reason") or record.get("last_error") or "",
        "session_preview": (session[:25] + "...") if len(session) > 25 else session,
        **flags,
        "spam_block": mb.format_account_spam_block(record),
    }


async def _run_op(kind: str, target: str, coro) -> dict:
    from web_console import _operations, _register_task
    operation_id = uuid.uuid4().hex

    async def _wrapped():
        result = await coro
        if isinstance(result, dict):
            meta = _operations.get(operation_id, {})
            _operations[operation_id] = {**meta, **result}

    task = asyncio.create_task(_wrapped())
    _register_task(task, operation_id, {"type": kind, "target": target})
    return _ok("Started", operation_id=operation_id, type=kind, target=target, state="running")


def register_suite_routes(router: APIRouter) -> None:
    @router.get("/api/console/suite")
    async def suite_snapshot():
        mb = _mb()
        db = mb.db
        sessions = await db.get_all_suite_sessions()
        scraped = await db.count_scraped_data()
        provider = mb.selected_proxy_provider()
        progress = mb.selected_proxy_progress()
        health_on = await mb.GLOBAL.is_health_check_active()
        counts = {"active": 0, "spam": 0, "adder_spam": 0, "dm_spam": 0, "revoked": 0, "pending": 0}
        for acc in sessions:
            flags = _account_flags(acc)
            status = str(acc.get("status") or "").lower()
            if status == "active" and not flags["spam_bot"]:
                counts["active"] += 1
            if flags["spam_bot"]:
                counts["spam"] += 1
            if flags["adder_spam"]:
                counts["adder_spam"] += 1
            if flags["dm_spam"]:
                counts["dm_spam"] += 1
            if flags["revoked"]:
                counts["revoked"] += 1
            if flags["pending"]:
                counts["pending"] += 1
        routing = {}
        try:
            routing = mb.proxy_lease_manager.get_routing_summary()
        except Exception:
            pass
        free_manager = getattr(mb, "proxy_manager_free", None)
        free_progress = {}
        free_healthy = 0
        if free_manager is not None:
            free_healthy = len(getattr(free_manager, "working_proxies", []) or [])
            getter = getattr(free_manager, "get_testing_progress", None)
            if callable(getter):
                try:
                    free_progress = getter() or {}
                except Exception:
                    free_progress = {}
        return {
            "status": "success",
            "total_accounts": len(sessions),
            "counts": counts,
            "scraped": scraped,
            "engines": {
                "adder": bool(getattr(mb.adder_engine, "is_running", False)),
                "dm": bool(getattr(mb.dm_engine, "is_running", False)),
                "voice": bool(getattr(mb.voice_engine, "is_running", False)),
            },
            "auditor": "active" if health_on else "paused",
            "auditor_on": health_on,
            "live_on": bool(_web_live.get("on")),
            "live_bar": _web_live.get("bar") or "",
            "proxy": {
                "provider": provider,
                "healthy": mb.get_proxy_count(),
                "progress": progress,
                "routing": routing,
                "free": {
                    "healthy": free_healthy,
                    "progress": free_progress,
                },
            },
            "worker": mb.CONFIG.get("WORKER_NODE_ID", "worker_01"),
        }

    @router.post("/api/console/login")
    async def suite_login(body: LoginBody):
        mb = _mb()
        phone = mb.clean_phone_input(body.phone)
        db_phone = mb.normalize_phone(phone)
        if not db_phone:
            return _err("Enter a phone number")
        owner = f"login:{db_phone}"
        reserved = await mb.session_manager.reserve_login(db_phone, owner)
        if not reserved:
            return _err("This number is already in use by another module")
        try:
            result = await mb.shared_login_process(phone, owner)
            await mb.session_manager.set_login_stage(db_phone, owner, mb.SessionLifecycleState.OTP_WAITING)
            await mb.GLOBAL.set_auth_state(db_phone, mb.AuthState(
                client=result["client"],
                phone_code_hash=result["code_hash"],
                device=result["device"],
            ))
            return _ok(
                "OTP sent. Enter the code from Telegram.",
                phone=db_phone,
                stage="otp",
                device=(result.get("device") or {}).get("device_model"),
            )
        except asyncio.TimeoutError:
            await mb.session_manager.release_login(db_phone, owner)
            return _err("Telegram timed out while sending the login code")
        except FloodWaitError as exc:
            await mb.session_manager.release_login(db_phone, owner)
            return _err(f"Flood wait {exc.seconds}s")
        except Exception as exc:
            await mb.session_manager.release_login(db_phone, owner)
            logger.exception("Web login failed")
            return _err(str(exc)[:240])

    @router.post("/api/console/verify")
    async def suite_verify(body: VerifyBody):
        mb = _mb()
        db_phone = mb.normalize_phone(mb.clean_phone_input(body.phone))
        code = str(body.code or "").strip()
        if not db_phone or not code:
            return _err("Phone and code are required")
        owner = f"login:{db_phone}"
        state = await mb.GLOBAL.get_auth_state(db_phone)
        client = state.client if state else None
        code_hash = state.phone_code_hash if state else None
        device = state.device if state else None
        if not client or not code_hash:
            return _err("Start login first")
        try:
            await client.sign_in(phone=mb.clean_phone_input(body.phone), code=code, phone_code_hash=code_hash)
            session_str = client.session.save()
            mb.db.update_session_status(db_phone, mb.AccountStatus.ACTIVE.value, session_str=session_str)
            if hasattr(mb.db, "save_authorized_session"):
                mb.db.save_authorized_session(db_phone, session_str, mb.AccountStatus.ACTIVE, device, two_fa_password=None)
            mb.ensure_otp_listener(client, db_phone)
            await mb.fetch_past_otps(client, db_phone)
            await mb.GLOBAL.pop_auth_state(db_phone)
            await mb.session_manager.release_login(db_phone, owner)
            return _ok("Login complete", phone=db_phone, stage="active")
        except SessionPasswordNeededError:
            await mb.session_manager.set_login_stage(db_phone, owner, mb.SessionLifecycleState.TWOFA_WAITING)
            await mb.GLOBAL.set_auth_state(db_phone, mb.AuthState(client=client, phone_code_hash=code_hash, device=device))
            return _ok("Two-factor password required", phone=db_phone, stage="2fa")
        except Exception as exc:
            await mb.GLOBAL.pop_auth_state(db_phone)
            await mb.session_manager.release_login(db_phone, owner)
            return _err(str(exc)[:240])

    @router.post("/api/console/verify-2fa")
    async def suite_verify_2fa(body: Verify2FABody):
        mb = _mb()
        db_phone = mb.normalize_phone(mb.clean_phone_input(body.phone))
        password = str(body.password or "").strip()
        if not db_phone or not password:
            return _err("Phone and password are required")
        owner = f"login:{db_phone}"
        state = await mb.GLOBAL.get_auth_state(db_phone)
        client = state.client if state else None
        device = state.device if state else None
        if not client:
            return _err("Start login first")
        try:
            await client.sign_in(password=password)
            session_str = client.session.save()
            mb.db.update_session_status(db_phone, mb.AccountStatus.ACTIVE.value, session_str=session_str)
            if hasattr(mb.db, "save_authorized_session"):
                mb.db.save_authorized_session(db_phone, session_str, mb.AccountStatus.ACTIVE, device, two_fa_password=None)
            mb.ensure_otp_listener(client, db_phone)
            await mb.fetch_past_otps(client, db_phone)
            await mb.GLOBAL.pop_auth_state(db_phone)
            await mb.session_manager.release_login(db_phone, owner)
            return _ok("Login complete", phone=db_phone, stage="active")
        except Exception as exc:
            await mb.GLOBAL.pop_auth_state(db_phone)
            await mb.session_manager.release_login(db_phone, owner)
            return _err(str(exc)[:240])

    @router.post("/api/console/reload-accounts")
    async def suite_reload():
        mb = _mb()
        result = await mb.db.reload_local_accounts(event=None)
        return _ok(
            "Reload finished",
            migrated=result.get("migrated", 0),
            failed=result.get("failed", 0),
            skipped=result.get("skipped", 0),
            staged=result.get("staged", 0),
            errors=result.get("errors", [])[:40],
        )

    @router.post("/api/console/clean-banned")
    async def suite_clean():
        mb = _mb()
        result = await mb.voice_engine.clean_banned_accounts_handler()
        return _ok(
            "Cleanup finished",
            processed=result.get("processed", 0),
            active=result.get("active", 0),
            failed=result.get("failed", 0),
            skipped=result.get("skipped", 0),
            errors=result.get("errors", [])[:40],
        )

    @router.post("/api/console/health-scan")
    async def suite_health_scan(limit: int = Query(0, ge=0, le=500)):
        mb = _mb()
        stats = await mb.execute_health_scan(limit=limit or None)
        return _ok(mb.format_health_scan_report(stats), **stats)

    @router.post("/api/console/shuffle-devices")
    async def suite_shuffle():
        mb = _mb()
        updated = await mb.db.shuffle_account_device_profiles_async()
        return _ok(f"{updated} device profiles shuffled", updated=updated)

    @router.post("/api/console/use-proxy")
    async def suite_use_proxy(body: ProxyBody):
        mb = _mb()
        provider = str(body.provider or "").lower()
        if provider not in {"free", "decodo"}:
            return _err("Use free or decodo")
        mb.proxy_lease_manager.default_provider = provider
        try:
            await mb.db.set_setting_async("proxy_default_provider", provider)
            await mb.proxy_lease_manager._persist_module_overrides()
        except Exception:
            pass
        return _ok(f"Proxy provider set to {provider}", provider=provider)

    @router.post("/api/console/auditor")
    async def suite_auditor(body: AuditorBody):
        mb = _mb()
        if body.paused:
            await mb.GLOBAL.set_health_check(False)
            mb.stop_auditor()
            return _ok("Auditor paused", auditor="paused")
        await mb.GLOBAL.set_health_check(True)
        mb.start_auditor()
        return _ok("Auditor resumed", auditor="active")

    @router.post("/api/console/scan-proxies")
    async def suite_scan_proxies():
        mb = _mb()
        manager = mb.selected_proxy_manager()
        if hasattr(manager, "start_background_testing"):
            manager.start_background_testing()
        return _ok(
            "Proxy scan started",
            provider=mb.selected_proxy_provider(),
            healthy=mb.get_proxy_count(),
            progress=mb.selected_proxy_progress(),
        )

    @router.post("/api/console/refresh-free-proxies")
    async def suite_refresh_free_proxies():
        mb = _mb()
        manager = getattr(mb, "proxy_manager_free", None)
        provider = getattr(manager, "provider", None)
        starter = getattr(provider, "request_refresh", None)
        if manager is None or not callable(starter):
            return _err("Free proxy pool is not available")
        progress = await asyncio.to_thread(starter)
        healthy = len(getattr(manager, "working_proxies", []) or [])
        return _ok(
            "Free proxy refresh already running" if progress.get("already_running") else "Free proxy refresh started",
            healthy=healthy,
            progress=progress,
            already_running=bool(progress.get("already_running")),
        )

    @router.get("/api/console/free-proxy-progress")
    async def suite_free_proxy_progress():
        mb = _mb()
        manager = getattr(mb, "proxy_manager_free", None)
        if manager is None:
            return _err("Free proxy pool is not available")
        getter = getattr(manager, "get_testing_progress", None)
        progress = getter() if callable(getter) else {}
        healthy = len(getattr(manager, "working_proxies", []) or [])
        return _ok("Free proxy progress", healthy=healthy, progress=progress or {})

    @router.get("/api/console/otp/{phone}")
    async def suite_otp(phone: str):
        mb = _mb()
        db_phone = mb.normalize_phone(mb.clean_phone_input(phone))
        latest = mb.db.get_latest_otp(db_phone)
        if not latest:
            return _err("No OTP on file for this number")
        return _ok("Latest OTP", phone=db_phone, otp=_otp_view(latest))

    @router.get("/api/console/otp-wait/{phone}")
    async def suite_otp_wait(phone: str, duration: int = Query(60, ge=5, le=180)):
        mb = _mb()
        db_phone = mb.normalize_phone(mb.clean_phone_input(phone))
        initial = mb.db.get_latest_otp(db_phone)
        initial_ts = initial.get("timestamp", 0) if initial else 0
        deadline = time.time() + duration
        while time.time() < deadline:
            await asyncio.sleep(3)
            current = mb.db.get_latest_otp(db_phone)
            if current and current.get("timestamp", 0) > initial_ts:
                return _ok("New OTP", phone=db_phone, otp=_otp_view(current))
        return _err("No new OTP in that window", phone=db_phone)

    @router.post("/api/console/scrape")
    async def suite_scrape(body: ScrapeBody):
        mb = _mb()
        mode = str(body.mode or "all").lower()
        target = str(body.target or "").strip().strip("<>\"'")
        if not target:
            return _err("Enter a group link or id")
        titles = {
            "all": "Global scrape",
            "24h": "24h active scrape",
            "weekly": "Weekly scrape",
            "hidden": "Hidden scrape",
            "voicechat": "Voice chat scrape",
            "specific_phone": "Single-account scrape",
            "group_id": "Group-id scrape",
        }
        label = titles.get(mode, "Scrape")
        if mode == "group_id":
            mode = "all"
        selected = None
        if mode == "specific_phone":
            phone = mb.normalize_phone(mb.clean_phone_input(body.phone))
            record = mb.db.get_session_by_phone(phone)
            if not record or not mb.safe_session_str(record):
                return _err("That account is not active")
            selected = dict(record)
            selected["phone"] = phone
            selected["session"] = mb.safe_session_str(record)
            selected["session_string"] = selected["session"]
        else:
            pool = await mb.db.get_active_target_sessions()
            if not pool:
                return _err("No active sessions")
            import random
            selected = random.choice(pool)

        async def _job():
            if mode == "hidden":
                count = await mb.scraper_engine.scrape_hidden_matrix(selected, target)
            elif mode == "voicechat":
                count = await mb.scraper_engine.scrape_voicechat_matrix(selected, target)
            else:
                scrape_mode = "all" if mode == "specific_phone" else mode
                count = await mb.scraper_engine.scrape_standard_pool(selected, target, scrape_mode)
            return {"extracted": count, "phone": selected.get("phone")}

        return await _run_op("scrape", f"{label}: {target}", _job())

    @router.post("/api/console/clear-scraped")
    async def suite_clear_scraped():
        mb = _mb()
        total = await mb.db.count_scraped_data()
        await mb.db.clear_scraped_data()
        return _ok(f"Cleared {total} scraped profiles", cleared=total)

    @router.post("/api/console/contact-scrape")
    async def suite_contact_scrape(body: PhoneBody):
        mb = _mb()
        db_phone = mb.normalize_phone(mb.clean_phone_input(body.phone))
        record = mb.db.get_session_by_phone(db_phone)
        if not record or not mb.safe_session_str(record):
            return _err("Account not found")
        from telethon.tl.functions.contacts import GetContactsRequest
        from web_console import managed_web_session
        async with managed_web_session(db_phone) as (client, _):
            result = await client(GetContactsRequest(hash=0))
            rows = []
            for contact in result.users:
                if getattr(contact, "deleted", False):
                    continue
                name = f"{contact.first_name or ''} {contact.last_name or ''}".strip() or "No Name"
                rows.append({"name": name, "phone": str(contact.phone or ""), "username": contact.username or "", "id": str(contact.id)})
        return _ok(f"{len(rows)} contacts", contacts=rows[:500], total=len(rows), phone=db_phone)

    @router.post("/api/console/add-members")
    async def suite_add_members(body: AddMembersBody):
        mb = _mb()
        if mb.adder_engine.is_running:
            return _err("Member adder is already running")
        target = str(body.target or "").strip().strip("<>\"'")
        if not target:
            return _err("Enter a group link")

        async def _job():
            state = mb.AdderState(
                total_target=0,
                max_workers=body.workers or int(mb.CONFIG.get("ADDER_MAX_WORKER_SESSIONS", 90)),
            )
            async def _cb(_text):
                return None
            kwargs = {
                "target_group_link": target,
                "update_callback": _cb,
                "adder_state": state,
                "requested_workers": body.workers,
            }
            if body.directfall:
                kwargs["direct_fall"] = True
            try:
                await mb.adder_engine.execute_adding_pipeline(**kwargs)
            except TypeError:
                kwargs.pop("direct_fall", None)
                await mb.adder_engine.execute_adding_pipeline(**kwargs)

        return await _run_op("adder", target, _job())

    @router.post("/api/console/halt-adder")
    async def suite_halt_adder():
        mb = _mb()
        if not mb.adder_engine.is_running:
            return _ok("Adder is idle")
        mb.adder_engine.halt_engine()
        return _ok("Adder halted")

    @router.post("/api/console/send-dms")
    async def suite_send_dms(body: DmBody):
        mb = _mb()
        if mb.dm_engine.is_running:
            return _err("DM campaign is already running")
        text = str(body.message or "").strip()
        if not text:
            return _err("Enter a message")
        individual = str(body.target or "").strip()
        group_name = str(body.group or "").strip()
        if individual:
            docs = [{"username": individual}]
        elif group_name:
            docs = await mb.db.get_targets_by_group(group_name)
        else:
            docs = await asyncio.to_thread(list, mb.db.scraped_members.find({}))
        if not docs:
            return _err("No targets. Run extraction first, or enter a group / username.")
        targets = [{
            "user_id": doc.get("user_id") if isinstance(doc, dict) else None,
            "access_hash": doc.get("access_hash") if isinstance(doc, dict) else None,
            "username": doc.get("username") if isinstance(doc, dict) else str(doc),
            "phone": doc.get("phone") if isinstance(doc, dict) else "",
        } for doc in docs]

        async def _job():
            async def _cb(_t):
                return None
            await mb.dm_engine.execute_dm_campaign(targets, text, "", body.limit, _cb)

        return await _run_op("dm", f"{len(targets)} targets", _job())

    @router.post("/api/console/halt-dm")
    async def suite_halt_dm():
        mb = _mb()
        if not mb.dm_engine.is_running:
            return _ok("DM campaign is idle")
        mb.dm_engine.halt_campaign()
        return _ok("DM campaign halted")

    @router.post("/api/console/run-voicechat")
    async def suite_voice(body: VoiceBody):
        mb = _mb()
        if mb.voice_engine.is_running:
            return _err("Voice cluster is already running")
        target = str(body.target or "").strip().strip("<>\"'")
        if not target:
            return _err("Enter a group link")
        pool = await mb.db.get_active_target_sessions()
        count = min(body.count or len(pool), len(pool)) if pool else 0
        if count < 1:
            return _err("No active sessions")

        async def _job():
            await mb.voice_engine.launch_voice_cluster(target, audio_file="silent.mp3", desired_count=count)

        return await _run_op("voice", target, _job())

    @router.post("/api/console/halt-voice")
    async def suite_halt_voice():
        mb = _mb()
        if not mb.voice_engine.is_running:
            return _ok("Voice cluster is idle")
        await mb.voice_engine.terminate_voice_cluster()
        return _ok("Voice cluster stopped")

    @router.get("/api/console/account-details/{phone}")
    async def suite_details(phone: str):
        mb = _mb()
        db_phone = mb.normalize_phone(mb.clean_phone_input(phone))
        record = mb.db.get_session_by_phone(db_phone)
        if not record:
            return _err("No record for that phone")
        return _ok("Account details", account=_account_view(record, mb))

    @router.post("/api/console/logout-account")
    async def suite_logout(body: PhoneBody):
        mb = _mb()
        db_phone = mb.normalize_phone(mb.clean_phone_input(body.phone))
        if not db_phone:
            return _err("Enter a phone number")
        record = mb.db.get_session_by_phone(db_phone)
        if not record:
            return _err("Account not found")
        try:
            async with mb.managed_client(record) as client:
                try:
                    await client.log_out()
                except Exception:
                    pass
        except Exception:
            pass
        mb.db.remove_account_permanently(db_phone)
        return _ok("Session closed and removed", phone=db_phone)

    @router.post("/api/console/refresh-accounts")
    async def suite_refresh():
        mb = _mb()
        success, failed, errors = await mb.voice_engine.process_cross_migration()
        return _ok(
            "Refresh finished",
            success=success,
            failed=failed,
            errors=(errors or [])[:40],
        )

    @router.post("/api/console/restore-spambanned")
    async def suite_restore():
        mb = _mb()
        stats = await mb.db.unquarantine_recoverable_sessions_async()
        return _ok(
            "Restore finished",
            restored=stats.get("restored", 0),
            no_session=stats.get("no_session", 0),
            skipped_permanent=stats.get("skipped_permanent", 0),
        )

    @router.post("/api/console/floodcheck")
    async def suite_floodcheck(body: FloodBody):
        mb = _mb()
        link = str(body.target or "").strip().strip("<>\"'")
        if not link:
            return _err("Enter a group link")

        async def _job():
            accounts = await mb.db.get_active_target_sessions()
            results = []
            for acc in accounts[:3]:
                phone = mb.normalize_phone(str(acc.get("phone", "")))
                try:
                    verdict = await mb._floodcheck_single(acc, link)
                except Exception as exc:
                    verdict = type(exc).__name__
                results.append({"phone": phone, "verdict": verdict})
                if verdict not in {"PeerFlood", "no_lease", "unauthorized"}:
                    break
            return {"results": results}

        return await _run_op("floodcheck", link, _job())

    @router.get("/api/console/dm-status")
    async def suite_dm_status():
        mb = _mb()
        running = bool(getattr(mb.dm_engine, "is_running", False))
        text = ""
        if running:
            try:
                text = await mb.dm_engine._generate_detailed_status()
            except Exception:
                text = "DM campaign is running."
        return _ok("DM status", running=running, report=text or ("No DM campaign is running." if not running else text))

    @router.get("/api/console/dm-groups")
    async def suite_dm_groups():
        mb = _mb()
        stats = await mb.db.get_group_stats()
        rows = [{"group": str(item.get("_id") or "Unknown"), "count": int(item.get("count") or 0)} for item in (stats or [])]
        return _ok("Scraped groups", groups=rows, total=sum(r["count"] for r in rows))

    @router.post("/api/console/proxy-module")
    async def suite_proxy_module(body: ProxyModuleBody):
        mb = _mb()
        module = str(body.module or "").strip().lower()
        action = str(body.action or "").strip().lower()
        if not module:
            return _err("Enter a module name")
        if action == "reset":
            ok = mb.proxy_lease_manager.clear_module_override(module)
            if not ok:
                return _err("That module had no override")
            return _ok(f"Override cleared for {module}", module=module, action="reset")
        if action not in {"free", "decodo"}:
            return _err("Use free, decodo, or reset")
        ok = mb.proxy_lease_manager.set_module_provider(module, action)
        if not ok:
            return _err("Invalid module or provider")
        return _ok(f"{module} now uses {action}", module=module, action=action)

    @router.post("/api/console/live")
    async def suite_live(body: ToggleBody):
        mb = _mb()
        task = _web_live.get("task")
        if body.enabled:
            if task and not task.done():
                _web_live["on"] = True
                return _ok("Live monitor is on", live_on=True, live_bar=_web_live.get("bar") or "")

            async def _loop():
                try:
                    while True:
                        sessions = await mb.db.get_all_suite_sessions()
                        bar = await mb.build_premium_status_bar(sessions, live=True)
                        _web_live["bar"] = bar
                        _web_live["at"] = time.time()
                        await asyncio.sleep(5)
                except asyncio.CancelledError:
                    _web_live["on"] = False
                    raise

            _web_live["on"] = True
            _web_live["task"] = asyncio.create_task(_loop())
            return _ok("Live monitor on", live_on=True)
        if task and not task.done():
            task.cancel()
        _web_live["on"] = False
        _web_live["task"] = None
        return _ok("Live monitor off", live_on=False)

    @router.get("/api/console/lookup")
    async def suite_lookup(q: str = Query("", min_length=1)):
        mb = _mb()
        raw = q.strip().lstrip("+")
        digits = _digits(raw)
        record = mb.db.get_session_by_phone(digits) if digits else None
        if not record:
            sessions = await mb.db.get_all_suite_sessions()
            needle = raw.lower().lstrip("@")
            for acc in sessions:
                if needle and needle in str(acc.get("username") or "").lower():
                    record = acc
                    break
                if needle and needle == str(acc.get("user_id") or acc.get("telegram_id") or ""):
                    record = acc
                    break
        if not record:
            return _err("No account matched that query")
        return _ok("Account found", account=_account_view(record, mb))
