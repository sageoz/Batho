"""batho_entity lookup modes, optional sections, and error contracts.

Exercises the merged entity-dossier tool: resolution by exact id, unique
name, and name + file scope; ambiguous / not-found payloads; optional
source, metadata, relations, community, history and delta sections; and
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




def _entity_id(repo: Path, name: str) -> str:
    reader = BathoBundleReader(repo / ".batho" / "artifact")
    rows = reader._get_table("agent_views").to_pylist()
    for row in rows:
        eid = str(row.get("entity_id") or "")
        if eid.startswith("unresolved:"):
            continue
        if str(row.get("name") or "") == name:
            return eid
    raise AssertionError(f"no entity named {name}")


@pytest.mark.asyncio
async def test_entity_by_id_with_full_sections(
    patched_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, patched_artifact)
    eid = _entity_id(patched_artifact, "App")
    res = await app.call_tool(
        "batho_entity",
        {
            "repo": "sample",
            "entity_id": eid,
            "include_source": True,
            "include_metadata": True,
            "include_relations": True,
            "include_community": True,
            "include_history": True,
            "include_delta": True,
            "response_format": "detailed",
        },
    )
    assert not res.is_error, res.content
    sc = res.structured_content
    assert sc["node"]["id"] == eid
    assert sc["node"]["type"] == "CLASS"
    assert "source" in sc["node"]
    assert isinstance(sc["edges"], list)
    assert sc["community"] is not None
    assert sc["citations"][0]["entity_id"] == eid
    assert sc["meta"]["edges_total"] >= len(sc["edges"])


@pytest.mark.asyncio
async def test_entity_by_unique_name_and_concise_format(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    res = await app.call_tool(
        "batho_entity",
        {
            "repo": "sample",
            "name": "App",
            "include_source": False,
            "include_relations": False,
            "include_community": False,
            "response_format": "concise",
        },
    )
    assert not res.is_error, res.content
    sc = res.structured_content
    assert sc["node"]["name"] == "App"
    assert sc["edges"] == []
    assert sc["community"] is None
    assert sc["history"] == []
    assert sc["delta"] == []


@pytest.mark.asyncio
async def test_entity_name_with_file_scope_narrows(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    res = await app.call_tool(
        "batho_entity",
        {"repo": "sample", "name": "User", "file_path": "models.py"},
    )
    assert not res.is_error, res.content
    assert res.structured_content["node"]["file"] == "models.py"
    assert res.structured_content["node"]["name"] == "User"


@pytest.mark.asyncio
async def test_entity_ambiguous_and_not_found_payloads(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    ambiguous = await app.call_tool(
        "batho_entity", {"repo": "sample", "name": "main"}
    )
    assert ambiguous.is_error
    details = ambiguous.structured_content["details"]
    assert details["code"] == "AMBIGUOUS_ENTITY"
    assert details["candidates"]

    missing = await app.call_tool(
        "batho_entity", {"repo": "sample", "name": "no-such-symbol"}
    )
    assert missing.is_error
    missing_details = missing.structured_content["details"]
    assert missing_details["code"] == "ENTITY_NOT_FOUND"
    assert "nearest_matches" in missing_details

    missing_id = await app.call_tool(
        "batho_entity", {"repo": "sample", "entity_id": "no-such-id"}
    )
    assert missing_id.is_error
    assert "ENTITY_NOT_FOUND" in str(missing_id.structured_content["message"])


@pytest.mark.asyncio
async def test_entity_argument_validation(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    eid = _entity_id(built_artifact, "App")
    cases: list[tuple[dict[str, Any], str]] = [
        ({}, "Provide exactly one of entity_id or name"),
        (
            {"entity_id": eid, "name": "App"},
            "Provide exactly one of entity_id or name",
        ),
        ({"entity_id": "   "}, "entity_id must be a non-empty string"),
        ({"name": "   "}, "name must be a non-empty string"),
        ({"entity_id": eid, "response_format": "fancy"}, "Invalid response_format"),
        ({"entity_id": eid, "max_source_chars": -1}, "max_source_chars"),
        ({"entity_id": eid, "max_tokens": 0}, "max_tokens must be a positive integer"),
        ({"entity_id": eid, "metadata_keys": [""]}, "metadata_keys"),
        ({"entity_id": eid, "relation_direction": "sideways"}, "Invalid relation_direction"),
        (
            {"entity_id": eid, "relation_types": ["", "CALLS"]},
            "relation_types must contain only non-empty strings",
        ),
    ]
    for kwargs, expected in cases:
        res = await app.call_tool("batho_entity", {"repo": "sample", **kwargs})
        assert res.is_error, f"expected error for {kwargs}"
        message = str(res.structured_content.get("message", ""))
        assert expected in message, f"{kwargs}: {message!r}"
