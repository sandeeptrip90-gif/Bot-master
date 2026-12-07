from __future__ import annotations

import json

import pytest

from audit.p6_entities import build_entities, build_overlap, run_phase, summarize, verify


def raw(account_id, user_id, username, scraped_at="2026-01-01T00:00:00+00:00"):
    return {
        "account_id": account_id,
        "user_id": user_id,
        "username": username,
        "first_name": "A",
        "last_name": account_id,
        "phone": f"+{account_id}",
        "phone_country": "IN",
        "premium": True,
        "niche_tags": ["crypto"],
        "spambot_status": "free",
        "scraped_at": scraped_at,
    }


def dialog(chat_id, title, kind, date="2026-01-01T00:00:00+00:00", participants=100):
    return {
        "chat_id": chat_id,
        "title": title,
        "username": f"chat{chat_id}",
        "type": kind,
        "participants_count": participants,
        "creator": True,
        "admin": False,
        "megagroup": kind == "group",
        "broadcast": kind == "channel",
        "date": date,
    }


def test_entities_dedupe_users_and_chats():
    raw_rows = [raw("1", 111, "alice"), raw("2", 222, "bob")]
    dialogs = {
        "1": [dialog(1001, "Group", "group"), dialog(1002, "Channel", "channel")],
        "2": [dialog(1001, "Group", "group"), {"chat_id": 2002, "type": "private"}],
    }
    entities = build_entities([], raw_rows, dialogs)
    by_id = {row["entity_id"]: row for row in entities}

    assert set(by_id) == {"user:111", "user:222", "chat:1001", "chat:1002"}
    assert by_id["user:111"]["entity_type"] == "user"
    assert by_id["user:111"]["phone"] == "+1"
    assert by_id["chat:1002"]["entity_type"] == "channel"
    assert by_id["chat:1001"]["seen_in"] == ["1", "2"]

    stats = summarize(entities, build_overlap(entities))
    assert stats == {
        "entities": 4, "users": 2, "groups": 1, "channels": 1,
        "overlap_chats": 1, "shared_accounts": 2,
    }


def test_overlap_sorted_by_account_count():
    raw_rows = [raw(str(i), 100 + i, f"u{i}") for i in range(3)]
    dialogs = {
        "0": [dialog(1, "Shared3", "group")],
        "1": [dialog(1, "Shared3", "group"), dialog(2, "Shared2", "channel")],
        "2": [dialog(1, "Shared3", "group"), dialog(2, "Shared2", "channel")],
    }
    overlap = build_overlap(build_entities([], raw_rows, dialogs))
    assert [row["chat_id"] for row in overlap] == [1, 2]
    assert overlap[0]["account_count"] == 3


@pytest.mark.asyncio
async def test_run_phase_writes_entities_and_overlap(store):
    store.write_sessions([
        {"account_id": "1", "phone": "+1", "session_ref": "db:1"},
        {"account_id": "2", "phone": "+2", "session_ref": "db:2"},
    ])
    store.append_raw(raw("1", 111, "alice"))
    store.append_raw(raw("2", 222, "bob"))
    (store.path("dialogs") / "1.jsonl").write_text(
        json.dumps(dialog(1001, "Group", "group")) + "\n", encoding="utf-8",
    )
    (store.path("dialogs") / "2.jsonl").write_text(
        json.dumps(dialog(1001, "Group", "group")) + "\n", encoding="utf-8",
    )

    result = await run_phase(store=store)
    assert result["stats"]["entities"] == 3
    assert result["stats"]["overlap_chats"] == 1
    assert verify(store) == []

    overlap = json.loads(store.path("overlap.json").read_text(encoding="utf-8"))
    assert overlap[0]["accounts"] == ["1", "2"]
