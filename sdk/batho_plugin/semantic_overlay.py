"""batho_plugin/semantic_overlay.py — semantic tag/edge overlay entry.

Applies inferred semantic tags and semantic relationship derivations to a
graph in-place, returning deterministic counters.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from batho_plugin.semantic_edges import (
    _append_semantic_relations,
    _derive_semantic_relations,
)
from batho_plugin.semantic_tags import _apply_semantic_usn_tags

from batho.utils.logging import get_logger

if TYPE_CHECKING:
    from batho.modules.graph.builder.protocol import GraphBackend

_LOGGER = get_logger(__name__, component="bsg_rules")


def apply_semantic_overlay(
    graph: "GraphBackend",
    root_path: Path,
    logger: Any | None = None,
) -> dict[str, int]:
    """Infer semantic tags and derive semantic relationships in-place.

    This can be applied independently of rule execution to make semantic
    relationships available to downstream indexing and rendering stages.
    """

    log = logger or _LOGGER
    semantic_tags_added = 0
    semantic_edges_added = 0

    try:
        semantic_tags_added = _apply_semantic_usn_tags(graph=graph, root_path=root_path)
        semantic_relations = _derive_semantic_relations(graph)
        semantic_edges_added = _append_semantic_relations(
            graph=graph, relations=semantic_relations
        )
    except Exception as exc:
        log.warning("bsg_semantic_overlay_failed", error=str(exc))

    return {
        "semantic_tags_added": semantic_tags_added,
        "semantic_edges_added": semantic_edges_added,
    }
