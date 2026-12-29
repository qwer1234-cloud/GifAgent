import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from scripts import lighthouse_worker as worker


class Tensor:
    """Only the official predictor's CPU/device transfer boundary is simulated."""

    def __init__(self, array):
        self.array = array

    def cpu(self):
        return self

    def numpy(self):
        return self.array

    def to(self, _device):
        return self


@pytest.fixture
def inference(tmp_path, monkeypatch):
    root = tmp_path / 'cache'
    video, checkpoint, slowfast = (tmp_path / name for name in ('film.mp4', 'cg.ckpt', 'slowfast.pkl'))
    for path in (video, checkpoint, slowfast):
        path.write_bytes(b'original')
    monkeypatch.setenv('GIFAGENT_LIGHTHOUSE_INFERENCE_CACHE', str(root))
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    monkeypatch.setenv('LIGHTHOUSE_DEVICE', 'cuda')
    monkeypatch.delenv('LIGHTHOUSE_RESIDENT_IDLE_S', raising=False)
    state = SimpleNamespace(loads=[], encodes=[], queries=[], fail_at=None, revision='v1')

    def ffmpeg(args, **_kwargs):
        assert args[0] == 'ffmpeg'
        start = args[args.index('-ss') + 1]
        Path(args[-1]).write_text(start, encoding='utf8')

    class Predictor:
        def encode_video(self, path):
            start = float(Path(path).read_text(encoding='utf8'))
            state.encodes.append(start)
            if start == state.fail_at:
                raise RuntimeError('injected encode failure')
            return {'video_feats': Tensor(np.full((1, 1, 2818), start, dtype=np.float32)),
                    'video_mask': Tensor(np.ones((1, 1), dtype=np.float32)), 'audio_feats': None}

        def predict(self, query, encoded):
            state.queries.append((query, float(encoded['video_feats'].numpy()[0, 0, 0])))
            assert encoded['audio_feats'] is None
            assert encoded['video_mask'].numpy().tolist() == [[1.0]]
            return {'pred_relevant_windows': [[1, 2, 0.6 if query == 'walk' else 0.9]]}

    def model(_checkpoint, _slowfast, device):
        state.loads.append(device)
        return Predictor()

    monkeypatch.setattr(worker, '_load_model', model, raising=False)
    monkeypatch.setattr(worker, '_runtime_revision', lambda _device: state.revision, raising=False)
    monkeypatch.setattr(worker.subprocess, 'run', ffmpeg)
    monkeypatch.setitem(sys.modules, 'torch', SimpleNamespace(from_numpy=Tensor))

    def run(query='walk', duration=123.0, work='scratch', **kwargs):
        scratch = tmp_path / work
        scratch.mkdir(exist_ok=True)
        return worker.run(video, duration, query, checkpoint, slowfast, scratch, **kwargs)

    return SimpleNamespace(run=run, state=state, root=root, video=video, checkpoint=checkpoint)


@pytest.mark.parametrize("available", [True, False])
def test_default_cpu_encodes_every_request_without_shared_cache(inference, monkeypatch, available):
    monkeypatch.delenv("LIGHTHOUSE_DEVICE")
    monkeypatch.setattr(worker.metadata, "version", lambda name: "2.5.1+cu124")
    monkeypatch.setattr(sys.modules["torch"], "cuda", SimpleNamespace(is_available=lambda: available), raising=False)
    inference.run(duration=8)
    inference.run(duration=8)
    assert inference.state.loads == ["cpu", "cpu"]
    assert inference.state.encodes == [0, 0]
    assert not inference.root.exists()


def test_same_query_skips_model_and_different_query_reuses_chunk_features(inference):
    f = inference
    walk = [{'start_s': 1.0, 'end_s': 2.0, 'score': 0.6},
            {'start_s': 111.0, 'end_s': 112.0, 'score': 0.6}]
    assert f.run() == walk
    assert f.run(work='later-stage') == walk
    assert f.state.loads == ['cuda']
    assert [row['score'] for row in f.run('turn')] == [0.9, 0.9]
    assert f.state.encodes == [0, 110]
    assert f.state.queries == [('walk', 0), ('walk', 110), ('turn', 0), ('turn', 110)]


def test_retries_resume_completed_features_without_publishing_partial_proposals(inference):
    f = inference
    f.state.fail_at = 110
    with pytest.raises(RuntimeError, match='injected encode failure'):
        f.run()
    f.state.fail_at = None
    assert len(f.run()) == 2
    assert f.state.encodes == [0, 110, 110]


def test_corrupt_and_misplaced_feature_and_proposal_files_are_rebuilt(inference):
    f = inference
    first = f.run()
    proposal, = f.root.rglob('proposals-*.json')
    payload = json.loads(proposal.read_bytes())
    payload['proposals'][0]['score'] = 0.99  # syntactically valid, incorrect content
    proposal.write_text(json.dumps(payload), encoding='utf8')
    chunks = sorted(f.root.rglob('*.npz'))
    assert len(chunks) == 2
    chunks[0].write_bytes(chunks[1].read_bytes())
    chunks[1].write_bytes(b'truncated')
    assert f.run() == first
    assert f.state.encodes == [0, 110, 0, 110]


def test_changes_to_source_weights_runtime_device_and_duration_invalidate(inference, monkeypatch):
    f = inference
    f.run(duration=8)
    for path in (f.video, f.checkpoint):
        stamp = path.stat()
        path.write_bytes(b'modified')
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        f.run(duration=8)
    f.state.revision = 'v2'
    f.run(duration=8)
    monkeypatch.setenv('LIGHTHOUSE_DEVICE', 'cpu')
    f.run(duration=8)
    f.run(duration=9)
    assert f.state.loads == ['cuda', 'cuda', 'cuda', 'cuda', 'cpu', 'cpu']
    assert f.state.encodes == [0] * 6


def test_concurrent_identical_jobs_share_one_completed_inference(inference):
    with ThreadPoolExecutor(max_workers=2) as executor:
        a = executor.submit(inference.run, work='stage-a')
        b = executor.submit(inference.run, work='stage-b')
        assert a.result() == b.result()
    assert inference.state.loads == ['cuda']
    assert inference.state.encodes == [0, 110]


def test_cuda_feature_batches_keep_the_official_encoders_and_preprocessing(monkeypatch):
    batches = []

    def clip(frames, bsz=60):
        batches.append(('clip', frames, bsz))

    def slowfast(frames, bsz=45):
        batches.append(('slowfast', frames, bsz))

    def predictor(_checkpoint, *, device, feature_name, slowfast_path):
        assert feature_name == 'clip_slowfast' and slowfast_path == 'slowfast'
        return SimpleNamespace(_vision_encoder=SimpleNamespace(_visual_encoders=[clip, slowfast]))

    monkeypatch.setitem(sys.modules, 'torch', SimpleNamespace(
        cuda=SimpleNamespace(is_available=lambda: True), get_num_threads=lambda: 8, set_num_threads=lambda n: None))
    monkeypatch.setitem(sys.modules, 'lighthouse.models', SimpleNamespace(CGDETRPredictor=predictor))
    for device in ('cpu', 'cuda'):
        model = worker._load_model('checkpoint', 'slowfast', device)
        for encoder in model._vision_encoder._visual_encoders:
            encoder('original frames')
    assert batches == [('clip', 'original frames', 60), ('slowfast', 'original frames', 45),
                       ('clip', 'original frames', 16), ('slowfast', 'original frames', 4)]


def test_resident_reuses_model_across_cold_sources_and_reloads_changed_weights(inference):
    f = inference
    with worker.ModelSession() as session:
        f.run(duration=8, session=session)
        f.video.write_bytes(b'another video')
        f.run(duration=8, session=session)
        f.checkpoint.write_bytes(b'updated weights')
        f.run(duration=8, session=session)
    assert f.state.encodes == [0, 0, 0]
    assert f.state.loads == ['cuda', 'cuda']


def test_direct_cuda_waiter_leaves_entry_available_to_current_resident(inference, monkeypatch):
    from filelock import FileLock
    from threading import Event

    f = inference
    monkeypatch.setenv('LIGHTHOUSE_DEVICE', 'cuda')
    waiting_for_gpu = Event()
    acquire = FileLock.acquire

    def observe_lock(lock, *args, **kwargs):
        if Path(lock.lock_file).name == 'cuda.lock':
            waiting_for_gpu.set()
        return acquire(lock, *args, **kwargs)

    with ThreadPoolExecutor(max_workers=2) as pool:
        with worker.ModelSession() as owner:
            f.run(duration=6, session=owner)
            monkeypatch.setattr(FileLock, 'acquire', observe_lock)
            waiter = pool.submit(f.run, duration=8, work='direct')
            assert waiting_for_gpu.wait(3)
            resident_job = pool.submit(f.run, duration=8, work='resident', session=owner)
            # The resident must be able to finish while it still holds the GPU lock.
            windows = resident_job.result(timeout=2)
        assert waiter.result(timeout=3) == windows
    assert f.state.encodes == [0, 0]


def test_local_resident_serves_two_clients_reuses_process_and_exits_when_idle(tmp_path):
    import time
    from scripts import lighthouse_resident as resident

    helper = tmp_path / 'server.py'
    helper.write_text(
        'import os, sys\nfrom pathlib import Path\n'
        f'sys.path.insert(0, {str(Path(worker.__file__).parent)!r})\n'
        'from lighthouse_resident import serve\n'
        'serve(Path(sys.argv[1]), 0.5, lambda data, verify: [os.getpid(), data["query"]])\n',
        encoding='utf8')
    directory = tmp_path / 'resident'
    command = [sys.executable, str(helper), str(directory)]
    first = resident.request(directory, command, {'query': 'alpha'})
    second = resident.request(directory, command, {'query': 'beta'})
    deadline = time.monotonic() + 5
    while resident._held(directory / 'server.lock') and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not resident._held(directory / 'server.lock')
    third = resident.request(directory, command, {'query': 'gamma'})
    assert [first[1], second[1], third[1]] == ['alpha', 'beta', 'gamma']
    assert first[0] == second[0] and first[0] != third[0]


def test_suspended_resident_checks_live_mailbox_before_deciding_it_is_idle(tmp_path, monkeypatch):
    """A slow reader and a queued request must survive polling gaps longer than idle."""
    from scripts import lighthouse_resident as resident

    inbox, outbox = tmp_path / 'request.json', tmp_path / 'response.json'
    clock = [0.0]
    calls = []
    client = resident.FileLock(str(tmp_path / 'client.lock'))

    def publish(q):
        resident._write(inbox, {'id': q, 'data': {'query': q}})

    def consume(q):
        assert resident._read(outbox) == {'id': q, 'result': q}
        inbox.unlink()
        outbox.unlink()

    def poll(_seconds):
        clock[0] += 1.0
        if clock[0] == 1:
            # The owner still holds the request while reading its response.
            assert outbox.exists() and client.is_locked
        elif clock[0] == 2:
            consume('alpha')
            client.release()
            client.acquire()
            publish('beta')
        elif clock[0] == 3:
            consume('beta')
            client.release()
        assert clock[0] <= 5, "idle worker did not exit"

    def handle(data, verify):
        verify()
        calls.append(data['query'])
        return data['query']

    monkeypatch.setattr(resident, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(resident, 'sleep', poll)
    with client:
        publish('alpha')
        resident.serve(tmp_path, 0.5, handle)
    assert calls == ['alpha', 'beta']
    assert not resident._held(tmp_path / 'server.lock')


def test_resident_retires_if_request_owner_dies_before_reading_reply(tmp_path, monkeypatch):
    from scripts import lighthouse_resident as resident

    client = resident.FileLock(str(tmp_path / 'client.lock'))
    ticks = []

    def poll(seconds):
        ticks.append(seconds)
        client.release()
        assert len(ticks) < 6

    monkeypatch.setattr(resident, 'sleep', poll)
    monkeypatch.setattr(resident, 'monotonic', lambda: float(len(ticks)))
    with client:
        resident._write(tmp_path / 'request.json', {'id': 'abandoned', 'data': {}})
        resident.serve(tmp_path, 0.5, lambda *args: 'ready')
    assert resident._read(tmp_path / 'response.json')['result'] == 'ready'
    assert not resident._held(tmp_path / 'server.lock')


def test_client_publishing_over_orphan_does_not_claim_its_lease(tmp_path, monkeypatch):
    from scripts import lighthouse_resident as resident

    inbox, outbox = tmp_path / "request.json", tmp_path / "response.json"
    write = resident._write
    write(inbox, {"id": "old", "data": {"query": "orphan"}})

    def inspect_publication(path, document):
        assert path == inbox and resident._read(inbox)["id"] == "old"
        assert not resident._held(tmp_path / "client.lock")
        write(path, document)
        write(outbox, {"id": document["id"], "result": "new"})

    monkeypatch.setattr(resident, "_write", inspect_publication)
    assert resident.request(tmp_path, [], {"query": "second"}) == "new"
    assert not inbox.exists() and not outbox.exists()


def test_cached_lighthouse_chunks_stop_predicting_after_client_loss(inference):
    f = inference
    f.run()
    f.state.queries.clear()

    def owner():
        if f.state.queries:
            raise RuntimeError("client closed")

    with worker.ModelSession() as session, pytest.raises(RuntimeError, match="client closed"):
        f.run("other", session=session, verify_client=owner)
    assert f.state.queries == [("other", 0)]
    assert f.state.encodes == [0, 110]


def test_resident_recovers_once_when_a_process_dies_mid_request(tmp_path):
    from scripts import lighthouse_resident as resident

    helper = tmp_path / 'crash-once.py'
    helper.write_text(
        'import os, sys\nfrom pathlib import Path\n'
        f'sys.path.insert(0, {str(Path(worker.__file__).parent)!r})\n'
        'from lighthouse_resident import serve\n'
        'root=Path(sys.argv[1])\n'
        'def handler(data, verify):\n'
        '    if not (root/"retried").exists():\n'
        '        (root/"retried").touch()\n'
        '        os._exit(19)\n'
        '    verify()\n'
        '    return [data["query"]]\n'
        'serve(root, 0.5, handler)\n', encoding='utf8')
    root = tmp_path / 'mailbox'
    assert resident.request(root, [sys.executable, str(helper), str(root)], {'query': 'walk'}) == ['walk']


def test_atomic_publication_waits_for_a_windows_reader_to_close(tmp_path, monkeypatch):
    from scripts import lighthouse_resident as resident

    destination = tmp_path / 'proposals.json'
    destination.write_bytes(b'previous')
    replace = os.replace
    attempts = []

    def briefly_held(temporary, path):
        if not attempts:
            attempts.append(path)
            raise PermissionError('open reader temporarily denies replacement')
        replace(temporary, path)

    monkeypatch.setattr(os, 'replace', briefly_held)
    with resident.atomic_file(destination) as output:
        output.write(b'new')
    assert destination.read_bytes() == b'new'
    assert set(tmp_path.iterdir()) == {destination}


@pytest.mark.parametrize("disappears", [True, False])
def test_mailbox_read_retries_windows_sharing_violation(tmp_path, monkeypatch, disappears):
    from scripts import lighthouse_resident as resident

    inbox = tmp_path / "request.json"
    resident._write(inbox, {"id": "message"})
    read = Path.read_bytes
    attempts = []

    def busy_once(path):
        if path == inbox and not attempts:
            attempts.append(path)
            if disappears:
                inbox.unlink()
            raise PermissionError("concurrent Windows deletion")
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", busy_once)
    assert resident._read(inbox) == ({} if disappears else {"id": "message"})
    assert attempts == [inbox]
