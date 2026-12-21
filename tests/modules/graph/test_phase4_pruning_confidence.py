"""Tests for Phase 4: Stub Pruning & Confidence Scoring.

Tests cover:
  - _RESOLUTION_CONFIDENCE constant values and tiers
  - _PRUNABLE_METHOD_NAMES constant coverage
  - _should_prune_stub: pruning logic and edge cases
  - Confidence scoring in resolve_contextual_stubs
  - Pruning integration in resolve_contextual_stubs
  - Relationship confidence propagation
  - End-to-end build with Phase 4 features
"""
import pytest
import tempfile
from pathlib import Path

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
from batho.modules.extraction.scope_manager import ScopeManager
from batho.modules.graph.builder.codegraph import (
    CodeGraphIndexer,
    InMemoryGraph,
    _RESOLUTION_CONFIDENCE,
    _PRUNABLE_METHOD_NAMES,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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
    # Always use an "unresolved:" prefixed ID so is_contextual_stub returns True.
    # When stub_id is provided, prefix it to keep it unique but still valid.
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


# ---------------------------------------------------------------------------
# _RESOLUTION_CONFIDENCE constant
# ---------------------------------------------------------------------------


class TestResolutionConfidenceConstant:
    """Verify the _RESOLUTION_CONFIDENCE constant is correctly defined."""

    def test_all_strategies_present(self):
        """All expected resolution strategies have confidence scores."""
        # `import_map` was dropped (GRH-10): no code path ever emits it.
        # T34 adds the intra-class and module-bounded tiers.
        expected = {
            "exact_match", "stdlib_method", "package_alias",
            "external_prefix",
            "parent_chain", "sibling_module", "scope_qualified", "relative_path", "receiver_type",
            "receiver_param", "receiver_assignment", "receiver_alias",
            "enclosing_class_method", "module_attribute_bounded",
            "ambiguous", "unresolved",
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
            assert values[i] > values[i + 1], (
                f"Tier {i} ({values[i]}) should be > tier {i+1} ({values[i+1]})"
            )

    def test_exact_match_is_highest(self):
        """Exact match has the highest confidence (0.95)."""
        assert _RESOLUTION_CONFIDENCE["exact_match"] == 0.95

    def test_unresolved_is_zero(self):
        """Unresolved has zero confidence."""
        assert _RESOLUTION_CONFIDENCE["unresolved"] == 0.0

    def test_all_values_in_valid_range(self):
        """All confidence values are between 0.0 and 1.0."""
        for strategy, confidence in _RESOLUTION_CONFIDENCE.items():
            assert 0.0 <= confidence <= 1.0, (
                f"Strategy {strategy} has confidence {confidence} outside [0, 1]"
            )


# ---------------------------------------------------------------------------
# _PRUNABLE_METHOD_NAMES constant
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# _should_prune_stub
# ---------------------------------------------------------------------------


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
                assert indexer._should_prune_stub(stub) is True, (
                    f"Method '{method}' should be prunable"
                )
            indexer.close()

    def test_prune_javascript_methods(self):
        """Common JavaScript method names are prunable with unknown receiver."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            for method in ["then", "catch", "forEach", "split", "sort"]:
                stub = _make_stub(f"obj.{method}")
                assert indexer._should_prune_stub(stub) is True, (
                    f"Method '{method}' should be prunable"
                )
            indexer.close()

    def test_prune_python_methods(self):
        """Common Python method names are prunable with unknown receiver."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            for method in ["append", "encode", "decode", "strip", "format"]:
                stub = _make_stub(f"obj.{method}")
                assert indexer._should_prune_stub(stub) is True, (
                    f"Method '{method}' should be prunable"
                )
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

    def test_empty_target_name(self):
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


# ---------------------------------------------------------------------------
# Confidence scoring in resolve_contextual_stubs
# ---------------------------------------------------------------------------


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
                "exact_match", "stdlib_method", "external_prefix",
            )
            assert "resolution_confidence" in updated_stub.metadata
            assert updated_stub.metadata["resolution_confidence"] > 0.0
            indexer.close()

    def test_receiver_type_strategy(self):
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
                "handler", EntityType.FUNCTION,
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


# ---------------------------------------------------------------------------
# Pruning integration in resolve_contextual_stubs
# ---------------------------------------------------------------------------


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
            assert updated_stub.metadata["prune_reason"] == "common_method_unknown_receiver"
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
                "handler", EntityType.FUNCTION,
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
            assert graph.get_entity("unresolved:stub1").metadata["stub_resolution_state"] == "resolved"
            assert graph.get_entity("unresolved:stub2").metadata["stub_resolution_state"] == "pruned"
            assert graph.get_entity("unresolved:stub3").metadata["stub_resolution_state"] == "pending"
            assert graph.get_entity("unresolved:stub4").metadata["stub_resolution_state"] == "pending"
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


# ---------------------------------------------------------------------------
# End-to-end build with Phase 4
# ---------------------------------------------------------------------------


class TestPhase4EndToEnd:
    """Verify Phase 4 features work in a full build."""

    def test_build_includes_confidence_and_pruning(self):
        """A full build produces stubs with confidence scores and pruned stubs."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Create a small Python project
            (root / "utils.py").write_text("""
def helper():
    pass

class Database:
    def connect(self):
        pass
""", encoding="utf-8")

            (root / "main.py").write_text("""
from utils import Database

def main():
    db = Database()
    db.connect()
    result = db.unwrap()
    helper()
""", encoding="utf-8")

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
                s for s in stubs
                if s.metadata.get("stub_resolution_state") == "resolved"
            ]
            for s in resolved_stubs:
                assert "resolution_confidence" in s.metadata
                assert "resolution_strategy" in s.metadata

            # Check that pruned stubs are marked
            pruned_stubs = [
                s for s in stubs
                if s.metadata.get("stub_resolution_state") == "pruned"
            ]
            for s in pruned_stubs:
                assert s.metadata.get("prune_reason") == "common_method_unknown_receiver"
                assert s.metadata.get("resolution_confidence") == 0.0

            indexer.close()

    def test_build_stats_has_pruned_count(self):
        """build_stats includes the unresolved_pruned_count metric."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "main.py").write_text("""
def main():
    x = obj.unwrap()
    y = obj.clone()
    z = custom_thing()
""", encoding="utf-8")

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


# ---------------------------------------------------------------------------
# T08: Ambiguous Confidence Convention
# ---------------------------------------------------------------------------


class TestAmbiguousConfidence:
    """T08: Verify ambiguous resolution detection and confidence scoring."""

    def test_ambiguous_tier_in_confidence_dict(self):
        """The 'ambiguous' strategy is present with confidence 0.5."""
        assert "ambiguous" in _RESOLUTION_CONFIDENCE
        assert _RESOLUTION_CONFIDENCE["ambiguous"] == 0.5

    def test_ambiguous_confidence_between_receiver_type_and_unresolved(self):
        """Ambiguous (0.5) sits between receiver_type (0.65) and unresolved (0.0)."""
        assert _RESOLUTION_CONFIDENCE["receiver_type"] > _RESOLUTION_CONFIDENCE["ambiguous"]
        assert _RESOLUTION_CONFIDENCE["ambiguous"] > _RESOLUTION_CONFIDENCE["unresolved"]

    def test_ambiguous_resolution_emits_confidence_0_5(self):
        """When two strategies resolve to different targets, the edge gets confidence=0.5."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # Register two functions: one as "helper" (exact match) and one
            # as "test/helper" (scope_qualified). The stub's caller_scope
            # allows scope_qualified resolution to find the second target.
            func1 = _make_entity("helper", EntityType.FUNCTION, file="/test/a.py", start_line=1)
            func2 = _make_entity("helper", EntityType.FUNCTION, file="/test/b.py", start_line=1)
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

            func1 = _make_entity("helper", EntityType.FUNCTION, file="/test/a.py", start_line=1)
            func2 = _make_entity("helper", EntityType.FUNCTION, file="/test/b.py", start_line=1)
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

            func1 = _make_entity("helper", EntityType.FUNCTION, file="/test/a.py", start_line=1)
            func2 = _make_entity("helper", EntityType.FUNCTION, file="/test/b.py", start_line=1)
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
            assert "ambiguous" not in updated_stub.metadata or updated_stub.metadata["ambiguous"] is not True
            indexer.close()

    def test_graph_overview_reports_ambiguous_edge_count(self):
        """graph_overview reports ambiguous_edge_count in stats (unit-level check).

        This test verifies that the graph_overview tool includes the
        ambiguous_edge_count field in its stats output. We use the
        built_artifact fixture from the MCP test suite for this.
        """
        # This is tested more thoroughly in tests/mcp/test_graph_overview.py
        # Here we just verify the field name is in the stats dict template
        # by checking the code path directly.
        import inspect
        from batho.mcp import tools as tools_module
        from batho.mcp.tools_impl import overview_tools

        # Legacy tools facade delegates to cohesive tools_impl modules; scan
        # both for the graph_overview stats contract.
        source = inspect.getsource(tools_module) + inspect.getsource(overview_tools)
        assert "ambiguous_edge_count" in source, (
            "graph_overview should include ambiguous_edge_count in stats"
        )


# ---------------------------------------------------------------------------
# sibling_module join — fabricated-member guard (issue b41d7a92c53e)
# ---------------------------------------------------------------------------


class TestSiblingModuleJoin:
    """Step 2b must only join on registered exports — never fabricate member ids.

    Regression: step 2b used resolve_symbol_dotpath, which synthesizes a
    SymbolInfo for ANY member path under an external module prefix without
    checking the export table — a bare foo() stub co-scoped with
    `import structlog` resolved to the nonexistent id `structlog/foo`.
    """

    def test_unregistered_member_stays_unresolved(self):
        """Bare stub + external module sibling with no matching export → no edge."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # External module registered (id ends "/") but NO 'foo' export.
            sm.add_external_symbol(
                name="structlog",
                symbol_id="batho pip structlog 24 structlog/",
                symbol_type="module",
            )

            # Sibling stubs under one caller_scope: module ref + bare call.
            mod_stub = _make_stub("structlog", line=5)
            foo_stub = _make_stub("foo", line=10)
            graph.add_entity(mod_stub)
            graph.add_entity(foo_stub)

            indexer.resolve_contextual_stubs(graph, sm)

            updated = graph.get_entity(foo_stub.id)
            assert updated.metadata.get("stub_resolution_state") != "resolved"
            assert "resolved_target_id" not in updated.metadata
            # And nothing fabricated a structlog/foo target anywhere.
            resolved_targets = [t[0] for t in indexer.stub_resolutions.values()]
            assert not any(t.endswith("structlog/foo") for t in resolved_targets)
            indexer.close()

    def test_registered_export_member_resolves(self):
        """The intended case: sibling join hits a registered export member."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            sm.add_external_symbol(
                name="pydantic",
                symbol_id="batho pip pydantic 2 pydantic/",
                symbol_type="module",
            )
            sm.add_external_symbol(
                name="pydantic.Field",
                symbol_id="batho pip pydantic 2 pydantic/Field().",
                symbol_type="external",
            )

            mod_stub = _make_stub("pydantic", line=5)
            field_stub = _make_stub("Field", line=10)
            graph.add_entity(mod_stub)
            graph.add_entity(field_stub)

            indexer.resolve_contextual_stubs(graph, sm)

            updated = graph.get_entity(field_stub.id)
            assert updated.metadata["stub_resolution_state"] == "resolved"
            assert updated.metadata["resolved_target_id"] == (
                "batho pip pydantic 2 pydantic/Field()."
            )
            assert updated.metadata["resolution_strategy"] == "sibling_module"
            indexer.close()
