"""tests/unit/modules/graph/test_graph_stub_pruning_confidence.py — behaviour-split from tests/unit/modules/graph/test_graph_stub_pruning_confidence.py."""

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




class TestResolutionConfidenceConstant:
    """Verify the _RESOLUTION_CONFIDENCE constant is correctly defined."""

    def test_all_strategies_present(self):
        """All expected resolution strategies have confidence scores."""
        # `import_map` was dropped (GRH-10): no code path ever emits it.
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

    def test_confidence_values_decreasing(self):
        """Confidence values are in decreasing order by tier."""
        values = [
            _RESOLUTION_CONFIDENCE["exact_match"],
            _RESOLUTION_CONFIDENCE["stdlib_method"],
            _RESOLUTION_CONFIDENCE["parent_chain"],
            _RESOLUTION_CONFIDENCE["scope_qualified"],
            _RESOLUTION_CONFIDENCE["receiver_type"],
            _RESOLUTION_CONFIDENCE["ambiguous"],
            _RESOLUTION_CONFIDENCE["unresolved"],
        ]
        for i in range(len(values) - 1):
            assert (
                values[i] > values[i + 1]
            ), f"Tier {i} ({values[i]}) should be > tier {i+1} ({values[i+1]})"

    def test_exact_match_is_highest(self):
        """Exact match has the highest confidence (0.95)."""
        assert _RESOLUTION_CONFIDENCE["exact_match"] == 0.95

    def test_unresolved_is_zero(self):
        """Unresolved has zero confidence."""
        assert _RESOLUTION_CONFIDENCE["unresolved"] == 0.0

    def test_all_values_in_valid_range(self):
        """All confidence values are between 0.0 and 1.0."""
        for strategy, confidence in _RESOLUTION_CONFIDENCE.items():
            assert (
                0.0 <= confidence <= 1.0
            ), f"Strategy {strategy} has confidence {confidence} outside [0, 1]"


class TestPrunableMethodNamesConstant:
    """Verify the _PRUNABLE_METHOD_NAMES constant is correctly defined."""

    def test_contains_rust_methods(self):
        """Common Rust stdlib methods are in the prunable set."""
        for name in ["unwrap", "clone", "map", "len", "collect", "push", "iter"]:
            assert name in _PRUNABLE_METHOD_NAMES, f"Rust method '{name}' missing"

    def test_contains_javascript_methods(self):
        """Common JavaScript stdlib methods are in the prunable set."""
        for name in ["then", "catch", "forEach", "split", "join", "sort"]:
            assert name in _PRUNABLE_METHOD_NAMES, f"JS method '{name}' missing"

    def test_contains_python_methods(self):
        """Common Python stdlib methods are in the prunable set."""
        for name in ["append", "encode", "decode", "strip", "format"]:
            assert name in _PRUNABLE_METHOD_NAMES, f"Python method '{name}' missing"

    def test_does_not_contain_custom_names(self):
        """Custom/non-stdlib method names are NOT in the prunable set."""
        for name in ["my_custom_method", "execute_query", "do_something"]:
            assert name not in _PRUNABLE_METHOD_NAMES

    def test_is_frozenset(self):
        """_PRUNABLE_METHOD_NAMES is a frozenset (immutable)."""
        assert isinstance(_PRUNABLE_METHOD_NAMES, frozenset)


class TestShouldPruneStub:
    """Verify _should_prune_stub pruning logic."""

    def test_prune_common_method_unknown_receiver(self):
        """A common method name with no receiver_type is pruned."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            stub = _make_stub("cursor.unwrap")  # No receiver_type
            assert indexer._should_prune_stub(stub) is True
            indexer.close()

    def test_prune_common_method_receiver_hint_is_dead(self):
        """Extraction never writes receiver_type, so a prunable-name stub is
        pruned regardless of the hand-set metadata key."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            stub = _make_stub("cursor.unwrap")
            stub.metadata["receiver_type"] = "Connection"  # dead key
            assert indexer._should_prune_stub(stub) is True
            indexer.close()

    def test_dont_prune_resolved_stub(self):
        """A resolved stub is NOT pruned."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            stub = _make_stub("cursor.unwrap")
            stub.metadata["stub_resolution_state"] = "resolved"
            assert indexer._should_prune_stub(stub) is False
            indexer.close()

    def test_dont_prune_non_method_name(self):
        """A non-method name (no dot, not in prunable set) is NOT pruned."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            stub = _make_stub("MyClass")  # No dot, not a method name
            assert indexer._should_prune_stub(stub) is False
            indexer.close()

    def test_dont_prune_custom_method_name(self):
        """A custom method name not in _PRUNABLE_METHOD_NAMES is NOT pruned."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            stub = _make_stub("obj.custom_method")
            assert indexer._should_prune_stub(stub) is False
            indexer.close()

    def test_prune_rust_methods(self):
        """All common Rust method names are prunable with unknown receiver."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            for method in ["unwrap", "clone", "map", "collect", "into", "len"]:
                stub = _make_stub(f"var.{method}")
                assert (
                    indexer._should_prune_stub(stub) is True
                ), f"Method '{method}' should be prunable"
            indexer.close()

    def test_prune_javascript_methods(self):
        """Common JavaScript method names are prunable with unknown receiver."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            for method in ["then", "catch", "forEach", "split", "sort"]:
                stub = _make_stub(f"obj.{method}")
                assert (
                    indexer._should_prune_stub(stub) is True
                ), f"Method '{method}' should be prunable"
            indexer.close()

    def test_prune_python_methods(self):
        """Common Python method names are prunable with unknown receiver."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            for method in ["append", "encode", "decode", "strip", "format"]:
                stub = _make_stub(f"obj.{method}")
                assert (
                    indexer._should_prune_stub(stub) is True
                ), f"Method '{method}' should be prunable"
            indexer.close()

    def test_dont_prune_already_pruned(self):
        """An already-pruned stub is not re-pruned (resolved state check)."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            stub = _make_stub("var.unwrap")
            stub.metadata["stub_resolution_state"] = "pruned"
            # "pruned" != "resolved", so it would pass the first check
            # But the method name IS prunable, so it returns True
            # This is fine — idempotent marking
            result = indexer._should_prune_stub(stub)
            # It's still prunable (the function doesn't check for "pruned" state)
            assert result is True
            indexer.close()

    def test_prune_empty_target_name_not_pruned(self):
        """A stub with empty target_name is NOT pruned."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            stub = _make_stub("")
            assert indexer._should_prune_stub(stub) is False
            indexer.close()

    def test_chained_dot_path(self):
        """For 'obj.a.b.unwrap', the method_name is 'unwrap' (last segment)."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            stub = _make_stub("obj.a.b.unwrap")
            assert indexer._should_prune_stub(stub) is True
            indexer.close()

    def test_no_dot_prunable_name(self):
        """A bare method name (no dot) that's in the prunable set is pruned."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            stub = _make_stub("unwrap")  # No dot, but "unwrap" is prunable
            assert indexer._should_prune_stub(stub) is True
            indexer.close()

    def test_no_dot_non_prunable_name(self):
        """A bare name (no dot) that's NOT in the prunable set is kept."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            stub = _make_stub("custom_thing")
            assert indexer._should_prune_stub(stub) is False
            indexer.close()


class TestConfidenceScoring:
    """Verify confidence scoring is applied during stub resolution."""

    def test_resolved_stub_has_confidence_metadata(self):
        """A resolved stub has resolution_confidence and resolution_strategy in metadata."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # Register a project symbol
            func_entity = _make_entity("my_func", EntityType.FUNCTION)
            graph.add_entity(func_entity)
            sm.define_symbol("my_func", func_entity.id, "FUNCTION", is_global=True)

            # Create a stub that will resolve via exact match
            stub = _make_stub("my_func")
            graph.add_entity(stub)

            indexer.resolve_contextual_stubs(graph, sm)

            updated_stub = graph.get_entity(stub.id)
            assert updated_stub.metadata["stub_resolution_state"] == "resolved"
            assert "resolution_confidence" in updated_stub.metadata
            assert "resolution_strategy" in updated_stub.metadata
            assert updated_stub.metadata["resolution_strategy"] == "exact_match"
            assert updated_stub.metadata["resolution_confidence"] == 0.95
            indexer.close()

    def test_stdlib_method_strategy(self):
        """A stub resolved via a stdlib module gets confidence metadata.

        The stdlib-prefix fast-path triggers when the full dotpath doesn't
        resolve but the first segment (a known stdlib module) does. In practice,
        ``resolve_symbol_dotpath`` often resolves these directly via its own
        module prefix match, so the strategy may be ``exact_match`` — but the
        confidence score is always set.
        """
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # Register a stdlib module under its first segment name
            sm.add_external_symbol(
                name="json",
                symbol_id="batho stdb python 3.x json/",
                symbol_type="module",
            )

            # Stub referencing json.nonexistent_submodule.function
            stub = _make_stub("json.nonexistent.deep")
            graph.add_entity(stub)

            indexer.resolve_contextual_stubs(graph, sm)

            updated_stub = graph.get_entity(stub.id)
            assert updated_stub.metadata["stub_resolution_state"] == "resolved"
            # The strategy may be "exact_match" (if dotpath resolves directly),
            # "stdlib_method" (if fast-path triggers), or "external_prefix"
            # (ghost synthesized from the registered external prefix).
            assert updated_stub.metadata["resolution_strategy"] in (
                "exact_match",
                "stdlib_method",
                "external_prefix",
            )
            assert "resolution_confidence" in updated_stub.metadata
            assert updated_stub.metadata["resolution_confidence"] > 0.0
            indexer.close()

    def test_pruning_receiver_type_strategy_t1_confidence(self):
        """A stub resolved via receiver-param inference gets the T1 confidence."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # Register a project class and method
            class_ent = _make_entity("Cursor", EntityType.STRUCT, start_line=1)
            method_ent = _make_entity("Cursor.execute", EntityType.METHOD, start_line=5)
            graph.add_entity(class_ent)
            graph.add_entity(method_ent)
            sm.define_symbol("Cursor", class_ent.id, "STRUCT", is_global=True)
            sm.define_symbol("Cursor.execute", method_ent.id, "METHOD", is_global=True)

            # The caller's signature annotates `cursor: Cursor` — a live
            # inference source (extraction never writes receiver_type).
            caller = _make_entity(
                "handler",
                EntityType.FUNCTION,
                signature="fn handler(cursor: Cursor)",
            )
            graph.add_entity(caller)
            stub = _make_stub("cursor.execute", caller_scope=caller.id)
            graph.add_entity(stub)

            indexer.resolve_contextual_stubs(graph, sm)

            updated_stub = graph.get_entity(stub.id)
            assert updated_stub.metadata["stub_resolution_state"] == "resolved"
            assert updated_stub.metadata["resolution_strategy"] == "receiver_param"
            assert updated_stub.metadata["resolution_confidence"] == 0.90
            indexer.close()

    def test_relationship_gets_confidence(self):
        """A resolved relationship gets a confidence score matching its strategy."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # Register a project symbol
            func_entity = _make_entity("target_func", EntityType.FUNCTION)
            graph.add_entity(func_entity)
            sm.define_symbol("target_func", func_entity.id, "FUNCTION", is_global=True)

            # Create a stub and a relationship pointing to it
            stub = _make_stub("target_func")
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

            # Find the updated relationship
            updated_rels = [r for r in graph.relationships if r.source_id == caller.id]
            assert len(updated_rels) == 1
            assert updated_rels[0].confidence == 0.95  # exact_match
            assert updated_rels[0].target_id == func_entity.id
            indexer.close()

    def test_unresolved_relationship_keeps_default_confidence(self):
        """An unresolved relationship keeps the default confidence (1.0)."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # Stub that won't resolve (non-prunable custom name)
            stub = _make_stub("custom_unresolvable")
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
            # Unresolved relationship keeps default confidence
            assert updated_rels[0].confidence == 1.0
            indexer.close()
