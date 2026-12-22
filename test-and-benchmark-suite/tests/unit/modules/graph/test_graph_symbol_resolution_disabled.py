"""ARCH-GRAPH-016 behavioral regression: honor symbol_resolution.enabled=false.

Wave 2A owns the codegraph behavior; Wave 2G owns config-schema/docs cleanup.
"""

from __future__ import annotations

import copy
from pathlib import Path
from unittest.mock import patch

import batho.modules.graph.builder.codegraph as cg
from batho.core.config import (
    ConfigRootNotSetError,
    get_active_root,
    get_config_cached,
    set_active_root,
)


def test_disabled_symbol_resolution_skips_stub_pass(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.py").write_text(
        "def f():\n    return external_mod.do_work()\n", encoding="utf-8"
    )

    calls: list[bool] = []
    real_resolve = cg.CodeGraphIndexer.resolve_contextual_stubs

    def _spy(self, graph, scope_manager, lazy=False):
        calls.append(lazy)
        return real_resolve(self, graph, scope_manager, lazy=lazy)

    try:
        previous_root = get_active_root()
    except ConfigRootNotSetError:
        previous_root = None
    set_active_root(root)
    cfg = copy.deepcopy(get_config_cached())
    cfg.setdefault("bsg", {}).setdefault("symbol_resolution", {})["enabled"] = False
    with (
        patch.object(cg.CodeGraphIndexer, "resolve_contextual_stubs", _spy),
        patch.object(cg, "resolve_runtime_config", return_value=cfg),
    ):
        indexer = cg.CodeGraphIndexer(cache_path=str(root), root=str(root))
        graph = indexer.build_graph(root=str(root), max_workers=1, write_callback=None)
        try:
            assert calls == []
            assert indexer.build_stats.get("symbol_resolution_enabled") is False
            assert indexer.build_stats.get("unresolved_resolved_count") == 0
            assert indexer.build_stats.get("stub_resolution_ms") == 0.0
            stubs = [
                ent
                for ent in graph.entities.values()
                if getattr(ent, "is_contextual_stub", False)
            ]
            assert stubs
            assert all(
                ent.metadata.get("stub_resolution_state") != "resolved" for ent in stubs
            )
        finally:
            indexer.close()
            set_active_root(previous_root)
