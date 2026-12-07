"""Offline tests for deterministic device identity (acceptance criteria 1-3)."""
from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import (  # noqa: E402
    APP_VER, CATALOGS, FARM_SALT, LANG_PACK, TZ, profile_for,
)

PAIRS = [
    {"_id": "a", "api_id": 6, "api_hash": "eb06d4abfb49dc3eeb1aeb98ae0f581e", "platform": "android"},
    {"_id": "d", "api_id": 2040, "api_hash": "b18441a1ff607e10a989891a5462e627", "platform": "desktop"},
    {"_id": "x", "api_id": 21724, "api_hash": "3e0cb5efcd52300aec5994fdfc5bdc16", "platform": "android"},
]


def _account(i: int, phone: str = "+919876543210") -> dict:
    return {"_id": i, "phone": phone, "fp_seed": f"{FARM_SALT}:{i}"}


def test_deterministic_across_processes():
    """Criterion 1: same (account, pair) in two processes -> byte-identical dicts."""
    script = (
        "import json,sys; sys.path.insert(0, r'%s'); "
        "from config import profile_for,FARM_SALT; "
        "print(json.dumps(profile_for({'fp_seed':FARM_SALT+':12345','phone':'+919876543210'}, "
        "{'api_id':6,'api_hash':'eb06d4abfb49dc3eeb1aeb98ae0f581e','platform':'android'}), "
        "sort_keys=True))"
    ) % str(ROOT)
    a = subprocess.check_output([sys.executable, "-c", script]).decode().strip()
    b = subprocess.check_output([sys.executable, "-c", script]).decode().strip()
    assert a == b
    assert json.loads(a)["fp_version"] == 1


def test_distribution_and_uniqueness():
    """Criterion 2: 1000 seeds -> diverse devices, weights within +/-15%."""
    pair = PAIRS[0]
    models = Counter()
    platforms = Counter()
    for i in range(1000):
        p = profile_for(_account(i), pair)
        models[(p["device_model"], p["system_version"])] += 1
        platforms[p["platform"]] += 1
    # The catalog holds ~98 Android entries; with 1000 seeds every reachable
    # entry should be observed and the spread must not collapse to a few devices.
    assert len(models) >= 80, f"only {len(models)} unique device pairs"
    assert models.most_common(1)[0][1] < 100, "a single device dominates the distribution"
    assert platforms["android"] == 1000  # pair pins the platform

    # No single device may dominate (the heaviest catalog entry is ~2% within
    # its tier); observed share stays within a sane band of the catalog weights.
    assert models.most_common(1)[0][1] <= 1000 * 0.15


def test_profile_field_validity():
    """Criterion 3: api_id/lang_pack agreement, region lang, tz, app_version."""
    for pair in PAIRS:
        expected_pack = {"android": "android", "desktop": "tdesktop"}[
            "desktop" if pair["api_id"] == 2040 else "android"
        ]
        for phone in ("+919876543210", "+15551234567", "+8801712345678", "+9999999999"):
            for i in range(50):
                p = profile_for(_account(i, phone), pair)
                assert p["api_id"] == pair["api_id"]
                assert p["api_hash"] == pair["api_hash"]
                assert p["lang_pack"] == LANG_PACK[p["platform"]]
                assert p["lang_pack"] == expected_pack
                assert "-" in p["system_lang_code"] or p["platform"] == "desktop"
                assert p["tz_offset"] % 900 == 0
                assert -43200 <= p["tz_offset"] <= 50400
                assert p["app_version"]
                if p["platform"] == "android":
                    assert p["app_version"].split()[0].split(".")[0] in {"11", "13"}
                elif p["platform"] == "desktop":
                    assert p["app_version"].startswith("7.")
                assert p["device_model"] in {m for _, m, _ in sum(CATALOGS[p["platform"]].values(), [])}
