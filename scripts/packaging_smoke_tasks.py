import os
import sys
import json
import time
import hashlib
import tempfile
from pathlib import Path

assert getattr(sys, 'frozen', False)
run = Path(os.environ['RELEASE_SMOKE_ROOT']).resolve()
run.mkdir(parents=True, exist_ok=True)
import runpy
helpers = runpy.run_path(str(Path(sys._MEIPASS) / 'scripts/demo_task_tools.py'))
_start_controlled_stubs = helpers['_start_controlled_stubs']
_demo_config = helpers['_demo_config']
_drain_worker = helpers['_drain_worker']
source = helpers['_create_synthetic_video'](run / 'synthetic.mp4')
before = source.stat()
db = run / 'task_state.db'
os.environ.update({
    'GIFAGENT_TASK_DB': str(db),
    'GIFAGENT_LIBRARY_DB': str(run / 'library.db'),
    'GIFAGENT_LIBRARY_INGEST': '0',
    'OPENAI_API_KEY': 'isolated-smoke-placeholder',
    'DEMO_LLM_API_KEY': 'isolated-smoke-placeholder',
})
print(f'RUN_ROOT={run}', flush=True)
from app.agent.tool_context import ToolContext
from app.agent.task_tools import build_task_tools
from app.task_engine.execution_models import AccessContext, ScopeSnapshot, SubmissionContext
from app.task_engine.execution_scopes import register_scope
from app.task_engine.repository import TaskRepository
from app.task_engine.schema import connect_task_db
import app.task_engine.orchestrator as orch
from PIL import Image

orch.request_background_sync = lambda: None
vlm, llm, vlm_url, llm_url = _start_controlled_stubs()
# Consume HTTP request bodies before replying so localhost test endpoints do
# not reset sockets with unread image payloads on Windows.
for stub in (vlm, llm):
    handler = stub._server.RequestHandlerClass
    original = handler._handle
    def handle_drained(self, original=original):
        self.rfile.read(int(self.headers.get('Content-Length', '0')))
        return original(self)
    handler._handle = handle_drained
started_at = time.monotonic()
try:
    cfg = _demo_config(run / 'work', run / 'exports', vlm_url, llm_url)
    cfg['adaptive'].update({
        'sampling_mode': 'timed', 'ranking_mode': 'base',
        'sample_interval': 2, 'max_output': 1,
        'gif_fps': 25, 'gif_max_width': 480,
        'max_duration': 4, 'min_duration': 2.0,
        'refine_threshold': 1.0, 'action_guard_enabled': False,
        'transition_guard_enabled': False,
        'action_preferred_min_duration_s': 2, 'action_preferred_max_duration_s': 4,
    })
    repo = TaskRepository(connect_task_db(db))
    register_scope(repo, ScopeSnapshot(
        namespace='friends-smoke', scope_id='episode', scope_revision=1,
        directory=str(source.parent), video_paths=(str(source),),
        extensions=('.mp4',), base_config=cfg, max_output_per_video=1,
    ))
    repo.conn.close()
    access = AccessContext(namespace='friends-smoke', allowed_scope_ids=frozenset({'episode'}))
    def context(_):
        return ToolContext(access=access, submission=SubmissionContext(access=access, request_key='smoke-one'))
    tools = {t.name: t for t in build_task_tools(lambda: connect_task_db(db), context)}
    clip = tools['extract_clip'].invoke({
        'scope_id': 'episode', 'video': source.name, 'start_s': 1, 'end_s': 3,
    })
    assert clip['status'] == 'ok', clip
    assert clip['data']['quality'] == 80
    with Image.open(clip['data']['file_path']) as animation:
        # Synthetic source is 10 fps and the requested window is two seconds.
        assert animation.format == 'WEBP' and animation.n_frames == 20
        animation.seek(animation.n_frames - 1)
        animation.load()
    print('Verified default animated WebP, quality 80', flush=True)
    submitted = tools['start_collection'].invoke({'scope_id': 'episode'})
    print('SUBMITTED=' + json.dumps(submitted, ensure_ascii=False), flush=True)
    assert submitted['status'] == 'pending', submitted
    job_id = submitted['data']['job_id']
    processed = _drain_worker(db, job_id)
    status = tools['get_job_status'].invoke({'job_id': job_id})
    results = tools['get_job_results'].invoke({'job_id': job_id})
    evidence = {'frozen': True, 'executable': sys.executable, 'source': str(source), 'processed_stage_runs': processed,
                'status': status, 'results': results, 'decoded_webps': [],
                'model_mode': 'controlled localhost responses, no model quality validation'}
    (run / 'evidence.json').write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding='utf-8')
    print('STATUS=' + json.dumps(status, ensure_ascii=False), flush=True)
    print('RESULTS=' + json.dumps(results, ensure_ascii=False), flush=True)
    assert status['data']['job_status'] == 'succeeded', status
    assert results['data']['total'] >= 1, results
    for item in results['data']['items']:
        path = Path(item['file_path'])
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        with Image.open(path) as gif:
            assert path.suffix == '.webp' and gif.format == 'WEBP'
            count = gif.n_frames
            size = gif.size
            duration = 0
            for i in range(count):
                gif.seek(i)
                gif.load()
                assert gif.info['duration'] == 100, 'expected source 10 FPS'
                duration += gif.info['duration']
        assert count > 1
        assert digest == item['sha256'], item
        evidence['decoded_webps'].append({'path': str(path), 'bytes': path.stat().st_size,
            'frames': count, 'size': size, 'duration_ms': duration, 'sha256': digest})
    assert not list((run / 'work' / 'gif_clip').rglob('*.webp')), 'working WebP left after publication'
    assert list((run / 'work' / 'gif_clip').rglob('.stage_result.json'))
    after = source.stat()
    evidence['source_size_mtime_unchanged'] = (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
    assert evidence['source_size_mtime_unchanged']
    evidence['elapsed_seconds'] = round(time.monotonic() - started_at, 2)
    (run / 'evidence.json').write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding='utf-8')
    print('VERIFIED=' + json.dumps(evidence['decoded_webps'], ensure_ascii=False), flush=True)
    print(f"ELAPSED={evidence['elapsed_seconds']}", flush=True)
finally:
    vlm.stop()
    llm.stop()
