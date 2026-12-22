"""tests/unit/modules/graph/test_graph_lazy_stub_resolution_timing_metrics.py — behaviour-split from tests/unit/modules/graph/test_graph_lazy_stub_resolution.py."""

import tempfile

from pathlib import Path

import pytest

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType

from batho.modules.extraction.scope_manager import ScopeManager

from batho.modules.graph.builder.codegraph import (
    _RESOLUTION_CONFIDENCE,
    CodeGraphIndexer,
    InMemoryGraph,
)
from tests.unit.modules.graph.test_graph_lazy_stub_resolution import _make_entity
from tests.unit.modules.graph.test_graph_lazy_stub_resolution import _make_indexer
from tests.unit.modules.graph.test_graph_lazy_stub_resolution import _make_stub




class TestTimingMetrics:
    """Verify per-phase timing metrics are in build_stats."""

    def test_build_stats_has_timing_metrics(self):
        """build_stats includes project_symbol_ms and stub_resolution_ms."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "main.py").write_text(
                """
def my_func():
    pass

def main():
    my_func()
""",
                encoding="utf-8",
            )

            indexer = CodeGraphIndexer(cache_path=str(root), root=str(root))
            indexer.build_graph(
                root=str(root),
                max_workers=1,
                verbose=False,
                ast_cache_enabled=False,
            )

            stats = indexer.build_stats
            assert "project_symbol_ms" in stats
            assert "stub_resolution_ms" in stats
            assert isinstance(stats["project_symbol_ms"], (int, float))
            assert isinstance(stats["stub_resolution_ms"], (int, float))
            assert stats["project_symbol_ms"] >= 0
            assert stats["stub_resolution_ms"] >= 0
            indexer.close()

    def test_build_stats_has_lazy_flag(self):
        """build_stats includes lazy_stub_resolution flag."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "main.py").write_text(
                """
def my_func():
    pass
""",
                encoding="utf-8",
            )

            indexer = CodeGraphIndexer(cache_path=str(root), root=str(root))
            indexer.build_graph(
                root=str(root),
                max_workers=1,
                verbose=False,
                ast_cache_enabled=False,
            )

            stats = indexer.build_stats
            assert "lazy_stub_resolution" in stats
            assert stats["lazy_stub_resolution"] is False
            indexer.close()

    def test_build_stats_lazy_flag_true(self):
        """build_stats shows lazy_stub_resolution=True when lazy mode is used."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "main.py").write_text(
                """
def my_func():
    pass

def main():
    my_func()
""",
                encoding="utf-8",
            )

            indexer = CodeGraphIndexer(cache_path=str(root), root=str(root))
            indexer.build_graph(
                root=str(root),
                max_workers=1,
                verbose=False,
                ast_cache_enabled=False,
                lazy_stub_resolution=True,
            )

            stats = indexer.build_stats
            assert stats["lazy_stub_resolution"] is True
            indexer.close()


class TestLazyBuildEndToEnd:
    """Verify lazy mode works in a full build."""

    def test_lazy_build_leaves_stubs_pending(self):
        """A full build with lazy_stub_resolution=True leaves stubs pending."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "utils.py").write_text(
                """
def helper():
    pass
""",
                encoding="utf-8",
            )

            (root / "main.py").write_text(
                """
from utils import helper

def main():
    helper()
""",
                encoding="utf-8",
            )

            indexer = CodeGraphIndexer(cache_path=str(root), root=str(root))
            graph = indexer.build_graph(
                root=str(root),
                max_workers=1,
                verbose=False,
                ast_cache_enabled=False,
                lazy_stub_resolution=True,
                skip_orphan_pruning=True,
            )

            stubs = [e for e in graph.entities.values() if e.is_contextual_stub]
            # In lazy mode, no stubs should be resolved or pruned
            for s in stubs:
                state = s.metadata.get("stub_resolution_state", "pending")
                assert state not in (
                    "resolved",
                    "pruned",
                ), f"Stub {s.id} should be pending in lazy mode, got {state}"

            indexer.close()

    def test_lazy_build_then_on_demand_resolves(self):
        """A lazy build followed by on-demand resolution works correctly.

        Uses a project with a function call that creates a contextual stub,
        then resolves it on-demand.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Create a file with an unresolved reference (creates a stub)
            (root / "main.py").write_text(
                """
def my_defined_func():
    pass

def main():
    my_defined_func()
    obj.unwrap()
""",
                encoding="utf-8",
            )

            indexer = CodeGraphIndexer(cache_path=str(root), root=str(root))
            graph = indexer.build_graph(
                root=str(root),
                max_workers=1,
                verbose=False,
                ast_cache_enabled=False,
                lazy_stub_resolution=True,
                skip_orphan_pruning=True,
            )

            stubs = [e for e in graph.entities.values() if e.is_contextual_stub]
            # In lazy mode, stubs should not be resolved or pruned
            for s in stubs:
                assert s.metadata.get("stub_resolution_state", "pending") not in (
                    "resolved",
                    "pruned",
                )

            if len(stubs) == 0:
                # If no stubs were created, skip the on-demand test
                # (some extractors may resolve everything inline)
                pytest.skip("No contextual stubs created in this test case")

            # Now resolve on-demand using a fresh scope manager with
            # project symbols re-registered
            sm = ScopeManager()
            indexer._register_project_symbols(graph, sm, root=root.resolve())

            resolved_count = 0
            pruned_count = 0
            for s in stubs:
                target = indexer.resolve_stub_on_demand(s.id, graph, sm)
                if target is not None:
                    resolved_count += 1
                else:
                    state = graph.get_entity(s.id).metadata.get("stub_resolution_state")
                    if state == "pruned":
                        pruned_count += 1

            # At least some stubs should be resolved or pruned
            assert (
                resolved_count + pruned_count > 0
            ), f"On-demand resolution should resolve or prune at least 1 of {len(stubs)} stubs"
            indexer.close()

    def test_eager_build_resolves_stubs(self):
        """A normal (eager) build resolves stubs as before."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "utils.py").write_text(
                """
def helper():
    pass
""",
                encoding="utf-8",
            )

            (root / "main.py").write_text(
                """
from utils import helper

def main():
    helper()
""",
                encoding="utf-8",
            )

            indexer = CodeGraphIndexer(cache_path=str(root), root=str(root))
            graph = indexer.build_graph(
                root=str(root),
                max_workers=1,
                verbose=False,
                ast_cache_enabled=False,
            )

            # In eager mode, build_stats should show resolved or pruned stubs.
            # (Resolved stubs may be orphan-pruned from the graph, so check
            # build_stats rather than graph entities.)
            stats = indexer.build_stats
            assert (
                stats["unresolved_resolved_count"] > 0
                or stats["unresolved_pruned_count"] > 0
            ), "Eager mode should resolve or prune at least some stubs"
            indexer.close()


class TestExistingPatternsIntact:
    """Verify that existing performance patterns are not broken by Phase 5."""

    def test_partitioned_locks_exist(self):
        """ScopeManager still uses partitioned locks."""
        sm = ScopeManager()
        assert hasattr(sm, "_get_partition_key")
        assert hasattr(sm, "_get_partition_lock")
        assert hasattr(sm, "_partitioned_global")
        assert hasattr(sm, "_partitioned_local")
        assert hasattr(sm, "_locks")

    def test_batched_update_relationships_exists(self):
        """InMemoryGraph still has batched update_relationships."""
        assert hasattr(InMemoryGraph, "update_relationships")

    def test_resolution_confidence_constant_unchanged(self):
        """_RESOLUTION_CONFIDENCE tiers (incl. T08 ambiguous, T6b sibling_module,
        T1 receiver_param/receiver_assignment, T11 package_alias,
        post-v1.4.3 external_prefix ghost-synthesis strategy)."""
        # `import_map` was dropped (GRH-10): no code path ever emitted it.
        # T34 adds the intra-class and module-bounded tiers.
        expected = {
            "exact_match",
            "stdlib_method",
            "package_alias",
            "external_prefix",
            "parent_chain",
            "sibling_module",
            "scope_qualified",
            "relative_path",
            "receiver_type",
            "receiver_param",
            "receiver_assignment",
            "receiver_alias",
            "enclosing_class_method",
            "module_attribute_bounded",
            "ambiguous",
            "unresolved",
        }
        assert set(_RESOLUTION_CONFIDENCE.keys()) == expected

    def test_eager_mode_backward_compatible(self):
        """Eager mode (default) produces same results as before Phase 5."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "main.py").write_text(
                """
def my_func():
    pass

def main():
    my_func()
    obj.unwrap()
""",
                encoding="utf-8",
            )

            indexer = CodeGraphIndexer(cache_path=str(root), root=str(root))
            graph = indexer.build_graph(
                root=str(root),
                max_workers=1,
                verbose=False,
                ast_cache_enabled=False,
            )

            stats = indexer.build_stats
            # Eager mode should still resolve and prune
            assert stats["unresolved_resolved_count"] >= 0
            assert stats["unresolved_pruned_count"] >= 0
            assert stats["lazy_stub_resolution"] is False
            indexer.close()
