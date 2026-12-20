"""Tests for PR-1 (task-38): opt-in node metadata exposure on existing graph tools."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from batho.mcp.graph_builder import build_node_dict
from batho.mcp.metadata import validate_metadata_keys
from batho.mcp.server import create_app
from batho.mcp.tools import TRACE_PATH_OUTPUT_SCHEMA
from batho.mcp._support import reader_for_root as _get_reader, NODE_OUTPUT_SCHEMA as _NODE_OUTPUT_SCHEMA


def _make_app(built_artifact: Path):
    return create_app(root=str(built_artifact), disabled_tools=set())


def _pick_entity(built_artifact: Path) -> tuple[str, str]:
    reader = _get_reader(str(built_artifact))
    table = reader._get_table("agent_views")
    for row in table.to_pylist():
        if row.get("entity_type") == "FUNCTION" and row.get("entity_id") and not row["entity_id"].startswith("unresolved:"):
            path = ""
            try:
                fid = row.get("file_id")
                path = reader.path_for_file(fid) if hasattr(reader, "path_for_file") else ""
            except Exception:
                path = ""
            return row["entity_id"], path or "main.py"
    raise AssertionError("no FUNCTION entity in fixture")


@pytest.mark.asyncio
async def test_graph_query_default_metadata_unchanged(built_artifact: Path):
    app = _make_app(built_artifact)
    res = await app.call_tool("graph_query", {"limit": 5})
    assert not res.is_error
    nodes = res.structured_content["graph"]["nodes"]
    assert nodes
    for node in nodes:
        assert node["metadata"] == {}
        assert "metadata_truncated" not in node
    assert "metadata:" not in res.content[0].text.lower()


@pytest.mark.asyncio
async def test_graph_query_include_metadata_and_key_filter(built_artifact: Path):
    app = _make_app(built_artifact)
    res = await app.call_tool("graph_query", {"limit": 10, "include_metadata": True})
    assert not res.is_error
    nodes = res.structured_content["graph"]["nodes"]
    with_meta = [n for n in nodes if n["metadata"]]
    assert with_meta, "expected metadata-bearing nodes in fixture"
    for node in with_meta:
        metadata = node["metadata"]
        assert list(metadata.keys()) == sorted(metadata.keys())
        # fixture metadata should contain at least category/scope/rules/language
        assert any(k.startswith("bsg.") for k in metadata)

    res_filtered = await app.call_tool(
        "graph_query",
        {"limit": 10, "include_metadata": True, "metadata_keys": ["bsg.category"]},
    )
    assert not res_filtered.is_error
    for node in res_filtered.structured_content["graph"]["nodes"]:
        assert set(node["metadata"].keys()) <= {"bsg.category"}
    with_cat = [n for n in res_filtered.structured_content["graph"]["nodes"] if n["metadata"]]
    assert with_cat
    assert with_cat[0]["metadata"]["bsg.category"] in {"SOURCE", "TEST", "DOC", "CONFIG", "INFRA", "VENDOR"}

    # metadata in markdown when enabled
    assert "metadata:" in res.content[0].text.lower() or "metadata:" in res_filtered.content[0].text.lower()


@pytest.mark.asyncio
async def test_get_entity_include_metadata(built_artifact: Path):
    app = _make_app(built_artifact)
    entity_id, _ = _pick_entity(built_artifact)

    default = await app.call_tool("get_entity", {"entity_id": entity_id})
    assert not default.is_error
    assert default.structured_content["graph"]["nodes"][0]["metadata"] == {}

    res = await app.call_tool(
        "get_entity",
        {"entity_id": entity_id, "include_metadata": True, "metadata_keys": ["bsg.category"]},
    )
    assert not res.is_error
    meta = res.structured_content["graph"]["nodes"][0]["metadata"]
    assert set(meta.keys()) <= {"bsg.category"}
    assert meta.get("bsg.category") in {"SOURCE", "TEST", "DOC", "CONFIG", "INFRA", "VENDOR"}


@pytest.mark.asyncio
async def test_get_file_graph_include_metadata(built_artifact: Path):
    app = _make_app(built_artifact)
    default = await app.call_tool("get_file_graph", {"file_path": "main.py"})
    assert not default.is_error
    assert all(n["metadata"] == {} for n in default.structured_content["graph"]["nodes"])

    res = await app.call_tool(
        "get_file_graph",
        {"file_path": "main.py", "include_metadata": True},
    )
    assert not res.is_error
    nodes = res.structured_content["graph"]["nodes"]
    assert nodes
    assert any(n["metadata"] for n in nodes)
    for node in nodes:
        assert list(node["metadata"].keys()) == sorted(node["metadata"].keys())


@pytest.mark.asyncio
async def test_search_entities_include_metadata(built_artifact: Path):
    app = _make_app(built_artifact)
    default = await app.call_tool("search_entities", {"query": "helper"})
    assert not default.is_error
    assert default.structured_content["results"]
    for result in default.structured_content["results"]:
        assert "metadata" not in result

    res = await app.call_tool(
        "search_entities",
        {"query": "helper", "include_metadata": True, "metadata_keys": ["bsg.category"]},
    )
    assert not res.is_error
    results = res.structured_content["results"]
    assert any(r.get("metadata") for r in results)
    for result in results:
        assert set(result.get("metadata", {}).keys()) <= {"bsg.category"}


@pytest.mark.asyncio
async def test_trace_path_include_metadata(built_artifact: Path):
    app = _make_app(built_artifact)
    entity_id, _ = _pick_entity(built_artifact)
    args = {
        "source_entity_id": entity_id,
        "target_entity_id": entity_id,
        "include_metadata": True,
        "metadata_keys": ["bsg.category"],
    }
    res = await app.call_tool("trace_path", args)
    assert not res.is_error
    path = res.structured_content["path"]
    assert path
    assert "metadata" in path[0]
    assert set(path[0]["metadata"].keys()) <= {"bsg.category"}

    default = await app.call_tool(
        "trace_path",
        {"source_entity_id": entity_id, "target_entity_id": entity_id},
    )
    assert not default.is_error
    assert "metadata" not in default.structured_content["path"][0]


def test_build_node_dict_truncation_and_malformed_metadata():
    long_value = "x" * 3000
    row = {
        "entity_id": "e1",
        "entity_type": "FUNCTION",
        "name": "f",
        "metadata_json": json.dumps({"bsg.category": "SOURCE", "bsg.long": long_value, "bsg.tag": "t"}),
    }
    node = build_node_dict(row, include_metadata=True, max_metadata_value_chars=2000)
    assert node["metadata"]["bsg.category"] == "SOURCE"
    assert node["metadata"]["bsg.tag"] == "t"
    assert node["metadata"]["bsg.long"] == "x" * 2000 + "…[truncated]"
    assert node["metadata_truncated"] == ["bsg.long"]

    short = build_node_dict(row, include_metadata=True, max_metadata_value_chars=5000)
    assert "metadata_truncated" not in short

    bad = build_node_dict({**row, "metadata_json": "{not-json"}, include_metadata=True)
    assert bad["metadata"] == {}
    assert "metadata_truncated" not in bad

    default = build_node_dict(row)
    assert default["metadata"] == {}
    assert "metadata_truncated" not in default


def test_validate_metadata_keys_rejects_non_strings():
    assert validate_metadata_keys(None) is None
    assert validate_metadata_keys(["bsg.category"]) == ["bsg.category"]
    with pytest.raises(ValueError):
        validate_metadata_keys(["ok", 1])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        validate_metadata_keys("not-a-list")  # type: ignore[arg-type]


def test_output_schemas_include_metadata_fields():
    assert "metadata_truncated" in _NODE_OUTPUT_SCHEMA["properties"]
    path_props = TRACE_PATH_OUTPUT_SCHEMA["properties"]["path"]["items"]["properties"]
    assert "metadata" in path_props
    assert "metadata_truncated" in path_props
