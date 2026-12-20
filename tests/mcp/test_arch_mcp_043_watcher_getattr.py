"""ARCH-MCP-043: no redundant defensive getattr on RepoEntry fields in watcher."""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
_GUARDED = frozenset({"watch_mode", "max_staleness_ms", "flush_threshold"})


def test_arch_mcp_043_watcher_uses_direct_repo_entry_attrs() -> None:
    path = REPO_ROOT / "batho" / "mcp" / "watcher.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    offenders: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not (isinstance(node.func, ast.Name) and node.func.id == "getattr"):
            continue
        if len(node.args) < 2:
            continue
        target, attr = node.args[0], node.args[1]
        if (
            isinstance(target, ast.Name)
            and target.id == "entry"
            and isinstance(attr, ast.Constant)
            and attr.value in _GUARDED
        ):
            offenders.append(node.lineno)
    assert offenders == [], f"redundant getattr at lines {offenders}"
