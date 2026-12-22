"""ARCH-GRAPH-009 regression tests: graph/factory contract hygiene."""

from __future__ import annotations

import ast
from pathlib import Path

from tests.support.paths import REPO_ROOT

from batho.core.schemas import Entity, EntityType
from batho.modules.graph.builder import factory
from batho.modules.graph.builder.codegraph import CodeGraphIndexer, InMemoryGraph

_REPO_ROOT = REPO_ROOT
_BUILDER = _REPO_ROOT / "batho" / "modules" / "graph" / "builder"


def test_dead_helpers_and_header_removed() -> None:
    assert not hasattr(InMemoryGraph, "_remove_entity_indexes")
    assert not hasattr(CodeGraphIndexer, "_merge_security_audits")
    source = (_BUILDER / "codegraph.py").read_text(encoding="utf-8")
    assert "backend/context/codegraph.py" not in source
    assert "Markdown-based memory model" not in source


def test_factory_constants_and_logger_hygiene() -> None:
    assert not hasattr(factory, "LOGGER")
    annotations = factory.__annotations__
    assert "VALID_BACKENDS" in annotations
    assert "AVG_ENTITIES_PER_FILE" in annotations


def test_symbol_info_uses_uppercase_type_names(tmp_path: Path) -> None:
    indexer = CodeGraphIndexer(cache_path=str(tmp_path / "cache"), root=str(tmp_path))
    try:
        graph = InMemoryGraph()
        cls = Entity(
            type=EntityType.CLASS,
            name="Widget",
            file="widget.py",
            start_line=1,
            end_line=10,
            id_override="batho test pkg 1.0.0 widget/Widget#",
        )
        method = Entity(
            type=EntityType.METHOD,
            name="Widget.run_[abc123]",
            file="widget.py",
            start_line=3,
            end_line=5,
            parent_id=cls.id,
            id_override="batho test pkg 1.0.0 widget/Widget#run_[abc123]().",
        )
        caller = Entity(
            type=EntityType.METHOD,
            name="Widget.go",
            file="widget.py",
            start_line=6,
            end_line=8,
            parent_id=cls.id,
            id_override="batho test pkg 1.0.0 widget/Widget#go().",
        )
        stub = Entity(
            type=EntityType.EXTERNAL_SYMBOL,
            name="self.run",
            file=str(tmp_path / "widget.py"),
            start_line=7,
            end_line=7,
            id_override="unresolved:widget.py::self.run",
            metadata={
                "reference_type": "calls",
                "resolution_reason": "contextual_stub",
                "stub_resolution_state": "pending",
                "caller_scope": caller.id,
                "target_name": "self.run",
                "receiver_var": "self",
            },
        )
        for ent in (cls, method, caller, stub):
            graph.add_entity(ent)
        from batho.modules.extraction.scope_manager import ScopeManager

        info, strategy = indexer._resolve_single_stub(stub, graph, ScopeManager())
        assert info is not None, strategy
        assert strategy == "enclosing_class_method"
        assert info.symbol_type == "METHOD"
    finally:
        indexer.close()


def test_no_legacy_typing_imports_in_builder_core() -> None:
    legacy = {"Optional", "Dict", "List", "Tuple", "Set"}
    for name in ("codegraph.py", "factory.py", "memory_graph.py", "updater.py"):
        path = _BUILDER / name
        if not path.exists():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "typing":
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.Name) and node.id in legacy:
                raise AssertionError(
                    f"{name}:{node.lineno}: legacy typing name {node.id}"
                )
        assert not (
            imported & legacy
        ), f"{name} imports legacy typing: {imported & legacy}"
