from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from audit import config, ops
from audit.ops import AuditScheduler, run_once


@pytest.mark.asyncio
async def test_scheduler_is_off_by_default(monkeypatch):
    monkeypatch.setattr(config, "SCHEDULER_ENABLED", False)
    scheduler = AuditScheduler(None)
    assert await scheduler.start() is False
    assert scheduler.running is False
    await scheduler.stop()


@pytest.mark.asyncio
async def test_run_once_chains_phases(store, monkeypatch):
    from audit import p1_registry, p2_collect, p3_score, p4_export, p6_entities, runtime

    async def fake_phase(*args, **kwargs):
        return {"stats": {"ok": 1}}

    for module in (p1_registry, p2_collect, p3_score, p4_export, p6_entities):
        monkeypatch.setattr(module, "run_phase", fake_phase)

    @asynccontextmanager
    async def fake_runtime(*args, **kwargs):
        yield SimpleNamespace()

    monkeypatch.setattr(runtime, "build_runtime", fake_runtime)

    summary = await run_once(store=store, limit=1)
    assert set(summary["phases"]) == {"p1", "p2", "p3", "p4", "p6"}
    assert summary["duration_seconds"] >= 0

    log = store.path("logs") / "ops.jsonl"
    assert log.exists()
    payload = json.loads(log.read_text(encoding="utf-8").strip())
    assert payload["phases"]["p2"] == {"ok": 1}
