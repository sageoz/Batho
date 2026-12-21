"""ARCH-GRAPH-017 regression tests: lazy stub resolution contract."""

from __future__ import annotations

from pathlib import Path

from batho.core.config import set_active_root
from batho.modules.extraction.scope_manager import ScopeManager
from batho.modules.graph.builder.codegraph import CodeGraphIndexer


def _write_repo(root: Path) -> None:
    (root / "utils.py").write_text("def helper():\n    return 1\n")
    (root / "main.py").write_text(
        "import totally_external_pkg\n"
        "from utils import helper\n"
        "def main():\n"
        "    helper()\n"
        "    return totally_external_pkg.x\n"
    )


def _pending_stubs(graph):
    return [
        e
        for e in graph.entities.values()
        if e.is_contextual_stub
        and e.metadata.get("stub_resolution_state") not in ("resolved", "pruned")
    ]


def test_arch_graph_017_arrow_lazy_forced_eager_and_never_breaks_compaction(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path.resolve()
    set_active_root(root)
    _write_repo(root)
    indexer = CodeGraphIndexer(
        cache_path=str(tmp_path / ".batho"),
        root=str(root),
        ast_cache_dir=str(tmp_path / ".ast"),
    )
    warnings: list[tuple[str, dict]] = []
    original_warning = indexer.logger.warning

    def _capture(event: str, **kwargs):
        warnings.append((event, kwargs))
        return original_warning(event, **kwargs)

    monkeypatch.setattr(indexer.logger, "warning", _capture)
    graph = indexer.build_graph(
        root=str(root),
        max_workers=1,
        ast_cache_enabled=False,
        graph_backend="arrow",
        lazy_stub_resolution=True,
        skip_orphan_pruning=True,
    )
    try:
        assert indexer.build_stats["lazy_stub_resolution"] is False
        assert any(
            event == "lazy_stub_resolution_unsupported_backend"
            for event, _ in warnings
        )
        assert getattr(graph, "_compacted", False) is True

        resolved, pending = indexer.resolve_contextual_stubs(
            graph, ScopeManager(), lazy=True
        )
        assert resolved == 0
        assert pending >= 0
        assert any(
            event == "stub_resolution_skipped_compacted_graph"
            for event, _ in warnings
        )

        stubs = _pending_stubs(graph)
        if stubs:
            result = indexer.resolve_stub_on_demand(
                stubs[0].id, graph, ScopeManager()
            )
            assert result is None
        assert any(
            event == "stub_resolution_skipped_compacted_graph"
            for event, _ in warnings
        )
    finally:
        graph.close()
        indexer.close()


def test_arch_graph_017_in_memory_lazy_still_works(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    set_active_root(root)
    _write_repo(root)
    indexer = CodeGraphIndexer(
        cache_path=str(tmp_path / ".batho"),
        root=str(root),
        ast_cache_dir=str(tmp_path / ".ast"),
    )
    graph = indexer.build_graph(
        root=str(root),
        max_workers=1,
        ast_cache_enabled=False,
        graph_backend="in-memory",
        lazy_stub_resolution=True,
        skip_orphan_pruning=True,
    )
    try:
        assert indexer.build_stats["lazy_stub_resolution"] is True
        pending = _pending_stubs(graph)
        assert pending
        scope_manager = ScopeManager()
        indexer._register_project_symbols(graph, scope_manager, root=root)
        resolved_targets = [
            indexer.resolve_stub_on_demand(stub.id, graph, scope_manager)
            for stub in pending
        ]
        assert any(target is not None for target in resolved_targets)
    finally:
        graph.close()
        indexer.close()
