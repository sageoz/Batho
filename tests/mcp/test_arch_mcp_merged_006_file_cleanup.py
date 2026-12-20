"""ARCH-MCP-MERGED-006: merged file.py redundant reads/dead parameters."""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
FILE_MODULE = REPO_ROOT / "batho" / "mcp" / "merged" / "file.py"


def test_arch_mcp_merged_006_render_markdown_has_no_include_metadata_param() -> None:
    tree = ast.parse(FILE_MODULE.read_text(encoding="utf-8"))
    fn = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_render_markdown"
    )
    arg_names = {a.arg for a in fn.args.args + fn.args.kwonlyargs}
    assert "include_metadata" not in arg_names


def test_arch_mcp_merged_006_single_tracking_read_and_suffix_matches_once() -> None:
    source = FILE_MODULE.read_text(encoding="utf-8")
    tree = ast.parse(source)
    # No standalone safe_table(reader, "file_tracking") probe before load_tracking.
    probe = [
        n.lineno
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "safe_table"
        and len(n.args) >= 2
        and isinstance(n.args[1], ast.Constant)
        and n.args[1].value == "file_tracking"
    ]
    assert probe == [], f"redundant file_tracking probe at {probe}"
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id == "suffix_matches":
            continue
        suffix_descendants = [
            n
            for n in ast.walk(node)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "suffix_matches"
        ]
        assert len(suffix_descendants) <= 1, (
            f"duplicate suffix_matches in one call at line {node.lineno}"
        )
