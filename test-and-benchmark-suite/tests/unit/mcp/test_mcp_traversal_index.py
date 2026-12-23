"""Unit coverage for the generation-scoped MCP traversal index."""

from __future__ import annotations

import weakref

import pyarrow as pa
import pytest

from batho.mcp import traversal as traversal_mod
from batho.mcp.traversal import TraversalIndex, get_traversal_index


class _FakeTraversalReader:
    def __init__(self, rows: list[dict], generation: int = 1):
        self.rows = rows
        self.generation = generation
        self.read_calls = 0

    def get_manifest(self) -> dict:
        return {"generation": self.generation}

    def read_table(self, logical_name: str) -> pa.Table:
        self.read_calls += 1
        assert logical_name == "rels_views"
        if not self.rows:
            return pa.table({})
        return pa.Table.from_pylist(self.rows)


class _NoopResolver:
    def resolve_symbol(self, entity_id: str) -> str | None:
        return None


def _install_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        traversal_mod, "get_resolver", lambda _reader: _NoopResolver()
    )


def test_traversal_index_caches_per_generation_and_handles_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_resolver(monkeypatch)
    reader = _FakeTraversalReader([])
    index = TraversalIndex(reader)
    adj, excluded = index.adjacency(
        relation_types=None,
        role_mask=None,
        confidence_threshold=None,
        direction="outgoing",
    )
    assert adj == {} and excluded == {}
    assert reader.read_calls == 1
    # same generation -> no reread
    index.adjacency(
        relation_types=None,
        role_mask=None,
        confidence_threshold=None,
        direction="outgoing",
    )
    assert reader.read_calls == 1
    # generation change invalidates and rereads
    reader.generation = 2
    index.adjacency(
        relation_types=None,
        role_mask=None,
        confidence_threshold=None,
        direction="outgoing",
    )
    assert reader.read_calls == 2


def test_traversal_index_filters_normalizes_and_caches_adjacency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_resolver(monkeypatch)
    rows = [
        {"source_id": "a", "target_id": "b", "relation_type": "CALLS", "roles": 1, "confidence": 0.9},
        {"source_id": "b", "target_id": "c", "relation_type": "IMPORTS", "roles": None, "confidence": None},
        {"source_id": "c", "target_id": "a", "relation_type": "RATIONALE_FOR", "roles": 1, "confidence": 0.5},
        {"source_id": "d", "target_id": "d", "relation_type": "CALLS", "roles": 1, "confidence": 1.0},
        {"source_id": "b", "target_id": "a", "relation_type": "CALLED_BY", "roles": None, "confidence": 0.7},
    ]
    reader = _FakeTraversalReader(rows)
    index = TraversalIndex(reader)
    adj, excluded = index.adjacency(
        relation_types=None,
        role_mask=None,
        confidence_threshold=None,
        direction="outgoing",
    )
    assert adj["a"][0] == ("b", "CALLS", "forward")
    assert ("c", "IMPORTS", "forward") in adj["b"]
    assert "RATIONALE_FOR" in excluded and excluded["RATIONALE_FOR"] == 1
    assert "d" not in adj  # self-loop dropped
    # cached result identity + filtered views
    again, _ = index.adjacency(
        relation_types=None,
        role_mask=None,
        confidence_threshold=None,
        direction="outgoing",
    )
    assert again is adj

    only_imports, _ = index.adjacency(
        relation_types=["IMPORTS"],
        role_mask=None,
        confidence_threshold=None,
        direction="incoming",
    )
    assert only_imports == {"c": [("b", "IMPORTS", "reverse")]}

    both, _ = index.adjacency(
        relation_types=["CALLS"],
        role_mask=1,
        confidence_threshold=0.8,
        direction="both",
    )
    assert both == {
        "a": [("b", "CALLS", "forward")],
        "b": [("a", "CALLS", "reverse")],
    }


def test_traversal_index_evicts_adjacency_cache_at_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_resolver(monkeypatch)
    reader = _FakeTraversalReader(
        [{"source_id": "a", "target_id": "b", "relation_type": "CALLS", "roles": None, "confidence": 1.0}]
    )
    index = TraversalIndex(reader)
    for relation_type in [f"T{i}" for i in range(traversal_mod._MAX_ADJACENCY_CACHE + 1)]:
        index.adjacency(
            relation_types=[relation_type],
            role_mask=None,
            confidence_threshold=None,
            direction="outgoing",
        )
    assert len(index._adjacency_cache) == 1


def test_get_traversal_index_returns_shared_instance_per_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_resolver(monkeypatch)
    reader = _FakeTraversalReader([])
    first = get_traversal_index(reader)
    assert get_traversal_index(reader) is first
    other = _FakeTraversalReader([])
    assert get_traversal_index(other) is not first
    assert weakref.ref(reader)() is reader
