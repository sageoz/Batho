"""Wave 3B: public APIs only across merged tool boundaries (ARCH-MCP-MERGED-038)."""

from __future__ import annotations

import ast
from pathlib import Path

from tests.support.paths import REPO_ROOT

MERGED_DIR = REPO_ROOT / "batho" / "mcp" / "merged"
ALLOWLIST = REPO_ROOT / "test-and-benchmark-suite" / "tests" / "support" / "architecture" / "private_import_allowlist.txt"

_ALLOWED_REMAINING = {
    (
        "batho/mcp/merged/refine_validate.py",
        "batho.modules.graph.community",
        "_CLUSTERING_RELATIONS",
    )
}


def test_only_documented_private_imports_remain() -> None:
    private_imports: set[tuple[str, str, str]] = set()
    for path in sorted(MERGED_DIR.glob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not node.module:
                continue
            for alias in node.names:
                name = alias.name
                if name.startswith("_") and not (
                    name.startswith("__") and name.endswith("__")
                ):
                    private_imports.add((rel, node.module, name))
    unexpected = sorted(private_imports - _ALLOWED_REMAINING)
    assert unexpected == [], f"unapproved private imports in merged: {unexpected}"


def test_allowlist_eliminated_rows_removed() -> None:
    rows: list[str] = []
    for raw in ALLOWLIST.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        source, target, _names, _findings = [part.strip() for part in line.split("|")]
        if source.startswith("batho/mcp/merged/") and target in (
            "batho.mcp.tools",
            "batho.mcp.status",
            "batho.utils.path_sanitizer",
        ):
            rows.append(line)
    assert rows == [], "stale merged boundary allowlist rows:\n" + "\n".join(rows)


def test_status_public_helper_names() -> None:
    from batho.mcp import status as status_mod  # noqa: PLC0415

    assert callable(status_mod.read_table_or_none)
    assert callable(status_mod.table_rows)
    assert callable(status_mod.raw_refinement_config)
    assert not hasattr(status_mod, "_read_table")
    assert not hasattr(status_mod, "_table_rows")
    assert not hasattr(status_mod, "_raw_refinement_config")
