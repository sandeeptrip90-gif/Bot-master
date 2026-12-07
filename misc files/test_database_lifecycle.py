"""
PATCH #9 Test Suite — database / MongoDB final hardening.

Covers the SuiteDatabase hardening delivered in PATCH #9:
  - Atomic conditional status transitions (compare-and-set) and the
    single-winner guarantee under concurrent writers.
  - Terminal-status immutability through the blind update path.
  - Thread-safe TTL cache (monotonic timestamps, maxsize eviction,
    pattern invalidation, concurrency stress).
  - Async hot paths that offload blocking Mongo I/O to a worker thread
    (run_in_executor) with no loop blocking / no deadlock under gather.
  - Secret hygiene: OTP bodies are never persisted nor logged; 2FA
    passwords are never persisted; proxy passwords/usernames are never
    persisted; masked OTP reads redact legacy records.
  - Lifecycle: close() is idempotent, tolerates AutoReconnect, and every
    operation fails predictably after close.
  - Phone normalization and bulk compare-and-set batching.

Run:        python -m pytest test_database_lifecycle.py -v
Baselines:  python -m pytest test_main_bot_lifecycle.py \
                test_p0_*.py test_proxy_lease.py \
                test_adder_lifecycle.py test_dmsender_lifecycle.py \
                test_videochat_lifecycle.py -q
"""
import asyncio
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from enum import Enum
from unittest.mock import AsyncMock, patch

import pytest
from pymongo import UpdateOne
from pymongo.errors import DuplicateKeyError

pytest_plugins = ["pytest_asyncio"]

import database


class AccountStatus(str, Enum):
    """Mirror of main_bot.AccountStatus for the backward-compat call shape."""

    AUTH_KEY_DUPLICATED = "auth_key_duplicated"
    REVOKED = "revoked"


# ---------------------------------------------------------------------------
# Atomic-in-memory Mongo fakes
# ---------------------------------------------------------------------------

class _UpdateResult:
    def __init__(self, matched=0, modified=0, upserted_id=None):
        self.matched_count = matched
        self.modified_count = modified
        self.upserted_id = upserted_id


class _BulkResult:
    def __init__(self, matched=0, modified=0, upserted=0, upserted_ids=()):
        self.matched_count = matched
        self.modified_count = modified
        self.upserted_count = upserted
        self.upserted_ids = upserted_ids


class _FakeCursor:
    def __init__(self, docs):
        self._docs = docs

    def sort(self, key, direction):
        self._docs.sort(
            key=lambda d: d.get(key, 0),
            reverse=(direction == -1),
        )
        return self

    def skip(self, n):
        self._docs = self._docs[max(0, int(n)):]
        return self

    def limit(self, n):
        self._docs = self._docs[:n]
        return self

    def __iter__(self):
        return iter(self._docs)


class FakeCollection:
    """Thread-safe in-memory Mongo stand-in with per-document atomic updates.

    update_one serializes under a lock and applies the filter exactly like a
    single atomic write in MongoDB, so compare-and-set races are preserved.
    Optional ``race_upserts`` simulates the upsert duplicate-key insert race.
    """

    def __init__(self, docs=None, sleep=0.0, record_thread=False,
                 thread_ids=None, race_upserts=None):
        self._docs = [dict(d) for d in (docs or [])]
        self._lock = threading.RLock()
        self._sleep = float(sleep)
        self._record_thread = record_thread
        self._thread_ids = thread_ids if thread_ids is not None else []
        self._race_upserts = dict(race_upserts or {})

    @property
    def docs(self):
        with self._lock:
            return [dict(d) for d in self._docs]

    def _annotate_thread(self):
        if self._record_thread:
            self._thread_ids.append(threading.get_ident())

    def _maybe_sleep(self):
        if self._sleep:
            time.sleep(self._sleep)

    def by_phone(self, phone):
        for d in self.docs:
            if d.get("phone") == phone:
                return d
        return None

    def set_status(self, phone, status):
        with self._lock:
            for d in self._docs:
                if d.get("phone") == phone:
                    d["status"] = status
                    return True
            return False

    @staticmethod
    def _matches(doc, query):
        if not query:
            return True
        if "$or" in query:
            clauses = query.get("$or") or []
            if not any(FakeCollection._matches(doc, clause) for clause in clauses):
                return False
            rest = {k: v for k, v in query.items() if k != "$or"}
            return FakeCollection._matches(doc, rest)
        for key, cond in query.items():
            if isinstance(cond, dict):
                if "$exists" in cond:
                    present = key in doc
                    if bool(cond["$exists"]) != present:
                        return False
                    continue
                inn = cond.get("$in")
                nin = cond.get("$nin")
                if inn is not None and doc.get(key) not in inn:
                    return False
                if nin is not None and doc.get(key) in nin:
                    return False
                continue
            if doc.get(key) != cond:
                return False
        return True

    def find_one(self, query=None, projection=None):
        self._maybe_sleep()
        self._annotate_thread()
        with self._lock:
            for d in self._docs:
                if self._matches(d, query or {}):
                    if projection:
                        return {
                            k: d.get(k) for k in projection if projection[k]
                        }
                    return dict(d)
            return None

    def count_documents(self, query=None):
        self._maybe_sleep()
        self._annotate_thread()
        with self._lock:
            return sum(1 for d in self._docs if self._matches(d, query or {}))

    def find(self, query=None, projection=None):
        self._maybe_sleep()
        self._annotate_thread()
        with self._lock:
            docs = [dict(d) for d in self._docs
                    if self._matches(d, query or {})]
            if projection:
                docs = [
                    {k: d.get(k) for k in projection if projection[k]}
                    for d in docs
                ]
        return _FakeCursor(docs)

    def insert_one(self, doc):
        self._maybe_sleep()
        self._annotate_thread()
        with self._lock:
            self._docs.append(dict(doc))
            return None

    @staticmethod
    def _apply_set(doc, update):
        if "$set" in update:
            doc.update(update["$set"])

    def update_one(self, query, update, upsert=False):
        self._maybe_sleep()
        self._annotate_thread()
        with self._lock:
            for d in self._docs:
                if self._matches(d, query):
                    self._apply_set(d, update)
                    return _UpdateResult(matched=1, modified=1)
            if upsert:
                phone = query.get("phone")
                if phone and self._race_upserts.pop(phone, False):
                    self._docs.append({"phone": phone})
                    raise DuplicateKeyError("simulated upsert insert race")
                new_doc = {}
                for k, v in query.items():
                    if not isinstance(v, dict):
                        new_doc[k] = v
                new_doc.update(update.get("$set", {}))
                new_doc.update(update.get("$setOnInsert", {}))
                self._docs.append(new_doc)
                return _UpdateResult(matched=0, modified=0,
                                     upserted_id=new_doc.get("_id"))
            return _UpdateResult(matched=0, modified=0)

    def bulk_write(self, operations, ordered=False):
        self._maybe_sleep()
        self._annotate_thread()
        matched = modified = upserted = 0
        with self._lock:
            for op in operations:
                query = op._filter
                update = op._doc
                ups = getattr(op, "_upsert", False)
                hit = next(
                    (d for d in self._docs if self._matches(d, query)), None
                )
                if hit is not None:
                    matched += 1
                    modified += 1
                    self._apply_set(hit, update)
                elif ups:
                    new_doc = {}
                    for k, v in query.items():
                        if not isinstance(v, dict):
                            new_doc[k] = v
                    new_doc.update(update.get("$set", {}))
                    new_doc.update(update.get("$setOnInsert", {}))
                    self._docs.append(new_doc)
                    matched += 1
                    upserted += 1
        return _BulkResult(matched=matched, modified=modified,
                           upserted=upserted)


def make_db(src_docs=None, otp_docs=None, sleep=0.0, record_thread=False,
            thread_ids=None, race_upserts=None):
    """Build a SuiteDatabase instance without touching __init__/_init_mongo."""
    db = database.SuiteDatabase.__new__(database.SuiteDatabase)
    db._closed = False
    db._session_cache = database.TTLCache(maxsize=256, ttl=30)
    db._stats_cache = database.TTLCache(maxsize=8, ttl=30)
    db.src_accounts = FakeCollection(
        docs=src_docs, sleep=sleep, record_thread=record_thread,
        thread_ids=thread_ids, race_upserts=race_upserts,
    )
    db.session_backups = FakeCollection()
    db.otp_logs = FakeCollection(docs=otp_docs)
    db.scraped_members = FakeCollection()
    db.processed_history = FakeCollection()
    db.suite_settings = FakeCollection()
    db.client = None
    return db


# ---------------------------------------------------------------------------
# 1. Atomic conditional status transitions
# ---------------------------------------------------------------------------

def test_unconditional_set_account_state_single_atomic_update():
    db = make_db(src_docs=[{"phone": "1", "status": "active"}])
    assert db.set_account_state("1", "banned") is True
    assert db.src_accounts.by_phone("1")["status"] == "banned"


def test_conditional_set_account_state_applies_for_expected_state():
    db = make_db(src_docs=[{"phone": "1", "status": "active"}])
    ok = db.set_account_state("1", "inactive", expected_states=["active"])
    assert ok is True
    assert db.src_accounts.by_phone("1")["status"] == "inactive"


def test_conditional_set_account_state_rejected_when_status_not_expected():
    db = make_db(src_docs=[{"phone": "1", "status": "auth_key_duplicated"}])
    ok = db.set_account_state(
        "1", "active", expected_states=["active", "inactive"]
    )
    assert ok is False
    assert db.src_accounts.by_phone("1")["status"] == "auth_key_duplicated"


def test_set_account_state_backward_compatible_main_bot_call_shape():
    db = make_db(src_docs=[{"phone": "1", "status": "active"}])
    ok = db.set_account_state("1", AccountStatus.AUTH_KEY_DUPLICATED)
    assert ok is True
    assert (db.src_accounts.by_phone("1")["status"]
            == AccountStatus.AUTH_KEY_DUPLICATED.value)


def test_concurrent_conditional_transitions_have_single_winner():
    db = make_db(src_docs=[{"phone": "1", "status": "active"}])
    barrier = threading.Barrier(2)
    flags = []

    def worker(target):
        barrier.wait()
        flags.append(db.set_account_state(
            "1", target, expected_states=["active"]
        ))

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(worker, "revoked")
        f2 = pool.submit(worker, "quarantined")
        f1.result()
        f2.result()

    assert flags.count(True) == 1
    assert db.src_accounts.by_phone("1")["status"] in ("revoked", "quarantined")


def test_update_session_status_never_reactivates_terminal():
    db = make_db(src_docs=[{
        "phone": "1", "status": "auth_key_duplicated", "session_string": "sess",
    }])
    db.update_session_status("1", "active", "new-session")
    doc = db.src_accounts.by_phone("1")
    assert doc["status"] == "auth_key_duplicated"
    assert doc.get("session_string") == "sess"

    db.update_session_status("1", "revoked")
    assert db.src_accounts.by_phone("1")["status"] == "revoked"


def test_mark_account_failed_never_overwrites_terminal():
    db = make_db(src_docs=[{
        "phone": "1", "status": "revoked", "session_string": "sess",
    }])
    db.mark_account_failed("1", "PeerFloodError")
    assert db.src_accounts.by_phone("1")["status"] == "revoked"

    db = make_db(src_docs=[{
        "phone": "2", "status": "active", "session_string": "sess",
    }])
    db.mark_account_failed("2", "PeerFloodError")
    assert db.src_accounts.by_phone("2")["status"] == "failed"


def test_restore_session_from_backup_explicitly_reactivates_terminal_record():
    db = make_db(src_docs=[{
        "phone": "1", "status": "permanently_failed", "session_string": "old-sess",
    }])

    assert db.restore_session_from_backup(
        "1", "backup-sess", "spam restriction restore"
    ) is True

    doc = db.src_accounts.by_phone("1")
    assert doc["status"] == "failed"
    assert doc["session_string"] == "backup-sess"
    assert doc["session"] == "backup-sess"
    assert doc["revocation_reason"] == "spam restriction restore"


def test_update_session_status_cannot_lift_banned_but_promote_can():
    db = make_db(src_docs=[{
        "phone": "1", "status": "banned", "session_string": "sess",
    }])
    db.update_session_status("1", "active", "sess")
    assert db.src_accounts.by_phone("1")["status"] == "banned"

    assert db.promote_authorized_account("1", "sess-live") is True
    doc = db.src_accounts.by_phone("1")
    assert doc["status"] == "active"
    assert doc["session_string"] == "sess-live"


def test_promote_authorized_account_never_lifts_auth_key_duplicated():
    db = make_db(src_docs=[{
        "phone": "1", "status": "auth_key_duplicated", "session_string": "sess",
    }])
    assert db.promote_authorized_account("1", "sess-live") is False
    assert db.src_accounts.by_phone("1")["status"] == "auth_key_duplicated"


def test_unquarantine_restores_banned_and_revoked_with_session():
    db = make_db(src_docs=[
        {"phone": "1", "status": "banned", "session_string": "sess-1"},
        {"phone": "2", "status": "revoked", "session": "sess-2"},
        {"phone": "3", "status": "auth_key_duplicated", "session_string": "sess-3"},
        {"phone": "4", "status": "revoked", "session_string": ""},
        {"phone": "5", "status": "failed", "session_string": "sess-5"},
    ])
    stats = db.unquarantine_recoverable_sessions()
    assert stats["restored"] == 2
    assert stats["skipped_permanent"] == 1
    assert stats["no_session"] == 1
    assert db.src_accounts.by_phone("1")["status"] == "failed"
    assert db.src_accounts.by_phone("2")["status"] == "failed"
    assert db.src_accounts.by_phone("3")["status"] == "auth_key_duplicated"
    assert db.src_accounts.by_phone("4")["status"] == "revoked"
    assert db.src_accounts.by_phone("5")["status"] == "failed"


def test_unquarantine_uses_backup_when_live_session_missing():
    db = make_db(src_docs=[{
        "phone": "1", "status": "quarantined", "session_string": "",
    }])
    db.session_backups.insert_one({
        "phone": "1",
        "session_snapshot": "backup-sess",
        "backup_created_at": 2,
    })
    stats = db.unquarantine_recoverable_sessions()
    assert stats["restored"] == 1
    doc = db.src_accounts.by_phone("1")
    assert doc["status"] == "failed"
    assert doc["session_string"] == "backup-sess"


def test_update_session_status_rejects_reason_text_as_session():
    reason = (
        "Account terminated: you're banned from sending messages in "
        "supergroups/channels (caused by invokewit"
    )
    db = make_db(src_docs=[{
        "phone": "1", "status": "active", "session_string": "good-sess",
        "session": "good-sess",
    }])
    db.update_session_status("1", "failed", reason)
    doc = db.src_accounts.by_phone("1")
    assert doc["status"] == "failed"
    assert doc["session_string"] == "good-sess"
    assert doc["session"] == "good-sess"
    assert "Account terminated" in doc.get("revocation_reason", "")


def test_repair_replaces_reason_text_from_backup_without_changing_status():
    reason = (
        "Account terminated: you're banned from sending messages in "
        "supergroups/channels (caused by invokewit"
    )
    db = make_db(src_docs=[{
        "phone": "1",
        "status": "failed",
        "session_string": reason,
        "session": reason,
        "last_error": "invalid_session_string",
    }])
    db.session_backups.insert_one({
        "phone": "1",
        "session_snapshot": "real-backup-sess",
        "backup_created_at": 9,
    })
    stats = db.repair_corrupted_session_strings()
    assert stats["repaired"] == 1
    doc = db.src_accounts.by_phone("1")
    assert doc["status"] == "failed"
    assert doc["session_string"] == "real-backup-sess"
    assert doc["session"] == "real-backup-sess"
    assert doc["last_error"] == ""


def test_unquarantine_does_not_write_reason_text_back_as_session():
    reason = (
        "Account terminated: you're banned from sending messages in "
        "supergroups/channels (caused by invokewit"
    )
    db = make_db(src_docs=[{
        "phone": "1", "status": "revoked", "session_string": reason,
    }])
    db.session_backups.insert_one({
        "phone": "1",
        "session_snapshot": "backup-sess",
        "backup_created_at": 1,
    })
    stats = db.unquarantine_recoverable_sessions()
    assert stats["restored"] == 1
    doc = db.src_accounts.by_phone("1")
    assert doc["status"] == "failed"
    assert doc["session_string"] == "backup-sess"


def test_backup_original_session_skips_reason_text():
    reason = "Account terminated: you're banned from sending messages"
    db = make_db(src_docs=[{
        "phone": "1", "status": "failed", "session_string": reason,
    }])
    assert db.backup_original_session("1") is False
    assert db.session_backups.docs == []


def test_park_spam_limited_keeps_active_and_sets_spam_until():
    db = make_db(src_docs=[{
        "phone": "1", "status": "active", "session_string": "sess",
    }])
    db.park_spam_limited("1", "SpamBot:restricted", hours=24)
    doc = db.src_accounts.by_phone("1")
    assert doc["status"] == "active"
    assert doc["last_error"] == "SpamBot:restricted"
    assert doc["spam_until"] is not None
    assert doc["spam_until"] > datetime.now(timezone.utc)
    assert database.is_spam_park_active(doc) is True

    assert db.promote_authorized_account("1", "sess") is True
    assert db.src_accounts.by_phone("1")["status"] == "active"
    assert db.src_accounts.by_phone("1")["spam_until"] is not None

    db.clear_spam_until("1")
    assert db.src_accounts.by_phone("1")["spam_until"] is None
    assert database.is_spam_park_active(db.src_accounts.by_phone("1")) is False


def test_module_rest_is_isolated_between_adder_and_dmsender():
    db = make_db(src_docs=[{
        "phone": "1", "status": "active", "session_string": "sess",
    }])
    db.park_module_rest("1", "adder", "PeerFloodError", hours=24)
    doc = db.src_accounts.by_phone("1")
    assert doc["status"] == "active"
    assert database.is_module_rest_active(doc, "adder") is True
    assert database.is_module_rest_active(doc, "dmsender") is False
    assert database.is_spam_park_active(doc) is False

    db.park_module_rest("1", "dmsender", "PeerFloodError", hours=24)
    doc = db.src_accounts.by_phone("1")
    assert database.is_module_rest_active(doc, "adder") is True
    assert database.is_module_rest_active(doc, "dmsender") is True
    assert database.is_spam_park_active(doc) is False
    assert doc["status"] == "active"


def test_migrate_legacy_adder_spam_to_module_rest_leaves_dmsender_free():
    future = datetime.now(timezone.utc) + timedelta(hours=18)
    bot_until = datetime.now(timezone.utc) + timedelta(hours=12)
    db = make_db(src_docs=[
        {
            "phone": "1", "status": "active", "session_string": "sess",
            "spam_until": future, "last_error": "ADDER_REST_24H | PeerFloodError",
        },
        {
            "phone": "2", "status": "active", "session_string": "sess",
            "spam_until": bot_until, "last_error": "SpamBot:spam_block",
        },
        {"phone": "3", "status": "active", "session_string": "sess"},
    ])
    result = db.migrate_legacy_adder_spam_to_module_rest()
    assert result["moved"] == 1
    assert result["skipped_spambot"] == 1

    adder = db.src_accounts.by_phone("1")
    assert adder["status"] == "active"
    assert adder["spam_until"] is None
    assert database.is_spam_park_active(adder) is False
    assert database.is_module_rest_active(adder, "adder") is True
    assert database.is_module_rest_active(adder, "dmsender") is False
    assert "ADDER_REST_24H" in str(adder.get("adder_rest_note") or "")

    spambot = db.src_accounts.by_phone("2")
    assert database.is_spam_park_active(spambot) is True
    assert database.is_module_rest_active(spambot, "dmsender") is False

    free = db.src_accounts.by_phone("3")
    assert database.is_spam_park_active(free) is False
    assert database.is_module_rest_active(free, "adder") is False


# ---------------------------------------------------------------------------
# 2. Thread-safe TTL cache
# ---------------------------------------------------------------------------

def test_ttl_cache_set_get():
    cache = database.TTLCache(maxsize=16, ttl=60)
    cache.set("a", {"x": 1})
    assert cache.get("a") == {"x": 1}
    assert cache.get("missing") is None


def test_ttl_cache_expiry_purges_and_removes_timestamp():
    cache = database.TTLCache(maxsize=16, ttl=0.05)
    cache.set("a", 1)
    time.sleep(0.1)
    assert cache.get("a") is None
    cache.cleanup()
    assert cache.size() == 0


def test_ttl_cache_invalidate_key_and_clear():
    cache = database.TTLCache(maxsize=16, ttl=60)
    cache.set("a", 1)
    cache.set("b", 2)
    cache.invalidate("a")
    assert cache.get("a") is None
    assert cache.get("b") == 2
    cache.invalidate()
    assert cache.get("b") is None


def test_ttl_cache_invalidate_pattern():
    cache = database.TTLCache(maxsize=32, ttl=60)
    cache.set("session:1", "s1")
    cache.set("session:2", "s2")
    cache.set("stats:status_bar", {})
    cache.invalidate_pattern("session:")
    assert cache.get("session:1") is None
    assert cache.get("session:2") is None
    assert cache.get("stats:status_bar") is not None


def test_ttl_cache_maxsize_eviction_bounds_size():
    cache = database.TTLCache(maxsize=2, ttl=60)
    cache.set("a", 1)
    cache.set("b", 2)
    cache.set("c", 3)
    assert cache.size() == 2
    assert cache.get("a") is None
    assert cache.get("c") == 3


def test_ttl_cache_thread_safe_under_concurrency():
    cache = database.TTLCache(maxsize=64, ttl=30)
    errors = []

    def worker(idx):
        try:
            for j in range(200):
                key = f"{idx}:{j % 17}"
                cache.set(key, j)
                cache.get(key)
                cache.invalidate_pattern(f"{idx}:")
        except Exception as exc:  # pragma: no cover - failure reporter
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(i,)) for i in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert cache.size() <= 64


# ---------------------------------------------------------------------------
# 3. Async boundaries (worker-thread offload, no deadlock, closed guard)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_async_hot_path_offloaded_to_worker_thread():
    thread_ids = []
    db = make_db(
        src_docs=[{"phone": "5550011", "status": "active"}],
        record_thread=True,
        thread_ids=thread_ids,
    )
    loop_thread = threading.get_ident()
    doc = await db.get_session_by_phone_async("5550011")
    assert doc is not None
    assert doc["status"] == "active"
    assert thread_ids, "fake collection never executed"
    assert all(t != loop_thread for t in thread_ids)


@pytest.mark.asyncio
async def test_async_concurrent_writes_no_deadlock():
    db = make_db(
        sleep=0.02,
        src_docs=[{"phone": f"{i}000000{i}", "status": "inactive"}
                  for i in range(8)],
    )
    phones = [f"{i}000000{i}" for i in range(8)]

    async def one(phone, idx):
        started = time.monotonic()
        flag = await db.set_account_state_async(
            phone, "revoked" if idx % 2 else "active"
        )
        return time.monotonic() - started, flag

    results = await asyncio.gather(*(one(p, i) for i, p in enumerate(phones)))
    assert all(flag is True for _, flag in results)
    assert sum(elapsed for elapsed, _ in results) < 3.0


@pytest.mark.asyncio
async def test_ensure_connection_async_propagates_closed_error():
    db = make_db()
    db._closed = True
    with pytest.raises(RuntimeError):
        await db.ensure_connection_async()


# ---------------------------------------------------------------------------
# 4. Lifecycle: idempotent close + predictable post-close failures
# ---------------------------------------------------------------------------

class _FakeClient:
    def __init__(self, fail=False):
        self.closed = 0
        self._fail = fail

    def close(self):
        self.closed += 1
        if self._fail:
            from pymongo.errors import AutoReconnect
            raise AutoReconnect("already disconnected")


def test_close_is_idempotent(caplog):
    db = make_db()
    db.client = _FakeClient()
    caplog.set_level(logging.INFO, logger="SuiteDatabase")
    db.close()
    db.close()
    assert db.src_accounts is not None
    messages = [r.getMessage() for r in caplog.records]
    assert messages.count("MongoDB connection closed.") == 1


def test_close_tolerates_autoreconnect(caplog):
    db = make_db()
    db.client = _FakeClient(fail=True)
    caplog.set_level(logging.WARNING, logger="SuiteDatabase")
    db.close()
    db.close()
    assert any("AutoReconnect" in r.getMessage() or
               "already disconnected" in r.getMessage().lower()
               for r in caplog.records)


def test_closed_database_fails_predictably():
    db = make_db(src_docs=[{"phone": "1", "status": "active"}])
    db._closed = True

    with pytest.raises(RuntimeError):
        db.set_account_state("1", "banned")
    with pytest.raises(RuntimeError):
        db.get_session_by_phone("1")
    with pytest.raises(RuntimeError):
        db.save_authorized_session(
            "1", "sess", "active", {"device_model": "X"}
        )
    with pytest.raises(RuntimeError):
        db.log_received_otp("1", "Telegram", "000000")


# ---------------------------------------------------------------------------
# 5. Secret hygiene (OTP / 2FA / proxy)
# ---------------------------------------------------------------------------

def test_otp_body_never_persisted_nor_logged(caplog):
    db = make_db()
    caplog.set_level(logging.WARNING, logger="SuiteDatabase")
    secret = "SECRET-OTP-CODE-12345"
    db.log_received_otp("+39 55566 778899", "Telegram", f"Your code: {secret}")

    stored = db.otp_logs.docs[0]
    blob = json.dumps(stored, default=str)
    assert secret not in blob
    assert "Your code" not in blob
    assert stored["message_present"] is True
    assert "message" not in stored
    assert stored.get("message_sha256") == database.SuiteDatabase._sha256_hex(
        f"Your code: {secret}"
    )
    assert "message_raw" not in stored

    for rec in caplog.records:
        assert secret not in rec.getMessage()


def test_otp_read_masks_legacy_plaintext():
    db = make_db(otp_docs=[{
        "phone": "555", "message": "LEGACY-PLAINTEXT-CODE",
        "message_raw": "raw", "timestamp": 100, "date_received": "now",
    }])
    doc = db.get_latest_otp("555")
    assert doc["message"] == database.OTP_MESSAGE_MASK
    assert "LEGACY-PLAINTEXT-CODE" not in json.dumps(doc)


def test_authorized_session_never_persists_2fa_password():
    db = make_db()
    db.save_authorized_session(
        "5557788", "SESSIONSTRING", "active",
        {"device_model": "PC 64bit", "system_version": "Windows 11",
         "app_version": "4.8.4"},
        two_fa_password="SuperSecret2FA99",
    )
    stored = db.src_accounts.by_phone("5557788")
    assert stored is not None
    assert stored["has_2fa"] is True
    assert stored["status"] == "active"
    assert "SuperSecret2FA99" not in json.dumps(stored, default=str)


def test_proxy_credentials_never_persisted():
    db = make_db(src_docs=[{"phone": "5557788", "status": "active"}])
    db.update_account_proxy(
        "5557788",
        {
            "provider": "proxy6", "host": "geo.example", "port": 8080,
            "scheme": "socks5", "username": "proxyuser1",
            "password": "proxypassX",
        },
    )
    proxy = db.src_accounts.by_phone("5557788")["proxy"]
    assert proxy["host"] == "geo.example"
    assert proxy["port"] == 8080
    assert proxy["username_present"] is True
    assert proxy["password_present"] is True
    blob = json.dumps(proxy)
    assert "proxyuser1" not in blob
    assert "proxypassX" not in blob


def test_upsert_duplicate_key_race_is_recovered():
    db = make_db(race_upserts={"5557788": True})
    db.save_authorized_session(
        "5557788", "SESSIONSTRING", "active",
        {"device_model": "PC 64bit", "system_version": "Windows 11",
         "app_version": "4.8.4"},
        two_fa_password=None,
    )
    stored = db.src_accounts.by_phone("5557788")
    assert stored["session_string"] == "SESSIONSTRING"
    assert stored["status"] == "active"


# ---------------------------------------------------------------------------
# 6. Normalization and bulk operations
# ---------------------------------------------------------------------------

def test_phone_normalization_on_write_paths():
    db = make_db(src_docs=[
        {"phone": "1(555)000-0000", "status": "active"},
    ])
    ok = db.set_account_state("+1 (555) 000-0000", "banned")
    assert ok is True
    assert db.src_accounts.by_phone("1(555)000-0000") is not None


def test_bulk_set_account_state_conditional_and_cache_invalidation():
    db = make_db(src_docs=[
        {"phone": "1", "status": "active"},
        {"phone": "2", "status": "active"},
        {"phone": "3", "status": "active"},
        {"phone": "4", "status": "revoked"},
    ])
    for p in ("1", "2", "3", "4"):
        db._session_cache.set(f"session:{p}", {"status": "x"})

    res = db.bulk_set_account_state(
        [("2", "banned"), ("3", "quarantined"), ("4", "active")],
        expected_states=["active"],
    )
    assert res["matched"] == 2
    assert res["modified"] == 2
    assert db.src_accounts.by_phone("2")["status"] == "banned"
    assert db.src_accounts.by_phone("3")["status"] == "quarantined"
    assert db.src_accounts.by_phone("4")["status"] == "revoked"
    for p in ("2", "3", "4"):
        assert db._session_cache.get(f"session:{p}") is None
    assert db._stats_cache.get("status_bar") is None


def test_bulk_set_account_state_without_expected_is_unconditional():
    db = make_db(src_docs=[{"phone": "1", "status": "revoked"}])
    res = db.bulk_set_account_state([("1", "banned")])
    assert res["matched"] == 1
    assert db.src_accounts.by_phone("1")["status"] == "banned"

def test_log_addition_state_keys_user_id_not_username():
    db = make_db()
    db.processed_history = FakeCollection()
    db.log_addition_state('42', 'alice', 'success_added')
    docs = db.processed_history.docs
    assert len(docs) == 1
    assert docs[0]['user_identifier'] == '42'
    assert docs[0]['user_id'] == '42'
    assert docs[0]['username'] == 'alice'
    assert docs[0]['outcome'] == 'success_added'


@pytest.mark.asyncio
async def test_fetch_scraped_pool_hides_already_added_but_keeps_scrape_row():
    db = make_db()
    db.processed_history = FakeCollection()
    db.scraped_members = FakeCollection(docs=[
        {"user_id": "42", "username": "alice"},
        {"user_id": "43", "username": "bob"},
        {"user_id": "44", "username": "cara"},
    ])
    db.log_addition_state("42", "alice", "success_added")
    db.log_addition_state("44", "cara", "already_member")
    db._ensure_connection = lambda: None
    pool = await db.fetch_unprocessed_scraped_pool()
    page = await db.fetch_unprocessed_scraped_pool_paginated(0, 10)
    ids = {str(d.get("user_id")) for d in pool}
    page_ids = {str(d.get("user_id")) for d in page}
    assert ids == {"43"}
    assert page_ids == {"43"}
    assert len(db.scraped_members.docs) == 3


@pytest.mark.asyncio
async def test_fetch_unprocessed_reraises_instead_of_empty_list():
    db = make_db()
    db._ensure_connection = lambda: None

    def boom(*_a, **_k):
        raise ConnectionError("SSL handshake failed")

    db._iter_unprocessed_scraped_members = boom
    with patch("database.asyncio.sleep", new_callable=AsyncMock):
        with pytest.raises(ConnectionError):
            await db.fetch_unprocessed_scraped_pool()


@pytest.mark.asyncio
async def test_fetch_unprocessed_retries_invalid_identity():
    db = make_db()
    db.scraped_members = FakeCollection(docs=[
        {"user_id": "42", "username": ""},
        {"user_id": "43", "username": "bob"},
    ])
    db.log_addition_state("42", "", "invalid_identity")
    db._ensure_connection = lambda: None
    pool = await db.fetch_unprocessed_scraped_pool()
    assert {str(d.get("user_id")) for d in pool} == {"42", "43"}


def test_log_addition_states_bulk_upserts_rows():
    db = make_db()
    n = db.log_addition_states_bulk([
        ("10", "", "invalid_identity"),
        ("11", "bob", "success_added"),
    ])
    assert n == 2
    outcomes = {d["user_identifier"]: d["outcome"] for d in db.processed_history.docs}
    assert outcomes["10"] == "invalid_identity"
    assert outcomes["11"] == "success_added"


def test_count_addition_outcomes_counts_invalid_identity():
    db = make_db()
    db.log_addition_state("10", "", "invalid_identity")
    db.log_addition_state("11", "bob", "success_added")
    db.log_addition_state("12", "", "invalid_identity")
    assert db.count_addition_outcomes("invalid_identity") == 2
    assert db.count_addition_outcomes("success_added") == 1


def test_setting_persist_and_read():
    db = make_db()
    assert db.get_setting("proxy.default") is None
    assert db.get_setting("proxy.default", "decodo") == "decodo"
    db.set_setting("proxy.default", "free")
    assert db.get_setting("proxy.default") == "free"


@pytest.mark.asyncio
async def test_setting_async():
    db = make_db()
    assert await db.get_setting_async("x", 1) == 1
    await db.set_setting_async("x", 2)
    assert await db.get_setting_async("x") == 2


def test_shuffle_device_profiles_overwrites_all_accounts():
    """Profiles are immutable: the legacy shuffle must not overwrite anything."""
    db = make_db(src_docs=[
        {"phone": "1", "device_model": "Old", "system_version": "Win", "app_version": "1.0"},
        {"phone": "2", "device_model": "Old", "system_version": "Win", "app_version": "1.0"},
    ])
    assert db.shuffle_account_device_profiles() == 0
    for doc in db.src_accounts.docs:
        assert doc.get("device_model") == "Old"
        assert doc.get("system_version") == "Win"
        assert doc.get("app_version") == "1.0"


@pytest.mark.asyncio
async def test_shuffle_device_profiles_async():
    """Profiles are immutable: the legacy shuffle is now a no-op."""
    db = make_db(src_docs=[{"_id": "3", "phone": "3", "device_model": "Old"}])
    updated = await db.shuffle_account_device_profiles_async()
    assert updated == 0
    doc = db.src_accounts.by_phone("3")
    assert doc.get("device_model") == "Old"

    backfilled = db.migrate_device_profiles()
    assert backfilled == 1
    doc = db.src_accounts.by_phone("3")
    assert doc.get("cohort") == "legacy"
    assert doc.get("fp_version") == 0
    assert doc.get("device_model") == "Old"


@pytest.mark.asyncio
async def test_fetch_unprocessed_keeps_privacy_skips_for_retry():
    db = make_db()
    db.scraped_members = FakeCollection(docs=[
        {"user_id": "42", "username": "alice"},
        {"user_id": "43", "username": "bob"},
    ])
    db.log_addition_state("42", "alice", "privacy_restricted")
    db._ensure_connection = lambda: None
    pool = await db.fetch_unprocessed_scraped_pool()
    assert {str(d.get("user_id")) for d in pool} == {"42", "43"}


@pytest.mark.asyncio
async def test_unprocessed_pagination_skips_already_added_rows():
    db = make_db()
    db.scraped_members = FakeCollection(docs=[
        {"user_id": "1", "username": "a"},
        {"user_id": "2", "username": "b"},
        {"user_id": "3", "username": "c"},
        {"user_id": "4", "username": "d"},
    ])
    db.log_addition_state("1", "a", "success_added")
    db.log_addition_state("3", "c", "already_member")
    db._ensure_connection = lambda: None
    page0 = await db.fetch_unprocessed_scraped_pool_paginated(0, 1)
    page1 = await db.fetch_unprocessed_scraped_pool_paginated(1, 1)
    page2 = await db.fetch_unprocessed_scraped_pool_paginated(2, 1)
    assert [d.get("user_id") for d in page0] == ["2"]
    assert [d.get("user_id") for d in page1] == ["4"]
    assert page2 == []


def test_stick_account_device_does_not_overwrite_existing_profile():
    db = make_db(src_docs=[{
        "phone": "1",
        "device_model": "Dell OptiPlex 7010",
        "system_version": "Windows 11 Pro 23H2",
        "app_version": "5.1.0",
    }])
    db.stick_account_device("1", {
        "device_model": "Samsung Galaxy S24 Ultra",
        "system_version": "Android 14",
        "app_version": "11.2.4",
    })
    rec = db.src_accounts.by_phone("1")
    assert rec["device_model"] == "Dell OptiPlex 7010"


def test_stick_account_device_fills_missing_profile():
    db = make_db(src_docs=[{"phone": "1", "status": "active"}])
    db.stick_account_device("1", {
        "device_model": "MacBook Pro M3 Max",
        "system_version": "macOS 15.0 Sequoia",
        "app_version": "5.2.1",
    })
    rec = db.src_accounts.by_phone("1")
    assert rec["device_model"] == "MacBook Pro M3 Max"
    assert rec["device_metadata"]["device_model"] == "MacBook Pro M3 Max"


def test_resolve_account_device_uses_stored_profile_not_random():
    from resource_manager import _profile_from_record
    rec = {
        "device_model": "HP EliteDesk 800 G9",
        "system_version": "Windows 11 Enterprise",
        "app_version": "5.0.4",
        "device_metadata": {},
    }
    first = _profile_from_record(rec)
    second = _profile_from_record(rec)
    assert first["device_model"] == "HP EliteDesk 800 G9"
    assert first == second


def test_resolve_account_device_prefers_metadata_over_top_level():
    from resource_manager import _profile_from_record
    rec = {
        "device_model": "PC 64bit",
        "device_metadata": {
            "device_model": "Poco F6 Pro",
            "system_version": "Android 14",
            "app_version": "11.1.2",
        },
    }
    d = _profile_from_record(rec)
    assert d["device_model"] == "Poco F6 Pro"
    assert d["app_version"] == "11.1.2"

