#!/usr/bin/env python3
"""Post-process group_intel/groups.json without re-scanning everything.

* Fill member samples from another owner/admin account when the first account was
  frozen for ``GetParticipantsRequest``.
* Optional category re-classification from the stored title/description/messages.
* Detect duplicate normalized titles and add a filtering suggestion.
* Regenerate the final HTML.

Run::

    python group_intel_postprocess.py --members --reclassify
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections import Counter
from pathlib import Path

import group_intel_collect as gic

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def normalize_title(title: str) -> str:
    text = (title or "").lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def add_duplicate_flags(groups):
    counts = Counter(normalize_title(g.get("title") or "") for g in groups if g.get("ok"))
    for group in groups:
        if not group.get("ok"):
            continue
        key = normalize_title(group.get("title") or "")
        count = counts.get(key, 0)
        group["duplicate_title_count"] = count
        group["duplicate_title_group"] = count > 1
        if count > 1:
            note = (
                f"Possible duplicate title: {count} groups normalize to '{key}'. "
                "They may be different chats; verify the audience before contacting both."
            )
            suggestions = list(group.get("suggestions") or [])
            if note not in suggestions:
                suggestions.append(note)
            group["suggestions"] = suggestions


async def fill_members(group, max_groups=0):
    if group.get("members_visible"):
        return False
    accounts = group.get("accounts") or []
    ordered = [a for a in accounts if a.get("role") in ("owner", "admin")] + \
              [a for a in accounts if a.get("role") == "member"]
    phones = [a.get("phone") for a in ordered if a.get("phone")]
    collected_by = group.get("collected_by")
    phones = [p for p in phones if p != collected_by] + ([collected_by] if collected_by else [])
    phones = list(dict.fromkeys(phones))
    for phone in phones:
        try:
            client, _me = await gic.get_client(phone)
            entity = await gic.safe_call(
                lambda: client.get_entity(group["chat_id"]), timeout=35, retries=1,
                label=f"post entity {group['chat_id']}",
            )
            if isinstance(entity, gic.Chat):
                full = await gic.safe_call(
                    lambda: client(gic.GetFullChatRequest(chat_id=int(entity.id))),
                    timeout=40, retries=1, label=f"post fullchat {group['chat_id']}",
                )
                fc = full.full_chat
                users = {u.id: u for u in (getattr(full, "users", None) or []) if getattr(u, "id", None)}
                participants = getattr(getattr(fc, "participants", None), "participants", None)
                if isinstance(participants, list) and participants:
                    group["member_sample"] = gic.participant_rows(participants, users, 60)
                    group["members_visible"] = True
                    group["members_error"] = ""
                    group["members_sample_by"] = phone
                    return True
            else:
                res = await gic.safe_call(
                    lambda: client(gic.GetParticipantsRequest(
                        entity, gic.ChannelParticipantsRecent(), 0, 60, hash=0,
                    )),
                    timeout=45, retries=1, label=f"post participants {group['chat_id']}",
                )
                users = {u.id: u for u in (getattr(res, "users", None) or []) if getattr(u, "id", None)}
                sample = gic.participant_rows(getattr(res, "participants", None) or [], users, 60)
                if sample:
                    group["member_sample"] = sample
                    group["members_visible"] = True
                    group["members_error"] = ""
                    group["members_sample_by"] = phone
                    try:
                        full = await gic.safe_call(
                            lambda: client(gic.GetFullChannelRequest(channel=entity)),
                            timeout=40, retries=1, label=f"post fullchannel {group['chat_id']}",
                        )
                        fc = full.full_chat
                        group["members"] = int(getattr(fc, "participants_count", group.get("members") or 0) or 0)
                        group["admins_count"] = getattr(fc, "admins_count", group.get("admins_count"))
                        group["online_count"] = getattr(fc, "online_count", group.get("online_count"))
                    except Exception:
                        pass
                    return True
        except Exception as exc:
            group["members_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
            continue
    return False


async def run_members(groups, max_groups=0):
    pending = [g for g in groups if g.get("ok") and not g.get("members_visible")]
    if max_groups:
        pending = pending[:max_groups]
    print(f"Member fallback: {len(pending)} groups", flush=True)
    filled = 0
    for index, group in enumerate(pending, 1):
        ok = await fill_members(group)
        filled += 1 if ok else 0
        print(
            f"[members {index}/{len(pending)}] {group.get('title','')[:60]} "
            f"ok={ok} err={(group.get('members_error') or '')[:80]}",
            flush=True,
        )
        await asyncio.sleep(0.4)
    await gic.close_clients()
    print(f"Member fallback filled {filled}/{len(pending)}", flush=True)
    return filled


def reclassify(groups):
    for group in groups:
        if not group.get("ok"):
            continue
        texts = [m.get("text") or "" for m in (group.get("sample_messages") or [])]
        result = gic.classify_group(group.get("title") or "", group.get("description") or "", texts)
        group["category"] = result["category"]
        group["category_confidence"] = result["category_confidence"]
        group["category_scores"] = result["category_scores"]
        group["matched_keywords"] = result["matched_keywords"]


async def main_async():
    parser = argparse.ArgumentParser()
    parser.add_argument("--members", action="store_true", help="try another account for missing member samples")
    parser.add_argument("--reclassify", action="store_true", help="re-run category classification")
    parser.add_argument("--max-groups", type=int, default=0)
    args = parser.parse_args()

    payload = gic.load_json(gic.GROUPS_JSON, {})
    groups = payload.get("groups") or []
    accounts = payload.get("accounts") or []
    if not groups:
        print("No groups.json found; run group_intel_collect.py first.", flush=True)
        return

    if args.members:
        await run_members(groups, args.max_groups)
    if args.reclassify:
        reclassify(groups)
    add_duplicate_flags(groups)

    gic.write_json_atomic(gic.GROUPS_JSON, {
        "generated": gic.now_iso(),
        "accounts": accounts,
        "groups": groups,
    })
    gic.export_report_json()
    gic.render_final_html(groups, accounts, {
        "accounts_total": len(accounts),
        "accounts_ok": sum(1 for a in accounts if a.get("ok")),
        "category_counts": dict(Counter(g.get("category") or "Other" for g in groups if g.get("ok"))),
    })
    print(f"Updated {gic.GROUPS_JSON} and {gic.REPORT_PATH}", flush=True)


if __name__ == "__main__":
    asyncio.run(main_async())
