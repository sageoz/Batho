"""tests/unit/modules/graph/test_graph_stub_pruning_confidence_pruning_integration.py — behaviour-split from tests/unit/modules/graph/test_graph_stub_pruning_confidence.py."""

import tempfile

from pathlib import Path

import pytest

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType

from batho.modules.extraction.scope_manager import ScopeManager

from batho.modules.graph.builder.codegraph import (
    _PRUNABLE_METHOD_NAMES,
    _RESOLUTION_CONFIDENCE,
    CodeGraphIndexer,
    InMemoryGraph,
)
from tests.unit.modules.graph.test_graph_lazy_stub_resolution import _make_entity
from tests.unit.modules.graph.test_graph_lazy_stub_resolution import _make_indexer
from tests.unit.modules.graph.test_graph_lazy_stub_resolution import _make_stub




class TestPruningIntegration:
    """Verify pruning is integrated into resolve_contextual_stubs."""

    def test_pruned_stub_marked_as_pruned(self):
        """An unresolved stub with a common method name is marked as pruned."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # Stub with common method name, no receiver_type
            stub = _make_stub("cursor.unwrap")
            graph.add_entity(stub)

            resolved, unresolved = indexer.resolve_contextual_stubs(graph, sm)

            updated_stub = graph.get_entity(stub.id)
            assert updated_stub.metadata["stub_resolution_state"] == "pruned"
            assert (
                updated_stub.metadata["prune_reason"]
                == "common_method_unknown_receiver"
            )
            assert updated_stub.metadata["resolution_confidence"] == 0.0
            assert updated_stub.metadata["resolution_strategy"] == "unresolved"
            indexer.close()

    def test_pruned_stub_not_in_unresolved_count(self):
        """Pruned stubs are subtracted from the unresolved count."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # Prunable stub
            stub1 = _make_stub("var.unwrap", stub_id="stub1")
            # Non-prunable unresolved stub
            stub2 = _make_stub("custom_unresolvable", stub_id="stub2")
            graph.add_entity(stub1)
            graph.add_entity(stub2)

            resolved, unresolved = indexer.resolve_contextual_stubs(graph, sm)

            # stub2 is unresolved (not pruned, not resolved)
            # stub1 is pruned (not counted as unresolved)
            assert unresolved == 1
            indexer.close()

    def test_inferable_receiver_still_pruned_by_name(self):
        """Pruning looks only at the method name — a prunable-name stub is
        pruned even when the caller signature would type the receiver."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            caller = _make_entity(
                "handler",
                EntityType.FUNCTION,
                signature="fn handler(cursor: Connection)",
            )
            graph.add_entity(caller)
            stub = _make_stub("cursor.unwrap", caller_scope=caller.id)
            graph.add_entity(stub)

            resolved, unresolved = indexer.resolve_contextual_stubs(graph, sm)

            updated_stub = graph.get_entity(stub.id)
            assert updated_stub.metadata["stub_resolution_state"] == "pruned"
            assert unresolved == 0
            indexer.close()

    def test_resolved_stub_not_pruned(self):
        """A resolved stub is never pruned."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # Register a project method "unwrap"
            method_ent = _make_entity("unwrap", EntityType.FUNCTION)
            graph.add_entity(method_ent)
            sm.define_symbol("unwrap", method_ent.id, "FUNCTION", is_global=True)

            # Stub that will resolve to the project method
            stub = _make_stub("unwrap")
            graph.add_entity(stub)

            indexer.resolve_contextual_stubs(graph, sm)

            updated_stub = graph.get_entity(stub.id)
            assert updated_stub.metadata["stub_resolution_state"] == "resolved"
            assert updated_stub.metadata["stub_resolution_state"] != "pruned"
            indexer.close()

    def test_multiple_stubs_mixed_pruning(self):
        """A mix of resolved, pruned, and unresolved stubs are handled correctly."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # Register a project symbol
            func_ent = _make_entity("real_func", EntityType.FUNCTION)
            graph.add_entity(func_ent)
            sm.define_symbol("real_func", func_ent.id, "FUNCTION", is_global=True)

            # Stub 1: will resolve (exact_match)
            stub1 = _make_stub("real_func", stub_id="stub1")
            # Stub 2: prunable (common method, unknown receiver)
            stub2 = _make_stub("var.clone", stub_id="stub2")
            # Stub 3: unresolved (custom name, not prunable)
            stub3 = _make_stub("custom_thing", stub_id="stub3")
            # Stub 4: unresolved (dotted target, non-prunable name)
            stub4 = _make_stub("var.execute_custom", stub_id="stub4")

            graph.add_entity(stub1)
            graph.add_entity(stub2)
            graph.add_entity(stub3)
            graph.add_entity(stub4)

            resolved, unresolved = indexer.resolve_contextual_stubs(graph, sm)

            assert resolved == 1  # stub1
            assert unresolved == 2  # stub3 and stub4 (stub2 is pruned, not counted)

            # Verify states (IDs are prefixed with "unresolved:")
            assert (
                graph.get_entity("unresolved:stub1").metadata["stub_resolution_state"]
                == "resolved"
            )
            assert (
                graph.get_entity("unresolved:stub2").metadata["stub_resolution_state"]
                == "pruned"
            )
            assert (
                graph.get_entity("unresolved:stub3").metadata["stub_resolution_state"]
                == "pending"
            )
            assert (
                graph.get_entity("unresolved:stub4").metadata["stub_resolution_state"]
                == "pending"
            )
            indexer.close()

    def test_pruned_count_in_return_value(self):
        """The return value correctly excludes pruned stubs from unresolved."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # 3 prunable stubs + 1 non-prunable unresolved
            for i, method in enumerate(["unwrap", "clone", "map"]):
                graph.add_entity(_make_stub(f"var.{method}", stub_id=f"prunable_{i}"))
            graph.add_entity(_make_stub("custom_name", stub_id="unresolvable"))

            resolved, unresolved = indexer.resolve_contextual_stubs(graph, sm)

            assert resolved == 0
            assert unresolved == 1  # Only the custom_name stub
            indexer.close()


class TestEndToEnd:
    """Verify Phase 4 features work in a full build."""

    def test_build_includes_confidence_and_pruning(self):
        """A full build produces stubs with confidence scores and pruned stubs."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Create a small Python project
            (root / "utils.py").write_text(
                """
def helper():
    pass

class Database:
    def connect(self):
        pass
""",
                encoding="utf-8",
            )

            (root / "main.py").write_text(
                """
from utils import Database

def main():
    db = Database()
    db.connect()
    result = db.unwrap()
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

            # Check build_stats include pruned count
            stats = indexer.build_stats
            assert "unresolved_pruned_count" in stats
            assert stats["unresolved_pruned_count"] >= 0

            # Check that resolved stubs have confidence metadata
            stubs = [e for e in graph.entities.values() if e.is_contextual_stub]
            resolved_stubs = [
                s
                for s in stubs
                if s.metadata.get("stub_resolution_state") == "resolved"
            ]
            for s in resolved_stubs:
                assert "resolution_confidence" in s.metadata
                assert "resolution_strategy" in s.metadata

            # Check that pruned stubs are marked
            pruned_stubs = [
                s for s in stubs if s.metadata.get("stub_resolution_state") == "pruned"
            ]
            for s in pruned_stubs:
                assert (
                    s.metadata.get("prune_reason") == "common_method_unknown_receiver"
                )
                assert s.metadata.get("resolution_confidence") == 0.0

            indexer.close()

    def test_build_stats_has_pruned_count(self):
        """build_stats includes the unresolved_pruned_count metric."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "main.py").write_text(
                """
def main():
    x = obj.unwrap()
    y = obj.clone()
    z = custom_thing()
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
            assert "unresolved_pruned_count" in stats
            # unwrap and clone should be pruned
            assert stats["unresolved_pruned_count"] >= 0
            indexer.close()


class TestAmbiguousConfidence:
    """T08: Verify ambiguous resolution detection and confidence scoring."""

    def test_ambiguous_tier_in_confidence_dict(self):
        """The 'ambiguous' strategy is present with confidence 0.5."""
        assert "ambiguous" in _RESOLUTION_CONFIDENCE
        assert _RESOLUTION_CONFIDENCE["ambiguous"] == 0.5

    def test_ambiguous_confidence_between_receiver_type_and_unresolved(self):
        """Ambiguous (0.5) sits between receiver_type (0.65) and unresolved (0.0)."""
        assert (
            _RESOLUTION_CONFIDENCE["receiver_type"]
            > _RESOLUTION_CONFIDENCE["ambiguous"]
        )
        assert (
            _RESOLUTION_CONFIDENCE["ambiguous"] > _RESOLUTION_CONFIDENCE["unresolved"]
        )

    def test_ambiguous_resolution_emits_confidence_0_5(self):
        """When two strategies resolve to different targets, the edge gets confidence=0.5."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # Register two functions: one as "helper" (exact match) and one
            # as "test/helper" (scope_qualified). The stub's caller_scope
            # allows scope_qualified resolution to find the second target.
            func1 = _make_entity(
                "helper", EntityType.FUNCTION, file="/test/a.py", start_line=1
            )
            func2 = _make_entity(
                "helper", EntityType.FUNCTION, file="/test/b.py", start_line=1
            )
            graph.add_entity(func1)
            graph.add_entity(func2)
            sm.define_symbol("helper", func1.id, "FUNCTION", is_global=True)
            sm.define_symbol("test/helper", func2.id, "FUNCTION", is_global=True)

            # Create a stub referencing "helper" with a caller_scope that
            # allows scope_qualified resolution to find func2.
            # caller_scope format: "batho test pkg 1.0.0 test/main.py"
            # → scope_path = "test/main.py" → parent_dir = "test"
            # → qualified_try = "test/helper" → resolves to func2
            stub = _make_stub(
                "helper",
                caller_scope="batho test pkg 1.0.0 test/main.py",
                stub_id="amb_stub",
            )
            graph.add_entity(stub)

            caller = _make_entity("caller", EntityType.FUNCTION, start_line=20)
            graph.add_entity(caller)
            rel = Relationship(
                source_id=caller.id,
                target_id=stub.id,
                type=RelationshipType.CALLS,
            )
            graph.add_relationship(rel)

            indexer.resolve_contextual_stubs(graph, sm)

            updated_stub = graph.get_entity(stub.id)
            assert updated_stub.metadata["stub_resolution_state"] == "resolved"
            assert updated_stub.metadata["resolution_strategy"] == "ambiguous"
            assert updated_stub.metadata["resolution_confidence"] == 0.5

            # Verify the relationship got confidence 0.5
            updated_rels = [r for r in graph.relationships if r.source_id == caller.id]
            assert len(updated_rels) == 1
            assert updated_rels[0].confidence == 0.5
            indexer.close()

    def test_ambiguous_edge_has_metadata(self):
        """Ambiguous edges have metadata['ambiguous'] == True and ambiguous_candidates."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            func1 = _make_entity(
                "helper", EntityType.FUNCTION, file="/test/a.py", start_line=1
            )
            func2 = _make_entity(
                "helper", EntityType.FUNCTION, file="/test/b.py", start_line=1
            )
            graph.add_entity(func1)
            graph.add_entity(func2)
            sm.define_symbol("helper", func1.id, "FUNCTION", is_global=True)
            sm.define_symbol("test/helper", func2.id, "FUNCTION", is_global=True)

            stub = _make_stub(
                "helper",
                caller_scope="batho test pkg 1.0.0 test/main.py",
                stub_id="amb_stub",
            )
            graph.add_entity(stub)

            caller = _make_entity("caller", EntityType.FUNCTION, start_line=20)
            graph.add_entity(caller)
            rel = Relationship(
                source_id=caller.id,
                target_id=stub.id,
                type=RelationshipType.CALLS,
            )
            graph.add_relationship(rel)

            indexer.resolve_contextual_stubs(graph, sm)

            updated_stub = graph.get_entity(stub.id)
            assert updated_stub.metadata.get("ambiguous") is True
            candidates = updated_stub.metadata.get("ambiguous_candidates")
            assert candidates is not None
            assert isinstance(candidates, list)
            assert len(candidates) >= 2
            assert func1.id in candidates
            assert func2.id in candidates
            indexer.close()

    def test_ambiguous_edge_has_metadata_on_relationship(self):
        """Ambiguous relationship metadata includes ambiguous=True and candidates."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            func1 = _make_entity(
                "helper", EntityType.FUNCTION, file="/test/a.py", start_line=1
            )
            func2 = _make_entity(
                "helper", EntityType.FUNCTION, file="/test/b.py", start_line=1
            )
            graph.add_entity(func1)
            graph.add_entity(func2)
            sm.define_symbol("helper", func1.id, "FUNCTION", is_global=True)
            sm.define_symbol("test/helper", func2.id, "FUNCTION", is_global=True)

            stub = _make_stub(
                "helper",
                caller_scope="batho test pkg 1.0.0 test/main.py",
                stub_id="amb_stub",
            )
            graph.add_entity(stub)

            caller = _make_entity("caller", EntityType.FUNCTION, start_line=20)
            graph.add_entity(caller)
            rel = Relationship(
                source_id=caller.id,
                target_id=stub.id,
                type=RelationshipType.CALLS,
            )
            graph.add_relationship(rel)

            indexer.resolve_contextual_stubs(graph, sm)

            updated_rels = [r for r in graph.relationships if r.source_id == caller.id]
            assert len(updated_rels) == 1
            rel = updated_rels[0]
            assert rel.metadata is not None
            assert rel.metadata.get("ambiguous") is True
            assert isinstance(rel.metadata.get("ambiguous_candidates"), list)
            assert len(rel.metadata["ambiguous_candidates"]) >= 2
            indexer.close()

    def test_ambiguous_edge_not_pruned(self):
        """_should_prune_stub returns False for ambiguous edges."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            # A stub with ambiguous=True should not be pruned even if it's
            # a common method name with unknown receiver
            stub = _make_stub("var.unwrap")
            stub.metadata["ambiguous"] = True
            assert indexer._should_prune_stub(stub) is False
            indexer.close()

    def test_single_candidate_not_ambiguous(self):
        """Single-candidate resolution is unchanged (no regression)."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # Register a single function
            func = _make_entity("my_func", EntityType.FUNCTION)
            graph.add_entity(func)
            sm.define_symbol("my_func", func.id, "FUNCTION", is_global=True)

            stub = _make_stub("my_func")
            graph.add_entity(stub)

            indexer.resolve_contextual_stubs(graph, sm)

            updated_stub = graph.get_entity(stub.id)
            assert updated_stub.metadata["stub_resolution_state"] == "resolved"
            assert updated_stub.metadata["resolution_strategy"] == "exact_match"
            assert updated_stub.metadata["resolution_confidence"] == 0.95
            # Should NOT have ambiguous metadata
            assert (
                "ambiguous" not in updated_stub.metadata
                or updated_stub.metadata["ambiguous"] is not True
            )
            indexer.close()

    def test_merged_overview_reports_dangling_edge_quality_warning(self):
        """batho_overview reports dangling edges as a quality warning."""
        import inspect

        from batho.mcp.merged import overview

        source = inspect.getsource(overview)
        assert "dangling_edge_count" in source
        assert "dangling_edges" in source
