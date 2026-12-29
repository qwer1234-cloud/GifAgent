"""Execute optional production video embeddings in the local Qwen environment."""
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from zipfile import BadZipFile

import numpy as np


def cache_version(model, revision, encoder_file):
    digest = hashlib.sha256(revision.encode())
    digest.update(Path(encoder_file).read_bytes())
    digest.update(str(model.resolve(strict=True)).encode())
    for path in sorted(model.rglob("*")):
        if path.is_file() and (
            path.suffix in {".safetensors", ".bin", ".json", ".py", ".jinja", ".txt"}
            and ".cache" not in path.relative_to(model).parts
            and "__pycache__" not in path.parts
        ):
            stat = path.stat()
            digest.update(str((str(path.relative_to(model)), stat.st_size, stat.st_mtime_ns)).encode())
    return digest.hexdigest()


def load_cached(path):
    try:
        vector = np.load(path, allow_pickle=False)
        if (
            isinstance(vector, np.ndarray)
            and vector.shape == (2048,)
            and vector.dtype.kind == "f"
            and np.isfinite(vector).all()
            and abs(np.linalg.norm(vector) - 1) <= 0.01
        ):
            return vector.astype(np.float32)
        if isinstance(vector, np.lib.npyio.NpzFile):
            vector.close()
    except (OSError, ValueError, EOFError, TypeError, BadZipFile):
        pass
    return None


def store_cached(path, vector):
    with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as stream:
        temp = Path(stream.name)
        try:
            np.save(stream, vector, allow_pickle=False)
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def run(model_path, request_path, response_path):
    import qwen_rank_embed as inference

    request = json.loads(request_path.read_text(encoding="utf8"))
    cache = Path(request["cache"]) / cache_version(model_path, request["revision"], inference.__file__)
    cache.mkdir(parents=True, exist_ok=True)
    model = None
    refs, sources = [], []
    for ref in request["refs"]:
        # Check availability and identity even when an embedding is cached.
        try:
            content = Path(ref["path"]).read_bytes()
            if hashlib.sha256(content).hexdigest() != ref["digest"]:
                continue
        except OSError:
            continue
        path = cache / (ref["digest"] + ".npy")
        vector = load_cached(path)
        if vector is None:
            try:
                images = inference.animation_frames(BytesIO(content))
            except (OSError, ValueError, EOFError, AttributeError, IndexError):
                continue
            if model is None:
                model = inference.load_model(model_path)
            vector = inference.encode_video(model, images)
            store_cached(path, vector)
        refs.append(vector)
        sources.append(ref["source"])
    if len(set(sources)) < 3:
        raise ValueError("fewer than three independent decodable favorite sources")
    if model is None:
        model = inference.load_model(model_path)
    video = Path(request["video"])
    candidates = []
    for start, end in request["windows"]:
        images = inference.sample_frames(video, start, end - start)
        candidates.append(inference.encode_video(model, images))
    np.savez(response_path, candidates=np.stack(candidates), references=np.stack(refs), sources=np.array(sources))


if __name__ == "__main__":
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    model, request, response = map(Path, sys.argv[1:])
    try:
        run(model, request, response)
    except Exception as exc:
        response.with_suffix(".error").write_text(
            f"{type(exc).__name__}: {exc}", encoding="utf8"
        )
        raise
