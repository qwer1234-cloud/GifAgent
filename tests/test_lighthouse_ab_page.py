from __future__ import annotations

import ast
from pathlib import Path


def test_experiment_pages_share_the_blind_review_ui() -> None:
    source_path = Path(__file__).parents[1] / "app" / "ui" / "lighthouse_ab_page.py"
    source = source_path.read_text(encoding="utf-8")
    module = ast.parse(source)

    route_definitions = [
        node for node in module.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    route_decorators = [
        decorator
        for function in route_definitions
        for decorator in function.decorator_list
        if isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and isinstance(decorator.func.value, ast.Name)
        and decorator.func.value.id == "router"
    ]

    assert len(route_definitions) == 1
    assert {ast.literal_eval(route.args[0]) for route in route_decorators} == {
        "/lighthouse-ab", "/moviepy-ab", "/favorite-rank-ab", "/local-motion-ab"}
    assert all(route.func.attr == "get" for route in route_decorators)
    assert "APIRouter" in source
    assert "lighthouse-ab/sessions" in source
    assert "A 共同基础点 + 确定性时间补点" in source
    assert "B 共同基础点 + Lighthouse 提案补点" in source
    assert 'min="2" max="128" value="24"' in source
    assert 'value="6"' in source
    assert 'moviepyPage ? "moviepy_loop_v2" : "additive_v2"' in source
    assert "replacement_v1" in source
    assert "extra_a_count" in source
    assert "state?.sampling || state?.summary?.sampling" in source
    assert "sessionOptionLabel(session)" in source
    assert "counts.extra_a_count ?? \"?\"" in source
    assert "state?.status === \"running\"" in source
    assert 'session.protocol === "additive_v2"' in source
    assert 'session.extra_budget' in source
    assert 'elements.budget.value = 48' in source
    assert "JSON.stringify(summary" not in source
