"""Shared fixtures for the audit pipeline tests.

The tests never touch Mongo or Telegram.  Every phase is exercised through its
file contract with a temporary data directory.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from audit.store import AuditStore  # noqa: E402


@pytest.fixture()
def store(tmp_path: Path) -> AuditStore:
    return AuditStore(base_dir=tmp_path, mongo_enabled=False)


@pytest.fixture()
def registry_row() -> dict:
    return {
        "account_id": "919999999999",
        "phone": "+919999999999",
        "session_ref": "db:919999999999",
        "status": "active",
        "has_session": True,
        "dc_id": 2,
        "proxy_provider": "db",
        "eligible": True,
        "last_checked": "2026-01-01T00:00:00+00:00",
    }
