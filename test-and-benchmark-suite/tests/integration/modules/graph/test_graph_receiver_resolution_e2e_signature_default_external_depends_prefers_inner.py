"""tests/integration/modules/graph/test_graph_receiver_resolution_e2e_signature_default_external_depends_prefers_inner.py — behaviour-split from tests/integration/modules/graph/test_graph_receiver_resolution_e2e.py."""

import json

from pathlib import Path

import pytest

from batho.modules.storage.arrow_bundle.reader import BathoBundleReader

from batho.orchestrator.build import BuildOptions, run_build
from tests.integration.modules.graph.test_graph_receiver_resolution_e2e import _call_targets_containing
from tests.integration.modules.graph.test_graph_receiver_resolution_e2e import _calls
from tests.integration.modules.graph.test_graph_receiver_resolution_e2e import _deep_receiver_graph
from tests.integration.modules.graph.test_graph_receiver_resolution_e2e import _entity_name
from tests.integration.modules.graph.test_graph_receiver_resolution_e2e import _ext_fixture
from tests.integration.modules.graph.test_graph_receiver_resolution_e2e import _mk_ent
from tests.integration.modules.graph.test_graph_receiver_resolution_e2e import _strategy
from tests.integration.modules.graph.test_graph_receiver_resolution_e2e import _stub_ent
from tests.integration.modules.graph.test_graph_receiver_resolution_e2e import _ts_resolved_calls
from tests.integration.modules.graph.test_graph_receiver_resolution_e2e import reader
from tests.integration.modules.graph.test_graph_receiver_resolution_e2e import reassignment_reader
from tests.integration.modules.graph.test_graph_receiver_resolution_e2e import reassignment_repo
from tests.integration.modules.graph.test_graph_receiver_resolution_e2e import repo_dir
from tests.integration.modules.graph.test_graph_receiver_resolution_e2e import ts_reader
from tests.integration.modules.graph.test_graph_receiver_resolution_e2e import ts_repo
















def test_signature_default_external_depends_prefers_inner(tmp_path):
    """`endpoint(svc=Depends(get_graph_service))` — bare `Depends` resolving
    to external `fastapi.Depends` must not type `svc` as the wrapper;
    `svc.get_entity()` resolves to GraphService.get_entity."""
    from batho.core.schemas import Entity, EntityType
    from batho.modules.extraction.scope_manager import ScopeManager
    from batho.modules.graph.builder.codegraph import CodeGraphIndexer, InMemoryGraph

    indexer = CodeGraphIndexer(cache_path=str(tmp_path / "c"), root=str(tmp_path))
    graph = InMemoryGraph()
    sm = ScopeManager()

    dep_id = "batho pip fastapi >=0.141.1 fastapi/Depends()."
    graph.add_entity(
        Entity(
            type=EntityType.EXTERNAL_SYMBOL,
            name="fastapi.Depends",
            file="",
            start_line=1,
            end_line=1,
            metadata={"is_external": True},
            id_override=dep_id,
        )
    )
    sm.add_external_symbol("Depends", dep_id, "external")

    svc_cls = _mk_ent("GraphService", EntityType.CLASS, "/t/svc.py")
    get_ent = _mk_ent("GraphService.get_entity", EntityType.METHOD, "/t/svc.py")
    factory = _mk_ent(
        "get_graph_service",
        EntityType.FUNCTION,
        "/t/svc.py",
        signature="get_graph_service() -> GraphService",
    )
    for e in (svc_cls, get_ent, factory):
        graph.add_entity(e)
    sm.define_symbol("GraphService", svc_cls.id, "CLASS", is_global=True)
    sm.define_symbol("GraphService.get_entity", get_ent.id, "METHOD", is_global=True)
    sm.define_symbol("get_graph_service", factory.id, "FUNCTION", is_global=True)

    caller_id = "batho test pkg 1.0.0 /t/main.py/endpoint()."
    graph.add_entity(
        Entity(
            type=EntityType.FUNCTION,
            name="endpoint",
            file="/t/main.py",
            start_line=1,
            end_line=30,
            signature="endpoint(svc=Depends(get_graph_service))",
            id_override=caller_id,
        )
    )
    stub = _stub_ent("svc.get_entity", caller_id, "svc", line=10)
    graph.add_entity(stub)

    indexer.resolve_contextual_stubs(graph, sm)
    updated = graph.get_entity(stub.id)
    assert updated.metadata.get("resolved_target_id") == get_ent.id, (
        f"svc typed by the Depends wrapper, not the inner callee: "
        f"{updated.metadata}"
    )
    indexer.close()


def test_self_attr_call_not_typed_by_enclosing_class(tmp_path):
    """`self.db.execute()` with no resolvable type on `db` must stay
    unresolved — never fabricate `Repo.execute` (the enclosing class member).
    """
    indexer, graph, sm, stub, repo_exec_id = _deep_receiver_graph(tmp_path)
    indexer.resolve_contextual_stubs(graph, sm)
    updated = graph.get_entity(stub.id)
    assert (
        updated.metadata.get("stub_resolution_state") != "resolved"
    ), f"self.db.execute resolved via the enclosing class: {updated.metadata}"
    assert updated.metadata.get("resolved_target_id") != repo_exec_id
    indexer.close()
    indexer.close()


def test_self_attr_legacy_receiver_var_no_fabrication(tmp_path):
    """GRH-01 regression with the real pre-fix production shape:
    extraction stored only the FIRST receiver segment
    (`receiver_var="self"`), so the deep-receiver guard never ran and
    `self.db.execute` was typed by the enclosing class → fabricated
    `Repo.execute`. The resolver now derives the full chain from
    target_name, so the metadata shape can't reintroduce the bug."""
    indexer, graph, sm, stub, repo_exec_id = _deep_receiver_graph(tmp_path)
    stub.metadata["receiver_var"] = "self"  # production shape, pre-fix
    indexer.resolve_contextual_stubs(graph, sm)
    updated = graph.get_entity(stub.id)
    assert (
        updated.metadata.get("stub_resolution_state") != "resolved"
    ), f"self.db.execute resolved via the enclosing class: {updated.metadata}"
    assert updated.metadata.get("resolved_target_id") != repo_exec_id
    indexer.close()


def test_unresolvable_depends_inner_does_not_type_wrapper(tmp_path):
    """GRH-08: `svc=Depends(<unresolvable>)` must NOT type `svc` as
    `fastapi.Depends` — the meaningful inner dependency is unknown, so the
    wrapper's own qualified name is wrong, not merely unknown."""
    from batho.core.schemas import Entity, EntityType
    from batho.modules.extraction.scope_manager import ScopeManager
    from batho.modules.graph.builder.codegraph import CodeGraphIndexer, InMemoryGraph

    indexer = CodeGraphIndexer(cache_path=str(tmp_path / "c"), root=str(tmp_path))
    graph = InMemoryGraph()
    sm = ScopeManager()

    dep_id = "batho pip fastapi >=0.141.1 fastapi/Depends()."
    graph.add_entity(
        Entity(
            type=EntityType.EXTERNAL_SYMBOL,
            name="fastapi.Depends",
            file="",
            start_line=1,
            end_line=1,
            metadata={"is_external": True},
            id_override=dep_id,
        )
    )
    sm.add_external_symbol("Depends", dep_id, "external")

    caller_id = "batho test pkg 1.0.0 /t/main.py/endpoint()."
    graph.add_entity(
        Entity(
            type=EntityType.FUNCTION,
            name="endpoint",
            file="/t/main.py",
            start_line=1,
            end_line=30,
            signature="endpoint(svc=Depends(totally_unknown_thing))",
            id_override=caller_id,
        )
    )
    stub = _stub_ent("svc.get_entity", caller_id, "svc", line=10)
    graph.add_entity(stub)

    indexer.resolve_contextual_stubs(graph, sm)
    updated = graph.get_entity(stub.id)
    assert (
        updated.metadata.get("resolved_target_id") is None
    ), f"svc fabricated a fastapi.Depends member edge: {updated.metadata}"
    indexer.close()


def test_call_result_type_recovers_unresolved_stub_callee(tmp_path):
    """GRH-07: `_call_result_type` on an `unresolved:` stub id recovers the
    real callee via the stub entity's target_name metadata."""
    from batho.core.schemas import EntityType
    from batho.modules.extraction.scope_manager import ScopeManager
    from batho.modules.graph.builder.codegraph import CodeGraphIndexer, InMemoryGraph

    indexer = CodeGraphIndexer(cache_path=str(tmp_path / "c"), root=str(tmp_path))
    graph = InMemoryGraph()
    sm = ScopeManager()

    factory = _mk_ent(
        "get_graph_service",
        EntityType.FUNCTION,
        "/t/svc.py",
        signature="get_graph_service() -> GraphService",
    )
    graph.add_entity(factory)
    sm.define_symbol("get_graph_service", factory.id, "FUNCTION", is_global=True)

    # The callee arrives as an unresolved-stub id whose stub entity exists.
    stub = _stub_ent(
        "get_graph_service",
        "batho test pkg 1.0.0 /t/main.py",
        "",
        line=4,
    )
    graph.add_entity(stub)

    picked = indexer._call_result_type(stub.id, None, graph, sm)
    assert picked == "GraphService"
    indexer.close()


def test_file_param_map_deterministic_first_wins(tmp_path):
    """GRH-05: two same-file callables annotate `x` differently — the
    file-wide param map must pick deterministically (sorted by entity id),
    not by set-iteration order."""
    from batho.core.schemas import EntityType
    from batho.modules.extraction.scope_manager import ScopeManager
    from batho.modules.graph.builder.codegraph import CodeGraphIndexer, InMemoryGraph

    indexer = CodeGraphIndexer(cache_path=str(tmp_path / "c"), root=str(tmp_path))
    graph = InMemoryGraph()
    sm = ScopeManager()

    # Entity ids sort "aaa" before "zzz" — aaa's annotation must win.
    ent_z = _mk_ent(
        "zzz_caller",
        EntityType.FUNCTION,
        "/t/main.py",
        signature="zzz_caller(x: TypeZ)",
    )
    ent_a = _mk_ent(
        "aaa_caller",
        EntityType.FUNCTION,
        "/t/main.py",
        signature="aaa_caller(x: TypeA)",
    )
    # Insert z first so insertion order can't save us.
    graph.add_entity(ent_z)
    graph.add_entity(ent_a)

    # _stub_ent already places the stub in /t/main.py alongside the callers.
    stub = _stub_ent(
        "x.m",
        "batho test pkg 1.0.0 /t/other.py/none#1",
        "x",
        line=9,
    )
    graph.add_entity(stub)

    cache: dict = {}
    res = indexer._infer_variable_type_with_source(
        "x", stub, graph, sm, _file_param_type_cache=cache
    )
    assert res is not None, "file-param map produced nothing"
    assert res[0] == "TypeA", f"nondeterministic file-param map: {res}"
    indexer.close()
