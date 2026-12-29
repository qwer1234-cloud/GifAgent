"""Fail-closed filesystem primitives for the packaging CLI (no application imports)."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import NotRequired, TypedDict


class _BackupEntry(TypedDict):
    copy: str
    sha256: str
    source: NotRequired[str]
    size: NotRequired[int]


class _BackupManifest(TypedDict):
    files: list[_BackupEntry]
    databases: NotRequired[list[_BackupEntry]]
    kind: NotRequired[str]
    roots: NotRequired[list[str]]


class _SwapRecord(TypedDict):
    state: str
    installed: str
    staged: str
    old: dict[str, str | None]
    new: dict[str, str | None]


class SafetyError(RuntimeError):
    pass


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _is_junction(path: Path) -> bool:
    check = getattr(path, "is_junction", None)
    if check is not None:
        return bool(check())
    if sys.platform != "win32":
        return False
    # Python 3.11 lacks Path.is_junction. Only the Windows mount-point tag
    # identifies a junction. Other reparse points retain the safety checks below.
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return bool(info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                and info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT)


def no_links(path: Path) -> Path:
    """Reject even ancestor reparse points before touching managed program trees."""
    path = Path(os.path.abspath(path))
    for part in (path, *path.parents):
        if part.is_symlink() or _is_junction(part):
            raise SafetyError(f"Linked managed path: {part}")
        if part.exists() and getattr(part.lstat(), "st_file_attributes", 0) & 1024:
            raise SafetyError(f"Unknown reparse point: {part}")
    return path


def inventory(roots: Iterable[str | Path]) -> dict[str, dict[str, str | int]]:
    entries: dict[str, dict[str, str | int]] = {}
    def visit(path: Path, ancestors: frozenset[Path]) -> None:
        key = str(path.absolute())
        if path.name == ".gifagent-runtime.lock":
            return
        if path.is_symlink() or _is_junction(path):
            target = path.resolve(strict=True)
            entries[key] = {"kind": "link", "target": str(target), "raw_target": os.readlink(path)}
            if target in ancestors:
                raise SafetyError(f"Link cycle: {path}")
            visit(target, ancestors)
            return
        if key in entries:
            return
        if not path.exists():
            entries[key] = {"kind": "missing"}
            return
        info = path.lstat()
        if getattr(info, "st_file_attributes", 0) & 1024:
            raise SafetyError(f"Unknown reparse point: {path}")
        if path.is_dir():
            canonical = path.resolve()
            if canonical in ancestors:
                raise SafetyError(f"Directory cycle: {path}")
            entries[key] = {"kind": "directory"}
            for child in sorted(path.iterdir()):
                visit(child, ancestors | {canonical})
        elif stat.S_ISREG(info.st_mode):
            digest = sha256(path)
            after = path.stat()
            if (info.st_size, info.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise SafetyError(f"Source changed during hashing: {path}")
            entries[key] = {"kind": "file", "size": info.st_size, "sha256": digest}
        else:
            raise SafetyError(f"Unsupported file: {path}")
    for root in roots:
        visit(Path(root).absolute(), frozenset())
    return dict(sorted(entries.items()))


def backup_gifs(roots: Iterable[str | Path], destination: Path) -> _BackupManifest:
    """Copy published GIFs, following export junctions and visiting each target once."""
    destination = no_links(destination)
    root_paths = [Path(p).absolute() for p in roots]
    visited: set[Path] = set()
    sources: dict[Path, int] = {}

    def collect(directory: Path) -> None:
        directory = directory.resolve(strict=True)
        if destination.is_relative_to(directory) or directory.is_relative_to(destination):
            raise SafetyError(f"GIF backup overlaps export directory: {directory}")
        if directory in visited:
            return
        visited.add(directory)
        for child in directory.iterdir():
            target = child.resolve(strict=True) if child.is_symlink() or _is_junction(child) else child
            if target.is_dir():
                collect(target)
            elif child.suffix.lower() == ".gif":
                source = child.resolve(strict=True)
                info = source.stat()
                if not stat.S_ISREG(info.st_mode):
                    raise SafetyError(f"Expected a GIF file: {source}")
                sources[source] = info.st_size

    for root in root_paths:
        try:
            root.lstat()
        except FileNotFoundError:
            continue
        collect(root)

    destination.mkdir(parents=True, exist_ok=False)
    if shutil.disk_usage(destination).free < sum(sources.values()):
        raise SafetyError("Insufficient space for GIF backup")
    files = destination / "files"
    files.mkdir()
    records: list[_BackupEntry] = []
    for source, size in sorted(sources.items()):
        copy = files / f"{len(records):08d}.gif"
        digest = hashlib.sha256()
        with source.open("rb") as src, copy.open("xb") as dst:
            before = os.fstat(src.fileno())
            while chunk := src.read(1024 * 1024):
                digest.update(chunk)
                dst.write(chunk)
            after = os.fstat(src.fileno())
        if (before.st_mtime_ns != after.st_mtime_ns or after.st_size != size
                or copy.stat().st_size != size or sha256(copy) != digest.hexdigest()):
            raise SafetyError(f"GIF backup verification failed: {source}")
        records.append({"source": str(source), "copy": str(copy.relative_to(destination)),
                        "size": size, "sha256": digest.hexdigest()})
    manifest: _BackupManifest = {"kind": "exported_gifs", "roots": [str(p) for p in root_paths], "files": records}
    write_json(destination / "backup.json", manifest)
    return manifest


def verify_backup(destination: Path) -> _BackupManifest:
    manifest: _BackupManifest = json.loads((destination / "backup.json").read_text(encoding="utf-8"))
    for entry in manifest["files"] + manifest.get("databases", []):
        path = no_links(destination / entry["copy"])
        if not path.is_relative_to(destination.resolve()) or not path.is_file() or sha256(path) != entry["sha256"]:
            raise SafetyError(f"Invalid backup copy: {entry['copy']}")
    for entry in manifest.get("databases", []):
        uri = (destination / entry["copy"]).as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise SafetyError("Invalid backup database")
    return manifest


def tree_digest(path: Path) -> str | None:
    if not path.exists():
        return None
    no_links(path)
    if path.is_file():
        return sha256(path)
    entries = inventory([path])
    if any(e["kind"] == "link" for e in entries.values()):
        raise SafetyError("Links are forbidden in program payloads")
    relative = {str(Path(p).relative_to(path)): e for p, e in entries.items()}
    return hashlib.sha256(json.dumps(relative, sort_keys=True).encode()).hexdigest()


@contextmanager
def exclude_executable_launch(path: Path, expected: str | None) -> Iterator[None]:
    """Deny reads/execution of the old Windows image while allowing its rename.

    New images obey RuntimeLock; this handle closes the legacy-launch race.
    Read and verify through our handle since ordinary opens are now denied.
    """
    if sys.platform != "win32" or not path.exists():
        yield
        return
    import ctypes
    import msvcrt
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    # GENERIC_READ, FILE_SHARE_DELETE, OPEN_EXISTING.
    handle = kernel.CreateFileW(str(path), 0x80000000, 4, None, 3, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise SafetyError("Cannot exclude executable launch; close the running application")
    fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    with os.fdopen(fd, "rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise SafetyError("Old executable changed before install")
        yield


class ProgramSwap:
    """Write-ahead journal; recovery examines actual hashes, not move counters.

    Caller must hold maintenance locks throughout validation and installation.
    Rollback never restores data, and never overwrites unknown program bytes.
    """
    names = ("GifAgentUI.exe", "_internal", "version_manifest.json")

    def __init__(self, installed: Path, staged: Path, release: Path) -> None:
        self.installed, self.staged, self.release = map(no_links, (installed, staged, release))
        for a, b in ((self.installed, self.staged), (self.installed, self.release), (self.staged, self.release)):
            if a == b or a.is_relative_to(b) or b.is_relative_to(a):
                raise SafetyError("Program transaction paths must be disjoint")
        self.journal = self.release / "transaction.json"
        self.old = self.release / "old_program"
        self.rejected = self.release / "rejected_program"

    def install(self) -> None:
        if self.journal.exists():
            raise SafetyError("Existing transaction; recover before installing")
        record: _SwapRecord = {"state": "installing", "installed": str(self.installed),
                               "staged": str(self.staged), "old": {}, "new": {}}
        for name in self.names:
            record["old"][name] = tree_digest(self.installed / name)
            record["new"][name] = tree_digest(self.staged / name)
            if record["new"][name] is None:
                raise SafetyError(f"Missing package entry: {name}")
        self.old.mkdir(parents=True, exist_ok=False)
        self.installed.mkdir(parents=True, exist_ok=True)
        write_json(self.journal, record)
        with exclude_executable_launch(self.installed / "GifAgentUI.exe", record["old"]["GifAgentUI.exe"]):
            for name in self.names:
                if record["old"][name] is not None:
                    os.replace(self.installed / name, self.old / name)
                os.replace(self.staged / name, self.installed / name)
        record["state"] = "installed_unverified"
        write_json(self.journal, record)

    def commit(self) -> None:
        record = self._record()
        for name in self.names:
            if tree_digest(self.installed / name) != record["new"][name]:
                raise SafetyError("Installed program changed")
        record["state"] = "complete"
        write_json(self.journal, record)

    def _record(self) -> _SwapRecord:
        record: _SwapRecord = json.loads(self.journal.read_text(encoding="utf-8"))
        if record["installed"] != str(self.installed) or record["staged"] != str(self.staged):
            raise SafetyError("Transaction paths changed")
        return record

    def rollback(self) -> None:
        record = self._record()
        # Validate the entire transaction before the first recovery move.
        for name in self.names:
            current = tree_digest(self.installed / name)
            old = tree_digest(self.old / name)
            rejected = tree_digest(self.rejected / name)
            if current not in (None, record["old"][name], record["new"][name]):
                raise SafetyError(f"Installed program changed/unknown: {name}")
            if old not in (None, record["old"][name]) or rejected not in (None, record["new"][name]):
                raise SafetyError(f"Recovery program changed: {name}")
            if record["old"][name] is not None and current != record["old"][name] and old is None:
                raise SafetyError(f"Missing old program: {name}")
            if current == record["new"][name] and current != record["old"][name] and rejected is not None:
                raise SafetyError(f"Recovery destination already occupied: {name}")
        record["state"] = "rolling_back"
        write_json(self.journal, record)
        self.rejected.mkdir(exist_ok=True)
        for name in self.names:
            current = tree_digest(self.installed / name)
            if current == record["old"][name]:
                continue
            if current is not None:
                os.replace(self.installed / name, self.rejected / name)
            if record["old"][name] is not None:
                os.replace(self.old / name, self.installed / name)
        record["state"] = "rolled_back"
        write_json(self.journal, record)
