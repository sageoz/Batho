"""ARCH-MCP-004: legacy retrieval input boundary validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app


def _app(tmp_path: Path, repo: Path):
    cfg = tmp_path / "mcp-repos.json"
    RepoRegistry(config_path=cfg).add("sample", str(repo))
    return create_app(
        registry_path=cfg,
        disabled_tools=set(),
        sessions_config={"store_path": str(tmp_path / "sessions.db")},
    )


async def _expect_client_error(app, tool: str, args: dict) -> None:
    res = await app.call_tool(tool, args)
    assert res.is_error, f"{tool} {args} unexpectedly succeeded"
    sc = res.structured_content or {}
    assert sc.get("error_type") == "client_error", f"{tool} {args}: {sc}"


@pytest.mark.asyncio
async def test_arch_mcp_004_graph_query_boundaries(built_artifact: Path, tmp_path: Path) -> None:
    app = _app(tmp_path, built_artifact)
    bad_cases = [
        {"limit": 0},
        {"limit": -1},
        {"limit": 501},
        {"offset": -1},
        {"max_tokens": 0},
        {"response_format": "bogus"},
        {"name_pattern": "[unclosed"},
        {"file_path": "../escape.py"},
    ]
    for extra in bad_cases:
        await _expect_client_error(app, "graph_query", {"repo": "sample", **extra})
    ok = await app.call_tool("graph_query", {"repo": "sample", "limit": 3})
    assert not ok.is_error


@pytest.mark.asyncio
async def test_arch_mcp_004_overview_and_trace_boundaries(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    for extra in ({"max_tokens": 0}, {"response_format": "bogus"}):
        await _expect_client_error(app, "graph_overview", {"repo": "sample", **extra})
    for extra in (
        {"response_format": "bogus"},
        {"max_depth": 0},
        {"max_depth": 21},
    ):
        await _expect_client_error(
            app,
            "trace_path",
            {
                "repo": "sample",
                "source_entity_id": "main",
                "target_entity_id": "helper",
                **extra,
            },
        )


@pytest.mark.asyncio
async def test_arch_mcp_004_file_and_search_boundaries(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    for tool in ("get_file_graph", "file_connectivity"):
        for extra in ({"response_format": "bogus"}, {"file_path": "../escape.py"}):
            await _expect_client_error(
                app, tool, {"repo": "sample", "file_path": "main.py", **extra}
            )
    for extra in (
        {"response_format": "bogus"},
        {"limit": 0},
        {"limit": -1},
        {"offset": -1},
        {"query": "[unclosed"},
    ):
        await _expect_client_error(
            app, "search_entities", {"repo": "sample", "query": "main", **extra}
        )


@pytest.mark.asyncio
async def test_arch_mcp_004_entity_and_delta_boundaries(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    for extra in ({"response_format": "bogus"}, {"max_source_chars": -1}):
        await _expect_client_error(
            app, "get_entity", {"repo": "sample", "entity_id": "main", **extra}
        )
    for extra in (
        {"response_format": "bogus"},
        {"limit": 0},
        {"limit": -1},
        {"offset": -1},
    ):
        await _expect_client_error(app, "get_delta", {"repo": "sample", **extra})


@pytest.mark.asyncio
async def test_arch_mcp_004_unsafe_regex_falls_back_with_note(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    pattern = "((((((((((a+)+)+)+)+)+)+)+)+)+"
    gq = await app.call_tool(
        "graph_query", {"repo": "sample", "name_pattern": pattern}
    )
    assert not gq.is_error, gq.structured_content
    applied = gq.structured_content["meta"].get("applied_filters") or {}
    assert applied.get("regex_fallback") == "literal"

    se = await app.call_tool(
        "search_entities", {"repo": "sample", "query": pattern}
    )
    assert not se.is_error, se.structured_content
    applied_se = se.structured_content["meta"].get("applied_filters") or {}
    assert applied_se.get("regex_fallback") == "literal"
