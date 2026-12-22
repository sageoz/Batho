"""Tests for the batho_table MCP tool (task-15: Level-2 escape hatch)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastmcp import FastMCP

from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.modules.storage.arrow_bundle.bundle import resolve_bundle_dir
from batho.modules.storage.arrow_bundle.manager import BathoBundleManager
from batho.modules.storage.arrow_bundle.schemas import WORKSPACE_MANIFESTS_SCHEMA
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc
from batho.orchestrator.build import BuildOptions, run_build
from tests.integration.mcp.test_mcp_refine_trial_apply_tools import registered_app
from tests.integration.mcp.test_mcp_refine_trial_apply_tools import repo_with_artifact






@pytest.mark.asyncio
async def test_allowlist_enforcement(registered_app):
    app, repo = registered_app
    res = await app.call_tool(
        "batho_table", {"repo": "sample", "table": "batho_cache"}
    )
    assert res.is_error
    assert "not allowlisted" in res.content[0].text
    assert "agent_views" in res.content[0].text  # the allowlist is in the hint


@pytest.mark.asyncio
async def test_projection_and_metadata_opt_in(registered_app):
    app, repo = registered_app
    # Without metadata_json requested → absent from rows.
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "agent_views",
            "columns": ["entity_id", "entity_type"],
            "limit": 5,
        },
    )
    payload = res.structured_content
    assert payload["columns_returned"] == ["entity_id", "entity_type"]
    assert payload["rows"] and set(payload["rows"][0].keys()) == {
        "entity_id",
        "entity_type",
    }

    # Requested → parsed to a dict.
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "agent_views",
            "columns": ["entity_id", "metadata_json"],
            "limit": 3,
        },
    )
    row = res.structured_content["rows"][0]
    assert isinstance(row["metadata_json"], dict)


@pytest.mark.asyncio
async def test_unknown_column_rejected(registered_app):
    app, repo = registered_app
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "agent_views",
            "columns": ["nope"],
        },
    )
    assert res.is_error
    assert "Available columns" in res.content[0].text


@pytest.mark.asyncio
async def test_cap_clamped_and_truncated(registered_app):
    app, repo = registered_app
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "agent_views",
            "limit": 5000,
        },
    )
    payload = res.structured_content
    assert len(payload["rows"]) <= 1000
    assert payload["meta"]["limit"] == 1000
    assert payload["truncated"] is True
    assert payload["total_unfiltered"] > 1000


@pytest.mark.asyncio
async def test_predicate_ops(registered_app):
    app, repo = registered_app
    # eq on entity_type.
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "agent_views",
            "where": {"column": "entity_type", "op": "eq", "value": "MODULE"},
        },
    )
    payload = res.structured_content
    assert payload["total_unfiltered"] >= 1
    assert all(r["entity_type"] == "MODULE" for r in payload["rows"])

    # starts_with on entity_id (the stub prefix).
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "agent_views",
            "where": {
                "column": "entity_id",
                "op": "starts_with",
                "value": "unresolved:",
            },
            "limit": 5,
        },
    )
    assert res.structured_content["total_unfiltered"] >= 1
    assert all(
        r["entity_id"].startswith("unresolved:") for r in res.structured_content["rows"]
    )

    # is_null on signature (externals carry none).
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "agent_views",
            "where": {"column": "signature", "op": "is_null"},
            "limit": 5,
        },
    )
    assert all(r["signature"] is None for r in res.structured_content["rows"])

    # Invalid op → teaching error.
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "agent_views",
            "where": {"column": "entity_type", "op": "regex_match", "value": "x"},
        },
    )
    assert res.is_error and "op in" in res.content[0].text


@pytest.mark.asyncio
async def test_run_artifacts_payload_guard(registered_app):
    app, repo = registered_app
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "run_artifacts",
        },
    )
    payload = res.structured_content
    # Default view: metadata only — the *_json payload blobs are excluded.
    assert payload["rows"]
    assert all(set(r.keys()) == {"run_uuid", "created_at"} for r in payload["rows"])
    # Explicit projection opts in.
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "run_artifacts",
            "columns": ["run_uuid", "enrich_profile_json"],
        },
    )
    assert "enrich_profile_json" in res.structured_content["rows"][0]


@pytest.mark.asyncio
async def test_determinism_golden(registered_app):
    app, repo = registered_app
    kwargs = {"repo": "sample", "table": "agent_views", "limit": 10}
    res1 = await app.call_tool("batho_table", kwargs)
    res2 = await app.call_tool("batho_table", kwargs)
    assert res1.structured_content == res2.structured_content


# ---------------------------------------------------------------------------
# Task 19 — describe mode (schema discovery)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_describe_single_table(registered_app):
    app, _repo = registered_app
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "agent_views",
            "describe": True,
        },
    )
    assert not res.is_error
    payload = res.structured_content["tables"][0]
    assert payload["table"] == "agent_views"
    names = [c["name"] for c in payload["columns"]]
    for expected in ("file_id", "entity_id", "name", "entity_type", "metadata_json"):
        assert expected in names
    assert all("type" in c for c in payload["columns"])
    assert payload["row_count"] > 0
    assert "payload_guarded" not in payload


@pytest.mark.asyncio
async def test_describe_all_tables(registered_app):
    app, _repo = registered_app
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "all",
            "describe": True,
        },
    )
    assert not res.is_error
    tables = [t["table"] for t in res.structured_content["tables"]]
    assert tables == [
        "agent_views",
        "file_tracking",
        "communities",
        "rels_views",
        "runs",
        "run_artifacts",
        "storage_views",
        "workspace_manifests",
    ]


@pytest.mark.asyncio
async def test_describe_run_artifacts_payload_guard(registered_app):
    app, _repo = registered_app
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "run_artifacts",
            "describe": True,
        },
    )
    payload = res.structured_content["tables"][0]
    assert payload["payload_guarded"] is True
    assert "payload" in payload["note"]
    names = [c["name"] for c in payload["columns"]]
    assert "artifact_payload_json" in names


@pytest.mark.asyncio
async def test_describe_ignores_where_and_limit(registered_app):
    app, _repo = registered_app
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "agent_views",
            "describe": True,
            "where": {"column": "__bogus__", "op": "eq", "value": 1},
            "limit": 9999,
        },
    )
    assert not res.is_error


@pytest.mark.asyncio
async def test_describe_unknown_table_still_rejected(registered_app):
    app, _repo = registered_app
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "not_a_table",
            "describe": True,
        },
    )
    assert res.is_error


# ---------------------------------------------------------------------------
# Task 30 — type-aware predicate teaching errors
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_int_column_string_operand_teaches(registered_app):
    """`absorbed_into neq ""` crashed with a pyarrow kernel error in run 3 —
    it must be a teaching error naming the column type."""
    app, _repo = registered_app
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "communities",
            "where": {"column": "entity_count", "op": "neq", "value": ""},
            "limit": 5,
        },
    )
    assert res.is_error
    text = res.content[0].text
    assert "entity_count" in text and ("number" in text or "int" in text)
    assert "kernel" not in text.lower()


@pytest.mark.asyncio
async def test_string_column_int_operand_teaches(registered_app):
    app, _repo = registered_app
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "agent_views",
            "where": {"column": "name", "op": "eq", "value": 3},
            "limit": 5,
        },
    )
    assert res.is_error
    assert "string" in res.content[0].text


@pytest.mark.asyncio
async def test_starts_with_requires_string_column(registered_app):
    app, _repo = registered_app
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "communities",
            "where": {"column": "entity_count", "op": "starts_with", "value": "1"},
            "limit": 5,
        },
    )
    assert res.is_error
    # The int-vs-string mismatch fires first — assert the teaching error
    # names the column and its type (never a kernel traceback).
    text = res.content[0].text
    assert "entity_count" in text and "int32" in text
    assert "kernel" not in text.lower()


@pytest.mark.asyncio
async def test_matching_types_still_work(registered_app):
    app, _repo = registered_app
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "communities",
            "where": {"column": "entity_count", "op": "gt", "value": 0},
            "limit": 3,
        },
    )
    assert not res.is_error


@pytest.mark.asyncio
async def test_boolean_column_non_bool_operand_teaches(registered_app):
    app, _repo = registered_app
    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "agent_views",
            "where": {"column": "is_exported", "op": "eq", "value": "yes"},
            "limit": 5,
        },
    )
    assert res.is_error
    text = res.content[0].text
    assert "is_exported" in text and "boolean" in text
    assert "describe=true" in text
    assert "kernel" not in text.lower()


@pytest.mark.asyncio
async def test_workspace_manifests_data_query(registered_app):
    app, repo = registered_app
    bundle_dir = resolve_bundle_dir(repo)
    rows = [
        {
            "scope": "workspace",
            "manager": "pip",
            "name": "sample-pkg",
            "version": "0.1.0",
            "kind": "primary",
            "source_file": "pyproject.toml",
            "manifest_dir": ".",
            "language": "python",
            "content_hash": "deadbeef",
        }
    ]
    out = bundle_dir / "workspace_manifests.tmp.ipc"
    write_simple_ipc(rows, WORKSPACE_MANIFESTS_SCHEMA, out)
    BathoBundleManager(bundle_dir).update_simple_table("workspace_manifests", out, "r1")

    res = await app.call_tool(
        "batho_table",
        {
            "repo": "sample",
            "table": "workspace_manifests",
            "limit": 5,
        },
    )
    assert not res.is_error
    payload = res.structured_content
    assert payload["meta"]["table"] == "workspace_manifests"
    assert payload["rows"][0]["name"] == "sample-pkg"
    assert payload["columns_returned"] == [
        "scope",
        "manager",
        "name",
        "version",
        "kind",
        "source_file",
        "manifest_dir",
        "language",
        "content_hash",
    ]
