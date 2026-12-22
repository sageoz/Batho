"""batho_impact scope kinds, traversal filters, formats, and error contracts.

Exercises the merged blast-radius tool for entity and file scopes across
direction / max_depth / relation_types / symbol_roles / confidence_threshold
filters, response formats, and argument validation.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from tests.integration.mcp.test_mcp_merged_admin_and_views import _app
from tests.integration.mcp.test_mcp_merged_context_scopes import _entity_id






@pytest.mark.asyncio
async def test_entity_scope_incoming_impact(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    helper_id = _entity_id(built_artifact, "helper")
    res = await app.call_tool(
        "batho_impact",
        {"repo": "sample", "scope": {"kind": "entity", "value": helper_id}},
    )
    assert not res.is_error, res.content
    sc = res.structured_content
    assert sc["scope"]["kind"] == "entity"
    assert sc["scope"]["resolved_entity_id"] == helper_id
    assert "affected_entities" in sc
    assert "affected_files" in sc
    assert "affected_communities" in sc
    assert "relation_counts" in sc
    assert "risk_hints" in sc
    assert sc["meta"]["pagination"]["total"] == len(sc["affected_entities"])
    assert any(e["name"].startswith("main") for e in sc["affected_entities"])


@pytest.mark.asyncio
async def test_entity_scope_outgoing_and_both(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    main_id = _entity_id(built_artifact, "main")
    outgoing = await app.call_tool(
        "batho_impact",
        {
            "repo": "sample",
            "scope": {"kind": "entity", "value": main_id},
            "direction": "outgoing",
        },
    )
    assert not outgoing.is_error, outgoing.content
    both = await app.call_tool(
        "batho_impact",
        {
            "repo": "sample",
            "scope": {"kind": "entity", "value": main_id},
            "direction": "both",
        },
    )
    assert not both.is_error, both.content
    assert outgoing.structured_content["affected_entities"]
    assert both.structured_content["affected_entities"]


@pytest.mark.asyncio
async def test_file_scope_impact(built_artifact: Path, tmp_path: Path) -> None:
    app = _app(tmp_path, built_artifact)
    res = await app.call_tool(
        "batho_impact",
        {"repo": "sample", "scope": {"kind": "file", "value": "utils.py"}},
    )
    assert not res.is_error, res.content
    sc = res.structured_content
    assert sc["scope"]["kind"] == "file"
    assert sc["scope"]["value"] == "utils.py"


@pytest.mark.asyncio
async def test_traversal_filters_and_response_format(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    main_id = _entity_id(built_artifact, "main")
    detailed = await app.call_tool(
        "batho_impact",
        {
            "repo": "sample",
            "scope": {"kind": "entity", "value": main_id},
            "direction": "both",
            "max_depth": 4,
            "relation_types": ["CALLS"],
            "symbol_roles": ["WriteAccess"],
            "confidence_threshold": 0.0,
            "limit": 5,
            "include_communities": False,
            "response_format": "detailed",
        },
    )
    assert not detailed.is_error, detailed.content
    sc = detailed.structured_content
    assert sc["meta"]["pagination"]["limit"] == 5
    assert len(sc["affected_entities"]) <= 5
    assert sc["affected_communities"] == []

    concise = await app.call_tool(
        "batho_impact",
        {
            "repo": "sample",
            "scope": {"kind": "entity", "value": main_id},
            "direction": "both",
            "max_depth": 1,
            "relation_types": ["CALLED_BY"],
            "limit": 500,
        },
    )
    assert not concise.is_error, concise.content


@pytest.mark.asyncio
async def test_invalid_arguments_are_client_errors(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    main_id = _entity_id(built_artifact, "main")
    cases: list[tuple[dict[str, Any], str]] = [
        ({"scope": {"kind": "nope", "value": "x"}}, "Invalid scope.kind"),
        ({"scope": {"kind": "entity", "value": "  "}}, "non-empty string"),
        (
            {"scope": {"kind": "entity", "value": main_id}, "direction": "sideways"},
            "Invalid direction",
        ),
        (
            {
                "scope": {"kind": "entity", "value": main_id},
                "response_format": "fancy",
            },
            "Invalid response_format",
        ),
        (
            {"scope": {"kind": "entity", "value": main_id}, "max_tokens": 0},
            "max_tokens must be a positive integer",
        ),
        (
            {
                "scope": {"kind": "entity", "value": main_id},
                "confidence_threshold": 2.0,
            },
            "confidence_threshold must be between 0.0 and 1.0",
        ),
        (
            {
                "scope": {"kind": "entity", "value": main_id},
                "relation_types": ["NOT_A_RELATION"],
            },
            "traversable",
        ),
        (
            {
                "scope": {"kind": "entity", "value": main_id},
                "symbol_roles": ["NotARole"],
            },
            "Invalid symbol_roles",
        ),
        (
            {"scope": {"kind": "entity", "value": "missing-entity"}},
            "ENTITY_NOT_FOUND",
        ),
        ({"scope": {"kind": "file", "value": "nope.py"}}, "FILE_NOT_FOUND"),
    ]
    for kwargs, expected in cases:
        res = await app.call_tool("batho_impact", {"repo": "sample", **kwargs})
        assert res.is_error, f"expected error for {kwargs}"
        message = str(res.structured_content.get("message", ""))
        assert expected in message, f"{kwargs}: {message!r}"
