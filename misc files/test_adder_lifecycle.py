"""
Adder lifecycle test suite — context-manager correctness for account_context.

Verifies that the runtime Adder:
  * consumes account_context via ``async with ... as worker_account``
  * never awaits account_context() directly
  * performs SessionManager acquire/release ONLY through the context manager
  * keeps the context alive for the complete worker operation
  * releases resources on every failure path and on cancellation
  * never calls SessionManager.release_lease / _release_lease / release manually

Usage: python -m pytest test_adder_lifecycle.py -v
"""
import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telethon.tl.functions.channels import InviteToChannelRequest, JoinChannelRequest
from telethon.tl.functions.contacts import (
    AddContactRequest, DeleteContactsRequest, ImportContactsRequest,
)

import adder as adder_module
from adder import EnterpriseMemberAdder
from session_manager import SessionAlreadyOwnedError

pytest_plugins = ["pytest_asyncio"]

ACCOUNT = {
    "phone": "+15550000001",
    "status": "active",
    "session_string": "session_15550000001",
    "api_id": 12345,
    "api_hash": "abc123",
    "device_metadata": {
        "device_model": "PC 64bit",
        "system_version": "Windows 11",
        "app_version": "5.1.0",
    },
}

MEMBER = {"username": "alice", "user_id": "1", "access_hash": "0"}


def make_phone(n):
    return f"+1555000{n:04d}"


def make_lease(client, phone=ACCOUNT["phone"]):
    return SimpleNamespace(
        phone=str(phone),
        client=client,
        proxy_url="socks5://proxy-node:1080",
        proxy_id="proxy-1",
        proxy_lease_id="lease-1",
        owner="adder",
        worker_id=f"adder:{phone}",
        lease_id="L1",
        released=False,
    )


def good_client():
    """A client that connects, authorizes, resolves the target, and invites."""
    client = AsyncMock()
    client.is_connected = MagicMock(return_value=False)
    client.connect = AsyncMock()
    client.is_user_authorized = AsyncMock(return_value=True)
    client.get_me = AsyncMock(
        return_value=SimpleNamespace(id=1, username="me")
    )
    client.get_entity = AsyncMock(
        return_value=SimpleNamespace(id=987, access_hash=654321)
    )
    client.get_input_entity = AsyncMock(
        return_value=SimpleNamespace(id=1, access_hash=0)
    )
    return client


def make_members(n):
    return [
        {"username": f"u{i}", "user_id": str(i), "access_hash": "0"}
        for i in range(1, n + 1)
    ]


class FakeDB:
    def __init__(self):
        self.accounts = []
        self.members = []
        self.pages = []
        self.added = []
        self.failed = []
        self.revoked = []
        self.spam_parked = []
        self.module_parked = []
        self.processed = {}

    def park_spam_limited(self, phone, note, hours=24.0):
        self.spam_parked.append((str(phone), str(note), float(hours)))

    async def park_spam_limited_async(self, phone, note, hours=24.0):
        self.park_spam_limited(phone, note, hours)

    def park_module_rest(self, phone, module, note, hours=24.0):
        self.module_parked.append((str(phone), str(module), str(note), float(hours)))
        if str(module).lower() == "adder":
            self.spam_parked.append((str(phone), str(note), float(hours)))

    async def park_module_rest_async(self, phone, module, note, hours=24.0):
        self.park_module_rest(phone, module, note, hours)

    def _pending_members(self, rows):
        done = {"success_added", "already_member"}
        pending = []
        for member in rows:
            uid = str(member.get("user_id", "") or "").strip()
            uname = str(member.get("username", "") or "").strip().lstrip("@")
            if self.processed.get(uid) in done or self.processed.get(uname) in done:
                continue
            pending.append(member)
        return pending

    async def fetch_unprocessed_scraped_pool(self):
        return self._pending_members(self.members)

    async def get_active_target_sessions(self):
        return list(self.accounts)

    async def fetch_unprocessed_scraped_pool_paginated(self, skip, limit):
        if not self.pages:
            return []
        page, *rest = self.pages
        self.pages = rest
        return self._pending_members(page)

    async def count_scraped_data(self):
        return len(self.members)

    def log_addition_state(self, user_id, username, outcome):
        self.added.append((user_id, username, outcome))
        ident = str(user_id or "").strip() or str(username or "").strip()
        if ident:
            self.processed[ident] = str(outcome)

    def log_addition_states_bulk(self, rows):
        for uid, uname, outcome in rows:
            self.log_addition_state(uid, uname, outcome)
        return len(rows)

    def count_addition_outcomes(self, *outcomes):
        wanted = {str(o) for o in outcomes}
        return sum(1 for v in self.processed.values() if v in wanted)

    def mark_account_failed(self, phone, reason=""):
        self.failed.append((phone, reason))

    async def mark_account_failed_async(self, phone, reason="", spam_until=None):
        self.mark_account_failed(phone, reason)

    def mark_account_revoked(self, phone, reason=""):
        self.revoked.append((phone, reason))


class AcquireRecorder:
    """
    A proper @asynccontextmanager mock of SessionManager.acquire.

    Records enter/exit so tests can prove the whole worker lifecycle is
    wrapped by ``async with self.session_manager.acquire(...)``.
    """

    def __init__(self, lease, error=None):
        self.lease = lease
        self.error = error
        self.enter_count = 0
        self.exit_count = 0
        self.args = []

    @asynccontextmanager
    async def __call__(self, *args, **kwargs):
        self.enter_count += 1
        self.args.append((args, kwargs))
        if self.error is not None:
            raise self.error
        try:
            yield self.lease
        finally:
            self.exit_count += 1


def build_adder(db, recorder):
    session_manager = MagicMock()
    session_manager.acquire = recorder
    adder = EnterpriseMemberAdder(db=db, session_manager=session_manager)
    return session_manager, adder


async def run_pipeline(adder):
    return await adder.execute_adding_pipeline(
        "@target_group",
        update_callback=AsyncMock(),
        adder_state=None,
    )


@pytest.fixture(autouse=True)
def _fast_config():
    with patch.dict(
        adder_module.CONFIG,
        {
            "ADDER_MAX_WORKER_SESSIONS": 4,
            "ADDER_BATCH_SIZE": 10,
            "ADDER_MAX_CONCURRENT_BATCHES": 9,
            "ADDER_MAX_LIVE_ACCOUNTS": 12,
            "ADDER_CHAT_BAN_STOP_THRESHOLD": 3,
            "ADDER_SHORT_FLOOD_WAIT": 30,
            "ADDER_ACCOUNT_LAUNCH_DELAY": (0.0, 0.0),
            "ADDER_JOIN_SETTLE_DELAY": (0.0, 0.0),
            "ADDER_HUMAN_ADD_INTERVAL": (0.0, 0.0),
            "ADDER_CONTACT_PHASE_DELAY": (0.0, 0.0),
            "ADDER_CONTACT_IMPORT_ATTEMPTS": 3,
            "ADDER_BURST_ADD_LIMIT": 100000,
            "ADDER_BURST_COOLDOWN_TIME": (0.0, 0.001),
            "ADDER_PROGRESS_UPDATE_INTERVAL": 100000,
            "ADDER_LEASE_RETRY_DELAY": (0.0, 0.0),
            "ADDER_NO_PROXY_RETRY_DELAY": (0.0, 0.0),
            "ADDER_PROXY_STABILIZE_WAIT": 0.0,
            "DIRECTFALL_MAX_LIVE": 100,
            "DIRECTFALL_OFFLINE_WAIT": (0.0, 0.0),
            "DIRECTFALL_ACCOUNT_LAUNCH_DELAY": (0.0, 0.0),
            "DIRECTFALL_MEMBER_INTERVAL": (0.0, 0.0),
            "DIRECTFALL_ERROR_RETRY": (0.0, 0.0),
            "DIRECTFALL_JOIN_SETTLE": (0.0, 0.0),
        },
    ):
        yield


# ---------------------------------------------------------------------------
# Runtime: context manager lifecycle
# ---------------------------------------------------------------------------

class TestContextManagerLifecycle:

    @pytest.mark.asyncio
    async def test_context_manager_enters_exits(self):
        db = FakeDB()
        db.accounts = [ACCOUNT]
        db.members = [MEMBER]
        db.pages = []  # empty member queue -> worker still enters account_context

        client = good_client()
        recorder = AcquireRecorder(make_lease(client))
        _sm, adder = build_adder(db, recorder)

        await run_pipeline(adder)

        assert recorder.enter_count == 1
        assert recorder.exit_count == 1
        client.connect.assert_awaited_once()
        client.get_me.assert_awaited_once()
        assert adder.accounts_down == 0

    @pytest.mark.asyncio
    async def test_context_exit_releases_resources(self):
        db = FakeDB()
        db.accounts = [ACCOUNT]
        db.members = [MEMBER]
        db.pages = [[MEMBER]]

        client = good_client()
        recorder = AcquireRecorder(make_lease(client))
        session_manager, adder = build_adder(db, recorder)

        await run_pipeline(adder)

        assert recorder.exit_count == 1
        assert adder.total_added == 1
        assert db.added[-1] == ("1", "alice", "success_added")
        # Release went through the acquire context manager, never manual API.
        session_manager.release_lease.assert_not_called()
        session_manager._release_lease.assert_not_called()
        session_manager.release.assert_not_called()


# ---------------------------------------------------------------------------
# Runtime: successful account lifecycle
# ---------------------------------------------------------------------------

class TestSuccess:

    @pytest.mark.asyncio
    async def test_successful_account_lifecycle(self):
        db = FakeDB()
        db.accounts = [ACCOUNT]
        db.members = [MEMBER]
        db.pages = [[MEMBER]]

        client = good_client()
        recorder = AcquireRecorder(make_lease(client))
        _sm, adder = build_adder(db, recorder)

        result = await run_pipeline(adder)

        assert adder.total_added == 1
        assert adder.accounts_down == 0
        assert db.added[-1][2] == "success_added"
        assert "Added: 1" in result or "Added 1 members" in result
        # Lifecycle: connect -> authorize -> target prep -> member op -> exit.
        client.connect.assert_awaited_once()
        client.get_me.assert_awaited_once()
        client.get_input_entity.assert_awaited_once_with("alice")
        req_names = [
            type(c.args[0]).__name__
            for c in client.call_args_list
            if c.args
        ]
        assert "AddContactRequest" in req_names
        assert "JoinChannelRequest" in req_names
        assert "InviteToChannelRequest" in req_names
        assert "DeleteContactsRequest" in req_names
        assert req_names.index("AddContactRequest") < req_names.index("JoinChannelRequest")
        assert req_names.index("JoinChannelRequest") < req_names.index("InviteToChannelRequest")
        assert req_names.index("InviteToChannelRequest") < req_names.index("DeleteContactsRequest")
        assert recorder.enter_count == 1
        assert recorder.exit_count == 1


# ---------------------------------------------------------------------------
# Runtime: failure paths
# ---------------------------------------------------------------------------

class TestFailurePaths:

    @pytest.mark.asyncio
    async def test_client_connect_failure(self):
        db = FakeDB()
        db.accounts = [ACCOUNT]
        db.members = [MEMBER]
        db.pages = []

        client = good_client()
        client.is_connected = MagicMock(return_value=False)
        client.connect = AsyncMock(side_effect=OSError("connection refused"))
        recorder = AcquireRecorder(make_lease(client))
        _sm, adder = build_adder(db, recorder)

        await run_pipeline(adder)

        assert adder.accounts_down == 1
        client.connect.assert_awaited_once()
        assert db.failed == []
        # Even on failure the acquire context manager released the lease.
        assert recorder.enter_count == 1
        assert recorder.exit_count == 1

    @pytest.mark.asyncio
    async def test_authorization_failure(self):
        from adder import AdderState, generate_status_ui

        db = FakeDB()
        db.accounts = [ACCOUNT]
        db.members = [MEMBER]
        db.pages = []

        client = good_client()
        client.is_connected = MagicMock(return_value=True)
        client.is_user_authorized = AsyncMock(return_value=False)
        client.get_me = AsyncMock(return_value=None)
        recorder = AcquireRecorder(make_lease(client))
        _sm, adder = build_adder(db, recorder)
        state = AdderState(1, 1)

        await adder.execute_adding_pipeline(
            "@target_group",
            update_callback=AsyncMock(),
            adder_state=state,
        )

        assert adder.accounts_down == 1
        assert state.failures == 0
        assert "Failures             0" in generate_status_ui(state)
        client.get_me.assert_awaited_once()
        assert recorder.exit_count == 1
        assert db.failed
        assert ACCOUNT["phone"].replace("+", "") in str(db.failed[0][0]).replace("+", "")
        assert db.spam_parked == []
        assert db.module_parked == []

    @pytest.mark.asyncio
    async def test_get_me_profile_is_live_even_if_is_user_authorized_false(self):
        db = FakeDB()
        db.accounts = [ACCOUNT]
        db.members = [MEMBER]
        db.pages = [[MEMBER]]

        client = good_client()
        client.is_connected = MagicMock(return_value=True)
        client.is_user_authorized = AsyncMock(return_value=False)
        client.get_me = AsyncMock(
            return_value=SimpleNamespace(id=99, username="live")
        )
        recorder = AcquireRecorder(make_lease(client))
        _sm, adder = build_adder(db, recorder)

        await run_pipeline(adder)

        assert adder.accounts_down == 0
        assert adder.total_added == 1
        assert db.failed == []
        client.get_me.assert_awaited_once()
        client.is_user_authorized.assert_not_called()

    @pytest.mark.asyncio
    async def test_target_preparation_failure(self):
        db = FakeDB()
        db.accounts = [ACCOUNT]
        db.members = [MEMBER]
        db.pages = [[MEMBER]]

        client = good_client()
        client.is_connected = MagicMock(return_value=True)
        client.is_user_authorized = AsyncMock(return_value=True)
        calls = []

        async def _boom(request=None, *args, **kwargs):
            calls.append(request)
            if isinstance(request, JoinChannelRequest):
                raise PermissionError("join failed")
            return None

        client.side_effect = _boom
        client.get_entity = AsyncMock(side_effect=ValueError("entity not found"))
        recorder = AcquireRecorder(make_lease(client))
        _sm, adder = build_adder(db, recorder)

        await run_pipeline(adder)

        assert adder.accounts_down == 1
        assert calls and isinstance(calls[0], AddContactRequest)
        assert any(isinstance(c, JoinChannelRequest) for c in calls)
        assert recorder.exit_count == 1

    @pytest.mark.asyncio
    async def test_terminal_account_lease_none(self):
        db = FakeDB()
        db.accounts = [ACCOUNT]
        db.members = [MEMBER]
        db.pages = []

        recorder = AcquireRecorder(None)
        _sm, adder = build_adder(db, recorder)

        await run_pipeline(adder)

        # lease=None is resource starvation, not account death.
        assert adder.accounts_down == 0
        assert recorder.enter_count >= 1
        assert recorder.exit_count == recorder.enter_count


# ---------------------------------------------------------------------------
# Runtime: SessionAlreadyOwnedError and cancellation
# ---------------------------------------------------------------------------

class TestOwnershipAndCancellation:

    @pytest.mark.asyncio
    async def test_session_already_owned_error(self):
        db = FakeDB()
        db.accounts = [ACCOUNT]
        db.members = [MEMBER]
        db.pages = []

        recorder = AcquireRecorder(
            make_lease(good_client()),
            error=SessionAlreadyOwnedError("already owned by another worker"),
        )
        _sm, adder = build_adder(db, recorder)

        await run_pipeline(adder)

        assert adder.session_contention >= 1
        assert adder.accounts_down == 0
        assert recorder.enter_count >= 1
        # __aenter__ raised before the yield -> no body, no exit.
        assert recorder.exit_count == 0

    @pytest.mark.asyncio
    async def test_worker_cancellation_releases_via_context(self):
        db = FakeDB()
        db.accounts = [ACCOUNT]
        db.members = [MEMBER]
        db.pages = [[MEMBER]]

        client = good_client()
        started = []
        hold = asyncio.Event()

        async def _fake_call(request=None, *args, **kwargs):
            if isinstance(request, JoinChannelRequest):
                return None
            if isinstance(request, InviteToChannelRequest):
                started.append(1)
                await hold.wait()
                return None
            return None

        client.side_effect = _fake_call
        recorder = AcquireRecorder(make_lease(client))
        session_manager, adder = build_adder(db, recorder)

        task = asyncio.create_task(run_pipeline(adder))
        deadline = time.monotonic() + 5
        while not started and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert started, "worker never reached the invite stage"

        task.cancel()
        try:
            result = await asyncio.wait_for(task, timeout=5)
        except asyncio.CancelledError:
            result = None

        # Cancellation cleaned up through the context manager, not a manual call.
        assert isinstance(result, str)
        assert recorder.exit_count == 1
        session_manager.release_lease.assert_not_called()
        session_manager._release_lease.assert_not_called()


# ---------------------------------------------------------------------------
# Static contract: bad patterns must never appear in Adder runtime
# ---------------------------------------------------------------------------

class TestStaticContract:

    def _src(self):
        return Path(adder_module.__file__).read_text(encoding="utf-8")

    def test_account_context_consumed_exclusively_via_async_with(self):
        src = self._src()
        assert src.count("account_context(") == 2
        assert "async with account_context(account_doc, failure) as worker_account:" in src
        assert "await account_context(" not in src
        assert "await self.account_context(" not in src

    def test_acquire_is_used_as_context_manager_only(self):
        src = self._src()
        assert "async with self.session_manager.acquire(" in src
        assert "await self.session_manager.acquire(" not in src

    def test_no_manual_session_manager_release(self):
        src = self._src()
        assert "release_lease(" not in src
        assert "._release_lease(" not in src
        assert "await self.session_manager.release(" not in src

    def test_no_direct_client_construction_or_locks(self):
        src = self._src()
        assert "TelegramClient(" not in src
        assert "_create_client(" not in src
        assert "._create_client(" not in src
        assert "acquire_lock(" not in src
        assert "release_lock(" not in src
        assert "is_locked(" not in src

    def test_worker_account_never_used_after_context_exit(self):
        src = self._src()
        head = src.partition(
            "async with account_context(account_doc, failure) as worker_account:"
        )
        assert head[1], "account_context async-with block not found"
        _, _, tail = head[2].partition(
            "# Pipelined batches:"
        )
        # Everything after the per-account worker must not touch
        # worker_account / lease resources handed out by the context.
        assert "worker_account" not in tail
        assert '"lease"' not in tail

    @pytest.mark.asyncio
    async def test_runtime_never_releases_session_manually(self):
        db = FakeDB()
        db.accounts = [ACCOUNT]
        db.members = [MEMBER]
        db.pages = [[MEMBER]]

        client = good_client()
        recorder = AcquireRecorder(make_lease(client))
        session_manager, adder = build_adder(db, recorder)

        await run_pipeline(adder)

        assert adder.total_added == 1
        assert recorder.exit_count == 1
        assert session_manager.release_lease.call_count == 0
        assert session_manager._release_lease.call_count == 0
        assert session_manager.release.call_count == 0


class TestInviteFailureIsolation:

    @pytest.mark.asyncio
    async def test_chat_member_add_failed_skips_member_and_continues(self):
        class FakeAddFailed(Exception):
            def __str__(self):
                return "RPCError 400: CHAT_MEMBER_ADD_FAILED (caused by InviteToChannelRequest)"

        db = FakeDB()
        db.accounts = [ACCOUNT]
        first = {"username": "alice", "user_id": "1", "access_hash": "0"}
        second = {"username": "bob", "user_id": "2", "access_hash": "0"}
        db.members = [first, second]
        db.pages = [[first, second]]

        client = good_client()
        calls = {"n": 0}

        async def _fake_call(request=None, *args, **kwargs):
            if isinstance(request, JoinChannelRequest):
                return None
            if isinstance(request, InviteToChannelRequest):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise FakeAddFailed()
                return None
            return None

        client.side_effect = _fake_call
        recorder = AcquireRecorder(make_lease(client))
        _sm, adder = build_adder(db, recorder)

        result = await run_pipeline(adder)

        assert "Adder System Exception" not in result
        assert adder.total_added == 1
        outcomes = [row[2] for row in db.added]
        assert "add_failed" in outcomes
        assert "success_added" in outcomes
        assert recorder.exit_count == 1

    @pytest.mark.asyncio
    async def test_peer_flood_does_not_mark_account_failed(self):
        from telethon.errors import PeerFloodError

        db = FakeDB()
        db.accounts = [ACCOUNT]
        db.members = [MEMBER]
        db.pages = [[MEMBER]]

        client = good_client()

        async def _fake_call(request=None, *args, **kwargs):
            if isinstance(request, JoinChannelRequest):
                return None
            if isinstance(request, InviteToChannelRequest):
                raise PeerFloodError(request=None)
            return None

        client.side_effect = _fake_call
        recorder = AcquireRecorder(make_lease(client))
        _sm, adder = build_adder(db, recorder)

        await run_pipeline(adder)

        assert db.failed == []
        assert adder.flood_drops >= 1
        assert db.spam_parked
        assert db.spam_parked[0][2] == 24.0

    @pytest.mark.asyncio
    async def test_disconnect_reconnects_and_keeps_adding(self):
        db = FakeDB()
        db.accounts = [ACCOUNT]
        db.members = [MEMBER]
        db.pages = [[MEMBER]]
        client = good_client()
        client.is_connected = MagicMock(return_value=False)
        invites = {"n": 0}

        async def _fake_call(request=None, *args, **kwargs):
            if isinstance(request, JoinChannelRequest):
                return None
            if isinstance(request, InviteToChannelRequest):
                invites["n"] += 1
                if invites["n"] == 1:
                    raise RuntimeError("Cannot send requests while disconnected")
                return None
            return None

        client.side_effect = _fake_call
        recorder = AcquireRecorder(make_lease(client))
        _sm, adder = build_adder(db, recorder)
        await run_pipeline(adder)
        assert adder.total_added == 1
        client.connect.assert_awaited()
        assert db.failed == []
        assert adder.flood_drops == 0


class TestAccountWaves:
    """Batches: 10 accounts, max 2 in flight. Size from ceil(members/30)."""

    def _leases_for(self, accounts, succeed_then_flood):
        from telethon.errors import PeerFloodError

        leases = {}
        for acc in accounts:
            clean = acc["phone"].replace("+", "")
            remaining = {"n": succeed_then_flood[clean]}
            client = good_client()

            async def _fake_call(request=None, *args, _remaining=remaining, **kwargs):
                if isinstance(request, JoinChannelRequest):
                    return None
                if isinstance(request, InviteToChannelRequest):
                    if _remaining["n"] <= 0:
                        raise PeerFloodError(request=None)
                    _remaining["n"] -= 1
                    return None
                return None

            client.side_effect = _fake_call
            leases[clean] = make_lease(client, phone=acc["phone"])
        return leases

    def _adder_for(self, db, leases):
        class PerPhoneAcquire:
            def __init__(self, by_phone):
                self.by_phone = by_phone
                self.enter_count = 0
                self.exit_count = 0
                self.enters_by_phone = {}

            @asynccontextmanager
            async def __call__(self, phone, *args, **kwargs):
                self.enter_count += 1
                self.enters_by_phone[phone] = self.enters_by_phone.get(phone, 0) + 1
                try:
                    yield self.by_phone[phone]
                finally:
                    self.exit_count += 1

        recorder = PerPhoneAcquire(leases)
        session_manager = MagicMock()
        session_manager.acquire = recorder
        adder = EnterpriseMemberAdder(db=db, session_manager=session_manager)
        return recorder, adder

    @pytest.mark.asyncio
    async def test_wave_logs_actual_n_then_starts_next_unused_accounts(self):
        accounts = [
            {"phone": make_phone(1), "status": "active", "session_string": "s1"},
            {"phone": make_phone(2), "status": "active", "session_string": "s2"},
            {"phone": make_phone(3), "status": "active", "session_string": "s3"},
        ]
        members = make_members(90)
        succeed_then_flood = {
            "15550000001": 2,
            "15550000002": 3,
            "15550000003": 1,
        }

        db = FakeDB()
        db.accounts = accounts
        db.members = members
        db.pages = [members]
        recorder, adder = self._adder_for(
            db, self._leases_for(accounts, succeed_then_flood)
        )
        callback = AsyncMock()

        with patch.dict(
            adder_module.CONFIG,
            {
                "ADDER_BATCH_SIZE": 2,
                "ADDER_MAX_CONCURRENT_BATCHES": 1,
                "ADDER_MAX_WORKER_SESSIONS": 90,
            },
        ):
            result = await adder.execute_adding_pipeline(
                "@target_group",
                update_callback=callback,
                adder_state=None,
            )

        labels = [row["label"] for row in adder.batch_reports]
        added = [row["added"] for row in adder.batch_reports]
        assert adder.total_added == 6
        assert sum(added) == 6
        assert recorder.exit_count == recorder.enter_count == 3
        assert recorder.enters_by_phone.get("15550000001") == 1
        assert adder.accounts_down == 0
        assert "Added: 6" in result or "Added 6 members" in result
        assert db.failed == []

    @pytest.mark.asyncio
    async def test_next_batch_starts_while_current_batch_is_running(self):
        accounts = [
            {"phone": make_phone(i), "status": "active", "session_string": f"s{i}"}
            for i in range(1, 5)
        ]
        members = make_members(91)
        started = []
        barrier = asyncio.Barrier(4)

        db = FakeDB()
        db.accounts = accounts
        db.members = members
        db.pages = [members]

        leases = {}
        for acc in accounts:
            client = good_client()
            first = {"hit": False}

            async def _fake_call(request=None, *args, _first=first, **kwargs):
                if isinstance(request, JoinChannelRequest):
                    return None
                if isinstance(request, InviteToChannelRequest):
                    if not _first["hit"]:
                        _first["hit"] = True
                        started.append(1)
                        await barrier.wait()
                    from telethon.errors import PeerFloodError
                    raise PeerFloodError(request=None)
                return None

            client.side_effect = _fake_call
            leases[acc["phone"].replace("+", "")] = make_lease(
                client, phone=acc["phone"]
            )

        recorder, adder = self._adder_for(db, leases)
        events = []

        async def _cb(text):
            events.append(str(text))

        with patch.dict(
            adder_module.CONFIG,
            {
                "ADDER_BATCH_SIZE": 2,
                "ADDER_MAX_CONCURRENT_BATCHES": 2,
                "ADDER_MAX_WORKER_SESSIONS": 90,
            },
        ):
            result = await asyncio.wait_for(
                adder.execute_adding_pipeline(
                    "@target_group",
                    update_callback=_cb,
                    adder_state=None,
                ),
                timeout=5,
            )

        started_idx = next(
            i for i, t in enumerate(events) if "Batch B started" in t
        )
        finished_a = next(
            i for i, t in enumerate(events) if "Batch A added" in t
        )
        assert started_idx < finished_a
        assert adder.total_added == 0
        assert recorder.exit_count == recorder.enter_count == 4
        assert "Added: 0" in result or "flood-limited" in result.lower() or "Added 0" in result

    @pytest.mark.asyncio
    async def test_pipeline_caps_live_accounts_at_proxy_limit(self):
        accounts = [
            {"phone": make_phone(i), "status": "active", "session_string": f"s{i}"}
            for i in range(1, 6)
        ]
        members = make_members(90)
        succeed_then_flood = {
            acc["phone"].replace("+", ""): 100000 for acc in accounts
        }
        db = FakeDB()
        db.accounts = accounts
        db.members = members
        db.pages = [members]
        recorder, adder = self._adder_for(
            db, self._leases_for(accounts, succeed_then_flood)
        )
        adder.proxy_lease_manager = MagicMock()
        adder.proxy_lease_manager.usable_available_count.return_value = 2
        callback = AsyncMock()

        with patch.dict(
            adder_module.CONFIG,
            {
                "ADDER_BATCH_SIZE": 10,
                "ADDER_MAX_CONCURRENT_BATCHES": 9,
                "ADDER_MAX_WORKER_SESSIONS": 90,
            },
        ):
            await adder.execute_adding_pipeline(
                "@target_group",
                update_callback=callback,
                adder_state=None,
            )

        sizes = [row["accounts"] for row in adder.batch_reports]
        assert sizes[0] == 2
        assert max(sizes) <= 2
        assert recorder.enter_count == 2
        assert adder.total_added == 90
        assert recorder.exit_count == recorder.enter_count


    @pytest.mark.asyncio
    async def test_user_banned_in_channel_is_park_not_dead(self):
        from telethon.errors import UserBannedInChannelError

        db = FakeDB()
        db.accounts = [ACCOUNT]
        db.members = [MEMBER]
        db.pages = [[MEMBER]]
        client = good_client()

        async def _fake_call(request=None, *args, **kwargs):
            if isinstance(request, JoinChannelRequest):
                return None
            if isinstance(request, InviteToChannelRequest):
                raise UserBannedInChannelError(request=None)
            return None

        client.side_effect = _fake_call
        recorder = AcquireRecorder(make_lease(client))
        _sm, adder = build_adder(db, recorder)
        await run_pipeline(adder)

        assert db.failed == []
        assert adder.accounts_down == 0
        assert adder.chat_parks >= 1
        assert adder.flood_drops == 0
        assert db.spam_parked
        assert db.spam_parked[0][2] == 24.0

    @pytest.mark.asyncio
    async def test_chat_ban_wave_stops_further_batches(self):
        from telethon.errors import UserBannedInChannelError

        accounts = [
            {"phone": make_phone(i), "status": "active", "session_string": f"s{i}"}
            for i in range(1, 7)
        ]
        members = make_members(90)
        db = FakeDB()
        db.accounts = accounts
        db.members = members
        db.pages = [members]
        leases = {}
        for acc in accounts:
            client = good_client()

            async def _fake_call(request=None, *args, **kwargs):
                if isinstance(request, JoinChannelRequest):
                    return None
                if isinstance(request, InviteToChannelRequest):
                    raise UserBannedInChannelError(request=None)
                return None

            client.side_effect = _fake_call
            leases[acc["phone"].replace("+", "")] = make_lease(
                client, phone=acc["phone"]
            )
        recorder, adder = self._adder_for(db, leases)

        with patch.dict(
            adder_module.CONFIG,
            {
                "ADDER_BATCH_SIZE": 2,
                "ADDER_MAX_CONCURRENT_BATCHES": 1,
                "ADDER_MAX_LIVE_ACCOUNTS": 12,
                "ADDER_CHAT_BAN_STOP_THRESHOLD": 2,
                "ADDER_MAX_WORKER_SESSIONS": 90,
            },
        ):
            result = await adder.execute_adding_pipeline(
                "@target_group",
                update_callback=AsyncMock(),
                adder_state=None,
            )

        assert adder._stop_new_batches is False
        assert adder.accounts_down == 0
        assert recorder.enter_count >= 2
        assert db.spam_parked
        assert "Parked" in result or "Added:" in result

    @pytest.mark.asyncio
    async def test_invite_uses_username_not_stored_access_hash(self):
        db = FakeDB()
        member = {"username": "alice", "user_id": "42", "access_hash": "99"}
        db.accounts = [ACCOUNT]
        db.members = [member]
        db.pages = [[member]]
        client = good_client()
        recorder = AcquireRecorder(make_lease(client))
        _sm, adder = build_adder(db, recorder)
        await run_pipeline(adder)

        client.get_input_entity.assert_awaited_once_with("alice")
        assert adder.total_added == 1
        assert adder.total_skipped == 0

    @pytest.mark.asyncio
    async def test_hash_only_member_is_skipped_not_parked(self):
        db = FakeDB()
        member = {"username": "", "user_id": "42", "access_hash": "99"}
        db.accounts = [ACCOUNT]
        db.members = [member]
        db.pages = [[member]]
        client = good_client()
        recorder = AcquireRecorder(make_lease(client))
        _sm, adder = build_adder(db, recorder)
        await run_pipeline(adder)

        client.get_input_entity.assert_not_called()
        assert recorder.enter_count == 0
        assert adder.total_added == 0
        assert adder.total_skipped == 1
        assert db.module_parked == []
        assert db.spam_parked == []
        assert db.added[-1][2] == "invalid_identity"
        assert not any(
            c.args and isinstance(c.args[0], AddContactRequest)
            for c in client.call_args_list
        )

    @pytest.mark.asyncio
    async def test_contact_import_fails_three_times_parks_24h(self):
        db = FakeDB()
        db.accounts = [ACCOUNT]
        db.members = [MEMBER]
        db.pages = [[MEMBER]]
        client = good_client()

        async def _fake_call(request=None, *args, **kwargs):
            if isinstance(request, AddContactRequest):
                raise RuntimeError("import refused")
            return None

        client.side_effect = _fake_call
        recorder = AcquireRecorder(make_lease(client))
        _sm, adder = build_adder(db, recorder)
        await run_pipeline(adder)

        assert adder.total_added == 0
        assert db.failed == []
        assert db.module_parked
        assert db.module_parked[0][1] == "adder"
        add_calls = [
            c.args[0] for c in client.call_args_list
            if c.args and isinstance(c.args[0], AddContactRequest)
        ]
        assert len(add_calls) == 3
        assert not any(
            c.args and isinstance(c.args[0], JoinChannelRequest)
            for c in client.call_args_list
        )

    @pytest.mark.asyncio
    async def test_contact_id_invalid_skips_member_keeps_account(self):
        db = FakeDB()
        bad = {"username": "ghostuser", "user_id": "11", "access_hash": "99"}
        good = {"username": "alice", "user_id": "1", "access_hash": "0"}
        db.accounts = [ACCOUNT]
        db.members = [bad, good]
        db.pages = [[bad, good]]
        client = good_client()

        async def _fake_call(request=None, *args, **kwargs):
            if isinstance(request, AddContactRequest):
                ident = str(getattr(request, "first_name", "") or "")
                if ident == "ghostuser":
                    raise RuntimeError(
                        "The provided contact ID is invalid (caused by AddContactRequest)"
                    )
            return None

        client.side_effect = _fake_call

        async def _resolve(name):
            return SimpleNamespace(id=1 if name == "alice" else 11, access_hash=0)

        client.get_input_entity = AsyncMock(side_effect=_resolve)
        recorder = AcquireRecorder(make_lease(client))
        _sm, adder = build_adder(db, recorder)
        await run_pipeline(adder)

        assert adder.total_added == 1
        assert adder.total_skipped == 1
        assert db.module_parked == []
        assert db.spam_parked == []
        assert recorder.enter_count == 1
        outcomes = {row[0]: row[2] for row in db.added}
        assert outcomes["11"] == "invalid_identity"
        assert outcomes["1"] == "success_added"

    @pytest.mark.asyncio
    async def test_phone_member_imports_via_import_contacts(self):
        db = FakeDB()
        member = {
            "username": "",
            "user_id": "99",
            "access_hash": "1",
            "phone": "+919876543210",
        }
        db.accounts = [ACCOUNT]
        db.members = [member]
        db.pages = [[member]]
        client = good_client()

        async def _fake_call(request=None, *args, **kwargs):
            if isinstance(request, ImportContactsRequest):
                return SimpleNamespace(
                    users=[SimpleNamespace(id=99, access_hash=111)]
                )
            return None

        client.side_effect = _fake_call
        recorder = AcquireRecorder(make_lease(client))
        _sm, adder = build_adder(db, recorder)
        await run_pipeline(adder)

        assert adder.total_added == 1
        assert db.added[-1][2] == "success_added"
        reqs = [c.args[0] for c in client.call_args_list if c.args]
        assert any(isinstance(r, ImportContactsRequest) for r in reqs)
        assert not any(isinstance(r, AddContactRequest) for r in reqs)
        assert any(isinstance(r, JoinChannelRequest) for r in reqs)
        assert any(isinstance(r, InviteToChannelRequest) for r in reqs)
        assert any(isinstance(r, DeleteContactsRequest) for r in reqs)
        client.get_input_entity.assert_not_called()

    @pytest.mark.asyncio
    async def test_mixed_pool_invites_only_usernames_without_loading_ghosts(self):
        db = FakeDB()
        alice = {"username": "alice", "user_id": "1", "access_hash": "0"}
        bob = {"username": "bob", "user_id": "2", "access_hash": "0"}
        ghosts = [
            {"username": "", "user_id": str(10 + i), "access_hash": "99"}
            for i in range(5)
        ]
        members = [ghosts[0], alice, ghosts[1], bob, ghosts[2], ghosts[3], ghosts[4]]
        db.accounts = [
            {**ACCOUNT, "phone": make_phone(i), "session_string": f"s{i}"}
            for i in range(1, 6)
        ]
        db.members = members
        db.pages = [members]
        client = good_client()
        recorder = AcquireRecorder(make_lease(client))
        _sm, adder = build_adder(db, recorder)
        from adder import AdderState, generate_status_ui
        state = AdderState(0, 5)
        await adder.execute_adding_pipeline(
            "@target_group",
            update_callback=AsyncMock(),
            adder_state=state,
            requested_workers=5,
            direct_fall=True,
        )
        called = [c.args[0] for c in client.get_input_entity.await_args_list]
        assert set(called) == {"alice", "bob"}
        assert adder.total_added == 2
        assert adder.total_skipped == 5
        assert state.total_target == 2
        assert state.completed == 2
        assert state.skipped == 0
        assert state.filtered_no_username == 5
        ui = generate_status_ui(state)
        assert "Remaining            0" in ui
        assert "No username          5" in ui
        assert "678" not in ui
        assert 1 <= recorder.enter_count <= 2
        assert all(row[2] == "invalid_identity" for row in db.added if row[0] in {"10", "11", "12", "13", "14"})

    @pytest.mark.asyncio
    async def test_channel_private_on_invite_parks_without_burning_member(self):
        from telethon.errors import ChannelPrivateError

        db = FakeDB()
        db.accounts = [ACCOUNT]
        db.members = [MEMBER]
        db.pages = [[MEMBER]]
        client = good_client()
        invites = {"n": 0}

        async def _fake_call(request=None, *args, **kwargs):
            if isinstance(request, JoinChannelRequest):
                return None
            if isinstance(request, InviteToChannelRequest):
                invites["n"] += 1
                raise ChannelPrivateError(request=None)
            return None

        client.side_effect = _fake_call
        recorder = AcquireRecorder(make_lease(client))
        _sm, adder = build_adder(db, recorder)
        await run_pipeline(adder)

        assert invites["n"] >= 1
        assert adder.total_added == 0
        assert adder.accounts_down == 0
        assert adder.chat_parks >= 1
        assert all(row[2] != "rpc_skip" for row in db.added)
        assert db.failed == []

    @pytest.mark.asyncio
    async def test_channel_private_on_join_does_not_invite(self):
        from telethon.errors import ChannelPrivateError

        db = FakeDB()
        db.accounts = [ACCOUNT]
        db.members = [MEMBER]
        db.pages = [[MEMBER]]
        client = good_client()
        invites = []

        async def _fake_call(request=None, *args, **kwargs):
            if isinstance(request, JoinChannelRequest):
                raise ChannelPrivateError(request=None)
            if isinstance(request, InviteToChannelRequest):
                invites.append(1)
                return None
            return None

        client.side_effect = _fake_call
        recorder = AcquireRecorder(make_lease(client))
        _sm, adder = build_adder(db, recorder)
        await run_pipeline(adder)

        assert invites == []
        assert adder.total_added == 0
        assert adder.accounts_down == 0
        assert adder.chat_parks >= 1
        assert db.added == []


def test_channel_private_is_target_chat_stop():
    from telethon.errors import ChannelPrivateError
    from adder import _is_target_chat_stop

    err = ChannelPrivateError(request=None)
    assert _is_target_chat_stop(err) is True

    class NamedWrong(Exception):
        def __str__(self):
            return "The channel specified is private and you lack permission to access it"

    NamedWrong.__name__ = "ChannelPrivateError"
    assert _is_target_chat_stop(NamedWrong()) is True


def test_chat_member_add_failed_matcher_uses_rpc_text():
    from adder import _is_chat_member_add_failed

    class NamedWrong(Exception):
        def __str__(self):
            return "RPCError 400: CHAT_MEMBER_ADD_FAILED (caused by InviteToChannelRequest)"

    assert _is_chat_member_add_failed(NamedWrong()) is True
    assert _is_chat_member_add_failed(ValueError("nope")) is False


def test_batch_letter_sequence():
    from adder import _batch_letter

    assert _batch_letter(0) == "A"
    assert _batch_letter(1) == "B"
    assert _batch_letter(25) == "Z"
    assert _batch_letter(26) == "AA"


def test_status_ui_does_not_call_parks_excellent_when_adds_succeeded():
    from adder import AdderState, generate_status_ui

    state = AdderState(100, 12)
    state.completed = 44
    state.skipped = 10
    state.parked = 20
    state.failures = 0
    ui = generate_status_ui(state)
    assert "Excellent" in ui
    assert "Parked" in ui
    assert "24h parked" in ui
    assert "Remaining            46" in ui
    assert "Completion           54.0%" in ui
    state.filtered_no_username = 3536
    filtered_ui = generate_status_ui(state)
    assert "No username          3536" in filtered_ui
    assert "Remaining            46" in filtered_ui
    assert "678" not in filtered_ui
    state.resting = ["+15550000001 unavailable (24h rest) until 2099-01-01 00:00 · PeerFloodError"]
    rest_ui = generate_status_ui(state)
    assert "+15550000001 unavailable" in rest_ui
    assert "24h parked: 1" in rest_ui
    state.failures = 1
    assert "Warning" in generate_status_ui(state)


def test_plan_adder_accounts_uses_thirty_per_account():
    from adder import plan_adder_accounts

    assert plan_adder_accounts(0, 10) == 0
    assert plan_adder_accounts(1, 10) == 1
    assert plan_adder_accounts(30, 10) == 1
    assert plan_adder_accounts(31, 10) == 2
    assert plan_adder_accounts(300, 10) == 10
    assert plan_adder_accounts(301, 10) == 10
    assert plan_adder_accounts(301, 40) == 11
    assert plan_adder_accounts(600, 100) == 20


@pytest.mark.asyncio
async def test_unused_healthy_accounts_are_not_acquired():
    accounts = [
        {"phone": make_phone(i), "status": "active", "session_string": f"s{i}"}
        for i in range(1, 6)
    ]
    members = make_members(20)
    db = FakeDB()
    db.accounts = accounts
    db.members = members
    db.pages = [members]
    succeed = {acc["phone"].replace("+", ""): 100000 for acc in accounts}
    recorder, adder = TestAccountWaves()._adder_for(
        db, TestAccountWaves()._leases_for(accounts, succeed)
    )
    await adder.execute_adding_pipeline(
        "@target_group", update_callback=AsyncMock(), adder_state=None,
    )
    assert recorder.enter_count == 1
    assert adder.total_added == 20


@pytest.mark.asyncio
async def test_rested_account_is_replaced_from_spare():
    accounts = [
        {"phone": make_phone(i), "status": "active", "session_string": f"s{i}"}
        for i in range(1, 4)
    ]
    members = make_members(40)
    succeed_then_flood = {
        "15550000001": 0,
        "15550000002": 100000,
        "15550000003": 100000,
    }
    db = FakeDB()
    db.accounts = accounts
    db.members = members
    db.pages = [members]
    recorder, adder = TestAccountWaves()._adder_for(
        db, TestAccountWaves()._leases_for(accounts, succeed_then_flood)
    )
    with patch.dict(
        adder_module.CONFIG,
        {"ADDER_MAX_WORKER_SESSIONS": 90, "ADDER_BATCH_SIZE": 10},
    ):
        await adder.execute_adding_pipeline(
            "@target_group", update_callback=AsyncMock(), adder_state=None,
        )
    assert recorder.enter_count == 3
    assert recorder.enters_by_phone.get("15550000001") == 1
    assert adder.total_added == 40
    assert db.spam_parked
    assert adder.accounts_down == 0


@pytest.mark.asyncio
async def test_rested_account_is_never_acquired_again():
    accounts = [
        {"phone": make_phone(1), "status": "active", "session_string": "s1"},
        {"phone": make_phone(2), "status": "active", "session_string": "s2"},
        {"phone": make_phone(1), "status": "active", "session_string": "s1b"},
        {"phone": make_phone(3), "status": "active", "session_string": "s3"},
    ]
    members = make_members(90)
    succeed_then_flood = {
        "15550000001": 0,
        "15550000002": 100000,
        "15550000003": 100000,
    }
    db = FakeDB()
    db.accounts = accounts
    db.members = members
    db.pages = [members]
    leases = TestAccountWaves()._leases_for(
        [
            {"phone": make_phone(1), "status": "active", "session_string": "s1"},
            {"phone": make_phone(2), "status": "active", "session_string": "s2"},
            {"phone": make_phone(3), "status": "active", "session_string": "s3"},
        ],
        succeed_then_flood,
    )
    recorder, adder = TestAccountWaves()._adder_for(db, leases)
    with patch.dict(
        adder_module.CONFIG,
        {"ADDER_MAX_WORKER_SESSIONS": 90, "ADDER_BATCH_SIZE": 10},
    ):
        await adder.execute_adding_pipeline(
            "@target_group", update_callback=AsyncMock(), adder_state=None,
        )
    assert recorder.enters_by_phone.get("15550000001") == 1
    assert recorder.enters_by_phone.get("15550000002", 0) >= 1
    assert db.spam_parked
    assert adder.accounts_down == 0


@pytest.mark.asyncio
async def test_regular_add_does_not_enable_direct_fall():
    db = FakeDB()
    db.accounts = [ACCOUNT]
    db.members = [MEMBER]
    db.pages = [[MEMBER]]
    recorder = AcquireRecorder(make_lease(good_client()))
    _sm, adder = build_adder(db, recorder)
    await run_pipeline(adder)
    assert recorder.args
    assert recorder.args[0][1].get("allow_direct") is False
    assert adder._direct_fall is False


@pytest.mark.asyncio
async def test_directfall_peerflood_does_not_replace_rested_slot(caplog):
    import logging
    from telethon.errors import PeerFloodError
    from adder import AdderState

    db = FakeDB()
    accounts = [
        {"phone": make_phone(i), "status": "active", "session_string": f"s{i}"}
        for i in range(1, 4)
    ]
    members = make_members(8)
    db.accounts = accounts
    db.members = members
    db.pages = [members]
    client = good_client()

    async def _fake_call(request=None, *args, **kwargs):
        if isinstance(request, JoinChannelRequest):
            return None
        if isinstance(request, InviteToChannelRequest):
            raise PeerFloodError(request=None)
        return None

    client.side_effect = _fake_call
    recorder = AcquireRecorder(make_lease(client))
    _sm, adder = build_adder(db, recorder)
    state = AdderState(8, 3)
    with caplog.at_level(logging.INFO, logger="SuiteAdder"):
        await adder.execute_adding_pipeline(
            "@target_group",
            update_callback=AsyncMock(),
            adder_state=state,
            requested_workers=3,
            direct_fall=True,
        )
    assert "ADDER_ACCOUNT_REPLACE" not in caplog.text, caplog.text
    assert "ADDER_RESTRICT_RETRY" not in caplog.text, caplog.text
    assert db.module_parked
    assert all(row[1] == "adder" for row in db.module_parked)
    assert recorder.enter_count <= 3
    assert db.failed == []


@pytest.mark.asyncio
async def test_directfall_dead_marked_failed_next_live_fills_quota():
    from adder import AdderState, generate_status_ui

    accounts = [
        {"phone": make_phone(i), "status": "active", "session_string": f"s{i}"}
        for i in range(1, 6)
    ]
    members = make_members(8)
    db = FakeDB()
    db.accounts = accounts
    db.members = members
    db.pages = [members]
    dead = {make_phone(1), make_phone(2)}
    leases = {}
    for acc in accounts:
        client = good_client()
        if acc["phone"] in dead:
            client.is_user_authorized = AsyncMock(return_value=False)
            client.get_me = AsyncMock(return_value=None)
        leases[acc["phone"].replace("+", "")] = make_lease(client, phone=acc["phone"])
    recorder, adder = TestAccountWaves()._adder_for(db, leases)
    state = AdderState(8, 3)
    await adder.execute_adding_pipeline(
        "@target_group",
        update_callback=AsyncMock(),
        adder_state=state,
        requested_workers=3,
        direct_fall=True,
    )
    failed_phones = {
        str(phone).replace("+", "") for phone, _reason in db.failed
    }
    assert failed_phones == {"15550000001", "15550000002"}
    assert adder.accounts_down == 2
    assert state.failures == 0
    assert "Failures             0" in generate_status_ui(state)
    assert adder.accounts_acquired == 3
    assert recorder.enter_count == 5
    live_enters = [
        phone for phone in recorder.enters_by_phone
        if phone not in {"15550000001", "15550000002"}
    ]
    assert len(live_enters) == 3
    assert adder.total_added == 8
    assert db.spam_parked
    parked_phones = {str(row[0]).replace("+", "") for row in db.module_parked}
    assert "15550000001" not in parked_phones
    assert "15550000002" not in parked_phones


@pytest.mark.asyncio
async def test_directfall_peerflood_fills_from_leftover_live(caplog):
    import logging
    from telethon.errors import PeerFloodError
    from adder import AdderState

    accounts = [
        {"phone": make_phone(i), "status": "active", "session_string": f"s{i}"}
        for i in range(1, 6)
    ]
    members = make_members(8)
    db = FakeDB()
    db.accounts = accounts
    db.members = members
    db.pages = [members]
    leases = {}
    for acc in accounts:
        client = good_client()

        async def _fake_call(request=None, *args, **kwargs):
            if isinstance(request, JoinChannelRequest):
                return None
            if isinstance(request, InviteToChannelRequest):
                raise PeerFloodError(request=None)
            return None

        client.side_effect = _fake_call
        leases[acc["phone"].replace("+", "")] = make_lease(client, phone=acc["phone"])
    recorder, adder = TestAccountWaves()._adder_for(db, leases)
    state = AdderState(8, 3)
    with caplog.at_level(logging.INFO, logger="SuiteAdder"):
        await adder.execute_adding_pipeline(
            "@target_group",
            update_callback=AsyncMock(),
            adder_state=state,
            requested_workers=3,
            direct_fall=True,
        )
    assert "ADDER_ACCOUNT_REPLACE" not in caplog.text, caplog.text
    assert "ADDER_RESTRICT_RETRY" not in caplog.text, caplog.text
    assert recorder.enter_count == 5
    assert adder.accounts_acquired == 5
    assert set(recorder.enters_by_phone) == {
        "15550000001", "15550000002", "15550000003",
        "15550000004", "15550000005",
    }
    assert all(n == 1 for n in recorder.enters_by_phone.values())
    assert db.failed == []
    parked_phones = {str(row[0]).replace("+", "") for row in db.module_parked}
    assert parked_phones == set(recorder.enters_by_phone)


@pytest.mark.asyncio
async def test_directfall_acquire_uses_allow_direct_and_respects_live_cap():
    from adder import AdderState

    db = FakeDB()
    accounts = [
        {"phone": make_phone(i), "status": "active", "session_string": f"s{i}"}
        for i in range(1, 26)
    ]
    members = make_members(40)
    db.accounts = accounts
    db.members = members
    db.pages = [members]
    recorder = AcquireRecorder(make_lease(good_client()))
    _sm, adder = build_adder(db, recorder)
    state = AdderState(1, 20)
    with patch.dict(adder_module.CONFIG, {"DIRECTFALL_MAX_LIVE": 20}):
        await adder.execute_adding_pipeline(
            "@target_group",
            update_callback=AsyncMock(),
            adder_state=state,
            direct_fall=True,
        )
    assert adder._direct_fall is True
    assert state.max_workers == 20
    assert recorder.args
    assert recorder.args[0][1].get("allow_direct") is True
    assert adder.total_added == 40
    assert adder.accounts_acquired <= 20
    assert recorder.enter_count <= 20
    assert db.module_parked
    assert db.module_parked[0][1] == "adder"


@pytest.mark.asyncio
async def test_directfall_skips_proxy_even_when_pool_exists():
    from adder import AdderState

    db = FakeDB()
    db.accounts = [ACCOUNT]
    db.members = [MEMBER]
    db.pages = [[MEMBER]]
    recorder = AcquireRecorder(make_lease(good_client()))
    _sm, adder = build_adder(db, recorder)
    adder.proxy_lease_manager = MagicMock()
    adder.proxy_lease_manager.usable_available_count = MagicMock(return_value=98)
    state = AdderState(1, 1)
    await adder.execute_adding_pipeline(
        "@target_group",
        update_callback=AsyncMock(),
        adder_state=state,
        requested_workers=1,
        direct_fall=True,
    )
    assert recorder.args
    assert recorder.args[0][1].get("allow_direct") is True
    assert adder.total_added == 1


def test_resolve_public_and_private_tme_links():
    from scraper import MemberScraper

    scraper = MemberScraper(None)
    public = "https://t.me/PI_NETWORK_TElEGRAMOFFICIALGROUP"
    private = "https://t.me/+IJZNRn9LipE1Y2Q1"
    assert scraper.resolve_group_link(public) == (
        False, "PI_NETWORK_TElEGRAMOFFICIALGROUP",
    )
    assert scraper.resolve_group_link(public + "/") == (
        False, "PI_NETWORK_TElEGRAMOFFICIALGROUP",
    )
    assert scraper.resolve_group_link(public + "?boost") == (
        False, "PI_NETWORK_TElEGRAMOFFICIALGROUP",
    )
    assert scraper.resolve_group_link(private) == (True, "IJZNRn9LipE1Y2Q1")
    assert scraper.resolve_group_link("https://t.me/joinchat/IJZNRn9LipE1Y2Q1") == (
        True, "IJZNRn9LipE1Y2Q1",
    )
    assert scraper.resolve_group_link("@PI_NETWORK_TElEGRAMOFFICIALGROUP") == (
        False, "PI_NETWORK_TElEGRAMOFFICIALGROUP",
    )


@pytest.mark.asyncio
async def test_public_tme_link_joins_then_invites():
    from telethon.tl.functions.channels import InviteToChannelRequest

    db = FakeDB()
    db.accounts = [ACCOUNT]
    db.members = [MEMBER]
    db.pages = [[MEMBER]]
    client = good_client()
    join_then_invite = []

    async def _tg(req):
        join_then_invite.append(type(req).__name__)
        return SimpleNamespace()

    client.side_effect = _tg
    recorder = AcquireRecorder(make_lease(client))
    _sm, adder = build_adder(db, recorder)
    await adder.execute_adding_pipeline(
        "https://t.me/PI_NETWORK_TElEGRAMOFFICIALGROUP",
        update_callback=AsyncMock(),
        adder_state=None,
    )
    assert "JoinChannelRequest" in join_then_invite
    assert "InviteToChannelRequest" in join_then_invite
    assert join_then_invite.index("JoinChannelRequest") < join_then_invite.index(
        "InviteToChannelRequest"
    )
    join_req = next(
        c.args[0] for c in client.call_args_list
        if c.args and isinstance(c.args[0], JoinChannelRequest)
    )
    assert getattr(join_req, "channel", None) == "@PI_NETWORK_TElEGRAMOFFICIALGROUP"
    assert adder.total_added == 1


@pytest.mark.asyncio
async def test_private_plus_link_imports_then_invites():
    from telethon.tl.functions.messages import (
        CheckChatInviteRequest,
        ImportChatInviteRequest,
    )

    db = FakeDB()
    db.accounts = [ACCOUNT]
    db.members = [MEMBER]
    db.pages = [[MEMBER]]
    client = good_client()
    chat = SimpleNamespace(id=987, access_hash=654321)
    seen_hashes = []

    async def _tg(req):
        name = type(req).__name__
        if name == "CheckChatInviteRequest":
            seen_hashes.append(getattr(req, "hash", None))
            return SimpleNamespace()
        if name == "ImportChatInviteRequest":
            seen_hashes.append(getattr(req, "hash", None))
            return SimpleNamespace(chats=[chat])
        return SimpleNamespace()

    client.side_effect = _tg
    recorder = AcquireRecorder(make_lease(client))
    _sm, adder = build_adder(db, recorder)
    await adder.execute_adding_pipeline(
        "https://t.me/+IJZNRn9LipE1Y2Q1",
        update_callback=AsyncMock(),
        adder_state=None,
    )
    assert "IJZNRn9LipE1Y2Q1" in seen_hashes
    names = [type(c.args[0]).__name__ for c in client.call_args_list if c.args]
    assert "ImportChatInviteRequest" in names
    assert "JoinChannelRequest" not in names
    assert names.index("ImportChatInviteRequest") < names.index("InviteToChannelRequest")
    assert adder.total_added == 1


@pytest.mark.asyncio
async def test_directfall_queues_every_adder_free_account(caplog):
    import logging

    db = FakeDB()
    accounts = [
        {"phone": make_phone(i), "status": "active", "session_string": f"s{i}"}
        for i in range(1, 26)
    ]
    members = make_members(40)
    db.accounts = accounts
    db.members = members
    db.pages = [members]
    recorder = AcquireRecorder(make_lease(good_client()))
    _sm, adder = build_adder(db, recorder)
    with caplog.at_level(logging.INFO, logger="SuiteAdder"):
        await adder.execute_adding_pipeline(
            "@target_group",
            update_callback=AsyncMock(),
            adder_state=None,
            direct_fall=True,
        )
    assert any(
        "accounts_needed=25/25" in rec.message for rec in caplog.records
    ), caplog.text


@pytest.mark.asyncio
async def test_directfall_requested_count_uses_only_that_many_accounts(caplog):
    import logging
    from adder import AdderState

    db = FakeDB()
    accounts = [
        {"phone": make_phone(i), "status": "active", "session_string": f"s{i}"}
        for i in range(1, 26)
    ]
    members = make_members(40)
    db.accounts = accounts
    db.members = members
    db.pages = [members]
    recorder = AcquireRecorder(make_lease(good_client()))
    _sm, adder = build_adder(db, recorder)
    state = AdderState(1, 20)
    with caplog.at_level(logging.INFO, logger="SuiteAdder"):
        await adder.execute_adding_pipeline(
            "@target_group",
            update_callback=AsyncMock(),
            adder_state=state,
            requested_workers=7,
            direct_fall=True,
        )
    assert any("accounts_needed=7/25" in rec.message for rec in caplog.records), caplog.text
    assert any("unused_spares=0" in rec.message for rec in caplog.records), caplog.text
    assert any("requested=7 -> max_live=7" in rec.message for rec in caplog.records), caplog.text
    assert state.max_workers == 7
    assert recorder.enter_count == 7
    assert adder.accounts_acquired == 7


@pytest.mark.asyncio
async def test_directfall_requested_30_runs_30_live(caplog):
    import logging
    from adder import AdderState

    db = FakeDB()
    accounts = [
        {"phone": make_phone(i), "status": "active", "session_string": f"s{i}"}
        for i in range(1, 31)
    ]
    members = make_members(80)
    db.accounts = accounts
    db.members = members
    db.pages = [members]
    recorder = AcquireRecorder(make_lease(good_client()))
    _sm, adder = build_adder(db, recorder)
    state = AdderState(1, 20)
    with caplog.at_level(logging.INFO, logger="SuiteAdder"):
        await adder.execute_adding_pipeline(
            "@target_group",
            update_callback=AsyncMock(),
            adder_state=state,
            requested_workers=30,
            direct_fall=True,
        )
    assert any("accounts_needed=30/30" in rec.message for rec in caplog.records), caplog.text
    assert any("requested=30 -> max_live=30" in rec.message for rec in caplog.records), caplog.text
    assert state.max_workers == 30


def test_scraper_username_rejects_empty_and_none():
    from adder import scraper_username

    assert scraper_username({"username": "alice"}) == "alice"
    assert scraper_username({"username": "@bob"}) == "bob"
    assert scraper_username({"username": ""}) == ""
    assert scraper_username({"username": "None"}) == ""
    assert scraper_username({"username": "null"}) == ""
    assert scraper_username({"user_id": "42", "access_hash": "99"}) == ""
    assert scraper_username({"username": "7860819423"}) == ""
    assert scraper_username({"username": "1234567890"}) == ""


def test_member_phone_from_digit_username_not_user_id():
    from adder import _member_phone

    assert _member_phone({"username": "9876543210"}) == "9876543210"
    assert _member_phone({"username": "alice"}) == ""
    assert _member_phone({"user_id": "9876543210"}) == ""
    assert _member_phone({"phone": "+919876543210"}) == "919876543210"


def test_dead_session_exception_helper():
    from adder import _is_dead_session_exception
    from telethon.errors import AuthKeyUnregisteredError, PeerFloodError

    assert _is_dead_session_exception(ValueError("Session Unauthorized/Dead"))
    assert _is_dead_session_exception(AuthKeyUnregisteredError(request=None))
    assert not _is_dead_session_exception(OSError("connection refused"))
    assert not _is_dead_session_exception(PeerFloodError(request=None))
    assert not _is_dead_session_exception(PermissionError("join failed"))


def test_directfall_command_delay_defaults_are_10_to_30s():
    from pathlib import Path

    text = Path(__file__).resolve().parents[1].joinpath("config.py").read_text(encoding="utf-8")
    assert '"DIRECTFALL_OFFLINE_WAIT": (10, 30)' in text
    assert '"DIRECTFALL_ACCOUNT_LAUNCH_DELAY": (10, 30)' in text
    assert '"DIRECTFALL_JOIN_SETTLE": (0, 0)' in text


@pytest.mark.asyncio
async def test_invite_strips_at_from_scraper_username():
    db = FakeDB()
    member = {"username": "@alice", "user_id": "42", "access_hash": "99"}
    db.accounts = [ACCOUNT]
    db.members = [member]
    db.pages = [[member]]
    client = good_client()
    recorder = AcquireRecorder(make_lease(client))
    _sm, adder = build_adder(db, recorder)
    await run_pipeline(adder)
    client.get_input_entity.assert_awaited_once_with("alice")
    assert adder.total_added == 1


@pytest.mark.asyncio
async def test_dashboard_keeps_no_username_count_from_processed_history():
    from adder import AdderState, generate_status_ui

    db = FakeDB()
    ghosts = [
        {"username": "", "user_id": str(10 + i), "access_hash": "99"}
        for i in range(5)
    ]
    db.accounts = [ACCOUNT]
    db.members = [MEMBER] + ghosts
    db.pages = [[MEMBER]]
    for ghost in ghosts:
        db.log_addition_state(ghost["user_id"], "", "invalid_identity")
    client = good_client()
    recorder = AcquireRecorder(make_lease(client))
    _sm, adder = build_adder(db, recorder)
    state = AdderState(0, 1)
    await adder.execute_adding_pipeline(
        "@target_group",
        update_callback=AsyncMock(),
        adder_state=state,
        requested_workers=1,
        direct_fall=True,
    )
    assert state.total_target == 1
    assert state.completed == 1
    assert state.skipped == 0
    assert state.filtered_no_username == 5
    ui = generate_status_ui(state)
    assert "No username          5" in ui
    assert "Remaining            0" in ui


@pytest.mark.asyncio
async def test_second_campaign_does_not_requeue_already_added_member():
    db = FakeDB()
    db.accounts = [ACCOUNT]
    db.members = [MEMBER]
    db.pages = [[MEMBER]]
    client = good_client()
    recorder = AcquireRecorder(make_lease(client))
    _sm, adder = build_adder(db, recorder)
    first = await run_pipeline(adder)
    assert adder.total_added == 1
    assert db.processed.get("1") == "success_added"

    db.pages = [[MEMBER]]
    client2 = good_client()
    recorder2 = AcquireRecorder(make_lease(client2))
    _sm2, adder2 = build_adder(db, recorder2)
    second = await run_pipeline(adder2)
    client2.get_input_entity.assert_not_called()
    client2.connect.assert_not_called()
    assert recorder2.enter_count == 0
    assert adder2.total_added == 0
    assert "already processed" in second.lower() or "Aborted" in second
    assert "Pehle `/scrape`" not in second


@pytest.mark.asyncio
async def test_pool_fetch_error_does_not_ask_to_rescrape():
    db = FakeDB()
    db.accounts = [ACCOUNT]
    db.members = make_members(5)

    async def boom(*_args, **_kwargs):
        raise ConnectionError("SSL handshake failed")

    db.fetch_unprocessed_scraped_pool = boom
    db.fetch_unprocessed_scraped_pool_paginated = boom
    recorder = AcquireRecorder(make_lease(good_client()))
    _sm, adder = build_adder(db, recorder)
    result = await run_pipeline(adder)
    assert "ConnectionError" in result
    assert "`5`" in result
    assert "zaroorat nahi" in result
    assert "Pehle `/scrape`" not in result
    assert recorder.enter_count == 0


@pytest.mark.asyncio
async def test_already_processed_pool_reports_existing_count():
    db = FakeDB()
    db.accounts = [ACCOUNT]
    db.members = [MEMBER]
    db.pages = [[MEMBER]]
    db.log_addition_state("1", "alice", "success_added")
    recorder = AcquireRecorder(make_lease(good_client()))
    _sm, adder = build_adder(db, recorder)
    result = await run_pipeline(adder)
    assert "`1`" in result
    assert "already processed" in result.lower()
    assert "Pehle `/scrape`" not in result
    assert recorder.enter_count == 0


@pytest.mark.asyncio
async def test_invalid_identity_username_is_retried():
    db = FakeDB()
    member = {"username": "alice", "user_id": "1", "access_hash": "0"}
    db.accounts = [ACCOUNT]
    db.members = [member]
    db.pages = [[member]]
    db.log_addition_state("1", "alice", "invalid_identity")
    client = good_client()
    recorder = AcquireRecorder(make_lease(client))
    _sm, adder = build_adder(db, recorder)
    result = await run_pipeline(adder)
    assert adder.total_added == 1
    assert recorder.enter_count == 1
    assert "already processed" not in result.lower()
    assert "Aborted" not in result or "Added" in result


@pytest.mark.asyncio
async def test_digit_username_imports_via_phonebook():
    db = FakeDB()
    member = {"username": "9876543210", "user_id": "55", "access_hash": "1"}
    db.accounts = [ACCOUNT]
    db.members = [member]
    db.pages = [[member]]
    client = good_client()

    async def _fake_call(request=None, *args, **kwargs):
        if isinstance(request, ImportContactsRequest):
            return SimpleNamespace(users=[SimpleNamespace(id=55, access_hash=111)])
        return None

    client.side_effect = _fake_call
    recorder = AcquireRecorder(make_lease(client))
    _sm, adder = build_adder(db, recorder)
    await run_pipeline(adder)
    assert adder.total_added == 1
    reqs = [c.args[0] for c in client.call_args_list if c.args]
    assert any(isinstance(r, ImportContactsRequest) for r in reqs)
    assert not any(isinstance(r, AddContactRequest) for r in reqs)
    client.get_input_entity.assert_not_called()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])