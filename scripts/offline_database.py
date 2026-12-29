"""Read local, closed SQLite files without opening a live application's database."""

from __future__ import annotations

from contextlib import closing, contextmanager
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
from typing import Iterator


class Blocked(Exception):
    """Only fixed, non-sensitive reason codes may reach the report."""


def _windows_database_names(path: Path) -> set[Path]:
    """SQLite may use either the long or the 8.3 leaf when naming its sidecars."""
    import ctypes
    from ctypes import wintypes

    # Reject UNC, device names, streams, wildcards and ambiguous Win32 trimming
    # before probing the filesystem. Never enumerate other directory entries.
    if (not re.fullmatch(r"[a-zA-Z]:", path.drive) or not path.name
            or any(part != ".." and (part.endswith((" ", ".")) or re.search(r"[:*?]", part))
                   for part in path.parts[1:])):
        raise Blocked("unsafe_database_path")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    if kernel.GetDriveTypeW(path.anchor) not in (2, 3, 5, 6):  # local drives only
        raise Blocked("unsafe_database_path")
    for parent in reversed(path.parents):
        if parent.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise Blocked("unsafe_database_path")

    kernel.FindFirstFileW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.WIN32_FIND_DATAW)]
    kernel.FindFirstFileW.restype = wintypes.HANDLE
    kernel.FindClose.argtypes = [wintypes.HANDLE]
    info = wintypes.WIN32_FIND_DATAW()
    handle = kernel.FindFirstFileW(str(path), ctypes.byref(info))
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if info.dwFileAttributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise Blocked("unsafe_database_path")
        return {path.with_name(name) for name in (path.name, info.cFileName, info.cAlternateFileName)
                if name}
    finally:
        kernel.FindClose(handle)


def _offline_file(path: Path) -> os.stat_result:
    bases = _windows_database_names(path) if sys.platform == "win32" else {path}
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise Blocked("not_single_regular_file")
    for suffix in ("-wal", "-journal", "-shm"):
        for base in bases:
            try:
                Path(str(base) + suffix).lstat()
            except FileNotFoundError:
                continue
            # Even an empty sidecar may indicate an open database. Never checkpoint it.
            raise Blocked("sidecar" + suffix)
    return info


@contextmanager
def _deny_writers(path: Path) -> Iterator[None]:
    """immutable=1 skips SQLite locks. Hold a separate guard for this offline scan."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        # GENERIC_READ, FILE_SHARE_READ only, OPEN_EXISTING.
        handle = kernel.CreateFileW(str(path), 0x80000000, 1, None, 3, 0, None)
        if handle == ctypes.c_void_p(-1).value:
            raise Blocked("locked_or_unreadable")
        try:
            yield
        finally:
            kernel.CloseHandle(handle)
    else:
        import fcntl

        with path.open("rb") as stream:
            # SQLite's PENDING, RESERVED and SHARED byte ranges.
            try:
                fcntl.lockf(stream, fcntl.LOCK_SH | fcntl.LOCK_NB, 512, 0x40000000)
            except OSError:
                raise Blocked("locked_or_unreadable") from None
            yield


@contextmanager
def readonly_database(
    path: Path, *, max_row_bytes: int = (32 << 20) + 65536,
) -> Iterator[sqlite3.Connection]:
    """Hold the file guard until SQLite closes. Only trust a report after this block exits."""
    path = path.absolute()
    before = _offline_file(path)
    with _deny_writers(path):
        _offline_file(path)
        uri = path.as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
            db.row_factory = sqlite3.Row
            _configure(db, max_row_bytes)
            yield db
        after = _offline_file(path)
        if not os.path.samestat(before, after) or (
            before.st_size, before.st_mtime_ns
        ) != (after.st_size, after.st_mtime_ns):
            raise Blocked("database_changed")


def _configure(db: sqlite3.Connection, max_row_bytes: int) -> None:
    # No attached databases, views, schema callbacks, generated columns or extensions.
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA temp_store=MEMORY")
    db.execute("PRAGMA trusted_schema=OFF")
    db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, max_row_bytes)
    db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
    if sys.version_info >= (3, 12) and hasattr(db, "setconfig"):
        db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
        db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_VIEW, False)
        db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER, False)


def require_tables(
    db: sqlite3.Connection,
    columns: dict[str, str],
    *,
    optional: frozenset[str] = frozenset(),
    functions: frozenset[str] = frozenset({"length"}),
) -> dict[str, set[str]]:
    """Check fixed table layouts and then restrict reads to this allowlist."""
    tables = dict(db.execute("SELECT name,sql FROM sqlite_schema WHERE type IN ('table','view')"))
    fields: dict[str, set[str]] = {}
    for name, required in columns.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name):
            raise ValueError("Expected a literal table name")
        if name not in tables:
            if name in optional:
                continue
            raise Blocked("missing_table_" + name)
        if not (tables[name] or "").upper().startswith("CREATE TABLE "):
            raise Blocked("unsafe_table_" + name)
        # name always comes from the constant list above.
        rows = db.execute(f"PRAGMA main.table_xinfo({name})").fetchall()
        if any(row["hidden"] for row in rows):
            raise Blocked("unsafe_table_" + name)
        fields[name] = {row["name"] for row in rows}
        if not set(required.split()) <= fields[name]:
            raise Blocked("missing_columns_" + name)

    def authorize(
        action: int, table: str | None, column: str | None, schema: str | None, source: str | None,
    ) -> int:
        if source is None and (
            action == sqlite3.SQLITE_SELECT
            or (action == sqlite3.SQLITE_READ and schema == "main" and table in fields)
            or (action == sqlite3.SQLITE_FUNCTION and column in functions)
        ):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    db.set_authorizer(authorize)
    return fields
