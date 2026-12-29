"""Import boundaries and compatibility of the stored curve-model format."""

import hashlib
import subprocess
import sys
from pathlib import Path

from app.services import curve_model, curve_preference


def test_curve_preference_keeps_existing_model_exports() -> None:
    assert curve_preference.CurvePreferenceModel is curve_model.CurvePreferenceModel
    assert curve_preference.EvidenceUnavailable is curve_model.EvidenceUnavailable
    assert curve_preference.canonical_json_sha256 is curve_model.canonical_json_sha256
    assert curve_preference._parse_named_mapping is curve_model._parse_named_mapping
    assert curve_preference.load_curve_model is curve_model.load_curve_model
    assert curve_preference.curve_logit is curve_model.curve_logit
    assert curve_preference.curve_probability is curve_model.curve_probability


def test_model_manifest_still_hashes_compact_sorted_ascii_json() -> None:
    # Profile snapshots use a different JSON encoding for non-ASCII values.
    expected = hashlib.sha256(br'{"a":"\u4e2d","b":2}').hexdigest()
    assert curve_preference.canonical_json_sha256({"b": 2, "a": "中"}) == expected


def test_qualification_can_validate_without_importing_promotion() -> None:
    # A new interpreter avoids other tests' imports masking a reverse dependency.
    probe = """
import sqlite3
import sys
from contextlib import closing
from app.services import curve_model
assert 'app.services.curve_preference_qualification' not in sys.modules
assert 'app.services.preference_schema' not in sys.modules
from app.services.curve_preference_qualification import verify_model_for_qualification
from app.services.preference_schema import apply_preference_schema
with closing(sqlite3.connect(':memory:')) as conn:
    apply_preference_schema(conn)
    conn.execute('PRAGMA query_only=ON')
    result = verify_model_for_qualification(conn, 'absent')
    assert result == (None, ['model_manifest_hash_mismatch'])
assert 'app.services.curve_preference' not in sys.modules
"""
    subprocess.run(
        [sys.executable, "-B", "-c", probe],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        timeout=30,
    )
