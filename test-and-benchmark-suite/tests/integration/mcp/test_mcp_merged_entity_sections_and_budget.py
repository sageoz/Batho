"""Integration coverage for entity source caps, sections, budget, and stubs."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from tests.integration.mcp.test_mcp_merged_admin_and_views import _app


def _main_function_id(repo: Path) -> str:
    reader = BathoBundleReader(repo / ".batho" / "artifact")
    for row in reader.read_table("agent_views").to_pylist():
        eid = str(row.get("entity_id") or "")
        if (
            row.get("name") == "main"
            and row.get("entity_type") == "FUNCTION"
            and not eid.startswith("unresolved:")
        ):
            return eid
    raise AssertionError("no main function entity")


def _stub_id(repo: Path) -> str:
    reader = BathoBundleReader(repo / ".batho" / "artifact")
    for row in reader.read_table("agent_views").to_pylist():
        eid = str(row.get("entity_id") or "")
        if eid.startswith("unresolved:"):
            return eid
    raise AssertionError("no unresolved stub in artifact")


@pytest.mark.asyncio
async def test_entity_source_cap_metadata_filter_and_relations(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    res = await app.call_tool(
        "batho_entity",
        {
            "repo": "sample",
            "entity_id": _main_function_id(built_artifact),
            "include_source": True,
            "max_source_chars": 12,
            "metadata_keys": ["bsg.category"],
            "relation_direction": "outgoing",
            "relation_types": ["CALLS"],
            "include_community": False,
        },
    )
    assert not res.is_error, res.content
    sc = res.structured_content
    assert sc["node"]["source"]["truncated"] is True
    assert sc["node"]["source"]["original_chars"] > 12
    assert "Source truncated from" in res.content[0].text
    assert sc["community"] is None
    assert all(e["relation_type"] == "CALLS" for e in sc["edges"])
    assert any(e["source"] == _main_function_id(built_artifact) for e in sc["edges"])

    no_meta = await app.call_tool(
        "batho_entity",
        {
            "repo": "sample",
            "name": "App",
            "include_metadata": False,
            "include_relations": False,
            "include_community": False,
            "response_format": "concise",
        },
    )
    assert not no_meta.is_error
    assert not no_meta.structured_content["node"].get("metadata")
    assert not no_meta.structured_content["node"].get("source")
    assert no_meta.structured_content["edges"] == []

    budget = await app.call_tool(
        "batho_entity",
        {"repo": "sample", "name": "App", "max_tokens": 1},
    )
    assert not budget.is_error
    assert budget.structured_content["meta"].get("truncated") is True


@pytest.mark.asyncio
async def test_entity_history_delta_and_unresolved_source(
    patched_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, patched_artifact)
    res = await app.call_tool(
        "batho_entity",
        {
            "repo": "sample",
            "name": "new_function",
            "include_history": True,
            "include_delta": True,
        },
    )
    assert not res.is_error, res.content
    sc = res.structured_content
    assert sc["history"]
    assert sc["delta"]
    assert "### History" in res.content[0].text
    assert "### Delta" in res.content[0].text

    stub = _stub_id(patched_artifact)
    stub_res = await app.call_tool(
        "batho_entity",
        {"repo": "sample", "entity_id": stub, "include_source": True},
    )
    assert not stub_res.is_error, stub_res.content
    assert "### Source" in stub_res.content[0].text
