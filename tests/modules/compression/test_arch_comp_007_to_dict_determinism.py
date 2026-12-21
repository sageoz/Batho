"""ARCH-COMP-007: to_dict produces deterministic, sorted byte-identical output."""

from __future__ import annotations

import json
import time

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
from batho.modules.compression.bsg_map import BSGMap
from batho.modules.graph.builder.codegraph import InMemoryGraph

_ROOT = "/repo"


def _make_map(order: list[str], rel_order: list[int]) -> BSGMap:
    entities = {
        "z": Entity(
            type=EntityType.FUNCTION,
            name="zeta",
            file=f"{_ROOT}/z.py",
            start_line=5,
            end_line=6,
        ),
        "a": Entity(
            type=EntityType.FUNCTION,
            name="alpha",
            file=f"{_ROOT}/a.py",
            start_line=1,
            end_line=2,
        ),
        "b": Entity(
            type=EntityType.CLASS,
            name="beta",
            file=f"{_ROOT}/a.py",
            start_line=3,
            end_line=4,
        ),
    }
    ordered_entities = [entities[key] for key in order]
    rels = [
        Relationship(
            source_id=entities["a"].id,
            target_id=entities["b"].id,
            type=RelationshipType.CALLS,
        ),
        Relationship(
            source_id=entities["a"].id,
            target_id=entities["z"].id,
            type=RelationshipType.IMPORTS,
        ),
    ]
    ordered_rels = [rels[i] for i in rel_order]
    graph = InMemoryGraph(
        entities={entity.id: entity for entity in ordered_entities},
        relationships=ordered_rels,
    )
    return BSGMap.build(graph, root=_ROOT)


def test_arch_comp_007_to_dict_byte_identical_across_input_orders() -> None:
    first = _make_map(["z", "a", "b"], [0, 1])
    second = _make_map(["b", "z", "a"], [1, 0])

    first_json = json.dumps(first.to_dict(), sort_keys=True)
    second_json = json.dumps(second.to_dict(), sort_keys=True)
    assert first_json == second_json


def test_arch_comp_007_to_dict_is_sorted_and_has_no_wall_clock() -> None:
    bsg = _make_map(["z", "b", "a"], [1, 0])

    payload = bsg.to_dict()
    assert "generated_at" not in payload
    assert [node["name"] for node in payload["entities"]] == [
        "alpha",
        "beta",
        "zeta",
    ]
    edge_keys = [
        (edge["type"], edge["source_id"], edge["target_id"])
        for edge in payload["relationships"]
    ]
    assert edge_keys == sorted(edge_keys)

    before = json.dumps(payload, sort_keys=True)
    time.sleep(0.01)
    after = json.dumps(bsg.to_dict(), sort_keys=True)
    assert before == after


def test_arch_comp_007_patched_map_serialization_is_sorted() -> None:
    bsg = _make_map(["a", "z", "b"], [0, 1])
    # Simulate patch-created insertion order reversal of _by_file.
    bsg._by_file = dict(reversed(list(bsg._by_file.items())))
    payload = bsg.to_dict()
    paths = {node["file"] for node in payload["entities"]}
    assert paths == {"/repo/a.py", "/repo/z.py"}
    assert [node["name"] for node in payload["entities"]] == [
        "alpha",
        "beta",
        "zeta",
    ]
