"""ARCH-MCP-MERGED-012: regex safety in merged query scope (ReDoS guard)."""

from __future__ import annotations

import time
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
async def test_arch_mcp_merged_012_invalid_regex_is_client_error(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    res = await app.call_tool(
        "batho_query", {"repo": "sample", "query": "[unclosed"}
    )
    assert res.is_error
    assert res.structured_content["error_type"] == "client_error"

    bad_name = await app.call_tool(
        "batho_query", {"repo": "sample", "name_pattern": "[unclosed"}
    )
    assert bad_name.is_error
    assert bad_name.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_arch_mcp_merged_012_unsafe_regex_falls_back_to_literal(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    pattern = "((((((((((a+)+)+)+)+)+)+)+)+)+"
    start = time.monotonic()
    res = await app.call_tool(
        "batho_query", {"repo": "sample", "query": pattern, "limit": 5}
    )
    elapsed = time.monotonic() - start
    assert elapsed < 2.0
    assert not res.is_error, res.structured_content
    applied = res.structured_content["meta"].get("applied_filters") or {}
    assert applied.get("regex_fallback") == "literal"
