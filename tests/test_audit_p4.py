from __future__ import annotations

import csv
import json

import pytest

from audit.p3_score import score_account, unscored_record
from audit.p4_export import BUCKET_FILES, COLUMNS, build_export, run_phase, verify


def raw_row(account_id: str, **overrides):
    raw = {
        "account_id": account_id,
        "scraped_at": "2026-01-01T00:00:00+00:00",
        "session_valid": True,
        "spambot_status": "free",
        "has_2fa": True,
        "account_age_days": 400,
        "premium": True,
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
    raw.update(overrides)
    return raw


def test_build_export_groups_by_bucket():
    registry = [{"account_id": "1", "phone": "+911", "session_ref": "db:1"}, {"account_id": "2", "phone": "+912", "session_ref": "db:2"}]
    raw = [raw_row("1")]
    scores = [score_account(raw[0]), unscored_record("2")]
    buckets = build_export(registry, raw, scores)
    assert len(buckets["A"]) == 1
    assert len(buckets["unscored"]) == 1
    assert buckets["A"][0]["phone"] == "+911"
    assert buckets["unscored"][0]["status"] == "needs_rescrape"
    # every exported row has exactly the declared columns
    assert set(buckets["A"][0]) == set(COLUMNS)


def test_list_fields_are_flattened_for_csv():
    registry = [{"account_id": "1", "phone": "+911", "session_ref": "db:1"}]
    raw = [raw_row("1")]
    score = score_account(raw[0])
    row = build_export(registry, raw, [score])["A"][0]
    assert isinstance(row["reasons"], str)
    json.loads(row["reasons"])


@pytest.mark.asyncio
async def test_run_phase_writes_five_csvs_and_manifest(store):
    store.write_sessions([{"account_id": "1", "phone": "+911", "session_ref": "db:1"}])
    store.append_raw(raw_row("1"))
    store.write_scores([score_account(raw_row("1")), unscored_record("2")])

    result = await run_phase(store=store)
    assert result["stats"]["A"] == 1
    assert result["stats"]["unscored"] == 1
    for filename in BUCKET_FILES.values():
        assert store.path(filename).exists()
    assert verify(store, result["stats"]) == []

    manifest = json.loads(store.path("export_manifest.json").read_text(encoding="utf-8"))
    assert manifest["totals"]["registry"] == 1
    assert manifest["totals"]["unscored"] == 1
    assert manifest["files"]["bucket_A.csv"]["rows"] == 1


@pytest.mark.asyncio
async def test_csv_is_readable_and_contains_raw_phone(store):
    store.write_sessions([{"account_id": "919999999999", "phone": "+919999999999", "session_ref": "db:919999999999"}])
    store.append_raw(raw_row("919999999999"))
    store.write_scores([score_account(raw_row("919999999999"))])
    await run_phase(store=store)

    with store.path("bucket_A.csv").open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["phone"] == "+919999999999"
    assert rows[0]["account_id"] == "919999999999"
