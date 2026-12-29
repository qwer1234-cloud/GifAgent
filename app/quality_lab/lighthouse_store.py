from __future__ import annotations

import json
import os
import secrets
import sqlite3
import subprocess
import math
import shutil
import threading
from contextlib import ExitStack, contextmanager
from collections.abc import Iterator
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Iterable

from app.quality_lab.favorite_verdict import PROTOCOL as FAVORITE_RANK_PROTOCOL, ranking_verdict
from app.runtime_lock import RuntimeLock

SUPPORTED_VIDEO_EXTENSIONS = {
    ".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm", ".mpeg", ".mpg",
}
MODES = {"action", "rank"}
DEFAULT_QUERY = "A visually interesting moment with a clear, complete action."
CHOICES = {
    "action": {"left", "right", "tie", "neither", "single_keep", "single_skip"},
    "rank": {"left", "right", "tie", "neither", "single_keep", "single_skip"},
}
PREVIEW_PADDING_S = 0.0
CONTEXT_PADDING_S = 8.0
MAX_CONCURRENT_RUNS = 1


class LighthouseError(Exception):
    """Base error for isolated Lighthouse experiment storage."""


class SessionNotFound(LighthouseError):
    pass


class InvalidSession(LighthouseError):
    pass


class VoteConflict(LighthouseError):
    pass


def _cache_root() -> Path:
    override = os.environ.get("GIFAGENT_LIGHTHOUSE_CACHE")
    if override:
        return Path(override).expanduser().resolve()
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return (Path(local) / "GifAgent" / "lighthouse" / "cache").resolve()
    return (Path.home() / ".gifagent" / "lighthouse" / "cache").resolve()


def validate_video_path(value: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise InvalidSession("video_path must be a non-empty path")
    try:
        path = Path(value).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise InvalidSession("video_path does not exist") from exc
    if not path.is_file() or path.suffix.lower() not in SUPPORTED_VIDEO_EXTENSIONS:
        raise InvalidSession("video_path must be a supported video file")
    if not os.access(path, os.R_OK):
        raise InvalidSession("video_path is not readable")
    return path


def _safe_child(root: Path, candidate: Path) -> Path:
    resolved_root = root.resolve()
    resolved = candidate.resolve()
    if resolved_root not in resolved.parents:
        raise InvalidSession("invalid work path")
    return resolved


def _fingerprint(path: Path) -> tuple[int, int]:
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns


class LighthouseStore:
    """Private per-instance SQLite and artifact store."""

    def __init__(
        self,
        root: Path | None = None,
        engine: Callable[..., Any] | None = None,
    ) -> None:
        self.root = (root or _cache_root()).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "lighthouse.sqlite3"
        self._engine = engine
        self._preview_locks = [threading.Lock() for _ in range(16)]
        self._executor = ThreadPoolExecutor(
            max_workers=MAX_CONCURRENT_RUNS, thread_name_prefix="lighthouse"
        )
        self._initialize()
        self._fail_orphaned_sessions()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _initialize(self) -> None:
        with self._connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    source_path TEXT NOT NULL,
                    source_size INTEGER NOT NULL,
                    source_mtime_ns INTEGER NOT NULL,
                    video_name TEXT NOT NULL,
                    query TEXT NOT NULL,
                    budget INTEGER NOT NULL,
                    protocol TEXT NOT NULL DEFAULT 'replacement_v1',
                    extra_budget INTEGER NOT NULL DEFAULT 0,
                    sampling_json TEXT,
                    status TEXT NOT NULL CHECK(status IN ('running','ready','failed')),
                    error TEXT,
                    windows_json TEXT,
                    pairs_json TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS votes (
                    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    mode TEXT NOT NULL CHECK(mode IN ('action','rank')),
                    pair_id TEXT NOT NULL,
                    choice TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY(session_id, mode, pair_id)
                );
                """
            )
            # Serialize inspection and ALTER TABLE across concurrent server startup.
            db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(sessions)")}
            for name, declaration in (
                ("protocol", "TEXT NOT NULL DEFAULT 'replacement_v1'"),
                ("extra_budget", "INTEGER NOT NULL DEFAULT 0"),
                ("sampling_json", "TEXT"),
            ):
                if name not in columns:
                    db.execute(f"ALTER TABLE sessions ADD COLUMN {name} {declaration}")


    def _fail_orphaned_sessions(self) -> None:
        with self._connect() as db:
            running = db.execute("SELECT id FROM sessions WHERE status='running'").fetchall()
            for row in running:
                try:
                    with RuntimeLock(_safe_child(self.root, self.root / row["id"]), exclusive=True):
                        db.execute(
                            "UPDATE sessions SET status='failed',error=? WHERE id=? AND status='running'",
                            ("实验服务在生成期间退出，请重新开始实验。", row["id"]),
                        )
                except RuntimeError:
                    continue  # Another local server still owns this experiment.

    def _load_engine(self) -> Callable[..., Any]:
        if self._engine is None:
            from app.quality_lab.lighthouse_engine import generate_windows
            self._engine = generate_windows
        return self._engine

    def create_session(self, video_path: str, query: str | None, budget: int, extra_budget: int = 6,
                       protocol: str = "additive_v2", baseline_session: str | None = None) -> dict[str, str]:
        path = validate_video_path(video_path)
        if query is not None and (not isinstance(query, str) or len(query) > 2000):
            raise InvalidSession("query must be text of at most 2000 characters")
        effective_query = (query or "").strip() or DEFAULT_QUERY
        if protocol not in {"additive_v2", "moviepy_loop_v2"}:
            raise InvalidSession("unknown experiment protocol")
        if protocol == "moviepy_loop_v2":
            effective_query = "哪个片段循环衔接更自然，同时保留了完整动作？"
        if baseline_session is not None:
            if protocol != "moviepy_loop_v2":
                raise InvalidSession("frozen baseline requires MoviePy")
            with self._connect() as db:
                previous = db.execute("SELECT * FROM sessions WHERE id=?", (baseline_session,)).fetchone()
            if (previous is None or previous["protocol"] != "moviepy_loop_v1"
                    or previous["source_path"] != str(path) or previous["status"] != "ready"
                    or previous["budget"] != budget):
                raise InvalidSession("baseline must be a ready MoviePy preflight on this source and budget")
            self._verify_source(previous)
        if isinstance(budget, bool) or not isinstance(budget, int) or not 2 <= budget <= 128:
            raise InvalidSession("budget must be an integer from 2 to 128")
        if isinstance(extra_budget, bool) or not isinstance(extra_budget, int) or not 1 <= extra_budget <= 128:
            raise InvalidSession("extra_budget must be an integer from 1 to 128")
        try:
            self._load_engine()
        except (ImportError, AttributeError) as exc:
            raise InvalidSession("Lighthouse engine is unavailable") from exc

        size, mtime_ns = _fingerprint(path)
        session_id = uuid.uuid4().hex
        session_dir = self.root / session_id
        session_dir.mkdir(mode=0o700)
        with ExitStack() as owner:
            owner.enter_context(RuntimeLock(session_dir, exclusive=True))
            with self._connect() as db:
                db.execute(
                    "INSERT INTO sessions(id,source_path,source_size,source_mtime_ns,"
                    "video_name,query,budget,protocol,extra_budget,sampling_json,status) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?, 'running')",
                    (session_id, str(path), size, mtime_ns, path.name, effective_query, budget,
                     protocol, 0 if protocol == "moviepy_loop_v2" else extra_budget,
                     json.dumps({"baseline_session": baseline_session}) if baseline_session else None),
                )
            lease = owner.pop_all()
            try:
                self._executor.submit(self._run, session_id, lease)
            except Exception:
                lease.close()
                raise
        return {"id": session_id, "status": "running"}

    def _run(self, session_id: str, lease: ExitStack) -> None:
        work_dir: Path | None = None
        try:
            with self._connect() as db:
                row = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            if row is None:
                return
            source = Path(row["source_path"])
            self._verify_source(row)
            session_dir = _safe_child(self.root, self.root / session_id)
            work_dir = _safe_child(session_dir, session_dir / ("work-" + uuid.uuid4().hex))
            work_dir.mkdir(mode=0o700)
            moviepy = row["protocol"] == "moviepy_loop_v2"
            if moviepy:
                from app.quality_lab.moviepy_loop import generate_guarded_loops
                baseline = json.loads(row["sampling_json"] or "{}").get("baseline_session")
                frozen = None
                if baseline:
                    with self._connect() as db:
                        previous = db.execute("SELECT * FROM sessions WHERE id=?", (baseline,)).fetchone()
                    self._verify_source(previous)
                    frozen = (json.loads(previous["windows_json"])["A"],
                              json.loads(previous["sampling_json"])["baseline_times"])
                generated = generate_guarded_loops(source, row["budget"], work_dir, frozen)
                generated[2]["baseline_session"] = baseline
            else:
                generated = self._load_engine()(
                    source, row["query"], row["budget"], work_dir,
                    extra_budget=row["extra_budget"],
                )
            if not isinstance(generated, (tuple, list)) or len(generated) != 3:
                raise ValueError("engine must return arm A, arm B, and sampling metadata")
            arms, metadata = generated[:2], generated[2]
            if not isinstance(metadata, dict):
                raise ValueError("engine sampling metadata must be an object")
            normalized = {
                "A": self._normalize_windows(arms[0]),
                "B": self._normalize_windows(arms[1]),
            }
            pairs: dict[str, list[dict[str, Any]]]
            if moviepy:
                count = len(arms[0])
                if not count == len(arms[1]) == len(normalized["A"]) == len(normalized["B"]):
                    raise ValueError("invalid aligned MoviePy windows")
                pairs = {"action": [{"A_index": i, "B_index": i} for i in range(count)
                                    if normalized["A"][i] != normalized["B"][i]]}
                metadata["unchanged"] = count - len(pairs["action"])
            else:
                pairs = {
                    "action": self._pair_action(normalized["A"], normalized["B"]),
                    "rank": self._pair_rank(normalized["A"], normalized["B"]),
                }
            self._verify_source(row)
            for mode_pairs in pairs.values():
                for pair in mode_pairs:
                    pair.update(id=secrets.token_urlsafe(18), flip=bool(secrets.randbits(1)))
            with self._connect() as db:
                db.execute(
                    "UPDATE sessions SET status='ready',windows_json=?,pairs_json=?,sampling_json=?,error=NULL "
                    "WHERE id=? AND status='running'",
                    (json.dumps(normalized), json.dumps(pairs), json.dumps(metadata), session_id),
                )
        except Exception as exc:
            with self._connect() as db:
                db.execute(
                    "UPDATE sessions SET status='failed',error=? WHERE id=? AND status='running'",
                    (str(exc)[:1000], session_id),
                )
        finally:
            if work_dir is not None:
                shutil.rmtree(work_dir, ignore_errors=True)
            lease.close()

    @staticmethod
    def _normalize_windows(items: Iterable[dict[str, Any]]) -> list[dict[str, float]]:
        out: list[dict[str, float]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                start = float(item["start_s"])
                end = float(item["end_s"])
                score = float(item["score"])
            except (KeyError, TypeError, ValueError):
                continue
            if not all(map(math.isfinite, (start, end, score))) or start < 0 or end <= start:
                continue
            out.append({"start_s": start, "end_s": end, "score": score})
        return out

    @staticmethod
    def _temporal_iou(a: dict[str, float], b: dict[str, float]) -> float:
        overlap = max(0.0, min(a["end_s"], b["end_s"]) - max(a["start_s"], b["start_s"]))
        union = max(a["end_s"], b["end_s"]) - min(a["start_s"], b["start_s"])
        return overlap / union if union > 0 else 0.0

    @classmethod
    def _pair_action(cls, arm_a: list[dict[str, Any]], arm_b: list[dict[str, Any]]) -> list[dict[str, Any]]:
        candidates = [
            (-cls._temporal_iou(a, b), abs(a["start_s"] - b["start_s"]), ai, bi)
            for ai, a in enumerate(arm_a)
            for bi, b in enumerate(arm_b)
            if cls._temporal_iou(a, b) >= 0.3
        ]
        candidates.sort()
        used_a: set[int] = set()
        used_b: set[int] = set()
        pairs: list[dict[str, Any]] = []
        for _, _, ai, bi in candidates:
            if ai not in used_a and bi not in used_b:
                used_a.add(ai)
                used_b.add(bi)
                pairs.append({"A_index": ai, "B_index": bi})
        pairs.extend({"A_index": i, "B_index": None} for i in range(len(arm_a)) if i not in used_a)
        pairs.extend({"A_index": None, "B_index": i} for i in range(len(arm_b)) if i not in used_b)
        pairs.sort(key=lambda pair: min(
            arm_a[pair["A_index"]]["start_s"] if pair["A_index"] is not None else float("inf"),
            arm_b[pair["B_index"]]["start_s"] if pair["B_index"] is not None else float("inf"),
        ))
        return pairs

    @staticmethod
    def _pair_rank(arm_a: list[dict[str, Any]], arm_b: list[dict[str, Any]]) -> list[dict[str, Any]]:
        order_a = sorted(range(len(arm_a)), key=lambda i: (-arm_a[i]["score"], arm_a[i]["start_s"]))
        order_b = sorted(range(len(arm_b)), key=lambda i: (-arm_b[i]["score"], arm_b[i]["start_s"]))
        return [
            {"A_index": order_a[i] if i < len(order_a) else None,
             "B_index": order_b[i] if i < len(order_b) else None}
            for i in range(max(len(order_a), len(order_b)))
        ]

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT id,video_name,status,protocol,budget,extra_budget FROM sessions ORDER BY created_at DESC,id DESC"
            ).fetchall()
            results = [dict(row) for row in rows]
            for row in results:
                if row["protocol"] == "local_motion_v1":
                    progress = db.execute("""SELECT json_extract(sampling_json,'$.video_index') AS video_index,
                        json_array_length(pairs_json,'$.action') AS total,
                        (SELECT COUNT(*) FROM votes WHERE session_id=s.id AND mode='action') AS done
                        FROM sessions s WHERE id=?""", (row["id"],)).fetchone()
                    row.update(dict(progress))
        return results

    def _vote_rows(self, session_id: str, mode: str) -> list[sqlite3.Row]:
        with self._connect() as db:
            return db.execute(
                "SELECT pair_id,choice FROM votes WHERE session_id=? AND mode=?",
                (session_id, mode),
            ).fetchall()

    def get_session(self, session_id: str, mode: str) -> dict[str, Any]:
        if mode not in MODES:
            raise InvalidSession("mode must be action or rank")
        with self._connect() as db:
            row = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            raise SessionNotFound(session_id)
        if row["protocol"] in {"moviepy_loop_v1", "moviepy_loop_v2", "local_motion_v1"}:
            mode = "action"
        if row["protocol"] == FAVORITE_RANK_PROTOCOL:
            mode = "rank"
        result: dict[str, Any] = {
            "id": row["id"], "status": row["status"], "video_name": row["video_name"],
            "error": row["error"], "query": row["query"], "budget": row["budget"], "mode": mode, "progress": {"done": 0, "total": 0},
            "protocol": row["protocol"], "extra_budget": row["extra_budget"],
            "sampling": {"base_count": 0, "extra_a_count": 0, "extra_b_count": 0},
            "pair": None,
        }
        if row["sampling_json"]:
            metadata = json.loads(row["sampling_json"])
            result["sampling"] = {
                "base_count": len(metadata.get("baseline_times", [])),
                "extra_a_count": len(metadata.get("extra_a_times", [])),
                "extra_b_count": len(metadata.get("extra_b_times", [])),
            }
            if row["protocol"] in {"moviepy_loop_v1", "moviepy_loop_v2"}:
                result["sampling"]["unchanged"] = metadata.get("unchanged", 0)
            if row["protocol"] == FAVORITE_RANK_PROTOCOL:
                result["sampling"].update({k: metadata[k] for k in ("unchanged", "depth", "candidates", "bank_size")})
            if row["protocol"] == "local_motion_v1":
                result["sampling"].update(unchanged=metadata["unchanged"], slots=len(metadata["slots"]),
                                          common_count=len(metadata["common_times"]), window_s=metadata["window_s"])
        if row["status"] != "ready":
            return result
        self._verify_source(row)
        pairs = json.loads(row["pairs_json"] or "{}").get(mode, [])
        votes = self._vote_rows(session_id, mode)
        total = len(pairs)
        voted = {vote["pair_id"] for vote in votes}
        result["progress"] = {"done": len(voted), "total": total}
        if len(voted) == total:
            result["summary"] = self._summary(mode, pairs, votes)
            if row["protocol"] == FAVORITE_RANK_PROTOCOL:
                result["summary"].update(ranking_verdict(pairs, votes, result["sampling"]["depth"]))
            return result

        # Pair IDs and flip bits are created once and persisted alongside the
        # pair data so retries and process restarts retain the same assignments.
        for pair_index, item in enumerate(pairs):
            if item["id"] not in voted:
                pair = pairs[pair_index]
                arm_a_index, arm_b_index = pair["A_index"], pair["B_index"]
                result["pair"] = {
                    "id": item["id"], "rank": item.get("rank", pair_index + 1) if mode == "rank" else None,
                    "left": self._arm_payload(
                        session_id, mode, item["id"], "left",
                        arm_b_index if item["flip"] else arm_a_index,
                    ),
                    "right": self._arm_payload(
                        session_id, mode, item["id"], "right",
                        arm_a_index if item["flip"] else arm_b_index,
                    ),
                }
                break
        return result

    @staticmethod
    def _arm_payload(
        session_id: str, mode: str, pair_id: str, side: str, window_index: int | None
    ) -> dict[str, str] | None:
        if window_index is None:
            return None
        base = f"/api/lighthouse-ab/sessions/{session_id}/video"
        suffix = f"?mode={mode}&pair_id={pair_id}&side={side}"
        return {"url": base + "/preview" + suffix, "context_url": base + "/context" + suffix}

    def vote(self, session_id: str, mode: str, pair_id: str, choice: str) -> dict[str, Any]:
        if mode not in MODES:
            raise InvalidSession("mode must be action or rank")
        if not isinstance(pair_id, str) or not pair_id or len(pair_id) > 100:
            raise InvalidSession("invalid pair_id")
        if choice not in CHOICES[mode]:
            raise InvalidSession("invalid vote choice")

        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            if row is None:
                raise SessionNotFound(session_id)
            if row["status"] != "ready":
                raise InvalidSession("session is not ready")
            self._verify_source(row)
            pairs = json.loads(row["pairs_json"] or "{}").get(mode, [])
            state_by_id = {item["id"]: item for item in pairs}
            if pair_id not in state_by_id:
                raise InvalidSession("unknown pair_id")
            pair = state_by_id[pair_id]
            singleton = (pair["A_index"] is None) != (pair["B_index"] is None)
            if singleton:
                if choice not in {"single_keep", "single_skip"}:
                    raise InvalidSession("singleton pair requires single_keep or single_skip")
            elif choice in {"single_keep", "single_skip"}:
                raise InvalidSession("single choice requires a singleton pair")

            existing = db.execute(
                "SELECT choice FROM votes WHERE session_id=? AND mode=? AND pair_id=?",
                (session_id, mode, pair_id),
            ).fetchone()
            if existing is not None:
                if existing["choice"] != choice:
                    raise VoteConflict("pair already has a different immutable vote")
            else:
                # Only the current unvoted pair can be submitted. A retry of an
                # identical vote was handled above.
                votes = db.execute(
                    "SELECT pair_id FROM votes WHERE session_id=? AND mode=?",
                    (session_id, mode),
                ).fetchall()
                voted_ids = {item["pair_id"] for item in votes}
                current = next((item["id"] for item in pairs if item["id"] not in voted_ids), None)
                if current != pair_id:
                    raise VoteConflict("vote is not for the current pair")
                db.execute(
                    "INSERT INTO votes(session_id,mode,pair_id,choice) VALUES(?,?,?,?)",
                    (session_id, mode, pair_id, choice),
                )
        return self.get_session(session_id, mode)

    @staticmethod
    def _summary(mode: str, pairs: list[dict[str, Any]], votes: Iterable[sqlite3.Row]) -> dict[str, Any]:
        arms = {arm: {"wins": 0, "single_keep": 0, "single_skip": 0} for arm in ("A", "B")}
        equal = {"tie": 0, "neither": 0}
        choices = {vote["pair_id"]: vote["choice"] for vote in votes}
        for pair in pairs:
            choice = choices[pair["id"]]
            if choice in equal:
                equal[choice] += 1
            elif choice in ("single_keep", "single_skip"):
                arm = "A" if pair["A_index"] is not None else "B"
                arms[arm][choice] += 1
            else:
                arm = "A" if (choice == "left") != pair["flip"] else "B"
                arms[arm]["wins"] += 1
        return {"mode": mode, "arms": arms, **equal, "total_pairs": len(pairs)}

    def _verify_source(self, row: sqlite3.Row) -> None:
        source = Path(row["source_path"])
        try:
            size, mtime_ns = _fingerprint(source)
        except OSError as exc:
            raise InvalidSession("source video is unavailable") from exc
        if size != row["source_size"] or mtime_ns != row["source_mtime_ns"]:
            raise InvalidSession("source video changed after session creation")

    def resolve_video(
        self, session_id: str, mode: str, pair_id: str, side: str, context: bool = False
    ) -> Path:
        if mode not in MODES or side not in {"left", "right"}:
            raise InvalidSession("invalid video request")
        with self._connect() as db:
            row = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            raise SessionNotFound(session_id)
        if row["status"] != "ready":
            raise InvalidSession("session is not ready")
        self._verify_source(row)
        pairs_by_mode = json.loads(row["pairs_json"] or "{}")
        pairs = pairs_by_mode.get(mode, [])
        item = next((entry for entry in pairs if entry["id"] == pair_id), None)
        if item is None:
            raise InvalidSession("unknown pair_id")
        pair = item
        a_index, b_index = pair["A_index"], pair["B_index"]
        if side == "left":
            index = b_index if item["flip"] else a_index
            arm = "B" if item["flip"] else "A"
        else:
            index = a_index if item["flip"] else b_index
            arm = "A" if item["flip"] else "B"
        if index is None:
            raise InvalidSession("side has no sample")
        windows = json.loads(row["windows_json"] or "{}")
        bounds = windows[arm][index]
        padding = CONTEXT_PADDING_S if context else PREVIEW_PADDING_S
        start = max(0.0, bounds["start_s"] - padding)
        end = bounds["end_s"] + padding
        kind = "context" if context else "preview"
        session_dir = _safe_child(self.root, self.root / session_id)
        out_dir = _safe_child(session_dir, session_dir / kind)
        out_dir.mkdir(mode=0o700, exist_ok=True)
        output = _safe_child(out_dir, out_dir / f"{pair_id}-{side}.mp4")
        with self._preview_locks[hash(output) % len(self._preview_locks)]:
            return self._write_preview(output, row, start, end)

    def _write_preview(self, output: Path, row: sqlite3.Row, start: float, end: float) -> Path:
        if output.exists() and output.stat().st_size:
            return output
        temp = output.with_name(f".{output.stem}-{uuid.uuid4().hex}.mp4")
        ffmpeg = os.environ.get("GIFAGENT_FFMPEG", "ffmpeg")
        command = [
            ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-ss", f"{start:.3f}", "-i", str(row["source_path"]),
            "-t", f"{max(0.1, end - start):.3f}", "-an",
            "-vf", "scale='max(2,trunc(min(960,iw)/2)*2)':-2",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(temp),
        ]
        try:
            subprocess.run(command, check=True, timeout=180, capture_output=True)
            if not temp.is_file() or temp.stat().st_size == 0:
                raise RuntimeError("ffmpeg produced no preview")
            self._verify_source(row)
            os.replace(temp, output)
        except Exception as exc:
            temp.unlink(missing_ok=True)
            if isinstance(exc, InvalidSession):
                raise
            raise InvalidSession("could not create preview") from exc
        return output
