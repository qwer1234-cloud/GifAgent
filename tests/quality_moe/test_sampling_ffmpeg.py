from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

import cv2
import numpy as np
import pytest

from app.quality_moe.models import EvidenceStatus
from app.quality_moe.sampling import sample_clip_frames


pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="requires FFmpeg")


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    directory = tmp_path_factory.mktemp("quality_media")
    paths = {}
    for name, size, filters in (
        ("cfr", "192x108", []),
        # Dropped input frames make image2 repeat some frames at the output.
        ("vfr", "108x192", ["-vf", "select='not(between(n,35,40)+eq(mod(n,13),0))'", "-fps_mode", "vfr"]),
    ):
        path = directory / f"{name}.mp4"
        subprocess.run([
            "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
            f"testsrc2=size={size}:rate=30000/1001:duration=5", *filters,
            "-c:v", "mpeg4", "-q:v", "3", str(path),
        ], check=True, capture_output=True)
        paths[name] = path
    jitter = directory / "jitter.mp4"
    subprocess.run([
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
        "testsrc2=size=96x64:rate=30:duration=10", "-vf",
        "settb=1/90000,setpts='PTS+mod(N,2)*6'", "-fps_mode", "vfr",
        "-enc_time_base", "1:90000", "-c:v", "libx264", "-preset", "ultrafast", str(jitter),
    ], check=True, capture_output=True)
    paths["jitter"] = jitter
    return paths


@pytest.mark.parametrize(("name", "start", "end", "count", "limited_jpegs"), [
    ("cfr", 0.229, 2.449, 6, True),
    ("cfr", 0.012, 2.012, 8, True),
    ("vfr", 0.229, 2.449, 8, False),
    ("jitter", 0.001, 8.001, 6, True),
    ("cfr", 4.501, 6.4, 7, False),
    ("cfr", 4.951, 6.4, 6, False),
])
def test_sample_matches_original_image_sequence(
    media, tmp_path, monkeypatch, name, start, end, count, limited_jpegs,
):
    path = media[name]
    duration = end - start
    subprocess.run([
        "ffmpeg", "-loglevel", "error", "-ss", str(start), "-i", str(path), "-t", str(duration),
        "-vf", "scale=640:-1", "-an", "-sn", "-q:v", "3", str(tmp_path / "ref_%06d.jpg"),
    ], check=True, capture_output=True)
    reference = sorted(tmp_path.glob("ref_*.jpg"))
    run = subprocess.run
    jpeg_counts = []

    def record_jpegs(command, **kwargs):
        completed = run(command, **kwargs)
        jpeg_counts.append(len(list(Path(command[-1]).parent.glob("*.jpg"))))
        return completed

    monkeypatch.setattr("app.quality_moe.sampling.subprocess.run", record_jpegs)
    result = sample_clip_frames(path, start, end, "fixture", sample_count=count)

    if len(reference) < count:
        assert result.status is EvidenceStatus.UNAVAILABLE
        assert result.diagnostics["code"] == "frame_decode_failed"
        assert result.frames == () and result.timestamps == ()
        return

    assert result.status is EvidenceStatus.AVAILABLE
    assert result.diagnostics["window_frames"] == len(reference)
    last = len(reference) - 1
    indices = [round(index * last / (count - 1)) for index in range(count)]
    assert result.timestamps == tuple(min(end, start + (index / last) * duration) for index in indices)
    for actual, index in zip(result.frames, indices, strict=True):
        expected = cv2.imread(str(reference[index]))
        height, width = expected.shape[:2]
        if height > 640:
            expected = cv2.resize(expected, (round(width * 640 / height), 640), interpolation=cv2.INTER_AREA)
        np.testing.assert_array_equal(actual, expected)
    if limited_jpegs:
        assert len(jpeg_counts) == 1
        assert count <= jpeg_counts[0] <= 3 * count
