"""Stage manifest files and artifact descriptors shared by direct and worker runs.

Stage implementations depend on this module without importing the dispatcher.
"""
from __future__ import annotations

import hashlib
import json
import os

from app.pipeline.timing import _attach_timings


_MANIFEST_NAME: dict[str, str] = {
    "discover": "discover_manifest.json",
    "sample": "sample_manifest.json",
    "vlm": "vlm_manifest.json",
    "refine": "refine_manifest.json",
    "synthesize": "synthesize_manifest.json",
    "rank_dedup": "rank_dedup_manifest.json",
    "gif_clip": "gif_clip_manifest.json",
    "materialize": "materialize_manifest.json",
}

_PREV_STAGE: dict[str, str | None] = {
    "discover": None,
    "sample": "discover",
    "vlm": "sample",
    "refine": "vlm",
    "synthesize": "refine",
    "rank_dedup": "synthesize",
    "gif_clip": "rank_dedup",
    "materialize": None,
}


def _load_manifest(work_dir: str, stage_name: str, prior_work_dirs: dict[str, str] | None = None) -> dict:
    """Load the manifest written by *stage_name* from the work directory.

    If *prior_work_dirs* is provided, it maps stage_name to the directory
    where that stage's manifests are stored (used for cross-stage reads).
    """
    manifest_name = _MANIFEST_NAME.get(stage_name, f"{stage_name}_manifest.json")
    search_dir = work_dir
    if prior_work_dirs and stage_name in prior_work_dirs:
        search_dir = prior_work_dirs[stage_name]
    path = os.path.join(search_dir, manifest_name)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def _save_manifest(
    work_dir: str,
    stage_name: str,
    data: dict,
    *,
    include_timings: bool = True,
) -> str:
    """Save *data* as the manifest for *stage_name*, return the path.

    Stage manifests carry a ``timings`` block so throughput is auditable
    per run.  Strictly-shaped side artifacts such as the rank candidate
    ledger opt out.
    """
    if include_timings:
        _attach_timings(data)
    manifest_name = _MANIFEST_NAME.get(stage_name, f"{stage_name}_manifest.json")
    path = os.path.join(work_dir, manifest_name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return path


def _make_artifact(path: str, artifact_kind: str, clip_id: str | None = None) -> dict:
    """Build an explicit artifact descriptor for use by the adapter.

    Phase 2: Every artifact must carry an explicit artifact_kind.
    The adapter validates this against the stage's whitelist.
    """
    abs_path = os.path.abspath(path)
    result: dict = {
        "path": abs_path,
        "artifact_kind": artifact_kind,
    }
    if clip_id is not None:
        result["clip_id"] = clip_id
    if os.path.exists(abs_path):
        result["size_bytes"] = os.path.getsize(abs_path)
    return result


def _hash_artifact_id(artifact_kind: str, path: str, stage_id: str = "", clip_id: str | None = None) -> str:
    """Generate a stable artifact_id hash compatible with
    ``app.task_engine.artifacts.make_artifact_id``.

    P1-3: Used by stage handlers to embed artifact_ids in manifests
    for cross-referencing by downstream stages.
    """
    from app.task_engine.artifacts import make_artifact_id
    return make_artifact_id(
        stage_id=stage_id, artifact_kind=artifact_kind, clip_id=clip_id, normalized_path=path,
    )


def _read_upstream_manifest(inputs: dict, artifact_kind: str, stage: str) -> dict:
    """Read an upstream manifest from the input dict (P0-2 protocol).

    Looks up *artifact_kind* in *inputs*, reads the first artifact's file,
    and validates the manifest structure via ``validate_manifest_json``.

    P1-2: All validation errors raise ``ValueError`` (which the worker
    converts to a structured ``StageError``).  Errors include:
    missing fields, wrong stage, wrong clip_id, unsupported version,
    empty JSON, wrong encoding, manifest/GIF SHA mismatch.

    Raises ``ValueError`` if missing, invalid, or inconsistent.
    """
    from app.task_engine.artifacts import validate_manifest_json

    entries = inputs.get(artifact_kind, [])
    if not entries:
        raise ValueError(
            f"No {artifact_kind} entry in input manifest for stage {stage!r}"
        )
    ref = entries[0]
    path = ref.get("path", "")
    if not path or not os.path.exists(path):
        raise ValueError(f"Input artifact file not found: {path}")

    # P1-2: Read raw bytes and validate via shared validator.
    try:
        with open(path, "rb") as f:
            raw_bytes = f.read()
    except (UnicodeDecodeError, OSError) as exc:
        raise ValueError(
            f"Cannot read manifest file {path}: {exc}"
        ) from exc

    if not raw_bytes:
        raise ValueError(f"Empty manifest file: {path}")
    recorded_sha = ref.get("sha256")
    if isinstance(recorded_sha, str) and recorded_sha:
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if actual_sha != recorded_sha:
            raise ValueError(f"{artifact_kind} SHA-256 mismatch")
    recorded_size = ref.get("size_bytes")
    if (
        isinstance(recorded_size, int)
        and not isinstance(recorded_size, bool)
        and len(raw_bytes) != recorded_size
    ):
        raise ValueError(f"{artifact_kind} size mismatch")

    # Determine the expected producer stage from the artifact kind.
    _EXPECTED_PRODUCER: dict[str, str] = {
        "discover_manifest": "discover",
        "sample_manifest": "sample",
        "vlm_manifest": "vlm",
        "refine_manifest": "refine",
        "synthesize_manifest": "synthesize",
        "rank_dedup_manifest": "rank_dedup",
        "gif_clip_manifest": "gif_clip",
    }
    expected_producer = _EXPECTED_PRODUCER.get(artifact_kind)
    expected_clip_id = ref.get("clip_id") or None

    # P1-2: Call shared validator with expected stage, clip_id.
    lineage_kwargs = {}
    if artifact_kind == "rank_dedup_manifest":
        lineage_kwargs["require_external_quality_ledger"] = True
        ledger_entries = inputs.get("rank_candidate_ledger", [])
        upstream_entries = inputs.get("synthesize_manifest", [])
        if ledger_entries and upstream_entries:
            ledger_ref = ledger_entries[0]
            ledger_path = ledger_ref.get("path", "")
            if not ledger_path or not os.path.exists(ledger_path):
                raise ValueError(f"Input artifact file not found: {ledger_path}")
            with open(ledger_path, "rb") as ledger_file:
                ledger_bytes = ledger_file.read()
            lineage_kwargs.update({
                "candidate_ledger_bytes": ledger_bytes,
                "candidate_ledger_ref": ledger_ref,
                "upstream_artifact_ref": upstream_entries[0],
            })

    data = validate_manifest_json(
        raw_bytes,
        artifact_kind=artifact_kind,
        expected_stage=expected_producer,
        expected_clip_id=expected_clip_id,
        **lineage_kwargs,
    )

    # P1-2: For gif_clip_manifest, additionally verify SHA
    # matches the gif_file artifact.
    if artifact_kind == "gif_clip_manifest":
        gif_entries = inputs.get("gif_file", [])
        matching_gif = None
        for ge in gif_entries:
            if ge.get("clip_id") == expected_clip_id:
                matching_gif = ge
                break
        if matching_gif:
            manifest_sha = data.get("sha256")
            if manifest_sha and manifest_sha != matching_gif.get("sha256"):
                raise ValueError(
                    f"gif_clip_manifest SHA-256 mismatch for clip "
                    f"{expected_clip_id!r}: manifest says {manifest_sha[:16]}..., "
                    f"gif_file says {str(matching_gif.get('sha256'))[:16]}..."
                )

    return data


def _load_input_manifest(work_dir: str, stage: str, prior_work_dirs: dict[str, str] | None = None) -> dict:
    """Load the manifest from the stage immediately preceding *stage*.

    Uses *prior_work_dirs* to locate manifests from previous stages'
    work directories.  Raises ValueError if the manifest is missing
    or invalid when the stage requires one.
    """
    prev = _PREV_STAGE.get(stage)
    if prev is None:
        return {}
    search_dir = work_dir
    if prior_work_dirs and prev in prior_work_dirs:
        search_dir = prior_work_dirs[prev]
    manifest_name = _MANIFEST_NAME.get(prev, f"{prev}_manifest.json")
    path = os.path.join(search_dir, manifest_name)
    if not os.path.exists(path):
        raise ValueError(
            f"Input manifest not found for stage {stage!r}: "
            f"expected {prev}_manifest.json in {search_dir}"
        )
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if data.get("stage") != prev:
        raise ValueError(
            f"Manifest at {path} has wrong stage: "
            f"expected {prev!r}, got {data.get('stage')!r}"
        )
    schema_version = data.get("schema_version")
    if schema_version is None:
        raise ValueError(f"Manifest at {path} has no schema_version")
    return data
