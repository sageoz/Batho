"""ARCH-MCP-042: build_node_dict populates file at the source."""

from __future__ import annotations

import inspect

from batho.mcp.graph_builder import build_node_dict


def test_arch_mcp_042_build_node_dict_accepts_file_path() -> None:
    params = inspect.signature(build_node_dict).parameters
    assert "file_path" in params
    node = build_node_dict(
        {"entity_id": "e1", "entity_type": "FUNCTION", "name": "f", "file_id": 7},
        file_path="pkg/mod.py",
    )
    assert node["file"] == "pkg/mod.py"


def test_arch_mcp_042_build_dual_output_nodes_have_files() -> None:
    from batho.mcp.graph_builder import build_dual_output

    _, structured = build_dual_output(
        [
            {
                "entity_id": "e1",
                "entity_type": "FUNCTION",
                "name": "f",
                "file_id": 7,
                "start_line": 1,
                "end_line": 2,
            }
        ],
        [],
        {7: "pkg/mod.py"},
    )
    assert structured["graph"]["nodes"][0]["file"] == "pkg/mod.py"


def test_arch_mcp_042_no_external_file_patch_in_merged_query() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    source = (root / "batho" / "mcp" / "merged" / "query.py").read_text(encoding="utf-8")
    assert 'node["file"] = file_paths.get' not in source
