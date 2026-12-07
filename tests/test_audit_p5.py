from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from audit import config
from audit.p5_collect import (
    _is_done,
    collect_media,
    dialog_metadata,
    media_metadata,
    run_phase,
    verify,
)

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


class FakeClient:
    def __init__(self):
        self.downloaded = []
        self.dialogs = [
            SimpleNamespace(
                id=1001,
                title="Crypto Signals",
                date=datetime(2025, 12, 1, tzinfo=timezone.utc),
                entity=SimpleNamespace(
                    bot=False, broadcast=True, megagroup=False, creator=True,
                    admin_rights=None, participants_count=500, username="crypto",
                ),
            ),
            SimpleNamespace(
                id=1002,
                title="Traders",
                date=datetime(2025, 11, 1, tzinfo=timezone.utc),
                entity=SimpleNamespace(
                    bot=False, broadcast=False, megagroup=True, creator=False,
                    admin_rights=SimpleNamespace(to_dict=lambda: {}),
                    participants_count=100, username=None,
                ),
            ),
        ]

    async def get_me(self):
        return SimpleNamespace(id=12345)

    async def get_dialogs(self, limit=None, folder=None):
        return list(self.dialogs) if folder in (None, 0) else []

    async def get_messages(self, entity, limit=None, search=None):
        return [
            SimpleNamespace(
                id=1, date=datetime(2025, 12, 1, tzinfo=timezone.utc),
                media=SimpleNamespace(document=SimpleNamespace(
                    mime_type="image/jpeg", size=2048,
                )),
                file=SimpleNamespace(name="photo.jpg"),
            ),
            SimpleNamespace(id=2, date=None, media=None, file=None),
        ]

    async def download_media(self, message, file=None):
        self.downloaded.append(file)
        return file


class FakeRuntime:
    def __init__(self, lease):
        self.lease_obj = lease

    @asynccontextmanager
    async def lease(self, phone, timeout=None):
        yield self.lease_obj


@pytest.fixture(autouse=True)
def fast_sleep(monkeypatch):
    monkeypatch.setattr(config, "DIALOG_INTERVAL", (0, 0))


def test_dialog_metadata_classifies_chats():
    chat = FakeClient().dialogs[0]
    row = dialog_metadata("919999999999", chat, 12345)
    assert row["type"] == "channel"
    assert row["chat_id"] == 1001
    assert row["creator"] is True
    assert row["participants_count"] == 500


def test_media_metadata_is_metadata_only():
    message = SimpleNamespace(
        id=7, date=None,
        media=SimpleNamespace(document=SimpleNamespace(mime_type="video/mp4", size=99)),
        file=SimpleNamespace(name="clip.mp4"),
    )
    row = media_metadata("1", 1001, message)
    assert row["kind"] == "doc"
    assert row["mime_type"] == "video/mp4"
    assert row["size"] == 99
    assert "content" not in row


@pytest.mark.asyncio
async def test_collect_media_writes_metadata_without_downloads(store, registry_row):
    store.write_sessions([registry_row])
    client = FakeClient()
    runtime = FakeRuntime(SimpleNamespace(client=client))
    result = await collect_media(runtime, store, registry_row, now=NOW, download=False)

    assert result["status"] == "done"
    assert result["counts"]["dialogs"] == 2
    assert result["counts"]["media"] == 2
    assert client.downloaded == []
    assert (store.path("dialogs") / f"{registry_row['account_id']}.jsonl").exists()
    assert (store.path("media") / f"{registry_row['account_id']}.jsonl").exists()
    assert verify(store) == []
    assert _is_done(store, registry_row["account_id"]) is True


@pytest.mark.asyncio
async def test_collect_media_downloads_only_when_enabled(store, registry_row):
    store.write_sessions([registry_row])
    client = FakeClient()
    runtime = FakeRuntime(SimpleNamespace(client=client))
    await collect_media(runtime, store, registry_row, now=NOW, download=True)
    assert len(client.downloaded) == 2


@pytest.mark.asyncio
async def test_media_phase_skips_completed_accounts(store, registry_row):
    store.write_sessions([registry_row])
    runtime = FakeRuntime(SimpleNamespace(client=FakeClient()))
    first = await run_phase(store=store, runtime=runtime, limit=5)
    assert first["stats"]["accounts"] == 1
    second = await run_phase(store=store, runtime=runtime, limit=5)
    assert second["stats"]["accounts"] == 0


@pytest.mark.asyncio
async def test_busy_session_is_skipped_not_failed(store, registry_row):
    runtime = FakeRuntime(None)
    result = await collect_media(runtime, store, registry_row, now=NOW)
    assert result["status"] == "skipped"
    assert result["completed"] is False
    assert _is_done(store, registry_row["account_id"]) is False
    assert verify(store) == []
