"""batho_context scope kinds, flags, pagination, and error contracts.

Exercises the merged evidence-bundle tool across every scope kind
(entity / file / community / query), the include_* flags, depth,
token budget, offset continuation, artifact-generation pinning, and
argument validation.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from tests.integration.mcp.test_mcp_merged_admin_and_views import _app




def _entity_id(repo: Path, prefix: str) -> str:
    reader = BathoBundleReader(repo / ".batho" / "artifact")
    rows = reader._get_table("agent_views").to_pylist()
    for row in rows:
        eid = str(row.get("entity_id") or "")
        if eid.startswith("unresolved:"):
            continue
        if str(row.get("name") or "").startswith(prefix):
            return eid
    raise AssertionError(f"no entity named {prefix}")


@pytest.mark.asyncio
async def test_entity_scope_with_flags_and_depth(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    eid = _entity_id(built_artifact, "main")
    res = await app.call_tool(
        "batho_context",
        {
            "repo": "sample",
            "scope": {"kind": "entity", "value": eid},
            "depth": 1,
            "include_source": True,
            "include_metadata": True,
            "include_relations": True,
            "include_community": True,
        },
    )
    assert not res.is_error, res.content
    sc = res.structured_content
    assert sc["scope"]["kind"] == "entity"
    assert sc["scope"]["resolved"] == eid
    kinds = {item["kind"] for item in sc["evidence"]}
    assert "entity" in kinds
    assert "source" in kinds
    assert "relation" in kinds
    assert sc["ordering_digest"]
    assert sc["meta"]["total_evidence"] == len(sc["evidence"])
    assert sc["meta"]["returned_evidence"] == len(sc["evidence"])
    assert sc["meta"]["truncated"] is False
    assert sc["next_offset"] is None


@pytest.mark.asyncio
async def test_entity_scope_minimal_flags(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    eid = _entity_id(built_artifact, "main")
    res = await app.call_tool(
        "batho_context",
        {
            "repo": "sample",
            "scope": {"kind": "entity", "value": eid},
            "depth": 0,
            "include_source": False,
            "include_metadata": False,
            "include_relations": False,
            "include_community": False,
        },
    )
    assert not res.is_error, res.content
    sc = res.structured_content
    kinds = {item["kind"] for item in sc["evidence"]}
    assert kinds == {"entity"}
    assert len(sc["evidence"]) == 1


@pytest.mark.asyncio
async def test_file_scope_returns_file_row_and_entities(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    res = await app.call_tool(
        "batho_context",
        {"repo": "sample", "scope": {"kind": "file", "value": "main.py"}},
    )
    assert not res.is_error, res.content
    sc = res.structured_content
    assert sc["scope"]["resolved"] == "main.py"
    kinds = [item["kind"] for item in sc["evidence"]]
    assert "entity" in kinds
    assert "file" in kinds
    file_items = [item for item in sc["evidence"] if item["kind"] == "file"]
    assert file_items[0]["data"]["file_path"] == "main.py"
    assert file_items[0]["data"]["entity_count"] >= 1
    assert "connectivity" in file_items[0]["data"]


@pytest.mark.asyncio
async def test_community_scope_returns_members(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    res = await app.call_tool(
        "batho_context",
        {"repo": "sample", "scope": {"kind": "community", "value": 1}},
    )
    assert not res.is_error, res.content
    sc = res.structured_content
    assert sc["scope"]["resolved"] == 1
    community_items = [i for i in sc["evidence"] if i["kind"] == "community"]
    assert community_items, "community evidence missing"
    assert community_items[0]["data"]["community_id"] == 1
    assert any(i["kind"] == "entity" for i in sc["evidence"])


@pytest.mark.asyncio
async def test_query_scope_ranks_matching_entities(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    res = await app.call_tool(
        "batho_context",
        {"repo": "sample", "scope": {"kind": "query", "value": "helper"}},
    )
    assert not res.is_error, res.content
    sc = res.structured_content
    assert sc["scope"]["resolved"] == "helper"
    assert sc["evidence"]
    assert all(item["kind"] == "entity" for item in sc["evidence"])


@pytest.mark.asyncio
async def test_token_budget_truncates_and_offsets_continue(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    eid = _entity_id(built_artifact, "main")
    first = await app.call_tool(
        "batho_context",
        {
            "repo": "sample",
            "scope": {"kind": "entity", "value": eid},
            "token_budget": 256,
            "include_source": True,
        },
    )
    assert not first.is_error, first.content
    sc = first.structured_content
    assert sc["truncated"] is True
    assert sc["next_offset"] is not None
    assert sc["next_offset"] > 0
    assert sc["meta"]["truncated"] is True

    second = await app.call_tool(
        "batho_context",
        {
            "repo": "sample",
            "scope": {"kind": "entity", "value": eid},
            "token_budget": 50000,
            "offset": sc["next_offset"],
        },
    )
    assert not second.is_error, second.content
    sc2 = second.structured_content
    assert sc2["meta"]["offset"] == sc["next_offset"]
    assert sc2["ordering_digest"] == sc["ordering_digest"]


@pytest.mark.asyncio
async def test_artifact_generation_mismatch_is_stale(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    eid = _entity_id(built_artifact, "main")
    res = await app.call_tool(
        "batho_context",
        {
            "repo": "sample",
            "scope": {"kind": "entity", "value": eid},
            "artifact_generation": 999_999,
        },
    )
    assert res.is_error
    assert "STALE_GENERATION" in str(res.structured_content)


@pytest.mark.asyncio
async def test_invalid_scope_and_argument_errors(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    bad_calls: list[tuple[dict[str, Any], str]] = [
        ({"scope": {"kind": "nope", "value": "x"}}, "unknown scope kind"),
        ({"scope": {"kind": "entity", "value": ""}}, "non-empty string"),
        ({"scope": {"kind": "community", "value": None}}, "community id"),
        ({"scope": {"kind": "community", "value": "abc"}}, "not an integer"),
        ({"scope": {"kind": "community", "value": 99999}}, "COMMUNITY_NOT_FOUND"),
        ({"scope": {"kind": "entity", "value": "missing-entity"}}, "ENTITY_NOT_FOUND"),
        ({"scope": {"kind": "file", "value": "nope.py"}}, "FILE_NOT_FOUND"),
        (
            {"scope": {"kind": "query", "value": "x" * 5000}},
            "too long",
        ),
        (
            {"scope": {"kind": "entity", "value": "x"}, "depth": 9},
            "depth must be an integer",
        ),
        (
            {"scope": {"kind": "entity", "value": "x"}, "token_budget": 5},
            "token_budget must be an integer",
        ),
        (
            {"scope": {"kind": "entity", "value": "x"}, "offset": -1},
            "offset must be a non-negative integer",
        ),
        (
            {
                "scope": {"kind": "entity", "value": "x"},
                "metadata_keys": [""],
            },
            "metadata_keys",
        ),
    ]
    for kwargs, expected in bad_calls:
        res = await app.call_tool("batho_context", {"repo": "sample", **kwargs})
        assert res.is_error, f"expected error for {kwargs}"
        message = str(res.structured_content.get("message", ""))
        assert expected in message, f"{kwargs}: {message!r}"
