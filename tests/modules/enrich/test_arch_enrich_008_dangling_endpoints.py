"""ARCH-ENRICH-008: dangling edge metrics count both endpoint directions."""

from __future__ import annotations

from pathlib import Path

import pyarrow as pa

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
from batho.modules.enrich import gap_report as gap_report_module
from batho.modules.enrich import scoring as scoring_module
from batho.modules.graph.builder.codegraph import InMemoryGraph


class _EmptyDB:
    def read_table(self, _name: str, *, raise_on_error: bool = False) -> pa.Table:
        return pa.table({})


def _resolution_quality(graph: InMemoryGraph, entity_id: str) -> dict:
    report = gap_report_module.build_gap_report(
        _EmptyDB(),
        run_internal_id=1,
        run_uuid="r1",
        root=Path("/repo"),
        preloaded=(graph, {}, {}, {entity_id: "a.py"}),
    )
    return report["resolution_quality"]


def test_arch_enrich_008_source_side_dangling_edges_are_counted() -> None:
    entity = Entity(
        type=EntityType.FUNCTION,
        name="a",
        file="/repo/a.py",
        start_line=1,
        end_line=2,
    )
    relationships = [
        Relationship(
            source_id="missing-source",
            target_id=entity.id,
            type=RelationshipType.CALLS,
        ),
        Relationship(
            source_id=entity.id,
            target_id="missing-target",
            type=RelationshipType.CALLS,
        ),
        Relationship(
            source_id="unresolved:stub-source",
            target_id=entity.id,
            type=RelationshipType.CALLS,
        ),
        Relationship(
            source_id=entity.id,
            target_id="unresolved:stub-target",
            type=RelationshipType.CALLS,
        ),
    ]
    graph = InMemoryGraph(
        entities={entity.id: entity}, relationships=relationships
    )

    rq = _resolution_quality(graph, entity.id)

    assert rq["dangling_edges"] == 2
    assert rq["dangling_edge_pct"] == 50.0
    assert rq["dangling_edges_broken"] == 2
    assert rq["dangling_edges_broken_pct"] == 50.0


def test_arch_enrich_008_integrity_gate_sees_broken_source_edge() -> None:
    entity = Entity(
        type=EntityType.FUNCTION,
        name="a",
        file="/repo/a.py",
        start_line=1,
        end_line=2,
    )
    graph = InMemoryGraph(
        entities={entity.id: entity},
        relationships=[
            Relationship(
                source_id="missing-source",
                target_id=entity.id,
                type=RelationshipType.CALLS,
            )
        ],
    )
    profile = {"resolution_quality": _resolution_quality(graph, entity.id)}

    violations = scoring_module._integrity_violations(
        profile, {}, {"entities": 1}, dangling_threshold_pct=0.5
    )
    assert any(v.startswith("dangling_edges_broken_pct=") for v in violations)
