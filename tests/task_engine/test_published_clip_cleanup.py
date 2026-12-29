"""Working copies must survive partial publication and bad formal files."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path

import pytest

from app.task_engine.models import ArtifactRef
from app.task_engine.published_clip_cleanup import retire_published_gifs
from app.task_engine.result_snapshots import ResultSnapshotPayload
from app.task_engine.stages import StageContext


@pytest.mark.parametrize("problem", ["none", "missing", "corrupt", "partial", "attention", "foreign"])
def test_cleanup_validates_entire_video_before_unlink(tmp_path, problem):
    work = tmp_path / "work"
    formal_dir = tmp_path / "published"
    formal_dir.mkdir()
    refs, items = [], []
    for clip_id in ("one", "two"):
        stage_id = "stage-" + clip_id
        source = work / "gif_clip" / stage_id / "exports" / "foo.gif"
        source.parent.mkdir(parents=True)
        data = clip_id.encode()
        digest = hashlib.sha256(data).hexdigest()
        source.write_bytes(data)
        formal = formal_dir / (clip_id + ".gif")
        formal.write_bytes(data)
        refs.append(ArtifactRef(clip_id, "job", "video", "gif_clip", clip_id, str(source),
                                digest, len(data), "{}", stage_id, "gif_file"))
        items.append(dict(clip_id=clip_id, formal_path=str(formal), sha256=digest, size_bytes=len(data)))
    doc = dict(succeeded=items, failed=[], cancelled=[])
    if problem == "missing":
        formal.unlink()
    elif problem == "corrupt":
        formal.write_bytes(b"bad")
    elif problem == "partial":
        doc["cancelled"] = [{"clip_id": "three"}]
    elif problem == "foreign":
        refs[-1] = replace(refs[-1], stage_id="another-stage")
    context = StageContext("job", "video", tmp_path / "film.mp4", None, "", work / "materialize",
                           {"task_work_dir": str(work), "export_base_dir": str(formal_dir)},
                           inputs={"gif_file": tuple(refs)})
    snap = ResultSnapshotPayload("job", "video", "materialize", 0, json.dumps(doc).encode(),
                                 "", 0, b"", "", 0, 1,
                                 "needs_attention" if problem == "attention" else "succeeded")
    if problem == "missing":
        with pytest.raises(FileNotFoundError):
            retire_published_gifs(context, snap)
    else:
        retire_published_gifs(context, snap)
    assert all(Path(ref.path).exists() == (problem != "none") for ref in refs)
    assert (formal_dir / "one.gif").read_bytes() == b"one"
