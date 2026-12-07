from __future__ import annotations

from audit.p3_score import score_account, score_all, unscored_record


def perfect_raw(**overrides):
    raw = {
        "account_id": "919999999999",
        "scraped_at": "2026-01-01T00:00:00+00:00",
        "session_valid": True,
        "spambot_status": "free",
        "restricted_until": None,
        "has_2fa": True,
        "account_age_days": 400,
        "premium": True,
        "contacts_total": 200,
        "dialogs_total": 60,
        "total_reach": 2000,
        "groups_total": 3,
        "channels_total": 3,
        "owned_channels": 1,
        "owned_groups": 1,
        "admin_in_channels": 1,
        "admin_in_groups": 1,
        "bot_tokens_present": True,
        "messages_total": 2000,
        "media_total": 60,
        "saved_messages_items": 60,
        "bio": "trader",
        "has_profile_photo": True,
        "username_quality": 3,
        "phone_country": "IN",
        "pii_docs": 1,
        "last_online_days": 0,
        "data_completeness": 100.0,
    }
    raw.update(overrides)
    return raw


def test_perfect_account_scores_100_and_bucket_a():
    record = score_account(perfect_raw())
    assert record["score"] == 100
    assert record["bucket"] == "A"
    assert record["category_scores"] == {
        "HEALTH": 25, "AUDIENCE": 25, "CONTROL": 25, "DATA": 15, "ASSET": 10,
    }
    assert record["status"] == "scored"


def test_scoring_is_deterministic():
    first = score_account(perfect_raw())
    second = score_account(perfect_raw())
    assert first == second


def test_empty_account_scores_d():
    record = score_account({
        "account_id": "1",
        "scraped_at": "2026-01-01T00:00:00+00:00",
        "session_valid": True,
        "data_completeness": 100.0,
    })
    assert record["score"] == 6  # session valid only
    assert record["bucket"] == "D"


def test_invalid_session_is_hard_override_to_d():
    record = score_account(perfect_raw(session_valid=False))
    assert record["bucket"] == "D"
    assert record["score"] <= 24
    assert any("invalid session" in item for item in record["overrides"])


def test_owned_channel_has_minimum_b_floor():
    record = score_account({
        "account_id": "1",
        "scraped_at": "2026-01-01T00:00:00+00:00",
        "session_valid": True,
        "owned_channels": 1,
        "data_completeness": 100.0,
    })
    assert record["bucket"] == "B"
    assert record["score"] >= 45
    assert any("minimum B" in item for item in record["overrides"])


def test_limited_and_inactive_penalties_apply():
    record = score_account(perfect_raw(
        spambot_status="limited",
        restricted_until="2026-06-01",
        last_online_days=200,
    ))
    assert record["score"] < 100
    assert any("limited" in item for item in record["penalties"])
    assert any("restriction" in item for item in record["penalties"])
    assert any("inactive" in item for item in record["penalties"])


def test_low_completeness_penalty():
    record = score_account(perfect_raw(data_completeness=10.0))
    assert any("completeness" in item for item in record["penalties"])


def test_unscored_record_has_no_bucket():
    record = unscored_record("919999999999")
    assert record["bucket"] is None
    assert record["status"] == "needs_rescrape"
    assert record["score"] == 0


def test_score_all_marks_missing_raw_as_unscored():
    registry = [{"account_id": "1"}, {"account_id": "2"}]
    raw = [perfect_raw(account_id="1")]
    rows = score_all(registry, raw)
    by_id = {row["account_id"]: row for row in rows}
    assert by_id["1"]["bucket"] == "A"
    assert by_id["2"]["bucket"] is None
    assert rows[-1]["account_id"] == "2"  # unscored sorts last
