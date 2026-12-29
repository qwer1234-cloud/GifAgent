"""Cross-check literal workbench requests against the assembled FastAPI routes."""
import ast
from pathlib import Path
import re

from app.main import app


def ui_requests(tree):
    methods = {"_api_get": "GET", "_api_post": "POST", "post_review": "POST"}
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or not call.args:
            continue
        name = ast.unparse(call.func)
        if name == "self._request":
            verb, url = call.args[:2]
            method = verb.value
        elif name.startswith("httpx.") and name[6:] in {"get", "post", "put", "patch", "delete"}:
            method, url = name[6:].upper(), call.args[0]
        elif name in methods:
            method, url = methods[name], call.args[0]
        else:
            continue

        # Substitute only path components, never evaluate a user expression.
        parts = url.values if isinstance(url, ast.JoinedStr) else [url]
        path = "".join(part.value if isinstance(part, ast.Constant) else "{}" for part in parts)
        if path.startswith("{}/api/"):
            path = path[2:]
        if path.startswith("/api/"):
            yield call.lineno, method, path.partition("?")[0]


def test_workbench_request_methods_match_registered_routes():
    routes = {re.sub(r"\{[^}]+\}", "{}", path): ops for path, ops in app.openapi()["paths"].items()}
    root = Path(__file__).resolve().parents[1]
    errors = []
    for path in sorted((root / "app/ui").rglob("*.py")):
        for line, verb, route in ui_requests(ast.parse(path.read_bytes())):
            available = routes.get(route, {})
            if verb.lower() not in available:
                expected = ", ".join(sorted(key.upper() for key in available)) or "no registered route"
                errors.append(f"{path.relative_to(root)}:{line} {verb} {route} -> {expected}")
    assert not errors, "Use the mounted FastAPI method and path:\n" + "\n".join(errors)


def test_request_detector_distinguishes_verbs_and_dynamic_segments():
    tree = ast.parse("""
httpx.post(f"{API_BASE}/api/status", timeout=5)
self._request("GET", f"/api/tasks/jobs/{job_id}")
_api_get("/api/quality/runs?limit=5")
post_review(f"{API_BASE}/api/candidates/{candidate.strip()}/feedback", data)
httpx.get("http://127.0.0.1:11434/api/ps")
""")
    assert list(ui_requests(tree)) == [
        (2, "POST", "/api/status"), (3, "GET", "/api/tasks/jobs/{}"),
        (4, "GET", "/api/quality/runs"), (5, "POST", "/api/candidates/{}/feedback"),
    ]
