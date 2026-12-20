"""Wave 3B: shared helper deduplication and parity (ARCH-MCP-006)."""

from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import Path

from batho.mcp import errors as errors_mod
from batho.mcp import tools as tools_mod

REPO_ROOT = Path(__file__).resolve().parents[2]
MCP_DIR = REPO_ROOT / "batho" / "mcp"


def _function_defs() -> dict[str, list[str]]:
    defs: dict[str, list[str]] = defaultdict(list)
    for path in sorted(MCP_DIR.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defs[node.name].append(f"{rel}:{node.lineno}")
    return defs


def test_arch_mcp_006_schema_error_helpers_single_definition() -> None:
    defs = _function_defs()
    groups = {
        "mark_schema": {"mark_schema", "_mark_schema"},
        "tool_output_schema": {"tool_output_schema", "_tool_output_schema"},
        "tool_meta": {"tool_meta", "_tool_meta"},
        "sanitize_error_value": {"sanitize_error_value", "_sanitize_error_value", "_sanitize_details"},
        "pagination_block": {"pagination_block", "_pagination_block"},
    }
    duplicates = {
        canonical: {
            name: defs.get(name, []) for name in names if defs.get(name)
        }
        for canonical, names in groups.items()
    }
    for canonical, found in duplicates.items():
        locations = [loc for sites in found.values() for loc in sites]
        assert len(locations) == 1, (
            f"{canonical} must have exactly one implementation, found: {found}"
        )
    assert "session_tools.py" not in "".join(
        loc for names in duplicates["mark_schema"].values() for loc in names
    )
    assert not hasattr(errors_mod, "_sanitize_details")


def test_arch_mcp_006_error_sanitizer_parity() -> None:
    dirty = {
        "nested": [
            'Traceback (most recent call last):\n  File "/tmp/x.py", line 3\nValueError("boom")',
            {"ok": "plain"},
        ],
        "value": 7,
    }
    sanitized_direct = errors_mod.sanitize_error_value(dirty)
    envelope = errors_mod.err(
        'bad\nTraceback (most recent call last):\n  File "/tmp/a.py", line 1\nValueError("x")',
        details=dirty,
    )
    assert envelope.structured_content["details"] == sanitized_direct
    # Legacy boundary normalizer must use the same sanitizer implementation.
    result = tools_mod._normalize_tool_error(envelope, "test_tool")
    assert result.structured_content["details"] == sanitized_direct
    assert "Traceback" not in str(sanitized_direct)


def test_arch_mcp_006_relation_pipeline_single_implementation() -> None:
    from batho.mcp import _support as support  # noqa: PLC0415

    assert callable(getattr(support, "collect_relations", None))
    tools_src = "\n".join(
        path.read_text(encoding="utf-8")
        for path in [MCP_DIR / "tools.py", *sorted((MCP_DIR / "tools_impl").glob("*.py"))]
    )
    query_src = (MCP_DIR / "merged" / "query.py").read_text(encoding="utf-8")
    assert "collect_relations(" in tools_src
    assert "collect_relations(" in query_src
    assert "def _collect_relations(" not in query_src
    assert "def _collect_relations(" not in tools_src


def test_arch_xcut_005_merged_helpers_single_implementation() -> None:
    defs = _function_defs()
    for helper in (
        "_resolve_repo_for_ctx",
        "resolve_repo_for_ctx",
    ):
        locations = defs.get(helper, [])
        merged = [loc for loc in locations if loc.startswith("batho/mcp/merged/")]
        assert not merged, f"{helper} still defined in merged: {merged}"
    for helper in ("safe_table", "_safe_table"):
        locations = defs.get(helper, [])
        merged = [loc for loc in locations if loc.startswith("batho/mcp/merged/")]
        assert not merged, f"{helper} still defined in merged: {merged}"
    for helper in ("_suffix_matches", "_load_tracking", "_candidate_dict", "_candidate_sort_key"):
        locations = defs.get(helper, [])
        merged = [loc for loc in locations if loc.startswith("batho/mcp/merged/")]
        assert not merged, f"{helper} still defined in merged: {merged}"
