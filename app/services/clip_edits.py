"""Source-video edit decisions. Machine bounds and review feedback stay independent."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import re
import sqlite3
import subprocess
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.services.source_identity import source_file_stat, source_sha256


VIDEO_EXTENSIONS = {
    ".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm", ".mpeg", ".mpg",
    ".mts", ".m2ts", ".ts", ".wmv", ".flv", ".vob", ".ogv", ".3gp",
}
_CSV_LINK = re.compile(r"(?:^| )\[ga:([0-9a-f]{32}):(\d+)\]$")


class ClipEditError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def ensure_schema(db: sqlite3.Connection) -> None:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS clip_edit_sources (
            source_id TEXT PRIMARY KEY, video_path TEXT NOT NULL,
            duration_sec REAL, content_sha256 TEXT, verified_identity TEXT
        );
        CREATE TABLE IF NOT EXISTS clip_edit_source_paths (
            path_key TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES clip_edit_sources
        );
        CREATE TABLE IF NOT EXISTS clip_edit_segments (
            edit_id TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES clip_edit_sources,
            candidate_id TEXT UNIQUE, origin TEXT NOT NULL CHECK(origin IN ('candidate','manual','csv')),
            machine_start_sec REAL, machine_end_sec REAL,
            start_sec REAL NOT NULL CHECK(start_sec >= 0), end_sec REAL NOT NULL CHECK(end_sec > start_sec),
            label TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_clip_edit_segments_source ON clip_edit_segments(source_id,start_sec);
    """)


def _path_key(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(os.path.expanduser(path))))


def _candidate(db: sqlite3.Connection, candidate_id: str) -> dict[str, Any]:
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='candidate_gifs'").fetchone():
        row = db.execute("""SELECT candidate_id,source_run_id,source_video_path,source_video_sha256,
            start_sec,end_sec,artifact_path FROM candidate_gifs WHERE candidate_id=?""", (candidate_id,)).fetchone()
        if row:
            return dict(row)
    raise ClipEditError(404, "找不到这个审核候选")


def _candidate_key(candidate: dict[str, Any]) -> str:
    path = candidate["source_video_path"]
    return _path_key(path) if path else "legacy:" + (candidate["source_video_sha256"] or candidate["candidate_id"])


def _expected_sha(candidate: dict[str, Any]) -> str | None:
    sha = str(candidate["source_video_sha256"] or "").lower()
    if candidate["source_run_id"] == "filesystem-folder-import" or not re.fullmatch("[a-f0-9]{64}", sha):
        return None
    raw = candidate["source_video_path"] or ""
    # Adaptive imports and materialization both used path hashes when no file hash existed.
    spellings = {raw, os.path.normpath(raw), os.path.normpath(os.path.abspath(raw))}
    return None if any(hashlib.sha256(p.encode("utf-8")).hexdigest() == sha for p in spellings) else sha


def _identity(stat: os.stat_result) -> str:
    return f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}"


def _digest(path: Path, stat: os.stat_result, old: sqlite3.Row | None) -> str:
    if old and old["verified_identity"] == _identity(stat) and old["content_sha256"]:
        return str(old["content_sha256"])
    try:
        return source_sha256(path)
    except ValueError as exc:
        raise ClipEditError(409, "无法核对原片内容，文件可能已更改") from exc


def _by_key(db: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = db.execute("""SELECT s.* FROM clip_edit_source_paths a JOIN clip_edit_sources s
        ON s.source_id=a.source_id WHERE a.path_key=?""", (key,)).fetchone()
    return row


def _source(db: sqlite3.Connection, source_id: str) -> sqlite3.Row:
    row: sqlite3.Row | None = db.execute("SELECT * FROM clip_edit_sources WHERE source_id=?", (source_id,)).fetchone()
    if row is None:
        row = _by_key(db, "id:" + source_id)
    if row is None:
        raise ClipEditError(404, "找不到这部原片的编辑记录")
    return row


@lru_cache(maxsize=128)
def _probe(path: str, identity: str) -> float:
    """Key by file version so repeated seeks and saves need no subprocess."""
    try:
        probe = subprocess.run([
            os.environ.get("GIFAGENT_FFPROBE", "ffprobe"), "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=index:format=duration", "-of", "json", path,
        ], check=True, capture_output=True, timeout=30)
        data = json.loads(probe.stdout)
        duration = float(data["format"]["duration"])
        if not data["streams"] or not math.isfinite(duration) or duration <= 0:
            raise ValueError
        return duration
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError) as exc:
        raise ClipEditError(422, "无法读取原片的视频轨道或时长，请检查文件和 FFprobe") from exc


def _file_info(value: str) -> tuple[Path, float, os.stat_result]:
    if not value:
        raise ClipEditError(404, "旧候选没有记录原片路径，请关联本地原片")
    try:
        path = Path(value).expanduser().resolve(strict=True)
        if not path.is_file() or path.suffix.lower() not in VIDEO_EXTENSIONS:
            raise ClipEditError(422, "需要支持的视频文件，请关联本地原片")
        stat = source_file_stat(path)
    except (OSError, ValueError, RuntimeError) as exc:
        raise ClipEditError(404, "原片离线，可在恢复文件后重新关联") from exc
    return path, _probe(str(path), _identity(stat)), stat


def _source_file(row: sqlite3.Row) -> tuple[Path, float, os.stat_result]:
    info = _file_info(row["video_path"])
    if row["content_sha256"] and _digest(info[0], info[2], row) != row["content_sha256"]:
        raise ClipEditError(409, "文件内容与原片记录不符，请重新关联同一部原片")
    return info


def source_file(db: sqlite3.Connection, source_id: str) -> tuple[Path, float]:
    path, duration, _ = _source_file(_source(db, source_id))
    return path, duration


def snapshot(db: sqlite3.Connection, source_id: str, candidate: dict[str, Any] | None = None) -> dict[str, Any]:
    row = _source(db, source_id)
    source = {"source_id": row["source_id"], "video_path": row["video_path"], "duration_sec": row["duration_sec"],
              "online": False, "issue": ""}
    try:
        _, duration, _ = _source_file(row)
        source.update(online=True, duration_sec=duration)
    except ClipEditError as exc:
        source["issue"] = str(exc)
    segments = [dict(r) for r in db.execute(
        "SELECT * FROM clip_edit_segments WHERE source_id=? ORDER BY start_sec,end_sec,edit_id", (row["source_id"],))]
    return {"source": source, "candidate": candidate, "segments": segments}


def _attach_alias(db: sqlite3.Connection, key: str, source_id: str) -> None:
    db.execute("INSERT OR IGNORE INTO clip_edit_source_paths(path_key,source_id) VALUES(?,?)", (key, source_id))


def open_source(db: sqlite3.Connection, *, candidate_id: str | None = None,
                video_path: str | None = None, video_sha256: str | None = None) -> dict[str, Any]:
    if bool(candidate_id) == bool(video_path):
        raise ClipEditError(422, "请选择一个候选或提供一条原片路径")
    if video_sha256 is not None and not video_path:
        raise ClipEditError(422, "检索结果需要提供原片路径")
    candidate = _candidate(db, candidate_id) if candidate_id else None
    raw = str(candidate["source_video_path"] or "") if candidate else str(video_path).strip()
    key = _candidate_key(candidate) if candidate else _path_key(raw)
    old = _by_key(db, key)
    expected = _expected_sha(candidate) if candidate else video_sha256
    if old and expected and old["content_sha256"] and old["content_sha256"] != expected:
        raise ClipEditError(409, "同一路径已有另一部原片的编辑记录，请核对来源")
    expected = expected or (old["content_sha256"] if old else None)
    # Only a candidate follows a relink. A path selected explicitly must identify that file.
    paths = [old["video_path"]] if candidate and old else []
    if raw:
        paths.append(raw)
    if candidate:
        # Some historical rows used a relative filename beside the published clip.
        if raw and not Path(raw).is_absolute() and candidate["artifact_path"]:
            paths.append(str(Path(candidate["artifact_path"]).parent / raw))
        media = db.execute("SELECT file_path FROM media WHERE media_type='video' AND sha256=?",
                           (candidate["source_video_sha256"],)).fetchone()
        if media:
            paths.append(media["file_path"])
    info = None
    actual = None
    error = ClipEditError(404, "旧候选没有记录原片路径，请关联本地原片")
    for path in dict.fromkeys(paths):
        try:
            found = _file_info(path)
            digest = _digest(found[0], found[2], old)
            if expected and digest != expected:
                raise ClipEditError(409, "文件内容与原片记录不符，请重新关联同一部原片")
            info, actual = found, digest
            break
        except ClipEditError as exc:
            error = exc
    if not candidate and info is None:
        raise error
    canonical = str(info[0]) if info else raw
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = _by_key(db, key) or (_by_key(db, _path_key(canonical)) if canonical else None)
        if row and expected and row["content_sha256"] and row["content_sha256"] != expected:
            raise ClipEditError(409, "这条路径已关联其他原片，请核对来源")
        source_id = row["source_id"] if row else uuid.uuid4().hex
        if row is None:
            db.execute("INSERT INTO clip_edit_sources(source_id,video_path,content_sha256) VALUES(?,?,?)",
                       (source_id, canonical, expected))
        elif expected and not row["content_sha256"]:
            db.execute("UPDATE clip_edit_sources SET content_sha256=? WHERE source_id=?", (expected, source_id))
        if info:
            if row and row["content_sha256"] and row["content_sha256"] != actual:
                raise ClipEditError(409, "这条路径已关联其他原片，请核对来源")
            db.execute("UPDATE clip_edit_sources SET video_path=?,duration_sec=?,content_sha256=?,verified_identity=? WHERE source_id=?",
                       (canonical, info[1], actual, _identity(info[2]), source_id))
            _attach_alias(db, _path_key(canonical), source_id)
        _attach_alias(db, key, source_id)
    return snapshot(db, source_id, candidate)


def relink(db: sqlite3.Connection, source_id: str, video_path: str) -> dict[str, Any]:
    path, duration, stat = _file_info(video_path)
    key = _path_key(str(path))
    old = _source(db, source_id)
    actual = _digest(path, stat, _by_key(db, key))
    if not old["content_sha256"]:
        try:
            old_info = _file_info(old["video_path"])
        except ClipEditError:
            old_info = None
        if old_info and _digest(old_info[0], old_info[2], old) != actual:
            raise ClipEditError(409, "请选择与旧原片内容相同的文件")
    with db:
        db.execute("BEGIN IMMEDIATE")
        old = _source(db, source_id)
        source_id = old["source_id"]
        other = _by_key(db, key)
        if any(r and r["content_sha256"] and r["content_sha256"] != actual for r in (old, other)):
            raise ClipEditError(409, "请选择与原片记录内容相同的文件")
        ids = (source_id, other["source_id"] if other else source_id)
        last_end = db.execute("SELECT MAX(end_sec) FROM clip_edit_segments WHERE source_id IN (?,?)", ids).fetchone()[0]
        if last_end is not None and last_end > duration + 1e-6:
            raise ClipEditError(409, "新文件比已保存的区间短，请核对是否是同一部原片")
        if other and other["source_id"] != source_id:
            # The user may already have opened the recovered file on its own.
            other_id = other["source_id"]
            db.execute("UPDATE clip_edit_segments SET source_id=? WHERE source_id=?", (source_id, other_id))
            db.execute("UPDATE clip_edit_source_paths SET source_id=? WHERE source_id=?", (source_id, other_id))
            db.execute("DELETE FROM clip_edit_sources WHERE source_id=?", (other_id,))
            _attach_alias(db, "id:" + other_id, source_id)
        db.execute("UPDATE clip_edit_sources SET video_path=?,duration_sec=?,content_sha256=?,verified_identity=? WHERE source_id=?",
                   (str(path), duration, actual, _identity(stat), source_id))
        _attach_alias(db, key, source_id)
    return snapshot(db, source_id)


def validate_window(start: float, end: float, duration: float | None) -> tuple[float, float]:
    if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end):
        raise ClipEditError(422, "时间须为有限秒数，且 0 ≤ 入点 < 出点")
    if duration is not None and (end > duration + 1e-6 or start >= duration):
        raise ClipEditError(422, f"出点超过原片时长 {duration:g} 秒")
    return start, min(end, duration) if duration is not None else end


def _save(db: sqlite3.Connection, source: sqlite3.Row, start: float, end: float, label: str,
          edit_id: str | None, revision: int | None, candidate_id: str | None, origin: str) -> tuple[dict[str, Any], bool]:
    source_id = source["source_id"]
    start, end = validate_window(start, end, source["duration_sec"])
    if len(label) > 500:
        raise ClipEditError(422, "区间名称最多 500 字符")
    machine_start = machine_end = None
    if candidate_id:
        candidate = _candidate(db, candidate_id)
        owner = _by_key(db, _candidate_key(candidate))
        expected = _expected_sha(candidate)
        if (not owner or owner["source_id"] != source_id
                or (expected and expected != source["content_sha256"])):
            raise ClipEditError(409, "候选与当前原片不匹配")
        machine_start, machine_end = candidate["start_sec"], candidate["end_sec"]
        candidate_edit_id = uuid.uuid5(uuid.NAMESPACE_URL, "gifagent:candidate:" + candidate_id).hex
        if edit_id is not None and edit_id != candidate_edit_id:
            raise ClipEditError(409, "区间 ID 与候选不匹配，请重新载入后再保存")
        edit_id = candidate_edit_id
        origin = "candidate"
    if edit_id is None:
        # A repeated create without a client ID is the same logical segment.
        identity = json.dumps([source_id, start, end, label], ensure_ascii=False)
        edit_id = uuid.uuid5(uuid.NAMESPACE_URL, "gifagent:segment:" + identity).hex
    if not re.fullmatch("[0-9a-f]{32}", edit_id):
        raise ClipEditError(422, "无效的区间 ID")
    existing = db.execute("SELECT * FROM clip_edit_segments WHERE edit_id=?", (edit_id,)).fetchone()
    if existing:
        if existing["source_id"] != source_id:
            raise ClipEditError(409, "区间来自其他原片")
        if candidate_id and existing["candidate_id"] != candidate_id:
            raise ClipEditError(409, "区间已关联其他记录，请重新载入后再保存")
        if (start, end, label) == (existing["start_sec"], existing["end_sec"], existing["label"]):
            return dict(existing), False
        if revision != existing["revision"]:
            raise ClipEditError(409, "区间已在其他窗口更改，请重新载入后再保存")
        db.execute("""UPDATE clip_edit_segments SET start_sec=?,end_sec=?,label=?,revision=revision+1,
                   updated_at=CURRENT_TIMESTAMP WHERE edit_id=?""", (start, end, label, edit_id))
    else:
        if revision is not None:
            raise ClipEditError(409, "指定的区间不存在于本机记录")
        db.execute("""INSERT INTO clip_edit_segments(edit_id,source_id,candidate_id,origin,machine_start_sec,
            machine_end_sec,start_sec,end_sec,label) VALUES(?,?,?,?,?,?,?,?,?)""",
                   (edit_id, source_id, candidate_id, origin, machine_start, machine_end, start, end, label))
    saved = db.execute("SELECT * FROM clip_edit_segments WHERE edit_id=?", (edit_id,)).fetchone()
    return dict(saved), True


def save_segment(db: sqlite3.Connection, source_id: str, start_sec: float, end_sec: float, label: str = "",
                 *, edit_id: str | None = None, revision: int | None = None,
                 candidate_id: str | None = None) -> dict[str, Any]:
    with db:
        db.execute("BEGIN IMMEDIATE")
        segment, _ = _save(db, _source(db, source_id), start_sec, end_sec, label, edit_id, revision, candidate_id, "manual")
    return segment


def export_csv(db: sqlite3.Connection, source_id: str) -> str:
    source = _source(db, source_id)
    data = io.StringIO(newline="")
    writer = csv.writer(data)
    for row in db.execute("SELECT * FROM clip_edit_segments WHERE source_id=? ORDER BY start_sec,end_sec,edit_id",
                          (source["source_id"],)):
        # LosslessCut carries three fields. Keep the record identity in the editable label.
        token = f"[ga:{row['edit_id']}:{row['revision']}]"
        label = row["label"] + " " + token if row["label"] else token
        writer.writerow([row["start_sec"], row["end_sec"], label])
    return data.getvalue()


def import_csv(db: sqlite3.Connection, source_id: str, csv_text: str) -> dict[str, int]:
    counts = {"imported": 0, "unchanged": 0, "skipped_markers": 0}
    reader = csv.reader(io.StringIO(csv_text.lstrip("\ufeff"), newline=""), strict=True)
    with db:
        db.execute("BEGIN IMMEDIATE")
        source = _source(db, source_id)
        try:
            for cells in reader:
                if not cells or (len(cells) == 1 and not cells[0].strip()):
                    continue
                if len(cells) not in (2, 3):
                    raise ClipEditError(422, "需要两列秒数及可选的第三列区间名称")
                start = float(cells[0].strip() or 0)
                if not cells[1].strip():
                    if not math.isfinite(start) or start < 0:
                        raise ClipEditError(422, "标记时间无效")
                    counts["skipped_markers"] += 1
                    continue
                end = float(cells[1])
                label = cells[2] if len(cells) == 3 else ""
                link = _CSV_LINK.search(label)
                edit_id, revision = None, None
                if link:
                    edit_id, revision = link.group(1), int(link.group(2))
                    label = label[:link.start()]
                _, changed = _save(db, source, start, end, label, edit_id, revision, None, "csv")
                counts["imported" if changed else "unchanged"] += 1
        except (csv.Error, ValueError, ClipEditError) as exc:
            status = exc.status if isinstance(exc, ClipEditError) else 422
            raise ClipEditError(status, f"CSV 第 {reader.line_num} 行：{exc}") from exc
    return counts
