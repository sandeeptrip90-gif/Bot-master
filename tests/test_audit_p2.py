from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon.tl.functions.account import GetAuthorizationsRequest, GetPasswordRequest
from telethon.tl.functions.contacts import GetContactsRequest
from telethon.tl.functions.users import GetFullUserRequest
from telethon.tl.types import UserStatusOffline

from audit import config
from audit.models import TRACKED_FIELDS, compute_completeness
from audit.p2_collect import (
    build_record,
    collect_account,
    detect_niches,
    empty_record,
    finalize_record,
    run_phase,
)

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


class FakeMe:
    id = 12345
    username = "alice"
    first_name = "Alice"
    last_name = "A"
    phone = "919999999999"
    premium = True
    photo = object()
    about = None
    dc_id = 2
    status = UserStatusOffline(was_online=datetime(2025, 12, 1, tzinfo=timezone.utc))


class FakeFull:
    about = "crypto trader https://example.com"


class FakeClient:
    """Records every call; sends are asserted to stay empty."""

    def __init__(self):
        self.sent = []
        self.calls = []
        self.dialogs = [
            SimpleNamespace(
                id=1001,
                title="Crypto Signals",
                date=datetime(2025, 12, 1, tzinfo=timezone.utc),
                entity=SimpleNamespace(
                    bot=False, megagroup=False, broadcast=True, creator=True,
                    admin_rights=None, participants_count=500,
                ),
            ),
            SimpleNamespace(
                id=1002,
                title="Traders",
                date=datetime(2025, 11, 1, tzinfo=timezone.utc),
                entity=SimpleNamespace(
                    bot=False, megagroup=True, broadcast=False, creator=False,
                    admin_rights=SimpleNamespace(
                        to_dict=lambda: {"change_info": True, "ban_users": False},
                    ),
                    participants_count=100,
                ),
            ),
        ]

    async def get_me(self):
        return FakeMe()

    async def __call__(self, request):
        self.calls.append(type(request).__name__)
        if isinstance(request, GetFullUserRequest):
            return SimpleNamespace(full_user=FakeFull())
        if isinstance(request, GetPasswordRequest):
            return SimpleNamespace(has_password=True)
        if isinstance(request, GetContactsRequest):
            return SimpleNamespace(users=[
                SimpleNamespace(username="bob", mutual_contact=True),
                SimpleNamespace(username=None, mutual_contact=False),
                SimpleNamespace(username="carol", mutual_contact=True),
            ])
        if isinstance(request, GetAuthorizationsRequest):
            return SimpleNamespace(authorizations=[
                SimpleNamespace(current=True),
                SimpleNamespace(current=False),
            ])
        raise AssertionError(f"unexpected request {request!r}")

    async def get_dialogs(self, limit=None, folder=None):
        return list(self.dialogs) if folder in (None, 0) else []

    async def get_messages(self, entity, limit=None, search=None):
        if limit == 0:
            return SimpleNamespace(total=120)
        return [
            SimpleNamespace(out=True, media=None),
            SimpleNamespace(out=False, media=None),
        ]

    async def send_message(self, *args, **kwargs):
        self.sent.append((args, kwargs))

    def iter_messages(self, *args, **kwargs):
        raise AssertionError("iter_messages must not be used when spambot is disabled")


class FakeRuntime:
    def __init__(self, lease):
        self.lease_obj = lease

    async def is_busy(self, phone):
        return self.lease_obj is None

    async def get_session_record(self, phone):
        return {
            "phone": phone,
            "session_string": "secret",
            "dc_id": 2,
            "authenticated_at": "2024-01-01T00:00:00+00:00",
            "spam_until": None,
        }

    @asynccontextmanager
    async def lease(self, phone, timeout=None):
        yield self.lease_obj


@pytest.fixture(autouse=True)
def fast_sleep(monkeypatch):
    monkeypatch.setattr(config, "DIALOG_INTERVAL", (0, 0))
    monkeypatch.setattr(config, "ACCOUNT_INTERVAL", (0, 0))


def test_finalize_completeness_is_exact():
    raw = {"account_id": "1", "scraped_at": NOW.isoformat()}
    record = finalize_record(raw, {"user_id", "username"})
    missing = set(record["missing_fields"])
    assert missing == set(TRACKED_FIELDS) - {"user_id", "username"}
    assert record["data_completeness"] == compute_completeness(record["missing_fields"])
    assert 0 < record["data_completeness"] < 100


def test_empty_record_marks_invalid_and_all_missing():
    record = empty_record("919999999999", NOW.isoformat(), session_valid=False,
                          status="banned", reason="terminal")
    assert record["session_valid"] is False
    assert record["status"] == "banned"
    assert record["data_completeness"] == 0.0
    assert len(record["missing_fields"]) == len(TRACKED_FIELDS)


def test_detect_niches_is_deterministic():
    assert detect_niches(["Crypto signals and trading"]) == ["crypto"]
    assert detect_niches(["travel deals"]) == ["travel"]
    assert detect_niches(["nothing here"]) == []
    assert detect_niches(["crypto travel"]) == ["crypto", "travel"]


def test_build_record_keeps_managed_group_links():
    managed = {
        "owned_group_links": [{"chat_id": 1, "title": "Mine", "link": "https://t.me/mine"}],
        "admin_group_links": [{"chat_id": 2, "title": "Theirs", "link": "https://t.me/+invite"}],
        "owned_channel_links": [],
        "admin_channel_links": [],
    }
    record = build_record(
        "919999999999", NOW.isoformat(),
        {"phone": "919999999999", "session_string": "s"},
        FakeMe(), FakeFull(), set(),
        managed=managed,
    )
    assert record["owned_group_links"][0]["title"] == "Mine"
    assert record["admin_group_links"][0]["link"] == "https://t.me/+invite"
    assert record["owned_group_links"][0]["title"] not in record["missing_fields"]


@pytest.mark.asyncio
async def test_managed_group_links_use_username_then_exported_invite():
    from telethon.tl.types import Chat

    from audit.telegram import collect_managed_chat_links

    class LinkClient:
        async def __call__(self, request):
            name = type(request).__name__
            if name == "GetFullChannelRequest":
                entity = request.channel
                if getattr(entity, "id", None) == 5:
                    return SimpleNamespace(full_chat=SimpleNamespace(exported_invite=None))
                return SimpleNamespace(full_chat=SimpleNamespace(
                    exported_invite=SimpleNamespace(link="https://t.me/+megaInvite"),
                ))
            if name == "GetFullChatRequest":
                return SimpleNamespace(full_chat=SimpleNamespace(
                    exported_invite=SimpleNamespace(link="https://t.me/+basicInvite"),
                ))
            if name == "ExportChatInviteRequest":
                return SimpleNamespace(link="https://t.me/+exported")
            raise AssertionError(name)

    dialogs = [
        SimpleNamespace(id=1, title="Public Owners", entity=SimpleNamespace(
            id=1, bot=False, megagroup=True, broadcast=False, creator=True,
            username="public_group", admin_rights=None, participants_count=10,
        )),
        SimpleNamespace(id=2, title="Mega Admin", entity=SimpleNamespace(
            id=2, bot=False, megagroup=True, broadcast=False, creator=False,
            username=None, admin_rights=SimpleNamespace(), participants_count=20,
        )),
        SimpleNamespace(id=3, title="Basic Admin", entity=Chat(
            id=3, title="Basic Admin", photo=None, participants_count=5,
            date=datetime(2025, 1, 1, tzinfo=timezone.utc), version=1,
            creator=False, admin_rights=SimpleNamespace(),
        )),
        SimpleNamespace(id=5, title="Export Only", entity=SimpleNamespace(
            id=5, bot=False, megagroup=False, broadcast=True, creator=True,
            username=None, admin_rights=None, participants_count=1,
        )),
    ]

    links = await collect_managed_chat_links(LinkClient(), dialogs, my_id=999,
                                             export_invites=True)
    owned = {item["title"]: item for item in links["owned_group_links"]}
    admin = {item["title"]: item for item in links["admin_group_links"]}
    assert owned["Public Owners"]["link"] == "https://t.me/public_group"
    assert owned["Public Owners"]["link_source"] == "username"
    assert admin["Mega Admin"]["link"] == "https://t.me/+megaInvite"
    assert admin["Basic Admin"]["link"] == "https://t.me/+basicInvite"
    assert links["owned_channel_links"][0]["link"] == "https://t.me/+exported"

    no_export = await collect_managed_chat_links(LinkClient(), dialogs, my_id=999,
                                                 export_invites=False)
    assert no_export["owned_channel_links"][0]["link"] is None


def test_build_record_merges_facts_without_telegram():
    record = build_record(
        "919999999999", NOW.isoformat(),
        {"phone": "919999999999", "session_string": "s"},
        FakeMe(), FakeFull(), set(),
        contacts={"contacts_total": 3, "contacts_with_username": 2, "mutual_contacts": 2},
        dialogs={"dialogs_total": 2, "groups_total": 1, "channels_total": 1,
                 "owned_channels": 1, "total_reach": 600},
        saved_total=10, auth={"active_sessions_count": 2}, twofa=True,
        spambot={"spambot_status": "unknown", "restricted_until": None},
        messages={"messages_total": 120, "messages_outgoing": 1, "media_total": 0},
        pii={"pii_hits": 0, "pii_docs": 0},
        dialog_titles=["Crypto Signals"],
    )
    assert record["session_valid"] is True
    assert record["owned_channels"] == 1
    assert record["has_2fa"] is True
    assert record["phone_country"] == "IN"
    assert "crypto" in record["niche_tags"]
    assert "contacts_total" not in record["missing_fields"]
    assert "active_sessions_count" not in record["missing_fields"]
    assert record["data_completeness"] > 50


@pytest.mark.asyncio
async def test_collect_account_is_read_only(store, registry_row):
    client = FakeClient()
    runtime = FakeRuntime(SimpleNamespace(client=client))

    result = await collect_account(runtime, store, registry_row,
                                   spambot_enabled=False, now=NOW)

    assert result["session_valid"] is True
    assert result["contacts_total"] == 3
    assert result["contacts_with_username"] == 2
    assert result["mutual_contacts"] == 2
    assert result["channels_total"] == 1
    assert result["owned_channels"] == 1
    assert result["groups_total"] == 1
    assert result["admin_in_groups"] == 1
    assert result["has_2fa"] is True
    assert result["premium"] is True
    assert result["spambot_status"] == "unknown"
    assert client.sent == [], "audit must never send messages"
    assert store.load_raw() and store.load_raw()[0]["account_id"] == registry_row["account_id"]


@pytest.mark.asyncio
async def test_collect_account_skips_already_collected(store, registry_row):
    runtime = FakeRuntime(SimpleNamespace(client=FakeClient()))
    await collect_account(runtime, store, registry_row, spambot_enabled=False, now=NOW)
    second = await collect_account(runtime, store, registry_row, spambot_enabled=False, now=NOW)
    assert len(store.load_raw()) == 1
    assert second["account_id"] == registry_row["account_id"]


@pytest.mark.asyncio
async def test_busy_session_is_skipped_not_marked_invalid(store, registry_row):
    runtime = FakeRuntime(None)
    result = await collect_account(runtime, store, registry_row,
                                   spambot_enabled=False, now=NOW)
    assert result is None
    assert store.load_raw() == []


@pytest.mark.asyncio
async def test_terminal_registry_row_is_not_opened(store, registry_row):
    registry_row["eligible"] = False
    registry_row["status"] = "banned"
    runtime = FakeRuntime(SimpleNamespace(client=FakeClient()))
    result = await collect_account(runtime, store, registry_row, now=NOW)
    assert result["session_valid"] is False
    assert result["status"] == "banned"


@pytest.mark.asyncio
async def test_run_phase_collects_only_selected_phones(store, registry_row):
    other = dict(registry_row)
    other["account_id"] = "918888888888"
    other["phone"] = "+918888888888"
    store.write_sessions([registry_row, other])
    runtime = FakeRuntime(SimpleNamespace(client=FakeClient()))

    result = await run_phase(None, store=store, runtime=runtime,
                             phones=[registry_row["account_id"]])

    assert result["stats"]["requested"] == 1
    assert [row["account_id"] for row in result["rows"]] == [registry_row["account_id"]]
    assert [row["account_id"] for row in store.load_raw()] == [registry_row["account_id"]]

    # Explicitly selected accounts are refreshed, not skipped as already collected.
    again = await run_phase(None, store=store, runtime=runtime,
                            phones=[registry_row["account_id"]])
    assert again["stats"]["collected"] == 1
    assert len(store.load_raw()) == 1
