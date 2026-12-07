from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from audit import api as audit_api
from audit.p3_score import score_account, unscored_record

TOKEN = "test-audit-token"


@pytest.fixture()
def client(store, monkeypatch):
    import config as app_config

    monkeypatch.setitem(app_config.CONFIG, "WEB_API_TOKEN", TOKEN)
    monkeypatch.setattr(audit_api, "AuditStore", lambda db=None: store)

    store.write_sessions([
        {"account_id": "919999999999", "phone": "+919999999999", "session_ref": "db:1"},
        {"account_id": "918888888888", "phone": "+918888888888", "session_ref": "db:2"},
    ])
    raw = {
        "account_id": "919999999999",
        "scraped_at": "2026-01-01T00:00:00+00:00",
        "session_valid": True,
        "spambot_status": "free",
        "username": "alice",
        "first_name": "Alice",
        "has_2fa": True,
        "premium": True,
        "account_age_days": 400,
        "contacts_total": 200,
        "dialogs_total": 60,
        "total_reach": 2000,
        "groups_total": 3,
        "channels_total": 3,
        "owned_channels": 1,
        "messages_total": 2000,
        "media_total": 60,
        "saved_messages_items": 60,
        "bio": "trader",
        "has_profile_photo": True,
        "username_quality": 3,
        "phone_country": "IN",
        "data_completeness": 100.0,
        "last_online_days": 0,
    }
    store.append_raw(raw)
    store.write_scores([score_account(raw), unscored_record("918888888888")])
    store.write_sessions(store.load_sessions())  # keep registry stable

    from audit.p4_export import run_phase as export_phase
    import asyncio
    asyncio.run(export_phase(store=store))

    app = FastAPI()
    audit_api.install_audit(app, None)
    return TestClient(app)


def headers():
    return {"Authorization": f"Bearer {TOKEN}"}


def test_summary_requires_token(client):
    assert client.get("/api/audit/summary").status_code == 401


def test_summary_counts(client):
    res = client.get("/api/audit/summary", headers=headers())
    assert res.status_code == 200
    body = res.json()
    assert body["counts"]["A"] == 1
    assert body["counts"]["unscored"] == 1
    assert body["spambot"]["free"] == 1


def test_accounts_filters(client):
    res = client.get("/api/audit/accounts?bucket=A", headers=headers())
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 1
    assert body["items"][0]["phone"] == "+919999999999"

    search = client.get("/api/audit/accounts?q=alice", headers=headers())
    assert search.json()["total"] == 1

    unscored = client.get("/api/audit/accounts?bucket=unscored", headers=headers())
    assert unscored.json()["total"] == 1
    assert unscored.json()["items"][0]["bucket"] is None


def test_account_detail(client):
    res = client.get("/api/audit/accounts/919999999999", headers=headers())
    assert res.status_code == 200
    body = res.json()
    assert body["score"]["bucket"] == "A"
    assert body["account"]["phone"] == "+919999999999"

    missing = client.get("/api/audit/accounts/000", headers=headers())
    assert missing.status_code == 404


def test_export_csv_download(client):
    res = client.get("/api/audit/export/a", headers=headers())
    assert res.status_code == 200
    assert "text/csv" in res.headers["content-type"]
    assert "+919999999999" in res.text


def test_export_bucket_validation(client):
    assert client.get("/api/audit/export/nope", headers=headers()).status_code == 400
