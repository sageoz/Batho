"""Tests for PR-2 (task-39): get_entity(include_source=true) source return fix."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.mcp.graph_builder import build_source_dict, select_storage_row
from batho.mcp.server import create_app
from batho.mcp._support import reader_for_root as _get_reader, NODE_OUTPUT_SCHEMA as _NODE_OUTPUT_SCHEMA


def _make_app(built_artifact: Path):
    return create_app(root=str(built_artifact), disabled_tools=set())


def _pick_source_entity(built_artifact: Path) -> tuple[str, dict]:
    reader = _get_reader(str(built_artifact))
    agent = reader._get_table("agent_views").to_pylist()
    storage = reader._get_table("storage_views").to_pylist()
    by_entity = {r.get("entity_id", ""): r for r in storage if r.get("entity_id")}
    for row in agent:
        eid = row.get("entity_id", "")
        if eid in by_entity and not eid.startswith("unresolved:"):
            return eid, by_entity[eid]
    raise AssertionError("no entity with storage row in fixture")


def _pick_entity_without_storage(built_artifact: Path) -> str:
    reader = _get_reader(str(built_artifact))
    agent = reader._get_table("agent_views").to_pylist()
    storage_ids = {
        r.get("entity_id", "") for r in reader._get_table("storage_views").to_pylist()
    }
    for row in agent:
        eid = row.get("entity_id", "")
        if eid and eid not in storage_ids:
            return eid
    raise AssertionError("no entity without storage row in fixture")


@pytest.mark.asyncio
async def test_get_entity_include_source_false_omits_source(built_artifact: Path):
    app = _make_app(built_artifact)
    eid, _ = _pick_source_entity(built_artifact)
    res = await app.call_tool("get_entity", {"entity_id": eid})
    assert not res.is_error
    node = res.structured_content["graph"]["nodes"][0]
    assert "source" not in node
    assert "```" not in res.content[0].text


@pytest.mark.asyncio
async def test_get_entity_include_source_returns_exact_content(built_artifact: Path):
    app = _make_app(built_artifact)
    eid, storage_row = _pick_source_entity(built_artifact)
    res = await app.call_tool("get_entity", {"entity_id": eid, "include_source": True})
    assert not res.is_error
    node = res.structured_content["graph"]["nodes"][0]
    source = node["source"]
    assert source is not None
    expected_raw = storage_row.get("raw_content") or ""
    assert source["raw_content"] == expected_raw
    assert source["original_chars"] == len(expected_raw)
    assert source["truncated"] is False
    assert source["raw_bytes"] == storage_row.get("raw_bytes")
    assert source["ast_node_type"] == storage_row.get("ast_node_type")
    assert source["parent_id"] == storage_row.get("parent_id")
    assert source["start_byte"] == storage_row.get("start_byte")
    assert source["end_byte"] == storage_row.get("end_byte")
    # markdown renders a fenced code block with the content
    assert "```" in res.content[0].text
    if expected_raw.strip():
        first_line = expected_raw.splitlines()[0]
        assert first_line in res.content[0].text


@pytest.mark.asyncio
async def test_get_entity_source_truncation(built_artifact: Path):
    app = _make_app(built_artifact)
    eid, storage_row = _pick_source_entity(built_artifact)
    original = storage_row.get("raw_content") or ""
    assert len(original) > 5
    res = await app.call_tool(
        "get_entity",
        {"entity_id": eid, "include_source": True, "max_source_chars": 5},
    )
    assert not res.is_error
    source = res.structured_content["graph"]["nodes"][0]["source"]
    assert source["raw_content"] == original[:5]
    assert source["truncated"] is True
    assert source["original_chars"] == len(original)
    assert "source truncated from" in res.content[0].text


@pytest.mark.asyncio
async def test_get_entity_include_source_missing_row_returns_null(built_artifact: Path):
    app = _make_app(built_artifact)
    eid = _pick_entity_without_storage(built_artifact)
    res = await app.call_tool("get_entity", {"entity_id": eid, "include_source": True})
    assert not res.is_error
    node = res.structured_content["graph"]["nodes"][0]
    assert "source" in node
    assert node["source"] is None


@pytest.mark.asyncio
async def test_get_entity_max_source_chars_validation(built_artifact: Path):
    app = _make_app(built_artifact)
    eid, _ = _pick_source_entity(built_artifact)
    res = await app.call_tool(
        "get_entity", {"entity_id": eid, "include_source": True, "max_source_chars": -1}
    )
    assert res.is_error
    assert res.structured_content["error_type"] == "client_error"


def test_select_storage_row_and_build_source_dict():
    rows = [
        {"entity_id": "e", "start_byte": 50, "end_byte": 60, "raw_content": "b"},
        {"entity_id": "e", "start_byte": 10, "end_byte": 30, "raw_content": "a"},
        {"entity_id": "e", "start_byte": 10, "end_byte": 20, "raw_content": "c"},
    ]
    picked = select_storage_row(rows)
    assert picked is not None
    assert picked["raw_content"] == "c"
    assert select_storage_row([]) is None
    assert select_storage_row(None) is None

    source = build_source_dict(
        {
            "raw_content": "abcdef",
            "raw_bytes": 6,
            "leading_ws": "",
            "trailing_ws": "",
            "ast_node_type": "function_definition",
            "parent_id": "p",
            "start_byte": 0,
            "end_byte": 6,
        },
        max_source_chars=4,
    )
    assert source["raw_content"] == "abcd"
    assert source["original_chars"] == 6
    assert source["truncated"] is True


def test_source_schema_present():
    source_schema = _NODE_OUTPUT_SCHEMA["properties"]["source"]
    assert source_schema["type"] == ["object", "null"]
    for key in ("raw_content", "original_chars", "truncated", "start_byte", "end_byte"):
        assert key in source_schema["properties"]
