"""Wave 3B: intra-merged duplication elimination (ARCH-MCP-MERGED-003)."""

from __future__ import annotations

import ast
import hashlib
from collections import defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MERGED_DIR = REPO_ROOT / "batho" / "mcp" / "merged"


def _modules() -> list[Path]:
    return sorted(path for path in MERGED_DIR.glob("*.py") if path.name != "__init__.py")


def test_arch_mcp_merged_003_no_duplicate_top_level_functions() -> None:
    clusters: dict[str, list[str]] = defaultdict(list)
    for path in _modules():
        rel = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                digest = hashlib.sha256(
                    ast.dump(node, include_attributes=False).encode("utf-8")
                ).hexdigest()[:16]
                clusters[digest].append(f"{rel}:{node.lineno}:{node.name}")
    duplicates = {digest: locs for digest, locs in clusters.items() if len(locs) > 1}
    assert not duplicates, f"verbatim duplicate functions remain: {duplicates}"


def test_arch_mcp_merged_003_no_duplicate_schema_fragments() -> None:
    values: dict[str, list[str]] = defaultdict(list)
    for path in _modules():
        rel = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            value: ast.expr | None = None
            target_name = ""
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
                if isinstance(target, ast.Name):
                    target_name = target.id
                    value = node.value
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                target_name = node.target.id
                value = node.value
            if value is None or not isinstance(value, (ast.Dict, ast.List)):
                continue
            if isinstance(value, ast.Dict) and len(value.keys) < 2:
                continue
            digest = hashlib.sha256(
                ast.dump(value, include_attributes=False).encode("utf-8")
            ).hexdigest()[:16]
            values[digest].append(f"{rel}:{node.lineno}:{target_name}")
    duplicates = {digest: locs for digest, locs in values.items() if len(locs) > 1}
    assert not duplicates, f"verbatim duplicate schema/data constants remain: {duplicates}"
