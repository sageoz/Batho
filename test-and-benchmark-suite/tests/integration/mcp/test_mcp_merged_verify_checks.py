"""batho_verify citation checks: entities, spans, communities, and errors.

Exercises the merged verification tool against a real artifact: exact id and
name lookups, file scopes, line-span validation, ambiguous and missing
entities, community ids, stale-generation pinning, and argument validation.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from tests.integration.mcp.test_mcp_merged_admin_and_views import _app




def _entity_row(repo: Path, name: str) -> dict[str, Any]:
    reader = BathoBundleReader(repo / ".batho" / "artifact")
    for row in reader._get_table("agent_views").to_pylist():
        eid = str(row.get("entity_id") or "")
        if eid.startswith("unresolved:"):
            continue
        if str(row.get("name") or "") == name:
            return row
    raise AssertionError(f"no entity named {name}")


@pytest.mark.asyncio
async def test_verify_entities_spans_and_communities(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    row = _entity_row(built_artifact, "App")
    eid = str(row["entity_id"])
    res = await app.call_tool(
        "batho_verify",
        {
            "repo": "sample",
            "entities": [
                {"id": eid},
                {"name": "App"},
                {"name": "App", "file": "main.py"},
                {"id": eid, "start_line": 1, "end_line": 99},
                {"id": eid, "start_line": 9999},
                {"name": "main"},
                {"name": "no-such-symbol"},
                {"id": "no-such-id"},
            ],
            "community_ids": [0, 1, 999],
        },
    )
    assert not res.is_error, res.content
    sc = res.structured_content
    results = sc["entity_results"]
    assert [r["status"] for r in results[:4]] == [
        "verified",
        "verified",
        "verified",
        "invalid_span",
    ]
    assert results[4]["status"] == "invalid_span"
    assert results[5]["status"] == "ambiguous"
    assert results[5]["nearest_matches"]
    assert results[6]["status"] == "not_found"
    assert results[6]["nearest_matches"]
    assert results[7]["status"] == "not_found"
    assert results[0]["canonical_entity_id"] == eid
    assert results[0]["file"] == "main.py"
    communities = sc["community_results"]
    assert communities[0]["status"] == "verified"
    assert communities[0]["label"]
    assert communities[2] == {
        "input_index": 2,
        "community_id": 999,
        "status": "not_found",
    }
    assert sc["errors"] == []


@pytest.mark.asyncio
async def test_verify_empty_inputs_and_stale_generation(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    empty = await app.call_tool("batho_verify", {"repo": "sample"})
    assert not empty.is_error, empty.content
    sc_empty = empty.structured_content
    assert sc_empty["entity_results"] == []
    assert sc_empty["community_results"] == []

    stale = await app.call_tool(
        "batho_verify",
        {
            "repo": "sample",
            "entities": [{"name": "App"}],
            "artifact_generation": 424242,
        },
    )
    assert not stale.is_error
    sc_stale = stale.structured_content
    assert any("STALE_GENERATION" in e for e in sc_stale["errors"])
    assert sc_stale["details"]["code"] == "STALE_GENERATION"
    assert all(
        r["status"] == "stale_generation" for r in sc_stale["entity_results"]
    )


@pytest.mark.asyncio
async def test_verify_argument_validation(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    cases: list[tuple[dict[str, Any], str]] = [
        ({"entities": ["App"]}, "entities[0] must be an object"),
        ({"entities": [{}]}, "at least one of 'id' or 'name'"),
        ({"entities": [{"id": ""}]}, "entities[0].id must be a non-empty string"),
        ({"entities": [{"name": ""}]}, "entities[0].name must be a non-empty string"),
        (
            {"entities": [{"name": "App", "file": ""}]},
            "entities[0].file must be a non-empty string",
        ),
        (
            {"entities": [{"name": "App", "start_line": "x"}]},
            "entities[0].start_line must be an integer",
        ),
        ({"community_ids": ["0"]}, "community_ids[0] must be an integer"),
        (
            {"entities": [{"name": "x"}] * 501},
            "at most 500 entries",
        ),
        (
            {"community_ids": list(range(501))},
            "exceeds max_filter_list cap",
        ),
    ]
    for kwargs, expected in cases:
        res = await app.call_tool("batho_verify", {"repo": "sample", **kwargs})
        assert res.is_error, f"expected error for {kwargs}"
        message = str(res.structured_content.get("message", ""))
        assert expected in message, f"{kwargs}: {message!r}"


@pytest.mark.asyncio
async def test_verify_input_schema_declares_item_contracts(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    tools = {tool.name: tool for tool in await app.list_tools()}
    params = tools["batho_verify"].parameters
    entities = params["properties"]["entities"]
    assert [branch["type"] for branch in entities["anyOf"]] == ["array", "null"]
    item = entities["anyOf"][0]["items"]
    assert item["type"] == "object"
    assert item["additionalProperties"] is True
    assert item["properties"]["start_line"] == {"type": "integer"}
    assert item["anyOf"] == [{"required": ["id"]}, {"required": ["name"]}]
    community_ids = params["properties"]["community_ids"]
    assert [branch["type"] for branch in community_ids["anyOf"]] == ["array", "null"]
    assert community_ids["anyOf"][0]["items"] == {"type": "integer"}
