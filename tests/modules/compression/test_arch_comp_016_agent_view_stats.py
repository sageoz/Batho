"""ARCH-016: agent view stats use honest labels and price file headers."""

from __future__ import annotations

import json

from batho.core.schemas import Entity, EntityType
from batho.modules.compression.bsg_map import BSGMap
from batho.modules.compression.bsg_map.render_agent import _text_tokens
from batho.modules.graph.builder.codegraph import InMemoryGraph

_ROOT = "/repo"


def _entity(name: str, file_name: str, line: int, **extra) -> Entity:
    return Entity(
        type=EntityType.FUNCTION,
        name=name,
        file=f"{_ROOT}/{file_name}",
        start_line=line,
        end_line=line + 1,
        **extra,
    )


def _build(entities: list[Entity]) -> BSGMap:
    graph = InMemoryGraph(entities={entity.id: entity for entity in entities})
    return BSGMap.build(graph, root=_ROOT)


def test_arch_comp_016_ratio_is_labelled_entity_retention_ratio() -> None:
    bsg = _build([_entity("a", "a.py", 1), _entity("b", "b.py", 1)])
    view, stats = bsg.render_agent_view()

    assert "compression_ratio" not in stats
    assert "compression_ratio" not in view
    assert stats["entity_retention_ratio"] == 1.0
    assert view["entity_retention_ratio"] == 1.0


def test_arch_comp_016_file_header_is_priced_into_tokens_used() -> None:
    bsg = _build([_entity("a", "a.py", 1), _entity("b", "a.py", 2)])
    view, stats = bsg.render_agent_view(token_budget=1_000_000)
    assert stats["truncated"] is False

    files = view["files"]
    entry_cost = sum(
        _text_tokens(json.dumps(entry, sort_keys=True))
        for file_data in files
        for entry in file_data["entities"]
    )
    header_cost = sum(
        _text_tokens(
            json.dumps(
                {
                    "file_path": file_data["file_path"],
                    "entities": [],
                    "entity_count": file_data["entity_count"],
                },
                sort_keys=True,
            )
        )
        for file_data in files
    )
    assert header_cost > 0
    assert stats["tokens_used"] == entry_cost + header_cost
    assert stats["tokens_used"] > entry_cost


def test_arch_comp_016_retention_ratio_uses_whole_map_denominator() -> None:
    bsg = _build([_entity("a", "a.py", 1), _entity("b", "b.py", 1)])
    # Budget fits the header and first entity of a.py only.
    header_cost = _text_tokens(
        json.dumps(
            {"file_path": "a.py", "entities": [], "entity_count": 1},
            sort_keys=True,
        )
    )
    _, sample_stats = bsg.render_agent_view(token_budget=1_000_000)
    sample_entry = _build([_entity("a", "a.py", 1)]).render_agent_view(
        token_budget=1_000_000
    )[0]["files"][0]["entities"][0]
    entry_cost = _text_tokens(json.dumps(sample_entry, sort_keys=True))
    budget = header_cost + entry_cost

    view, stats = bsg.render_agent_view(token_budget=budget)

    assert stats["truncated"] is True
    assert view["files"][0]["file_path"] == "a.py"
    assert len(view["files"]) == 1
    assert stats["entity_retention_ratio"] == 0.5
    assert stats["tokens_used"] <= budget
    assert sample_stats["entity_retention_ratio"] == 1.0


def test_arch_comp_016_docstring_truncation_does_not_mutate_entity_metadata() -> None:
    long_doc = "d" * 500
    entity = _entity(
        "a",
        "a.py",
        1,
        metadata={"docstring": long_doc},
    )
    bsg = _build([entity])
    view, _stats = bsg.render_agent_view()

    emitted = view["files"][0]["entities"][0]["metadata"]["docstring"]
    assert emitted.endswith("...")
    assert len(emitted) == 203
    assert bsg.by_file["a.py"][0].metadata["docstring"] == long_doc
