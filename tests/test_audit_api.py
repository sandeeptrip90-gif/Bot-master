from __future__ import annotations

from audit.api import AuditReader, _merge, _normalize_phases, _summary, build_router
from audit.p3_score import score_account, unscored_record


def seed(store):
    store.write_sessions([
        {"account_id": "919999999999", "phone": "+919999999999", "session_ref": "db:1"},
        {"account_id": "918888888888", "phone": "+918888888888", "session_ref": "db:2"},
    ])
    good = {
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
    store.append_raw(good)
    store.write_scores([score_account(good), unscored_record("918888888888")])
    return good


def test_reader_query_filters_and_searches(store):
    seed(store)
    reader = AuditReader(store)

    everything = reader.query(bucket=None, q=None, min_score=None, status=None, limit=10, offset=0)
    assert everything["total"] == 2

    a_only = reader.query(bucket="A", q=None, min_score=None, status=None, limit=10, offset=0)
    assert a_only["total"] == 1
    assert a_only["items"][0]["phone"] == "+919999999999"
    assert a_only["items"][0]["bucket"] == "A"

    by_name = reader.query(bucket=None, q="alice", min_score=None, status=None, limit=10, offset=0)
    assert by_name["total"] == 1

    unscored = reader.query(bucket=None, q=None, min_score=None, status="needs_rescrape",
                            limit=10, offset=0)
    assert unscored["total"] == 1


def test_summary_counts(store):
    seed(store)
    summary = _summary(AuditReader(store))
    assert summary["counts"]["total"] == 2
    assert summary["counts"]["A"] == 1
    assert summary["counts"]["unscored"] == 1
    assert summary["spambot"]["free"] == 1
    assert summary["sessions"] == 2


def test_merge_keeps_phone_and_score():
    score = score_account({
        "account_id": "1", "scraped_at": "2026-01-01T00:00:00+00:00",
        "session_valid": True, "data_completeness": 100.0,
    })
    row = _merge(score, {"account_id": "1", "phone": "+911", "username": "bob"})
    assert row["phone"] == "+911"
    assert row["username"] == "bob"
    assert row["score"] == score["score"]


def test_merge_marks_admin_and_owner_flags_separately():
    score = score_account({
        "account_id": "1", "scraped_at": "2026-01-01T00:00:00+00:00",
        "session_valid": True, "data_completeness": 100.0,
    })
    row = _merge(score, {
        "account_id": "1",
        "admin_in_groups": 2,
        "owned_groups": 1,
        "admin_in_channels": 0,
        "owned_channels": 3,
    })
    assert row["is_admin_of_group"] is True
    assert row["is_owner_of_group"] is True
    assert row["is_admin_of_channel"] is False
    assert row["is_owner_of_channel"] is True


def test_reader_multi_select_and_access_filters(store):
    seed(store)
    good = store.load_raw()[0]
    good.update({"admin_in_groups": 2, "owned_groups": 1})
    store.append_raw(good, replace=True)
    reader = AuditReader(store)

    assert reader.query(bucket="A,B", q=None, min_score=None, status=None,
                        limit=10, offset=0)["total"] == 1
    assert reader.query(bucket="C,D", q=None, min_score=None, status=None,
                        limit=10, offset=0)["total"] == 0
    assert reader.query(bucket="unscored", q=None, min_score=None, status=None,
                        limit=10, offset=0)["total"] == 1

    assert reader.query(bucket=None, q=None, min_score=None, status="scored,needs_rescrape",
                        limit=10, offset=0)["total"] == 2
    assert reader.query(bucket=None, q=None, min_score=None, status="scored",
                        limit=10, offset=0)["total"] == 1

    assert reader.query(bucket=None, q=None, min_score=None, status=None,
                        spambot="free,limited", limit=10, offset=0)["total"] == 1
    assert reader.query(bucket=None, q=None, min_score=None, status=None,
                        spambot="limited", limit=10, offset=0)["total"] == 0

    assert reader.query(bucket=None, q=None, min_score=None, status=None,
                        access="both", limit=10, offset=0)["total"] == 1
    assert reader.query(bucket=None, q=None, min_score=None, status=None,
                        access="either", limit=10, offset=0)["total"] == 1
    assert reader.query(bucket=None, q=None, min_score=None, status=None,
                        access="neither", limit=10, offset=0)["total"] == 1
    assert reader.query(bucket=None, q=None, min_score=None, status=None,
                        access="admin", limit=10, offset=0)["total"] == 1
    assert reader.query(bucket=None, q=None, min_score=None, status=None,
                        access="owner", limit=10, offset=0)["total"] == 1


def test_phase_normalization():
    assert _normalize_phases(None) == ["p1", "p2", "p3", "p4", "p5", "p6"]
    assert _normalize_phases("all") == ["p1", "p2", "p3", "p4", "p5", "p6"]
    assert _normalize_phases("p4,p1") == ["p1", "p4"]
    try:
        _normalize_phases("p9")
    except Exception as exc:
        assert "p9" in str(exc)
    else:
        raise AssertionError("unknown phase should be rejected")


def test_router_exposes_expected_paths():
    router = build_router(None)
    paths = {route.path for route in router.routes}
    assert "/api/audit/summary" in paths
    assert "/api/audit/accounts" in paths
    assert "/api/audit/accounts/{account_id}" in paths
    assert "/api/audit/run" in paths
    assert "/api/audit/status" in paths
    assert "/api/audit/export/{bucket}" in paths
