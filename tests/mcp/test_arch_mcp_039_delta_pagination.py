"""ARCH-MCP-039: pagination metadata lives in meta.pagination, not delta_stats."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.mcp._support import reader_for_root as _get_reader
from batho.mcp.delta_reader import read_delta, read_delta_page
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app


def test_arch_mcp_039_read_delta_stats_clean(patched_artifact: Path) -> None:
    reader = _get_reader(str(patched_artifact))
    changes, delta_stats, run_info = read_delta(reader, limit=1, offset=0)
    assert run_info is not None
    assert not any(key.startswith("_") for key in delta_stats), delta_stats
    assert len(changes) <= 1

    page = read_delta_page(reader, limit=1, offset=0)
    assert page.pagination is not None
    assert set(page.pagination) >= {"limit", "offset", "total", "next_offset", "truncated"}
    assert page.pagination["limit"] == 1 and page.pagination["offset"] == 0
    assert page.changes == changes
    assert page.delta_stats == delta_stats


@pytest.mark.asyncio
async def test_arch_mcp_039_get_delta_meta_pagination(
    patched_artifact: Path, tmp_path: Path
) -> None:
    cfg = tmp_path / "mcp-repos.json"
    RepoRegistry(config_path=cfg).add("sample", str(patched_artifact))
    app = create_app(
        registry_path=cfg,
        disabled_tools=set(),
        sessions_config={"store_path": str(tmp_path / "sessions.db")},
    )
    res = await app.call_tool("get_delta", {"repo": "sample", "limit": 1, "offset": 0})
    assert not res.is_error, res.structured_content
    sc = res.structured_content
    assert not any(key.startswith("_") for key in sc["delta_stats"]), sc["delta_stats"]
    pg = sc["meta"]["pagination"]
    assert set(pg) >= {"limit", "offset", "total", "next_offset", "truncated"}
    assert pg["limit"] == 1 and pg["offset"] == 0
    assert pg["total"] >= len(sc["changes"])
