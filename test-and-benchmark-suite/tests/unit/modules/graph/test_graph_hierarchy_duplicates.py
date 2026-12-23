"""ARCH-GRAPH-012: hierarchy derivation disambiguates duplicate class names via import evidence."""

from __future__ import annotations

import shutil
from pathlib import Path

from tests.support.paths import FIXTURES_ROOT

import pytest

from batho.core.config import ConfigRootNotSetError, get_active_root, set_active_root
from batho.core.schemas import EntityType, RelationshipType
from batho.modules.graph.builder.codegraph import CodeGraphIndexer

_FIXTURE = (
    FIXTURES_ROOT / "remediation" / "graph_hierarchy_resolution"
)


@pytest.fixture
def built(tmp_path: Path):
    repo = tmp_path / "repo"
    shutil.copytree(_FIXTURE, repo)
    try:
        previous_root = get_active_root()
    except ConfigRootNotSetError:
        previous_root = None
    set_active_root(repo)
    try:
        indexer = CodeGraphIndexer(cache_path=str(tmp_path / "cache"), root=str(repo))
        graph = indexer.build_graph(
            root=str(repo),
            max_workers=1,
            ast_cache_enabled=False,
            skip_orphan_pruning=True,
        )
        yield indexer, graph
        indexer.close()
    finally:
        set_active_root(previous_root)


def _inherits(graph) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for rel in graph.relationships:
        if rel.type == RelationshipType.INHERITS:
            out.setdefault(rel.source_id, []).append(rel.target_id)
    return out


def test_duplicate_base_classes_follow_import_evidence(built) -> None:
    _indexer, graph = built
    a_base = "batho local project 0.0.0 a/Base#"
    b_base = "batho local project 0.0.0 b/Base#"
    child_a = "batho local project 0.0.0 use_a/ChildA#"
    child_b = "batho local project 0.0.0 use_b/ChildB#"
    orphan = "batho local project 0.0.0 use_none/Orphan#"
    child_q = "batho local project 0.0.0 use_qual/ChildQ#"

    inherits = _inherits(graph)
    assert inherits.get(child_a) == [a_base]
    assert inherits.get(child_b) == [b_base]
    assert inherits.get(child_q) == [b_base]
    assert (
        orphan not in inherits
    ), f"ambiguous unimported Base collapsed arbitrarily: {inherits.get(orphan)}"


def test_self_member_resolution_uses_evidence_selected_base(built) -> None:
    _indexer, graph = built
    a_foo = "batho local project 0.0.0 a/Base#foo_[f4ca89]()."
    b_foo = "batho local project 0.0.0 b/Base#foo_[f4ca89]()."
    seen_a = seen_b = False
    for rel in graph.relationships:
        if rel.type != RelationshipType.CALLS:
            continue
        if "use_a/" in rel.source_id:
            assert rel.target_id == a_foo, rel.target_id
            seen_a = True
        elif "use_b/" in rel.source_id:
            assert rel.target_id == b_foo, rel.target_id
            seen_b = True
    assert seen_a and seen_b


def test_hierarchy_derivation_is_insertion_order_invariant(tmp_path: Path) -> None:
    from batho.core.schemas import Entity, EntityType, RelationshipType
    from batho.modules.graph.builder.codegraph import InMemoryGraph

    pkg = "batho local project 0.0.0"
    a = Entity(
        type=EntityType.CLASS,
        name="Base",
        file=str(tmp_path / "a.py"),
        start_line=1,
        end_line=1,
        id_override=f"{pkg} a/Base#",
    )
    b = Entity(
        type=EntityType.CLASS,
        name="Base",
        file=str(tmp_path / "b.py"),
        start_line=1,
        end_line=1,
        id_override=f"{pkg} b/Base#",
    )
    child = Entity(
        type=EntityType.CLASS,
        name="Child",
        file=str(tmp_path / "c.py"),
        start_line=1,
        end_line=1,
        metadata={"bases": ["Base"]},
        id_override=f"{pkg} c/Child#",
    )
    seen: list[list[tuple[str, str]]] = []
    for order in ((a, b, child), (b, a, child), (child, b, a)):
        graph = InMemoryGraph()
        for ent in order:
            graph.add_entity(ent)
        indexer = CodeGraphIndexer(
            cache_path=str(tmp_path / "cache"), root=str(tmp_path)
        )
        indexer._derive_hierarchy_relations(graph)
        seen.append(
            sorted(
                (r.source_id, r.target_id)
                for r in graph.relationships
                if r.type == RelationshipType.INHERITS
            )
        )
        indexer.close()
    # No import evidence: no fabricated edge regardless of insertion order.
    assert seen == [[], [], []]
