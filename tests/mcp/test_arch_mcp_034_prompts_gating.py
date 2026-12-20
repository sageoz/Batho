"""ARCH-MCP-034: prompts are gated consistently with registered tools."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.mcp.server import create_app


@pytest.mark.asyncio
async def test_arch_mcp_034_prompts_respect_tool_gating(tmp_path: Path) -> None:
    app = create_app(
        registry_path=tmp_path / "repos.json",
        enabled_tools={"batho_status"},
        sessions_config={"store_path": str(tmp_path / "sessions.db")},
    )
    tools = {t.name for t in await app.list_tools()}
    assert tools == {"batho_status"}
    prompts = await app.list_prompts()
    assert prompts == [], [p.name for p in prompts]


@pytest.mark.asyncio
async def test_arch_mcp_034_partial_tool_allowlist_filters_prompts(tmp_path: Path) -> None:
    app = create_app(
        registry_path=tmp_path / "repos.json",
        enabled_tools={"batho_status", "get_delta", "get_entity", "graph_overview"},
        sessions_config={"store_path": str(tmp_path / "sessions.db")},
    )
    prompts = {p.name for p in await app.list_prompts()}
    # review_changes requires get_delta/get_entity/graph_overview -> allowed
    assert "review_changes" in prompts
    # explore_codebase requires list_repos/graph_query/get_file_graph -> excluded
    assert "explore_codebase" not in prompts
