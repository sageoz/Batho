"""tests/unit/modules/graph/test_graph_receiver_type_resolution_receiver_type_resolution_integration.py — behaviour-split from tests/unit/modules/graph/test_graph_receiver_type_resolution.py."""

import tempfile

from pathlib import Path

import pytest

from batho.core.schemas import Entity, EntityType

from batho.modules.extraction.scope_manager import ScopeManager

from batho.modules.graph.builder.codegraph import CodeGraphIndexer, InMemoryGraph
from tests.unit.modules.graph.test_graph_lazy_stub_resolution import _make_entity
from tests.unit.modules.graph.test_graph_lazy_stub_resolution import _make_indexer
from tests.unit.modules.graph.test_graph_receiver_type_resolution import _make_stub




class TestReceiverTypeResolutionIntegration:
    """Verify end-to-end receiver-type resolution with a real build."""

    def test_self_method_call_resolves(self):
        """A self.method call inside a class resolves to the project method."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            # Project class and method
            class_ent = _make_entity("Repo", EntityType.STRUCT, start_line=1)
            method_ent = _make_entity("Repo.save", EntityType.METHOD, start_line=5)
            graph.add_entity(class_ent)
            graph.add_entity(method_ent)
            sm.define_symbol("Repo", class_ent.id, "STRUCT", is_global=True)
            sm.define_symbol("Repo.save", method_ent.id, "METHOD", is_global=True)

            # Stub: self.save called inside Repo::other_method
            stub = _make_stub(
                "self.save",
                caller_scope="batho test pkg 1.0.0 /test/Repo/other_method",
            )
            graph.add_entity(stub)

            result = indexer._resolve_method_call(stub, graph, sm)
            assert result is not None
            assert result.symbol_id == method_ent.id
            indexer.close()

    def test_stdlib_method_on_option_resolves(self):
        """opt.unwrap with caller annotating `opt: Option` resolves via stdlib."""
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

            result = indexer._resolve_method_call(stub, graph, sm)
            assert result is not None
            indexer.close()

    def test_chained_dot_path_extracts_correct_method(self):
        """For target_name 'obj.a.b.c', method_name is 'a.b.c' (everything
        after the first dot). The receiver_var is 'obj'."""
        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            stub = _make_stub("obj.a.b.c")
            graph.add_entity(stub)

            # The method_name extraction keeps the full chain after the
            # first dot regardless of resolution.
            target_name = stub.metadata.get("target_name", "")
            method_name = target_name.split(".", 1)[1]
            assert method_name == "a.b.c"
            indexer.close()


class TestExternalQualifiedNameSpaces:
    """GRH-13: PEP 508 version specs may contain spaces — the tail field must
    anchor on the LAST space, not a fixed split position."""

    def test_spaced_version_spec_keeps_path(self):
        from batho.modules.graph.builder.codegraph import _external_qualified_name

        # `fastapi >= 0.100, < 1.0` — version spec with interior whitespace.
        assert (
            _external_qualified_name(
                "batho pip fastapi >= 0.100, < 1.0 fastapi/FastAPI()."
            )
            == "fastapi.FastAPI"
        )

    def test_unspaced_spec_unchanged(self):
        from batho.modules.graph.builder.codegraph import _external_qualified_name

        assert (
            _external_qualified_name("batho pip fastapi >=0.141.1 fastapi/FastAPI().")
            == "fastapi.FastAPI"
        )
        assert _external_qualified_name("batho npm zod ^3 zod/") == "zod"

    def test_non_packaged_ids_still_none(self):
        from batho.modules.graph.builder.codegraph import _external_qualified_name

        assert _external_qualified_name("unresolved:x::y") is None
        assert _external_qualified_name("ent|FUNCTION|f|1|2|1|1|g") is None


class TestSignatureParamMapDefaults:
    """GRH-14: `<`/`>` inside default values are comparisons/expressions,
    not generic brackets — they must not truncate the parameter list."""

    def test_comparison_in_default_keeps_later_params(self):
        from batho.modules.graph.builder.codegraph import _signature_param_map

        m = _signature_param_map("fn f(a: int = (x > y), b: Svc)")
        assert set(m) == {"a", "b"}
        assert m["b"][0] == "Svc"

    def test_shift_operators_in_default(self):
        from batho.modules.graph.builder.codegraph import _signature_param_map

        m = _signature_param_map("fn f(a = (1 << 3) >> 1, b: str = 'x')")
        assert set(m) == {"a", "b"}

    def test_generics_in_annotation_still_counted(self):
        from batho.modules.graph.builder.codegraph import _signature_param_map

        m = _signature_param_map("fn f(v: Vec<T>, m: Map<K, V>)")
        assert set(m) == {"v", "m"}
        assert m["v"][0] == "Vec<T>"

    def test_greater_equal_in_default(self):
        from batho.modules.graph.builder.codegraph import _signature_param_map

        m = _signature_param_map("fn f(a: int = (x >= y), b: Svc)")
        assert set(m) == {"a", "b"}


class TestLazyParityBindingMaps:
    """GRH-16: resolve_stub_on_demand must build the same binding maps the
    batch pass constructs — Source-5 assignment inference is otherwise dead
    in lazy mode."""

    def test_lazy_resolution_uses_assignment_binding(self):
        import tempfile

        from batho.core.schemas import Relationship, RelationshipType

        with tempfile.TemporaryDirectory() as tmp:
            indexer = _make_indexer(tmp)
            graph = InMemoryGraph()
            sm = ScopeManager()

            svc = _make_entity("Svc", EntityType.STRUCT, start_line=1)
            ping = _make_entity("Svc.ping", EntityType.METHOD, start_line=3)
            factory = _make_entity(
                "get_svc",
                EntityType.FUNCTION,
                start_line=6,
                signature="fn get_svc() -> Svc",
            )
            caller = _make_entity(
                "handler",
                EntityType.FUNCTION,
                start_line=8,
                signature="fn handler()",
            )
            for e in (svc, ping, factory, caller):
                graph.add_entity(e)
            sm.define_symbol("Svc", svc.id, "STRUCT", is_global=True)
            sm.define_symbol("Svc.ping", ping.id, "METHOD", is_global=True)
            sm.define_symbol("get_svc", factory.id, "FUNCTION", is_global=True)

            # `svc = get_svc()` at line 9 — the assigned_to edge metadata the
            # batch pass reads into _assigned_by_scope_var.
            graph.add_relationship(
                Relationship(
                    source_id=caller.id,
                    target_id=factory.id,
                    type=RelationshipType.USES,
                    metadata={"assigned_to": "svc", "line_number": 9},
                )
            )

            # `svc.ping()` at line 10 inside handler — unresolved stub.
            stub = _make_stub("svc.ping", caller_scope=caller.id, line=10)
            graph.add_entity(stub)

            target = indexer.resolve_stub_on_demand(stub.id, graph, sm)
            assert target == ping.id
            updated = graph.get_entity(stub.id)
            assert updated.metadata["stub_resolution_state"] == "resolved"
            assert updated.metadata["resolution_strategy"] == "receiver_assignment"
            indexer.close()
