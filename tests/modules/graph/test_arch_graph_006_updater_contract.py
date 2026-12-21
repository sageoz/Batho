"""ARCH-GRAPH-006 regression tests: single production mutation path contract."""

from __future__ import annotations

from pathlib import Path

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
from batho.modules.graph import validate_graph_consistency as facade_validate
from batho.modules.graph.builder.memory_graph import InMemoryGraph
from batho.modules.graph.builder.updater import (
    IncrementalGraphUpdater,
    validate_graph_consistency,
)
from batho.modules.graph.builder.codegraph import CodeGraphIndexer


def _graph_with_missing_target() -> InMemoryGraph:
    graph = InMemoryGraph()
    graph.add_entity(
        Entity(
            type=EntityType.FUNCTION,
            name="f",
            file="a.py",
            start_line=1,
            end_line=2,
        )
    )
    graph.add_relationship(
        Relationship(
            source_id=next(iter(graph.entities)),
            target_id="missing-target",
            type=RelationshipType.CALLS,
        )
    )
    return graph


def test_arch_graph_006_validate_free_function_and_compat_wrapper() -> None:
    against = _graph_with_missing_target()
    assert validate_graph_consistency(against) is False
    assert IncrementalGraphUpdater().validate_graph_consistency(against) is False
    assert facade_validate is validate_graph_consistency

    valid = InMemoryGraph()
    entity = Entity(
        type=EntityType.FUNCTION,
        name="f",
        file="a.py",
        start_line=1,
        end_line=2,
    )
    valid.add_entity(entity)
    valid.add_relationship(
        Relationship(
            source_id=entity.id,
            target_id=entity.id,
            type=RelationshipType.CALLS,
        )
    )
    assert validate_graph_consistency(valid) is True


def test_arch_graph_006_updater_is_documented_as_deprecated_direct_utility() -> None:
    doc = IncrementalGraphUpdater.__doc__ or ""
    assert "Deprecated" in doc
    assert "not part of the patch pipeline" in doc


def test_arch_graph_006_patch_path_does_not_use_updater_mutation(tmp_path: Path) -> None:
    orchestrator_dir = (
        Path(__file__).resolve().parents[3] / "batho" / "orchestrator"
    )
    for py_file in sorted(orchestrator_dir.rglob("*.py")):
        source = py_file.read_text(encoding="utf-8")
        assert "IncrementalGraphUpdater" not in source
        assert "update_entities_for_file" not in source
        assert "remove_entities_for_file" not in source
        assert "add_entities_for_file" not in source

    (tmp_path / "main.py").write_text("def main():\n    return 1\n")
    indexer = CodeGraphIndexer(
        cache_path=str(tmp_path / ".batho"),
        root=str(tmp_path),
        ast_cache_dir=str(tmp_path / ".ast"),
    )
    original = IncrementalGraphUpdater.update_entities_for_file

    def _fail(*args, **kwargs):
        raise AssertionError("production build must not use updater mutation")

    IncrementalGraphUpdater.update_entities_for_file = _fail
    try:
        graph = indexer.build_graph(
            root=str(tmp_path),
            max_workers=1,
            ast_cache_enabled=False,
            graph_backend="in-memory",
        )
        assert graph.entities
        graph.close()
    finally:
        IncrementalGraphUpdater.update_entities_for_file = original
        indexer.close()
