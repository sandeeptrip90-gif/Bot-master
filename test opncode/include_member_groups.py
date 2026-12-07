#!/usr/bin/env python3
"""Shortest method: add EVERY active group, not just owner/admin-managed ones.

Reuses the already-collected discovery checkpoint (no re-scan, no second bot,
no @userinfobot round-trips).  Owner/admin groups stay fully enriched; groups
where our accounts are only *members* are merged in as lightweight rows.

Note on @userinfobot: it cannot list a user's groups.  It only reports info
about the chat it is messaged in (or the sender).  Group enumeration is done
directly from each account's own dialogs, which is strictly more reliable.
"""
from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

import group_intel_collect as gic
from group_intel_postprocess import add_duplicate_flags

BASE = Path(__file__).resolve().parent
OUT = BASE / "group_intel"
DISC_CHECKPOINT = OUT / "discovery_accounts.jsonl"
DISCOVERY = OUT / "discovery.json"
GROUPS_JSON = OUT / "groups.json"
DIST_JSON = BASE / "frontend" / "dist" / "group_intel.json"
ALL_JSON = OUT / "all_groups.json"

PRIVATE_NOTE = "Private member-only group; no public username, so no t.me link is available without reading history or an admin exporting an invite."


def main() -> None:
    # ---- reconstruct full presence from the raw per-account discovery ----
    rows = []
    if DISC_CHECKPOINT.exists():
        for line in DISC_CHECKPOINT.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except Exception:
                    pass
    if not rows:  # fall back to whatever discovery.json has
        data = gic.load_json(DISCOVERY, {})
        rows = data.get("accounts") or []

    presence: dict = defaultdict(list)
    metadata: dict = {}
    for account in rows:
        phone = account.get("phone")
        for group in account.get("groups") or []:
            cid = str(group.get("chat_id"))
            if not cid:
                continue
            presence[cid].append({
                "phone": phone,
                "name": account.get("name"),
                "username": account.get("username"),
                "role": group.get("role"),
                "participants": group.get("participants"),
            })
            # keep latest entity info for the lightweight row
            slot = metadata.setdefault(cid, {})
            for key in ("entity_id", "title", "username", "participants", "megagroup", "date"):
                value = group.get(key)
                if value not in (None, "") and not slot.get(key):
                    slot[key] = value

    discovery = gic.load_json(DISCOVERY, {})
    accounts = discovery.get("accounts") or [
        {"phone": a.get("phone"), "name": a.get("name"), "username": a.get("username"),
         "ok": a.get("ok"), "error": a.get("error") or "", "managed_total": a.get("managed_total", 0)}
        for a in rows
    ]

    # ---- already-enriched managed groups ----
    enriched = (gic.load_json(GROUPS_JSON, {}).get("groups")) or []
    enriched_ok = [g for g in enriched if g.get("ok")]
    managed_ids = {str(g.get("chat_id")) for g in enriched_ok}

    # ---- member-only additions ----
    member_only = []
    for cid, people in list(presence.items()):
        if cid in managed_ids:
            continue
        roles = {p.get("role") for p in people}
        if roles & {"owner", "admin"}:
            continue  # safety: managed but not enriched -> leave out of the light list
        meta = metadata.get(cid, {})
        title = meta.get("title") or ""
        username = (meta.get("username") or "").lstrip("@") or None
        public_link = f"https://t.me/{username}" if username else None
        try:
            chat_id: object = int(cid)
        except ValueError:
            chat_id = cid
        try:
            members = int(meta.get("participants") or 0)
        except Exception:
            members = 0
        category = gic.classify_group(title, "", [])
        risk = gic.risk_of(title, "", [])
        note = "Member-only group; not admin-managed. Not deeply enriched (shortest method)."
        member_only.append({
            "ok": True,
            "member_only": True,
            "deep_enriched": False,
            "chat_id": chat_id,
            "entity_id": meta.get("entity_id"),
            "title": title or f"group {cid}",
            "username": username,
            "type": "megagroup" if meta.get("megagroup") else "basic_group",
            "megagroup": bool(meta.get("megagroup")),
            "broadcast": False,
            "created_at": meta.get("date"),
            "description": "",
            "photo": None,
            "members": members,
            "members_known": meta.get("participants") is not None,
            "members_visible": False,
            "members_error": "member-only group; member list not collected in shortest method",
            "member_sample": [],
            "admin_sample": [],
            "admins_count": None,
            "online_count": None,
            "pinned_message": "",
            "role": "member",
            "owner_accounts": [],
            "admin_accounts": [],
            "member_accounts": people,
            "accounts": people,
            "link": public_link,
            "link_source": "public_username" if public_link else None,
            "links": [public_link] if public_link else [],
            "link_missing": not public_link,
            "activity": {
                "messages_24h": 0, "messages_7d": 0, "messages_30d": 0,
                "unique_senders_7d": 0, "media_messages": 0, "text_messages": 0,
                "link_messages": 0, "messages_total": None, "sample_count": 0,
                "activity_capped": False, "last_message_at": None,
                "first_message_at": None, "last_message_days": None, "activity_score": 0.0,
            },
            "messages_error": "not sampled (shortest method)",
            "category": category["category"],
            "category_confidence": category["category_confidence"],
            "category_scores": category["category_scores"],
            "matched_keywords": category["matched_keywords"],
            "risk_level": risk["risk_level"],
            "risk_score": risk["risk_score"],
            "risk_reasons": risk["risk_reasons"],
            "quality_score": 0.0,
            "summary": note + (f" {members:,} members." if members else ""),
            "suggestions": [note] + ([PRIVATE_NOTE] if not public_link else []),
            "top_senders": [],
            "media_breakdown": {},
            "sample_messages": [],
            "collected_by": None,
            "collected_at": gic.now_iso(),
        })

    # ---- merge + dedup by chat id (managed rows win) ----
    by_id = {str(g.get("chat_id")): g for g in member_only}
    by_id.update({str(g.get("chat_id")): g for g in enriched_ok})
    merged = list(by_id.values())
    add_duplicate_flags(merged)

    payload = {"generated": gic.now_iso(), "accounts": accounts, "groups": merged}
    gic.write_json_atomic(ALL_JSON, payload)
    DIST_JSON.parent.mkdir(parents=True, exist_ok=True)
    DIST_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    gic.render_final_html(merged, accounts, {
        "accounts_total": len(accounts),
        "accounts_ok": sum(1 for a in accounts if a.get("ok")),
        "category_counts": dict(Counter(g.get("category") or "Other" for g in merged if g.get("ok"))),
    })

    print(f"unique groups total     : {len(presence)}")
    print(f"managed (deep enriched) : {len(enriched_ok)}")
    print(f"member-only added       : {len(member_only)}")
    print(f"member-only w/ link     : {sum(1 for g in member_only if g.get('link'))}")
    print(f"MERGED TOTAL            : {len(merged)}")
    print(f"report                  : {gic.REPORT_PATH}")
    print(f"json                    : {DIST_JSON}")
    print(f"all_groups.json         : {ALL_JSON}")


if __name__ == "__main__":
    main()
