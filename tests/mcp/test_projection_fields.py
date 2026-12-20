"""Tests for PR-4 (task-41): fields projection on existing graph tools."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from batho.mcp.metadata import ALLOWED_NODE_FIELDS, parse_fields
from batho.mcp.server import create_app
from batho.mcp._support import reader_for_root as _get_reader


def _make_app(built_artifact: Path):
    return create_app(root=str(built_artifact), disabled_tools=set())


def _pick_function(built_artifact: Path) -> tuple[str, str]:
    reader = _get_reader(str(built_artifact))
    for row in reader._get_table("agent_views").to_pylist():
        eid = row.get("entity_id", "")
        if row.get("entity_type") == "FUNCTION" and eid and not eid.startswith("unresolved:"):
            return eid, "main.py"
    raise AssertionError("no FUNCTION entity")


def test_parse_fields_validation():
    assert parse_fields(None) is None
    proj = parse_fields(["id", "name", "metadata.bsg.category"])
    assert proj is not None
    assert proj.fields == ("id", "name")
    assert proj.metadata_keys == ("bsg.category",)
    for bad in ([], "id", [1], ["bogus"], ["metadata."], ["metadata..x"], [""]):
        with pytest.raises(ValueError) as ei:
            parse_fields(bad)  # type: ignore[arg-type]
        if isinstance(bad, list) and bad and bad[0] == "bogus":
            for field in ALLOWED_NODE_FIELDS:
                assert field in str(ei.value)


@pytest.mark.asyncio
async def test_graph_query_fields_projection(built_artifact: Path):
    app = _make_app(built_artifact)
    base = await app.call_tool("graph_query", {"limit": 10})
    assert not base.is_error
    default_node = base.structured_content["graph"]["nodes"][0]
    assert set(default_node.keys()) >= {"id", "type", "name", "file", "start_line", "end_line", "metadata"}

    res = await app.call_tool("graph_query", {"limit": 10, "fields": ["id", "name", "file", "start_line"]})
    assert not res.is_error
    nodes = res.structured_content["graph"]["nodes"]
    assert nodes
    for node in nodes:
        assert set(node.keys()) == {"id", "name", "file", "start_line"}

    # metadata.<key> implies include_metadata and restricts metadata keys
    res_meta = await app.call_tool(
        "graph_query",
        {"limit": 10, "fields": ["id", "metadata.bsg.category", "metadata.bsg.language"]},
    )
    assert not res_meta.is_error
    nodes_meta = res_meta.structured_content["graph"]["nodes"]
    assert nodes_meta
    for node in nodes_meta:
        assert set(node.keys()) <= {"id", "metadata"}
        assert set(node.get("metadata", {}).keys()) <= {"bsg.category", "bsg.language"}

    # deterministic key order / repeatability
    res_meta2 = await app.call_tool(
        "graph_query",
        {"limit": 10, "fields": ["id", "metadata.bsg.category", "metadata.bsg.language"]},
    )
    assert json.dumps(res_meta.structured_content, sort_keys=True) == json.dumps(
        res_meta2.structured_content, sort_keys=True
    )
    assert list(nodes_meta[0].keys()) == list(res_meta2.structured_content["graph"]["nodes"][0].keys())

    # payload shrink
    full_len = len(json.dumps(base.structured_content))
    proj_len = len(json.dumps(res.structured_content))
    assert proj_len < full_len


@pytest.mark.asyncio
async def test_graph_query_fields_errors(built_artifact: Path):
    app = _make_app(built_artifact)
    for fields in (["bogus"], ["metadata."], []):
        res = await app.call_tool("graph_query", {"fields": fields})
        assert res.is_error, fields
        assert res.structured_content["error_type"] == "client_error"
    # wrong top-level type is rejected by MCP argument validation before the tool runs
    from fastmcp.exceptions import ValidationError as FastMCPValidationError
    with pytest.raises(FastMCPValidationError):
        await app.call_tool("graph_query", {"fields": "id"})
    res = await app.call_tool("graph_query", {"fields": ["bogus"]})
    msg = res.structured_content["message"]
    for field in ALLOWED_NODE_FIELDS:
        assert field in msg


@pytest.mark.asyncio
async def test_get_entity_and_get_file_graph_projection(built_artifact: Path):
    app = _make_app(built_artifact)
    eid, _ = _pick_function(built_artifact)
    res = await app.call_tool(
        "get_entity",
        {"entity_id": eid, "fields": ["id", "name", "metadata.bsg.category"]},
    )
    assert not res.is_error
    node = res.structured_content["graph"]["nodes"][0]
    assert set(node.keys()) <= {"id", "name", "metadata"}
    assert "id" in node and "name" in node

    res_file = await app.call_tool(
        "get_file_graph",
        {"file_path": "main.py", "fields": ["id", "name", "file"]},
    )
    assert not res_file.is_error
    for node in res_file.structured_content["graph"]["nodes"]:
        assert set(node.keys()) == {"id", "name", "file"}

    res_bad = await app.call_tool("get_file_graph", {"file_path": "main.py", "fields": ["nope"]})
    assert res_bad.is_error


@pytest.mark.asyncio
async def test_search_entities_and_trace_path_projection(built_artifact: Path):
    app = _make_app(built_artifact)
    res = await app.call_tool(
        "search_entities",
        {"query": "helper", "fields": ["id", "name", "metadata.bsg.category"]},
    )
    assert not res.is_error
    results = res.structured_content["results"]
    assert results
    for result in results:
        assert set(result.keys()) <= {"id", "name", "metadata", "score"}
        assert "score" in result

    eid, _ = _pick_function(built_artifact)
    trace = await app.call_tool(
        "trace_path",
        {
            "source_entity_id": eid,
            "target_entity_id": eid,
            "fields": ["id", "name", "metadata.bsg.category"],
        },
    )
    assert not trace.is_error
    entry = trace.structured_content["path"][0]
    # structural entity_id + relation_type retained; name/metadata projected
    assert entry["entity_id"] == eid
    assert "relation_type" in entry
    assert "name" in entry
    assert set(entry.get("metadata", {}).keys()) <= {"bsg.category"}

    trace_min = await app.call_tool(
        "trace_path",
        {
            "source_entity_id": eid,
            "target_entity_id": eid,
            "fields": ["id"],
        },
    )
    assert not trace_min.is_error
    entry_min = trace_min.structured_content["path"][0]
    assert entry_min["entity_id"] == eid
    assert "name" not in entry_min
    assert "metadata" not in entry_min
