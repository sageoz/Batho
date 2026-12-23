"""batho/modules/graph/builder/resolution/context.py — per-build resolution state.

One :class:`ResolutionContext` exists per build (or per direct resolution
session); ``CodeGraphIndexer`` replaces it at every build boundary so rewrite
channels never leak across builds (ARCH-GRAPH-005). Lazy caches are keyed by
a weak graph reference plus monotonic graph revision counters — never by
``id(graph)`` alone or by entity count.
"""

from __future__ import annotations

import weakref
from dataclasses import dataclass, field
from typing import Any

from batho.core.schemas import Entity


@dataclass(slots=True)
class ResolutionContext:
    """Mutable resolution channels and caches for one build."""

    stub_resolutions: dict[str, tuple[str, float, dict[str, Any]]] = field(
        default_factory=dict
    )
    stub_entity_meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    stub_strategy_meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    lazy_module_map: tuple[Any, ...] | None = None
    lazy_class_index: tuple[Any, ...] | None = None
    lazy_hierarchy_map: tuple[Any, ...] | None = None
    lazy_hierarchy_evidence: tuple[Any, ...] | None = None
    lazy_resolution_maps: tuple[Any, ...] | None = None
    cached_resolution_confidence: dict[str, float] | None = None
    cached_prunable_methods: frozenset[str] | None = None


def graph_revision_key(
    graph: Any, *, include_relationships: bool = False
) -> tuple[int, ...] | None:
    """Revision key for graph-derived caches, or None when unsupported.

    A graph that does not expose ``entity_structure_version`` cannot prove
    its derived indexes are current; callers must skip caching rather than
    fall back to a length/id key that goes stale on same-size replacement.
    """
    entity_version = getattr(graph, "entity_structure_version", None)
    if entity_version is None:
        return None
    key = (int(entity_version),)
    if include_relationships:
        relationship_version = getattr(graph, "relationship_version", None)
        if relationship_version is None:
            return None
        key += (int(relationship_version),)
    return key


def make_graph_ref(graph: Any) -> Any:
    """Weak reference to *graph*, or None if the object is not weakref-able."""
    try:
        return weakref.ref(graph)
    except TypeError:
        return None


def cache_matches(
    entry: tuple[Any, ...] | None,
    graph: Any,
    version: tuple[int, ...] | None,
) -> bool:
    """Whether a cached ``(ref, version, payload)`` entry is current."""
    if entry is None or version is None:
        return False
    ref, cached_version = entry[0], entry[1]
    if cached_version != version:
        return False
    return ref() is graph


def cache_entry(
    graph: Any, version: tuple[int, ...], payload: Any
) -> tuple[Any, ...] | None:
    """Build a weak-ref cache entry, or None when caching is unsupported."""
    ref = make_graph_ref(graph)
    if ref is None:
        return None
    return (ref, version, payload)
