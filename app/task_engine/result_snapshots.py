"""Validated, generation-bound materialize result snapshot preparation.

The worker validates its result/manifest JSON outside any transaction and
constructs an immutable :class:`ResultSnapshotPayload` from the exact
bytes it verified.  The repository then persists artifacts, the snapshot
row, stage status and the event in one atomic transaction, checking
lease ownership and the expected result generation.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.task_engine.execution_models import (
    ERROR_RESULT_INTEGRITY_ERROR,
    ERROR_RESULT_TOO_LARGE,
    ExecutionError,
    StaleResultError,
)
from app.task_engine.models import ArtifactRef, StageRecord
from app.task_engine.stages import StageContext

MAX_SNAPSHOT_JSON_BYTES = 16 * 1024 * 1024  # per result/manifest JSON

_SHA256_RE = re.compile(r"[0-9a-f]{64}")

# Kinds produced by the materialize stage script.
_RESULT_KIND = "result"
_MANIFEST_KIND = "materialize_manifest"


@dataclass(frozen=True)
class ResultSnapshotPayload:
    job_id: str
    video_id: str
    stage_id: str
    generation: int
    result_bytes: bytes
    result_sha256: str
    result_size: int
    manifest_bytes: bytes
    manifest_sha256: str
    manifest_size: int
    format_version: int
    outcome: str


def prepare_result_snapshot(
    stage: StageRecord,
    artifacts: tuple[ArtifactRef, ...],
    outcome: str,
    *,
    context: StageContext,
    recovering: bool = False,
) -> ResultSnapshotPayload:
    """Validate the materialize result pair and build the snapshot payload.

    Reads each JSON exactly once, verifies hashes and sizes against the
    validated artifact refs, enforces the 16 MiB per-file limit before
    loading, and checks the materialize result structure (version,
    counts, clip identity, bounded intervals, controlled paths).  Raises
    :class:`ExecutionError` with ``RESULT_INTEGRITY_ERROR`` on any
    mismatch — the caller must not commit.
    """
    result_ref = _find_artifact(artifacts, _RESULT_KIND)
    manifest_ref = _find_artifact(artifacts, _MANIFEST_KIND)
    if result_ref is None or manifest_ref is None:
        raise ExecutionError(
            ERROR_RESULT_INTEGRITY_ERROR,
            "materialize commit requires both a result JSON and a "
            "materialize manifest artifact",
        )

    _validate_ref_ownership(result_ref, stage, context)
    _validate_ref_ownership(manifest_ref, stage, context)

    result_bytes = _read_capped(result_ref)
    manifest_bytes = _read_capped(manifest_ref)

    result_sha = hashlib.sha256(result_bytes).hexdigest()
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()

    if result_sha != result_ref.sha256 or len(result_bytes) != result_ref.size_bytes:
        raise ExecutionError(
            ERROR_RESULT_INTEGRITY_ERROR,
            "result JSON does not match its registered artifact hash/size",
        )
    if (
        manifest_sha != manifest_ref.sha256
        or len(manifest_bytes) != manifest_ref.size_bytes
    ):
        raise ExecutionError(
            ERROR_RESULT_INTEGRITY_ERROR,
            "materialize manifest does not match its registered "
            "artifact hash/size",
        )

    result_doc = _parse_json(result_bytes)
    manifest_doc = _parse_json(manifest_bytes)

    format_version = validate_materialize_result_pair(result_doc, manifest_doc, context=context)
    if recovering and result_doc["succeeded"]:
        _verify_recovered_exports(result_doc, context)

    return ResultSnapshotPayload(
        job_id=context.job_id,
        video_id=context.video_id,
        stage_id=stage.stage_id,
        generation=context.result_generation,
        result_bytes=result_bytes,
        result_sha256=result_sha,
        result_size=len(result_bytes),
        manifest_bytes=manifest_bytes,
        manifest_sha256=manifest_sha,
        manifest_size=len(manifest_bytes),
        format_version=format_version,
        outcome=outcome,
    )


def _verify_recovered_exports(result: dict[str, Any], context: StageContext) -> None:
    """A verified JSON pair can outlive its media after an interrupted publish.

    Do this only when recovering an uncommitted publication. Historical task
    snapshots must stay readable after users move published files.
    """
    from app.task_engine.fingerprints import sha256_file

    root = Path(context.config.get("export_base_dir") or "data/exports/adaptive_test").resolve()
    directory = Path(result["formal_export_dir"]).resolve(strict=True)
    if not directory.is_relative_to(root):
        raise ExecutionError(ERROR_RESULT_INTEGRITY_ERROR, "Recovered output directory escaped export root")
    for entry in result["succeeded"]:
        path = Path(entry["formal_path"]).resolve(strict=True)
        size = entry.get("size_bytes")
        if (path.parent != directory or not path.is_file()
                or (size is not None and path.stat().st_size != size)
                or sha256_file(path) != entry["sha256"]):
            raise ExecutionError(ERROR_RESULT_INTEGRITY_ERROR, "Recovered export failed verification")


def _find_artifact(
    artifacts: tuple[ArtifactRef, ...], kind: str
) -> ArtifactRef | None:
    matches = [a for a in artifacts if a.artifact_kind == kind]
    if len(matches) > 1:
        raise ExecutionError(
            ERROR_RESULT_INTEGRITY_ERROR,
            f"materialize commit carries multiple {kind!r} artifacts",
        )
    return matches[0] if matches else None


def validate_materialize_result_document(doc: dict[str, Any]) -> int:
    """Validate a stored materialize result document (v0 or v1).

    Reader-facing validation: version, counts, clip identity, bounded
    intervals and sha256 format.  Returns the format version.  The
    export-root containment check is applied at snapshot-write time
    (``prepare_result_snapshot``), where the frozen configuration is
    available.
    """
    return _validate_result_structure(doc, None)


def validate_materialize_result_pair(
    result_doc: dict[str, Any],
    manifest_doc: dict[str, Any],
    *,
    context: StageContext | None = None,
) -> int:
    """Validate result and manifest together, including cross-checks.

    Both documents must individually validate, and their summary counts
    must agree: ``gif_count`` matches the succeeded length on both sides,
    and the manifest's ``failed_count``/``cancelled_count`` match the
    result's ``failed``/``cancelled`` lists.  Returns the format
    version.
    """
    format_version = _validate_result_structure(result_doc, context)
    manifest_counts = _validate_manifest_structure(manifest_doc)

    if manifest_counts["gif_count"] != len(result_doc["succeeded"]):
        raise ExecutionError(
            ERROR_RESULT_INTEGRITY_ERROR,
            "materialize manifest gif_count does not match the result "
            "succeeded length",
        )
    for label in ("failed", "cancelled"):
        result_list = result_doc.get(label)
        manifest_count = manifest_counts[f"{label}_count"]
        # Older result documents may omit either list.
        if result_list is not None and manifest_count != len(result_list):
            raise ExecutionError(
                ERROR_RESULT_INTEGRITY_ERROR,
                f"materialize manifest {label}_count ({manifest_count}) does not "
                f"match the result {label} list length ({len(result_list)})",
            )
    return format_version


def _validate_ref_ownership(
    ref: ArtifactRef, stage: StageRecord, context: StageContext
) -> None:
    if ref.job_id != context.job_id:
        raise ExecutionError(
            ERROR_RESULT_INTEGRITY_ERROR,
            "result artifact belongs to a different job",
        )
    if ref.video_id != context.video_id:
        raise ExecutionError(
            ERROR_RESULT_INTEGRITY_ERROR,
            "result artifact belongs to a different video",
        )
    if ref.stage_id != stage.stage_id:
        raise ExecutionError(
            ERROR_RESULT_INTEGRITY_ERROR,
            "result artifact belongs to a different stage",
        )


def _read_capped(ref: ArtifactRef) -> bytes:
    path = Path(ref.path)
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ExecutionError(
            ERROR_RESULT_INTEGRITY_ERROR,
            f"cannot stat result artifact {ref.path}: {exc}",
        ) from exc
    if size > MAX_SNAPSHOT_JSON_BYTES:
        raise ExecutionError(
            ERROR_RESULT_TOO_LARGE,
            "materialize result JSON exceeds the 16 MiB snapshot limit",
        )
    try:
        with path.open("rb") as f:
            data = f.read(MAX_SNAPSHOT_JSON_BYTES + 1)
    except OSError as exc:
        raise ExecutionError(
            ERROR_RESULT_INTEGRITY_ERROR,
            f"cannot read result artifact {ref.path}: {exc}",
        ) from exc
    if len(data) > MAX_SNAPSHOT_JSON_BYTES:
        raise ExecutionError(
            ERROR_RESULT_TOO_LARGE,
            "materialize result JSON exceeds the 16 MiB snapshot limit",
        )
    return data


def _parse_json(data: bytes) -> dict[str, Any]:
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ExecutionError(
            ERROR_RESULT_INTEGRITY_ERROR,
            f"materialize result JSON is not valid UTF-8 JSON: {exc}",
        ) from exc
    if not isinstance(doc, dict):
        raise ExecutionError(
            ERROR_RESULT_INTEGRITY_ERROR,
            "materialize result JSON must be an object",
        )
    return doc


def _validate_result_structure(
    doc: dict[str, Any], context: StageContext | None
) -> int:
    """Validate a materialize result document.

    v1: ``schema_version == 1`` and ``stage == "materialize"``.
    v0: legacy documents without a schema_version (missing entry sizes
    become ``None``).  Unknown versions are rejected.  Returns the
    format version for the snapshot row.  ``context`` supplies the
    frozen export root for the controlled-path check at write time.
    """
    raw_version = doc.get("schema_version")
    if raw_version is None:
        format_version = 0
    elif raw_version == 1:
        format_version = 1
        if doc.get("stage") != "materialize":
            raise ExecutionError(
                ERROR_RESULT_INTEGRITY_ERROR,
                "materialize result schema_version=1 requires stage=materialize",
            )
    else:
        raise ExecutionError(
            ERROR_RESULT_INTEGRITY_ERROR,
            f"unknown materialize result schema_version: {raw_version!r}",
        )

    succeeded = doc.get("succeeded")
    if not isinstance(succeeded, list):
        raise ExecutionError(
            ERROR_RESULT_INTEGRITY_ERROR,
            "materialize result requires a succeeded list",
        )
    gif_count = doc.get("gif_count")
    if isinstance(gif_count, bool) or not isinstance(gif_count, int):
        raise ExecutionError(
            ERROR_RESULT_INTEGRITY_ERROR,
            "materialize result gif_count must be an integer",
        )
    if gif_count != len(succeeded):
        raise ExecutionError(
            ERROR_RESULT_INTEGRITY_ERROR,
            "materialize result gif_count does not match succeeded length",
        )

    for field in ("failed", "cancelled"):
        value = doc.get(field)
        if value is not None and not isinstance(value, list):
            raise ExecutionError(
                ERROR_RESULT_INTEGRITY_ERROR,
                f"materialize result {field} must be a list when present",
            )

    export_root = ""
    if context is not None:
        export_root = str(context.config.get("export_base_dir") or "")
    if export_root:
        normalized_root = os.path.normcase(os.path.abspath(export_root))
        formal_dir = doc.get("formal_export_dir")
        if isinstance(formal_dir, str) and formal_dir:
            normalized_dir = os.path.normcase(os.path.abspath(formal_dir))
            if not normalized_dir.startswith(normalized_root + os.sep) and (
                normalized_dir != normalized_root
            ):
                raise ExecutionError(
                    ERROR_RESULT_INTEGRITY_ERROR,
                    "materialize formal_export_dir escapes the frozen export root",
                )

    clip_ids: set[str] = set()
    for entry in succeeded:
        if not isinstance(entry, dict):
            raise ExecutionError(
                ERROR_RESULT_INTEGRITY_ERROR,
                "materialize succeeded entries must be objects",
            )
        clip_id = entry.get("clip_id")
        if not isinstance(clip_id, str) or not clip_id:
            raise ExecutionError(
                ERROR_RESULT_INTEGRITY_ERROR,
                "materialize succeeded entries need a clip_id",
            )
        if clip_id in clip_ids:
            raise ExecutionError(
                ERROR_RESULT_INTEGRITY_ERROR,
                f"materialize result has duplicate clip_id {clip_id!r}",
            )
        clip_ids.add(clip_id)

        sha = entry.get("sha256")
        if not isinstance(sha, str) or _SHA256_RE.fullmatch(sha) is None:
            raise ExecutionError(
                ERROR_RESULT_INTEGRITY_ERROR,
                f"materialize succeeded entry {clip_id!r} needs a valid sha256",
            )

        start_ts = entry.get("start_ts")
        end_ts = entry.get("end_ts")
        values: list[float] = []
        for ts in (start_ts, end_ts):
            if isinstance(ts, bool) or not isinstance(ts, (int, float)):
                raise ExecutionError(
                    ERROR_RESULT_INTEGRITY_ERROR,
                    f"materialize succeeded entry {clip_id!r} needs numeric "
                    "timestamps",
                )
            values.append(float(ts))
        start_value, end_value = values
        if not math.isfinite(start_value) or not math.isfinite(end_value):
            raise ExecutionError(
                ERROR_RESULT_INTEGRITY_ERROR,
                f"materialize succeeded entry {clip_id!r} timestamps must "
                "be finite",
            )
        if start_value < 0 or end_value < start_value:
            raise ExecutionError(
                ERROR_RESULT_INTEGRITY_ERROR,
                f"materialize succeeded entry {clip_id!r} has an invalid "
                "time interval",
            )

        if format_version == 1:
            size = entry.get("size_bytes")
            if (
                isinstance(size, bool)
                or not isinstance(size, int)
                or size < 0
            ):
                raise ExecutionError(
                    ERROR_RESULT_INTEGRITY_ERROR,
                    f"materialize v1 succeeded entry {clip_id!r} needs a "
                    "non-negative size_bytes",
                )

        file_path = entry.get("formal_path")
        if isinstance(file_path, str) and file_path:
            normalized_path = os.path.normcase(os.path.abspath(file_path))
            if export_root and not normalized_path.startswith(
                normalized_root + os.sep
            ):
                raise ExecutionError(
                    ERROR_RESULT_INTEGRITY_ERROR,
                    f"materialize succeeded entry {clip_id!r} escapes the "
                    "frozen export root",
                )
    return format_version


def _validate_manifest_structure(doc: dict[str, Any]) -> dict[str, int]:
    """Validate manifest counts (integers, non-negative) and stage field.

    Returns the validated counts for cross-checking against the result
    document.
    """
    counts: dict[str, int] = {}
    for field in ("gif_count", "failed_count", "cancelled_count"):
        value = doc.get(field)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ExecutionError(
                ERROR_RESULT_INTEGRITY_ERROR,
                f"materialize manifest {field} must be an integer",
            )
        if value < 0:
            raise ExecutionError(
                ERROR_RESULT_INTEGRITY_ERROR,
                f"materialize manifest {field} must be non-negative",
            )
        counts[field] = value
    stage_field = doc.get("stage")
    if stage_field is not None and stage_field != "materialize":
        raise ExecutionError(
            ERROR_RESULT_INTEGRITY_ERROR,
            "materialize manifest stage must be 'materialize' when present",
        )
    return counts
