"""All fixtures are inert bytes. No production index, database, or FAISS imports."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import inspect_search_index as check


def _write(path, obj):
    data = json.dumps(obj, ensure_ascii=False).encode()
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def copy(tmp_path):
    root = tmp_path / "副本_sensitive"
    root.mkdir()
    binary = b"inert synthetic data, deliberately not deserializable"
    (root / "media_index.faiss").write_bytes(binary)
    checksum = _write(root / "id_map.json", {"0": "sensitive-A", "1": "sensitive-B", "2": "sensitive-B"})
    _write(root / "manifest.json", {
        "schema_version": 1, "index_name": "media_index", "embedding_model": "sensitive-model",
        "dim": 8, "metric": "cosine", "vector_count": 3,
        "index_sha256": hashlib.sha256(binary).hexdigest(), "id_map_sha256": checksum,
    })
    return root


def _files(root):
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.iterdir()}


def _manifest(root):
    return json.loads((root / "manifest.json").read_bytes())


def test_cli_read_only_redacted_and_file_scope_only(copy):
    before = _files(copy)
    result = subprocess.run(
        [sys.executable, "-B", "-m", "scripts.inspect_search_index", "--closed-copy", str(copy)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20,
    )
    assert (result.returncode, result.stderr) == (0, "")
    data = json.loads(result.stdout)
    assert data["status"] == "file_hashes_match" and "ok" not in data
    assert "sensitive" not in result.stdout and "inert" not in result.stdout
    assert data["files"]["index"]["sha256"] == _manifest(copy)["index_sha256"]
    assert data["mapping"] == dict(rows=3, contiguous=True, valid_owners=True,
                                   unique_owners=2, multi_row_owners=1)
    assert {"row_alignment", "faiss_binary", "sqlite_refs", "configured_model"} <= set(data["not_checked"])
    assert data["schema_version"] == 1 and data["declared_rows"] == 3 and data["declared_dim"] == 8
    assert _files(copy) == before


@pytest.mark.parametrize("args", [[], ["--closed-copy"], ["--closed-copy", ""], ["sensitive"],
                                  ["--unknown", "sensitive"], ["--closed-copy", "sensitive", "extra"]])
def test_explicit_copy_required(args, monkeypatch, capsys):
    monkeypatch.setattr(check, "inspect_copy", lambda _: pytest.fail("implicit input"))
    assert check.main(args) == 3
    output = capsys.readouterr()
    assert json.loads(output.out)["status"] == "blocked"
    assert not output.err and "sensitive" not in output.out


def test_missing_directory_has_no_side_effects(tmp_path, capsys):
    missing = tmp_path / "sensitive"
    assert check.main(["--closed-copy", str(missing)]) == 3
    assert "sensitive" not in capsys.readouterr().out
    assert not missing.exists()
    assert check.inspect_copy(tmp_path)["status"] == "unverified"


@pytest.mark.parametrize("present", [True, False])
def test_unbound_swapped_old_map_cannot_be_verified(copy, present):
    manifest = _manifest(copy)
    if present:
        del manifest["id_map_sha256"], manifest["index_sha256"]
        _write(copy / "manifest.json", manifest)
    else:
        (copy / "manifest.json").unlink()
    _write(copy / "id_map.json", {"0": "sensitive-B", "1": "sensitive-A", "2": "sensitive-B"})
    result = check.inspect_copy(copy)
    assert result["mapping"]["contiguous"]
    assert result["status"] == "unverified"
    assert result["issues"] == (["no_checksums"] if present else ["no_manifest"])


@pytest.mark.parametrize("name,issue", [
    ("media_index.faiss", "index_checksum_mismatch"),
    ("id_map.json", "map_checksum_mismatch"),
])
def test_changed_bytes_disagree_even_if_row_count_unchanged(copy, name, issue, capsys):
    path = copy / name
    path.write_bytes(path.read_bytes() + b" ")
    assert check.main(["--closed-copy", str(copy)]) == 1
    assert issue in json.loads(capsys.readouterr().out)["issues"]


@pytest.mark.parametrize("field,value,issue", [
    ("schema_version", True, "invalid_version"),
    ("schema_version", "1", "invalid_version"),
    ("vector_count", 4, "row_count_mismatch"),
    ("vector_count", 3.0, "invalid_manifest_fields"),
    ("dim", False, "invalid_manifest_fields"),
    ("metric", "sensitive", "invalid_manifest_fields"),
    ("embedding_model", "", "invalid_manifest_fields"),
    ("index_name", "sensitive", "invalid_manifest_fields"),
    ("index_sha256", None, "missing_index_checksum"),
    ("id_map_sha256", "sensitive", "map_checksum_mismatch"),
])
def test_invalid_manifest(copy, field, value, issue):
    manifest = _manifest(copy)
    if value is None:
        del manifest[field]
    else:
        manifest[field] = value
    _write(copy / "manifest.json", manifest)
    result = check.inspect_copy(copy)
    assert result["status"] == "inconsistent" and issue in result["issues"]
    assert "sensitive" not in json.dumps(result)


@pytest.mark.parametrize("data", [
    b'{"0":"a","00":"b","2":"c"}', b'{"0":"a","1":"b","3":"c"}',
    b'{"0":"a","1":"a","2":null}', b'{"0":"a","1":"a","2":" "}',
    b'{"0":"a","0":"a","1":"b","2":"c"}', b'[]', b'\xff', b'{"0":NaN}',
    br'{"0":"\ud800","1":"b","2":"c"}',
])
def test_reject_bad_mapping_even_when_checksum_matches(copy, data):
    (copy / "id_map.json").write_bytes(data)
    manifest = _manifest(copy)
    manifest["id_map_sha256"] = hashlib.sha256(data).hexdigest()
    _write(copy / "manifest.json", manifest)
    result = check.inspect_copy(copy)
    assert result["status"] == "inconsistent"
    assert {"invalid_mapping", "invalid_map_json"}.intersection(result["issues"])


def test_unknown_version_and_unexpected_files_are_not_a_clean_match(copy):
    (copy / ".media-index.lock").touch()
    assert check.inspect_copy(copy)["status"] == "file_hashes_match"
    (copy / "sensitive.txt").touch()
    assert check.inspect_copy(copy)["status"] == "unverified"
    _write(copy / "manifest.json", {"schema_version": 7})
    result = check.inspect_copy(copy)
    assert result["schema_version"] == 7 and "unknown_version" in result["issues"]
    assert result["status"] == "unverified"


def test_unknown_manifest_path_field_is_not_followed_or_echoed(copy, monkeypatch):
    manifest = _manifest(copy)
    manifest["external_metadata"] = "../sensitive"
    _write(copy / "manifest.json", manifest)
    original = os.open
    reads = []

    def capture(path, flags):
        reads.append(Path(path))
        return original(path, flags)

    monkeypatch.setattr(os, "open", capture)
    result = check.inspect_copy(copy)
    assert result["status"] == "unverified"
    assert set(reads) == {copy / name for name in check.FILES.values()}
    assert "sensitive" not in json.dumps(result)


def test_duplicate_manifest_keys_do_not_hide_an_older_value(copy):
    path = copy / "manifest.json"
    path.write_bytes(b'{"schema_version":99,' + path.read_bytes()[1:])
    result = check.inspect_copy(copy)
    assert result["status"] == "inconsistent" and "invalid_manifest_json" in result["issues"]


@pytest.mark.parametrize("role", ["index", "map"])
def test_missing_public_file(copy, role):
    (copy / check.FILES[role]).unlink()
    result = check.inspect_copy(copy)
    assert result["status"] == "inconsistent" and f"missing_{role}" in result["issues"]


def test_empty_index_even_with_matching_digest(copy):
    (copy / "media_index.faiss").write_bytes(b"")
    manifest = _manifest(copy)
    manifest["index_sha256"] = hashlib.sha256(b"").hexdigest()
    _write(copy / "manifest.json", manifest)
    result = check.inspect_copy(copy)
    assert result["status"] == "inconsistent" and "empty_index" in result["issues"]


@pytest.mark.parametrize("name,field", [
    (".media-index.pending.json", "journal"),
    (".media_index.faiss.vec_sensitive.pending", "staged"),
    (".media-index.pending.vec_sensitive.tmp", "journal_temps"),
    (".media-index.lock-journal", "lock_sidecars"),
])
def test_journal_and_staged_files_are_never_opened_or_recovered(copy, name, field, monkeypatch):
    external = copy.parent / "sensitive"
    _write(copy / name, {"database": [str(external)], "vector_id": "../sensitive"})
    before = _files(copy)
    original = os.open

    def only_public(path, flags, *args, **kwargs):
        assert Path(path).parent == copy and Path(path).name in check.FILES.values()
        assert not flags & (os.O_RDWR | os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", only_public)
    result = check.inspect_copy(copy)
    assert result["status"] == "blocked" and result["publication"][field]
    assert "sensitive" not in json.dumps(result)
    assert _files(copy) == before and not external.exists()


def test_reject_hard_link_before_opening(copy, monkeypatch):
    os.link(copy / "id_map.json", copy.parent / "sensitive.json")
    monkeypatch.setattr(check, "_read", lambda *args: pytest.fail("read linked file"))
    assert "special_or_shared_file" in check.inspect_copy(copy)["issues"]


@pytest.mark.parametrize("kind", ["directory", "hardlink", "regular"])
def test_lock_path_must_be_a_single_regular_file_but_is_never_opened(copy, kind, monkeypatch):
    lock = copy / ".media-index.lock"
    if kind == "directory":
        lock.mkdir()
    elif kind == "hardlink":
        outside = copy.parent / "sensitive"
        outside.touch()
        os.link(outside, lock)
    else:
        lock.write_bytes(b"sensitive lock content")
    original = os.open

    def only_public(path, flags):
        assert Path(path).name in check.FILES.values()
        return original(path, flags)

    monkeypatch.setattr(os, "open", only_public)
    report = check.inspect_copy(copy)
    if kind == "regular":
        assert report["status"] == "file_hashes_match"
        assert report["publication"]["lock_file"] is True
    else:
        assert report["status"] == "blocked"
        assert "special_or_shared_file" in report["issues"]
    assert "sensitive" not in json.dumps(report)


def test_reject_linked_ancestor_before_entering(tmp_path, monkeypatch):
    target, alias = tmp_path / "target", tmp_path / "alias"
    (target / "copy").mkdir(parents=True)
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(alias))
    else:
        alias.symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(Path, "iterdir", lambda *_: pytest.fail("entered linked directory"))
    assert "link_or_reparse_point" in check.inspect_copy(alias / "copy")["issues"]


def test_detect_change_during_scan(copy, monkeypatch):
    original = check._read

    def changed(*args):
        value = original(*args)
        if args[1] == "manifest":
            (copy / ".media-index.pending.json").touch()
        return value

    monkeypatch.setattr(check, "_read", changed)
    assert "copy_changed" in check.inspect_copy(copy)["issues"]


@pytest.mark.parametrize("role", ["index", "map", "manifest"])
def test_equal_length_rewrite_after_read_with_original_mtime_is_blocked(copy, monkeypatch, role):
    original = check._read
    path = copy / check.FILES[role]
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())

    def rewrite(root, current, stamp):
        value = original(root, current, stamp)
        if current == role:
            data = path.read_bytes()
            path.write_bytes(bytes([data[0] ^ 1]) + data[1:])
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            # Some filesystems report only creation time. Exercise the same
            # change-time signal as NTFS fstat even on those platforms.
            fstat = os.fstat

            def observed(fd):
                info = fstat(fd)
                if os.path.samestat(info, before) and info.st_ctime_ns == before.st_ctime_ns:
                    class Changed:
                        st_ctime_ns = before.st_ctime_ns + 1

                        def __getattr__(self, name):
                            return getattr(info, name)

                    return Changed()
                return info

            monkeypatch.setattr(os, "fstat", observed)
        return value

    monkeypatch.setattr(check, "_read", rewrite)
    report = check.inspect_copy(copy)
    assert report["status"] == "blocked" and "copy_changed" in report["issues"]


def test_size_limit(copy, monkeypatch):
    monkeypatch.setitem(check.LIMITS, "map", 4)
    assert "metadata_too_large" in check.inspect_copy(copy)["issues"]
