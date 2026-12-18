"""T33/T34 regression tests: Python relative-import, intra-class self-method,
and module-bounded attribute-read resolution.

T33 adds a dotted-relative tier for Python import stubs (``from .writer import
f`` captures target_name ``.writer.f``): the leading-dot count addresses the
importer's package chain (PEP 328), ascents are bounded at the top-level
package, and the member must name an entity anchored in the resolved module.

T34 adds (a) intra-class ``self.<name>`` resolution through the enclosing
class's parent chain and its INHERITS (MRO) chain, and (b) module-bounded
resolution of module-constant reads (``batho.mcp.errors.CLIENT_ERROR`` → the
module entity, with ``bounded_attribute`` provenance).
"""

import tempfile
from pathlib import Path

import pytest

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
from batho.modules.extraction.scope_manager import ScopeManager
from batho.modules.graph.builder.codegraph import CodeGraphIndexer, InMemoryGraph

_PKG = "batho test pkg 1.0.0"


def _indexer(tmp: Path) -> CodeGraphIndexer:
    return CodeGraphIndexer(cache_path=str(tmp / "cache"), root=str(tmp))


def _abs(tmp: Path, rel: str) -> str:
    return str(tmp / rel)


def _entity(
    name: str,
    entity_type: EntityType,
    tmp: Path,
    rel_file: str,
    parent_id: str | None = None,
) -> Entity:
    return Entity(
        type=entity_type,
        name=name,
        file=_abs(tmp, rel_file),
        start_line=1,
        end_line=2,
        metadata={},
        parent_id=parent_id,
        id_override=f"{_PKG} {rel_file}/{name}",
    )


def _module_entity(tmp: Path, rel_file: str) -> Entity:
    return Entity(
        type=EntityType.MODULE,
        name=rel_file.rsplit("/", 1)[-1].rsplit(".", 1)[0],
        file=_abs(tmp, rel_file),
        start_line=1,
        end_line=1,
        metadata={},
        id_override=f"{_PKG} {rel_file.rsplit('.', 1)[0]}/",
    )


def _stub(
    target_name: str,
    tmp: Path,
    rel_file: str,
    caller_scope: str,
    reference_type: str = "reads",
    receiver_var: str | None = None,
) -> Entity:
    if receiver_var is None and "." in target_name:
        receiver_var = ".".join(target_name.split(".")[:-1])
    return Entity(
        type=EntityType.EXTERNAL_SYMBOL,
        name=target_name,
        file=_abs(tmp, rel_file),
        start_line=3,
        end_line=3,
        metadata={
            "reference_type": reference_type,
            "resolution_reason": "contextual_stub",
            "stub_resolution_state": "pending",
            "caller_scope": caller_scope,
            "target_name": target_name,
            "receiver_var": receiver_var,
        },
        id_override=f"unresolved:{caller_scope}@3::{target_name}",
    )


def _pkg_fixture(tmp: Path) -> None:
    """A two-level package exercising both module.py and package/__init__.py
    module shapes (created as real files — the package-roots machinery reads
    markers from disk)."""
    (tmp / "pkg" / "sub").mkdir(parents=True)
    (tmp / "pkg" / "sub" / "sub").mkdir()
    (tmp / "pkg" / "sub" / "deep").mkdir()
    (tmp / "pkg" / "mcp").mkdir()
    for rel in (
        "pkg/__init__.py",
        "pkg/sub/__init__.py",
        "pkg/sub/sub/__init__.py",
        "pkg/sub/deep/__init__.py",
        "pkg/sub/deep/util.py",
        "pkg/sub/a.py",
        "pkg/sub/b.py",
        "pkg/sub/sub/c.py",
        "pkg/mcp/__init__.py",
        "pkg/mcp/errors.py",
        "pkg/shared.py",
    ):
        (tmp / rel).write_text("", encoding="utf-8")


def _register_modules(tmp: Path, sm: ScopeManager, graph: InMemoryGraph,
                      rel_files: list[str]) -> dict[str, Entity]:
    """Mint MODULE entities per file and register the dotted module paths
    (mirrors `_register_module_entities`: dotted registration only when the
    path has more than one segment)."""
    mods: dict[str, Entity] = {}
    for rel in rel_files:
        mod = _module_entity(tmp, rel)
        graph.add_entity(mod)
        mods[rel] = mod
        dotted = rel.rsplit(".", 1)[0].replace("/", ".")
        if dotted.count(".") >= 1:
            sm.define_symbol(dotted, mod.id, "MODULE", is_global=True)
    return mods


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _pkg_fixture(tmp_path)
    return tmp_path


# ---------------------------------------------------------------------------
# T33: Python dotted-relative imports
# ---------------------------------------------------------------------------


class TestRelativeImports:
    def _graph_with_members(self, tmp: Path, sm: ScopeManager) -> InMemoryGraph:
        graph = InMemoryGraph()
        graph.add_entity(_entity("f", EntityType.FUNCTION, tmp, "pkg/sub/b.py"))
        graph.add_entity(_entity("H", EntityType.CLASS, tmp, "pkg/shared.py"))
        graph.add_entity(_entity("g", EntityType.FUNCTION, tmp, "pkg/sub/sub/c.py"))
        _register_modules(
            tmp, sm, graph,
            [
                "pkg/__init__.py", "pkg/sub/__init__.py",
                "pkg/sub/sub/__init__.py", "pkg/mcp/__init__.py",
                "pkg/mcp/errors.py", "pkg/sub/b.py",
                "pkg/sub/sub/c.py", "pkg/shared.py",
            ],
        )
        return graph

    def test_one_dot_member(self, repo):
        """`from .b import f` in pkg/sub/a.py → the FUNCTION in b.py."""
        indexer = _indexer(repo)
        sm = ScopeManager()
        graph = self._graph_with_members(repo, sm)
        stub = _stub(".b.f", repo, "pkg/sub/a.py", f"{_PKG} pkg/sub/a.py/run")
        graph.add_entity(stub)
        info, strategy = indexer._resolve_single_stub(stub, graph, sm)
        assert info is not None
        assert strategy == "relative_path"
        assert info.symbol_id == f"{_PKG} pkg/sub/b.py/f"
        assert indexer._resolution_confidence_map()[strategy] == pytest.approx(0.85)
        indexer.close()

    def test_two_dot_class_member(self, repo):
        """`from ..shared import H` in pkg/sub/a.py → the CLASS in shared.py."""
        indexer = _indexer(repo)
        sm = ScopeManager()
        graph = self._graph_with_members(repo, sm)
        stub = _stub("..shared.H", repo, "pkg/sub/a.py", f"{_PKG} pkg/sub/a.py/run")
        graph.add_entity(stub)
        info, strategy = indexer._resolve_single_stub(stub, graph, sm)
        assert info is not None
        assert strategy == "relative_path"
        assert info.symbol_id == f"{_PKG} pkg/shared.py/H"
        indexer.close()

    def test_dotted_submodule_member(self, repo):
        """`from .sub.c import g` → the FUNCTION in pkg/sub/sub/c.py."""
        indexer = _indexer(repo)
        sm = ScopeManager()
        graph = self._graph_with_members(repo, sm)
        stub = _stub(".sub.c.g", repo, "pkg/sub/a.py", f"{_PKG} pkg/sub/a.py/run")
        graph.add_entity(stub)
        info, strategy = indexer._resolve_single_stub(stub, graph, sm)
        assert info is not None
        assert strategy == "relative_path"
        assert info.symbol_id == f"{_PKG} pkg/sub/sub/c.py/g"
        indexer.close()

    def test_bare_module_import(self, repo):
        """`from . import b` → the MODULE entity of pkg/sub/b.py."""
        indexer = _indexer(repo)
        sm = ScopeManager()
        graph = InMemoryGraph()
        mods = _register_modules(
            repo, sm, graph,
            [
                "pkg/__init__.py", "pkg/sub/__init__.py",
                "pkg/sub/sub/__init__.py", "pkg/mcp/__init__.py",
                "pkg/mcp/errors.py", "pkg/sub/b.py",
                "pkg/sub/sub/c.py", "pkg/shared.py",
            ],
        )
        graph.add_entity(_entity("f", EntityType.FUNCTION, repo, "pkg/sub/b.py"))
        graph.add_entity(_entity("H", EntityType.CLASS, repo, "pkg/shared.py"))
        graph.add_entity(_entity("g", EntityType.FUNCTION, repo, "pkg/sub/sub/c.py"))
        stub = _stub(".b", repo, "pkg/sub/a.py", f"{_PKG} pkg/sub/a.py/run")
        graph.add_entity(stub)
        info, strategy = indexer._resolve_single_stub(stub, graph, sm)
        assert info is not None
        assert strategy == "relative_path"
        assert info.symbol_id == mods["pkg/sub/b.py"].id
        indexer.close()

    def test_init_importer_package_context(self, repo):
        """A package entry (`pkg/sub/__init__.py`) addresses its own package
        with one dot — the __init__ stem is not a directory level."""
        indexer = _indexer(repo)
        sm = ScopeManager()
        graph = self._graph_with_members(repo, sm)
        stub = _stub(".b.f", repo, "pkg/sub/__init__.py", f"{_PKG} pkg/sub/entry")
        graph.add_entity(stub)
        info, strategy = indexer._resolve_single_stub(stub, graph, sm)
        assert info is not None
        assert strategy == "relative_path"
        assert info.symbol_id == f"{_PKG} pkg/sub/b.py/f"
        indexer.close()

    def test_member_absent_stays_pending(self, repo):
        """Member absent from the resolved module — no close-enough fallback."""
        indexer = _indexer(repo)
        sm = ScopeManager()
        graph = self._graph_with_members(repo, sm)
        stub = _stub(".b.gone", repo, "pkg/sub/a.py", f"{_PKG} pkg/sub/a.py/run")
        graph.add_entity(stub)
        info, strategy = indexer._resolve_single_stub(stub, graph, sm)
        assert info is None
        assert strategy == "unresolved"
        indexer.close()

    def test_ascent_beyond_package_root(self, repo):
        """Three dots from pkg/sub/a.py escape the top-level package."""
        indexer = _indexer(repo)
        sm = ScopeManager()
        graph = self._graph_with_members(repo, sm)
        stub = _stub("...shared.H", repo, "pkg/sub/a.py", f"{_PKG} pkg/sub/a.py/run")
        graph.add_entity(stub)
        info, strategy = indexer._resolve_single_stub(stub, graph, sm)
        assert info is None
        assert strategy == "unresolved"
        indexer.close()

    def test_untracked_module(self, repo):
        """Import of a module outside the scan scope stays pending."""
        indexer = _indexer(repo)
        sm = ScopeManager()
        graph = self._graph_with_members(repo, sm)
        stub = _stub(".phantom.x", repo, "pkg/sub/a.py", f"{_PKG} pkg/sub/a.py/run")
        graph.add_entity(stub)
        info, strategy = indexer._resolve_single_stub(stub, graph, sm)
        assert info is None
        assert strategy == "unresolved"
        indexer.close()

    def test_js_specifiers_untouched(self, repo):
        """Mixed repo: a JS './x' specifier still resolves through the
        existing path, and a leading-dot target in a .ts file does not
        resolve (the Python tier is language-gated)."""
        indexer = _indexer(repo)
        sm = ScopeManager()
        graph = InMemoryGraph()
        x_mod = _module_entity(repo, "pkg/sub/x.ts")
        graph.add_entity(x_mod)
        sm.define_symbol("pkg.sub.x", x_mod.id, "MODULE", is_global=True)
        js_stub = _stub("./x", repo, "pkg/sub/comp.ts", f"{_PKG} pkg/sub/comp/run")
        graph.add_entity(js_stub)
        info, strategy = indexer._resolve_single_stub(js_stub, graph, sm)
        assert info is not None
        assert strategy == "relative_path"
        assert info.symbol_id == x_mod.id
        py_shaped = _stub(".x", repo, "pkg/sub/comp.ts", f"{_PKG} pkg/sub/comp/run")
        graph.add_entity(py_shaped)
        info, strategy = indexer._resolve_single_stub(py_shaped, graph, sm)
        assert info is None
        assert strategy == "unresolved"
        indexer.close()

    def test_deterministic_across_rebuilds(self, repo):
        """Same input → same target and strategy on a fresh graph."""
        results = []
        for _ in range(2):
            indexer = _indexer(repo)
            sm = ScopeManager()
            graph = self._graph_with_members(repo, sm)
            stub = _stub("..shared.H", repo, "pkg/sub/a.py", f"{_PKG} pkg/sub/a.py/run")
            graph.add_entity(stub)
            info, strategy = indexer._resolve_single_stub(stub, graph, sm)
            results.append((info.symbol_id if info else None, strategy))
            indexer.close()
        assert results[0] == results[1]
        assert results[0][1] == "relative_path"


# ---------------------------------------------------------------------------
# T34 F1: intra-class self.<name> resolution
# ---------------------------------------------------------------------------


class TestSelfMethods:
    def _class_fixture(
        self, tmp: Path, graph: InMemoryGraph,
    ) -> tuple[Entity, Entity, Entity]:
        """Widget.run (caller) inside class Widget; helper defined on Widget."""
        widget = _entity("Widget", EntityType.CLASS, tmp, "pkg/sub/a.py")
        graph.add_entity(widget)
        caller = _entity(
            "Widget.run", EntityType.METHOD, tmp, "pkg/sub/a.py",
            parent_id=widget.id,
        )
        graph.add_entity(caller)
        helper = _entity("Widget.helper", EntityType.METHOD, tmp, "pkg/sub/a.py")
        graph.add_entity(helper)
        return widget, caller, helper

    def test_same_class_self_method(self, repo):
        """self.helper() inside Widget.run → Widget.helper via the enclosing
        class (the class name is deliberately unregistered in the symbol
        table, so the receiver-typing tiers cannot claim it)."""
        indexer = _indexer(repo)
        graph = InMemoryGraph()
        sm = ScopeManager()
        _widget, caller, helper = self._class_fixture(repo, graph)
        stub = _stub(
            "self.helper", repo, "pkg/sub/a.py", caller.id,
            reference_type="calls", receiver_var="self",
        )
        graph.add_entity(stub)
        info, strategy = indexer._resolve_single_stub(stub, graph, sm)
        assert info is not None
        assert strategy == "enclosing_class_method"
        assert info.symbol_id == helper.id
        assert indexer._resolution_confidence_map()[strategy] == pytest.approx(0.85)
        indexer.close()

    def test_inherited_method_via_mro(self, repo):
        """self._create_entity() in a subclass resolves to the base class's
        method by walking the INHERITS chain."""
        indexer = _indexer(repo)
        graph = InMemoryGraph()
        sm = ScopeManager()
        base = _entity("Base", EntityType.CLASS, repo, "pkg/mcp/errors.py")
        graph.add_entity(base)
        base_method = _entity(
            "Base._create_entity", EntityType.METHOD, repo, "pkg/mcp/errors.py",
        )
        graph.add_entity(base_method)
        # Extraction records base classes as `bases` metadata (the INHERITS
        # edges are derived from it only after resolution — the MRO walk
        # reads the same source evidence).
        child_entity = _entity("Child", EntityType.CLASS, repo, "pkg/sub/a.py")
        child = child_entity._evolve(metadata={"bases": ["Base"]})
        graph.add_entity(child)
        caller = _entity(
            "Child.run", EntityType.METHOD, repo, "pkg/sub/a.py",
            parent_id=child.id,
        )
        graph.add_entity(caller)
        stub = _stub(
            "self._create_entity", repo, "pkg/sub/a.py", caller.id,
            reference_type="calls", receiver_var="self",
        )
        graph.add_entity(stub)
        info, strategy = indexer._resolve_single_stub(stub, graph, sm)
        assert info is not None
        assert strategy == "enclosing_class_method"
        assert info.symbol_id == base_method.id
        indexer.close()

    def test_deep_receiver_chain_stays_pending(self, repo):
        """`self.logger.warning` is a chain, not a direct member — stays
        pending (the deep-receiver guard owns those shapes)."""
        indexer = _indexer(repo)
        graph = InMemoryGraph()
        sm = ScopeManager()
        self._class_fixture(repo, graph)
        stub = _stub(
            "self.logger.warning", repo, "pkg/sub/a.py", f"{_PKG} pkg/sub/a.py/Widget.run",
            reference_type="calls", receiver_var="self.logger",
        )
        graph.add_entity(stub)
        info, strategy = indexer._resolve_single_stub(stub, graph, sm)
        assert info is None
        assert strategy == "unresolved"
        indexer.close()

    def test_non_python_self_untouched(self, repo):
        """A .ts stub with a self receiver never enters the Python tier."""
        indexer = _indexer(repo)
        graph = InMemoryGraph()
        sm = ScopeManager()
        stub = _stub(
            "self.foo", repo, "pkg/sub/comp.ts", f"{_PKG} pkg/sub/comp.ts/run",
            reference_type="calls", receiver_var="self",
        )
        graph.add_entity(stub)
        info, strategy = indexer._resolve_single_stub(stub, graph, sm)
        assert info is None
        assert strategy == "unresolved"
        indexer.close()

    def test_receiver_tier_precedence_unchanged(self, repo):
        """No regression: when the receiver-typing tiers can resolve, they
        keep primary (their strategy keys and confidences are unchanged)."""
        indexer = _indexer(repo)
        graph = InMemoryGraph()
        sm = ScopeManager()
        method_ent = _entity(
            "Cursor.execute", EntityType.METHOD, repo, "pkg/sub/a.py",
        )
        graph.add_entity(method_ent)
        sm.define_symbol("Cursor", f"{_PKG} pkg/sub/a.py/Cursor", "CLASS", is_global=True)
        sm.define_symbol("Cursor.execute", method_ent.id, "METHOD", is_global=True)
        caller = Entity(
            type=EntityType.FUNCTION,
            name="handler",
            file=_abs(repo, "pkg/sub/a.py"),
            start_line=5,
            end_line=6,
            metadata={},
            signature="def handler(cursor: Cursor) -> None",
            id_override=f"{_PKG} pkg/sub/a.py/handler",
        )
        graph.add_entity(caller)
        stub = _stub(
            "cursor.execute", repo, "pkg/sub/a.py", caller.id,
            reference_type="calls", receiver_var="cursor",
        )
        graph.add_entity(stub)
        info, strategy = indexer._resolve_single_stub(stub, graph, sm)
        assert info is not None
        assert strategy in ("receiver_param", "receiver_type")
        indexer.close()


# ---------------------------------------------------------------------------
# T34 F2: module-bounded attribute reads
# ---------------------------------------------------------------------------


class TestModuleBounded:
    def _register_all(self, tmp: Path, sm: ScopeManager, graph: InMemoryGraph):
        mods = _register_modules(
            tmp, sm, graph,
            [
                "pkg/__init__.py", "pkg/sub/__init__.py",
                "pkg/sub/deep/__init__.py", "pkg/sub/deep/util.py",
                "pkg/mcp/__init__.py", "pkg/mcp/errors.py",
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
            "pkg.mcp.errors.CLIENT_ERROR", repo, "pkg/sub/a.py",
            f"{_PKG} pkg/sub/a.py/run", reference_type="reads",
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
            "pkg.__version__", repo, "pkg/sub/a.py", f"{_PKG} pkg/sub/a.py/run",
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
            "pkg.sub.deep.MISSING.CONST", repo, "pkg/sub/a.py",
            f"{_PKG} pkg/sub/a.py/run", reference_type="reads",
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
            "present_fn", EntityType.FUNCTION, repo, "pkg/mcp/errors.py",
        )
        graph.add_entity(member)
        stub = _stub(
            "pkg.mcp.errors.present_fn", repo, "pkg/sub/a.py",
            f"{_PKG} pkg/sub/a.py/run", reference_type="reads",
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
            "pkg.mcp.errors.CLIENT_ERROR", repo, "pkg/sub/a.py",
            f"{_PKG} pkg/sub/a.py/run", reference_type="calls",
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
            "run", EntityType.FUNCTION, repo, "pkg/sub/a.py",
        )
        graph.add_entity(caller)
        stub = _stub(
            "pkg.mcp.errors.CLIENT_ERROR", repo, "pkg/sub/a.py", caller.id,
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
            "run", EntityType.FUNCTION, repo, "pkg/sub/a.py",
        )
        graph.add_entity(caller)
        stub = _stub(
            "pkg.mcp.errors.CLIENT_ERROR", repo, "pkg/sub/a.py", caller.id,
            reference_type="reads",
        )
        graph.add_entity(stub)
        graph.add_relationships_batch([
            Relationship(
                source_id=caller.id,
                target_id=stub.id,
                type=RelationshipType.READS,
                metadata={},
            ),
        ])
        target_id = indexer.resolve_stub_on_demand(stub.id, graph, sm)
        assert target_id is not None
        updated = graph.get_entity(stub.id)
        assert updated.metadata["resolution_strategy"] == "module_attribute_bounded"
        assert updated.metadata["bounded_attribute"] == "CLIENT_ERROR"
        indexer.close()
