"""Compatibility of materialize result counts across old and current jobs."""

import pytest

from app.task_engine.execution_models import ERROR_RESULT_INTEGRITY_ERROR, ExecutionError
from app.task_engine.result_snapshots import validate_materialize_result_pair


@pytest.mark.parametrize("field", ["failed", "cancelled"])
def test_legacy_missing_list_is_distinct_from_explicit_empty_list(field):
    result = {"gif_count": 0, "succeeded": []}
    manifest = {"gif_count": 0, "failed_count": 0, "cancelled_count": 0}
    manifest[f"{field}_count"] = 1

    assert validate_materialize_result_pair(result, manifest) == 0
    assert validate_materialize_result_pair({**result, field: None}, manifest) == 0
    with pytest.raises(ExecutionError, match=f"{field}_count") as exc:
        validate_materialize_result_pair({**result, field: []}, manifest)
    assert exc.value.code == ERROR_RESULT_INTEGRITY_ERROR


@pytest.mark.parametrize("field", ["gif_count", "failed_count", "cancelled_count"])
def test_manifest_rejects_false_even_when_all_counts_are_zero(field):
    result = {"gif_count": 0, "succeeded": [], "failed": [], "cancelled": []}
    manifest = {"gif_count": 0, "failed_count": 0, "cancelled_count": 0}
    manifest[field] = False

    with pytest.raises(ExecutionError, match=f"{field} must be an integer") as exc:
        validate_materialize_result_pair(result, manifest)
    assert exc.value.code == ERROR_RESULT_INTEGRITY_ERROR
