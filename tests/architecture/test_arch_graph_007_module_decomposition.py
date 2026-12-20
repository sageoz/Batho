"""ARCH-GRAPH-007 structural gate: cohesive graph builder decomposition."""

from __future__ import annotations

import ast
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BUILDER = _REPO_ROOT / "batho" / "modules" / "graph" / "builder"

_MAX_LOC = 800


def _loc(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def test_arch_graph_007_codegraph_module_is_decomposed() -> None:
    codegraph = _BUILDER / "codegraph.py"
    assert _loc(codegraph) <= _MAX_LOC, (
        f"codegraph.py is {_loc(codegraph)} LOC; expected <= {_MAX_LOC}"
    )
    for name in (
        "memory_graph.py",
        "updater.py",
        "postprocess.py",
        "indexing.py",
        "build_context.py",
        "build_phases.py",
        "build_finalize.py",
    ):
        path = _BUILDER / name
        assert path.exists(), f"missing decomposed module {name}"
        assert _loc(path) <= _MAX_LOC, f"{name} is {_loc(path)} LOC"


def test_arch_graph_007_resolution_package_modules_are_bounded() -> None:
    resolution = _BUILDER / "resolution"
    assert resolution.is_dir(), "missing builder/resolution package"
    modules = sorted(resolution.glob("*.py"))
    assert len(modules) >= 5, [m.name for m in modules]
    for path in modules:
        assert _loc(path) <= _MAX_LOC, f"{path.name} is {_loc(path)} LOC"


def test_arch_graph_007_arrow_graph_modules_are_bounded() -> None:
    for name in (
        "arrow_graph.py",
        "arrow_schema.py",
        "arrow_staging.py",
        "arrow_views.py",
        "arrow_compact.py",
        "arrow_query.py",
    ):
        path = _BUILDER / name
        assert path.exists(), f"missing arrow module {name}"
        assert _loc(path) <= _MAX_LOC, f"{name} is {_loc(path)} LOC"


def test_arch_graph_007_codegraph_indexer_is_orchestration_only() -> None:
    source = (_BUILDER / "codegraph.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    cls = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "CodeGraphIndexer"
    )
    method_names = {
        node.name
        for node in cls.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    # Storage/resolution owners moved out; orchestration + registration stay.
    assert "resolve_contextual_stubs" not in method_names
    assert "resolve_stub_on_demand" not in method_names
    assert "_infer_variable_type_with_source" not in method_names
    assert "prune_orphan_nodes" not in method_names
    assert "build_graph" in method_names


def test_arch_graph_007_public_and_private_compat_reexports() -> None:
    from batho.modules.graph.builder import codegraph

    for name in (
        "CodeGraphIndexer",
        "InMemoryGraph",
        "IncrementalGraphUpdater",
        "merge_external_scope",
        "_RESOLUTION_CONFIDENCE",
        "_PRUNABLE_METHOD_NAMES",
        "_materialize_external_symbols",
        "_pick_type_ident",
        "_signature_param_map",
        "_external_qualified_name",
    ):
        assert hasattr(codegraph, name), f"codegraph lost re-export {name}"
