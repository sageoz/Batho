"""ARCH-GRAPH-002 ordering regression tests.

Deterministic tie-breaks for graph secondary-index iteration and external
symbol materialization.
"""

from __future__ import annotations

from batho.core.schemas import Entity, EntityType
from batho.modules.extraction.scope_manager import ScopeManager
from batho.modules.graph.builder.codegraph import (
    InMemoryGraph,
    _materialize_external_symbols,
)


def test_arch_graph_002_secondary_index_iteration_sorted() -> None:
    graph = InMemoryGraph()
    entities = [
        Entity(
            type=EntityType.FUNCTION,
            name="zeta",
            file="b.py",
            start_line=1,
            end_line=1,
            id_override="entity-zeta",
        ),
        Entity(
            type=EntityType.FUNCTION,
            name="alpha",
            file="a.py",
            start_line=1,
            end_line=1,
            id_override="entity-alpha",
        ),
        Entity(
            type=EntityType.CLASS,
            name="middle",
            file="b.py",
            start_line=2,
            end_line=2,
            id_override="entity-middle",
        ),
    ]
    for entity in entities:
        graph.add_entity(entity)

    assert [e.id for e in graph.entities_by_type(EntityType.FUNCTION)] == [
        "entity-alpha",
        "entity-zeta",
    ]
    assert graph.entity_ids_by_type(EntityType.FUNCTION) == [
        "entity-alpha",
        "entity-zeta",
    ]
    assert [e.id for e in graph.entities_by_file("b.py")] == [
        "entity-middle",
        "entity-zeta",
    ]


def test_arch_graph_002_external_materialization_order_independent() -> None:
    def _run(add_order: tuple[str, ...]) -> list[str]:
        scope_manager = ScopeManager()
        for name in add_order:
            scope_manager.add_external_symbol(
                name=name,
                symbol_id=f"symbol-{name}",
                symbol_type="external",
            )
        scope_manager.add_external_symbol(
            name="alias",
            symbol_id="symbol-shared",
            symbol_type="external",
        )
        graph = InMemoryGraph()
        _materialize_external_symbols(graph, scope_manager)
        return list(graph.entities.keys())

    forward = _run(("zeta", "alpha", "middle"))
    reversed_order = _run(("middle", "alpha", "zeta"))
    assert forward == reversed_order
    assert forward == sorted(forward)
