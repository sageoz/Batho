"""ARCH-MCP-007: contributor-contract hygiene across legacy tool modules."""

from __future__ import annotations

import ast
from pathlib import Path

from tests.support.paths import REPO_ROOT

MCP_DIR = REPO_ROOT / "batho" / "mcp"


def _legacy_tool_modules() -> list[Path]:
    files = [MCP_DIR / "tools.py"]
    impl_dir = MCP_DIR / "tools_impl"
    if impl_dir.is_dir():
        files.extend(
            sorted(
                p
                for p in impl_dir.rglob("*.py")
                if "__pycache__" not in p.parts and p.name != "__init__.py"
            )
        )
    return files


def test_headers_and_loggers() -> None:
    problems: list[str] = []
    for path in _legacy_tool_modules():
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        rel = path.relative_to(REPO_ROOT)
        if ast.get_docstring(tree) is None:
            problems.append(f"{rel}: missing module docstring")
        has_future = any(
            isinstance(node, ast.ImportFrom)
            and node.module == "__future__"
            and any(alias.name == "annotations" for alias in node.names)
            for node in tree.body
        )
        if not has_future:
            problems.append(f"{rel}: missing from __future__ import annotations")
        has_logger = (
            "LOGGER = get_logger(__name__" in source
            or "LOGGER = structlog.get_logger" in source
        )
        if not has_logger:
            problems.append(f"{rel}: missing module LOGGER")
    assert problems == [], "\n".join(problems)


def test_no_bare_except_or_silent_swallow() -> None:
    problems: list[str] = []
    for path in _legacy_tool_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(REPO_ROOT)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            if node.type is None:
                problems.append(f"{rel}:{node.lineno}: bare except")
                continue
            body = [stmt for stmt in node.body if not isinstance(stmt, ast.Pass)]
            has_log = any(
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Call)
                and isinstance(stmt.value.func, ast.Attribute)
                and stmt.value.func.attr
                in {"debug", "info", "warning", "error", "exception"}
                and isinstance(stmt.value.func.value, ast.Name)
                and stmt.value.func.value.id in {"LOGGER", "logger"}
                for stmt in ast.walk(node)
            )
            if not body or (
                len(body) == 1 and isinstance(body[0], ast.Continue) and not has_log
            ):
                problems.append(f"{rel}:{node.lineno}: silent degradation without log")
            elif (
                isinstance(node.type, ast.Name)
                and node.type.id == "Exception"
                and not has_log
            ):
                # Broad exception handlers must log context.
                problems.append(f"{rel}:{node.lineno}: broad except without log")
    assert problems == [], "\n".join(problems)
