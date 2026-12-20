"""ARCH-MCP-041: entity_resolution pseudo-file set reuse + flattened external_ref_root."""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _module() -> ast.Module:
    path = REPO_ROOT / "batho" / "mcp" / "entity_resolution.py"
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def test_arch_mcp_041_no_loop_else_in_external_ref_root() -> None:
    tree = _module()
    fn = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "external_ref_root"
    )
    loop_elses = [
        n.lineno for n in ast.walk(fn) if isinstance(n, ast.For) and n.orelse
    ]
    assert loop_elses == [], f"for/else in external_ref_root at {loop_elses}"


def test_arch_mcp_041_uses_pseudo_file_paths_in_resolver() -> None:
    tree = _module()
    source = (REPO_ROOT / "batho" / "mcp" / "entity_resolution.py").read_text(
        encoding="utf-8"
    )
    assert 'fpath != "__external_symbols__"' not in source
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "EndpointResolver"
    )
    resolve_fn = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "resolve"
    )
    used = {
        n.id
        for n in ast.walk(resolve_fn)
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
    }
    assert "_PSEUDO_FILE_PATHS" in used or "_is_pseudo_file_path" in used
