"""Tests for the merged batho_query tool (task-60 / MT-2)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from fastmcp import FastMCP
from jsonschema import Draft202012Validator

from batho.core.schemas import ENTITY_CATEGORIES, EntityCategory
from batho.mcp.merged import MergedToolContext
from batho.mcp.merged import query as query_module
from batho.mcp.profiles import PROFILE_TOOLS
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.modules.storage.arrow_bundle.schemas import ALL_SCHEMAS
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc
from batho.orchestrator.build import BuildOptions, run_build

ALPHA_CORE = "ent|alpha/core.py::AlphaCore"
RUN = "ent|alpha/core.py::run"
HELPER_ALPHA = "ent|alpha/core.py::helper"
DUP_ALPHA = "ent|alpha/core.py::duplicate_name"
DUP_BETA = "ent|beta/util.py::duplicate_name"
HELPER_BETA = "ent|beta/util.py::helper"
BETA_CLASS = "ent|beta/util.py::Beta"
GAMMA_FN = "ent|gamma/extra.py::gamma_fn"
NO_LINE = "ent|gamma/extra.py::no_line"
STUB = "unresolved:alpha/core.py::missing_ref"

DEFAULT_IDS = [
    ALPHA_CORE,
    RUN,
    HELPER_ALPHA,
    DUP_ALPHA,
    DUP_BETA,
    HELPER_BETA,
    GAMMA_FN,
    NO_LINE,
]

SOURCE_ALPHA = (
    "class AlphaCore:\n"
    "    def run(self) -> int:\n"
    "        return 1\n"
    "\n"
    "def helper():\n"
    "    return 2\n"
)
SOURCE_BETA = "def helper():\n    return 3\n"
SOURCE_GAMMA = "def gamma_fn():\n    return 4\n"


def _install_table(root: Path, logical_name: str, rows: list[dict[str, Any]]) -> None:
    artifact_dir = root / ".batho" / "artifact"
    meta_path = artifact_dir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    active = meta.setdefault("active_files", {})
    filename = active.get(logical_name)
    if not filename:
        filename = f"{logical_name}.v{int(meta.get('generation') or 1) + 1}.ipc"
        active[logical_name] = filename
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    write_simple_ipc(rows, ALL_SCHEMAS[logical_name], artifact_dir / filename)


def _install_synthetic_tables(root: Path) -> None:
    file_rows = [
        {
            "file_id": 1,
            "file_path": "alpha/core.py",
            "content_hash": "hash-alpha",
            "mtime_ns": 1,
            "inode": 10,
            "size": len(SOURCE_ALPHA),
            "is_indexed": True,
            "last_run_uuid": "run-1",
            "updated_at": "2026-01-01T00:00:00Z",
            "encoding": "utf-8",
        },
        {
            "file_id": 2,
            "file_path": "beta/util.py",
            "content_hash": "hash-beta",
            "mtime_ns": 2,
            "inode": 20,
            "size": len(SOURCE_BETA),
            "is_indexed": True,
            "last_run_uuid": "run-1",
            "updated_at": "2026-01-01T00:00:00Z",
            "encoding": "utf-8",
        },
        {
            "file_id": 3,
            "file_path": "gamma/extra.py",
            "content_hash": "hash-gamma",
            "mtime_ns": 3,
            "inode": 30,
            "size": len(SOURCE_GAMMA),
            "is_indexed": True,
            "last_run_uuid": "run-1",
            "updated_at": "2026-01-01T00:00:00Z",
            "encoding": "utf-8",
        },
    ]
    _install_table(root, "file_tracking", file_rows)

    def meta_payload(meta: dict[str, Any] | None) -> str | None:
        return None if meta is None else json.dumps(meta)

    agent_rows = [
        {
            "file_id": 1,
            "entity_id": ALPHA_CORE,
            "name": "AlphaCore",
            "entity_type": "CLASS",
            "start_line": 1,
            "end_line": 10,
            "signature": "class AlphaCore:",
            "content_hash": "e1",
            "is_exported": True,
            "fqn": "alpha.core.AlphaCore",
            "metadata_json": meta_payload(
                {
                    "bsg.category": "code",
                    "bsg.domain": "core",
                    "bsg.language": "python",
                    "bsg.usn": ["tag-a", "tag-b"],
                    "long_text": "x" * 2100,
                }
            ),
        },
        {
            "file_id": 1,
            "entity_id": RUN,
            "name": "run",
            "entity_type": "METHOD",
            "start_line": 3,
            "end_line": 5,
            "signature": "def run(self) -> int:",
            "content_hash": "e2",
            "is_exported": True,
            "fqn": "alpha.core.AlphaCore.run",
            "metadata_json": meta_payload(
                {
                    "bsg.category": "code",
                    "bsg.domain": "core",
                    "bsg.usn": ["tag-a"],
                }
            ),
        },
        {
            "file_id": 1,
            "entity_id": HELPER_ALPHA,
            "name": "helper",
            "entity_type": "FUNCTION",
            "start_line": 8,
            "end_line": 9,
            "signature": "def helper():",
            "content_hash": "e3",
            "is_exported": False,
            "fqn": "alpha.core.helper",
            "metadata_json": meta_payload(
                {
                    "bsg.category": "code",
                    "bsg.domain": "core",
                    "bsg.tags": ["core", "shared"],
                }
            ),
        },
        {
            "file_id": 1,
            "entity_id": DUP_ALPHA,
            "name": "duplicate_name",
            "entity_type": "FUNCTION",
            "start_line": 12,
            "end_line": 14,
            "signature": "def duplicate_name():",
            "content_hash": "e4",
            "is_exported": False,
            "fqn": "alpha.core.duplicate_name",
            "metadata_json": meta_payload(
                {"bsg.category": "test", "bsg.domain": "alpha"}
            ),
        },
        {
            "file_id": 1,
            "entity_id": STUB,
            "name": "missing_ref",
            "entity_type": "EXTERNAL_SYMBOL",
            "start_line": 4,
            "end_line": 4,
            "signature": None,
            "content_hash": "e5",
            "is_exported": False,
            "fqn": "alpha.core.missing_ref",
            "metadata_json": meta_payload({"stub_resolution_state": "pending"}),
        },
        {
            "file_id": 2,
            "entity_id": DUP_BETA,
            "name": "duplicate_name",
            "entity_type": "FUNCTION",
            "start_line": 2,
            "end_line": 2,
            "signature": "def duplicate_name():",
            "content_hash": "e6",
            "is_exported": False,
            "fqn": "beta.util.duplicate_name",
            "metadata_json": meta_payload(
                {"bsg.category": "test", "bsg.domain": "beta"}
            ),
        },
        {
            "file_id": 2,
            "entity_id": HELPER_BETA,
            "name": "helper",
            "entity_type": "FUNCTION",
            "start_line": 6,
            "end_line": 6,
            "signature": "def helper():",
            "content_hash": "e7",
            "is_exported": False,
            "fqn": "beta.util.helper",
            "metadata_json": meta_payload(
                {"bsg.category": "code", "bsg.domain": "util"}
            ),
        },
        {
            "file_id": 2,
            "entity_id": BETA_CLASS,
            "name": "Beta",
            "entity_type": "CLASS",
            "start_line": 1,
            "end_line": 1,
            "signature": "class Beta:",
            "content_hash": "e8",
            "is_exported": True,
            "fqn": "beta.util.Beta",
            "metadata_json": meta_payload(
                {
                    "bsg.category": "code",
                    "bsg.domain": "util",
                    "bsg.quarantined": True,
                }
            ),
        },
        {
            "file_id": 3,
            "entity_id": GAMMA_FN,
            "name": "gamma_fn",
            "entity_type": "FUNCTION",
            "start_line": 1,
            "end_line": 1,
            "signature": "def gamma_fn():",
            "content_hash": "e9",
            "is_exported": False,
            "fqn": "gamma.extra.gamma_fn",
            "metadata_json": None,
        },
        {
            "file_id": 3,
            "entity_id": NO_LINE,
            "name": "no_line",
            "entity_type": "FUNCTION",
            "start_line": None,
            "end_line": None,
            "signature": "def no_line():",
            "content_hash": "e10",
            "is_exported": False,
            "fqn": "gamma.extra.no_line",
            "metadata_json": meta_payload(
                {"bsg.category": "code", "bsg.domain": "gamma"}
            ),
        },
    ]
    _install_table(root, "agent_views", agent_rows)

    rel_rows = [
        {
            "file_id": 1,
            "source_id": ALPHA_CORE,
            "target_id": RUN,
            "relation_type": "CONTAINS",
            "metadata_json": None,
            "roles": 0,
            "confidence": 1.0,
        },
        {
            "file_id": 1,
            "source_id": ALPHA_CORE,
            "target_id": HELPER_ALPHA,
            "relation_type": "CONTAINS",
            "metadata_json": None,
            "roles": 0,
            "confidence": 1.0,
        },
        {
            "file_id": 1,
            "source_id": RUN,
            "target_id": HELPER_ALPHA,
            "relation_type": "CALLS",
            "metadata_json": None,
            "roles": 8,
            "confidence": 0.9,
        },
        {
            "file_id": 1,
            "source_id": HELPER_ALPHA,
            "target_id": DUP_ALPHA,
            "relation_type": "CALLS",
            "metadata_json": None,
            "roles": 8,
            "confidence": 0.5,
        },
        {
            "file_id": 2,
            "source_id": DUP_BETA,
            "target_id": HELPER_BETA,
            "relation_type": "CALLS",
            "metadata_json": None,
            "roles": 8,
            "confidence": 1.0,
        },
        {
            "file_id": 2,
            "source_id": HELPER_BETA,
            "target_id": ALPHA_CORE,
            "relation_type": "IMPORTS",
            "metadata_json": None,
            "roles": 2,
            "confidence": 0.9,
        },
        {
            "file_id": 2,
            "source_id": BETA_CLASS,
            "target_id": ALPHA_CORE,
            "relation_type": "USES",
            "metadata_json": None,
            "roles": 4,
            "confidence": 0.8,
        },
        {
            "file_id": 3,
            "source_id": GAMMA_FN,
            "target_id": ALPHA_CORE,
            "relation_type": "CALLS",
            "metadata_json": None,
            "roles": 8,
            "confidence": 1.0,
        },
        {
            "file_id": 3,
            "source_id": NO_LINE,
            "target_id": GAMMA_FN,
            "relation_type": "CALLS",
            "metadata_json": None,
            "roles": 8,
            "confidence": 0.5,
        },
    ]
    _install_table(root, "rels_views", rel_rows)


@pytest.fixture(scope="module")
def query_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("batho_query") / "repo"
    (root / "alpha").mkdir(parents=True)
    (root / "beta").mkdir(parents=True)
    (root / "gamma").mkdir(parents=True)
    (root / "alpha" / "core.py").write_text(SOURCE_ALPHA, encoding="utf-8")
    (root / "beta" / "util.py").write_text(SOURCE_BETA, encoding="utf-8")
    (root / "gamma" / "extra.py").write_text(SOURCE_GAMMA, encoding="utf-8")
    result = run_build(BuildOptions(root=root, force_full=True, max_workers=1))
    assert result.success, f"Build failed: {result.warnings}"
    _install_synthetic_tables(root)
    return root


def _make_app(
    tmp_path: Path,
    repo: Path,
    *,
    repo_name: str = "sample",
    profile: str = "harness",
    tag: str = "",
    **kwargs: Any,
) -> Any:
    cfg = tmp_path / f"repos-{repo_name}-{profile}{tag}.json"
    RepoRegistry(config_path=cfg).add(repo_name, str(repo))
    return create_app(
        registry_path=cfg,
        profile=profile,
        disabled_tools=set(),
        sessions_config={"enabled": False, "store_path": str(tmp_path / "sessions.db")},
        **kwargs,
    )


def _snapshot(root: Path) -> dict[str, tuple[int, str]]:
    result: dict[str, tuple[int, str]] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        data = path.read_bytes()
        result[str(path.relative_to(root))] = (
            len(data),
            hashlib.sha256(data).hexdigest(),
        )
    return result


def _node_ids(result: Any) -> list[str]:
    return [node["id"] for node in result.structured_content["graph"]["nodes"]]


def _edges(result: Any) -> list[dict[str, Any]]:
    return result.structured_content["graph"]["edges"]


def _edge_key(edge: dict[str, Any]) -> tuple[Any, ...]:
    return (
        edge.get("source", ""),
        edge.get("target", ""),
        edge.get("relation_type", ""),
        edge.get("roles"),
        edge.get("confidence"),
        json.dumps(edge.get("metadata") or {}, sort_keys=True),
    )


@pytest.mark.asyncio
async def test_tool_names_contract_and_register_gate():
    assert query_module.TOOL_NAMES == ("batho_query",)

    blocked = FastMCP("blocked")
    query_module.register(
        blocked,
        MergedToolContext(allowed_names=frozenset()),
    )
    assert [tool.name for tool in await blocked.list_tools()] == []

    allowed = FastMCP("allowed")
    query_module.register(
        allowed,
        MergedToolContext(allowed_names=frozenset({"batho_query"})),
    )
    assert [tool.name for tool in await allowed.list_tools()] == ["batho_query"]


@pytest.mark.asyncio
async def test_graph_query_parity_without_query(query_repo: Path, tmp_path: Path):
    app = _make_app(tmp_path, query_repo, profile="all")
    filter_sets = [
        {
            "repo": "sample",
            "entity_categories": ["code"],
            "relation_types": ["CALLS", "IMPORTS"],
            "limit": 100,
        },
        {
            "repo": "sample",
            "file_path": "alpha/core.py",
            "metadata_filters": [
                {"key": "bsg.category", "op": "eq", "value": "code"}
            ],
            "relation_direction": "outgoing",
            "limit": 100,
        },
    ]
    for filters in filter_sets:
        merged = await app.call_tool("batho_query", filters)
        legacy = await app.call_tool("graph_query", filters)
        assert not merged.is_error
        assert not legacy.is_error

        merged_nodes = merged.structured_content["graph"]["nodes"]
        legacy_nodes = legacy.structured_content["graph"]["nodes"]
        compare_fields = (
            "id",
            "type",
            "name",
            "start_line",
            "end_line",
            "signature",
            "is_exported",
            "fqn",
        )
        merged_projection = {
            node["id"]: tuple(node.get(field) for field in compare_fields)
            for node in merged_nodes
        }
        legacy_projection = {
            node["id"]: tuple(node.get(field) for field in compare_fields)
            for node in legacy_nodes
        }
        assert merged_projection == legacy_projection
        assert merged.structured_content["meta"]["total_nodes"] == (
            legacy.structured_content["meta"]["total_nodes"]
        )

        merged_edges = sorted(_edge_key(e) for e in _edges(merged))
        legacy_edges = sorted(_edge_key(e) for e in _edges(legacy))
        assert merged_edges == legacy_edges

        for node in merged_nodes:
            assert node["file"] in {"alpha/core.py", "beta/util.py", "gamma/extra.py"}


@pytest.mark.asyncio
async def test_search_entities_query_ordering_parity(query_repo: Path, tmp_path: Path):
    app = _make_app(tmp_path, query_repo, profile="all")
    search = await app.call_tool(
        "search_entities", {"repo": "sample", "query": "helper", "limit": 10}
    )
    merged = await app.call_tool(
        "batho_query", {"repo": "sample", "query": "helper", "limit": 10}
    )
    assert not search.is_error
    assert not merged.is_error
    search_ids = [row["id"] for row in search.structured_content["results"]]
    assert search_ids == [HELPER_BETA, HELPER_ALPHA]
    assert _node_ids(merged) == search_ids
    assert merged.structured_content["meta"]["total_nodes"] == 2
    assert merged.structured_content["meta"]["applied_filters"]["query"] == "helper"


@pytest.mark.asyncio
async def test_default_ordering_suppression_and_include_relations(
    query_repo: Path, tmp_path: Path
):
    app = _make_app(tmp_path, query_repo)
    res = await app.call_tool("batho_query", {"repo": "sample", "limit": 50})
    assert not res.is_error
    assert _node_ids(res) == DEFAULT_IDS
    meta = res.structured_content["meta"]
    assert meta["total_nodes"] == 8
    assert meta["returned_nodes"] == 8
    assert meta["unresolved_suppressed"] == 1
    assert meta["quarantined_suppressed"] == 1
    assert meta["pagination"] == {
        "limit": 50,
        "offset": 0,
        "total": 8,
        "next_offset": None,
        "truncated": False,
    }
    assert meta["repo"] == "sample"
    assert meta["resolved_via"] == "explicit"
    assert isinstance(meta["artifact_generation"], int)
    assert "applied_filters" not in meta
    for node in res.structured_content["graph"]["nodes"]:
        assert node["file"]
        assert node["metadata"] == {}
        assert "metadata_truncated" not in node
    assert len(_edges(res)) > 0
    assert any(edge["relation_type"] == "CALLS" for edge in _edges(res))

    with_unresolved = await app.call_tool(
        "batho_query", {"repo": "sample", "include_unresolved": True, "limit": 50}
    )
    assert not with_unresolved.is_error
    assert _node_ids(with_unresolved) == [
        ALPHA_CORE,
        RUN,
        STUB,
        HELPER_ALPHA,
        DUP_ALPHA,
        DUP_BETA,
        HELPER_BETA,
        GAMMA_FN,
        NO_LINE,
    ]
    assert "unresolved_suppressed" not in with_unresolved.structured_content["meta"]
    assert (
        with_unresolved.structured_content["meta"]["applied_filters"][
            "include_unresolved"
        ]
        is True
    )

    with_quarantined = await app.call_tool(
        "batho_query", {"repo": "sample", "include_quarantined": True, "limit": 50}
    )
    assert not with_quarantined.is_error
    assert _node_ids(with_quarantined) == [
        ALPHA_CORE,
        RUN,
        HELPER_ALPHA,
        DUP_ALPHA,
        BETA_CLASS,
        DUP_BETA,
        HELPER_BETA,
        GAMMA_FN,
        NO_LINE,
    ]
    assert "quarantined_suppressed" not in with_quarantined.structured_content["meta"]

    no_relations = await app.call_tool(
        "batho_query", {"repo": "sample", "include_relations": False, "limit": 50}
    )
    assert not no_relations.is_error
    assert _edges(no_relations) == []
    assert no_relations.structured_content["meta"]["returned_edges"] == 0
    assert no_relations.structured_content["meta"]["total_edges"] == 0
    assert "→" not in no_relations.content[0].text

    with_roles = await app.call_tool(
        "batho_query", {"repo": "sample", "symbol_roles": ["Import"], "limit": 50}
    )
    assert not with_roles.is_error
    assert _node_ids(with_roles) == [ALPHA_CORE, HELPER_BETA]
    role_edges = _edges(with_roles)
    assert [(e["source"], e["target"], e["relation_type"]) for e in role_edges] == [
        (HELPER_BETA, ALPHA_CORE, "IMPORTS")
    ]


@pytest.mark.asyncio
async def test_relation_type_direction_and_confidence_filters(
    query_repo: Path, tmp_path: Path
):
    app = _make_app(tmp_path, query_repo)
    calls = await app.call_tool(
        "batho_query",
        {
            "repo": "sample",
            "relation_types": ["calls"],
            "confidence_threshold": 0.6,
            "limit": 100,
        },
    )
    assert not calls.is_error
    assert calls.structured_content["meta"]["applied_filters"]["relation_types"] == [
        "CALLS"
    ]
    assert calls.structured_content["meta"]["applied_filters"][
        "confidence_threshold"
    ] == 0.6
    call_edges = _edges(calls)
    assert all(edge["relation_type"] == "CALLS" for edge in call_edges)
    assert all(edge["confidence"] >= 0.6 for edge in call_edges)
    assert {(e["source"], e["target"]) for e in call_edges} == {
        (RUN, HELPER_ALPHA),
        (DUP_BETA, HELPER_BETA),
        (GAMMA_FN, ALPHA_CORE),
    }

    high_confidence = await app.call_tool(
        "batho_query",
        {
            "repo": "sample",
            "relation_types": ["CALLS"],
            "confidence_threshold": 0.95,
            "limit": 100,
        },
    )
    assert not high_confidence.is_error
    assert {(e["source"], e["target"]) for e in _edges(high_confidence)} == {
        (DUP_BETA, HELPER_BETA),
        (GAMMA_FN, ALPHA_CORE),
    }

    outgoing = await app.call_tool(
        "batho_query",
        {
            "repo": "sample",
            "file_path": "alpha/core.py",
            "relation_direction": "outgoing",
            "limit": 100,
        },
    )
    assert not outgoing.is_error
    outgoing_ids = set(_node_ids(outgoing))
    assert outgoing_ids == {ALPHA_CORE, RUN, HELPER_ALPHA, DUP_ALPHA}
    outgoing_edges = _edges(outgoing)
    assert all(edge["source"] in outgoing_ids for edge in outgoing_edges)
    assert {(e["source"], e["target"], e["relation_type"]) for e in outgoing_edges} == {
        (ALPHA_CORE, RUN, "CONTAINS"),
        (ALPHA_CORE, HELPER_ALPHA, "CONTAINS"),
        (RUN, HELPER_ALPHA, "CALLS"),
        (HELPER_ALPHA, DUP_ALPHA, "CALLS"),
    }
    assert outgoing.structured_content["meta"]["applied_filters"][
        "relation_direction"
    ] == "outgoing"

    incoming = await app.call_tool(
        "batho_query",
        {
            "repo": "sample",
            "file_path": "alpha/core.py",
            "relation_direction": "incoming",
            "limit": 100,
        },
    )
    assert not incoming.is_error
    incoming_ids = set(_node_ids(incoming))
    incoming_edges = _edges(incoming)
    assert all(edge["target"] in incoming_ids for edge in incoming_edges)
    incoming_keys = {
        (e["source"], e["target"], e["relation_type"]) for e in incoming_edges
    }
    assert {(HELPER_BETA, ALPHA_CORE, "IMPORTS"), (GAMMA_FN, ALPHA_CORE, "CALLS")} <= (
        incoming_keys
    )


@pytest.mark.asyncio
async def test_metadata_filter_matrix(query_repo: Path, tmp_path: Path):
    app = _make_app(tmp_path, query_repo)
    cases: list[tuple[dict[str, Any], set[str]]] = [
        (
            {"key": "bsg.domain", "op": "eq", "value": "core"},
            {ALPHA_CORE, RUN, HELPER_ALPHA},
        ),
        (
            {"key": "bsg.domain", "op": "neq", "value": "core"},
            {DUP_ALPHA, DUP_BETA, HELPER_BETA, NO_LINE},
        ),
        (
            {"key": "bsg.usn", "op": "exists"},
            {ALPHA_CORE, RUN},
        ),
        (
            {"key": "bsg.usn", "op": "missing"},
            {HELPER_ALPHA, DUP_ALPHA, DUP_BETA, HELPER_BETA, GAMMA_FN, NO_LINE},
        ),
        (
            {"key": "bsg.domain", "op": "in", "value": ["alpha", "beta"]},
            {DUP_ALPHA, DUP_BETA},
        ),
        (
            {"key": "bsg.domain", "op": "not_in", "value": ["core"]},
            {DUP_ALPHA, DUP_BETA, HELPER_BETA, NO_LINE},
        ),
        (
            {"key": "bsg.usn", "op": "contains", "value": "tag-b"},
            {ALPHA_CORE},
        ),
        (
            {"key": "bsg.domain", "op": "contains", "value": "ore"},
            {ALPHA_CORE, RUN, HELPER_ALPHA},
        ),
        (
            {"key": "bsg.usn", "op": "contains_any", "value": ["tag-a", "tag-z"]},
            {ALPHA_CORE, RUN},
        ),
        (
            {"key": "bsg.usn", "op": "contains_all", "value": ["tag-a", "tag-b"]},
            {ALPHA_CORE},
        ),
        (
            {"key": "bsg.usn", "op": "contains_all", "value": ["tag-a", "nope"]},
            set(),
        ),
    ]
    for predicate, expected in cases:
        res = await app.call_tool(
            "batho_query",
            {
                "repo": "sample",
                "metadata_filters": [predicate],
                "limit": 100,
            },
        )
        assert not res.is_error, predicate
        assert set(_node_ids(res)) == expected, predicate
        assert res.structured_content["meta"]["pagination"]["total"] == len(expected)
        assert res.structured_content["meta"]["applied_filters"][
            "metadata_filters"
        ] == [predicate]

    combined = await app.call_tool(
        "batho_query",
        {
            "repo": "sample",
            "metadata_filters": [
                {"key": "bsg.domain", "op": "eq", "value": "core"},
                {"key": "bsg.usn", "op": "contains", "value": "tag-b"},
            ],
            "limit": 100,
        },
    )
    assert not combined.is_error
    assert set(_node_ids(combined)) == {ALPHA_CORE}


@pytest.mark.asyncio
async def test_combined_filters_and_applied_filters(query_repo: Path, tmp_path: Path):
    app = _make_app(tmp_path, query_repo)
    metadata_filters = [
        {"key": "bsg.domain", "op": "in", "value": ["core", "util"]}
    ]
    res = await app.call_tool(
        "batho_query",
        {
            "repo": "sample",
            "entity_types": ["function"],
            "entity_categories": ["code"],
            "name_pattern": "^h",
            "metadata_filters": metadata_filters,
            "relation_types": ["calls"],
            "symbol_roles": ["ReadAccess"],
            "confidence_threshold": 0.6,
            "limit": 100,
        },
    )
    assert not res.is_error
    assert set(_node_ids(res)) == {HELPER_ALPHA, HELPER_BETA}
    assert [
        (edge["source"], edge["target"], edge["relation_type"])
        for edge in _edges(res)
    ] == [
        (RUN, HELPER_ALPHA, "CALLS"),
        (DUP_BETA, HELPER_BETA, "CALLS"),
    ]
    applied = res.structured_content["meta"]["applied_filters"]
    expanded_code_types = sorted(
        {et.name for et in ENTITY_CATEGORIES[EntityCategory.CODE]} | {"FUNCTION"}
    )
    assert applied["entity_types"] == expanded_code_types
    assert applied["entity_categories"] == ["code"]
    assert applied["name_pattern"] == "^h"
    assert applied["metadata_filters"] == metadata_filters
    assert applied["relation_types"] == ["CALLS"]
    assert applied["symbol_roles"] == ["ReadAccess"]
    assert applied["confidence_threshold"] == 0.6


@pytest.mark.asyncio
async def test_pagination_offset_disjoint_and_limits(query_repo: Path, tmp_path: Path):
    app = _make_app(tmp_path, query_repo)
    seen: list[str] = []
    for offset in (0, 3, 6):
        res = await app.call_tool(
            "batho_query", {"repo": "sample", "limit": 3, "offset": offset}
        )
        assert not res.is_error
        expected_page = DEFAULT_IDS[offset : offset + 3]
        assert _node_ids(res) == expected_page
        pagination = res.structured_content["meta"]["pagination"]
        assert pagination["limit"] == 3
        assert pagination["offset"] == offset
        assert pagination["total"] == 8
        has_more = offset + len(expected_page) < 8
        assert pagination["truncated"] is has_more
        assert pagination["next_offset"] == (
            offset + len(expected_page) if has_more else None
        )
        seen.extend(_node_ids(res))
    assert seen == DEFAULT_IDS
    assert len(set(seen)) == len(seen)

    last_page = await app.call_tool(
        "batho_query", {"repo": "sample", "limit": 3, "offset": 6}
    )
    assert last_page.structured_content["meta"]["pagination"] == {
        "limit": 3,
        "offset": 6,
        "total": 8,
        "next_offset": None,
        "truncated": False,
    }
    beyond = await app.call_tool(
        "batho_query", {"repo": "sample", "limit": 3, "offset": 9}
    )
    assert not beyond.is_error
    assert _node_ids(beyond) == []
    assert beyond.structured_content["meta"]["pagination"] == {
        "limit": 3,
        "offset": 9,
        "total": 8,
        "next_offset": None,
        "truncated": False,
    }

    query_page_one = await app.call_tool(
        "batho_query",
        {"repo": "sample", "query": "helper", "limit": 1, "offset": 0},
    )
    query_page_two = await app.call_tool(
        "batho_query",
        {"repo": "sample", "query": "helper", "limit": 1, "offset": 1},
    )
    assert _node_ids(query_page_one) == [HELPER_BETA]
    assert _node_ids(query_page_two) == [HELPER_ALPHA]
    assert query_page_one.structured_content["meta"]["pagination"] == {
        "limit": 1,
        "offset": 0,
        "total": 2,
        "next_offset": 1,
        "truncated": True,
    }
    assert query_page_two.structured_content["meta"]["pagination"]["next_offset"] is None

    max_page = await app.call_tool(
        "batho_query", {"repo": "sample", "limit": 500}
    )
    assert not max_page.is_error


@pytest.mark.asyncio
async def test_projection_and_metadata_keys(query_repo: Path, tmp_path: Path):
    app = _make_app(tmp_path, query_repo)
    tools = await app.list_tools()
    validator = Draft202012Validator(
        next(tool.output_schema for tool in tools if tool.name == "batho_query")
    )

    projected = await app.call_tool(
        "batho_query",
        {
            "repo": "sample",
            "fields": ["id", "name", "file", "start_line"],
            "limit": 100,
        },
    )
    assert not projected.is_error
    for node in projected.structured_content["graph"]["nodes"]:
        assert set(node) == {"id", "name", "file", "start_line"}
        assert node["file"]
    assert not list(validator.iter_errors(projected.structured_content))

    metadata_projected = await app.call_tool(
        "batho_query",
        {
            "repo": "sample",
            "include_metadata": True,
            "metadata_keys": ["bsg.domain", "bsg.category"],
            "fields": ["id", "metadata"],
            "limit": 100,
        },
    )
    assert not metadata_projected.is_error
    nodes = metadata_projected.structured_content["graph"]["nodes"]
    alpha_node = next(node for node in nodes if node["id"] == ALPHA_CORE)
    assert list(alpha_node["metadata"]) == ["bsg.category", "bsg.domain"]
    assert alpha_node["metadata"] == {
        "bsg.category": "code",
        "bsg.domain": "core",
    }
    for node in nodes:
        assert set(node) == {"id", "metadata"}
        assert list(node["metadata"]) == sorted(node["metadata"])
    gamma_node = next(node for node in nodes if node["id"] == GAMMA_FN)
    assert gamma_node["metadata"] == {}
    assert not list(validator.iter_errors(metadata_projected.structured_content))

    full_metadata = await app.call_tool(
        "batho_query",
        {
            "repo": "sample",
            "include_metadata": True,
            "limit": 100,
        },
    )
    full_nodes = {
        node["id"]: node for node in full_metadata.structured_content["graph"]["nodes"]
    }
    alpha_full = full_nodes[ALPHA_CORE]
    assert list(alpha_full["metadata"]) == sorted(alpha_full["metadata"])
    assert alpha_full["metadata"]["long_text"].endswith("…[truncated]")
    assert "long_text" in alpha_full["metadata_truncated"]
    assert "bsg.usn" in alpha_full["metadata"]
    assert full_nodes[GAMMA_FN]["metadata"] == {}

    metadata_field_projection = await app.call_tool(
        "batho_query",
        {
            "repo": "sample",
            "fields": ["id", "metadata.bsg.usn"],
            "limit": 100,
        },
    )
    assert not metadata_field_projection.is_error
    projected_nodes = metadata_field_projection.structured_content["graph"]["nodes"]
    alpha_meta = next(
        node for node in projected_nodes if node["id"] == ALPHA_CORE
    )["metadata"]
    assert alpha_meta == {"bsg.usn": ["tag-a", "tag-b"]}
    helper_meta = next(
        node for node in projected_nodes if node["id"] == HELPER_ALPHA
    )["metadata"]
    assert helper_meta == {}
    assert not list(validator.iter_errors(metadata_field_projection.structured_content))


@pytest.mark.asyncio
async def test_validation_errors_teaching_style(query_repo: Path, tmp_path: Path):
    app = _make_app(tmp_path, query_repo)
    tools = await app.list_tools()
    validator = Draft202012Validator(
        next(tool.output_schema for tool in tools if tool.name == "batho_query")
    )
    cases: list[tuple[dict[str, Any], tuple[str, ...]]] = [
        ({"entity_categories": ["bogus"]}, ("Invalid entity_category", "code")),
        (
            {"metadata_filters": [{"key": "bsg.domain", "op": "bogus", "value": 1}]},
            ("unknown op 'bogus'", "allowed ops"),
        ),
        ({"fields": ["bogus"]}, ("Unknown field 'bogus'", "allowed fields")),
        ({"relation_direction": "sideways"}, ("Invalid relation_direction", "outgoing")),
        ({"symbol_roles": ["BogusRole"]}, ("Invalid symbol_roles", "ReadAccess")),
        ({"confidence_threshold": 2.0}, ("confidence_threshold", "0.0 and 1.0")),
        ({"limit": 501}, ("limit", "500")),
        ({"limit": 0}, ("limit", "500")),
        ({"offset": -1}, ("offset", "non-negative")),
        ({"max_tokens": 0}, ("max_tokens", "positive")),
        ({"response_format": "bogus"}, ("response_format", "concise")),
        ({"query": "x" * 201}, ("query too long", "200")),
        ({"name_pattern": "x" * 201}, ("name_pattern too long", "200")),
        ({"file_path": "../etc/passwd"}, ("Invalid file_path", "repo-relative")),
        ({"file_path": "missing/file.py"}, ("File not indexed", "batho_query")),
        ({"repo": "missing"}, ("not registered", "list_repos")),
    ]
    for args, substrings in cases:
        res = await app.call_tool("batho_query", {"repo": "sample", **args})
        assert res.is_error, args
        sc = res.structured_content
        assert sc["error_type"] == "client_error", args
        content = res.content[0].text
        assert "Error:" in content and "Hint:" in content, content
        for substring in substrings:
            assert substring in content, (args, substring, content)
        assert not list(validator.iter_errors(sc)), args


@pytest.mark.asyncio
async def test_determinism_and_no_writes(query_repo: Path, tmp_path: Path):
    app = _make_app(tmp_path, query_repo)
    before = _snapshot(query_repo)
    args = {
        "repo": "sample",
        "query": "helper",
        "include_metadata": True,
        "metadata_keys": ["bsg.category", "bsg.domain"],
        "fields": ["id", "name", "file", "metadata"],
        "limit": 10,
        "response_format": "detailed",
    }
    first = await app.call_tool("batho_query", args)
    second = await app.call_tool("batho_query", args)
    assert not first.is_error
    assert not second.is_error
    assert first.structured_content == second.structured_content
    assert first.content[0].text == second.content[0].text
    assert json.dumps(first.structured_content, sort_keys=True) == json.dumps(
        second.structured_content, sort_keys=True
    )
    full_first = await app.call_tool(
        "batho_query", {"repo": "sample", "limit": 100, "include_metadata": True}
    )
    full_second = await app.call_tool(
        "batho_query", {"repo": "sample", "limit": 100, "include_metadata": True}
    )
    assert full_first.structured_content == full_second.structured_content
    assert full_first.content[0].text == full_second.content[0].text
    after = _snapshot(query_repo)
    assert after == before


@pytest.mark.asyncio
async def test_schema_descriptor_and_profile_registration(
    query_repo: Path, tmp_path: Path
):
    harness = _make_app(tmp_path, query_repo)
    tools = await harness.list_tools()
    tool_map = {tool.name: tool for tool in tools}
    assert "batho_query" in tool_map
    tool = tool_map["batho_query"]
    assert isinstance(tool.title, str) and tool.title.strip()
    assert tool.title != "batho_query"
    assert tool.annotations is not None
    assert tool.annotations.readOnlyHint is True
    assert tool.annotations.destructiveHint is False
    assert tool.annotations.openWorldHint is False
    assert tool.annotations.idempotentHint is True
    assert tool.meta["batho.toolset"] == "retrieval"
    assert tool.meta["batho.read_only"] is True
    assert tool.meta["batho.output_schema"] is True
    assert tool.output_schema["x-batho-schema-version"] == 1
    Draft202012Validator.check_schema(tool.output_schema)
    input_props = tool.parameters["properties"]
    for key in (
        "repo",
        "query",
        "entity_types",
        "entity_categories",
        "relation_types",
        "symbol_roles",
        "confidence_threshold",
        "relation_direction",
        "name_pattern",
        "file_path",
        "metadata_filters",
        "include_unresolved",
        "include_quarantined",
        "include_metadata",
        "metadata_keys",
        "fields",
        "include_relations",
        "limit",
        "offset",
        "response_format",
        "max_tokens",
    ):
        assert key in input_props

    validator = Draft202012Validator(tool.output_schema)
    for args in (
        {"repo": "sample"},
        {"repo": "sample", "query": "helper", "limit": 5},
        {
            "repo": "sample",
            "fields": ["id", "name", "metadata.bsg.domain"],
            "limit": 5,
        },
        {"repo": "sample", "entity_categories": ["bogus"]},
    ):
        res = await harness.call_tool("batho_query", args)
        errors = sorted(
            validator.iter_errors(res.structured_content), key=lambda e: list(e.path)
        )
        assert not errors, "\n".join(f"{list(e.path)}: {e.message}" for e in errors)

    assert "batho_query" in PROFILE_TOOLS["harness"]
    assert "batho_query" in PROFILE_TOOLS["harness-apply"]
    assert "batho_query" in PROFILE_TOOLS["all"]
    assert "batho_query" not in PROFILE_TOOLS["default"]

    for profile in ("harness", "harness-apply", "all"):
        app = _make_app(tmp_path, query_repo, profile=profile)
        names = {item.name for item in await app.list_tools()}
        assert "batho_query" in names

    default_app = _make_app(tmp_path, query_repo, profile="default")
    default_names = {item.name for item in await default_app.list_tools()}
    assert "batho_query" not in default_names

    gated_app = _make_app(
        tmp_path,
        query_repo,
        tag="-gate",
        enabled_tools={"batho_query"},
    )
    gated_names = {item.name for item in await gated_app.list_tools()}
    assert gated_names == {"batho_query"}


@pytest.mark.asyncio
async def test_empty_result_shape_and_schema(query_repo: Path, tmp_path: Path):
    app = _make_app(tmp_path, query_repo)
    tools = await app.list_tools()
    validator = Draft202012Validator(
        next(tool.output_schema for tool in tools if tool.name == "batho_query")
    )
    res = await app.call_tool(
        "batho_query",
        {"repo": "sample", "name_pattern": "^does_not_exist$", "limit": 10},
    )
    assert not res.is_error
    assert res.structured_content["graph"] == {"nodes": [], "edges": []}
    assert res.structured_content["meta"]["total_nodes"] == 0
    assert res.structured_content["meta"]["returned_nodes"] == 0
    assert res.structured_content["meta"]["pagination"] == {
        "limit": 10,
        "offset": 0,
        "total": 0,
        "next_offset": None,
        "truncated": False,
    }
    assert not list(validator.iter_errors(res.structured_content))
