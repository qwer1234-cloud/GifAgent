"""Local Linux/WSL Qwen3-VL-Embedding-2B inference on frozen clips and favorites."""
import hashlib
from io import BytesIO
import json
import subprocess
import sys
from pathlib import Path, PureWindowsPath

import numpy as np
from PIL import Image, ImageOps

N_FRAMES = 6
INSTRUCTION = "Represent the visual content, subject actions and motion of this short video for similarity retrieval."


def local_path(value):
    win = PureWindowsPath(value)
    return Path("/mnt", win.drive[0].lower(), *win.parts[1:])


def sample_frames(path, start, duration):
    # One evenly spaced video sequence, covering the interval on both sides of the experiment.
    raw = subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-ss", str(start), "-i", str(path), "-an",
        "-vf", f"trim=duration={duration},fps={N_FRAMES}/{duration},scale=224:224:force_original_aspect_ratio=decrease,"
               "pad=224:224:(ow-iw)/2:(oh-ih)/2,tpad=stop_mode=clone:stop_duration=2",
        "-frames:v", str(N_FRAMES), "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"
    ], capture_output=True, check=True, timeout=120).stdout
    return [Image.fromarray(x) for x in np.frombuffer(raw, np.uint8).reshape(N_FRAMES, 224, 224, 3)]


def animation_frames(path):
    """Read GIF and animated WebP using actual per-frame presentation times."""
    with Image.open(path) as image:
        ends = []
        elapsed = 0
        for i in range(image.n_frames):
            image.seek(i)
            image.load()
            elapsed += max(1, image.info.get("duration", 100))
            ends.append(elapsed)
        sampled = []
        for i in range(N_FRAMES):
            image.seek(int(np.searchsorted(ends, elapsed * (i + 0.5) / N_FRAMES, side="right")))
            sampled.append(ImageOps.pad(image.convert("RGB"), (224, 224), color="black"))
        return sampled


def load_model(model_path):
    import torch

    sys.path.insert(0, str(model_path / "scripts"))
    from qwen3_vl_embedding import Qwen3VLEmbedder

    class VideoEmbedder(Qwen3VLEmbedder):
        def _preprocess_inputs(self, conversations):
            inputs = super()._preprocess_inputs(conversations)
            if inputs.get("pixel_values_videos") is None:
                raise ValueError("model processor received no video frames")
            return inputs

    torch.set_num_threads(6)
    model = VideoEmbedder(str(model_path), num_frames=N_FRAMES, max_frames=N_FRAMES,
                          torch_dtype=torch.bfloat16, attn_implementation="sdpa")
    print("model device:", model.model.device, flush=True)
    return model


def encode_videos(model, clips):
    """Encode a bounded batch using the same video representation as the ranker."""
    import torch

    try:
        vec = model.process([{"video": frames, "instruction": INSTRUCTION} for frames in clips])
    except torch.OutOfMemoryError:
        if len(clips) == 1:
            raise
    else:
        arr = vec.float().cpu().numpy()
        if arr.shape != (len(clips), 2048) or not np.isfinite(arr).all():
            raise ValueError("invalid Qwen video embedding")
        norms = np.linalg.norm(arr, axis=1, keepdims=True)
        if np.any(np.abs(norms - 1) > 0.01):
            raise ValueError("Qwen video embeddings are not normalized")
        return arr / norms
    # Retry smaller batches after the failed forward's traceback has released its tensors.
    torch.cuda.empty_cache()
    split = len(clips) // 2
    return np.concatenate((encode_videos(model, clips[:split]), encode_videos(model, clips[split:])))


def encode_video(model, images):
    return encode_videos(model, [images])[0]


def embed(batch, model_path, cache_name="vectors"):
    model = load_model(model_path)
    cache = batch / cache_name
    cache.mkdir(exist_ok=True)

    def encode(items):
        for key, path, start, duration in items:
            dest = cache / (key + ".npy")
            if dest.exists():
                continue
            images = animation_frames(path) if duration is None else sample_frames(path, start, duration)
            arr = encode_video(model, images)
            temp = dest.with_suffix(".tmp")
            with temp.open("wb") as f:
                np.save(f, arr)
            temp.replace(dest)

    refs = json.loads((batch / "favorites.json").read_text())
    for r in refs:
        path = local_path(r["path"])
        if not (cache / (r["id"] + ".npy")).exists():
            content = path.read_bytes()
            if hashlib.sha256(content).hexdigest() != r["digest"]:
                raise ValueError("favorite file changed after sampling")
            encode([(r["id"], BytesIO(content), 0, None)])
    print("embedded", len(refs), "favorites", flush=True)
    for index, value in enumerate(json.loads((batch / "sample.json").read_text())["paths"]):
        folder = batch / str(index)
        if not (folder / "windows.json").is_file():
            print("candidate pool pending:", index + 1, flush=True)
            continue
        windows = json.loads((folder / "windows.json").read_text())["windows"]
        video = local_path(value)
        encode([(f"v{index}-{j}", video, w["start_s"], w["end_s"] - w["start_s"]) for j, w in enumerate(windows)])
        print("embedded video", index + 1, len(windows), flush=True)


if __name__ == "__main__":
    embed(Path(sys.argv[1]), Path(sys.argv[2]), *sys.argv[3:])
