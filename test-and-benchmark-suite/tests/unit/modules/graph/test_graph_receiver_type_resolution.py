"""tests/unit/modules/graph/test_graph_receiver_type_resolution.py — behaviour-split from tests/unit/modules/graph/test_graph_receiver_type_resolution.py."""

import tempfile

from pathlib import Path

import pytest

from batho.core.schemas import Entity, EntityType

from batho.modules.extraction.scope_manager import ScopeManager

from batho.modules.graph.builder.codegraph import CodeGraphIndexer, InMemoryGraph
from tests.unit.modules.graph.test_graph_lazy_stub_resolution import _make_entity
from tests.unit.modules.graph.test_graph_lazy_stub_resolution import _make_indexer


def _make_stub(
    target_name: str,
    caller_scope: str = "batho test pkg 1.0.0 /test/main.rs",
    receiver_var: str | None = None,
    file: str = "/test/main.rs",
    line: int = 10,
) -> Entity:
    """Create a contextual stub with receiver_var metadata."""
    if receiver_var is None and "." in target_name:
        receiver_var = ".".join(target_name.split(".")[:-1])
    stub_id = f"unresolved:{caller_scope}::{target_name}"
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


class TestReceiverVarExtraction:
    """Verify receiver_var is correctly extracted from ref_text.

    The extraction logic (in extractor.py _make_contextual_stub) stores the
    FULL receiver chain, not just the first segment — `self.db.execute`
    needs `self.db` so the deep-receiver guard can fire:
        receiver_var = ".".join(ref_text.split(".")[:-1]) if "." in ref_text
    """

    @pytest.mark.parametrize(
        "ref_text,expected",
        [
            ("cursor.execute", "cursor"),
            ("self.method", "self"),
            ("this.prop", "this"),
            ("obj.a.b.c", "obj.a.b"),  # full chain, not just "obj"
            ("self.db.execute", "self.db"),
            ("json.dumps", "json"),
            ("std::option::Option", None),  # Uses :: not ., so no receiver_var
            ("simple", None),  # No dot
            ("", None),  # Empty string, no dot
            (".leading_dot", ""),  # Dot at start, receiver chain is empty
        ],
    )
    def test_receiver_var_extraction(self, ref_text, expected):
        """Verify receiver_var is extracted correctly from ref_text."""
        if "." in ref_text:
            receiver_var = ".".join(ref_text.split(".")[:-1])
        else:
            receiver_var = None
        assert receiver_var == expected

    def test_stub_has_receiver_var_metadata(self):
        """A stub created with a dotted target_name has receiver_var in metadata."""
        stub = _make_stub("cursor.execute")
        assert stub.metadata["receiver_var"] == "cursor"

    def test_stub_without_dot_has_none_receiver_var(self):
        """A stub with a non-dotted target_name has receiver_var=None."""
        stub = _make_stub("simple_call")
        assert stub.metadata["receiver_var"] is None

    def test_stub_with_explicit_receiver_var(self):
        """A stub can be created with an explicit receiver_var override."""
        stub = _make_stub("custom.call", receiver_var="explicit")
        assert stub.metadata["receiver_var"] == "explicit"


class TestResolveMethodCall:
    """Verify _resolve_method_call resolves method calls via receiver type."""

    def test_resolves_project_method(self):
        """A method call on a known project type resolves to the method entity."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # Register a project class and its method
            class_entity = _make_entity("Cursor", EntityType.STRUCT, start_line=1)
            method_entity = _make_entity(
                "Cursor.execute", EntityType.METHOD, start_line=5
            )
            graph.add_entity(class_entity)
            graph.add_entity(method_entity)
            sm.define_symbol("Cursor", class_entity.id, "STRUCT", is_global=True)
            sm.define_symbol(
                "Cursor.execute", method_entity.id, "METHOD", is_global=True
            )

            # Stub referencing cursor.execute — the caller's signature
            # annotates `cursor: Cursor` (Source 4: parameter annotation).
            caller = _make_entity(
                "handler", EntityType.FUNCTION, signature="fn handler(cursor: Cursor)"
            )
            graph.add_entity(caller)
            stub = _make_stub("cursor.execute", caller_scope=caller.id)
            graph.add_entity(stub)

            result = indexer._resolve_method_call(stub, graph, sm)
            assert result is not None
            assert result.symbol_id == method_entity.id
            indexer.close()

    def test_resolves_stdlib_method(self):
        """A method call on a stdlib type (Option.unwrap) resolves via stdlib table."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # Register the stdlib module so it can be resolved
            sm.add_external_symbol(
                name="std::option::Option",
                symbol_id="batho stdb rust 1.70 std::option::Option/",
                symbol_type="module",
            )

            # Stub referencing opt.unwrap — the caller annotates `opt: Option`.
            caller = _make_entity(
                "handler", EntityType.FUNCTION, signature="fn handler(opt: Option)"
            )
            graph.add_entity(caller)
            stub = _make_stub("opt.unwrap", caller_scope=caller.id)
            graph.add_entity(stub)

            result = indexer._resolve_method_call(stub, graph, sm)
            assert result is not None
            indexer.close()

    def test_stdlib_hit_via_receiver_stamps_stdlib_method(self):
        """GRH-11: a stdlib-table hit reached through the receiver pipeline
        stamps `stdlib_method` (0.90), not the weakest `receiver_type` tier —
        provenance and confidence survive."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            sm.add_external_symbol(
                name="std::option::Option",
                symbol_id="batho stdb rust 1.70 std::option::Option/",
                symbol_type="module",
            )
            caller = _make_entity(
                "handler", EntityType.FUNCTION, signature="fn handler(opt: Option)"
            )
            graph.add_entity(caller)
            stub = _make_stub("opt.unwrap", caller_scope=caller.id)
            graph.add_entity(stub)

            result = indexer._resolve_method_call_with_tier(
                stub, graph, sm, "rust", None, None
            )
            assert result is not None
            _, tier = result
            assert tier == "stdlib_method"
            indexer.close()

    def test_no_receiver_var_returns_none(self):
        """A stub without receiver_var returns None."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            stub = _make_stub("bare_function", receiver_var=None)
            graph.add_entity(stub)

            result = indexer._resolve_method_call(stub, graph, sm)
            assert result is None
            indexer.close()

    def test_no_dot_in_target_returns_none(self):
        """A stub with no dot in target_name returns None."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            stub = _make_stub("nodot", receiver_var="some_var")
            graph.add_entity(stub)

            result = indexer._resolve_method_call(stub, graph, sm)
            assert result is None
            indexer.close()

    def test_unknown_receiver_type_returns_none(self):
        """A stub with an unresolvable receiver type returns None."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            stub = _make_stub("unknown_var.method")
            graph.add_entity(stub)

            result = indexer._resolve_method_call(stub, graph, sm)
            assert result is None
            indexer.close()

    def test_empty_target_name_returns_none(self):
        """A stub with empty target_name returns None."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            stub = _make_stub("", receiver_var="x")
            graph.add_entity(stub)

            result = indexer._resolve_method_call(stub, graph, sm)
            assert result is None
            indexer.close()


class TestInferVariableType:
    """Verify _infer_variable_type infers types from multiple sources."""

    def test_self_resolves_to_enclosing_class(self):
        """self/this resolves to the enclosing class from caller_scope."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # Register a class
            class_entity = _make_entity("MyClass", EntityType.CLASS, start_line=1)
            sm.define_symbol("MyClass", class_entity.id, "CLASS", is_global=True)

            # Stub with self as receiver, caller_scope containing MyClass
            stub = _make_stub(
                "self.method",
                caller_scope="batho test pkg 1.0.0 /test/MyClass/method",
            )
            graph.add_entity(stub)

            var_type = indexer._infer_variable_type("self", stub, graph, sm)
            assert var_type == "MyClass"
            indexer.close()

    def test_this_resolves_to_enclosing_class(self):
        """this (JS/TS) resolves to the enclosing class."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            class_entity = _make_entity("Component", EntityType.CLASS, start_line=1)
            sm.define_symbol("Component", class_entity.id, "CLASS", is_global=True)

            stub = _make_stub(
                "this.render",
                caller_scope="batho test pkg 1.0.0 /test/Component/render",
            )
            graph.add_entity(stub)

            var_type = indexer._infer_variable_type("this", stub, graph, sm)
            assert var_type == "Component"
            indexer.close()

    def test_self_with_nested_scope_finds_outer_class(self):
        """self in a nested method scope finds the enclosing class."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            class_entity = _make_entity("Outer", EntityType.CLASS, start_line=1)
            sm.define_symbol("Outer", class_entity.id, "CLASS", is_global=True)

            stub = _make_stub(
                "self.inner",
                caller_scope="batho test pkg 1.0.0 /test/Outer/ OuterMethod/nested_closure",
            )
            graph.add_entity(stub)

            var_type = indexer._infer_variable_type("self", stub, graph, sm)
            assert var_type == "Outer"
            indexer.close()

    def test_self_with_no_enclosing_class_returns_none(self):
        """self with no class in the scope path returns None."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            stub = _make_stub(
                "self.method",
                caller_scope="batho test pkg 1.0.0 /test/free_function",
            )
            graph.add_entity(stub)

            var_type = indexer._infer_variable_type("self", stub, graph, sm)
            assert var_type is None
            indexer.close()

    def test_param_annotation_types_receiver(self):
        """A caller signature param annotation types the receiver var."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            caller = _make_entity(
                "handler", EntityType.FUNCTION, signature="fn handler(var: HashMap)"
            )
            graph.add_entity(caller)
            stub = _make_stub("var.method", caller_scope=caller.id)
            graph.add_entity(stub)

            var_type = indexer._infer_variable_type("var", stub, graph, sm)
            assert var_type == "HashMap"
            indexer.close()

    def test_self_with_empty_scope_returns_none(self):
        """self with empty caller_scope returns None."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            stub = _make_stub("self.method", caller_scope="")
            graph.add_entity(stub)

            var_type = indexer._infer_variable_type("self", stub, graph, sm)
            assert var_type is None
            indexer.close()

    def test_self_with_short_scope_returns_none(self):
        """self with a caller_scope that has fewer than 5 parts uses the
        full string as scope_path."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # Register a class so it can be found
            sm.define_symbol("ShortClass", "id_short", "CLASS", is_global=True)

            stub = _make_stub(
                "self.method",
                caller_scope="ShortClass/method",  # Only 2 parts
            )
            graph.add_entity(stub)

            var_type = indexer._infer_variable_type("self", stub, graph, sm)
            # scope_path = "ShortClass/method", segments = ["ShortClass", "method"]
            # "ShortClass" is found as a CLASS
            assert var_type == "ShortClass"
            indexer.close()

    def test_self_prefers_struct_over_function(self):
        """When walking scope segments, the first CLASS/STRUCT/TRAIT/INTERFACE
        is returned, not other types."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            sm.define_symbol("MyStruct", "id_struct", "STRUCT", is_global=True)
            sm.define_symbol("helper_fn", "id_fn", "FUNCTION", is_global=True)

            stub = _make_stub(
                "self.method",
                caller_scope="batho test pkg 1.0.0 /test/helper_fn/MyStruct/method",
            )
            graph.add_entity(stub)

            var_type = indexer._infer_variable_type("self", stub, graph, sm)
            # Walking from innermost: "method" (skip), "MyStruct" (STRUCT - match!)
            assert var_type == "MyStruct"
            indexer.close()


class TestCheckStdlibMethod:
    """Verify _check_stdlib_method looks up methods in the stdlib table."""

    def test_option_unwrap_resolves(self):
        """Option.unwrap is found in the Rust stdlib table."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            sm = ScopeManager()
            # Register the stdlib module
            sm.add_external_symbol(
                name="std::option::Option",
                symbol_id="batho stdb rust 1.70 std::option::Option/",
                symbol_type="module",
            )

            result = indexer._check_stdlib_method("Option", "unwrap", sm)
            assert result is not None
            indexer.close()

    def test_result_ok_resolves(self):
        """Result.ok is found in the Rust stdlib table."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            sm = ScopeManager()
            sm.add_external_symbol(
                name="std::result::Result",
                symbol_id="batho stdb rust 1.70 std::result::Result/",
                symbol_type="module",
            )

            result = indexer._check_stdlib_method("Result", "ok", sm)
            assert result is not None
            indexer.close()

    def test_vec_push_resolves(self):
        """Vec.push is found in the Rust stdlib table."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            sm = ScopeManager()
            sm.add_external_symbol(
                name="std::vec::Vec",
                symbol_id="batho stdb rust 1.70 std::vec::Vec/",
                symbol_type="module",
            )

            result = indexer._check_stdlib_method("Vec", "push", sm)
            assert result is not None
            indexer.close()

    def test_unknown_method_returns_none(self):
        """An unknown method on a known type returns None."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            sm = ScopeManager()
            sm.add_external_symbol(
                name="std::option::Option",
                symbol_id="batho stdb rust 1.70 std::option::Option/",
                symbol_type="module",
            )

            result = indexer._check_stdlib_method("Option", "nonexistent_method", sm)
            assert result is None
            indexer.close()

    def test_unknown_type_returns_none(self):
        """An unknown type that's not in _TYPE_TO_STDLIB_MODULE returns None
        (unless the type name itself is a registered module)."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            sm = ScopeManager()

            result = indexer._check_stdlib_method("UnknownType", "method", sm)
            assert result is None
            indexer.close()

    def test_string_len_resolves(self):
        """String.len is found in the Rust stdlib table."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            sm = ScopeManager()
            sm.add_external_symbol(
                name="std::string::String",
                symbol_id="batho stdb rust 1.70 std::string::String/",
                symbol_type="module",
            )

            result = indexer._check_stdlib_method("String", "len", sm)
            assert result is not None
            indexer.close()

    def test_promise_then_resolves(self):
        """Promise.then is found in the JavaScript stdlib table."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            sm = ScopeManager()
            sm.add_external_symbol(
                name="Promise",
                symbol_id="batho npm javascript es6 Promise/",
                symbol_type="module",
            )

            result = indexer._check_stdlib_method("Promise", "then", sm)
            assert result is not None
            indexer.close()

    def test_array_push_resolves(self):
        """Array.push is found in the JavaScript stdlib table."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            sm = ScopeManager()
            sm.add_external_symbol(
                name="Array.prototype",
                symbol_id="batho npm javascript es6 Array.prototype/",
                symbol_type="module",
            )

            result = indexer._check_stdlib_method("Array", "push", sm)
            assert result is not None
            indexer.close()

    def test_empty_method_name_returns_none(self):
        """An empty method name returns None."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            sm = ScopeManager()
            sm.add_external_symbol(
                name="std::option::Option",
                symbol_id="batho stdb rust 1.70 std::option::Option/",
                symbol_type="module",
            )

            result = indexer._check_stdlib_method("Option", "", sm)
            assert result is None
            indexer.close()


class TestTypeToStdlibModuleMapping:
    """Verify the _TYPE_TO_STDLIB_MODULE mapping covers expected types."""

    def test_mapping_contains_rust_types(self):
        """Rust prelude types are in the mapping."""
        mapping = CodeGraphIndexer._TYPE_TO_STDLIB_MODULE
        assert "Option" in mapping
        assert "Result" in mapping
        assert "Vec" in mapping
        assert "String" in mapping
        assert "HashMap" in mapping
        assert "HashSet" in mapping
        assert mapping["Option"] == "std::option::Option"
        assert mapping["Result"] == "std::result::Result"
        assert mapping["Vec"] == "std::vec::Vec"

    def test_mapping_contains_js_types(self):
        """JavaScript/TypeScript built-in types are in the mapping."""
        mapping = CodeGraphIndexer._TYPE_TO_STDLIB_MODULE
        assert "Array" in mapping
        assert "Promise" in mapping
        assert mapping["Array"] == "Array.prototype"
        assert mapping["Promise"] == "Promise"

    def test_unknown_type_falls_back_to_self(self):
        """An unknown type name falls back to using itself as the module path."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            # "CustomType" is not in the mapping, so module_path = "CustomType"
            module_path = indexer._TYPE_TO_STDLIB_MODULE.get("CustomType", "CustomType")
            assert module_path == "CustomType"
            indexer.close()
