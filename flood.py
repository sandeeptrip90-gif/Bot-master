#!/usr/bin/env python3
"""
Flood control & PeerFlood ladder for account lifecycle.

PEER_STAGES = [(hit_count_in_7d, rest_hours)]
  1st PeerFlood: 24h rest
  2nd PeerFlood: 72h rest  
  3rd PeerFlood: permanent quarantine (stage 3)
"""

import time
import asyncio
import logging
from typing import Optional, Dict, Any

logger = logging.getLogger("FloodControl")

# (peer_flood_count_in_7d, rest_hours) — None = permanent quarantine
PEER_STAGES = [
    (1, 24),
    (2, 72),
    (3, None),
]


async def on_peer_flood(db, phone: str) -> int:
    """
    Record a PeerFlood and park the account.
    Returns the new stage (1, 2, or 3).
    """
    clean_phone = phone.lstrip("+")
    f = await db.get_flood(clean_phone)
    now = time.time()

    # Reset 7-day window
    if f.get("last_at") and now - f["last_at"] > 7 * 86400:
        f["peer_count_7d"] = 0

    f["peer_count_7d"] = f.get("peer_count_7d", 0) + 1
    f["last_at"] = now
    stage = f["peer_count_7d"]

    hours = next((h for n, h in PEER_STAGES if stage >= n and h), None)
    f["stage"] = min(stage, 3)

    if hours is None:
        # Stage 3: permanent quarantine
        await db.quarantine(clean_phone, "peer_flood_stage3")
        logger.warning(f"Account {clean_phone} quarantined (PeerFlood stage 3)")
    else:
        f["until"] = now + hours * 3600
        # Park both modules
        await db.park_module_rest(clean_phone, "dmsender", "peer_flood", hours)
        await db.park_module_rest(clean_phone, "adder", "peer_flood", hours)
        logger.warning(f"Account {clean_phone} parked for {hours}h (PeerFlood stage {stage})")

    await db.set_flood(clean_phone, f)
    return f["stage"]


async def spambot_check(client) -> str:
    """
    Ask @SpamBot for status.
    Returns: 'clean' | 'limited' | 'unknown'
    """
    try:
        await client.send_message("SpamBot", "/start")
        await asyncio.sleep(4)
        msg = (await client.get_messages("SpamBot", limit=1))[0]
        text = (msg.message or "").lower()
        if "good news" in text or "no limits" in text:
            return "clean"
        if "limited" in text or "restricted" in text:
            return "limited"
    except Exception as e:
        logger.debug(f"SpamBot check failed: {e}")
    return "unknown"


async def appeal_if_stage2(db, client, phone: str) -> bool:
    """
    Attempt appeal at stage 2 only, once per 7 days, and only when SpamBot returns 'limited'.
    Returns True if appeal clicked.
    """
    f = await db.get_flood(phone.lstrip("+"))
    if f.get("stage", 0) != 2:
        return False

    last_appeal = f.get("last_appeal_at", 0)
    if time.time() - last_appeal < 7 * 86400:
        return False

    status = await spambot_check(client)
    if status != "limited":
        return False

    try:
        msg = (await client.get_messages("SpamBot", limit=1))[0]
        if msg.buttons:
            # Click the first inline button (usually "I didn't do this" or similar)
            await msg.click(0)
            f["last_appeal_at"] = time.time()
            await db.set_flood(phone.lstrip("+"), f)
            logger.info(f"Appeal submitted for {phone} (stage 2)")
            return True
    except Exception as e:
        logger.warning(f"Appeal failed for {phone}: {e}")

    return False