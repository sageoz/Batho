"""ARCH-GRAPH-003: secondary/adjacency index invariants under mutation."""

from __future__ import annotations

from collections import defaultdict

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
from batho.modules.graph.builder.codegraph import IncrementalGraphUpdater, InMemoryGraph


def _ent(eid: str, file: str, etype: EntityType = EntityType.FUNCTION) -> Entity:
    return Entity(
        type=etype,
        name=eid,
        file=file,
        start_line=1,
        end_line=1,
        id_override=eid,
    )


def _rel(
    rid: str, src: str, tgt: str, rtype: RelationshipType = RelationshipType.CALLS
) -> Relationship:
    return Relationship(
        source_id=src,
        target_id=tgt,
        type=rtype,
        metadata={"line_number": int(rid.lstrip("r"))},
    )


def _assert_indexes(graph: InMemoryGraph) -> None:
    expected_by_file: dict[str, set[str]] = defaultdict(set)
    expected_by_type: dict[EntityType, set[str]] = defaultdict(set)
    for eid, ent in graph.entities.items():
        expected_by_file[ent.file].add(eid)
        expected_by_type[ent.type].add(eid)
    actual_by_file = {k: set(v) for k, v in graph._by_file.items() if v}
    actual_by_type = {k: set(v) for k, v in graph._by_type.items() if v}
    assert actual_by_file == {k: v for k, v in expected_by_file.items() if v}
    assert actual_by_type == {k: v for k, v in expected_by_type.items() if v}

    expected_eps: dict[str, list[str]] = defaultdict(list)
    for rel in graph.relationships:
        expected_eps[rel.source_id].append(rel.id)
        expected_eps[rel.target_id].append(rel.id)
    actual_eps = {
        ep: sorted(r.id for r in rels)
        for ep, rels in graph._rels_by_endpoint.items()
        if rels
    }
    assert actual_eps == {ep: sorted(ids) for ep, ids in expected_eps.items() if ids}
    assert graph._rel_ids == {r.id for r in graph.relationships}
    for ep, ids in expected_eps.items():
        assert graph.degree_by_endpoint(ep) == len(ids)
        assert sorted(r.id for r in graph.get_rels_by_endpoint(ep)) == sorted(ids)
        assert sorted(graph.neighbors(ep, "out")) == sorted(
            r.target_id for r in graph.relationships if r.source_id == ep
        )
        assert sorted(graph.neighbors(ep, "in")) == sorted(
            r.source_id for r in graph.relationships if r.target_id == ep
        )


def test_add_entity_replacement_cleans_old_file_and_type_indexes() -> None:
    graph = InMemoryGraph()
    original = _ent("e1", "a.py", EntityType.FUNCTION)
    graph.add_entity(original)
    replacement = Entity(
        type=EntityType.CLASS,
        name="e1",
        file="b.py",
        start_line=1,
        end_line=1,
        id_override="e1",
    )
    graph.add_entity(replacement)
    assert graph.entities_by_file("a.py") == []
    assert graph.entities_by_type(EntityType.FUNCTION) == []
    assert [e.id for e in graph.entities_by_file("b.py")] == ["e1"]
    assert [e.id for e in graph.entities_by_type(EntityType.CLASS)] == ["e1"]
    _assert_indexes(graph)


def test_add_entities_batch_replacement_cleans_old_indexes() -> None:
    graph = InMemoryGraph()
    graph.add_entities_batch(
        [_ent("e1", "a.py", EntityType.FUNCTION), _ent("e2", "a.py")]
    )
    graph.add_entities_batch(
        [
            Entity(
                type=EntityType.CLASS,
                name="e1",
                file="b.py",
                start_line=1,
                end_line=1,
                id_override="e1",
            )
        ]
    )
    assert [e.id for e in graph.entities_by_file("a.py")] == ["e2"]
    assert [e.id for e in graph.entities_by_type(EntityType.FUNCTION)] == ["e2"]
    assert [e.id for e in graph.entities_by_file("b.py")] == ["e1"]
    assert [e.id for e in graph.entities_by_type(EntityType.CLASS)] == ["e1"]
    _assert_indexes(graph)


def test_update_relationship_cleans_old_endpoints_and_self_loop_duplicates() -> None:
    graph = InMemoryGraph()
    for eid in ("a", "b", "c"):
        graph.add_entity(_ent(eid, f"{eid}.py"))

    r1_self = _rel("r1", "a", "a")
    r2_ab = _rel("r2", "a", "b")
    graph.add_relationship(r1_self)
    graph.add_relationship(r2_ab)
    assert graph.degree_by_endpoint("a") == 3
    assert graph.degree_by_endpoint("b") == 1

    # Replacing a self-loop (indexed under both source and target) must not
    # leave the old duplicate entry behind.
    graph.update_relationship(r1_self._evolve(confidence=0.5))
    assert len(graph.relationships) == 2
    assert graph.degree_by_endpoint("a") == 3
    assert graph.degree_by_endpoint("b") == 1
    _assert_indexes(graph)

    r3_bc = _rel("r3", "b", "c")
    graph.add_relationship(r3_bc)
    graph.update_relationship(r3_bc._evolve(confidence=0.25))
    assert len(graph.relationships) == 3
    assert graph.degree_by_endpoint("a") == 3
    assert graph.degree_by_endpoint("b") == 2
    assert graph.degree_by_endpoint("c") == 1
    _assert_indexes(graph)

    graph.update_relationships([r1_self._evolve(confidence=0.5), r2_ab])
    assert graph._stale_relations_count == 0
    _assert_indexes(graph)


def test_evict_file_graph_removes_counterpart_endpoint_tombstones() -> None:
    graph = InMemoryGraph()
    graph.add_entity(_ent("a", "a.py"))
    graph.add_entity(_ent("b", "b.py"))
    graph.add_entity(_ent("c", "c.py"))
    rels = {
        "r1": _rel("r1", "a", "b"),
        "r2": _rel("r2", "b", "a"),
        "r3": _rel("r3", "b", "c"),
        "r4": _rel("r4", "b", "b"),
    }
    for rel in rels.values():
        graph.add_relationship(rel)
    assert graph.neighbors("b", "out")  # materialize adjacency before eviction

    graph.evict_file_graph("a.py")
    assert "a" not in graph.entities
    assert "a" not in graph._rels_by_endpoint
    assert {r.id for r in graph.get_rels_by_endpoint("b")} == {
        rels["r3"].id,
        rels["r4"].id,
    }
    assert graph.degree_by_endpoint("b") == 3
    _assert_indexes(graph)


def test_incremental_remove_entities_for_file_cleans_counterpart_indexes() -> None:
    graph = InMemoryGraph()
    graph.add_entity(_ent("a", "a.py"))
    graph.add_entity(_ent("b", "b.py"))
    graph.add_entity(_ent("c", "c.py"))
    rels = {
        "r1": _rel("r1", "a", "b"),
        "r2": _rel("r2", "b", "a"),
        "r3": _rel("r3", "b", "c"),
        "r4": _rel("r4", "b", "b"),
    }
    for rel in rels.values():
        graph.add_relationship(rel)
    assert sorted(graph.neighbors("b", "out")) == ["a", "b", "c"]

    IncrementalGraphUpdater().remove_entities_for_file(graph, "a.py")
    assert "a" not in graph.entities
    assert "a" not in graph._rels_by_endpoint
    assert graph.degree_by_endpoint("b") == 3
    assert "a" not in graph.neighbors("b", "out")
    assert "a" not in graph.neighbors("b", "in")
    _assert_indexes(graph)


def test_remove_node_cleans_self_loop_and_parallel_endpoints() -> None:
    graph = InMemoryGraph()
    for eid in ("a", "b", "c"):
        graph.add_entity(_ent(eid, f"{eid}.py"))
    rels = {
        "r1": _rel("r1", "a", "a"),
        "r2": _rel("r2", "b", "a"),
        "r3": _rel("r3", "b", "a"),
        "r4": _rel("r4", "b", "c"),
    }
    for rel in rels.values():
        graph.add_relationship(rel)
    assert graph.remove_node("a") is True
    assert graph.remove_node("a") is False
    assert graph.degree_by_endpoint("b") == 1
    assert graph.degree_by_endpoint("c") == 1
    _assert_indexes(graph)
