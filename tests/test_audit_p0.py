from __future__ import annotations

import json

from audit import SCHEMA_VERSION
from audit.p0_spec import build_schemas, check, diff_schemas, write_schemas


def test_schemas_are_checked_in_and_current():
    assert check() is True
    assert diff_schemas() == []


def test_every_phase_contract_has_a_schema():
    schemas = build_schemas()
    assert set(schemas) == {
        "session.json", "account_raw.json", "score.json",
        "entity.json", "checkpoint.json", "run.json",
    }
    for schema in schemas.values():
        assert schema["type"] == "object"
        assert "properties" in schema


def test_drift_is_detected(tmp_path):
    write_schemas(tmp_path)
    assert diff_schemas(tmp_path) == []

    path = tmp_path / "score.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["properties"]["score"]["maximum"] = 999
    path.write_text(json.dumps(payload), encoding="utf-8")

    drift = diff_schemas(tmp_path)
    assert drift and drift[0].startswith("score.json")


def test_schema_version_is_embedded():
    schema = build_schemas()["score.json"]
    assert schema["properties"]["schema_version"]["default"] == SCHEMA_VERSION
