"""Local source identity shared by capture, search, preview and edit paths."""
from __future__ import annotations

from functools import lru_cache
import hashlib
import os
from pathlib import Path


def _identity(stat: os.stat_result) -> tuple[int, ...]:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def source_file_stat(path: Path) -> os.stat_result:
    # Windows stat(path) and fstat(handle) can expose different meanings of ctime.
    with path.open("rb") as stream:
        return os.fstat(stream.fileno())


def source_file_identity(path: Path) -> tuple[int, ...]:
    return _identity(source_file_stat(path))


@lru_cache(maxsize=128)
def _digest(path: Path, identity: tuple[int, ...]) -> str:
    with path.open("rb") as stream:
        if _identity(os.fstat(stream.fileno())) != identity:
            raise ValueError("计算文件身份时文件已更改")
        value = hashlib.file_digest(stream, "sha256").hexdigest()
    if source_file_identity(path) != identity:
        raise ValueError("计算文件身份时文件已更改")
    return value


def source_sha256(path: str | Path) -> str:
    """Return a full content hash, memoized only for the same local file identity."""
    try:
        source = Path(path).expanduser().resolve(strict=True)
        return _digest(source, source_file_identity(source))
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"无法读取文件 {path}") from exc
