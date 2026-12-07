from __future__ import annotations

from audit.p1_registry import build_registry, normalize_phone, summarize


def test_phone_is_kept_raw_never_hashed():
    assert normalize_phone("+91 99999 99999") == "919999999999"
    rows = build_registry([{"phone": "+919999999999", "status": "active",
                            "session_string": "secret"}])
    assert rows[0]["account_id"] == "919999999999"
    assert rows[0]["phone"] == "+919999999999"
    # the session secret itself is never copied into the registry
    assert "secret" not in rows[0].values()


def test_registry_eligibility_and_terminals():
    rows = build_registry([
        {"phone": "911111111111", "status": "active", "session_string": "s"},
        {"phone": "912222222222", "status": "banned", "session_string": "s"},
        {"phone": "913333333333", "status": "active"},
        {"phone": "", "status": "active", "session_string": "s"},
    ])
    by_id = {row["account_id"]: row for row in rows}
    assert by_id["911111111111"]["eligible"] is True
    assert by_id["912222222222"]["eligible"] is False
    assert by_id["913333333333"]["eligible"] is False
    assert "" not in by_id
    assert summarize(rows)["total"] == 3


def test_duplicate_phone_prefers_usable_row():
    rows = build_registry([
        {"phone": "911111111111", "status": "revoked", "session_string": "s"},
        {"phone": "911111111111", "status": "active", "session_string": "s"},
    ])
    assert len(rows) == 1
    assert rows[0]["eligible"] is True


def test_registry_rows_are_sorted_and_validated():
    rows = build_registry([
        {"phone": "912222222222", "status": "active", "session_string": "s"},
        {"phone": "911111111111", "status": "active", "session_string": "s"},
    ])
    assert [row["account_id"] for row in rows] == ["911111111111", "912222222222"]
    assert rows[0]["session_ref"] == "db:911111111111"
