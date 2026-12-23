"""Wave 3B: MCP context/support boundary regressions (ARCH-MCP-002, XCUT-002)."""

from __future__ import annotations

import ast
from pathlib import Path

from tests.support.paths import REPO_ROOT
from typing import Any

import pytest
from fastmcp import FastMCP

from batho.mcp.merged import MergedToolContext

MERGED_DIR = REPO_ROOT / "batho" / "mcp" / "merged"
MCP_DIR = REPO_ROOT / "batho" / "mcp"


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _merged_files() -> list[Path]:
    return sorted(path for path in MERGED_DIR.glob("*.py"))


def test_imports_no_tools_private_api() -> None:
    violations: list[str] = []
    for path in _merged_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(_parse(path)):
            if isinstance(node, ast.ImportFrom) and node.module == "batho.mcp.tools":
                for alias in node.names:
                    violations.append(f"{rel}:{node.lineno}: {alias.name}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "batho.mcp.tools":
                        violations.append(
                            f"{rel}:{node.lineno}: import batho.mcp.tools"
                        )
            elif isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name) and func.id == "getattr":
                    args = node.args
                    if (
                        len(args) >= 2
                        and isinstance(args[0], ast.Name)
                        and args[0].id == "tools_module"
                    ):
                        violations.append(
                            f"{rel}:{node.lineno}: getattr(tools_module, ...)"
                        )
    assert (
        violations == []
    ), "merged modules still depend on batho.mcp.tools:\n" + "\n".join(violations)


def test_no_tools_module_mutation() -> None:
    violations: list[str] = []
    for path in _merged_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(_parse(path)):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    text = ast.unparse(target)
                    if "tools_module" in text or "batho.mcp.tools" in text:
                        violations.append(f"{rel}:{node.lineno}: {text}")
            elif isinstance(node, ast.AnnAssign):
                text = ast.unparse(node.target)
                if "tools_module" in text or "batho.mcp.tools" in text:
                    violations.append(f"{rel}:{node.lineno}: {text}")
            elif isinstance(node, ast.AugAssign):
                text = ast.unparse(node.target)
                if "tools_module" in text or "batho.mcp.tools" in text:
                    violations.append(f"{rel}:{node.lineno}: {text}")
    assert violations == [], "merged modules mutate legacy tools state:\n" + "\n".join(
        violations
    )


def test_no_fastmcp_private_components_in() -> None:
    violations: list[str] = []
    for path in _merged_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        source = path.read_text(encoding="utf-8")
        for token in ("._components", "._component_maps"):
            if token in source:
                violations.append(f"{rel}: contains {token}")
    assert violations == []


def test_shared_support_package_exists_and_is_used() -> None:
    import batho.mcp._support as support  # noqa: PLC0415
    import batho.mcp.tools as tools_mod  # noqa: PLC0415

    assert support is not None
    source = Path(tools_mod.__file__).read_text(encoding="utf-8")
    assert "batho.mcp._support" in source
    # Shared schema helpers live in support only, not re-defined in tools.py.
    assert "def _mark_schema(" not in source
    assert "def _tool_output_schema(" not in source
    assert "_ReaderPool" not in source
    assert "\n_pool:" not in source


def test_profile_gating_fails_closed_on_enumeration_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from batho.mcp._support import framework as mcp_framework  # noqa: PLC0415
    from batho.mcp.server import create_app  # noqa: PLC0415

    def _broken_app_components(_app: Any) -> Any:
        raise RuntimeError("component enumeration failed")

    monkeypatch.setattr(
        mcp_framework, "enumerate_app_components", _broken_app_components
    )
    with pytest.raises(RuntimeError, match="component enumeration failed"):
        create_app(
            root=str(tmp_path),
            profile="harness",
            disabled_tools=set(),
            sessions_config={"enabled": False},
        )


def test_query_registration_no_global_pool_mutation() -> None:
    from batho.mcp.merged import query as query_module  # noqa: PLC0415

    source = Path(query_module.__file__).read_text(encoding="utf-8")
    assert "batho.mcp.tools" not in source
    assert "_pool" not in source
