"""Wave 3B: per-app MCP context and reader-pool isolation (ARCH-MCP-003)."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.mcp.merged import MergedToolContext
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.orchestrator.build import BuildOptions, run_build


def _build_repo(root: Path, fn_name: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "main.py").write_text(
        f"def {fn_name}(value):\n    return value + 1\n\n\n"
        f"def {fn_name}_helper():\n    return {fn_name}(1)\n",
        encoding="utf-8",
    )
    result = run_build(BuildOptions(root=root, force_full=True, max_workers=1))
    assert result.success, f"Build failed: {result.warnings}"
    return root


@pytest.fixture(scope="module")
def two_repos(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, Path]:
    base = tmp_path_factory.mktemp("mcp_context_isolation")
    alpha = _build_repo(base / "alpha_repo", "alpha_entry")
    beta = _build_repo(base / "beta_repo", "beta_entry")
    return base, alpha, beta


def _app_for(
    tmp_path: Path, name: str, repo: Path, *, profile: str = "default"
) -> tuple[object, RepoRegistry]:
    cfg = tmp_path / f"{name}-repos.json"
    reg = RepoRegistry(config_path=cfg)
    reg.add(name, str(repo))
    app = create_app(
        registry_path=cfg,
        registry=reg,
        profile=profile,
        disabled_tools=set(),
        sessions_config={"enabled": False},
    )
    return app, reg


@pytest.mark.asyncio
async def test_arch_mcp_003_two_apps_resolve_their_own_registry(
    tmp_path: Path, two_repos: tuple[Path, Path, Path]
) -> None:
    _base, alpha, beta = two_repos
    app_a, _reg_a = _app_for(tmp_path, "alpha", alpha)
    app_b, _reg_b = _app_for(tmp_path, "beta", beta)

    res_a = await app_a.call_tool(
        "search_entities", {"repo": "alpha", "query": "alpha_entry"}
    )
    assert not res_a.is_error, res_a.content
    names_a = [r["name"] for r in res_a.structured_content["results"]]
    assert any(name.startswith("alpha_entry") for name in names_a)

    res_b = await app_b.call_tool(
        "search_entities", {"repo": "beta", "query": "beta_entry"}
    )
    assert not res_b.is_error, res_b.content
    names_b = [r["name"] for r in res_b.structured_content["results"]]
    assert any(name.startswith("beta_entry") for name in names_b)

    # Interleave zero-arg calls: each app must keep its own default repo.
    zero_a = await app_a.call_tool("search_entities", {"query": "alpha_entry"})
    zero_b = await app_b.call_tool("search_entities", {"query": "beta_entry"})
    assert not zero_a.is_error, zero_a.content
    assert not zero_b.is_error, zero_b.content
    assert any(
        r["name"].startswith("alpha_entry")
        for r in zero_a.structured_content["results"]
    )
    assert any(
        r["name"].startswith("beta_entry")
        for r in zero_b.structured_content["results"]
    )


@pytest.mark.asyncio
async def test_arch_mcp_003_legacy_and_merged_share_one_app_context(
    tmp_path: Path, two_repos: tuple[Path, Path, Path]
) -> None:
    from batho.mcp import tools as tools_mod  # noqa: PLC0415
    from batho.mcp._support import app_context_for  # noqa: PLC0415

    _base, alpha, beta = two_repos
    app_a, reg_a = _app_for(tmp_path, "alpha", alpha, profile="all")
    app_b, reg_b = _app_for(tmp_path, "beta", beta, profile="all")

    assert not hasattr(tools_mod, "_pool")
    assert not hasattr(tools_mod, "_ReaderPool")

    ctx_a = app_context_for(app_a)
    ctx_b = app_context_for(app_b)
    assert ctx_a is not None and ctx_b is not None
    assert ctx_a is not ctx_b
    assert ctx_a.registry is reg_a
    assert ctx_b.registry is reg_b
    assert ctx_a.reader_pool is not ctx_b.reader_pool

    legacy = await app_a.call_tool("graph_overview", {"repo": "alpha"})
    merged = await app_a.call_tool("batho_query", {"repo": "alpha"})
    assert not legacy.is_error, legacy.content
    assert not merged.is_error, merged.content
    assert ctx_a.reader_pool.reader_count_for_repo("alpha") == 1
    # The same context also serves merged-only registration.
    merged_only_app = type(app_a)("merged-only")
    merged_ctx = MergedToolContext(
        registry=reg_a,
        default_root=None,
        app=merged_only_app,
        allowed_names=frozenset({"batho_overview"}),
        app_context=ctx_a,
    )
    assert merged_ctx.resolve_repo("alpha")[1] is ctx_a.reader_pool.get_by_repo("alpha")
    assert merged_ctx.app_context is ctx_a


def test_arch_mcp_003_shared_tools_have_one_implementation_in_support() -> None:
    from batho.mcp._support import (  # noqa: PLC0415
        coerce_limits,
        mark_schema,
        pagination_block,
        tool_meta,
        tool_output_schema,
    )

    assert all(
        callable(obj)
        for obj in (coerce_limits, mark_schema, pagination_block, tool_meta, tool_output_schema)
    )
