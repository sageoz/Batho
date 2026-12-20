"""tests/determinism/test_arch_graph_010_duplicate_symbols.py — duplicate-symbol collision probes.

ARCH-GRAPH-010 regression probes: duplicate simple project symbols keep
collision sets in ScopeManager, never resolve to an insertion-order 0.95
exact_match winner, and resolve identically across registration orders.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from batho.core.schemas import Entity, EntityType
from batho.modules.extraction.scope_manager import ScopeManager
from tests.determinism.support import (
    clear_artifact,
    copy_fixture,
    read_active_table,
    run_build_subprocess,
)


def test_arch_graph_010_duplicate_symbol_not_unambiguous_exact_match(tmp_path: Path) -> None:
    repo = copy_fixture("duplicate_symbols", tmp_path / "repo")
    clear_artifact(repo)
    run_build_subprocess(repo, seed=0)

    rels = read_active_table(repo, "rels_views")
    call_edges = [
        row
        for row in rels
        if "use_c/caller_c" in str(row.get("source_id", ""))
        and row.get("relation_type") == "CALLS"
    ]
    assert call_edges, "fixture caller_c must emit a CALLS edge to helper"
    edge = call_edges[0]
    metadata = json.loads(edge.get("metadata_json") or "{}")
    target = str(edge.get("target_id", ""))
    project_winner = target.endswith("/helper().") and not target.startswith("unresolved:")
    marked_ambiguous = bool(metadata.get("ambiguous")) or bool(
        metadata.get("ambiguous_candidates")
    )
    assert not (
        project_winner
        and not marked_ambiguous
        and float(edge.get("confidence") or 0.0) >= 0.9
    ), (
        "duplicate helper symbols collapsed into an unambiguous exact_match: "
        f"target={target!r} confidence={edge.get('confidence')!r} metadata={metadata!r}"
    )


def test_arch_graph_010_scope_manager_registration_order_independent() -> None:
    def _resolve(order: tuple[str, ...]) -> str | None:
        scope_manager = ScopeManager()
        for symbol_id in order:
            scope_manager.define_symbol("helper", symbol_id, "FUNCTION", is_global=True)
        resolved = scope_manager.resolve_symbol("helper")
        return resolved.symbol_id if resolved is not None else None

    forward = _resolve(("entity-a-helper", "entity-b-helper"))
    reversed_order = _resolve(("entity-b-helper", "entity-a-helper"))
    assert forward == reversed_order, (
        "duplicate simple-name registration order changes resolution: "
        f"{forward!r} != {reversed_order!r}"
    )
