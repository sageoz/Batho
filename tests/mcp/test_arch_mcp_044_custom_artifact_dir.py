"""ARCH-MCP-044: single configured artifact-dir resolver across MCP/storage paths."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.mcp.registry import RepoEntry, RepoRegistry
from batho.mcp.server import create_app
from batho.modules.storage.arrow_bundle import resolve_bundle_dir
from batho.orchestrator.build import BuildOptions, run_build


def _repo_with_custom_artifact(tmp_path: Path) -> Path:
    repo = tmp_path / "custom_repo"
    repo.mkdir()
    (repo / "batho.yaml").write_text(
        "paths:\n  artifact_dir: .state/artifact\n", encoding="utf-8"
    )
    (repo / "main.py").write_text(
        "from utils import helper\n\n\ndef main():\n    return helper()\n",
        encoding="utf-8",
    )
    (repo / "utils.py").write_text(
        "def helper():\n    return 1\n", encoding="utf-8"
    )
    result = run_build(BuildOptions(root=repo, force_full=True, max_workers=1))
    assert result.success, result.warnings
    return repo


def test_arch_mcp_044_registry_uses_configured_artifact_dir(tmp_path: Path) -> None:
    repo = _repo_with_custom_artifact(tmp_path)
    custom = (repo / ".state" / "artifact").resolve()

    assert resolve_bundle_dir(repo) == custom
    assert not (repo / ".batho" / "artifact").exists()

    entry = RepoEntry(name="custom", path=str(repo))
    assert entry.artifact_dir == custom

    registry = RepoRegistry(config_path=tmp_path / "mcp-repos.json")
    registry.add("custom", str(repo))
    stored = registry.get("custom")
    assert stored is not None
    assert stored.artifact_dir == custom
    assert registry.has_artifact(stored) is True


@pytest.mark.asyncio
async def test_arch_mcp_044_custom_artifact_mcp_reads_and_lifecycle(
    tmp_path: Path,
) -> None:
    repo = _repo_with_custom_artifact(tmp_path)
    registry = RepoRegistry(config_path=tmp_path / "mcp-repos.json")
    registry.add("custom", str(repo))
    app = create_app(registry_path=registry.config_path, disabled_tools=set())

    overview = await app.call_tool("graph_overview", {"repo": "custom"})
    assert not overview.is_error, overview.content[0].text
    search = await app.call_tool("search_entities", {"repo": "custom", "query": "helper"})
    assert not search.is_error, search.content[0].text
    history = await app.call_tool("batho_history", {"repo": "custom", "file_path": "main.py"})
    assert not history.is_error, history.content[0].text

    patch = await app.call_tool("batho_patch", {"repo": "custom"})
    assert not patch.is_error, patch.content[0].text
    assert patch.structured_content["success"] is True

    fix = await app.call_tool("batho_fix", {"repo": "custom", "dry_run": True})
    assert not fix.is_error, fix.content[0].text

    status = await app.call_tool("batho_status", {"repo": "custom"})
    assert not status.is_error, status.content[0].text
    assert status.structured_content["repos"][0]["has_artifact"] is True

    assert not (repo / ".batho" / "artifact").exists()


@pytest.mark.asyncio
async def test_arch_mcp_044_custom_artifact_implicit_and_root_fallback(
    tmp_path: Path,
) -> None:
    repo = _repo_with_custom_artifact(tmp_path)
    registry = RepoRegistry(config_path=tmp_path / "mcp-repos.json")
    registry.add("custom", str(repo))
    app = create_app(registry_path=registry.config_path)

    implicit = await app.call_tool("search_entities", {"query": "helper"})
    assert not implicit.is_error, implicit.content[0].text
    assert len(implicit.structured_content["results"]) >= 1

    root_app = create_app(root=str(repo), registry_path=tmp_path / "other-repos.json")
    root_res = await root_app.call_tool("search_entities", {"query": "helper"})
    assert not root_res.is_error, root_res.content[0].text
    assert not (repo / ".batho" / "artifact").exists()
