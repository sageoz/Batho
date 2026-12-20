"""ARCH-MCP-MERGED-005: parameter-name / validator parity on the merged surface."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app


def _app(tmp_path: Path, repo: Path, profile: str = "harness"):
    cfg = tmp_path / "mcp-repos.json"
    RepoRegistry(config_path=cfg).add("sample", str(repo))
    return create_app(
        registry_path=cfg,
        profile=profile,
        sessions_config={"store_path": str(tmp_path / "sessions.db")},
    )


@pytest.mark.asyncio
async def test_arch_mcp_merged_005_file_uses_relation_direction(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    tools = {t.name: t for t in await app.list_tools()}
    props = tools["batho_file"].parameters["properties"]
    assert "relation_direction" in props
    assert "direction" not in props

    ok = await app.call_tool(
        "batho_file",
        {"repo": "sample", "file_path": "main.py", "relation_direction": "outgoing"},
    )
    assert not ok.is_error, ok.structured_content

    bad = await app.call_tool(
        "batho_file",
        {"repo": "sample", "file_path": "main.py", "relation_direction": "sideways"},
    )
    assert bad.is_error
    assert bad.structured_content["error_type"] == "client_error"
    assert "relation_direction" in bad.structured_content["message"]


@pytest.mark.asyncio
async def test_arch_mcp_merged_005_inverse_relation_filter_parity(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    forward = await app.call_tool(
        "batho_query",
        {"repo": "sample", "relation_types": ["CALLS"], "limit": 10},
    )
    inverse = await app.call_tool(
        "batho_query",
        {"repo": "sample", "relation_types": ["CALLED_BY"], "limit": 10},
    )
    assert not forward.is_error and not inverse.is_error
    assert inverse.structured_content["meta"]["applied_filters"]["relation_types"] == ["CALLS"]
    assert forward.structured_content["meta"]["applied_filters"]["relation_types"] == ["CALLS"]
