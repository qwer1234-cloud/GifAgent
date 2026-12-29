"""UI tests for the Quality Lab tab (Phase 2 Task 6).

Verifies that the Lab tab builds without errors and the promotion-related
UI components require explicit confirmation.
"""
from __future__ import annotations

import pytest


class TestLabTabBuilds:
    """The Lab tab Gradio block builds without errors."""

    def test_build_lab_tab_returns_components(self):
        """``build_lab_tab`` returns a dict of components."""
        gr = pytest.importorskip("gradio")
        from app.ui.tabs.lab import build_lab_tab
        with gr.Blocks():
            elements = build_lab_tab()
        assert isinstance(elements["runs_table"], gr.Dataframe)

    def test_module_imports_cleanly(self):
        """The lab module imports without errors."""
        import app.ui.tabs.lab as lab_module
        assert hasattr(lab_module, "build_lab_tab")
        assert lab_module.API_BASE == "http://127.0.0.1:8000"


class TestLabPromotionUI:
    """Promotion UI elements require explicit confirmation."""

    @pytest.mark.parametrize("config_id, confirmation", [("", "test"), ("test", ""), ("a", "b")])
    def test_promote_requires_confirmation(self, monkeypatch, config_id, confirmation):
        from app.ui.tabs import lab
        monkeypatch.setattr(lab, "_api_post", lambda *a, **kw: pytest.fail("unconfirmed promotion"))
        assert lab._do_promote(config_id, confirmation).startswith("Error:")

    def test_matching_confirmation_reaches_the_server_gate(self, monkeypatch):
        from app.ui.tabs import lab
        requests = []

        def post(path, json_data):
            requests.append((path, json_data))
            return {"error": "qualification failed"}

        monkeypatch.setattr(lab, "_api_post", post)
        assert lab._do_promote(" abc ", "abc") == "Error: qualification failed"
        assert requests == [("/api/quality/champions/abc/promote", {"confirmation": "abc"})]

    def test_unavailable_api_does_not_mean_no_champion(self, monkeypatch):
        from app.ui.tabs import lab
        monkeypatch.setattr(lab, "_api_get", lambda path: {"error": "connection failed"})
        assert lab._refresh_champion() == {"error": "connection failed"}


class TestLabAPIWiring:
    """The tab's API helper functions work correctly."""

    def test_api_get_returns_error_on_connection_fail(self):
        """``_api_get`` returns an error dict when the server is unreachable."""
        from app.ui.tabs.lab import _api_get
        # Point to a port where nothing is listening
        import app.ui.tabs.lab as lab_module
        original_base = lab_module.API_BASE
        lab_module.API_BASE = "http://127.0.0.1:1"
        try:
            result = _api_get("/api/quality/runs")
            assert isinstance(result, dict)
            assert "error" in result
        finally:
            lab_module.API_BASE = original_base

    def test_api_post_returns_error_on_connection_fail(self):
        """``_api_post`` returns an error dict when the server is unreachable."""
        from app.ui.tabs.lab import _api_post
        import app.ui.tabs.lab as lab_module
        original_base = lab_module.API_BASE
        lab_module.API_BASE = "http://127.0.0.1:1"
        try:
            result = _api_post("/api/quality/champions/cfg/promote", {"confirmation": "cfg"})
            assert isinstance(result, dict)
            assert "error" in result
        finally:
            lab_module.API_BASE = original_base
