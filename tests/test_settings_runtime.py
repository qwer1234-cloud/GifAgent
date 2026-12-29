"""The two visible configuration editors must operate on the same saved settings."""
import httpx
import pytest
import yaml

from app import config
from app.ui import legacy_candidate_review as legacy
from app.ui.tabs import settings


@pytest.fixture(params=[settings, legacy], ids=["workbench", "legacy"])
def editor(tmp_path, monkeypatch, request):
    path = tmp_path / "models.yaml"
    path.write_text("llm:\n  provider: ollama\n  model: saved\n  base_url: http://fixture\n"
                    "adaptive:\n  max_duration: 20\nother: untouched\n", encoding="utf-8")
    monkeypatch.setattr(request.param, "CONFIG_FILE", str(path))
    monkeypatch.setattr(config, "_config", {"llm": {"model": "other-task"}})
    return request.param, path


def test_ping_checks_get_then_saved_provider_without_changing_running_job(editor, monkeypatch):
    ui, _ = editor
    calls = []

    def get(url, **kwargs):
        calls.append(("GET", url))
        return httpx.Response(200, json={"media_count": 0})

    def post(url, **kwargs):
        calls.append(("POST", url, kwargs["json"]["model"]))
        return httpx.Response(200, request=httpx.Request("POST", url), json={"response": "OK"})

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(httpx, "post", post)
    result = ui.test_llm_connection()
    assert result.startswith("OK") and "model=saved" in result
    assert calls == [("GET", ui.API_BASE + "/api/status"), ("POST", "http://fixture/api/generate", "saved")]
    assert config.get("llm.model") == "other-task"


@pytest.mark.parametrize("status", [405, 503])
def test_no_inference_if_api_check_fails(editor, monkeypatch, status):
    ui, _ = editor
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: httpx.Response(status))
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: pytest.fail("unexpected generation"))
    message = ui.test_llm_connection()
    assert "API" in message and str(status) in message


def test_empty_provider_reply_is_not_a_pass(editor, monkeypatch):
    ui, _ = editor
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: httpx.Response(200, json={"media_count": 0}))
    monkeypatch.setattr("app.services.llm_client.generate_llm_text", lambda *a, **kw: " ")
    assert ui.test_llm_connection().startswith("FAIL")


@pytest.mark.parametrize("damaged", ["llm: [broken", "- not-a-mapping", "adaptive: 123", "false"])
def test_never_overwrite_a_damaged_config(editor, damaged):
    ui, path = editor
    llm, vlm, adaptive, pm, raw = ui.load_config()
    path.write_text(damaged, encoding="utf-8")
    status, _ = ui.save_config(*llm, *vlm, *adaptive, *pm, raw)
    assert "配置错误" in status
    assert path.read_text(encoding="utf-8") == damaged


def test_save_preserves_unknown_sections_and_survives_write_failure(editor, monkeypatch):
    ui, path = editor
    llm, vlm, adaptive, pm, raw = ui.load_config()
    llm[1] = "new"
    status, preview = ui.save_config(*llm, *vlm, *adaptive, *pm, raw)
    assert status.startswith("Saved")
    saved = path.read_text(encoding="utf-8")
    assert saved == preview and yaml.safe_load(saved)["other"] == "untouched"
    assert ui.load_config()[0][1] == "new"

    def busy(*args):
        raise PermissionError("locked")

    monkeypatch.setattr("os.replace", busy)
    llm[1] = "lost"
    status, _ = ui.save_config(*llm, *vlm, *adaptive, *pm, preview)
    assert "配置错误" in status
    assert path.read_text(encoding="utf-8") == saved
    assert list(path.parent.iterdir()) == [path]
