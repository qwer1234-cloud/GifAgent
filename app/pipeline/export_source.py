"""Share verified source facts across independent Windows clip subprocesses."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from io import FileIO
from pathlib import Path
from typing import Any, Callable, Iterator


_HANDOFF = "GIFAGENT_INTERNAL_EXPORT_SOURCE"
_IDLE_SECONDS = 15.0


def probe_export_duration(path: str, *, timeout: float | None = None) -> float:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", path],
        capture_output=True, text=True, timeout=timeout,
    )
    return float(result.stdout.strip())


def _open_read_lease(path: str) -> FileIO:
    import _winapi
    import msvcrt

    # FILE_SHARE_READ excludes both writers (including writable mappings)
    # and deletion/replacement for the lifetime of this Windows file object.
    handle = _winapi.CreateFile(path, _winapi.GENERIC_READ, 1, 0,
                                _winapi.OPEN_EXISTING, 0, 0)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _winapi.CloseHandle(handle)
        raise
    return FileIO(fd, "rb")


def _supports_read_lease(path: str, source: FileIO) -> bool:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    # Remote/FUSE servers may have writers outside Windows share modes.
    # Use cross-process reuse only on local Windows filesystems we recognize.
    kernel = ctypes.windll.kernel32
    root = ctypes.c_wchar_p(Path(path).anchor)
    if kernel.GetDriveTypeW(root) not in (2, 3, 6):  # removable, fixed, RAM disk
        return False
    fs_name = ctypes.create_unicode_buffer(32)
    handle = wintypes.HANDLE(msvcrt.get_osfhandle(source.fileno()))
    ok = kernel.GetVolumeInformationByHandleW(handle, None, 0, None, None, None,
                                               fs_name, len(fs_name))
    return bool(ok and fs_name.value.upper() in {"NTFS", "REFS", "FAT", "FAT32", "EXFAT"})


def _hash_source(source: FileIO, seconds_left: Callable[[], float] | None) -> str:
    digest = hashlib.sha256()
    for chunk in iter(lambda: source.read(1024 * 1024), b""):
        digest.update(chunk)
        if seconds_left is not None:
            seconds_left()
    return digest.hexdigest()


def _check_source_path(source: FileIO, video_path: str, resolved_path: str) -> None:
    identity = os.fstat(source.fileno())
    if (not identity.st_ino or not os.path.samestat(identity, os.stat(video_path))
            or not os.path.samestat(identity, os.stat(resolved_path))):
        raise ValueError("quality source changed after verification")


def _measure_source(path: str, clips: list[dict[str, Any]],
                    seconds_left: Callable[[], float] | None = None) -> tuple[FileIO, str | None, float]:
    from app.pipeline.quality_bridge import _quality_source_sha256

    source = _open_read_lease(path)
    try:
        if not os.fstat(source.fileno()).st_ino or not _supports_read_lease(path, source):
            raise OSError("source does not support verified local read sharing")
        digest = None
        if any(_quality_source_sha256(c.get("quality_assessment")) for c in clips):
            digest = _hash_source(source, seconds_left)
        duration = probe_export_duration(path, timeout=seconds_left() if seconds_left else None)
        _check_source_path(source, path, path)
        return source, digest, duration
    except BaseException:
        source.close()
        raise


@dataclass
class _ClipGroup:
    lock: threading.Lock = field(default_factory=threading.Lock)
    source: FileIO | None = None
    pending: set[str] = field(default_factory=set)
    sha256: str | None = None
    duration: float = 0.0
    active: int = 0
    idle_timer: threading.Timer | None = None

    def prepare(self, path: str, manifest: Path, clip_id: str,
                seconds_left: Callable[[], float] | None) -> bool:
        """Measure once under the actual lease. The manifest only selects work."""
        with self.lock:
            if self.source is not None:
                return False
            inputs = json.loads(manifest.read_bytes())
            rank_path = inputs["rank_dedup_manifest"][0]["path"]
            clips = json.loads(Path(rank_path).read_bytes())["clips"]
            pending = {clip["clip_id"] for clip in clips}
            if clip_id not in pending:
                raise ValueError("clip missing from rank manifest")
            self.source, self.sha256, self.duration = _measure_source(path, clips, seconds_left)
            self.pending = pending
            return True


_groups: dict[tuple[str, str, str], _ClipGroup] = {}
_groups_lock = threading.Lock()


def _close_group(key: tuple[str, str, str], group: _ClipGroup) -> None:
    # Called with _groups_lock held and no active borrowers.
    _groups.pop(key)
    if group.source is not None:
        group.source.close()


def _expire_group(key: tuple[str, str, str], group: _ClipGroup) -> None:
    with _groups_lock:
        if (_groups.get(key) is group and not group.active
                and group.idle_timer is threading.current_thread()):
            _close_group(key, group)


@contextmanager
def export_child_options(
    video: Path, manifest: Path | None, clip_id: str | None,
    job_id: str, video_id: str, env: dict[str, str],
    *, seconds_left: Callable[[], float] | None = None,
) -> Iterator[dict[str, Any]]:
    """Keep a read lease until its clips finish, an attempt fails, or work goes idle."""
    env.pop(_HANDOFF, None)
    if os.name != "nt" or manifest is None or not clip_id:
        yield {}
        return
    import _winapi
    import msvcrt

    path = os.path.realpath(video)
    key = (job_id, video_id, os.path.normcase(path))
    with _groups_lock:
        group = _groups.setdefault(key, _ClipGroup())
        group.active += 1
        if group.idle_timer is not None:
            group.idle_timer.cancel()
            group.idle_timer = None
    succeeded = False
    try:
        try:
            measured = group.prepare(path, manifest, clip_id, seconds_left)
        except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
            # Standalone, old, unavailable or malformed inputs take the normal
            # stage path, including its upstream manifest validation/errors.
            yield {}
            return
        assert group.source is not None
        process = _winapi.GetCurrentProcess()
        handle = _winapi.DuplicateHandle(
            process, msvcrt.get_osfhandle(group.source.fileno()), process, 0,
            True, _winapi.DUPLICATE_SAME_ACCESS,
        )
        try:
            read_fd, write_fd = os.pipe()
            with os.fdopen(read_fd, "rb") as reader:
                # A fixed-size record fits in the anonymous pipe before launch.
                # Startup helpers such as WSL discovery are free to read stdin.
                with os.fdopen(write_fd, "wb") as writer:
                    writer.write(json.dumps([handle, group.sha256, group.duration, measured]).encode("ascii"))
                pipe_handle = msvcrt.get_osfhandle(reader.fileno())
                os.set_handle_inheritable(pipe_handle, True)
                startup = subprocess.STARTUPINFO()
                startup.lpAttributeList = {"handle_list": [handle, pipe_handle]}
                env[_HANDOFF] = str(pipe_handle)
                yield {"startupinfo": startup}
                succeeded = True
        finally:
            _winapi.CloseHandle(handle)
    finally:
        with _groups_lock:
            group.active -= 1
            if succeeded:
                group.pending.discard(clip_id)
            else:
                group.pending.clear()
            if not group.active:
                if not group.pending:
                    _close_group(key, group)
                else:
                    timer = threading.Timer(_IDLE_SECONDS, _expire_group, args=(key, group))
                    timer.daemon = True
                    group.idle_timer = timer
                    timer.start()


@dataclass(frozen=True)
class VerifiedExportSource:
    path: str
    sha256: str | None
    duration: float
    measured: bool
    origin: str = "worker_verified"


@contextmanager
def direct_export_source(video_path: str, clips: list[dict[str, Any]]) -> Iterator[
    Callable[[int], VerifiedExportSource | None]
]:
    """Hold one read lease for the Direct export loop and check the path for each clip."""
    if os.name == "nt" and clips:
        path = os.path.realpath(video_path)
        try:
            source, digest, duration = _measure_source(path, clips)
        except (OSError, ValueError, TypeError, AttributeError):
            pass  # Each clip can still use ordinary stage-local verification.
        else:
            with source:
                def for_clip(index: int) -> VerifiedExportSource:
                    _check_source_path(source, video_path, path)
                    return VerifiedExportSource(path, digest, duration, index == 0, "direct_verified")

                yield for_clip
                return
    yield lambda _: None


@contextmanager
def inherited_export_source(video_path: str) -> Iterator[VerifiedExportSource | None]:
    pipe_id = os.environ.pop(_HANDOFF, None)
    if not pipe_id or os.name != "nt":
        yield None
        return
    import _winapi
    import msvcrt

    # The child owns its duplicate, even if the worker exits during encode.
    try:
        pipe_handle = int(pipe_id)
        if (not os.get_handle_inheritable(pipe_handle)
                or _winapi.GetFileType(pipe_handle) != _winapi.FILE_TYPE_PIPE):
            raise ValueError("missing inherited metadata pipe")
        pipe_fd = msvcrt.open_osfhandle(pipe_handle, os.O_RDONLY | os.O_BINARY)
        with os.fdopen(pipe_fd, "rb") as reader:
            handle, digest, duration, measured = json.load(reader)
        if (not os.get_handle_inheritable(handle)
                or _winapi.GetFileType(handle) != _winapi.FILE_TYPE_DISK):
            raise ValueError("missing inherited source handle")
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except (TypeError, ValueError, OSError, OverflowError):
        yield None
        return
    with FileIO(fd, "rb") as source:
        path = os.path.realpath(video_path)
        _check_source_path(source, video_path, path)
        yield VerifiedExportSource(path, digest, duration, measured)
