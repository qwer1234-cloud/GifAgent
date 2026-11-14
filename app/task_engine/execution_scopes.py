"""Immutable task execution scope registry with path normalization.

Scopes are registered by the trusted host before any tool submission.
A scope pins the source directory, the exact video list, allowed
extensions and a frozen base configuration.  Revisions are immutable:
a new scan or config change produces a new ``scope_revision`` instead
of overwriting the stored snapshot.

The digest deliberately excludes auto-resolved ephemeral endpoints so a
WSL IP change never breaks request replay, while the stored snapshot
keeps whatever the host froze.
"""

from __future__ import annotations

import json
import os
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from app.task_engine.execution_models import (
    ERROR_INVALID_ARGUMENT,
    ERROR_SCOPE_NOT_FOUND,
    ERROR_STORAGE_INTEGRITY_ERROR,
    ExecutionError,
    ScopeSnapshot,
)
from app.task_engine.fingerprints import canonical_hash

if TYPE_CHECKING:
    from app.task_engine.repository import TaskRepository

# Sections whose ``base_url`` may hold an auto-resolved ephemeral endpoint.
_ENDPOINT_SECTION_PATHS: tuple[tuple[str, ...], ...] = (
    ("vlm",),
    ("embedding",),
    ("quality_moe", "judge"),
)


def _require_positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ExecutionError(
            ERROR_INVALID_ARGUMENT,
            f"{name} must be a positive integer",
        )
    return value


def normalize_real_path(path: str) -> str:
    """Resolve the real absolute path with Windows case normalization.

    Used at registration time where touching the filesystem is allowed.
    """
    text = str(path).strip()
    if not text:
        raise ExecutionError(
            ERROR_INVALID_ARGUMENT, "path must be a non-empty string"
        )
    expanded = os.path.expanduser(text)
    resolved = os.path.realpath(expanded)
    return os.path.normcase(os.path.abspath(resolved))


def _norm_path_no_disk(path: str) -> str:
    """Case/separator-normalize an absolute path without disk access."""
    return os.path.normcase(os.path.abspath(str(path)))


def _within(child: str, ancestor: str) -> bool:
    if child == ancestor:
        return True
    prefix = ancestor.rstrip("\\/") + os.sep
    alt_prefix = ancestor.rstrip("\\/") + "/"
    return child.startswith(prefix) or child.startswith(alt_prefix)


def _stable_config_for_digest(config: dict[str, Any]) -> dict[str, Any]:
    """Deep-copy a config for hashing with ephemeral endpoints neutralized.

    ``base_url`` values under vlm / embedding / quality_moe.judge that are
    auto-resolved WSL addresses are replaced with the stable ``auto``
    marker so replays after a reboot still match.  Underscore-prefixed
    runtime metadata keys are excluded as well.
    """
    from app.services.ollama_runtime import is_ephemeral_wsl_endpoint

    stable = {
        k: deepcopy(v)
        for k, v in config.items()
        if not str(k).startswith("_")
    }
    for section_path in _ENDPOINT_SECTION_PATHS:
        node: Any = stable
        for key in section_path:
            node = node.get(key) if isinstance(node, dict) else None
            if node is None:
                break
        if not isinstance(node, dict):
            continue
        base_url = node.get("base_url")
        if not isinstance(base_url, str):
            continue
        text = base_url.strip()
        if not text or text.lower() == "auto" or is_ephemeral_wsl_endpoint(text):
            node["base_url"] = "auto"
    return stable


def _scope_digest_from_payload(payload: dict[str, Any]) -> str:
    """Stable digest over the normalized snapshot, excluding endpoints."""
    stable = _stable_config_for_digest(payload.get("base_config") or {})
    digest_payload = {
        "directory": payload.get("directory"),
        "video_paths": list(payload.get("video_paths") or []),
        "extensions": list(payload.get("extensions") or []),
        "base_config": stable,
        "max_output_per_video": payload.get("max_output_per_video"),
    }
    return canonical_hash(digest_payload)


def _snapshot_payload(snapshot: ScopeSnapshot) -> dict[str, Any]:
    return {
        "namespace": snapshot.namespace,
        "scope_id": snapshot.scope_id,
        "scope_revision": snapshot.scope_revision,
        "directory": snapshot.directory,
        "video_paths": list(snapshot.video_paths),
        "extensions": list(snapshot.extensions),
        "base_config": snapshot.base_config,
        "max_output_per_video": snapshot.max_output_per_video,
    }


def _normalize_snapshot(snapshot: ScopeSnapshot) -> dict[str, Any]:
    """Validate and normalize a registration request into a payload."""
    namespace = snapshot.namespace
    scope_id = snapshot.scope_id
    if not isinstance(namespace, str) or not namespace.strip():
        raise ExecutionError(
            ERROR_INVALID_ARGUMENT, "namespace must be a non-empty string"
        )
    if not isinstance(scope_id, str) or not scope_id.strip():
        raise ExecutionError(
            ERROR_INVALID_ARGUMENT, "scope_id must be a non-empty string"
        )
    _require_positive_int(snapshot.scope_revision, "scope_revision")

    directory = normalize_real_path(snapshot.directory)
    if not os.path.isdir(directory):
        raise ExecutionError(
            ERROR_INVALID_ARGUMENT,
            f"scope directory does not exist: {snapshot.directory}",
        )

    raw_paths = tuple(snapshot.video_paths or ())
    if not raw_paths:
        raise ExecutionError(
            ERROR_INVALID_ARGUMENT,
            "scope video_paths must not be empty",
        )
    normalized_paths: list[str] = []
    seen: set[str] = set()
    for raw in raw_paths:
        resolved = normalize_real_path(raw)
        if resolved in seen:
            continue
        if not os.path.isfile(resolved):
            raise ExecutionError(
                ERROR_INVALID_ARGUMENT,
                f"scope video does not exist: {raw}",
            )
        if not _within(resolved, directory):
            raise ExecutionError(
                ERROR_INVALID_ARGUMENT,
                f"scope video escapes the scope directory: {raw}",
            )
        seen.add(resolved)
        normalized_paths.append(resolved)
    normalized_paths.sort()

    extensions = tuple(
        sorted(
            {
                "." + ext.strip().lower().lstrip(".")
                for ext in snapshot.extensions
                if str(ext).strip()
            }
        )
    )

    base_config = deepcopy(snapshot.base_config)
    if not isinstance(base_config, dict):
        raise ExecutionError(
            ERROR_INVALID_ARGUMENT, "base_config must be a dict"
        )
    adaptive = base_config.get("adaptive")
    if not isinstance(adaptive, dict):
        adaptive = {}
        base_config["adaptive"] = adaptive
    # Host-registered scopes never wipe output directories.
    adaptive["clear_output_dir"] = False
    base_max_output = adaptive.get("max_output")
    _require_positive_int(base_max_output, "base_config adaptive.max_output")

    if snapshot.max_output_per_video is None:
        limit = int(str(base_max_output))
    else:
        limit = _require_positive_int(
            snapshot.max_output_per_video, "max_output_per_video"
        )
        if int(str(base_max_output)) > limit:
            raise ExecutionError(
                ERROR_INVALID_ARGUMENT,
                "base_config adaptive.max_output exceeds the registered "
                "max_output_per_video limit",
            )

    return {
        "namespace": namespace,
        "scope_id": scope_id,
        "scope_revision": snapshot.scope_revision,
        "directory": directory,
        "video_paths": normalized_paths,
        "extensions": extensions,
        "base_config": base_config,
        "max_output_per_video": limit,
    }


def _snapshot_from_payload(payload: dict[str, Any], digest: str) -> ScopeSnapshot:
    return ScopeSnapshot(
        namespace=str(payload["namespace"]),
        scope_id=str(payload["scope_id"]),
        scope_revision=int(payload["scope_revision"]),
        directory=str(payload["directory"]),
        video_paths=tuple(str(p) for p in payload.get("video_paths") or ()),
        extensions=tuple(str(e) for e in payload.get("extensions") or ()),
        base_config=deepcopy(payload.get("base_config") or {}),
        max_output_per_video=int(payload["max_output_per_video"]),
        scope_digest=digest,
    )


def register_scope(
    repo: TaskRepository, snapshot: ScopeSnapshot
) -> ScopeSnapshot:
    """Persist a normalized, immutable scope snapshot.

    Same key + same digest is idempotent; same key + different digest is
    a storage integrity error (never an overwrite).
    """
    payload = _normalize_snapshot(snapshot)
    digest = _scope_digest_from_payload(payload)

    conn = repo.conn
    if hasattr(conn, "in_transaction") and conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT scope_digest FROM task_execution_scopes "
            "WHERE namespace=? AND scope_id=? AND scope_revision=?",
            (payload["namespace"], payload["scope_id"], payload["scope_revision"]),
        ).fetchone()
        if row is not None:
            if row["scope_digest"] != digest:
                raise ExecutionError(
                    ERROR_STORAGE_INTEGRITY_ERROR,
                    "scope snapshot already registered with a different "
                    "digest; create a new scope_revision instead",
                    details={
                        "namespace": payload["namespace"],
                        "scope_id": payload["scope_id"],
                        "scope_revision": payload["scope_revision"],
                    },
                )
            conn.commit()
        else:
            conn.execute(
                "INSERT INTO task_execution_scopes "
                "(namespace, scope_id, scope_revision, snapshot_json, "
                " scope_digest, created_at) VALUES (?,?,?,?,?,?)",
                (
                    payload["namespace"],
                    payload["scope_id"],
                    payload["scope_revision"],
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    digest,
                    _utcnow_iso(),
                ),
            )
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    return load_scope(
        repo, payload["namespace"], payload["scope_id"], payload["scope_revision"]
    )


def load_scope(
    repo: TaskRepository,
    namespace: str,
    scope_id: str,
    revision: int | None = None,
) -> ScopeSnapshot:
    """Load a stored scope snapshot by original ID and revision.

    Without an explicit revision the maximum registered revision is used.
    The stored snapshot is verified against its digest; a mismatch is a
    storage integrity error, never rebuilt from the current directory or
    YAML.
    """
    conn = repo.conn
    if revision is None:
        row = conn.execute(
            "SELECT MAX(scope_revision) AS max_rev FROM task_execution_scopes "
            "WHERE namespace=? AND scope_id=?",
            (namespace, scope_id),
        ).fetchone()
        if row is None or row["max_rev"] is None:
            raise ExecutionError(
                ERROR_SCOPE_NOT_FOUND,
                f"scope {scope_id!r} is not registered in namespace {namespace!r}",
            )
        revision = int(str(row["max_rev"]))

    row = conn.execute(
        "SELECT snapshot_json, scope_digest FROM task_execution_scopes "
        "WHERE namespace=? AND scope_id=? AND scope_revision=?",
        (namespace, scope_id, revision),
    ).fetchone()
    if row is None:
        raise ExecutionError(
            ERROR_SCOPE_NOT_FOUND,
            f"scope {scope_id!r} revision {revision} is not registered "
            f"in namespace {namespace!r}",
        )
    payload = json.loads(row["snapshot_json"])
    if _scope_digest_from_payload(payload) != row["scope_digest"]:
        raise ExecutionError(
            ERROR_STORAGE_INTEGRITY_ERROR,
            "stored scope snapshot does not match its digest",
            details={
                "namespace": namespace,
                "scope_id": scope_id,
                "scope_revision": revision,
            },
        )
    return _snapshot_from_payload(payload, row["scope_digest"])


def scopes_overlap(
    directory_a: str,
    paths_a: tuple[str, ...],
    directory_b: str,
    paths_b: tuple[str, ...],
) -> bool:
    """Pure-path overlap test between two submission scopes.

    - Two explicit lists overlap when they share a normalized absolute
      path, even under different directory roots.
    - An empty list means "whole directory": it overlaps any explicit
      file inside that directory tree and any nested whole-directory
      scope.
    - No disk access: paths are compared with normcase/abspath only.
    """
    dir_a = _norm_path_no_disk(directory_a)
    dir_b = _norm_path_no_disk(directory_b)
    set_a = {
        _norm_path_no_disk(p) for p in (paths_a or ()) if str(p).strip()
    }
    set_b = {
        _norm_path_no_disk(p) for p in (paths_b or ()) if str(p).strip()
    }
    if set_a and set_b:
        return bool(set_a & set_b)
    if set_a:
        return any(_within(p, dir_b) for p in set_a)
    if set_b:
        return any(_within(p, dir_a) for p in set_b)
    return dir_a == dir_b or _within(dir_a, dir_b) or _within(dir_b, dir_a)


def _utcnow_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()
