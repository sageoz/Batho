"""tests/unit/modules/graph/test_graph_py_relative_and_self_resolution_module_bounded.py — behaviour-split from tests/unit/modules/graph/test_graph_py_relative_and_self_resolution.py."""

import tempfile

from pathlib import Path

import pytest

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType

from batho.modules.extraction.scope_manager import ScopeManager

from batho.modules.graph.builder.codegraph import CodeGraphIndexer, InMemoryGraph
from tests.unit.modules.graph.test_graph_py_relative_and_self_resolution import _abs
from tests.unit.modules.graph.test_graph_py_relative_and_self_resolution import _entity
from tests.unit.modules.graph.test_graph_py_relative_and_self_resolution import _indexer
from tests.unit.modules.graph.test_graph_py_relative_and_self_resolution import _module_entity
from tests.unit.modules.graph.test_graph_py_relative_and_self_resolution import _pkg_fixture
from tests.unit.modules.graph.test_graph_py_relative_and_self_resolution import _register_modules
from tests.unit.modules.graph.test_graph_py_relative_and_self_resolution import _stub
from tests.unit.modules.graph.test_graph_py_relative_and_self_resolution import repo

_PKG = "batho test pkg 1.0.0"









class TestModuleBounded:
    def _register_all(self, tmp: Path, sm: ScopeManager, graph: InMemoryGraph):
        mods = _register_modules(
            tmp,
            sm,
            graph,
            [
                "pkg/__init__.py",
                "pkg/sub/__init__.py",
                "pkg/sub/deep/__init__.py",
                "pkg/sub/deep/util.py",
                "pkg/mcp/__init__.py",
                "pkg/mcp/errors.py",
            ],
        )
        return mods

    def test_module_constant_read(self, repo):
        """pkg.mcp.errors.CLIENT_ERROR → the module entity with
        bounded_attribute provenance at 0.70."""
        indexer = _indexer(repo)
        graph = InMemoryGraph()
        sm = ScopeManager()
        mods = self._register_all(repo, sm, graph)
        stub = _stub(
            "pkg.mcp.errors.CLIENT_ERROR",
            repo,
            "pkg/sub/a.py",
            f"{_PKG} pkg/sub/a.py/run",
            reference_type="reads",
        )
        graph.add_entity(stub)
        info, strategy = indexer._resolve_single_stub(stub, graph, sm)
        assert info is not None
        assert strategy == "module_attribute_bounded"
        assert info.symbol_id == mods["pkg/mcp/errors.py"].id
        assert indexer._resolution_confidence_map()[strategy] == pytest.approx(0.70)
        indexer.close()

    def test_single_segment_root_chain(self, repo):
        """batho.__version__-shaped chains resolve through the root package
        (single-segment modules never register dotted — the module map
        covers them)."""
        indexer = _indexer(repo)
        graph = InMemoryGraph()
        sm = ScopeManager()
        mods = self._register_all(repo, sm, graph)
        stub = _stub(
            "pkg.__version__",
            repo,
            "pkg/sub/a.py",
            f"{_PKG} pkg/sub/a.py/run",
            reference_type="reads",
        )
        graph.add_entity(stub)
        info, strategy = indexer._resolve_single_stub(stub, graph, sm)
        assert info is not None
        assert strategy == "module_attribute_bounded"
        assert info.symbol_id == mods["pkg/__init__.py"].id
        indexer.close()

    def test_failed_submodule_hop_stays_pending(self, repo):
        """pkg.sub.deep.MISSING.CONST — the MISSING hop resolves nowhere, so
        the whole reference stays pending (no partial fabrication)."""
        indexer = _indexer(repo)
        graph = InMemoryGraph()
        sm = ScopeManager()
        self._register_all(repo, sm, graph)
        stub = _stub(
            "pkg.sub.deep.MISSING.CONST",
            repo,
            "pkg/sub/a.py",
            f"{_PKG} pkg/sub/a.py/run",
            reference_type="reads",
        )
        graph.add_entity(stub)
        info, strategy = indexer._resolve_single_stub(stub, graph, sm)
        assert info is None
        assert strategy == "unresolved"
        indexer.close()

    def test_present_attribute_never_bounded(self, repo):
        """When the trailing attribute names a real entity in the module, the
        bounded tier must not coarsen it to a module-level edge: the member
        resolves as a symbol (existing receiver tier) or stays pending —
        never `module_attribute_bounded`."""
        indexer = _indexer(repo)
        sm = ScopeManager()
        graph = InMemoryGraph()
        self._register_all(repo, sm, graph)
        member = _entity(
            "present_fn",
            EntityType.FUNCTION,
            repo,
            "pkg/mcp/errors.py",
        )
        graph.add_entity(member)
        stub = _stub(
            "pkg.mcp.errors.present_fn",
            repo,
            "pkg/sub/a.py",
            f"{_PKG} pkg/sub/a.py/run",
            reference_type="reads",
        )
        graph.add_entity(stub)
        info, strategy = indexer._resolve_single_stub(stub, graph, sm)
        assert strategy != "module_attribute_bounded"
        assert info is None or info.symbol_id == member.id
        indexer.close()

    def test_calls_never_bounded(self, repo):
        """The bounded tier is a reads/imports decision — calls stay pending."""
        indexer = _indexer(repo)
        graph = InMemoryGraph()
        sm = ScopeManager()
        self._register_all(repo, sm, graph)
        stub = _stub(
            "pkg.mcp.errors.CLIENT_ERROR",
            repo,
            "pkg/sub/a.py",
            f"{_PKG} pkg/sub/a.py/run",
            reference_type="calls",
        )
        graph.add_entity(stub)
        info, strategy = indexer._resolve_single_stub(stub, graph, sm)
        assert info is None
        assert strategy == "unresolved"
        indexer.close()

    def test_batch_persists_bounded_attribute(self, repo):
        """resolve_contextual_stubs merges bounded_attribute into the
        relationship rewrite metadata (the persisted provenance channel)."""
        indexer = _indexer(repo)
        graph = InMemoryGraph()
        sm = ScopeManager()
        self._register_all(repo, sm, graph)
        caller = _entity(
            "run",
            EntityType.FUNCTION,
            repo,
            "pkg/sub/a.py",
        )
        graph.add_entity(caller)
        stub = _stub(
            "pkg.mcp.errors.CLIENT_ERROR",
            repo,
            "pkg/sub/a.py",
            caller.id,
            reference_type="reads",
        )
        graph.add_entity(stub)
        rel = Relationship(
            source_id=caller.id,
            target_id=stub.id,
            type=RelationshipType.READS,
            metadata={},
        )
        graph.add_relationships_batch([rel])
        resolved, _unresolved = indexer.resolve_contextual_stubs(graph, sm)
        assert resolved == 1
        meta = indexer.stub_resolutions[stub.id][2]
        assert meta["resolution_strategy"] == "module_attribute_bounded"
        assert meta["bounded_attribute"] == "CLIENT_ERROR"
        updated_rel = graph.get_rels_by_endpoint(caller.id)[0]
        assert updated_rel.metadata.get("bounded_attribute") == "CLIENT_ERROR"
        indexer.close()

    def test_on_demand_persists_bounded_attribute(self, repo):
        """resolve_stub_on_demand carries the provenance into the stub's
        in-memory metadata (queries read the same channel)."""
        indexer = _indexer(repo)
        graph = InMemoryGraph()
        sm = ScopeManager()
        self._register_all(repo, sm, graph)
        caller = _entity(
            "run",
            EntityType.FUNCTION,
            repo,
            "pkg/sub/a.py",
        )
        graph.add_entity(caller)
        stub = _stub(
            "pkg.mcp.errors.CLIENT_ERROR",
            repo,
            "pkg/sub/a.py",
            caller.id,
            reference_type="reads",
        )
        graph.add_entity(stub)
        graph.add_relationships_batch(
            [
                Relationship(
                    source_id=caller.id,
                    target_id=stub.id,
                    type=RelationshipType.READS,
                    metadata={},
                ),
            ]
        )
        target_id = indexer.resolve_stub_on_demand(stub.id, graph, sm)
        assert target_id is not None
        updated = graph.get_entity(stub.id)
        assert updated.metadata["resolution_strategy"] == "module_attribute_bounded"
        assert updated.metadata["bounded_attribute"] == "CLIENT_ERROR"
        indexer.close()
