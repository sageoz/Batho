"""ARCH-MCP-001: legacy MCP tools god-module decomposition."""

from __future__ import annotations

import ast
from pathlib import Path

from tests.support.paths import REPO_ROOT

MCP_DIR = REPO_ROOT / "batho" / "mcp"
MAX_MODULE_LOC = 800
MAX_FACADE_LOC = 350
MAX_REGISTER_LOC = 80


def _legacy_tool_modules() -> list[Path]:
    files = [MCP_DIR / "tools.py"]
    impl_dir = MCP_DIR / "tools_impl"
    if impl_dir.is_dir():
        files.extend(
            sorted(p for p in impl_dir.rglob("*.py") if "__pycache__" not in p.parts)
        )
    return files


def test_no_module_over_800_loc() -> None:
    over = {
        str(path.relative_to(REPO_ROOT)): len(
            path.read_text(encoding="utf-8").splitlines()
        )
        for path in _legacy_tool_modules()
        if len(path.read_text(encoding="utf-8").splitlines()) > MAX_MODULE_LOC
    }
    assert over == {}, f"modules exceed {MAX_MODULE_LOC} LOC: {over}"


def test_tools_py_is_thin_facade() -> None:
    tools_path = MCP_DIR / "tools.py"
    source = tools_path.read_text(encoding="utf-8")
    assert len(source.splitlines()) <= MAX_FACADE_LOC
    tree = ast.parse(source)
    register = next(
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "register_tools"
    )
    assert register.end_lineno - register.lineno + 1 <= MAX_REGISTER_LOC


def test_registration_split_across_cohesive_modules() -> None:
    impl_dir = MCP_DIR / "tools_impl"
    assert impl_dir.is_dir(), "tools_impl package missing"
    modules = [
        p
        for p in sorted(impl_dir.glob("*.py"))
        if p.name
        not in ("__init__.py", "schemas.py", "schemas_admin.py", "registration.py")
    ]
    assert (
        len(modules) >= 8
    ), f"expected cohesive split modules, got {[m.name for m in modules]}"
