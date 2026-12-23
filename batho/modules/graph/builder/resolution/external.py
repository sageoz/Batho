"""batho/modules/graph/builder/resolution/external.py — external endpoint materialization.

Single owner for synthesizing/registering external endpoints so every
resolution tier produces materialized, provenance-tagged targets
(ARCH-GRAPH-001 endpoint invariant).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from batho.core.schemas import Entity, EntityType
from batho.modules.extraction.scope_manager import ScopeManager

if TYPE_CHECKING:
    from batho.modules.graph.builder.protocol import GraphBackend


def _ensure_external_endpoint(
    graph: "GraphBackend",
    info: Any,
    name: str | None = None,
) -> "Entity | None":
    """Materialize a single external endpoint exactly once.

    Every resolved external target must have an entity so persisted edges
    never dangle. Heuristic prefix-synthesis hits carry distinct provenance
    (``is_heuristic`` / ``external_unverified``) so they are never
    indistinguishable from verified export-table hits (ARCH-GRAPH-001).
    """
    symbol_id = getattr(info, "symbol_id", "") or ""
    if not symbol_id:
        return None
    existing = graph.get_entity(symbol_id)
    if existing is not None:
        return existing
    heuristic = bool(getattr(info, "is_heuristic", False))
    metadata: dict[str, Any] = {
        "is_hollow": True,
        "is_external": True,
        "symbol_type": getattr(info, "symbol_type", "external") or "external",
        "scope_path": getattr(info, "scope_path", ""),
    }
    if heuristic:
        metadata["is_heuristic"] = True
        metadata["external_unverified"] = True
    ent = Entity.model_construct(
        id_override=symbol_id,
        name=name or symbol_id,
        type=EntityType.EXTERNAL_SYMBOL,
        file="",
        start_line=1,
        end_line=1,
        start_byte=0,
        end_byte=0,
        parent_id=None,
        raw_content=None,
        raw_bytes=None,
        metadata=metadata,
    )
    graph.add_entity(ent)
    return ent


def _register_synthesized_external(
    graph: "GraphBackend",
    scope_manager: ScopeManager,
    info: Any,
    name: str,
) -> None:
    """Shared registration+materialization for heuristic external synthesis.

    Used by both the resolution boundary (external_prefix) and the receiver
    member-synthesis branch so neither path can diverge on provenance or
    endpoint materialization.
    """
    heuristic = bool(getattr(info, "is_heuristic", False))
    if hasattr(scope_manager, "add_external_symbol"):
        scope_manager.add_external_symbol(
            name,
            info.symbol_id,
            "external",
            is_heuristic=heuristic,
        )
    _ensure_external_endpoint(graph, info, name=name)


def _is_namespaced_alias(name: str, siblings: set[str]) -> bool:
    """True when *name* is a ``{language}:{flat}`` lookup alias of a sibling.

    External symbols register both the flat key (``sys.argv``) and a
    language-namespaced key (``python:sys.argv``) against one symbol_id.
    Both must resolve, but only the flat key is a display name — sorting by
    name alone let the namespaced key win whenever it sorted first
    (``python:sys.argv`` < ``sys.argv``), which renamed every symbol whose
    flat name sorts after ``python:``.
    """
    _language, sep, flat = name.partition(":")
    return bool(sep) and flat in siblings


def _materialize_external_symbols(
    graph: "GraphBackend", scope_manager: ScopeManager
) -> int:
    """Create EXTERNAL_SYMBOL entities in the graph for all external symbols in the scope manager.

    Returns the number of external symbol entities created.
    """
    global_symbols = scope_manager.get_global_symbols()
    created = 0

    external_entries: list[tuple[str, str, str, dict[str, Any]]] = []
    names_by_symbol: dict[str, set[str]] = {}
    for partition in sorted(global_symbols):
        symbols_map = global_symbols[partition]
        for name in sorted(symbols_map):
            info = symbols_map[name]
            if not info.get("is_external", False):
                continue
            external_entries.append((info["symbol_id"], name, partition, info))
            names_by_symbol.setdefault(info["symbol_id"], set()).add(name)
    external_entries.sort(
        key=lambda item: (
            item[0],
            _is_namespaced_alias(item[1], names_by_symbol[item[0]]),
            item[1],
            item[2],
        )
    )

    for symbol_id, name, _partition, info in external_entries:
        # Skip if entity already exists in graph
        if symbol_id in graph.entities:
            continue
        heuristic = bool(info.get("is_heuristic", False))
        ent = Entity.model_construct(
            id_override=symbol_id,
            name=name,
            type=EntityType.EXTERNAL_SYMBOL,
            file="",
            start_line=1,
            end_line=1,
            start_byte=0,
            end_byte=0,
            parent_id=None,
            raw_content=None,
            raw_bytes=None,
            metadata={
                "is_hollow": True,
                "is_external": True,
                "symbol_type": info.get("symbol_type", "external"),
                "scope_path": info.get("scope_path", ""),
                "is_heuristic": heuristic,
                "external_unverified": heuristic,
            },
        )
        graph.add_entity(ent)
        created += 1

    return created


# Public names for cross-package consumers.
ensure_external_endpoint = _ensure_external_endpoint
register_synthesized_external = _register_synthesized_external
materialize_external_symbols = _materialize_external_symbols
