"""Keep local preview filenames safe for Gradio's unescaped file URLs."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import uuid

from PIL import Image

from app.services.source_identity import source_file_identity, source_sha256


def candidate_thumbnail(candidate_id: str, artifact_path: str, directory: str) -> str | None:
    """Build a first-frame JPEG for this specific file, independent of the candidate ID."""
    if not candidate_id or not artifact_path:
        return None
    source = Path(artifact_path)
    try:
        identity = source_file_identity(source)
        # A candidate can be relinked, replaced, or exported again under the same ID.
        key = hashlib.sha256(repr((os.path.abspath(source), identity)).encode()).hexdigest()
        target = Path(directory) / f"{key}.jpg"
        if target.is_file() and target.stat().st_size:
            return str(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f"{key}.{uuid.uuid4().hex}.tmp")
        try:
            with Image.open(source) as image:
                image.seek(0)
                frame = image.convert("RGB")
                frame.thumbnail((360, 240), Image.Resampling.LANCZOS)
                frame.save(temporary, "JPEG", quality=82, optimize=True)
            if source_file_identity(source) != identity:
                return None
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        return str(target)
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError):
        return None


def preview_path(path_value: str | None) -> str | None:
    """Alias URL-sensitive filenames while leaving feedback paths untouched.

    Gradio retains the basename when caching images and directly appends it to
    ``/file=``. A literal percent escape or fragment marker then addresses a
    different file. Use an ASCII basename for display only, including preloads.
    """
    if not path_value:
        return path_value
    source = Path(path_value)
    if not any(character in source.name for character in "%#?"):
        return path_value
    # Alias only URL-sensitive names. Keep a snapshot independent of the
    # original so a later in-place write cannot change a previously served URL.
    try:
        key = source_sha256(source)
        cache = Path("data/previews/candidates")
        target = cache / f"{key}{source.suffix.lower()}"
        if target.is_file() and source_sha256(target) == key:
            return str(target.resolve())
        cache.mkdir(parents=True, exist_ok=True)
        temporary = cache / f"{key}.{uuid.uuid4().hex}.tmp"
        try:
            shutil.copyfile(source, temporary)
            if source_sha256(temporary) != key or source_sha256(source) != key:
                return path_value
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        return str(target.resolve())
    except (OSError, ValueError):
        return path_value
