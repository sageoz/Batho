"""ARCH-GRAPH-010: duplicate project symbols stay ambiguous and order-independent."""

from __future__ import annotations

import itertools
from pathlib import Path

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
from batho.modules.extraction.scope_manager import ScopeManager
from batho.modules.graph.builder.codegraph import CodeGraphIndexer, InMemoryGraph

_PKG = "batho test pkg 1.0.0"


def _entity(
    name: str,
    entity_type: EntityType,
    file: str,
    eid: str,
    *,
    metadata: dict | None = None,
) -> Entity:
    return Entity(
        type=entity_type,
        name=name,
        file=file,
        start_line=1,
        end_line=2,
        metadata=metadata or {},
        id_override=eid,
    )


def test_scope_manager_duplicate_global_is_ambiguous_not_shadowed() -> None:
    ids = ("a/helper", "b/helper")
    seen: set[tuple[str, ...]] = set()
    for order in itertools.permutations(ids):
        sm = ScopeManager()
        for sid in order:
            sm.define_symbol("helper", sid, "FUNCTION", is_global=True)
        info = sm.resolve_symbol("helper")
        assert info is not None
        assert getattr(info, "is_ambiguous", False) is True
        assert info.symbol_id == ""
        assert info.ambiguous_candidates == tuple(sorted(ids))
        seen.add((info.symbol_id, *info.ambiguous_candidates))
    assert len(seen) == 1


def test_codegraph_duplicate_symbol_resolution_is_explicit_ambiguity(
    tmp_path: Path,
) -> None:
    results = []
    for index, order in enumerate((("a", "b"), ("b", "a"))):
        indexer = CodeGraphIndexer(
            cache_path=str(tmp_path / f"c{index}"), root=str(tmp_path)
        )
        graph = InMemoryGraph()
        sm = ScopeManager()
        for name in order:
            ent = _entity(
                "helper",
                EntityType.FUNCTION,
                f"{name}.py",
                f"{_PKG} {name}.py/helper#",
            )
            graph.add_entity(ent)
            sm.define_symbol("helper", ent.id, "FUNCTION", is_global=True)
            sm.define_symbol(f"{name}.helper", ent.id, "FUNCTION", is_global=True)

        caller = _entity(
            "caller",
            EntityType.FUNCTION,
            "caller.py",
            f"{_PKG} caller.py/caller#",
        )
        graph.add_entity(caller)
        stub = _entity(
            "helper",
            EntityType.EXTERNAL_SYMBOL,
            "caller.py",
            "unresolved:caller@1::helper",
            metadata={
                "reference_type": "calls",
                "resolution_reason": "contextual_stub",
                "stub_resolution_state": "pending",
                "caller_scope": caller.id,
                "target_name": "helper",
                "receiver_var": None,
            },
        )
        graph.add_entity(stub)
        graph.add_relationship(
            Relationship(
                source_id=caller.id,
                target_id=stub.id,
                type=RelationshipType.CALLS,
                metadata={"line_number": 1},
            )
        )

        indexer.resolve_contextual_stubs(graph, sm)
        updated = graph.get_entity(stub.id)
        assert updated is not None
        assert updated.metadata["resolution_strategy"] == "ambiguous"
        assert updated.metadata["resolution_confidence"] == 0.5
        assert updated.metadata.get("ambiguous") is True
        assert updated.metadata.get("ambiguous_candidates") == sorted(
            [f"{_PKG} a.py/helper#", f"{_PKG} b.py/helper#"]
        )
        assert (
            updated.metadata["resolved_target_id"]
            in updated.metadata["ambiguous_candidates"]
        )
        edges = [r for r in graph.relationships if r.source_id == caller.id]
        assert len(edges) == 1
        assert edges[0].confidence == 0.5
        assert edges[0].metadata.get("ambiguous") is True
        results.append(updated.metadata["resolved_target_id"])
        indexer.close()
    assert results[0] == results[1]
