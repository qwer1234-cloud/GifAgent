"""Run official LINE Lighthouse in its independent Python environment."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager, nullcontext
from functools import partial
import hashlib
from importlib import metadata, util
import json
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path
from time import perf_counter
from zipfile import BadZipFile

if __package__:
    from . import lighthouse_resident as resident
else:  # The desktop bundle invokes this file with the separate Lighthouse interpreter.
    import lighthouse_resident as resident


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'),
                                    allow_nan=False).encode()).hexdigest()


def _file_identity(path: Path):
    """Use the file ID and kernel change time, even if its size and mtime were restored."""
    with path.open('rb') as stream:
        stat = os.fstat(stream.fileno())
        changed = stat.st_ctime_ns
        if os.name == 'nt':
            import ctypes
            import msvcrt

            # Python 3.11's st_ctime on Windows is creation time. FILE_BASIC_INFO
            # also contains the NTFS change time, which tracks in-place rewrites.
            info = (ctypes.c_longlong * 5)()
            handle = ctypes.c_void_p(msvcrt.get_osfhandle(stream.fileno()))
            ok = ctypes.windll.kernel32.GetFileInformationByHandleEx(
                handle, 0, ctypes.byref(info), ctypes.sizeof(info))
            changed = info[3] if ok else 0
        if not stat.st_ino or not changed:
            return ('sha256', hashlib.file_digest(stream, 'sha256').hexdigest())
        return (os.path.normcase(str(path.resolve())), stat.st_dev, stat.st_ino,
                stat.st_size, stat.st_mtime_ns, changed)


def _runtime_revision(device):
    packages = ('lighthouse', 'clip', 'torch', 'torchvision', 'torchaudio', 'numpy', 'ffmpeg-python', 'pillow')
    code = hashlib.sha256(Path(__file__).read_bytes())
    for name in ('lighthouse', 'clip'):
        spec = util.find_spec(name)
        if not spec or not spec.origin:
            raise ValueError(f'Missing Lighthouse dependency: {name}')
        root = Path(spec.origin).parent
        for path in sorted(root.rglob('*')):
            if path.suffix in ('.py', '.yaml', '.yml', '.json', '.gz'):
                code.update(str(path.relative_to(root)).encode())
                code.update(path.read_bytes())
    tools = [_file_identity(Path(shutil.which(name) or name)) for name in ('ffmpeg', 'ffprobe')]
    clip = Path.home() / '.cache/clip/ViT-B-32.pt'
    driver = ''
    if device == 'cuda':
        result = subprocess.run(['nvidia-smi', '--query-gpu=uuid,name,driver_version', '--format=csv,noheader'],
                                capture_output=True, check=True, timeout=15)
        driver = result.stdout.decode().strip()
    env = {key: os.getenv(key) for key in ('OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'CUDA_VISIBLE_DEVICES',
                                          'CUDA_DEVICE_ORDER', 'CUBLAS_WORKSPACE_CONFIG', 'NVIDIA_TF32_OVERRIDE')}
    return _digest([code.hexdigest(), sys.version, sys.executable, {p: metadata.version(p) for p in packages},
                    tools, _file_identity(clip) if clip.is_file() else 'official CLIP download', driver, env])


def _read_proposals(path, key):
    try:
        payload = json.loads(path.read_bytes())
        rows = payload['proposals']
        if (payload['key'] == key and isinstance(rows, list)
                and payload['sha256'] == _digest([key, rows])):
            return rows
    except (OSError, ValueError, KeyError, TypeError, UnicodeError):
        pass
    return None


def _read_features(path, key, device):
    if not path.is_file():
        return None
    import numpy as np
    import torch

    try:
        with np.load(path, allow_pickle=False) as data:
            features, mask = data['video_feats'], data['video_mask']
            if (data['key'].item() == key and features.dtype == np.float32 and features.ndim == 3
                    and features.shape[0] == 1 and 0 < features.shape[1] <= 75 and features.shape[2] == 2818
                    and mask.shape == features.shape[:2] and mask.dtype == np.float32
                    and np.isfinite(features).all() and np.all(mask == 1)):
                return {'video_feats': torch.from_numpy(features).to(device),
                        'video_mask': torch.from_numpy(mask).to(device), 'audio_feats': None}
    except (OSError, BadZipFile, EOFError, KeyError, TypeError, ValueError):
        pass
    return None


def _store_features(path, key, encoded):
    import numpy as np

    try:
        with resident.atomic_file(path) as stream:
            np.savez(stream, key=key, video_feats=encoded['video_feats'].cpu().numpy(),
                     video_mask=encoded['video_mask'].cpu().numpy())
    except OSError as exc:
        print(f'Lighthouse feature cache write failed: {exc}', file=sys.stderr)


def _encode_chunk(model, video, start, length, work_dir):
    chunk = work_dir / 'lighthouse_chunk.mp4'
    try:
        subprocess.run([
            'ffmpeg', '-nostdin', '-v', 'error', '-y', '-ss', str(start),
            '-i', str(video), '-t', str(length), '-map', '0:v:0', '-an',
            '-vf', 'scale=320:320:force_original_aspect_ratio=decrease:force_divisible_by=2',
            '-c:v', 'libx264', '-preset', 'veryfast', '-pix_fmt', 'yuv420p', str(chunk),
        ], check=True, capture_output=True, timeout=240)
        return model.encode_video(str(chunk))
    finally:
        chunk.unlink(missing_ok=True)


def predict_chunks(model, video: Path, duration: float, query: str, work_dir: Path, *,
                   directory=None, device='cpu', verify_inputs=None, verify_client=None, stats=None) -> list[dict]:
    proposals = []
    start = 0.0
    # Leave headroom under the 75-feature limit for loader rounding.
    while start < duration:
        # Cached features skip encoding, but the request owner may still
        # disappear between two predictions.
        if verify_client:
            verify_client()
        length = min(120.0, duration - start)
        path = directory / f'chunk-{int(start):08d}.npz' if directory else None
        key = _digest([directory.name, start, length]) if directory else ''
        encoded = _read_features(path, key, device) if path else None
        if encoded is None:
            encoded = _encode_chunk(model, video, start, length, work_dir)
            if verify_inputs:
                verify_inputs()
            if path:
                _store_features(path, key, encoded)
            if stats is not None:
                stats['features_encoded'] += 1
        elif stats is not None:
            stats['features_read'] += 1
        result = model.predict(query, encoded)
        if not result or not isinstance(result.get('pred_relevant_windows'), list):
            raise ValueError('CG-DETR returned an invalid prediction')
        for left, right, score in result['pred_relevant_windows']:
            if not all(map(math.isfinite, (left, right, score))):
                continue
            left, right = max(0, left), min(length, right)
            if right > left:
                proposals.append(dict(start_s=start + left, end_s=start + right, score=score))
        if start + length >= duration:
            break
        start += 110.0
    return proposals


def _load_model(checkpoint, slowfast, device):
    import torch
    from lighthouse.models import CGDETRPredictor

    if device == 'cuda' and not torch.cuda.is_available():
        raise RuntimeError('LIGHTHOUSE_DEVICE=cuda requires a CUDA-enabled Lighthouse environment and driver')
    torch.set_num_threads(min(torch.get_num_threads(), 8))
    model = CGDETRPredictor(str(checkpoint), device=device, feature_name='clip_slowfast', slowfast_path=str(slowfast))
    if device == 'cuda':
        # The upstream defaults batch 60 CLIP images and 45 SlowFast clips.
        # Both encoders run in eval mode. Only bound the simultaneous examples.
        encoders = model._vision_encoder._visual_encoders
        clip, slowfast_encoder = encoders
        encoders[:] = [partial(clip, bsz=16), partial(slowfast_encoder, bsz=4)]
    return model


class ModelSession:
    """Hold exactly one fitted predictor and its process-wide CUDA slot."""

    def __init__(self):
        self.model = None
        self.model_key = None
        self.slot = ExitStack()
        self.owns_cuda = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.model = None
        self.model_key = None
        self.slot.close()
        self.owns_cuda = False

    def reserve_device(self, device, home, check_pending):
        from filelock import FileLock, Timeout

        if device != 'cuda' or self.owns_cuda:
            return None
        home.mkdir(parents=True, exist_ok=True)
        lock = FileLock(str(home / 'cuda.lock'))
        while True:
            try:
                lock.acquire(timeout=0.5)
            except Timeout:
                rows = check_pending()
                if rows is not None:
                    return rows
                continue
            self.slot.callback(lock.release)
            self.owns_cuda = True
            return None

    def load(self, key, checkpoint, slowfast, device, stats):
        if self.model_key == key and self.model is not None:
            stats['model_reused'] = True
            return self.model
        self.model = None
        started = perf_counter()
        self.model = _load_model(checkpoint, slowfast, device)
        self.model_key = key
        stats['model_load_s'] = round(perf_counter() - started, 3)
        return self.model


@contextmanager
def _cache_writer(directory):
    from filelock import FileLock

    lock = FileLock(str(directory / 'writer.lock'))
    try:
        directory.mkdir(parents=True, exist_ok=True)
        lock.acquire()
    except OSError as exc:
        print(f'Lighthouse cache unavailable: {exc}', file=sys.stderr)
        yield None
        return
    try:
        yield directory
    finally:
        lock.release()


def run(video, duration, query, checkpoint, slowfast, work_dir, *, session=None, verify_client=None, stats=None):
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError('Lighthouse requires a positive video duration')
    device = os.getenv('LIGHTHOUSE_DEVICE', 'cpu').strip().lower()
    if device == 'auto':
        if metadata.version('torch').endswith('+cpu'):
            device = 'cpu'
        else:
            import torch
            device = 'cuda' if torch.cuda.is_available() else 'cpu'
    if device not in ('cpu', 'cuda'):
        raise ValueError('LIGHTHOUSE_DEVICE must be auto, cpu or cuda')
    if device == 'cpu':
        if stats is not None:
            stats.update(device='cpu', features_encoded=0, features_read=0, proposal_hit=False, model_reused=False)
        model = _load_model(checkpoint, slowfast, 'cpu')
        return predict_chunks(model, video, duration, query, work_dir, stats=stats)
    home = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'GifAgent/lighthouse'
    root = Path(os.environ.get('GIFAGENT_LIGHTHOUSE_INFERENCE_CACHE', home / 'inference-cache'))
    inputs = (video, checkpoint, slowfast)
    identities = [_file_identity(path) for path in inputs]
    revision = _runtime_revision(device)
    directory = root / _digest([identities, float(duration), device, revision])
    key = _digest([directory.name, query])
    proposal_path = directory / f'proposals-{key}.json'
    if stats is None:
        stats = {}
    stats.update(device=device, proposal_hit=False, features_read=0, features_encoded=0,
                 model_load_s=0.0, model_reused=False)

    def verify_inputs():
        if verify_client:
            verify_client()
        if identities != [_file_identity(path) for path in inputs]:
            raise ValueError('Lighthouse input changed during inference')

    def check_pending():
        verify_inputs()
        return _read_proposals(proposal_path, key)

    def infer(runtime, writable):
        verify_inputs()
        model = runtime.load((identities[1:], device, revision), checkpoint, slowfast, device, stats)
        result = predict_chunks(model, video, duration, query, work_dir, directory=writable,
                                device=device, verify_inputs=verify_inputs, verify_client=verify_client, stats=stats)
        verify_inputs()
        if writable:
            payload = {'key': key, 'proposals': result, 'sha256': _digest([key, result])}
            try:
                with resident.atomic_file(proposal_path) as output:
                    output.write(json.dumps(payload, allow_nan=False).encode())
            except OSError as exc:
                print(f'Lighthouse proposal cache write failed: {exc}', file=sys.stderr)
        return result

    rows = _read_proposals(proposal_path, key)
    if rows is not None:
        stats['proposal_hit'] = True
    elif session is None and (idle := float(os.environ.get('LIGHTHOUSE_RESIDENT_IDLE_S', '0'))):
        if not 0 < idle <= 300:
            raise ValueError('LIGHTHOUSE_RESIDENT_IDLE_S must be between 0 and 300 seconds')
        mailbox = root / 'resident' / _digest([device, revision, idle])
        command = [sys.executable, str(Path(__file__).resolve()), '--serve', str(mailbox), str(idle)]
        data = dict(video=str(video.resolve()), duration=duration, query=query,
                    checkpoint=str(checkpoint.resolve()), slowfast=str(slowfast.resolve()), work_dir=str(work_dir.resolve()))
        rows, remote_stats = resident.request(mailbox, command, data)
        stats.update(remote_stats)
    else:
        with (nullcontext(session) if session is not None else ModelSession()) as runtime:
            # A resident can already own the GPU when handling its next source.
            # Direct callers must take that slot before any per-source writer.
            rows = runtime.reserve_device(device, home, check_pending)
            if rows is None:
                with _cache_writer(directory) as writable:
                    rows = check_pending() if writable else None
                    if rows is None:
                        rows = infer(runtime, writable)
                    else:
                        stats['proposal_hit'] = True
            else:
                stats['proposal_hit'] = True
    verify_inputs()
    print('Lighthouse cache ' + json.dumps(stats), flush=True)
    return rows


def main() -> None:
    if len(sys.argv) == 4 and sys.argv[1] == '--serve':
        with ModelSession() as session:
            def handle(data, verify_client):
                stats = {}
                rows = run(Path(data['video']), data['duration'], data['query'], Path(data['checkpoint']),
                           Path(data['slowfast']), Path(data['work_dir']), session=session,
                           verify_client=verify_client, stats=stats)
                return rows, stats

            resident.serve(Path(sys.argv[2]), float(sys.argv[3]), handle)
        return
    parser = argparse.ArgumentParser()
    parser.add_argument("--video", type=Path, required=True)
    parser.add_argument("--duration", type=float, required=True)
    parser.add_argument("--query", required=True)
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--slowfast", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    proposals = run(args.video, args.duration, args.query, Path(args.checkpoint), Path(args.slowfast), args.output.parent)
    args.output.write_text(json.dumps(proposals, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    main()
