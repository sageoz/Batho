"""ARCH-MCP-012: lifecycle tools use canonical repo identity + reader invalidation."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.orchestrator.build import BuildOptions, run_build


def _built_repo(base: Path, name: str, body: str) -> Path:
    repo = base / name
    repo.mkdir()
    (repo / "main.py").write_text(body, encoding="utf-8")
    result = run_build(BuildOptions(root=repo, force_full=True, max_workers=1))
    assert result.success, result.warnings
    return repo


def _env(tmp_path: Path) -> tuple[Path, Path, RepoRegistry]:
    base = tmp_path / "repos"
    base.mkdir()
    alpha = _built_repo(base, "alpha", "def alpha():\n    return 1\n")
    beta = _built_repo(base, "beta", "def beta():\n    return 2\n")
    registry = RepoRegistry(config_path=tmp_path / "mcp-repos.json")
    registry.add("alpha", str(alpha))
    registry.add("beta", str(beta))
    registry.set_default("beta")
    return alpha, beta, registry


@pytest.mark.asyncio
async def test_arch_mcp_012_implicit_lifecycle_uses_sticky_target(tmp_path: Path) -> None:
    from batho.mcp._support import app_context_for

    _alpha, beta, registry = _env(tmp_path)
    app = create_app(registry_path=registry.config_path, disabled_tools=set())
    ctx = app_context_for(app)
    assert ctx is not None

    warm = await app.call_tool("search_entities", {"query": "beta"})
    assert not warm.is_error, warm.content[0].text
    assert ctx.reader_pool.reader_count_for_repo("beta") == 1

    res = await app.call_tool("batho_fix", {"dry_run": True})

    assert not res.is_error, res.content[0].text
    assert res.structured_content["repo"] == "beta"
    assert ctx.reader_pool.reader_count_for_repo("beta") == 0


@pytest.mark.asyncio
async def test_arch_mcp_012_root_fallback_repo_identity(tmp_path: Path) -> None:
    base = tmp_path / "solo"
    base.mkdir()
    repo = _built_repo(base, "solo_repo", "def solo():\n    return 1\n")
    app = create_app(
        root=str(repo),
        registry_path=tmp_path / "no-registry.json",
        disabled_tools=set(),
    )

    res = await app.call_tool("batho_fix", {"dry_run": True})

    assert not res.is_error, res.content[0].text
    assert res.structured_content["repo"] == str(repo.resolve())
