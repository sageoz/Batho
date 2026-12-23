"""batho/mcp/traversal.py — per-generation traversal index for trace_path.

Caches the normalized, endpoint-redirected edge projection per reader
generation (keyed by the reader's manifest generation) and memoizes adjacency
lists per filter key. BFS then walks cached adjacency instead of rebuilding
Python adjacency from the full rels table on every call.
"""

from __future__ import annotations

import weakref
from typing import Any

from batho.core.schemas import DEPRECATED_RELATIONSHIP_TYPES
from batho.mcp._support import (
    TRACE_EDGE_PRIORITY,
    TRACE_TRAVERSABLE_RELATIONS,
    manifest_gen,
)
from batho.mcp.entity_resolution import get_resolver, redirect_endpoint
from batho.mcp.graph_builder import normalize_legacy_rel_rows

_MAX_ADJACENCY_CACHE = 16
_INDEX_CACHE: weakref.WeakKeyDictionary[Any, TraversalIndex] = (
    weakref.WeakKeyDictionary()
)


class TraversalIndex:
    """Generation-scoped normalized edge projection + adjacency memo."""

    __slots__ = ("_reader", "_generation", "_edges", "_adjacency_cache")

    def __init__(self, reader: Any) -> None:
        self._reader = reader
        self._generation: int | None = None
        self._edges: tuple[tuple[str, str, str, int | None, float | None], ...] = ()
        self._adjacency_cache: dict[
            tuple[tuple[str, ...] | None, int | None, float | None, str],
            tuple[dict[str, list[tuple[str, str, str]]], dict[str, int]],
        ] = {}

    def _ensure(self) -> None:
        generation = manifest_gen(self._reader)
        if self._generation == generation and (
            self._generation is not None or self._edges
        ):
            return
        table = self._reader.read_table("rels_views")
        if table.num_rows == 0:
            self._edges = ()
            self._generation = generation
            self._adjacency_cache.clear()
            return
        columns = table.column_names
        rows = table.select(
            [
                c
                for c in (
                    "source_id",
                    "target_id",
                    "relation_type",
                    "roles",
                    "confidence",
                )
                if c in columns
            ]
        ).to_pylist()
        normalized = normalize_legacy_rel_rows(rows)
        resolver = get_resolver(self._reader)
        redirect_cache: dict[str, str] = {}

        def _redirect(eid: str) -> str:
            return redirect_endpoint(resolver, eid, redirect_cache)

        edges: list[tuple[str, str, str, int | None, float | None]] = []
        for rel in normalized:
            sid = _redirect(str(rel.get("source_id", "")))
            tid = _redirect(str(rel.get("target_id", "")))
            if sid == tid:
                continue
            roles = rel.get("roles")
            conf = rel.get("confidence")
            edges.append(
                (
                    sid,
                    tid,
                    str(rel.get("relation_type", "")),
                    roles if isinstance(roles, int) else None,
                    float(conf) if conf is not None else None,
                )
            )
        self._edges = tuple(edges)
        self._generation = generation
        self._adjacency_cache.clear()

    def adjacency(
        self,
        *,
        relation_types: list[str] | None,
        role_mask: int | None,
        confidence_threshold: float | None,
        direction: str,
    ) -> tuple[dict[str, list[tuple[str, str, str]]], dict[str, int]]:
        self._ensure()
        key = (
            tuple(relation_types) if relation_types else None,
            role_mask,
            confidence_threshold,
            direction,
        )
        cached = self._adjacency_cache.get(key)
        if cached is not None:
            return cached
        requested = set(relation_types) if relation_types else None
        adjacency: dict[str, list[tuple[str, str, str]]] = {}
        excluded_kinds: dict[str, int] = {}
        for sid, tid, rt, roles, conf in self._edges:
            if requested is not None and rt not in requested:
                continue
            if role_mask is not None and ((roles or 0) & role_mask) == 0:
                continue
            effective_conf = 1.0 if conf is None else conf
            if (
                confidence_threshold is not None
                and effective_conf < confidence_threshold
            ):
                continue
            if rt not in TRACE_TRAVERSABLE_RELATIONS:
                # DEPRECATED inverse types were normalized above; any remaining
                # non-traversable kind is reported as excluded.
                if rt not in DEPRECATED_RELATIONSHIP_TYPES:
                    excluded_kinds[rt] = excluded_kinds.get(rt, 0) + 1
                continue
            if direction == "outgoing":
                adjacency.setdefault(sid, []).append((tid, rt, "forward"))
            elif direction == "incoming":
                adjacency.setdefault(tid, []).append((sid, rt, "reverse"))
            else:
                adjacency.setdefault(sid, []).append((tid, rt, "forward"))
                adjacency.setdefault(tid, []).append((sid, rt, "reverse"))
        for edges in adjacency.values():
            edges.sort(key=lambda e: (TRACE_EDGE_PRIORITY.get(e[1], 99), e[0]))
        result = (adjacency, excluded_kinds)
        if len(self._adjacency_cache) >= _MAX_ADJACENCY_CACHE:
            self._adjacency_cache.clear()
        self._adjacency_cache[key] = result
        return result


def get_traversal_index(reader: Any) -> TraversalIndex:
    """Return the per-reader TraversalIndex (created once per reader)."""
    index = _INDEX_CACHE.get(reader)
    if index is None:
        index = TraversalIndex(reader)
        _INDEX_CACHE[reader] = index
    return index
