"""ARCH-GRAPH-019 regression tests: build_graph phases, dead code, telemetry."""

from __future__ import annotations

import copy
from pathlib import Path
from unittest.mock import patch

import batho.modules.graph.builder.codegraph as cg
from batho.core.config import (
    ConfigRootNotSetError,
    get_active_root,
    get_config_cached,
    set_active_root,
)
from batho.core.schemas import EntityType


def _set_root(root: Path):
    try:
        previous = get_active_root()
    except ConfigRootNotSetError:
        previous = None
    set_active_root(root)
    return previous


def test_arch_graph_019_empty_file_list_means_empty_input(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "main.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    previous = _set_root(root)
    indexer = cg.CodeGraphIndexer(cache_path=str(tmp_path / "cache"), root=str(root))
    try:
        graph = indexer.build_graph(
            root=str(root),
            max_workers=1,
            ast_cache_enabled=False,
            file_list=[],
        )
        assert indexer.build_stats["files_candidates"] == 0
        assert indexer.build_stats["files_parsed"] == 0
        assert len(graph.entities) == 0
    finally:
        indexer.close()
        set_active_root(previous)


def test_arch_graph_019_rules_disabled_telemetry_is_false(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "main.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    previous = _set_root(root)
    cfg = copy.deepcopy(get_config_cached())
    cfg.setdefault("rules", {})["enabled"] = False
    indexer = cg.CodeGraphIndexer(cache_path=str(tmp_path / "cache"), root=str(root))
    try:
        with patch.object(cg, "resolve_runtime_config", return_value=cfg):
            indexer.build_graph(root=str(root), max_workers=1, ast_cache_enabled=False)
        assert indexer.build_stats["rules_enabled"] is False
        assert indexer.build_stats["rules"]["enabled"] is False
        assert indexer.build_stats["rules"]["rule_stats_payload"] is None
    finally:
        indexer.close()
        set_active_root(previous)


def test_arch_graph_019_files_cached_counts_cache_hits(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "main.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    previous = _set_root(root)
    cache_dir = tmp_path / "ast-cache"
    indexer = cg.CodeGraphIndexer(
        cache_path=str(tmp_path / "bundle"),
        root=str(root),
        ast_cache_dir=str(cache_dir),
    )
    try:
        first = indexer.build_graph(
            root=str(root), max_workers=1, ast_cache_enabled=True
        )
        assert first is not None
        assert indexer.build_stats["files_cached"] == 0
        second = indexer.build_graph(
            root=str(root), max_workers=1, ast_cache_enabled=True
        )
        assert second is not None
        assert indexer.build_stats["files_cached"] >= 1
    finally:
        indexer.close()
        set_active_root(previous)


def test_arch_graph_019_dead_helpers_and_duplicate_resolution_removed() -> None:
    assert not hasattr(cg.CodeGraphIndexer, "_merge_security_audits")
    source = Path(cg.__file__).read_text(encoding="utf-8")
    assert "def _materialize_graph" not in source


def test_arch_graph_019_build_phases_exist_and_are_small() -> None:
    import ast
    import inspect
    import textwrap

    source = inspect.getsource(cg.CodeGraphIndexer.build_graph)
    assert len(source.splitlines()) <= 260, len(source.splitlines())
    tree = ast.parse(textwrap.dedent(source))
    nested = [
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in ("_materialize_graph",)
    ]
    assert not nested
    phase_methods = [
        name
        for name in dir(cg.CodeGraphIndexer)
        if name.startswith("_build_") and callable(getattr(cg.CodeGraphIndexer, name))
    ]
    assert len(phase_methods) >= 4, phase_methods


def test_arch_graph_019_build_stats_entity_type_counts_preserved(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "main.py").write_text(
        "class C:\n    pass\n\n\ndef f():\n    return 1\n", encoding="utf-8"
    )
    previous = _set_root(root)
    indexer = cg.CodeGraphIndexer(cache_path=str(tmp_path / "cache"), root=str(root))
    try:
        graph = indexer.build_graph(
            root=str(root), max_workers=1, ast_cache_enabled=False
        )
        assert indexer.build_stats["entity_count"] == len(graph.entities)
        assert graph.entity_ids_by_type(EntityType.CLASS)
        assert graph.entity_ids_by_type(EntityType.FUNCTION)
    finally:
        indexer.close()
        set_active_root(previous)
