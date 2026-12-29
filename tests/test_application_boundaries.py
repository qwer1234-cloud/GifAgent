"""Guard explicit module dependencies, including imports inside functions."""
import ast
from graphlib import TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path

import pytest


class _Imports(ast.NodeVisitor):
    def __init__(self, package, modules):
        self.package = package
        self.modules = modules
        self.targets = set()

    def visit_If(self, node):
        if ast.unparse(node.test) in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}:
            for statement in node.orelse:
                self.visit(statement)
        else:
            self.generic_visit(node)

    def visit_Import(self, node):
        self.targets.update(alias.name for alias in node.names)

    def visit_ImportFrom(self, node):
        base = resolve_name("." * node.level + (node.module or ""), self.package)
        for alias in node.names:
            child = f"{base}.{alias.name}"
            self.targets.add(child if child in self.modules else base)


@pytest.fixture(scope="module")
def imports():
    root = Path(__file__).resolve().parents[1]
    modules = {
        ".".join(path.relative_to(root).with_suffix("").parts).removesuffix(".__init__"): path
        for path in (root / "app").rglob("*.py")
    }
    graph = {}
    for name, path in modules.items():
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        visitor = _Imports(package, modules)
        visitor.visit(ast.parse(path.read_bytes(), filename=str(path)))
        graph[name] = (visitor.targets & modules.keys()) - {name}
    return graph


def test_app_imports_are_acyclic(imports):
    # CycleError reports the path through the modules involved.
    TopologicalSorter(imports).prepare()


def test_extraction_does_not_import_the_experiment_runner(imports):
    violations = [
        (name, target)
        for name, targets in imports.items()
        if name.startswith(("app.pipeline.", "app.task_engine.")) or name in {"app.pipeline", "app.task_engine"}
        for target in targets
        if target == "app.quality_lab" or target.startswith("app.quality_lab.")
    ]
    assert not violations


def test_agent_memory_never_enters_automatic_export_or_feedback_writes(imports):
    # The ranking kernel is shared between a controlled offline study and
    # read-only preview. Do not couple it to clip generation or SQL writes.
    for module, targets in imports.items():
        if module.startswith(("app.pipeline.", "app.task_engine.")):
            assert not any(t.startswith(("app.agent", "app.services.agent_memory")) for t in targets), module
        if module.startswith("app.services.agent_memory"):
            assert not targets.intersection({
                "app.services.preference_events", "app.services.preference_memory", "app.services.favorites",
                "app.services.learning_jobs", "app.services.library_ingest", "app.pipeline.ranking",
            }), module
    assert imports["app.services.agent_memory.ranking"] <= {
        "app.services.agent_memory", "app.services.preference_types",
    }


def test_business_code_stays_reusable_without_the_desktop_or_api(imports):
    business = ("app.services.", "app.pipeline.", "app.quality_moe.", "app.task_engine.")
    presentation = ("app.ui.", "app.routers.", "app.main.")
    errors = [
        f"{module} -> {target}"
        for module, targets in imports.items()
        if (module + ".").startswith(business)
        for target in targets
        if (target + ".").startswith(presentation)
    ]
    assert not errors, (
        "Move shared logic to a service or pass a callback from the UI/router. "
        "Jobs must also run without the presentation layer.\n" + "\n".join(sorted(errors))
    )


def test_memory_indexer_and_services_are_independent_of_local_studies():
    root = Path(__file__).resolve().parents[1]
    files = [root / "scripts/agent_memory.py", *(root / "app/services/agent_memory").glob("*.py")]
    for path in files:
        package = ".".join(path.parent.relative_to(root).parts)
        visitor = _Imports(package, {"scripts.experiments"})
        visitor.visit(ast.parse(path.read_bytes(), filename=str(path)))
        assert not any((t + ".").startswith("scripts.experiments.") for t in visitor.targets), path


def test_historical_script_imports_refer_to_the_same_implementations():
    from app.pipeline import stage_io, stage_manifests
    from app.quality_lab import favorite_ranking, favorite_verdict

    for name in (
        "_MANIFEST_NAME", "_PREV_STAGE", "_hash_artifact_id", "_load_input_manifest",
        "_load_manifest", "_make_artifact", "_read_upstream_manifest", "_save_manifest",
    ):
        assert getattr(stage_io, name) is getattr(stage_manifests, name)
    assert favorite_ranking.RankingVerdict is favorite_verdict.RankingVerdict
    assert favorite_ranking.ranking_verdict is favorite_verdict.ranking_verdict
    assert favorite_ranking.PROTOCOL == favorite_verdict.PROTOCOL
