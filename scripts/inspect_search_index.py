"""Read a closed, local copy of the media index without loading GifAgent or FAISS."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
from typing import Any


FILES = {"index": "media_index.faiss", "map": "id_map.json", "manifest": "manifest.json"}
LIMITS = {"manifest": 64 * 1024, "map": 32 * 1024 * 1024}
JOURNAL = ".media-index.pending.json"
LOCK = ".media-index.lock"
EXIT = {"file_hashes_match": 0, "inconsistent": 1, "unverified": 2, "blocked": 3}
USAGE = "python -B -m scripts.inspect_search_index --closed-copy DIR"
Stamp = tuple[int, int, int, int, int]
READ_FLAGS = (os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
              | getattr(os, "O_NONBLOCK", 0))


class Blocked(Exception):
    """Only fixed, non-sensitive issue codes may be emitted."""


def _stamp(info: os.stat_result) -> Stamp:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _check_entry(info: os.stat_result, *, directory: bool) -> None:
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise Blocked("link_or_reparse_point")
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise Blocked("not_directory")
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise Blocked("special_or_shared_file")


def _snapshot(root: Path) -> tuple[Stamp, set[str], dict[str, Stamp], Stamp | None]:
    # Check ancestors from the filesystem root down. Never resolve a link first.
    for parent in reversed(root.parents):
        _check_entry(parent.lstat(), directory=True)
    info = root.lstat()
    _check_entry(info, directory=True)
    names = {child.name for child in root.iterdir()}
    lock_stamp = None
    if LOCK in names:
        # The writer opens this as SQLite. Inspect only the directory entry.
        lock = (root / LOCK).lstat()
        _check_entry(lock, directory=False)
        lock_stamp = _stamp(lock)
    stamps: dict[str, Stamp] = {}
    for role, name in FILES.items():
        if name in names:
            entry = (root / name).lstat()
            _check_entry(entry, directory=False)
            stamps[role] = _stamp(entry)
    # Windows path metadata may report creation time as ctime. Like the writer,
    # compare handle change times across the whole scan, without rehashing.
    for role, entry_stamp in stamps.items():
        with os.fdopen(os.open(root / FILES[role], READ_FLAGS), "rb") as stream:
            opened = os.fstat(stream.fileno())
            _check_entry(opened, directory=False)
            actual = _stamp(opened)
            if actual[:4] != entry_stamp[:4]:
                raise Blocked("copy_changed")
            stamps[role] = actual
    return _stamp(info), names, stamps, lock_stamp


def _read(root: Path, role: str, stamp: Stamp) -> tuple[str, bytes]:
    limit = LIMITS.get(role)
    if limit is not None and stamp[2] > limit:
        raise Blocked("metadata_too_large")
    with os.fdopen(os.open(root / FILES[role], READ_FLAGS), "rb") as stream:
        before = os.fstat(stream.fileno())
        _check_entry(before, directory=False)
        if _stamp(before) != stamp:
            raise Blocked("copy_changed")
        if limit is None:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            data = b""
        else:
            data = stream.read(limit + 1)
            if len(data) != stamp[2]:
                raise Blocked("copy_changed")
            digest = hashlib.sha256(data).hexdigest()
        after = os.fstat(stream.fileno())
        if _stamp(after) != stamp:
            raise Blocked("copy_changed")
    return digest, data


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate_key")
    return obj


def _reject_constant(_: str) -> None:
    raise ValueError("invalid_constant")


def _metadata(data: bytes) -> dict[str, Any]:
    obj = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique, parse_constant=_reject_constant)
    if not isinstance(obj, dict):
        raise ValueError("expected_object")
    return obj


def _number(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= sys.maxsize else None


def _valid_text(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def _inspect(root: Path, report: dict[str, Any]) -> str:
    if root.anchor.startswith(("//", "\\\\")) or ".." in root.parts:
        raise Blocked("unsupported_directory")
    root = Path(os.path.abspath(root))
    if root.anchor.startswith(("//", "\\\\")):
        raise Blocked("unsupported_directory")
    snapshot = _snapshot(root)
    _, names, stamps, _ = snapshot
    extras = names.difference(FILES.values(), {LOCK, JOURNAL})
    staged = sum(name.lower().endswith(".pending") for name in extras)
    temporary = sum(name.lower().startswith(".media-index.pending.") for name in extras)
    lock_sidecars = sum(name.lower().startswith(LOCK + "-") for name in extras)
    report["publication"] = {
        "journal": JOURNAL in names, "staged": staged, "journal_temps": temporary,
        "lock_file": LOCK in names, "lock_sidecars": lock_sidecars,
    }
    issues: list[str] = report["issues"]
    if JOURNAL in names or staged or temporary or lock_sidecars:
        issues.append("publication_remnants")
    if len(extras) > staged + temporary + lock_sidecars:
        issues.append("unexpected_entries")
    files: dict[str, Any] = {}
    report["files"] = files
    metadata: dict[str, dict[str, Any]] = {}
    for role, stamp in stamps.items():
        digest, data = _read(root, role, stamp)
        files[role] = {"bytes": stamp[2], "sha256": digest}
        if role != "index":
            try:
                metadata[role] = _metadata(data)
            except (ValueError, RecursionError):
                issues.append(f"invalid_{role}_json")
    if _snapshot(root) != snapshot:
        raise Blocked("copy_changed")
    if not files:
        issues.append("no_index_files")
    else:
        if "index" not in files:
            issues.append("missing_index")
        elif not files["index"]["bytes"]:
            issues.append("empty_index")
        if "map" not in files:
            issues.append("missing_map")
    if "map" in metadata:
        rows = metadata["map"]
        valid = all(_valid_text(v) for v in rows.values())
        contiguous = all(str(i) in rows for i in range(len(rows)))
        report["mapping"] = {"rows": len(rows), "contiguous": contiguous, "valid_owners": valid}
        if not contiguous or not valid:
            issues.append("invalid_mapping")
        else:
            counts = Counter(rows.values())
            report["mapping"].update(unique_owners=len(counts), multi_row_owners=sum(n > 1 for n in counts.values()))
    if "manifest" not in files:
        issues.append("no_manifest")
    elif "manifest" in metadata:
        manifest = metadata["manifest"]
        version = _number(manifest.get("schema_version"))
        report["schema_version"] = version
        if version is None:
            issues.append("invalid_version")
        elif version != 1:
            issues.append("unknown_version")
        else:
            dim, count = _number(manifest.get("dim")), _number(manifest.get("vector_count"))
            report.update(declared_dim=dim, declared_rows=count)
            model = manifest.get("embedding_model")
            if (manifest.get("index_name") != "media_index" or manifest.get("metric") != "cosine"
                    or not _valid_text(model) or not dim or count is None):
                issues.append("invalid_manifest_fields")
            if "map" in metadata and count != len(metadata["map"]):
                issues.append("row_count_mismatch")
            keys = {"index": "index_sha256", "map": "id_map_sha256"}
            if set(manifest) - {"schema_version", "index_name", "metric", "embedding_model",
                                "dim", "vector_count", "created_at", *keys.values()}:
                issues.append("unknown_manifest_fields")
            if not any(key in manifest for key in keys.values()):
                issues.append("no_checksums")
            else:
                for role, key in keys.items():
                    if key not in manifest:
                        issues.append(f"missing_{role}_checksum")
                    elif role in files and manifest[key] != files[role]["sha256"]:
                        issues.append(f"{role}_checksum_mismatch")
    if "publication_remnants" in issues:
        return "blocked"
    if set(issues) - {"no_index_files", "no_manifest", "no_checksums", "unknown_version",
                      "unexpected_entries", "unknown_manifest_fields"}:
        return "inconsistent"
    return "unverified" if issues else "file_hashes_match"


def inspect_copy(root: Path) -> dict[str, Any]:
    report: dict[str, Any] = {
        "issues": [],
        "not_checked": ["faiss_binary", "sqlite_refs", "configured_model", "row_alignment", "vector_types"],
    }
    try:
        report["status"] = _inspect(root, report)
    except (Blocked, OSError, ValueError) as exc:
        report["status"] = "blocked"
        report["issues"].append(str(exc) if isinstance(exc, Blocked) else "unreadable_copy")
    return report


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args in (["--help"], ["-h"]):
        print(USAGE)
        return 0
    if len(args) != 2 or args[0] != "--closed-copy" or not args[1].strip() or args[1].startswith("-"):
        print(json.dumps({"status": "blocked", "issues": ["expected_closed_copy_directory"]}))
        return EXIT["blocked"]
    result = inspect_copy(Path(args[1]))
    print(json.dumps(result, sort_keys=True))
    return EXIT[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
