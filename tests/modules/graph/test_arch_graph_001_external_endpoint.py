"""ARCH-GRAPH-001: external-prefix provenance + endpoint invariants."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
from batho.modules.extraction.scope_manager import ScopeManager
from batho.modules.graph.builder.codegraph import (
    CodeGraphIndexer,
    IncrementalGraphUpdater,
    InMemoryGraph,
    _RESOLUTION_CONFIDENCE,
)

_PKG = "batho test pkg 1.0.0"


def _stub(target_name: str, caller_id: str, file: str = "main.py") -> Entity:
    return Entity(
        type=EntityType.EXTERNAL_SYMBOL,
        name=target_name,
        file=file,
        start_line=3,
        end_line=3,
        metadata={
            "reference_type": "calls",
            "resolution_reason": "contextual_stub",
            "stub_resolution_state": "pending",
            "caller_scope": caller_id,
            "target_name": target_name,
            "receiver_var": ".".join(target_name.split(".")[:-1]) or None,
        },
        id_override=f"unresolved:{caller_id}@3::{target_name}",
    )


def test_scope_manager_marks_synthesized_external_heuristic() -> None:
    sm = ScopeManager()
    sm.add_external_symbol("json", "batho stdlib python json/", "module")
    exact = sm.resolve_symbol("json")
    assert exact is not None and exact.is_external and exact.is_heuristic is False
    synth = sm.resolve_symbol_dotpath("json.nonexistent.deep")
    assert synth is not None and synth.is_external
    assert synth.is_heuristic is True


def test_external_prefix_resolution_is_unverified_lower_confidence_and_materialized(
    tmp_path: Path,
) -> None:
    indexer = CodeGraphIndexer(cache_path=str(tmp_path / "c"), root=str(tmp_path))
    graph = InMemoryGraph()
    sm = ScopeManager()
    sm.add_external_symbol(
        "json", "batho stdlib python json/", "module"
    )
    caller = Entity(
        type=EntityType.FUNCTION,
        name="run",
        file="main.py",
        start_line=1,
        end_line=8,
        id_override=f"{_PKG} main.py/run#",
    )
    graph.add_entity(caller)
    stub = _stub("json.nonexistent.deep", caller.id)
    graph.add_entity(stub)
    graph.add_relationship(
        Relationship(
            source_id=caller.id,
            target_id=stub.id,
            type=RelationshipType.CALLS,
            metadata={"line_number": 3},
        )
    )

    indexer.resolve_contextual_stubs(graph, sm)
    updated = graph.get_entity(stub.id)
    assert updated is not None
    meta = updated.metadata
    assert meta["resolution_strategy"] == "external_prefix"
    assert meta["resolution_confidence"] == pytest.approx(
        _RESOLUTION_CONFIDENCE["external_prefix"]
    )
    assert meta["resolution_confidence"] < _RESOLUTION_CONFIDENCE["package_alias"]
    assert meta.get("external_unverified") is True
    target_id = meta["resolved_target_id"]
    target = graph.get_entity(target_id)
    assert target is not None
    assert target.type == EntityType.EXTERNAL_SYMBOL
    assert target.metadata.get("external_unverified") is True
    edge = next(r for r in graph.relationships if r.source_id == caller.id)
    assert edge.target_id == target_id
    assert edge.metadata.get("external_unverified") is True
    assert IncrementalGraphUpdater().validate_graph_consistency(graph) is True
    indexer.close()


def test_receiver_synthesized_member_is_materialized_and_heuristic(tmp_path: Path) -> None:
    indexer = CodeGraphIndexer(cache_path=str(tmp_path / "c"), root=str(tmp_path))
    graph = InMemoryGraph()
    sm = ScopeManager()
    ext_id = "batho pip fastapi >=0.141.1 fastapi/FastAPI()."
    ext_ent = Entity(
        type=EntityType.EXTERNAL_SYMBOL,
        name="fastapi.FastAPI",
        file="",
        start_line=1,
        end_line=1,
        metadata={"is_external": True},
        id_override=ext_id,
    )
    graph.add_entity(ext_ent)
    sm.add_external_symbol("fastapi.FastAPI", ext_id, "external")
    caller = Entity(
        type=EntityType.FUNCTION,
        name="create_app",
        file="main.py",
        start_line=5,
        end_line=40,
        id_override=f"{_PKG} main.py/create_app#",
    )
    graph.add_entity(caller)
    graph.add_relationship(
        Relationship(
            source_id=caller.id,
            target_id=ext_id,
            type=RelationshipType.CALLS,
            metadata={"assigned_to": "app", "line_number": 2},
        )
    )
    stub = _stub("app.include_router", caller.id)
    graph.add_entity(stub)

    indexer.resolve_contextual_stubs(graph, sm)
    updated = graph.get_entity(stub.id)
    assert updated is not None
    assert updated.metadata["stub_resolution_state"] == "resolved"
    target_id = updated.metadata["resolved_target_id"]
    assert target_id.endswith("fastapi/FastAPI().include_router")
    target = graph.get_entity(target_id)
    assert target is not None
    info = sm.resolve_symbol("fastapi.FastAPI.include_router")
    assert info is not None and info.is_external
    assert info.is_heuristic is True
    assert IncrementalGraphUpdater().validate_graph_consistency(graph) is True
    indexer.close()


def test_validate_graph_consistency_rejects_unmaterialized_external_target(
    tmp_path: Path,
) -> None:
    graph = InMemoryGraph()
    caller = Entity(
        type=EntityType.FUNCTION,
        name="run",
        file="main.py",
        start_line=1,
        end_line=2,
        id_override=f"{_PKG} main.py/run#",
    )
    graph.add_entity(caller)
    missing_id = "batho pip pkg >=1.0 pkg/Ghost()."
    graph.add_relationship(
        Relationship(
            source_id=caller.id,
            target_id=missing_id,
            type=RelationshipType.CALLS,
        )
    )
    updater = IncrementalGraphUpdater()
    assert updater.validate_graph_consistency(graph) is False
    ghost = Entity(
        type=EntityType.EXTERNAL_SYMBOL,
        name="pkg.Ghost",
        file="",
        start_line=1,
        end_line=1,
        id_override=missing_id,
    )
    graph.add_entity(ghost)
    assert updater.validate_graph_consistency(graph) is True
