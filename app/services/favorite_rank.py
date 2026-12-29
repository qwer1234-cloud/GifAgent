"""Optional favorite reranking, with model inference isolated from the app."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path, PureWindowsPath
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Any
import unicodedata
from zipfile import BadZipFile

import numpy as np
import numpy.typing as npt

from app.services.favorite_rank_math import REVISION, rank_components

VIDEO_SUFFIXES = {".mp4", ".mkv", ".wmv", ".mov", ".avi", ".webm", ".m4v"}


def _source_name(value: str | Path) -> str:
    path = PureWindowsPath(value)
    stem = path.stem if path.suffix.lower() in VIDEO_SUFFIXES else path.name
    return "".join(char for char in unicodedata.normalize("NFKC", stem).casefold() if char.isalnum())


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _read_references(db: Path, video: Path, clips: Sequence[dict[str, Any]]) -> list[dict[str, str]]:
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
        rows = conn.execute("""
            SELECT f.full_path, c.artifact_path, c.source_video_path, c.source_video_sha256
            FROM favorite_gifs f JOIN candidate_gifs c USING(candidate_id)
            ORDER BY f.candidate_id
        """).fetchall()
    if not rows:
        return []
    source_hashes = {str(clip.get("source_video_sha256") or "").strip().lower() for clip in clips}
    source_hashes = {
        value for value in source_hashes
        if len(value) == 64 and all(char in "0123456789abcdef" for char in value)
    }
    if len(source_hashes) != 1:
        source_hashes = {_digest(video)}
    source_names = {_source_name(str(video))}
    refs, seen = [], set()
    for full, artifact, source, source_hash in rows:
        if not source or not source_hash:
            continue
        source_hash = str(source_hash).strip().lower()
        source_name = _source_name(source.strip())
        if not source_name or not source_hash or source_hash in source_hashes or source_name in source_names:
            continue
        for value in (full, artifact):
            if not value:
                continue
            try:
                path = Path(value).resolve(strict=True)
                checksum = _digest(path)
            except OSError:
                continue
            if checksum not in seen:
                refs.append({"path": str(path), "source": source_hash, "digest": checksum})
                seen.add(checksum)
            break
    return refs


def _runtime(worker_name: str = "qwen_rank_worker.py") -> tuple[list[str], Callable[[str | Path], str]]:
    python = os.getenv("GIFAGENT_QWEN_RANK_PYTHON")
    model = os.getenv("GIFAGENT_QWEN_RANK_MODEL")
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
    worker = root / "scripts" / worker_name
    if not worker.is_file():
        raise ValueError("favorite embedding worker script is missing")
    if os.name == "nt" and not python:
        distro = os.getenv("GIFAGENT_QWEN_RANK_WSL_DISTRO", "Ubuntu-20.04")
        if model and PureWindowsPath(model).is_absolute():
            model = _wsl_path(model)
        command = [
            "wsl.exe", "-d", distro, "--exec", "sh", "-c",
            'base="$HOME/.local/share/gifagent-qwen-rank"; '
            'exec "$base/venv/bin/python" "$1" "${2:-$base/model}" "$3" "$4"',
            "gifagent-rank", _wsl_path(worker), model or "",
        ]
        return command, _wsl_path
    install = Path.home() / ".local" / "share" / "gifagent-qwen-rank"
    command = [python or str(install / "venv/bin/python"), str(worker), model or str(install / "model")]
    return command, str


def _wsl_path(path: str | Path) -> str:
    win = PureWindowsPath(path)
    if len(win.drive) != 2 or win.drive[1] != ":":
        raise ValueError("favorite embedding in WSL requires a drive-letter path")
    return "/mnt/" + win.drive[0].lower() + "/" + "/".join(win.parts[1:])


def _embed(
    video: Path, windows: Sequence[tuple[float, float]], refs: Sequence[dict[str, str]], cache: Path,
) -> tuple[npt.NDArray[Any], npt.NDArray[Any], list[str]]:
    command, translate = _runtime()
    local_refs = []
    for ref in refs:
        try:
            path = translate(ref["path"])
        except ValueError:
            continue
        local_refs.append({**ref, "path": path})
    if len({ref["source"] for ref in local_refs}) < 3:
        raise ValueError("fewer than three independent favorite sources accessible in the model runtime")
    payload = {
        "video": translate(video),
        "windows": windows,
        "refs": local_refs,
        "cache": translate(cache),
        "revision": REVISION,
    }
    with TemporaryDirectory(prefix="gifagent-favorite-rank-") as directory:
        request = Path(directory) / "request.json"
        response = Path(directory) / "response.npz"
        request.write_text(json.dumps(payload), encoding="utf8")
        proc = subprocess.run(
            [*command, translate(request), translate(response)],
            capture_output=True,
            timeout=1800,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode or not response.is_file():
            error = response.with_suffix(".error")
            if error.is_file():
                reason = error.read_text(encoding="utf8")
            else:
                output = proc.stderr or proc.stdout
                reason = output.decode("utf-16-le" if b"\x00" in output else "utf-8", errors="replace")
            reason = " ".join(reason.strip("\ufeff").split())[:300]
            detail = f": {reason}" if reason else ""
            raise ValueError(f"favorite embedding worker failed (exit {proc.returncode}){detail}")
        with np.load(response, allow_pickle=False) as result:
            return result["candidates"], result["references"], result["sources"].tolist()


def _valid_vectors(vectors: npt.NDArray[Any], count: int) -> bool:
    return bool(
        vectors.shape == (count, 2048)
        and np.isfinite(vectors).all()
        and np.allclose(np.linalg.norm(vectors, axis=1), 1, rtol=0, atol=0.01)
    )


def rerank_with_favorites(
    ranked_clips: list[dict[str, Any]], *, video_path: str | Path, windows: Sequence[tuple[float, float]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Apply the experimental B formula or return the original base order."""
    try:
        if len(ranked_clips) < 2:
            raise ValueError("fewer than two candidates")
        if len(windows) != len(ranked_clips):
            raise ValueError("candidate windows do not match the base ranking")
        bounds = [(float(start), float(end)) for start, end in windows]
        if any(not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end) for start, end in bounds):
            raise ValueError("invalid candidate window")
        scores = [float(clip["final_score"]) for clip in ranked_clips]
        if not all(map(math.isfinite, scores)):
            raise ValueError("invalid candidate base score")
        from app.db import DB_PATH

        app_data_dir = Path(DB_PATH).resolve().parent
        favorites_db = Path(os.environ.get("GIFAGENT_LIBRARY_DB") or DB_PATH)
        video = Path(video_path).resolve(strict=True)
        refs = _read_references(favorites_db, video, ranked_clips)
        if len({ref["source"] for ref in refs}) < 3:
            raise ValueError("fewer than three independent accessible favorite sources")
        candidates, references, sources = _embed(video, bounds, refs, app_data_dir / "favorite_rank_cache")
        if not _valid_vectors(candidates, len(ranked_clips)) or not _valid_vectors(references, len(sources)):
            raise ValueError("invalid favorite embedding matrix")
        order, similarity, base_percentile, similarity_percentile, blended = rank_components(
            scores, candidates, references, sources
        )
        clips = [
            {
                **ranked_clips[index],
                "favorite_rank_similarity": similarity[index],
                "favorite_rank_base_percentile": base_percentile[index],
                "favorite_rank_similarity_percentile": similarity_percentile[index],
                "favorite_rank_score": blended[index],
            }
            for index in order
        ]
        return clips, {
            "status": "applied",
            "reference_count": len(sources),
            "source_count": len(set(sources)),
        }
    except subprocess.TimeoutExpired:
        return ranked_clips, {"status": "fallback", "reason": "favorite embedding timed out"}
    except (OSError, ValueError, TypeError, KeyError, EOFError, BadZipFile, RuntimeError, sqlite3.Error) as exc:
        return ranked_clips, {"status": "fallback", "reason": str(exc)}
