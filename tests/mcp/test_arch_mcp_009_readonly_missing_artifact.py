"""ARCH-MCP-009: MCP read-only tools do not create artifact dirs on unbuilt repos."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app


def _unbuilt_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "unbuilt"
    repo.mkdir()
    (repo / "main.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    return repo


def _missing_artifact_message(text: str) -> bool:
    lower = text.lower()
    return (
        "no batho artifact found" in lower
        or "no artifact bundle found" in lower
        or "no artifact found" in lower
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("search_entities", {"query": "hello"}),
        ("read_artifact_table", {"table": "agent_views"}),
        ("refine_report", {}),
        ("graph_overview", {}),
        ("batho_history", {"file_path": "main.py"}),
    ],
)
async def test_arch_mcp_009_readonly_tool_missing_artifact_no_creation(
    tmp_path: Path, tool: str, args: dict
) -> None:
    repo = _unbuilt_repo(tmp_path)
    registry = RepoRegistry(config_path=tmp_path / "mcp-repos.json")
    registry.add("empty", str(repo))
    app = create_app(registry_path=registry.config_path)

    res = await app.call_tool(tool, {"repo": "empty", **args})

    assert res.is_error, f"{tool} should fail for an unbuilt repo"
    assert _missing_artifact_message(res.content[0].text), res.content[0].text
    assert not (repo / ".batho").exists(), f"{tool} created .batho as a side effect"
    entry = registry.get("empty")
    assert entry is not None
    assert registry.has_artifact(entry) is False


@pytest.mark.asyncio
async def test_arch_mcp_009_root_fallback_readonly_no_creation(tmp_path: Path) -> None:
    repo = _unbuilt_repo(tmp_path)
    app = create_app(root=str(repo), registry_path=tmp_path / "mcp-repos.json")

    res = await app.call_tool("search_entities", {"query": "hello"})

    assert res.is_error
    assert _missing_artifact_message(res.content[0].text), res.content[0].text
    assert not (repo / ".batho").exists()
