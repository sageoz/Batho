"""ARCH-COMP-006: derived edges must not double-generate STACK_BOUNDARY."""

from __future__ import annotations

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
from batho.modules.compression.bsg_map import BSGMap
from batho.modules.graph.builder.codegraph import InMemoryGraph

_ROOT = "/repo"


def _entity(name: str, file_name: str, service: str) -> Entity:
    return Entity(
        type=EntityType.FUNCTION,
        name=name,
        file=f"{_ROOT}/{file_name}",
        start_line=1,
        end_line=2,
        metadata={"bsg.service_tag": service},
    )


def _build(rel_type: RelationshipType) -> dict:
    a = _entity("a", "a.py", "svc-a")
    b = _entity("b", "b.py", "svc-b")
    rel = Relationship(source_id=a.id, target_id=b.id, type=rel_type)
    graph = InMemoryGraph(entities={a.id: a, b.id: b}, relationships=[rel])
    return BSGMap.build(graph, root=_ROOT).render_json(build_ms=1)


def test_arch_comp_006_cross_service_call_emits_single_boundary() -> None:
    payload = _build(RelationshipType.CALLS)

    boundaries = [
        edge for edge in payload["edges"] if edge["type"] == "STACK_BOUNDARY"
    ]
    assert len(boundaries) == 1
    assert len({(edge["source_id"], edge["target_id"]) for edge in boundaries}) == 1
    assert payload["views"]["agent"]["cross_boundary_count"] == 1
    assert any(edge["type"] == "CALLED_BY" for edge in payload["edges"])


def test_arch_comp_006_cross_service_import_emits_single_boundary() -> None:
    payload = _build(RelationshipType.IMPORTS)

    boundaries = [
        edge for edge in payload["edges"] if edge["type"] == "STACK_BOUNDARY"
    ]
    assert len(boundaries) == 1
    assert payload["views"]["agent"]["cross_boundary_count"] == 1
    assert any(edge["type"] == "IMPORTED_BY" for edge in payload["edges"])
