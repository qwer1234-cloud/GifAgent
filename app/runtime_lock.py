"""Process-lifetime shared runtime locks and exclusive packaging maintenance.

Locks are kernel-owned: a crashed process cannot leave a stale lock. The file
must never be unlinked while other processes may hold it.
"""
from __future__ import annotations

import atexit
import os
import threading
import sqlite3
import importlib
import weakref
from pathlib import Path
from typing import Any, BinaryIO


class RuntimeLock:
    def __init__(self, root: Path, exclusive: bool = False) -> None:
        self.path = Path(root).absolute() / ".gifagent-runtime.lock"
        self.exclusive = exclusive
        self.stream: BinaryIO | None = None

    def __enter__(self) -> RuntimeLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink() or getattr(self.path, "is_junction", lambda: False)():
            raise RuntimeError("Unsafe maintenance lock path")
        self.stream = self.path.open("a+b")
        try:
            if os.name == "nt":
                import ctypes
                import msvcrt
                from ctypes import wintypes

                class OVERLAPPED(ctypes.Structure):
                    _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                                ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                                ("hEvent", wintypes.HANDLE)]

                self.overlapped = OVERLAPPED()
                self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                self.kernel.LockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                                                  wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
                self.kernel.UnlockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                    wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
                self.handle = msvcrt.get_osfhandle(self.stream.fileno())
                if not self.kernel.LockFileEx(self.handle, 1 | (2 if self.exclusive else 0),
                                              0, 1, 0, ctypes.byref(self.overlapped)):
                    raise OSError(ctypes.get_last_error(), "LockFileEx")
            else:
                fcntl = importlib.import_module("fcntl")
                fcntl.flock(self.stream, (fcntl.LOCK_EX if self.exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except OSError as exc:
            self.stream.close()
            self.stream = None
            raise RuntimeError("Packaging maintenance or a running runtime holds the lock") from exc
        return self

    def __exit__(self, *args: Any) -> None:
        if self.stream:
            if os.name == "nt":
                import ctypes
                self.kernel.UnlockFileEx(self.handle, 0, 1, 0, ctypes.byref(self.overlapped))
            else:
                fcntl = importlib.import_module("fcntl")
                fcntl.flock(self.stream, fcntl.LOCK_UN)
            self.stream.close()
            self.stream = None


_held: dict[str, RuntimeLock] = {}
_mutex = threading.Lock()


def hold_runtime(root: Path) -> None:
    """Hold a shared lock until process exit, once per canonical root."""
    root = Path(root).resolve()
    key = os.path.normcase(str(root))
    with _mutex:
        if key not in _held:
            lock = RuntimeLock(root)
            lock.__enter__()
            _held[key] = lock
            atexit.register(lock.__exit__)


def hold_database(path: str | Path) -> None:
    if str(path) == ":memory:":
        return
    hold_runtime(Path(path).absolute().parent)


class LockedConnection(sqlite3.Connection):
    runtime_lock: RuntimeLock | None = None
    _release_lock: weakref.finalize[..., LockedConnection] | None = None

    def close(self) -> None:
        # A wrong-thread close leaves SQLite and its transaction live.
        # Keep the lock on failure. For abandoned connections, inherit the
        # native SQLite finalizer: GC can run outside the owning thread.
        super().close()
        if self._release_lock is not None:
            self._release_lock()
            self._release_lock = None
            self.runtime_lock = None


def connect_database(path: str | Path, **kwargs: Any) -> LockedConnection:
    """Hold the DB directory's shared maintenance lock for connection lifetime."""
    lock = None if str(path) == ":memory:" else RuntimeLock(Path(path).absolute().parent)
    if lock:
        lock.__enter__()
    try:
        conn = sqlite3.connect(path, factory=LockedConnection, **kwargs)
        conn.runtime_lock = lock
        if lock is not None:
            # Keep the file handle alive through cyclic GC without retaining
            # the connection or invoking a thread-bound SQLite method.
            conn._release_lock = weakref.finalize(conn, lock.__exit__)
        return conn
    except BaseException:
        if lock:
            lock.__exit__()
        raise
