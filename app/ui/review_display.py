"""Display values and dropdown choices shared by the two review layouts."""

from __future__ import annotations

from typing import Any


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _folder_label(folder: dict[str, Any]) -> str:
    relative = folder.get("relative_folder") or "."
    depth = 0 if relative == "." else relative.count("/") + 1
    indent = "  " * max(0, depth - 1)
    missing = folder.get("missing_count") or 0
    unmaterialized = folder.get("unmaterialized_count") or 0
    details = []
    if unmaterialized:
        details.append(f"{unmaterialized} new")
    if missing:
        details.append(f"{missing} missing")
    suffix = f", {', '.join(details)}" if details else ""
    return f"{indent}{relative} ({folder.get('count', 0)}{suffix})"


def next_reviewable_folder(
    previous_folders: list[dict[str, Any]],
    refreshed_folders: list[dict[str, Any]],
    current_folder: str | None,
) -> str | None:
    """Choose the next remaining folder in the loaded order, wrapping if needed."""
    remaining = {folder.get("folder") for folder in refreshed_folders if folder.get("folder")}
    if not remaining:
        return None

    previous_paths = [folder.get("folder") for folder in previous_folders if folder.get("folder")]
    try:
        current_index = previous_paths.index(current_folder)
    except ValueError:
        current_index = -1

    ordered_paths = previous_paths[current_index + 1:] + previous_paths[:current_index + 1]
    for path in ordered_paths:
        if path in remaining and path != current_folder:
            return path
    for folder in refreshed_folders:
        fallback: str | None = folder.get("folder")
        if fallback and fallback != current_folder:
            return fallback
    return None


def profile_publish_choices(payload: dict[str, Any]) -> tuple[list[str], str | None]:
    profiles = payload.get("profiles") or []
    choices = [
        profile["profile_version"]
        for profile in profiles
        if profile.get("status") in {"completed", "built"}
    ]
    return choices, (choices[0] if choices else None)
