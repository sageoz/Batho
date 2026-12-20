"""ARCH-GRAPH-005 regression tests: graph-versioned caches and build-scoped channels.

Lazy resolution caches must invalidate on graph mutation (not be keyed by
object identity or entity count), and per-build rewrite channels must reset
at the build boundary when an indexer is reused.
"""

from __future__ import annotations

from pathlib import Path

from batho.core.config import ConfigRootNotSetError, get_active_root, set_active_root
from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
from batho.modules.extraction.scope_manager import ScopeManager
from batho.modules.graph.builder.codegraph import CodeGraphIndexer, InMemoryGraph


def _indexer(tmp_path: Path) -> CodeGraphIndexer:
    return CodeGraphIndexer(cache_path=str(tmp_path / "cache"), root=str(tmp_path))


def _entity(
    eid: str,
    name: str,
    etype: EntityType,
    file: str = "pkg/mod.py",
) -> Entity:
    return Entity(
        type=etype,
        name=name,
        file=file,
        start_line=1,
        end_line=1,
        id_override=eid,
    )


class _VersionlessGraph:
    """Duck-typed graph without revision counters (legacy/custom backend)."""

    def __init__(self, inner: InMemoryGraph) -> None:
        self._inner = inner

    @property
    def entities(self):
        return self._inner.entities

    @property
    def relationships(self):
        return self._inner.relationships

    def entities_by_type(self, etype):
        return self._inner.entities_by_type(etype)

    def entities_by_file(self, file_path):
        return self._inner.entities_by_file(file_path)

    def get_entity(self, entity_id):
        return self._inner.get_entity(entity_id)

    def get_rels_by_endpoint(self, entity_id):
        return self._inner.get_rels_by_endpoint(entity_id)


def test_arch_graph_005_lazy_indexes_invalidate_after_mutation(tmp_path: Path) -> None:
    indexer = _indexer(tmp_path)
    graph = InMemoryGraph()
    mod = _entity("mod-a", "mod", EntityType.MODULE, "a.py")
    old_cls = _entity("cls-1", "Old", EntityType.CLASS, "a.py")
    graph.add_entity(mod)
    graph.add_entity(old_cls)

    assert indexer._module_entity_map(graph) == {"a.py": mod}
    assert set(indexer._class_name_index(graph)) == {"Old"}
    indexer._hierarchy_index(graph)

    # Add a module after warming the module map.
    mod2 = _entity("mod-b", "mod2", EntityType.MODULE, "b.py")
    graph.add_entity(mod2)
    assert "b.py" in indexer._module_entity_map(graph)

    # Replace a class at the same entity count.
    new_cls = _entity("cls-1", "New", EntityType.CLASS, "a.py")
    graph.update_entity("cls-1", new_cls)
    class_names = indexer._class_name_index(graph)
    assert "New" in class_names
    assert "Old" not in class_names

    hierarchy = indexer._hierarchy_index(graph)[0]
    assert "cls-1" in hierarchy.get("New", set())
    assert "cls-1" not in hierarchy.get("Old", set())
    indexer.close()


def test_arch_graph_005_versionless_graph_cache_not_keyed_by_length(tmp_path: Path) -> None:
    indexer = _indexer(tmp_path)
    inner = InMemoryGraph()
    inner.add_entity(_entity("mod-a", "mod", EntityType.MODULE, "a.py"))
    inner.add_entity(_entity("cls-1", "Old", EntityType.CLASS, "a.py"))
    graph = _VersionlessGraph(inner)

    assert "Old" in indexer._hierarchy_index(graph)[0]

    # Same entity count, same object id: a length/id keyed cache would be stale.
    inner.update_entity("cls-1", _entity("cls-1", "New", EntityType.CLASS, "a.py"))
    class_names = indexer._hierarchy_index(graph)[0]
    assert "New" in class_names
    assert "Old" not in class_names
    indexer.close()


def test_arch_graph_005_rewrite_channels_reset_between_builds(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "utils.py").write_text(
        "def helper():\n    return 1\n",
        encoding="utf-8",
    )
    (root / "main.py").write_text(
        "from utils import helper\n\n\ndef main():\n    return helper()\n",
        encoding="utf-8",
    )
    try:
        previous_root = get_active_root()
    except ConfigRootNotSetError:
        previous_root = None
    set_active_root(root)
    indexer = CodeGraphIndexer(cache_path=str(tmp_path / "cache"), root=str(root))
    try:
        indexer.build_graph(
            root=str(root), max_workers=1, ast_cache_enabled=False
        )
        assert indexer.stub_resolutions, "first build must resolve a stub"
        first_keys = set(indexer.stub_resolutions)
        assert set(indexer.stub_entity_meta) >= first_keys

        # Second build: no call sites, so no stubs may resolve.
        (root / "main.py").write_text(
            "def main():\n    return 2\n",
            encoding="utf-8",
        )
        indexer.build_graph(
            root=str(root), max_workers=1, ast_cache_enabled=False
        )
        assert not (first_keys & set(indexer.stub_resolutions))
        assert not (first_keys & set(indexer.stub_entity_meta))
    finally:
        indexer.close()
        set_active_root(previous_root)


def test_arch_graph_005_on_demand_resolution_maps_invalidate(tmp_path: Path) -> None:
    indexer = _indexer(tmp_path)
    graph = InMemoryGraph()
    sm = ScopeManager()
    sm.add_external_symbol(
        name="pydantic",
        symbol_id="batho pip pydantic 2 pydantic/",
        symbol_type="module",
    )
    sm.add_external_symbol(
        name="pydantic.Field",
        symbol_id="batho pip pydantic 2 pydantic/Field().",
        symbol_type="external",
    )
    caller = _entity("caller-1", "caller", EntityType.FUNCTION, "main.py")
    graph.add_entity(caller)
    field_stub = Entity(
        type=EntityType.EXTERNAL_SYMBOL,
        name="Field",
        file="main.py",
        start_line=10,
        end_line=10,
        id_override="unresolved:main.py::Field",
        metadata={
            "reference_type": "calls",
            "resolution_reason": "contextual_stub",
            "stub_resolution_state": "pending",
            "caller_scope": caller.id,
            "target_name": "Field",
        },
    )
    graph.add_entity(field_stub)

    # Warm the on-demand maps before the sibling stub exists.
    assert indexer.resolve_stub_on_demand(field_stub.id, graph, sm) is None

    module_stub = Entity(
        type=EntityType.EXTERNAL_SYMBOL,
        name="pydantic",
        file="main.py",
        start_line=5,
        end_line=5,
        id_override="unresolved:main.py::pydantic",
        metadata={
            "reference_type": "calls",
            "resolution_reason": "contextual_stub",
            "stub_resolution_state": "pending",
            "caller_scope": caller.id,
            "target_name": "pydantic",
        },
    )
    graph.add_entity(module_stub)
    # A sibling relationship is not needed for sibling join (scope index),
    # but mutation must invalidate the cached resolution maps.
    graph.add_relationship(
        Relationship(
            source_id=caller.id,
            target_id=module_stub.id,
            type=RelationshipType.READS,
        )
    )

    assert indexer.resolve_stub_on_demand(field_stub.id, graph, sm) == (
        "batho pip pydantic 2 pydantic/Field()."
    )
    indexer.close()
