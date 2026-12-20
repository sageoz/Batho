"""Spec 01 PR-9 (task-46): output schemas, titles, annotations, pagination.

Covers:
- all 27 existing tools expose title, annotations, outputSchema with schema marker
- schemas are valid JSON Schema Draft 2020-12 and validate representative
  structuredContent (safe calls on a fixture; synthetic objects for
  destructive/admin tools)
- deterministic descriptor order
- standard meta.pagination math for list-like tools (last page, empty result,
  offset beyond total, consistency with existing keys)
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastmcp import FastMCP
from jsonschema import Draft202012Validator

from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.mcp._support import pagination_block as _pagination_block
from batho.orchestrator.patch import PatchOptions, run_patch

EXISTING_TOOLS = {
    "list_repos",
    "add_repo",
    "remove_repo",
    "set_default_repo",
    "graph_overview",
    "graph_query",
    "get_entity",
    "trace_path",
    "get_file_graph",
    "file_connectivity",
    "search_entities",
    "get_communities",
    "profile_entities",
    "refine_report",
    "get_delta",
    "refine_trial",
    "refine_apply",
    "read_artifact_table",
    "batho_status",
    "batho_list_runs",
    "batho_build",
    "batho_patch",
    "batho_export",
    "batho_history",
    "batho_gc",
    "batho_fix",
    "batho_load",
}

SESSION_TOOLS = {
    "batho_session",
    "batho_session_status",
}

ALL_TOOLS = EXISTING_TOOLS | SESSION_TOOLS

LIST_LIKE_TOOLS = {
    "graph_query",
    "search_entities",
    "get_delta",
    "batho_list_runs",
    "batho_history",
    "read_artifact_table",
    "get_communities",
}

PAGINATION_KEYS = {"limit", "offset", "total", "next_offset", "truncated"}


def _make_app(tmp_path: Path, repo: Path, *, disabled_tools: set[str] | None = None) -> FastMCP:
    cfg = tmp_path / "mcp-repos.json"
    RepoRegistry(config_path=cfg).add("sample", str(repo))
    return create_app(
        registry_path=cfg,
        disabled_tools=set() if disabled_tools is None else disabled_tools,
        sessions_config={"store_path": str(tmp_path / "sessions.db")},
    )


def _tools_by_name(app: FastMCP, tools: list[Any]) -> dict[str, Any]:
    return {t.name: t for t in tools}


def _validate(tool: Any, payload: dict[str, Any]) -> None:
    validator = Draft202012Validator(tool.output_schema)
    errors = sorted(validator.iter_errors(payload), key=lambda e: list(e.path))
    assert not errors, "\n".join(f"{list(e.path)}: {e.message}" for e in errors)


def _assert_pagination(
    pg: dict[str, Any], *, offset: int, limit: int, total: int, returned: int
) -> None:
    assert set(pg) >= PAGINATION_KEYS
    assert isinstance(pg["limit"], int)
    assert isinstance(pg["offset"], int)
    assert isinstance(pg["total"], int)
    expected_next = offset + returned if offset + returned < total else None
    assert pg["limit"] == limit
    assert pg["offset"] == offset
    assert pg["total"] == total
    assert pg["next_offset"] == expected_next
    assert pg["truncated"] is (expected_next is not None)


@pytest.fixture
def multi_patch_artifact(built_artifact: Path) -> Path:
    """Patch the fixture with several new functions so deltas are multi-page."""
    utils = built_artifact / "utils.py"
    extra = "\n\n".join(
        f"def added_{i}(x):\n    return x + {i}\n" for i in range(6)
    )
    utils.write_text(utils.read_text(encoding="utf-8") + "\n\n" + extra, encoding="utf-8")
    result = run_patch(PatchOptions(root=built_artifact, verbose=False))
    assert result.success, f"Patch failed: {result.warnings}"
    return built_artifact


# ---------------------------------------------------------------------------
# Descriptor contract: titles, annotations, schemas, _meta, determinism
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_all_existing_tools_have_title_schema_annotations_and_meta(tmp_path: Path):
    app = create_app(
        registry_path=tmp_path / "empty-repos.json",
        disabled_tools=set(),
        sessions_config={"store_path": str(tmp_path / "sessions.db")},
    )
    tools = await app.list_tools()
    tool_map = _tools_by_name(app, tools)

    assert ALL_TOOLS <= set(tool_map), f"missing: {ALL_TOOLS - set(tool_map)}"
    assert set(tool_map) == ALL_TOOLS
    for name in sorted(ALL_TOOLS):
        tool = tool_map[name]
        assert isinstance(tool.title, str) and tool.title.strip(), f"{name}: title missing"
        assert tool.title != name, f"{name}: title should be human-readable"
        assert tool.annotations is not None, f"{name}: annotations missing"
        assert tool.output_schema, f"{name}: outputSchema missing"
        schema = tool.output_schema
        assert schema.get("x-batho-schema-version") == 1, f"{name}: schema marker missing"
        assert schema.get("type") == "object", f"{name}: outputSchema must be an object schema"
        Draft202012Validator.check_schema(schema)
        assert tool.meta is not None, f"{name}: tool _meta missing"
        assert tool.meta.get("batho.toolset") in {
            "registry", "retrieval", "refinement", "diagnostics", "admin",
            "session",
        }
        assert tool.meta.get("batho.read_only") is tool.annotations.readOnlyHint
        assert tool.meta.get("batho.output_schema") is True


@pytest.mark.asyncio
async def test_error_envelopes_validate_against_all_tool_schemas(tmp_path: Path):
    """Every outputSchema must accept the standard error envelope as well as success."""
    app = create_app(
        registry_path=tmp_path / "empty-repos.json",
        disabled_tools=set(),
        sessions_config={"store_path": str(tmp_path / "sessions.db")},
    )
    tool_map = _tools_by_name(app, await app.list_tools())
    assert ALL_TOOLS <= set(tool_map)

    envelopes = [
        {
            "error": True,
            "error_type": "client_error",
            "message": "bad argument",
            "retryable": False,
        },
        {
            "error": True,
            "error_type": "external_error",
            "message": "artifact unavailable",
            "retryable": False,
            "hint": "Run batho build and retry.",
            "details": {"repo": "sample"},
        },
    ]
    for name in sorted(ALL_TOOLS):
        for envelope in envelopes:
            _validate(tool_map[name], envelope)


@pytest.mark.asyncio
async def test_tool_error_response_validates_against_schema(built_artifact: Path, tmp_path: Path):
    """In-process invalid-arg error ToolResult must satisfy its declared outputSchema."""
    app = _make_app(tmp_path, built_artifact)
    tool_map = _tools_by_name(app, await app.list_tools())

    res = await app.call_tool("profile_entities", {"samples": 99})
    assert res.is_error
    assert res.structured_content["error"] is True
    assert res.structured_content["error_type"] == "client_error"
    _validate(tool_map["profile_entities"], res.structured_content)

    res_graph = await app.call_tool(
        "graph_query", {"metadata_filters": [{"key": "bsg.category", "op": "bogus", "value": "x"}]}
    )
    assert res_graph.is_error
    _validate(tool_map["graph_query"], res_graph.structured_content)


@pytest.mark.asyncio
async def test_descriptor_order_and_payloads_are_deterministic(tmp_path: Path):
    app1 = create_app(registry_path=tmp_path / "r1.json", disabled_tools=set())
    app2 = create_app(registry_path=tmp_path / "r2.json", disabled_tools=set())
    first = [(t.name, t.title, t.output_schema.get("x-batho-schema-version")) for t in await app1.list_tools()]
    second = [(t.name, t.title, t.output_schema.get("x-batho-schema-version")) for t in await app2.list_tools()]
    assert first == second
    again = [
        (t.name, t.title, t.output_schema.get("x-batho-schema-version"))
        for t in await app1.list_tools()
    ]
    assert again == first


# ---------------------------------------------------------------------------
# Representative structuredContent schema validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_representative_outputs_validate_against_schemas(
    built_artifact: Path, tmp_path: Path
):
    app = _make_app(tmp_path, built_artifact)
    tool_map = _tools_by_name(app, await app.list_tools())
    validated: set[str] = set()

    async def call_ok(name: str, args: dict[str, Any]) -> dict[str, Any]:
        res = await app.call_tool(name, args)
        assert not res.is_error, f"{name} failed: {res.content[0].text if res.content else res}"
        payload = res.structured_content
        _validate(tool_map[name], payload)
        validated.add(name)
        return payload

    await call_ok("list_repos", {})
    await call_ok("add_repo", {"name": "sample2", "path": str(built_artifact)})
    await call_ok("set_default_repo", {"name": "sample"})
    await call_ok("remove_repo", {"name": "sample2"})

    await call_ok("graph_overview", {"repo": "sample"})
    await call_ok("graph_query", {
        "repo": "sample",
        "limit": 5,
        "include_metadata": True,
        "metadata_keys": ["bsg.category"],
    })
    search = await call_ok("search_entities", {
        "repo": "sample",
        "query": "helper",
        "limit": 5,
        "include_metadata": True,
    })
    entity_id = search["results"][0]["id"] if search["results"] else "one"
    await call_ok("get_entity", {
        "repo": "sample",
        "entity_id": entity_id,
        "include_metadata": True,
        "include_source": True,
        "response_format": "detailed",
    })
    await call_ok("trace_path", {
        "repo": "sample",
        "source_entity_id": entity_id,
        "target_entity_id": entity_id,
        "include_metadata": True,
    })
    await call_ok("get_file_graph", {
        "repo": "sample",
        "file_path": "main.py",
        "include_metadata": True,
        "response_format": "detailed",
    })
    await call_ok("file_connectivity", {"repo": "sample", "file_path": "main.py"})
    await call_ok("get_delta", {"repo": "sample"})

    await call_ok("get_communities", {"repo": "sample"})
    await call_ok("profile_entities", {"repo": "sample", "group_by": "type", "top_n": 5})
    await call_ok("refine_report", {"repo": "sample", "section": "summary"})
    await call_ok("refine_apply", {
        "repo": "sample",
        "dry_run": True,
        "skip_plugins": True,
        "skip_communities": True,
    })
    await call_ok("read_artifact_table", {
        "repo": "sample",
        "table": "agent_views",
        "limit": 5,
    })
    await call_ok("batho_status", {"repo": "sample"})
    await call_ok("batho_list_runs", {"repo": "sample"})
    await call_ok("batho_history", {"repo": "sample", "file_path": "main.py"})

    synthetic: dict[str, dict[str, Any]] = {
        "refine_trial": {
            "outcome": "accepted",
            "attempt_id": "att-1",
            "val_bpb_before": 10.0,
            "val_bpb_after": 9.5,
            "reason": "improved",
            "declared_target": "stub",
            "deltas": {"stub": 0.1},
            "gaps_firing": [{"gap": "stub", "count": 1, "ratio": 0.1}],
            "mode": "shadow",
            "flipped_files": [],
            "meta": {"repo": "sample", "resolved_via": "explicit"},
        },
        "batho_build": {
            "success": True,
            "repo": "sample",
            "run_id": "run-1",
            "entity_count": 10,
            "relationship_count": 8,
            "file_count": 3,
            "duration_ms": 12.5,
        },
        "batho_patch": {
            "success": True,
            "repo": "sample",
            "run_id": "run-2",
            "changes_applied": 1,
            "added": 1,
            "modified": 0,
            "deleted": 0,
            "nodes_added": 1,
            "nodes_removed": 0,
            "nodes_modified": 0,
            "nodes_renamed": 0,
            "duration_ms": 5,
        },
        "batho_export": {
            "success": True,
            "output_path": str(tmp_path / "out.json"),
            "file_size": 100,
            "tokens": 20,
            "data": {"storage": {}},
        },
        "batho_gc": {
            "success": True,
            "subcommand": "status",
            "result": {"success": True},
        },
        "batho_fix": {
            "success": True,
            "repo": "sample",
            "issues_found": 0,
            "repaired": 0,
            "repairs_attempted": 0,
            "checks_passed": 1,
            "checks_failed": 0,
            "checks_fixed": 0,
            "checks_skipped": 0,
            "repairs_count": 0,
            "dry_run": True,
        },
        "batho_load": {
            "success": True,
            "repo": "sample",
            "generation": 2,
            "tables_loaded": 5,
        },
    }
    for name, payload in synthetic.items():
        _validate(tool_map[name], payload)
        validated.add(name)

    assert validated == EXISTING_TOOLS


@pytest.mark.asyncio
async def test_session_tools_outputs_validate_against_schemas(
    built_artifact: Path, tmp_path: Path
):
    app = _make_app(tmp_path, built_artifact)
    tool_map = _tools_by_name(app, await app.list_tools())

    async def call_ok(name: str, args: dict[str, Any]) -> dict[str, Any]:
        res = await app.call_tool(name, args)
        assert not res.is_error, f"{name} failed: {res.content[0].text if res.content else res}"
        _validate(tool_map[name], res.structured_content)
        return res.structured_content

    started = await call_ok(
        "batho_session",
        {
            "action": "start",
            "label": "schema check",
            "repo": "sample",
            "context": {"phase": "build"},
        },
    )
    sid = started["session"]["session_id"]
    await call_ok(
        "batho_session",
        {"action": "start", "label": "schema check", "idempotency_key": "schema-k1"},
    )
    await call_ok("batho_session_status", {"include_events": 5, "include_stats": True})
    await call_ok(
        "batho_session",
        {"action": "resume", "session_id": sid, "ttl_seconds": 120},
    )
    await call_ok(
        "batho_session",
        {"action": "set_repo", "session_id": sid, "repo": None},
    )
    await call_ok(
        "batho_session_status",
        {"view": "all", "include_stats": False, "include_context": False},
    )
    await call_ok("batho_session", {"action": "end", "session_id": sid, "reason": "done"})


@pytest.mark.asyncio
async def test_session_tools_annotations_and_meta(tmp_path: Path):
    app = create_app(
        registry_path=tmp_path / "audit-repos.json",
        disabled_tools=set(),
        sessions_config={"store_path": str(tmp_path / "sessions.db")},
    )
    tool_map = {t.name: t for t in await app.list_tools()}

    session_tool = tool_map["batho_session"]
    ann = session_tool.annotations
    assert ann.readOnlyHint is False
    assert ann.destructiveHint is False
    assert ann.openWorldHint is False
    assert ann.idempotentHint is False
    assert session_tool.meta["batho.toolset"] == "session"
    assert session_tool.meta["batho.read_only"] is False

    status_tool = tool_map["batho_session_status"]
    ann = status_tool.annotations
    assert ann.readOnlyHint is True
    assert ann.destructiveHint is False
    assert ann.openWorldHint is False
    assert ann.idempotentHint is True
    assert status_tool.meta["batho.toolset"] == "session"
    assert status_tool.meta["batho.read_only"] is True


@pytest.mark.asyncio
async def test_schema_variants_validate(built_artifact: Path, tmp_path: Path):
    app = _make_app(tmp_path, built_artifact)
    tool_map = _tools_by_name(app, await app.list_tools())

    async def call_ok(name: str, args: dict[str, Any]) -> dict[str, Any]:
        res = await app.call_tool(name, args)
        assert not res.is_error, f"{name} failed: {res.content[0].text if res.content else res}"
        _validate(tool_map[name], res.structured_content)
        return res.structured_content

    await call_ok("get_file_graph", {"repo": "sample", "file_path": "main.py"})
    await call_ok("read_artifact_table", {"repo": "sample", "table": "all", "describe": True})
    summary = await call_ok("get_communities", {"repo": "sample"})
    cid = summary["communities"][0]["community_id"]
    await call_ok("get_communities", {"repo": "sample", "detail": "cards", "community_ids": [cid]})
    await call_ok("get_communities", {"repo": "sample", "detail": "candidates"})
    await call_ok("get_communities", {"repo": "sample", "detail": "members", "community_ids": [cid]})
    await call_ok("profile_entities", {"repo": "sample", "samples": 2})
    await call_ok("profile_entities", {"repo": "sample", "group_by": ["type", "dir"]})
    await call_ok("batho_history", {"repo": "sample", "entity_id": "missing-entity"})
    await call_ok("search_entities", {
        "repo": "sample",
        "query": "helper",
        "fields": ["name"],
    })


# ---------------------------------------------------------------------------
# Pagination helper + per-tool pagination math
# ---------------------------------------------------------------------------


def test_pagination_block_edge_cases():
    empty = _pagination_block(limit=10, offset=0, total=0, returned=0)
    assert empty == {
        "limit": 10, "offset": 0, "total": 0, "next_offset": None, "truncated": False,
    }
    last = _pagination_block(limit=10, offset=10, total=15, returned=5)
    assert last == {
        "limit": 10, "offset": 10, "total": 15, "next_offset": None, "truncated": False,
    }
    beyond = _pagination_block(limit=10, offset=50, total=15, returned=0)
    assert beyond == {
        "limit": 10, "offset": 50, "total": 15, "next_offset": None, "truncated": False,
    }
    more = _pagination_block(limit=10, offset=10, total=15, returned=3)
    assert more == {
        "limit": 10, "offset": 10, "total": 15, "next_offset": 13, "truncated": True,
    }


@pytest.mark.asyncio
async def test_graph_query_pagination_math(built_artifact: Path, tmp_path: Path):
    app = _make_app(tmp_path, built_artifact)

    async def query(**args: Any) -> dict[str, Any]:
        res = await app.call_tool("graph_query", {"repo": "sample", **args})
        assert not res.is_error, res.content[0].text if res.content else res
        return res.structured_content

    base = await query(limit=2, offset=0)
    pg = base["meta"]["pagination"]
    total = base["meta"]["total_nodes"]
    assert total > 2
    returned = len(base["graph"]["nodes"])
    _assert_pagination(pg, offset=0, limit=2, total=total, returned=returned)
    assert pg["truncated"] is True
    assert pg["next_offset"] == returned
    assert base["meta"]["offset"] == 0 and base["meta"]["limit"] == 2
    assert base["meta"]["returned_nodes"] == returned

    second = await query(limit=2, offset=2)
    _assert_pagination(
        second["meta"]["pagination"],
        offset=2,
        limit=2,
        total=total,
        returned=len(second["graph"]["nodes"]),
    )
    assert second["meta"]["offset"] == 2

    last_offset = max(0, total - 2)
    last = await query(limit=2, offset=last_offset)
    last_returned = len(last["graph"]["nodes"])
    _assert_pagination(
        last["meta"]["pagination"],
        offset=last_offset,
        limit=2,
        total=total,
        returned=last_returned,
    )
    assert last["meta"]["pagination"]["truncated"] is False
    assert last["meta"]["pagination"]["next_offset"] is None

    beyond = await query(limit=2, offset=total + 5)
    assert beyond["graph"]["nodes"] == []
    assert beyond["meta"]["total_nodes"] == total
    _assert_pagination(
        beyond["meta"]["pagination"], offset=total + 5, limit=2, total=total, returned=0
    )

    empty = await query(limit=2, offset=0, entity_types=["NO_SUCH_TYPE"])
    assert empty["graph"]["nodes"] == []
    assert empty["meta"]["total_nodes"] == 0
    _assert_pagination(empty["meta"]["pagination"], offset=0, limit=2, total=0, returned=0)


@pytest.mark.asyncio
async def test_search_entities_pagination_math(built_artifact: Path, tmp_path: Path):
    app = _make_app(tmp_path, built_artifact)

    async def search(query_text: str, limit: int) -> dict[str, Any]:
        res = await app.call_tool(
            "search_entities",
            {"repo": "sample", "query": query_text, "limit": limit},
        )
        assert not res.is_error, res.content[0].text if res.content else res
        return res.structured_content

    page = await search("main", 1)
    total = page["meta"]["total_matches"]
    assert total > 1
    returned = len(page["results"])
    pg = page["meta"]["pagination"]
    _assert_pagination(pg, offset=0, limit=1, total=total, returned=returned)
    assert pg["truncated"] is True
    assert pg["next_offset"] == returned
    assert page["meta"]["returned"] == returned
    assert page["meta"]["total_matches"] == pg["total"]

    last = await search("main", 50)
    last_returned = len(last["results"])
    _assert_pagination(
        last["meta"]["pagination"],
        offset=0,
        limit=50,
        total=last["meta"]["total_matches"],
        returned=last_returned,
    )
    assert last["meta"]["pagination"]["truncated"] is False

    empty = await search("__no_such_entity_zzz__", 10)
    assert empty["results"] == []
    _assert_pagination(
        empty["meta"]["pagination"],
        offset=0,
        limit=10,
        total=0,
        returned=0,
    )


@pytest.mark.asyncio
async def test_get_delta_pagination_math(multi_patch_artifact: Path, tmp_path: Path):
    app = _make_app(tmp_path, multi_patch_artifact)

    async def delta(**args: Any) -> dict[str, Any]:
        res = await app.call_tool("get_delta", {"repo": "sample", **args})
        assert not res.is_error, res.content[0].text if res.content else res
        return res.structured_content

    first = await delta(limit=2, offset=0)
    total = first["delta_stats"]["_total_changes"]
    assert total > 2
    returned = len(first["changes"])
    pg = first["meta"]["pagination"]
    _assert_pagination(pg, offset=0, limit=2, total=total, returned=returned)
    assert pg["truncated"] is True
    assert first["delta_stats"]["_returned"] == returned
    assert first["delta_stats"]["_limit"] == 2
    assert first["delta_stats"]["_offset"] == 0

    last_offset = max(0, total - 2)
    last = await delta(limit=2, offset=last_offset)
    _assert_pagination(
        last["meta"]["pagination"],
        offset=last_offset,
        limit=2,
        total=total,
        returned=len(last["changes"]),
    )
    assert last["meta"]["pagination"]["next_offset"] is None

    beyond = await delta(limit=2, offset=total + 5)
    assert beyond["changes"] == []
    _assert_pagination(
        beyond["meta"]["pagination"], offset=total + 5, limit=2, total=total, returned=0
    )

    empty = await delta(limit=2, offset=0, file_path="does_not_exist.py")
    assert empty["changes"] == []
    _assert_pagination(empty["meta"]["pagination"], offset=0, limit=2, total=0, returned=0)


@pytest.mark.asyncio
async def test_batho_list_runs_pagination_math(multi_patch_artifact: Path, tmp_path: Path):
    app = _make_app(tmp_path, multi_patch_artifact)

    async def runs(limit: int) -> dict[str, Any]:
        res = await app.call_tool("batho_list_runs", {"repo": "sample", "limit": limit})
        assert not res.is_error, res.content[0].text if res.content else res
        return res.structured_content

    full = await runs(20)
    total = full["total_runs"]
    assert total >= 2
    _assert_pagination(
        full["meta"]["pagination"],
        offset=0,
        limit=20,
        total=total,
        returned=len(full["runs"]),
    )
    assert full["meta"]["pagination"]["truncated"] is False

    first = await runs(1)
    pg = first["meta"]["pagination"]
    assert first["total_runs"] == total
    _assert_pagination(pg, offset=0, limit=1, total=total, returned=len(first["runs"]))
    assert pg["truncated"] is True
    assert pg["next_offset"] == len(first["runs"])

    last = await runs(2)
    _assert_pagination(
        last["meta"]["pagination"],
        offset=0,
        limit=2,
        total=total,
        returned=len(last["runs"]),
    )
    assert last["meta"]["pagination"]["truncated"] is False
    # offset beyond total / empty result: batho_list_runs has no offset param
    # and returns an error envelope when an artifact has no runs.


@pytest.mark.asyncio
async def test_batho_history_pagination_math(multi_patch_artifact: Path, tmp_path: Path):
    app = _make_app(tmp_path, multi_patch_artifact)

    async def history(args: dict[str, Any]) -> dict[str, Any]:
        res = await app.call_tool("batho_history", {"repo": "sample", **args})
        assert not res.is_error, res.content[0].text if res.content else res
        return res.structured_content

    file_sc = await history({"file_path": "utils.py"})
    changes = file_sc["changes"]
    _assert_pagination(
        file_sc["meta"]["pagination"],
        offset=0,
        limit=len(changes),
        total=len(changes),
        returned=len(changes),
    )
    assert file_sc["meta"]["pagination"]["truncated"] is False
    assert file_sc["meta"]["resolved_via"]

    entity_sc = await history({"entity_id": "missing-entity"})
    _assert_pagination(
        entity_sc["meta"]["pagination"],
        offset=0,
        limit=0,
        total=0,
        returned=0,
    )

    empty_sc = await history({"file_path": "no_such_file.py"})
    assert empty_sc["changes"] == []
    _assert_pagination(
        empty_sc["meta"]["pagination"],
        offset=0,
        limit=0,
        total=0,
        returned=0,
    )

    run_id = file_sc["changes"][0].get("run_uuid") if changes else None
    if run_id:
        run_sc = await history({"run_id": run_id})
        run_changes = run_sc["changes"]
        _assert_pagination(
            run_sc["meta"]["pagination"],
            offset=0,
            limit=len(run_changes),
            total=len(run_changes),
            returned=len(run_changes),
        )


@pytest.mark.asyncio
async def test_read_artifact_table_pagination_math(built_artifact: Path, tmp_path: Path):
    app = _make_app(tmp_path, built_artifact)

    async def table(**args: Any) -> dict[str, Any]:
        res = await app.call_tool(
            "read_artifact_table",
            {"repo": "sample", "table": "agent_views", **args},
        )
        assert not res.is_error, res.content[0].text if res.content else res
        return res.structured_content

    first = await table(limit=2, offset=0)
    total = first["total_unfiltered"]
    assert total > 2
    pg = first["meta"]["pagination"]
    _assert_pagination(pg, offset=0, limit=2, total=total, returned=len(first["rows"]))
    assert pg["truncated"] is True
    assert first["truncated"] is True
    assert first["meta"]["offset"] == 0 and first["meta"]["limit"] == 2

    second = await table(limit=2, offset=2)
    _assert_pagination(
        second["meta"]["pagination"],
        offset=2,
        limit=2,
        total=total,
        returned=len(second["rows"]),
    )
    assert second["meta"]["offset"] == 2

    last_offset = max(0, total - 1)
    last = await table(limit=2, offset=last_offset)
    last_pg = last["meta"]["pagination"]
    _assert_pagination(
        last_pg,
        offset=last_offset,
        limit=2,
        total=total,
        returned=len(last["rows"]),
    )
    assert last_pg["truncated"] is False
    assert last["truncated"] is False
    assert last_pg["next_offset"] is None

    beyond = await table(limit=2, offset=total + 5)
    assert beyond["rows"] == []
    assert beyond["total_unfiltered"] == total
    _assert_pagination(
        beyond["meta"]["pagination"],
        offset=total + 5,
        limit=2,
        total=total,
        returned=0,
    )
    assert beyond["truncated"] is False

    empty = await table(
        limit=2,
        offset=0,
        where={"column": "entity_type", "op": "eq", "value": "NO_SUCH_TYPE"},
    )
    assert empty["rows"] == []
    assert empty["total_unfiltered"] == 0
    _assert_pagination(
        empty["meta"]["pagination"], offset=0, limit=2, total=0, returned=0
    )
    assert empty["truncated"] is False

    filtered = await table(
        limit=2,
        offset=0,
        where={"column": "entity_type", "op": "eq", "value": "FUNCTION"},
    )
    assert filtered["meta"]["pagination"]["total"] == filtered["total_unfiltered"]
    assert filtered["meta"]["pagination"]["total"] < total

    describe = await table(table="all", describe=True)
    describe_pg = describe["meta"]["pagination"]
    _assert_pagination(
        describe_pg,
        offset=0,
        limit=len(describe["tables"]),
        total=len(describe["tables"]),
        returned=len(describe["tables"]),
    )


@pytest.mark.asyncio
async def test_get_communities_pagination_math(built_artifact: Path, tmp_path: Path):
    app = _make_app(tmp_path, built_artifact)

    async def communities(args: dict[str, Any]) -> dict[str, Any]:
        res = await app.call_tool("get_communities", {"repo": "sample", **args})
        assert not res.is_error, res.content[0].text if res.content else res
        return res.structured_content

    summary = await communities({})
    rows = summary["communities"]
    pg = summary["meta"]["pagination"]
    _assert_pagination(pg, offset=0, limit=len(rows), total=len(rows), returned=len(rows))
    assert summary["total"] == pg["total"]

    cards = await communities({"detail": "cards"})
    card_list = cards["cards"]
    card_pg = cards["meta"]["pagination"]
    _assert_pagination(
        card_pg,
        offset=0,
        limit=card_pg["limit"],
        total=cards["total"],
        returned=len(card_list),
    )
    assert card_pg["truncated"] is cards["truncated"]

    candidates = await communities({"detail": "candidates"})
    cand_pg = candidates["meta"]["pagination"]
    _assert_pagination(
        cand_pg,
        offset=0,
        limit=len(candidates["candidates"]),
        total=len(candidates["candidates"]),
        returned=len(candidates["candidates"]),
    )

    cid = rows[0]["community_id"]
    members = await communities({"detail": "members", "community_ids": [cid]})
    mem_pg = members["meta"]["pagination"]
    _assert_pagination(
        mem_pg,
        offset=0,
        limit=mem_pg["limit"],
        total=mem_pg["total"],
        returned=len(members["members"]),
    )
    assert mem_pg["total"] == 1
    assert mem_pg["truncated"] is members["truncated"]


@pytest.mark.asyncio
async def test_all_list_like_tools_emit_standard_pagination_block(
    built_artifact: Path, tmp_path: Path
):
    app = _make_app(tmp_path, built_artifact)
    calls: dict[str, dict[str, Any]] = {
        "graph_query": {"repo": "sample"},
        "search_entities": {"repo": "sample", "query": "main"},
        "get_delta": {"repo": "sample"},
        "batho_list_runs": {"repo": "sample"},
        "batho_history": {"repo": "sample", "file_path": "main.py"},
        "read_artifact_table": {"repo": "sample", "table": "agent_views", "limit": 3},
        "get_communities": {"repo": "sample"},
    }
    assert set(calls) == LIST_LIKE_TOOLS
    for name, args in calls.items():
        res = await app.call_tool(name, args)
        assert not res.is_error, f"{name}: {res.content[0].text if res.content else res}"
        pg = res.structured_content["meta"]["pagination"]
        assert set(pg) >= PAGINATION_KEYS
        assert pg["truncated"] is (pg["next_offset"] is not None)


@pytest.mark.asyncio
async def test_annotations_audit_all_existing_tools(tmp_path: Path):
    app = create_app(registry_path=tmp_path / "audit-repos.json", disabled_tools=set())
    tool_map = {t.name: t for t in await app.list_tools()}

    read_only = {
        "list_repos", "graph_overview", "graph_query", "get_entity",
        "trace_path", "get_file_graph", "file_connectivity", "search_entities",
        "get_communities", "profile_entities", "refine_report", "get_delta",
        "read_artifact_table", "batho_status", "batho_list_runs", "batho_history",
    }
    open_world = {"batho_build", "batho_patch", "batho_export"}
    non_destructive_mutators = {"set_default_repo"}
    idempotent_mutators = {"set_default_repo", "refine_apply", "batho_patch"}

    for name in sorted(EXISTING_TOOLS):
        ann = tool_map[name].annotations
        assert ann is not None, name
        if name in read_only:
            assert ann.readOnlyHint is True, name
            assert ann.destructiveHint is False, name
            assert ann.idempotentHint is True, name
        else:
            assert ann.readOnlyHint is False, name
            if name in non_destructive_mutators:
                assert ann.destructiveHint is False, name
            else:
                assert ann.destructiveHint is True, name
            if name in idempotent_mutators:
                assert ann.idempotentHint is True, name
        assert ann.openWorldHint is (name in open_world), name
