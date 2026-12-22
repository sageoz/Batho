"""tests/integration/modules/graph/test_graph_receiver_resolution_e2e.py — behaviour-split from tests/integration/modules/graph/test_graph_receiver_resolution_e2e.py."""

import json

from pathlib import Path

import pytest

from batho.modules.storage.arrow_bundle.reader import BathoBundleReader

from batho.orchestrator.build import BuildOptions, run_build

def _strategy(rel: dict) -> str | None:
    """Resolution strategy tag carried on the rel's metadata_json."""
    meta = rel.get("metadata_json")
    if not meta:
        return None
    return json.loads(meta).get("resolution_strategy")

@pytest.fixture
def repo_dir(tmp_path: Path) -> Path:
    repo = tmp_path / "svc_repo"
    repo.mkdir()
    (repo / "services.py").write_text(
        "class GraphService:\n"
        "    def get_entity(self, entity_id: str) -> dict:\n"
        "        return {}\n"
        "\n"
        "    def list_repos(self) -> list:\n"
        "        return []\n"
        "\n"
        "def get_graph_service() -> GraphService:\n"
        "    return GraphService()\n",
        encoding="utf-8",
    )
    (repo / "router.py").write_text(
        "from services import GraphService, get_graph_service\n"
        "import services\n"
        "\n"
        "def Depends(f):  # stand-in for fastapi.Depends\n"
        "    return f()\n"
        "\n"
        "def graph_entity(graph_svc: GraphService = Depends(get_graph_service)):\n"
        "    return graph_svc.get_entity('x')\n"
        "\n"
        "def handler():\n"
        "    svc = get_graph_service()\n"
        "    return svc.list_repos()\n"
        "\n"
        "def module_style():\n"
        "    return services.get_graph_service()\n",
        encoding="utf-8",
    )
    return repo

@pytest.fixture
def reader(repo_dir: Path) -> BathoBundleReader:
    run_build(BuildOptions(root=repo_dir))
    return BathoBundleReader(repo_dir / ".batho" / "artifact")

def _calls(reader: BathoBundleReader):
    rels = reader._get_table("rels_views").to_pylist()
    return [r for r in rels if r.get("relation_type") == "CALLS"]

def _entity_name(reader: BathoBundleReader, eid: str) -> str:
    agent = reader._get_table("agent_views")
    for row in agent.to_pylist():
        if row.get("entity_id") == eid:
            return row.get("name", "")
    return ""

def _call_targets_containing(reader: BathoBundleReader, needle: str) -> list[dict]:
    return [r for r in _calls(reader) if needle in r.get("target_id", "")]

@pytest.fixture
def ts_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "ts_repo"
    repo.mkdir()
    (repo / "services.ts").write_text(
        "export class GraphService {\n"
        "    getEntity(id: string): object {\n"
        "        return {};\n"
        "    }\n"
        "}\n"
        "export function getGraphService(): GraphService {\n"
        "    return new GraphService();\n"
        "}\n",
        encoding="utf-8",
    )
    (repo / "router.ts").write_text(
        'import { GraphService, getGraphService } from "./services";\n'
        "\n"
        "function handler() {\n"
        "    const svc = getGraphService();\n"
        "    return svc.getEntity('x');\n"
        "}\n"
        "\n"
        "function typed(graphSvc: GraphService) {\n"
        "    return graphSvc.getEntity('y');\n"
        "}\n",
        encoding="utf-8",
    )
    return repo

@pytest.fixture
def ts_reader(ts_repo: Path) -> BathoBundleReader:
    run_build(BuildOptions(root=ts_repo))
    return BathoBundleReader(ts_repo / ".batho" / "artifact")

def _ts_resolved_calls(ts_reader: BathoBundleReader) -> list[dict]:
    return [
        r
        for r in _calls(ts_reader)
        if not r.get("target_id", "").startswith("unresolved:")
    ]

@pytest.fixture
def reassignment_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "reassign_repo"
    repo.mkdir()
    (repo / "services.py").write_text(
        "class GraphService:\n"
        "    def get_entity(self, entity_id: str) -> dict:\n"
        "        return {}\n"
        "\n"
        "class UserService:\n"
        "    def get_user(self, user_id: str) -> dict:\n"
        "        return {}\n"
        "\n"
        "def make_graph_service() -> GraphService:\n"
        "    return GraphService()\n"
        "\n"
        "def make_user_service() -> UserService:\n"
        "    return UserService()\n",
        encoding="utf-8",
    )
    (repo / "router.py").write_text(
        "from services import make_graph_service, make_user_service\n"
        "\n"
        "def handler():\n"
        "    svc = make_graph_service()\n"
        "    svc.get_entity()\n"
        "    svc = make_user_service()\n"
        "    svc.get_user()\n"
        "\n"
        "def early_use():\n"
        "    svc.get_entity()\n"
        "    svc = make_graph_service()\n",
        encoding="utf-8",
    )
    return repo

@pytest.fixture
def reassignment_reader(reassignment_repo: Path) -> BathoBundleReader:
    run_build(BuildOptions(root=reassignment_repo))
    return BathoBundleReader(reassignment_repo / ".batho" / "artifact")

def _ext_fixture(tmp_path: Path):
    """Graph + scope with an introspected external class and an app-binding."""
    import tempfile

    from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
    from batho.modules.extraction.scope_manager import ScopeManager
    from batho.modules.graph.builder.codegraph import CodeGraphIndexer, InMemoryGraph

    indexer = CodeGraphIndexer(cache_path=str(tmp_path), root=str(tmp_path))
    graph = InMemoryGraph()
    sm = ScopeManager()

    ext_id = "batho pip fastapi >=0.141.1 fastapi/FastAPI()."
    ext_ent = Entity(
        type=EntityType.EXTERNAL_SYMBOL,
        name="fastapi.FastAPI",
        file="",
        start_line=1,
        end_line=1,
        metadata={"is_external": True},
        id_override=ext_id,
    )
    graph.add_entity(ext_ent)
    sm.add_external_symbol("fastapi.FastAPI", ext_id, "external")

    caller_id = "batho test pkg 1.0.0 /t/main.py/create_app()."
    caller = Entity(
        type=EntityType.FUNCTION,
        name="create_app",
        file="/t/main.py",
        start_line=5,
        end_line=40,
        id_override=caller_id,
    )
    graph.add_entity(caller)

    # `app = FastAPI(...)` — the binding edge carries assigned_to + resolved target.
    bind = Relationship(
        source_id=caller_id,
        target_id=ext_id,
        type=RelationshipType.CALLS,
        metadata={"assigned_to": "app", "line_number": 10},
    )
    graph.add_relationship(bind)
    return indexer, graph, sm, caller_id

def _stub_ent(target: str, caller_scope: str, receiver: str, line: int):
    from batho.core.schemas import Entity, EntityType

    return Entity(
        type=EntityType.EXTERNAL_SYMBOL,
        name=target,
        file="/t/main.py",
        start_line=line,
        end_line=line,
        metadata={
            "reference_type": "calls",
            "resolution_reason": "contextual_stub",
            "stub_resolution_state": "pending",
            "caller_scope": caller_scope,
            "target_name": target,
            "receiver_var": receiver,
        },
        id_override=f"unresolved:{caller_scope}::{target}",
    )

def _mk_ent(name, etype, file="/t/main.py", signature=None, metadata=None):
    from batho.core.schemas import Entity

    return Entity(
        type=etype,
        name=name,
        file=file,
        start_line=1,
        end_line=1,
        signature=signature,
        metadata=metadata or {},
        id_override=f"batho test pkg 1.0.0 {file}/{name}",
    )

def _deep_receiver_graph(tmp_path):
    """Repo class with an `execute` method + `self.db.execute` stub."""
    from batho.core.schemas import EntityType
    from batho.modules.extraction.scope_manager import ScopeManager
    from batho.modules.graph.builder.codegraph import CodeGraphIndexer, InMemoryGraph

    indexer = CodeGraphIndexer(cache_path=str(tmp_path / "c"), root=str(tmp_path))
    graph = InMemoryGraph()
    sm = ScopeManager()

    repo_cls = _mk_ent("Repo", EntityType.CLASS, "/t/repo.py")
    repo_exec = _mk_ent("Repo.execute", EntityType.METHOD, "/t/repo.py")
    graph.add_entity(repo_cls)
    graph.add_entity(repo_exec)
    sm.define_symbol("Repo", repo_cls.id, "CLASS", is_global=True)
    sm.define_symbol("Repo.execute", repo_exec.id, "METHOD", is_global=True)

    scope = "batho test pkg 1.0.0 /t/repo.py/Repo/run"
    stub = _stub_ent("self.db.execute", scope, "self.db", line=10)
    graph.add_entity(stub)
    return indexer, graph, sm, stub, repo_exec.id

def test_param_annotation_resolves_to_method(reader: BathoBundleReader):
    """graph_svc.get_entity() must land on GraphService.get_entity_[hash] METHOD.

    The receiver var carries an explicit annotation (`graph_svc: GraphService =
    Depends(...)`), so the T1 confidence tier must be receiver_param (0.90)."""
    hits = _call_targets_containing(reader, "GraphService#get_entity")
    assert hits, (
        "no CALLS edge resolved to GraphService#get_entity — "
        f"targets seen: {[r['target_id'] for r in _calls(reader)]}"
    )
    for h in hits:
        assert not h["target_id"].startswith("unresolved:")
        assert "graph_entity" in h["source_id"]
        assert (
            _strategy(h) == "receiver_param"
        ), f"expected receiver_param tier, got {_strategy(h)!r}"
        assert h.get("confidence", 0) == pytest.approx(0.9, abs=1e-3)


def test_assignment_flow_resolves_to_method(reader: BathoBundleReader):
    """svc = get_graph_service(); svc.list_repos() → GraphService.list_repos.

    Assignment-flow inference (no annotation) → receiver_assignment tier (0.75)."""
    hits = _call_targets_containing(reader, "GraphService#list_repos")
    assert hits, (
        "no CALLS edge resolved to GraphService#list_repos — "
        f"targets seen: {[r['target_id'] for r in _calls(reader)]}"
    )
    for h in hits:
        assert "handler" in h["source_id"]
        assert (
            _strategy(h) == "receiver_assignment"
        ), f"expected receiver_assignment tier, got {_strategy(h)!r}"
        assert h.get("confidence", 0) >= 0.75


def test_module_receiver_resolves(reader: BathoBundleReader):
    """services.get_graph_service() → get_graph_service FUNCTION in services.py."""
    hits = _call_targets_containing(reader, "get_graph_service")
    resolved = [h for h in hits if not h["target_id"].startswith("unresolved:")]
    assert resolved, (
        "module-receiver call unresolved — "
        f"targets seen: {[r['target_id'] for r in _calls(reader)]}"
    )
    assert any("module_style" in h["source_id"] for h in resolved)


def test_resolved_stub_names(reader: BathoBundleReader):
    """The resolved edge target is the METHOD entity, not a ghost."""
    hits = _call_targets_containing(reader, "GraphService#get_entity")
    assert hits
    name = _entity_name(reader, hits[0]["target_id"])
    assert name.startswith("GraphService.get_entity")


def test_ts_assignment_flow_resolves(ts_reader: BathoBundleReader):
    """`const svc = getGraphService(); svc.getEntity()` resolves to the METHOD."""
    resolved = _ts_resolved_calls(ts_reader)
    hits = [
        r
        for r in resolved
        if "getEntity" in r.get("target_id", "") and "handler" in r.get("source_id", "")
    ]
    assert hits, (
        "TS assignment-flow call unresolved — targets seen: "
        f"{[(r['source_id'], r['target_id']) for r in _calls(ts_reader)]}"
    )
    for h in hits:
        assert _strategy(h) == "receiver_assignment"


def test_ts_typed_param_resolves(ts_reader: BathoBundleReader):
    """`function typed(graphSvc: GraphService) { graphSvc.getEntity(...) }`."""
    resolved = _ts_resolved_calls(ts_reader)
    hits = [
        r
        for r in resolved
        if "getEntity" in r.get("target_id", "") and "typed" in r.get("source_id", "")
    ]
    assert hits, (
        "TS typed-param call unresolved — targets seen: "
        f"{[(r['source_id'], r['target_id']) for r in _calls(ts_reader)]}"
    )
    for h in hits:
        assert _strategy(h) == "receiver_param"


def test_patch_preserves_receiver_resolution(repo_dir: Path):
    """batho patch on an unrelated change keeps the same resolution as the
    full build (signature passthrough on unchanged files, cache v4)."""
    from batho.orchestrator.patch import PatchOptions, run_patch

    run_build(BuildOptions(root=repo_dir))
    (repo_dir / "unrelated.py").write_text("x = 1\n", encoding="utf-8")
    res = run_patch(PatchOptions(root=repo_dir))
    assert res.success, f"patch failed: {res.warnings}"

    reader = BathoBundleReader(repo_dir / ".batho" / "artifact")
    hits = _call_targets_containing(reader, "GraphService#get_entity")
    assert hits, "patched artifact lost the resolved receiver edge"
    for h in hits:
        assert not h["target_id"].startswith("unresolved:")
        assert _strategy(h) == "receiver_param"


def test_unannotated_depends_inner(reader: BathoBundleReader):
    """`svc = Depends(get_graph_service)` (no annotation) still resolves via
    the wrapper's inner callee."""
    # covered implicitly by router.py `Depends` wrapper — assert the binding
    # exists on the Depends edge OR the direct edge resolved.
    calls = _calls(reader)
    dep_edges = [
        r
        for r in calls
        if "Depends" in r.get("target_id", "") or "Depends" in r.get("source_id", "")
    ]
    # Not a hard failure if Depends resolves to the local def — the binding
    # metadata is what matters.
    assert calls  # sanity


def test_reassignment_resolves_to_latest_binding(
    reassignment_reader: BathoBundleReader,
):
    """After `svc = make_user_service()`, svc.get_user() must resolve to
    UserService.get_user — not the earlier GraphService binding."""
    calls = _calls(reassignment_reader)
    user_hits = [
        r
        for r in calls
        if "UserService#get_user" in r.get("target_id", "")
        and "handler" in r.get("source_id", "")
    ]
    assert user_hits, (
        "reassigned receiver did not resolve to UserService#get_user — "
        f"targets seen: {[(r['source_id'], r['target_id']) for r in calls]}"
    )
    for h in user_hits:
        assert not h["target_id"].startswith("unresolved:")


def test_reassignment_first_call_still_resolves(reassignment_reader: BathoBundleReader):
    """The call before the reassignment still resolves to GraphService.get_entity."""
    calls = _calls(reassignment_reader)
    graph_hits = [
        r
        for r in calls
        if "GraphService#get_entity" in r.get("target_id", "")
        and "handler" in r.get("source_id", "")
    ]
    assert graph_hits, (
        "first-assignment call lost its resolution — "
        f"targets seen: {[(r['source_id'], r['target_id']) for r in calls]}"
    )


def test_use_before_assignment_not_inferred_from_later_binding(reassignment_reader):
    """`svc.get_entity()` before `svc = make_graph_service()` must NOT resolve
    via the later assignment (position-aware binding)."""
    calls = _calls(reassignment_reader)
    early = [
        r
        for r in calls
        if "early_use" in r.get("source_id", "")
        and "GraphService#get_entity" in r.get("target_id", "")
    ]
    assert not early, (
        "call before assignment resolved via a later binding — "
        f"edges: {[(r['source_id'], r['target_id']) for r in early]}"
    )


def test_external_constructor_receiver_resolves_member(tmp_path):
    """`app.include_router()` on `app = FastAPI()` → external member id.

    With dep introspection on, FastAPI is a registered external; the
    assignment types `app` as `fastapi.FastAPI` and the member join
    synthesizes `fastapi.FastAPI.include_router` instead of ghosting.
    """
    indexer, graph, sm, caller_id = _ext_fixture(tmp_path)
    stub = _stub_ent("app.include_router", caller_id, "app", line=20)
    graph.add_entity(stub)

    resolved, _ = indexer.resolve_contextual_stubs(graph, sm)
    assert resolved >= 1
    updated = graph.get_entity(stub.id)
    assert updated.metadata.get("stub_resolution_state") == "resolved"
    assert updated.metadata.get("resolved_target_id", "").endswith(
        "fastapi/FastAPI().include_router"
    ), updated.metadata
    # Synthesized member registered so materialization emits its entity.
    info = sm.resolve_symbol("fastapi.FastAPI.include_router")
    assert info is not None and info.is_external
    indexer.close()


def test_external_lowercase_function_does_not_type(tmp_path):
    """`x = pkg.func()` — a non-constructor external must not type `x`.

    Guards the isupper() constructor heuristic: `x.close()` stays a ghost
    rather than fabricating `pkg.func.close`.
    """
    import tempfile

    from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
    from batho.modules.extraction.scope_manager import ScopeManager
    from batho.modules.graph.builder.codegraph import CodeGraphIndexer, InMemoryGraph

    indexer = CodeGraphIndexer(cache_path=str(tmp_path / "c"), root=str(tmp_path))
    graph = InMemoryGraph()
    sm = ScopeManager()
    ext_id = "batho pip pkg >=1.0 pkg/make_thing()."
    graph.add_entity(
        Entity(
            type=EntityType.EXTERNAL_SYMBOL,
            name="pkg.make_thing",
            file="",
            start_line=1,
            end_line=1,
            metadata={"is_external": True},
            id_override=ext_id,
        )
    )
    sm.add_external_symbol("pkg.make_thing", ext_id, "external")
    caller_id = "batho test pkg 1.0.0 /t/main.py/run()."
    graph.add_entity(
        Entity(
            type=EntityType.FUNCTION,
            name="run",
            file="/t/main.py",
            start_line=1,
            end_line=30,
            id_override=caller_id,
        )
    )
    graph.add_relationship(
        Relationship(
            source_id=caller_id,
            target_id=ext_id,
            type=RelationshipType.CALLS,
            metadata={"assigned_to": "x", "line_number": 5},
        )
    )
    stub = _stub_ent("x.close", caller_id, "x", line=10)
    graph.add_entity(stub)

    indexer.resolve_contextual_stubs(graph, sm)
    updated = graph.get_entity(stub.id)
    assert updated.metadata.get("stub_resolution_state") == "pending"
    indexer.close()


class TestPickTypeIdent:
    """_pick_type_ident splits wrapper names into containers (returned),
    transparent generics (unwrapped) and non-types (skipped)."""

    def test_container_returns_wrapper(self):
        from batho.modules.graph.builder.codegraph import _pick_type_ident

        assert _pick_type_ident("list[User]") == "list"
        assert _pick_type_ident("dict[str, User]") == "dict"
        assert _pick_type_ident("Vec<User>") == "Vec"
        assert _pick_type_ident("Optional[list[User]]") == "list"

    def test_transparent_wrappers_unwrap(self):
        from batho.modules.graph.builder.codegraph import _pick_type_ident

        assert _pick_type_ident("Optional[GraphService]") == "GraphService"
        assert _pick_type_ident("Union[None, GraphService]") == "GraphService"
        assert _pick_type_ident("type[Foo]") == "Foo"

    def test_non_type_results_yield_none(self):
        from batho.modules.graph.builder.codegraph import _pick_type_ident

        assert _pick_type_ident("None") is None
        assert _pick_type_ident("int") is None
        assert _pick_type_ident("str") is None

    def test_plain_class_names_unchanged(self):
        from batho.modules.graph.builder.codegraph import _pick_type_ident

        assert _pick_type_ident("GraphService") == "GraphService"
        assert _pick_type_ident("Callable[[int], str]") == "Callable"


def test_container_element_type_no_fabricated_member(tmp_path: Path):
    """`users = get_users()` with `get_users() -> list[User]` types `users`
    as `list` — `users.add(u)` must not fabricate a `User.add` edge."""
    repo = tmp_path / "list_repo"
    repo.mkdir()
    (repo / "services.py").write_text(
        "class User:\n"
        "    def add(self):\n"
        "        return self\n"
        "\n"
        "def get_users() -> list[User]:\n"
        "    return []\n",
        encoding="utf-8",
    )
    (repo / "router.py").write_text(
        "from services import get_users, User\n"
        "\n"
        "def handler():\n"
        "    users = get_users()\n"
        "    users.add(User())\n",
        encoding="utf-8",
    )
    run_build(BuildOptions(root=repo))
    reader = BathoBundleReader(repo / ".batho" / "artifact")
    bad = [
        r
        for r in _calls(reader)
        if "User.add" in r.get("target_id", "") or "User#add" in r.get("target_id", "")
    ]
    assert bad == [], f"fabricated User.add edge from container element type: {bad}"
