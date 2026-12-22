"""tests/integration/mcp/test_mcp_merged_metadata_samples_deterministic_entity_id_asc.py — behaviour-split from tests/integration/mcp/test_mcp_merged_metadata.py."""

from __future__ import annotations

import asyncio

import hashlib

import json

from pathlib import Path

from typing import Any

import pyarrow as pa

import pytest

from fastmcp import FastMCP

from fastmcp.exceptions import ValidationError as FastMCPValidationError

from jsonschema import Draft202012Validator

from batho.mcp._support import reader_for_root as _get_reader

from batho.mcp.merged import MergedToolContext

from batho.mcp.merged import metadata as metadata_module

from batho.mcp.server import create_app

from batho.orchestrator.build import BuildOptions, run_build
from tests.integration.mcp.test_mcp_merged_metadata import _by_key
from tests.integration.mcp.test_mcp_merged_metadata import _catalog
from tests.integration.mcp.test_mcp_merged_metadata import _make_app
from tests.integration.mcp.test_mcp_merged_metadata import _synthetic_table
from tests.integration.mcp.test_mcp_merged_metadata import sample_artifact
from tests.integration.mcp.test_mcp_merged_metadata import synthetic_env







@pytest.mark.asyncio
async def test_samples_deterministic_entity_id_asc(synthetic_env):
    app, _root = synthetic_env
    kwargs = {"samples": 2}
    r1 = await app.call_tool("batho_metadata", kwargs)
    r2 = await app.call_tool("batho_metadata", kwargs)
    assert r1.structured_content == r2.structured_content

    catalog = _by_key(r1.structured_content)
    language = catalog["bsg.language"]
    assert [s["entity_id"] for s in language["samples"]] == [
        "e1",
        "e2",
        "e3",
        "e4",
    ][:2]
    usn = catalog["bsg.usn"]
    assert [s["entity_id"] for s in usn["samples"]] == ["e1", "e2"]
    assert set(language["samples"][0]) == {
        "entity_id",
        "name",
        "entity_type",
        "file",
        "start_line",
        "end_line",
        "value",
    }

    grouped = await _catalog(app, group_by="type", samples=2)
    for group in grouped["groups"]:
        ids = [sample["entity_id"] for sample in group["samples"]]
        assert ids == sorted(ids)
        assert len(ids) <= min(2, group["count"])
        assert set(group["samples"][0]) == {
            "entity_id",
            "name",
            "entity_type",
            "file",
            "start_line",
            "end_line",
        }


@pytest.mark.asyncio
async def test_key_catalog_pagination_and_limit_cap(synthetic_env):
    app, _root = synthetic_env
    sc = await _catalog(app, limit=2, offset=1)
    assert [e["key"] for e in sc["key_catalog"]] == [
        "bsg.domain",
        "bsg.language",
    ]
    assert sc["meta"]["pagination"] == {
        "limit": 2,
        "offset": 1,
        "total": 7,
        "next_offset": 3,
        "truncated": True,
    }

    last = await _catalog(app, limit=2, offset=6)
    assert [e["key"] for e in last["key_catalog"]] == ["custom.num"]
    assert last["meta"]["pagination"] == {
        "limit": 2,
        "offset": 6,
        "total": 7,
        "next_offset": None,
        "truncated": False,
    }

    beyond = await _catalog(app, limit=2, offset=50)
    assert beyond["key_catalog"] == []
    assert beyond["meta"]["pagination"]["truncated"] is False

    capped = await _catalog(app, limit=5000)
    assert capped["meta"]["pagination"]["limit"] == 1000
    assert len(capped["key_catalog"]) == 7


@pytest.mark.asyncio
async def test_key_top_values_zero_omits_and_value_validation(synthetic_env):
    app, _root = synthetic_env
    sc = await _catalog(app, key_top_values=0)
    for entry in sc["key_catalog"]:
        assert "top_values" not in entry

    sc_top = await _catalog(app, key_top_values=1)
    for entry in sc_top["key_catalog"]:
        assert len(entry["top_values"]) <= 1

    for bad in (-1, 21):
        res = await app.call_tool("batho_metadata", {"key_top_values": bad})
        assert res.is_error
        assert res.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_input_validation(synthetic_env):
    app, _root = synthetic_env
    bad_kwargs_list = [
        {"samples": -1},
        {"samples": 26},
        {"limit": 0},
        {"offset": -1},
        {"group_by": ""},
        {"group_by": "bogus"},
        {"group_by": ["type", "bogus"]},
        {"group_by": ["type"] * 7},
        {"group_by": "metadata:"},
    ]
    for kwargs in bad_kwargs_list:
        res = await app.call_tool("batho_metadata", kwargs)
        assert res.is_error, kwargs
        assert res.structured_content["error_type"] == "client_error"
        assert res.structured_content["retryable"] is False

    with pytest.raises(FastMCPValidationError):
        await app.call_tool("batho_metadata", {"samples": "not-an-int"})
    with pytest.raises(FastMCPValidationError):
        await app.call_tool("batho_metadata", {"limit": "many"})


@pytest.mark.asyncio
async def test_schema_title_meta_annotations_and_validation(synthetic_env):
    app, _root = synthetic_env
    tools = await app.list_tools()
    tool_map = {tool.name: tool for tool in tools}
    assert "batho_metadata" in tool_map
    tool = tool_map["batho_metadata"]
    assert isinstance(tool.title, str) and tool.title.strip()
    assert tool.meta["batho.toolset"] == "refinement"
    assert tool.meta["batho.read_only"] is True
    assert tool.meta["batho.output_schema"] is True
    annotations = tool.annotations
    assert annotations.readOnlyHint is True
    assert annotations.destructiveHint is False
    assert annotations.openWorldHint is False
    assert annotations.idempotentHint is True
    assert metadata_module.TOOL_NAMES == ("batho_metadata",)

    schema = tool.output_schema
    assert schema.get("x-batho-schema-version") == 1
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    catalog_props = schema["anyOf"][0]["properties"]["key_catalog"]["items"]["properties"]
    for value_schema in (
        catalog_props["top_values"]["items"]["properties"]["value"],
        catalog_props["samples"]["items"]["properties"]["value"],
    ):
        assert value_schema.get("type") is None
        assert [branch["type"] for branch in value_schema["anyOf"]] == [
            "string",
            "number",
            "boolean",
            "null",
            "array",
            "object",
        ]
        assert [
            branch["type"] for branch in value_schema["anyOf"][4]["items"]["anyOf"]
        ] == ["string", "number", "boolean", "null", "object"]

    payloads = [
        await _catalog(app),
        await _catalog(app, samples=2),
        await _catalog(app, key_top_values=0),
        await _catalog(app, group_by="type", samples=1),
        await _catalog(app, group_by=["type", "dir"], limit=1),
        await _catalog(
            app,
            include_quarantined=True,
            metadata_filters=[{"key": "bsg.noise", "op": "exists"}],
        ),
    ]
    for payload in payloads:
        errors = sorted(validator.iter_errors(payload), key=lambda err: list(err.path))
        assert not errors, "\n".join(
            f"{list(err.path)}: {err.message}" for err in errors
        )

    err_res = await app.call_tool("batho_metadata", {"samples": 99})
    assert err_res.is_error
    errors = list(validator.iter_errors(err_res.structured_content))
    assert not errors


@pytest.mark.asyncio
async def test_real_built_fixture_catalog_matches_rows(sample_artifact):
    app = _make_app(sample_artifact, profile="harness")
    res = await app.call_tool("batho_metadata", {"repo": None, "samples": 2})
    assert not res.is_error
    payload = res.structured_content
    reader = _get_reader(str(sample_artifact))
    rows = reader._get_table("agent_views").to_pylist()
    assert payload["rows_total"] == len(rows)
    assert payload["key_catalog"]
    keys = [entry["key"] for entry in payload["key_catalog"]]
    bsg_keys = [key for key in keys if key.startswith("bsg.")]
    other_keys = [key for key in keys if not key.startswith("bsg.")]
    assert keys == bsg_keys + other_keys
    assert bsg_keys == sorted(bsg_keys)
    assert other_keys == sorted(other_keys)
    for entry in payload["key_catalog"]:
        assert entry["value_type"] in {"string", "list", "bool", "number", "mixed"}
        assert entry["coverage_pct"] == (
            round(entry["count"] / payload["rows_scanned"] * 100, 1)
            if payload["rows_scanned"]
            else 0.0
        )
        ids = [sample["entity_id"] for sample in entry.get("samples", [])]
        assert ids == sorted(ids)


@pytest.mark.asyncio
async def test_no_writes_to_artifact(synthetic_env):
    app, root = synthetic_env

    def snapshot() -> dict[str, tuple[int, int, str]]:
        out: dict[str, tuple[int, int, str]] = {}
        batho_dir = root / ".batho"
        for path in sorted(batho_dir.rglob("*")):
            if path.is_file():
                stat = path.stat()
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                out[str(path.relative_to(root))] = (
                    stat.st_size,
                    stat.st_mtime_ns,
                    digest,
                )
        return out

    before = snapshot()
    await _catalog(
        app,
        keys=["bsg.category", "bsg.usn"],
        group_by=["type", "dir"],
        metadata_filters=[{"key": "bsg.category", "op": "exists"}],
        samples=2,
        include_quarantined=True,
        limit=2,
        offset=0,
        key_top_values=5,
    )
    after = snapshot()
    assert after == before


def test_profile_registration_and_default_exclusion(sample_artifact):
    names = {
        tool.name
        for tool in asyncio.run(
            _make_app(sample_artifact, profile="harness").list_tools()
        )
    }
    assert "batho_metadata" in names

    app = FastMCP("gated")
    ctx = MergedToolContext(
        profile="harness",
        allowed_names=frozenset(),
        app=app,
    )
    metadata_module.register(app, ctx)
    assert asyncio.run(app.list_tools()) == []
