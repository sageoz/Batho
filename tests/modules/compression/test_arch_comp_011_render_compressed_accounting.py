"""ARCH-COMP-011: render_compressed budget accounting and truncation attribution."""

from __future__ import annotations

import pytest

from batho.core.schemas import Entity, EntityType
from batho.modules.compression.bsg_map import BSGMap
from batho.modules.compression.bsg_map.render_agent import (
    _entity_entry,
    _text_tokens,
)
from batho.modules.graph.builder.codegraph import InMemoryGraph

_ROOT = "/repo"


def _build(entities: list[Entity]) -> BSGMap:
    graph = InMemoryGraph(entities={entity.id: entity for entity in entities})
    return BSGMap.build(graph, root=_ROOT)


def _fn(name: str, file_name: str, line: int = 1, signature: str | None = None) -> Entity:
    return Entity(
        type=EntityType.FUNCTION,
        name=name,
        file=f"{_ROOT}/{file_name}",
        start_line=line,
        end_line=line + 1,
        signature=signature,
    )


def test_arch_comp_011_partial_vs_omitted_accounting() -> None:
    entities = [
        _fn("a0", "a.py", 1),
        _fn("a1", "a.py", 2),
        _fn("a2", "a.py", 3),
        _fn("b0", "b.py", 1),
    ]
    bsg = _build(entities)
    a_entities = sorted(bsg.by_file["a.py"], key=lambda e: (e.start_line, e.id))
    header_cost = _text_tokens("a.py:")
    first_entry_cost = _text_tokens(_entity_entry(a_entities[0]))
    budget = header_cost + first_entry_cost

    text, stats = bsg.render_compressed(budget=budget, fail_on_overflow=False)

    assert stats["tokens_used"] == budget
    assert stats["files_partially_rendered"] == 1
    assert stats["files_omitted"] == 1
    assert "truncated_files" not in stats
    assert "a.py:" in text
    assert "a0" in text
    assert "b.py:" not in text


def test_arch_comp_011_header_overflow_marks_all_files_omitted() -> None:
    bsg = _build([_fn("a0", "a.py"), _fn("b0", "b.py")])
    text, stats = bsg.render_compressed(budget=0, fail_on_overflow=False)

    assert stats["tokens_used"] == 0
    assert stats["files_partially_rendered"] == 0
    assert stats["files_omitted"] == 2
    assert "a.py:" not in text
    assert "truncated" in text


def test_arch_comp_011_within_budget_reports_no_truncation() -> None:
    bsg = _build([_fn("a0", "a.py"), _fn("b0", "b.py")])
    text, stats = bsg.render_compressed(budget=10_000, fail_on_overflow=False)

    assert stats["files_partially_rendered"] == 0
    assert stats["files_omitted"] == 0
    assert "a.py:" in text and "b.py:" in text
    assert "truncated" not in text


def test_arch_comp_011_signatures_are_priced_and_rendered() -> None:
    signature = "def sigfn(" + ", ".join(f"p{i}: int" for i in range(100)) + ") -> None"
    bsg = _build([_fn("sigfn", "a.py", signature=signature)])
    header_cost = _text_tokens("a.py:")

    huge_text, huge_stats = bsg.render_compressed(
        budget=1_000_000, fail_on_overflow=False
    )
    assert signature in huge_text
    assert huge_stats["tokens_used"] > _text_tokens(_entity_entry(
        bsg.by_file["a.py"][0]
    ))

    small_budget = header_cost + _text_tokens("  sigfn (function)")
    _, small_stats = bsg.render_compressed(
        budget=small_budget, fail_on_overflow=False
    )
    assert small_stats["files_partially_rendered"] == 1
    assert small_stats["files_omitted"] == 0


def test_arch_comp_011_fail_on_overflow_reports_budget_and_counts() -> None:
    bsg = _build([_fn("a0", "a.py"), _fn("b0", "b.py"), _fn("b1", "b.py", 2)])
    with pytest.raises(ValueError, match="Token budget exceeded") as excinfo:
        bsg.render_compressed(budget=1, fail_on_overflow=True)
    message = str(excinfo.value)
    assert "budget=1" in message
    assert "next_cost=" in message
    assert "files_omitted=" in message
