import httpx
import pytest


@pytest.mark.parametrize("failure", ["timeout", "http"])
def test_folder_load_failure_does_not_report_zero_or_clear_queue(monkeypatch, failure):
    from app.ui.tabs import review

    previous = [{"folder": "existing", "status_counts": {"candidate": 3}}]

    def get(*args, **kwargs):
        if failure == "timeout":
            raise httpx.ReadTimeout("scan timed out")
        return httpx.Response(503, text="busy")

    monkeypatch.setattr(review.httpx, "get", get)
    result = review.load_folder_choices("exports", previous)
    assert result[0] == {"__type__": "update"}
    assert "Folder error:" in result[1]
    assert result[2] == previous
    assert result[3] is None


def test_folder_scan_resolves_each_database_path_once_per_request(monkeypatch, tmp_path):
    from app.routers import candidates
    from tests.test_candidates_api import _setup_conn, _insert_candidate

    root = tmp_path / "adaptive_test"
    root.mkdir()
    artifact = root / "clip.gif"
    artifact.write_bytes(b"gif")
    conn = _setup_conn()
    _insert_candidate(conn, "clip", artifact_path=str(artifact))
    monkeypatch.setattr(candidates, "get_connection", lambda: conn)
    original = candidates._resolve_artifact_path
    calls = []

    def resolve(value, **kwargs):
        calls.append(value)
        return original(value, **kwargs)

    monkeypatch.setattr(candidates, "_resolve_artifact_path", resolve)
    result = candidates.list_candidate_folders(str(root), "all")
    assert result["folders"][0]["status_counts"] == {"candidate": 1}
    assert calls.count(str(artifact)) == 1
    artifact.unlink()
    result = candidates.list_candidate_folders(str(root), "all")
    assert result["folders"][0]["missing_only"] is True
    assert calls.count(str(artifact)) == 2


def test_auto_advance_keeps_current_folder_when_folder_refresh_fails():
    import gradio as gr
    from app.ui.tabs import review

    previous = [{"folder": "A"}, {"folder": "B"}]
    result = review.rate_and_advance(
        "last", "like", "", "A/last.gif", 0, "candidate", "A", "exports", previous,
        page_items_state=[{"candidate_id": "last", "artifact_path": "A/last.gif"}],
        _submit_action=lambda *_args: "Rated: liked",
        _load_page=lambda *_args, **_kwargs: ([], "Folder: A", gr.update(value=0), []),
        _load_folders=lambda _root: (gr.update(), "Folder error: timed out", [], None),
    )
    assert result[9]["value"] == "A"
    assert result[10] == previous
    assert result[12] is None
    assert "Folder error:" in result[2]
    assert "complete" not in result[6].lower()
