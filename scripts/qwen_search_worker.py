"""Index and query a whole film in the existing local Qwen3-VL-Embedding-2B environment."""
from contextlib import closing, contextmanager
import hashlib
from importlib import metadata
from io import BytesIO
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import NamedTemporaryFile, SpooledTemporaryFile

import numpy as np
from PIL import Image

from qwen_rank_worker import cache_version


WINDOW_SEC = 6
STRIDE_SEC = 3
BLOCK_WINDOWS = 16
INFERENCE_BATCH = 4
_LARGE_ASSET_DIGESTS = {}


def _probe_duration(video):
    result = subprocess.run([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=duration:format=duration",
        "-of", "json", str(video),
    ], capture_output=True, timeout=45)
    if result.returncode:
        raise ValueError("FFprobe cannot read the video: " + result.stderr.decode(errors="replace")[-250:])
    info = json.loads(result.stdout)
    if not info.get("streams"):
        raise ValueError("source contains no video stream")
    for data in (info["streams"][0], info.get("format", {})):
        try:
            duration = float(data["duration"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(duration) and duration > 0:
            return duration
    raise ValueError("video has no positive duration")


def sample_windows(video, bounds):
    """Decode one contiguous span; overlapping windows share its sampled RGB frames."""
    import qwen_rank_embed as inference

    start, end = bounds[0][0], bounds[-1][1]
    rate = max(2.0, inference.N_FRAMES / (end - start))
    frame_count = max(1, math.ceil((end - start) * rate - 1e-8))
    process = subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-ss", str(start), "-i", str(video), "-map", "0:v:0", "-an",
        "-vf", f"setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration=0.5,fps={rate:.8f},"
               "scale=224:224:force_original_aspect_ratio=decrease,pad=224:224:(ow-iw)/2:(oh-ih)/2",
        "-frames:v", str(frame_count), "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1",
    ], capture_output=True, timeout=300)
    if process.returncode or len(process.stdout) != frame_count * 224 * 224 * 3:
        reason = process.stderr.decode(errors="replace")[-300:]
        raise RuntimeError(f"FFmpeg could not decode the whole interval {start:g}–{end:g}s: {reason}")
    rgb = np.frombuffer(process.stdout, np.uint8).reshape(frame_count, 224, 224, 3)
    clips = []
    for left, right in bounds:
        times = (np.arange(inference.N_FRAMES) + 0.5) * ((right - left) / inference.N_FRAMES) + (left - start)
        indices = np.minimum((times * rate).astype(int), frame_count - 1)
        clips.append([Image.fromarray(rgb[i]) for i in indices])
    return clips


def _cache_digest(identity, payload):
    # Bind the whole .npy (including row order) to the caller's expected identity.
    # The trailing digest travels with its array in one atomic file replacement.
    digest = hashlib.sha256(b"gifagent-favorite-search-v1\0")
    digest.update(json.dumps(identity, separators=(",", ":"), allow_nan=False).encode())
    digest.update(b"\0")
    digest.update(payload)
    return digest.digest()


def _valid_vectors(array, shape):
    return (array.shape == shape and array.dtype == np.float32 and np.isfinite(array).all()
            and np.allclose(np.linalg.norm(array, axis=-1), 1, rtol=0, atol=0.01))


def _load_verified(path, identity, shape):
    # Read the same bytes we verify. Bound allocation even for a damaged cache.
    limit = math.prod(shape) * 4 + 4096
    try:
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
    except FileNotFoundError:
        return None
    payload, checksum = data[:-32], data[-32:]
    if len(data) <= limit and checksum == _cache_digest(identity, payload):
        try:
            array = np.lib.format.read_array(BytesIO(payload), allow_pickle=False)
            if _valid_vectors(array, shape):
                return array
        except (ValueError, EOFError, TypeError):
            pass
    print("Recomputing unverified favorite search cache entry", file=sys.stderr)
    return None


def _store_verified(path, identity, array, shape):
    if not _valid_vectors(array, shape):
        raise ValueError("invalid favorite search embedding")
    buffer = BytesIO()
    np.save(buffer, array, allow_pickle=False)
    payload = buffer.getvalue()
    temp = None
    try:
        with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as stream:
            temp = Path(stream.name)
            stream.write(payload)
            stream.write(_cache_digest(identity, payload))
            stream.flush()
            os.fsync(stream.fileno())
        # Close the handle first, as required for replacement on Windows.
        temp.replace(path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _progress(directory, stage, done=0, total=0):
    dest = directory / "progress.json"
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(stage=stage, done=done, total=total)), encoding="utf8")
    try:
        tmp.replace(dest)
    except PermissionError:
        # Windows can briefly hold the previous update open. A later update will replace it.
        pass


@contextmanager
def _inference_slot(root, progress_dir):
    # A SQLite write transaction serializes cold indexing/model loads between processes.
    # The OS releases the slot even if the worker is killed during inference.
    with closing(sqlite3.connect(root / "worker.sqlite3", timeout=4)) as claim:
        while True:
            try:
                claim.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                # The supported WSL environment also runs Python 3.10, before sqlite_errorcode.
                if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                    raise
                _progress(progress_dir, "prepare")
        yield


def _encoding_asset_digest(path):
    """Hash encoder code/config. Avoid rereading large tokenizers per video block."""
    with path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        stamp = stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
        large = (stat.st_size > 1 << 20 and path.suffix not in {".py", ".jinja"}
                 and not path.name.endswith("config.json"))
        cached = _LARGE_ASSET_DIGESTS.get(path) if large else None
        if cached is not None and cached[0] == stamp:
            return cached[1]
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
        value = digest.digest()
        if large:
            _LARGE_ASSET_DIGESTS[path] = stamp, value
        return value


def _model_version(model):
    weights = sorted((*model.glob("*.safetensors"), *model.glob("pytorch_model*.bin")))
    if not (model / "scripts/qwen3_vl_embedding.py").is_file() or not weights:
        raise ValueError(f"Qwen3-VL-Embedding-2B weights or embedding script missing from {model}")
    revision = hashlib.sha256(Path(__file__).read_bytes())
    # Copied/replaced checkpoints can retain the exact same size and modification time.
    for weight in weights:
        with weight.open("rb") as stream:
            stat = os.fstat(stream.fileno())
        revision.update(str((weight.name, stat.st_dev, stat.st_ino, stat.st_ctime_ns)).encode())
    # A file replacement or an in-place edit can preserve size and mtime.
    # The image processor, tokenizer and model's own Python code affect vectors.
    for path in sorted(model.rglob("*")):
        if (path.suffix in {".json", ".py", ".jinja", ".txt", ".model", ".tiktoken"}
                and not {".cache", "__pycache__"}.intersection(path.relative_to(model).parts)
                and path.is_file()):
            revision.update(path.relative_to(model).as_posix().encode())
            revision.update(_encoding_asset_digest(path))
    for package in ("torch", "transformers", "qwen-vl-utils", "pillow"):
        try:
            revision.update(metadata.version(package).encode())
        except metadata.PackageNotFoundError:
            pass
    return cache_version(model, revision.hexdigest(), Path(__file__).with_name("qwen_rank_embed.py"))


def _stream_identity(stream, request):
    stat = os.fstat(stream.fileno())
    if stat.st_size != request["video_size"] or stat.st_mtime_ns != request["video_mtime_ns"]:
        raise ValueError("source video changed after its SHA-256 was computed")
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _video_identity(video, request):
    with video.open("rb") as stream:
        return _stream_identity(stream, request)


def _verify_video_digest(video, request, identity):
    # Windows and WSL do not share file IDs. Bind the worker's actual input
    # to the requested cache key once before writing any missing blocks.
    with video.open("rb") as stream:
        if _stream_identity(stream, request) != identity:
            raise ValueError("source video changed before indexing")
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    if digest.hexdigest() != request["video_sha256"] or _video_identity(video, request) != identity:
        raise ValueError("source video changed after its SHA-256 was computed")


def _best_matches(bounds, scores, limit):
    selected = []
    for index in np.argsort(-scores, kind="stable"):
        start, end = bounds[index]
        if any(start < other["end_sec"] and other["start_sec"] < end for other in selected):
            continue
        selected.append(dict(start_sec=start, end_sec=end, score=float(np.clip(scores[index], -1, 1))))
        if len(selected) == limit:
            break
    return selected


def run(model_path, request_path, response_path):
    import qwen_rank_embed as inference

    request = json.loads(request_path.read_bytes())
    video = Path(request["video"])
    identity = _video_identity(video, request)
    version = _model_version(model_path)
    root = Path(request["cache"])
    version_dir = root / version
    video_dir = version_dir / "videos" / request["video_sha256"]
    video_dir.mkdir(parents=True, exist_ok=True)
    ref_path = version_dir / "favorites" / (request["favorite_sha256"] + ".npy")
    ref_path.parent.mkdir(parents=True, exist_ok=True)
    directory = request_path.parent
    _progress(directory, "prepare")
    duration = _probe_duration(video)
    total = max(1, 1 + math.ceil((duration - WINDOW_SEC) / STRIDE_SEC))
    bounds = [(i * STRIDE_SEC, min(i * STRIDE_SEC + WINDOW_SEC, duration)) for i in range(total)]
    scores = np.empty(total, np.float32)
    model = None
    warm = True
    with _inference_slot(root, directory):
        ref_key = ("favorite", version, request["favorite_sha256"])
        favorite = _load_verified(ref_path, ref_key, (2048,))
        # The owning app checked the digest; verify the selected file in this runtime too.
        # Decode the exact bytes hashed here. Rewinding the source would let
        # an in-place edit poison this favorite's cache after verification.
        with Path(request["favorite_path"]).open("rb") as stream, SpooledTemporaryFile(
            max_size=8 << 20, dir=directory
        ) as snapshot:
            digest = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1 << 20), b""):
                digest.update(chunk)
                if favorite is None:
                    snapshot.write(chunk)
            if digest.hexdigest() != request["favorite_sha256"]:
                raise ValueError("selected favorite changed after its SHA-256 was computed")
            if favorite is None:
                snapshot.seek(0)
                images = inference.animation_frames(snapshot)
                model = inference.load_model(model_path)
                favorite = inference.encode_videos(model, [images])[0]
                if _model_version(model_path) != version:
                    raise ValueError("embedding model changed during reference encoding")
                _store_verified(ref_path, ref_key, favorite, (2048,))
        _progress(directory, "index", 0, total)
        for first in range(0, total, BLOCK_WINDOWS):
            block_bounds = bounds[first:first + BLOCK_WINDOWS]
            block_path = video_dir / f"{first:08d}.npy"
            block_key = ("video", version, request["video_sha256"], first, block_bounds)
            block_shape = (len(block_bounds), 2048)
            vectors = _load_verified(block_path, block_key, block_shape)
            if vectors is None:
                if warm:
                    _verify_video_digest(video, request, identity)
                    warm = False
                if _video_identity(video, request) != identity:
                    raise ValueError("source video changed during indexing")
                clips = sample_windows(video, block_bounds)
                if model is None:
                    model = inference.load_model(model_path)
                pieces = []
                for i in range(0, len(clips), INFERENCE_BATCH):
                    pieces.append(inference.encode_videos(model, clips[i:i + INFERENCE_BATCH]))
                    _progress(directory, "index", first + min(i + INFERENCE_BATCH, len(clips)), total)
                vectors = np.concatenate(pieces)
                if _video_identity(video, request) != identity or _model_version(model_path) != version:
                    raise ValueError("source video or model changed during indexing")
                _store_verified(block_path, block_key, vectors, block_shape)
            scores[first:first + len(block_bounds)] = vectors @ favorite
        _progress(directory, "search", total, total)
    if _video_identity(video, request) != identity or _model_version(model_path) != version:
        raise ValueError("source video or model changed during search")
    response_path.write_text(json.dumps({
        "duration_sec": duration, "index_window_count": total, "index_version": version, "index_cache_hit": warm,
        "matches": _best_matches(bounds, scores, request["top_k"]),
    }, allow_nan=False), encoding="utf8")


if __name__ == "__main__":
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    model, request, response = map(Path, sys.argv[1:])
    try:
        run(model, request, response)
    except Exception as exc:
        response.with_suffix(".error").write_text(f"{type(exc).__name__}: {exc}", encoding="utf8")
        raise
