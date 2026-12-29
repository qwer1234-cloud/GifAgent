"""Exercise a real publication interrupted before the task snapshot commit."""
import hashlib
import json
from datetime import timedelta
from pathlib import Path

import pytest

from app.pipeline.stages import materialize
from app.task_engine.stages import StageResult
from app.task_engine.worker import TaskWorker
from tests.task_engine.test_materialize_retry_generation import Harness, T0


class Publish:
    name = "materialize"
    version = "1"

    def __init__(self, harness):
        self.harness = harness
        self.calls = 0

    def run(self, context):
        self.calls += 1
        context.work_dir.mkdir(parents=True, exist_ok=True)
        output = materialize._stage_materialize(
            str(context.video_path), str(self.harness.export_base), str(context.work_dir),
            {"potplayer_pbf_enabled": False}, inputs=context.config["_materialize_envelope"],
            config_data=context.config,
        )
        refs = tuple(
            self.harness._ref(Path(a["path"]), a["artifact_kind"], Path(a["path"]).read_bytes())
            for a in output["_artifacts"]
        )
        return StageResult(output_key=output["output_key"], artifacts=refs,
                           metrics={"failed_count": output["failed_count"]}, outcome=output["outcome"])


@pytest.fixture
def interrupted(tmp_path, monkeypatch):
    monkeypatch.setattr("app.task_engine.orchestrator.request_background_sync", lambda: None)
    monkeypatch.setattr(materialize, "ingest_succeeded_gifs_into_library", lambda **kwargs: None)
    harness = Harness(tmp_path)
    try:
        stage = harness.repo.claim_stage("w1", T0, 60)
        assert stage.stage_name == "materialize"
        context = harness.worker._build_context(stage)
        result = Publish(harness).run(context)
        harness.worker._save_result(context.work_dir, result, stage)
        ref, = [ref for ref in result.artifacts if ref.artifact_kind == "result"]
        entries = json.loads(Path(ref.path).read_bytes())["succeeded"]
        assert len(entries) == 2
        yield harness, context, entries
    finally:
        harness.conn.close()


def resume(harness):
    adapter = Publish(harness)
    worker = TaskWorker(harness.repo, worker_id="w2", adapters={"materialize": adapter}, lease_seconds=60)
    assert worker.run_once(T0 + timedelta(seconds=70))
    assert harness.materialize_row()["status"] == "succeeded"
    row, = harness.conn.execute("SELECT result_bytes FROM task_result_snapshots")
    entries = json.loads(row[0])["succeeded"]
    assert len(entries) == 2
    for entry in entries:
        content = Path(entry["formal_path"]).read_bytes()
        assert len(content) == entry["size_bytes"]
        assert hashlib.sha256(content).hexdigest() == entry["sha256"]
    return adapter.calls


@pytest.mark.parametrize("damage", ["intact", "missing", "truncated", "same_size"])
def test_recovery_validates_published_clips_and_preserves_external_changes(interrupted, damage):
    harness, _, entries = interrupted
    target = Path(entries[-1]["formal_path"])
    if damage == "missing":
        target.unlink()
    elif damage in ("truncated", "same_size"):
        changed = b"X" * (target.stat().st_size if damage == "same_size" else 1)
        target.write_bytes(changed)
    assert resume(harness) == (0 if damage == "intact" else 1)
    if damage in ("truncated", "same_size"):
        assert target.read_bytes() == changed


@pytest.mark.parametrize("change", ["invalid_document", "bad_ref", "wrong_video"])
def test_recovery_rejects_malformed_or_foreign_work_files(interrupted, change):
    harness, context, _ = interrupted
    file = context.work_dir / harness.worker._RESULT_FILE
    data = json.loads(file.read_bytes())
    if change == "invalid_document":
        data = []
    elif change == "bad_ref":
        data["artifacts"][0] = None
    else:
        data["artifacts"][0]["video_id"] = "different-video"
    file.write_text(json.dumps(data), encoding="utf-8")
    assert resume(harness) == 1


@pytest.mark.parametrize("missing", [False, True])
def test_cancel_enqueued_while_verifying_blocks_commit_and_republish(interrupted, monkeypatch, missing):
    from contextlib import closing
    from app.task_engine import result_snapshots
    from app.task_engine.repository import TaskRepository
    from app.task_engine.schema import connect_task_db

    harness, _, entries = interrupted
    path = Path(entries[0]["formal_path"])
    if missing:
        path.unlink()
    verify = result_snapshots._verify_recovered_exports

    def cancel_then_verify(result, context):
        with closing(connect_task_db(harness.tmp_path / "db.sqlite")) as other:
            TaskRepository(other).append_command("job-1", "cancel", {})
        verify(result, context)

    monkeypatch.setattr(result_snapshots, "_verify_recovered_exports", cancel_then_verify)
    adapter = Publish(harness)
    worker = TaskWorker(harness.repo, worker_id="w2", adapters={"materialize": adapter}, lease_seconds=60)
    now = T0 + timedelta(seconds=70)
    assert worker.run_once(now)
    worker.run_once(now + timedelta(seconds=1))
    assert adapter.calls == 0
    assert path.exists() != missing
    assert harness.conn.execute("SELECT status FROM task_jobs").fetchone()[0] == "cancelled"
    assert harness.materialize_row()["status"] == "cancelled"
    lease = harness.conn.execute(
        "SELECT lease_owner, lease_expires_at FROM task_stages WHERE stage_id='stage-m1'"
    ).fetchone()
    assert tuple(lease) == (None, None)
    assert not harness.conn.execute("SELECT 1 FROM task_result_snapshots").fetchall()
