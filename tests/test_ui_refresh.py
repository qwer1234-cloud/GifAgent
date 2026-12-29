"""Exercise the actual task buttons and review queue without starting a server."""

import gradio as gr
import pytest

from app.ui.tabs import control, review


@pytest.mark.parametrize("offline", [False, True])
def test_task_actions_refresh_once_and_keep_their_message(monkeypatch, offline):
    calls = []
    jobs = [{"job_id": "abc", "status": "pending", "video_count": 1}]

    def request(method, path, **kwargs):
        calls.append((method, path))
        if method == "POST":
            return {"job_id": "abc"}
        if offline:
            return {"error": "unavailable"}
        return jobs if path.endswith("/jobs") else [{"kind": "job.created"}]

    client = control.GifAgentApiClient()
    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(control, "_legacy_read_status", lambda: {
        "pid": None, "running": False, "completed": 2, "failed": 1, "total": 3,
    })
    with gr.Blocks() as demo:
        components = control.build_control_tab(client)

    def click(button, *args):
        target = (components[button]._id, "click")
        return next(f.fn for f in demo.fns.values() if target in f.targets)(*args)

    refreshed = click("refresh_btn")
    rows, summary, events, state = refreshed
    if offline:
        assert rows == [["", "legacy", "stopped", "2", "", "", ""]]
        assert "Completed: 2 | Failed: 1 | Total: 3" in summary
        assert events == "[legacy] PID: N/A, running: False"
        assert state == []
    else:
        assert rows == [["abc", "", "pending", "1", "0", "0", ""]]
        assert "Total: 1 | Active: 1 | Pending: 1" in summary
        assert events == "[] job.created"
        assert state == jobs

    for button, args, suffix, prefix in [
        ("start_btn", ("/videos", 1, ".mp4", "timed", "base"), "", "Created job abc"),
        ("cancel_btn", (" abc ",), "/abc/cancel", "Cancellation requested for job abc"),
        ("retry_btn", (" abc ",), "/abc/retry", "Retry requested for job abc"),
    ]:
        calls.clear()
        result = click(button, *args)
        assert result[0].startswith(prefix)
        assert result[1:] == refreshed
        assert calls == [
            ("POST", "/api/tasks/jobs" + suffix),
            ("GET", "/api/tasks/jobs"),
            ("GET", "/api/tasks/events"),
        ]


@pytest.mark.parametrize("items", [[], [{"candidate_id": "B"}], [None]])
def test_stale_review_queue_reloads_and_stays_on_folder_on_error(items):
    calls = []

    def load_page(page, *, filter_status, folder):
        calls.append((page, filter_status, folder))
        return [], "Error: API unavailable", gr.update(), []

    result = review.rate_and_advance(
        "A", "like", "", "A.gif", 3, "candidate", "folder", "root", [], items,
        _submit_action=lambda *_: "Rated: liked",
        _load_page=load_page,
        _load_folders=lambda *_: pytest.fail("A failed page load cannot advance folders"),
    )
    assert calls == [(0, "candidate", "folder")]
    assert result[2] == "Error: API unavailable"
    assert result[4:9] == ([], "", "", None, "")
    assert result[9]["value"] == "folder"
    assert result[11] is None
