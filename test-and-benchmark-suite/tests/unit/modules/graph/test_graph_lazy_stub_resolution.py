"""tests/unit/modules/graph/test_graph_lazy_stub_resolution.py — behaviour-split from tests/unit/modules/graph/test_graph_lazy_stub_resolution.py."""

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

def _make_entity(
    name: str,
    entity_type: EntityType,
    file: str = "/test/main.py",
    start_line: int = 1,
    signature: str | None = None,
    metadata: dict | None = None,
    id_override: str | None = None,
) -> Entity:
    return Entity(
        type=entity_type,
        name=name,
        file=file,
        start_line=start_line,
        end_line=start_line,
        metadata=metadata or {},
        signature=signature,
        id_override=id_override or f"batho test pkg 1.0.0 {file}/{name}#{start_line}",
    )

def _make_stub(
    target_name: str,
    caller_scope: str = "batho test pkg 1.0.0 /test/main.py",
    receiver_var: str | None = None,
    file: str = "/test/main.py",
    line: int = 10,
    stub_id: str | None = None,
) -> Entity:
    """Create a contextual stub entity."""
    if receiver_var is None and "." in target_name:
        receiver_var = target_name.split(".")[0]
    if stub_id is None:
        stub_id = f"unresolved:{caller_scope}::{target_name}"
    else:
        stub_id = f"unresolved:{stub_id}"
    meta = {
        "reference_type": "calls",
        "resolution_reason": "contextual_stub",
        "stub_resolution_state": "pending",
        "caller_scope": caller_scope,
        "target_name": target_name,
        "receiver_var": receiver_var,
    }
    return Entity(
        type=EntityType.EXTERNAL_SYMBOL,
        name=target_name,
        file=file,
        start_line=line,
        end_line=line,
        metadata=meta,
        id_override=stub_id,
    )

def _make_indexer(tmp_dir: str) -> CodeGraphIndexer:
    return CodeGraphIndexer(cache_path=tmp_dir, root=tmp_dir)

class TestLazyMode:
    """Verify lazy mode skips upfront resolution."""

    def test_lazy_mode_returns_zero_resolved(self):
        """In lazy mode, resolve_contextual_stubs returns 0 resolved."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # Register a project symbol
            func_ent = _make_entity("my_func", EntityType.FUNCTION)
            graph.add_entity(func_ent)
            sm.define_symbol("my_func", func_ent.id, "FUNCTION", is_global=True)

            # Create a stub that would resolve in eager mode
            stub = _make_stub("my_func")
            graph.add_entity(stub)

            resolved, unresolved = indexer.resolve_contextual_stubs(
                graph, sm, lazy=True
            )

            assert resolved == 0
            assert unresolved == 1  # 1 pending stub
            indexer.close()

    def test_lazy_mode_leaves_stubs_pending(self):
        """In lazy mode, stubs remain in 'pending' state."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            func_ent = _make_entity("my_func", EntityType.FUNCTION)
            graph.add_entity(func_ent)
            sm.define_symbol("my_func", func_ent.id, "FUNCTION", is_global=True)

            stub = _make_stub("my_func")
            graph.add_entity(stub)

            indexer.resolve_contextual_stubs(graph, sm, lazy=True)

            updated_stub = graph.get_entity(stub.id)
            assert updated_stub.metadata["stub_resolution_state"] == "pending"
            indexer.close()

    def test_lazy_mode_no_relationship_changes(self):
        """In lazy mode, relationships are not rewritten."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            func_ent = _make_entity("my_func", EntityType.FUNCTION)
            graph.add_entity(func_ent)
            sm.define_symbol("my_func", func_ent.id, "FUNCTION", is_global=True)

            stub = _make_stub("my_func")
            graph.add_entity(stub)

            caller = _make_entity("caller", EntityType.FUNCTION, start_line=20)
            graph.add_entity(caller)
            rel = Relationship(
                source_id=caller.id,
                target_id=stub.id,
                type=RelationshipType.CALLS,
            )
            graph.add_relationship(rel)

            indexer.resolve_contextual_stubs(graph, sm, lazy=True)

            # Relationship should still point to the stub, not the target
            updated_rels = [r for r in graph.relationships if r.source_id == caller.id]
            assert len(updated_rels) == 1
            assert updated_rels[0].target_id == stub.id
            indexer.close()

    def test_eager_mode_still_resolves(self):
        """Eager mode (default) still resolves stubs as before."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            func_ent = _make_entity("my_func", EntityType.FUNCTION)
            graph.add_entity(func_ent)
            sm.define_symbol("my_func", func_ent.id, "FUNCTION", is_global=True)

            stub = _make_stub("my_func")
            graph.add_entity(stub)

            resolved, unresolved = indexer.resolve_contextual_stubs(
                graph, sm, lazy=False
            )

            assert resolved == 1
            assert unresolved == 0
            indexer.close()

    def test_lazy_mode_with_no_stubs(self):
        """Lazy mode with no stubs returns (0, 0)."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            resolved, unresolved = indexer.resolve_contextual_stubs(
                graph, sm, lazy=True
            )

            assert resolved == 0
            assert unresolved == 0
            indexer.close()

    def test_lazy_mode_with_multiple_stubs(self):
        """Lazy mode counts all pending stubs correctly."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            for i in range(5):
                graph.add_entity(_make_stub(f"func_{i}", stub_id=f"stub_{i}"))

            resolved, unresolved = indexer.resolve_contextual_stubs(
                graph, sm, lazy=True
            )

            assert resolved == 0
            assert unresolved == 5
            indexer.close()

    def test_lazy_mode_does_not_prune(self):
        """Lazy mode does not prune stubs (pruning happens on-demand)."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # Prunable stub (common method, unknown receiver)
            stub = _make_stub("var.unwrap")
            graph.add_entity(stub)

            indexer.resolve_contextual_stubs(graph, sm, lazy=True)

            updated_stub = graph.get_entity(stub.id)
            # Should remain pending, not pruned
            assert updated_stub.metadata["stub_resolution_state"] == "pending"
            indexer.close()


class TestOnDemandResolution:
    """Verify resolve_stub_on_demand resolves individual stubs."""

    def test_on_demand_resolves_pending_stub(self):
        """resolve_stub_on_demand resolves a pending stub."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            func_ent = _make_entity("my_func", EntityType.FUNCTION)
            graph.add_entity(func_ent)
            sm.define_symbol("my_func", func_ent.id, "FUNCTION", is_global=True)

            stub = _make_stub("my_func")
            graph.add_entity(stub)

            # First, build in lazy mode (stub stays pending)
            indexer.resolve_contextual_stubs(graph, sm, lazy=True)
            assert (
                graph.get_entity(stub.id).metadata["stub_resolution_state"] == "pending"
            )

            # Now resolve on-demand
            target_id = indexer.resolve_stub_on_demand(stub.id, graph, sm)

            assert target_id == func_ent.id
            updated_stub = graph.get_entity(stub.id)
            assert updated_stub.metadata["stub_resolution_state"] == "resolved"
            assert updated_stub.metadata["resolved_target_id"] == func_ent.id
            assert updated_stub.metadata["resolution_strategy"] == "exact_match"
            assert updated_stub.metadata["resolution_confidence"] == 0.95
            indexer.close()

    def test_on_demand_cache_hit(self):
        """resolve_stub_on_demand returns cached result for already-resolved stub."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            func_ent = _make_entity("my_func", EntityType.FUNCTION)
            graph.add_entity(func_ent)
            sm.define_symbol("my_func", func_ent.id, "FUNCTION", is_global=True)

            stub = _make_stub("my_func")
            graph.add_entity(stub)

            # Resolve eagerly first
            indexer.resolve_contextual_stubs(graph, sm, lazy=False)
            assert (
                graph.get_entity(stub.id).metadata["stub_resolution_state"]
                == "resolved"
            )

            # On-demand call should return cached target
            target_id = indexer.resolve_stub_on_demand(stub.id, graph, sm)
            assert target_id == func_ent.id
            indexer.close()

    def test_on_demand_unresolvable_stub(self):
        """resolve_stub_on_demand returns None for unresolvable stubs."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            stub = _make_stub("nonexistent_function")
            graph.add_entity(stub)

            target_id = indexer.resolve_stub_on_demand(stub.id, graph, sm)
            assert target_id is None
            indexer.close()

    def test_on_demand_prunes_common_method(self):
        """resolve_stub_on_demand prunes common method stubs on unknown receivers."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            stub = _make_stub("var.unwrap")
            graph.add_entity(stub)

            target_id = indexer.resolve_stub_on_demand(stub.id, graph, sm)
            assert target_id is None

            updated_stub = graph.get_entity(stub.id)
            assert updated_stub.metadata["stub_resolution_state"] == "pruned"
            assert (
                updated_stub.metadata["prune_reason"]
                == "common_method_unknown_receiver"
            )
            indexer.close()

    def test_on_demand_nonexistent_stub(self):
        """resolve_stub_on_demand returns None for nonexistent stub IDs."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            target_id = indexer.resolve_stub_on_demand("nonexistent_id", graph, sm)
            assert target_id is None
            indexer.close()

    def test_on_demand_non_stub_entity(self):
        """resolve_stub_on_demand returns None for non-stub entities."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            func_ent = _make_entity("my_func", EntityType.FUNCTION)
            graph.add_entity(func_ent)

            target_id = indexer.resolve_stub_on_demand(func_ent.id, graph, sm)
            assert target_id is None
            indexer.close()

    def test_on_demand_already_pruned(self):
        """resolve_stub_on_demand returns None for already-pruned stubs."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            stub = _make_stub("var.unwrap")
            graph.add_entity(stub)

            # Prune it first
            indexer.resolve_stub_on_demand(stub.id, graph, sm)
            assert (
                graph.get_entity(stub.id).metadata["stub_resolution_state"] == "pruned"
            )

            # Second call should return None (already pruned)
            target_id = indexer.resolve_stub_on_demand(stub.id, graph, sm)
            assert target_id is None
            indexer.close()

    def test_on_demand_receiver_type_resolution(self):
        """resolve_stub_on_demand resolves via receiver-type inference."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            class_ent = _make_entity("Cursor", EntityType.STRUCT, start_line=1)
            method_ent = _make_entity("Cursor.execute", EntityType.METHOD, start_line=5)
            graph.add_entity(class_ent)
            graph.add_entity(method_ent)
            sm.define_symbol("Cursor", class_ent.id, "STRUCT", is_global=True)
            sm.define_symbol("Cursor.execute", method_ent.id, "METHOD", is_global=True)

            caller = _make_entity(
                "handler",
                EntityType.FUNCTION,
                signature="fn handler(cursor: Cursor)",
            )
            graph.add_entity(caller)
            stub = _make_stub("cursor.execute", caller_scope=caller.id)
            graph.add_entity(stub)

            target_id = indexer.resolve_stub_on_demand(stub.id, graph, sm)
            assert target_id == method_ent.id
            updated_stub = graph.get_entity(stub.id)
            assert updated_stub.metadata["resolution_strategy"] == "receiver_param"
            assert updated_stub.metadata["resolution_confidence"] == 0.90
            indexer.close()

    def test_on_demand_multiple_stubs(self):
        """resolve_stub_on_demand resolves multiple stubs independently."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            func_ent = _make_entity("real_func", EntityType.FUNCTION)
            graph.add_entity(func_ent)
            sm.define_symbol("real_func", func_ent.id, "FUNCTION", is_global=True)

            stub1 = _make_stub("real_func", stub_id="stub1")
            stub2 = _make_stub("nonexistent", stub_id="stub2")
            stub3 = _make_stub("var.unwrap", stub_id="stub3")
            graph.add_entity(stub1)
            graph.add_entity(stub2)
            graph.add_entity(stub3)

            # Resolve only stub1
            t1 = indexer.resolve_stub_on_demand(stub1.id, graph, sm)
            assert t1 == func_ent.id
            assert (
                graph.get_entity(stub1.id).metadata["stub_resolution_state"]
                == "resolved"
            )

            # stub2 and stub3 should still be pending
            assert (
                graph.get_entity(stub2.id).metadata["stub_resolution_state"]
                == "pending"
            )
            assert (
                graph.get_entity(stub3.id).metadata["stub_resolution_state"]
                == "pending"
            )

            # Resolve stub2 (unresolvable)
            t2 = indexer.resolve_stub_on_demand(stub2.id, graph, sm)
            assert t2 is None

            # Resolve stub3 (prunable)
            t3 = indexer.resolve_stub_on_demand(stub3.id, graph, sm)
            assert t3 is None
            assert (
                graph.get_entity(stub3.id).metadata["stub_resolution_state"] == "pruned"
            )
            indexer.close()


class TestResolveSingleStub:
    """Verify the extracted _resolve_single_stub helper."""

    def test_exact_match(self):
        """_resolve_single_stub resolves via exact dotpath match."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            func_ent = _make_entity("my_func", EntityType.FUNCTION)
            graph.add_entity(func_ent)
            sm.define_symbol("my_func", func_ent.id, "FUNCTION", is_global=True)

            stub = _make_stub("my_func")
            graph.add_entity(stub)

            resolved_info, strategy = indexer._resolve_single_stub(stub, graph, sm)
            assert resolved_info is not None
            assert resolved_info.symbol_id == func_ent.id
            assert strategy == "exact_match"
            indexer.close()

    def test_lazy_stub_receiver_type_strategy_resolves_target(self):
        """_resolve_single_stub resolves via receiver-type inference."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            class_ent = _make_entity("Cursor", EntityType.STRUCT, start_line=1)
            method_ent = _make_entity("Cursor.execute", EntityType.METHOD, start_line=5)
            graph.add_entity(class_ent)
            graph.add_entity(method_ent)
            sm.define_symbol("Cursor", class_ent.id, "STRUCT", is_global=True)
            sm.define_symbol("Cursor.execute", method_ent.id, "METHOD", is_global=True)

            caller = _make_entity(
                "handler",
                EntityType.FUNCTION,
                signature="fn handler(cursor: Cursor)",
            )
            graph.add_entity(caller)
            stub = _make_stub("cursor.execute", caller_scope=caller.id)
            graph.add_entity(stub)

            resolved_info, strategy = indexer._resolve_single_stub(stub, graph, sm)
            assert resolved_info is not None
            assert resolved_info.symbol_id == method_ent.id
            assert strategy == "receiver_param"
            indexer.close()

    def test_unresolvable(self):
        """_resolve_single_stub returns (None, 'unresolved') for unknown targets."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            stub = _make_stub("nonexistent_function")
            graph.add_entity(stub)

            resolved_info, strategy = indexer._resolve_single_stub(stub, graph, sm)
            assert resolved_info is None
            assert strategy == "unresolved"
            indexer.close()

    def test_lazy_stub_empty_target_name_unresolved(self):
        """_resolve_single_stub returns (None, 'unresolved') for empty target."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            stub = _make_stub("")
            graph.add_entity(stub)

            resolved_info, strategy = indexer._resolve_single_stub(stub, graph, sm)
            assert resolved_info is None
            assert strategy == "unresolved"
            indexer.close()
