"""Wave 3B: one canonical repo resolver + pooled readers for merged tools (001/032/033)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from fastmcp import FastMCP

from batho.mcp.merged import MergedToolContext
from batho.mcp.merged import metadata as metadata_module
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.orchestrator.build import BuildOptions, run_build

REPO_ROOT = Path(__file__).resolve().parents[2]
MERGED_DIR = REPO_ROOT / "batho" / "mcp" / "merged"


def _modules() -> list[Path]:
    return sorted(path for path in MERGED_DIR.glob("*.py") if path.name != "__init__.py")


def test_arch_mcp_merged_001_033_no_duplicate_resolver_or_fresh_readers() -> None:
    violations: list[str] = []
    for path in _modules():
        rel = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "_resolve_repo_for_ctx":
                violations.append(f"{rel}:{node.lineno}: def _resolve_repo_for_ctx")
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "batho.mcp.tools":
                for alias in node.names:
                    if alias.name in {"_resolve_repo", "_resolve_repo_target"}:
                        violations.append(f"{rel}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.Call):
                func = node.func
                name = (
                    func.id
                    if isinstance(func, ast.Name)
                    else func.attr
                    if isinstance(func, ast.Attribute)
                    else ""
                )
                if name == "BathoBundleReader":
                    violations.append(f"{rel}:{node.lineno}: fresh BathoBundleReader()")
    assert violations == [], "divergent repo resolution remains:\n" + "\n".join(violations)


@pytest.fixture(scope="module")
def built_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("merged_resolution") / "repo"
    root.mkdir(parents=True)
    (root / "main.py").write_text(
        "def alpha():\n    return 1\n\n\ndef beta():\n    return alpha()\n",
        encoding="utf-8",
    )
    result = run_build(BuildOptions(root=root, force_full=True, max_workers=1))
    assert result.success, result.warnings
    return root


@pytest.mark.asyncio
async def test_arch_mcp_merged_032_metadata_uses_context_resolver(
    tmp_path: Path, built_repo: Path
) -> None:
    other = tmp_path / "other_repo"
    other.mkdir()
    (other / "other.py").write_text("def other():\n    return 2\n", encoding="utf-8")
    poison_reg = RepoRegistry(config_path=tmp_path / "poison.json")
    poison_reg.add("other", str(other))
    create_app(
        registry=poison_reg,
        registry_path=tmp_path / "poison.json",
        profile="harness",
        disabled_tools=set(),
        sessions_config={"enabled": False},
    )

    cfg = tmp_path / "sample.json"
    reg = RepoRegistry(config_path=cfg)
    reg.add("sample", str(built_repo))
    app = FastMCP("metadata-under-test")
    ctx = MergedToolContext(
        registry=reg,
        default_root=None,
        allowed_names=frozenset({"batho_metadata"}),
        app=app,
    )
    metadata_module.register(app, ctx)
    res = await app.call_tool("batho_metadata", {})
    assert not res.is_error, res.content
    assert res.structured_content["meta"]["repo"] == "sample"


@pytest.mark.asyncio
async def test_arch_mcp_merged_001_context_pool_reused_across_calls(
    tmp_path: Path, built_repo: Path
) -> None:
    from batho.mcp._support import app_context_for  # noqa: PLC0415

    cfg = tmp_path / "sample.json"
    reg = RepoRegistry(config_path=cfg)
    reg.add("sample", str(built_repo))
    app = create_app(
        registry_path=cfg,
        registry=reg,
        profile="harness",
        disabled_tools=set(),
        sessions_config={"enabled": False},
    )
    ctx = app_context_for(app)
    assert ctx is not None
    first = await app.call_tool("batho_overview", {"repo": "sample"})
    second = await app.call_tool("batho_query", {"repo": "sample"})
    assert not first.is_error, first.content
    assert not second.is_error, second.content
    assert ctx.reader_pool.reader_count_for_repo("sample") == 1
