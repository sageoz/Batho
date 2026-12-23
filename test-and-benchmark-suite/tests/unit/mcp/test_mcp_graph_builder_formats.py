"""Behavioral coverage for graph_builder markdown formatting and node helpers."""

from __future__ import annotations

import json
from typing import Any

from batho.mcp import graph_builder as gb


def _entity(
    eid: str,
    name: str,
    *,
    file_id: int = 1,
    entity_type: str = "FUNCTION",
    start: int = 1,
    end: int = 3,
    metadata: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    row = {
        "entity_id": eid,
        "name": name,
        "entity_type": entity_type,
        "file_id": file_id,
        "start_line": start,
        "end_line": end,
        "signature": f"def {name}():",
        "is_exported": True,
        "fqn": f"pkg.{name}",
        "metadata_json": json.dumps(metadata) if metadata is not None else None,
    }
    row.update(extra)
    return row


def _rel(source: str, target: str, relation_type: str = "CALLS") -> dict[str, Any]:
    return {
        "source_id": source,
        "target_id": target,
        "relation_type": relation_type,
        "metadata_json": None,
        "confidence": 1.0,
        "roles": 0,
    }


def test_build_source_dict_and_storage_row_selection() -> None:
    assert gb.select_storage_row(None) is None
    assert gb.select_storage_row([]) is None
    row_a = {"entity_id": "e1", "start_byte": 20, "end_byte": 30}
    row_b = {"entity_id": "e1", "start_byte": 5, "end_byte": 10}
    assert gb.select_storage_row([row_a, row_b]) is row_b

    src = gb.build_source_dict({"raw_content": None}, 100)
    assert src["raw_content"] == ""
    assert src["truncated"] is False

    src2 = gb.build_source_dict({"raw_content": "abcdefghij"}, 4)
    assert src2["raw_content"] == "abcd"
    assert src2["truncated"] is True
    assert src2["original_chars"] == 10

    src3 = gb.build_source_dict({"raw_content": "abc"}, -1)
    assert src3["raw_content"] == ""


def test_build_node_dict_projection_and_source() -> None:
    row = _entity("e1", "alpha", metadata={"bsg.category": "code", "k": "v" * 50})
    storage = {
        "entity_id": "e1",
        "parent_id": "p1",
        "start_byte": 0,
        "end_byte": 10,
        "raw_content": "def alpha(): pass",
        "raw_bytes": b"def alpha(): pass",
        "leading_ws": "",
        "trailing_ws": "",
    }
    node = gb.build_node_dict(
        row,
        storage,
        file_path="a.py",
        include_metadata=True,
        metadata_keys=["bsg.category", "k"],
        max_metadata_value_chars=10,
        include_source=True,
        max_source_chars=100,
    )
    assert node["id"] == "e1"
    assert node["parent_id"] == "p1"
    assert node["source"]["raw_content"] == "def alpha(): pass"
    assert node["metadata_truncated"] == ["k"]

    plain = gb.build_node_dict(row)
    assert plain["metadata"] == {}
    assert "source" not in plain


def test_normalize_legacy_rel_rows_swaps_inverse() -> None:
    rows = [
        {
            "source_id": "a",
            "target_id": "b",
            "relation_type": "CALLED_BY",
            "metadata_json": json.dumps({"x": 1}),
        },
        _rel("c", "d", "READS"),
    ]
    out = gb.normalize_legacy_rel_rows(rows)
    assert out[0]["relation_type"] == "CALLS"
    assert out[0]["source_id"] == "b"
    assert out[0]["target_id"] == "a"
    assert json.loads(out[0]["metadata_json"])["x"] == 1
    assert out[1]["relation_type"] == "READS"


def test_build_edge_dict_shape() -> None:
    edge = gb.build_edge_dict(_rel("a", "b", "CALLS"))
    assert edge["source"] == "a"
    assert edge["target"] == "b"
    assert edge["relation_type"] == "CALLS"


def test_format_concise_and_detailed_with_metadata_and_source() -> None:
    rows = [
        _entity("e1", "alpha", metadata={"bsg.category": "code"}),
        _entity("e2", "beta", file_id=2, entity_type="CLASS"),
    ]
    rels = [_rel("e1", "e2"), _rel("e2", "e1", "READS")]
    files = {1: "a.py", 2: "b.py"}
    storage = [
        {
            "entity_id": "e1",
            "start_byte": 0,
            "end_byte": 20,
            "raw_content": "def alpha():\n    return 1\n",
        }
    ]

    concise = gb.format_concise(
        rows, rels, files, include_metadata=True, metadata_keys=["bsg.category"]
    )
    assert "a.py" in concise
    assert "alpha" in concise
    assert "beta" in concise

    detailed = gb.format_detailed(
        rows,
        rels,
        storage,
        files,
        include_metadata=True,
        metadata_keys=["bsg.category"],
        include_source=True,
        max_source_chars=10,
    )
    assert "## a.py" in detailed
    assert "### Outgoing" in detailed
    assert "### Incoming" in detailed
    assert "source truncated" in detailed
    assert "Signature:" in detailed


def test_format_summary_rich_stats() -> None:
    stats = {
        "total_entities": 1200,
        "total_relationships": 2400,
        "total_files": 10,
        "artifact_generation": 3,
        "run_id": "run-1",
        "git_commit": "abc123",
        "stub_entity_count": 500,
        "entity_breakdown": {"FUNCTION": 900, "CLASS": 100, "UNRESOLVED": 0},
        "relationship_breakdown": {
            "CALLS": 2000,
            "IMPORTS": 300,
            "INHERITS": 10,
            "CONTAINS": 90,
        },
        "files": [
            {"path": "pkg/a.py", "entities": 500, "indexed": True},
            {"path": "pkg/b.py", "entities": 700, "indexed": False},
        ],
    }
    communities = [
        {"name": "Root", "entity_count": 10, "file_count": 2, "description": "core"},
        {"is_aggregate": True, "name": "smaller communities"},
    ]
    summary = gb.format_summary(stats, communities)
    assert "Scale: medium codebase" in summary
    assert "### Entity Types" in summary
    assert "### Relationships" in summary
    assert "### Top Files" in summary
    assert "### Module Structure" in summary
    assert "### Density" in summary
    assert "### Connectivity" in summary
    assert "### Patterns" in summary
    assert "### Key Observations" in summary
    assert "## Community: Root" in summary
    assert "smaller communities" in summary

    empty_summary = gb.format_summary({"total_entities": 0, "total_files": 2, "files": [{"path": "a.py", "entities": 0}, {"path": "b.py", "entities": 0}]})
    assert "Scale: minimal codebase" in empty_summary
    assert "### Module Structure" in empty_summary


def test_build_dual_output_variants() -> None:
    rows = [_entity("e1", "alpha", metadata={"bsg.category": "code"})]
    rels = [_rel("e1", "e2")]
    files = {1: "a.py"}
    storage = [
        {"entity_id": "e1", "start_byte": 0, "end_byte": 5, "raw_content": "abc"}
    ]

    markdown, structured = gb.build_dual_output(
        rows,
        rels,
        files,
        storage_rows=storage,
        response_format="detailed",
        include_metadata=True,
        include_source=True,
        applied_filters={"entity_types": ["FUNCTION"]},
        artifact_generation=5,
        total_nodes=1,
        total_edges=1,
        offset=0,
        limit=1,
        tool_name="batho_query",
    )
    assert "## a.py" in markdown
    assert structured["meta"]["artifact_generation"] == 5
    assert structured["meta"]["returned_nodes"] == 1
    assert structured["meta"]["returned_edges"] == 1
    assert structured["graph"]["nodes"][0]["id"] == "e1"
    assert structured["graph"]["nodes"][0]["source"]["raw_content"] == "abc"
    assert structured["meta"]["applied_filters"] == {"entity_types": ["FUNCTION"]}

    markdown2, structured2 = gb.build_dual_output(
        rows, rels, files, response_format="concise", max_tokens=1
    )
    assert "Truncated" in markdown2 or "More:" in markdown2
    assert structured2["graph"]["nodes"]


def test_format_file_connectivity_variants() -> None:
    dep = {
        "file": "b.py",
        "relations": {
            "CALLS": {
                "count": 2,
                "max_confidence": 0.9,
                "via": ["x", "y", "z", "w"],
            }
        },
    }
    text = gb.format_file_connectivity(
        "a.py",
        [dep],
        [dep],
        external={"stdlib": ["json"], "packages": ["pkg"], "unresolved_count": 2},
        stats={"total": 3},
        detailed=True,
    )
    assert "## File Connectivity: a.py" in text
    assert "max_confidence" in text
    assert "stdlib: json" in text
    assert "packages: pkg" in text
    assert "unresolved references: 2" in text

    short = gb.format_file_connectivity("a.py", [dep], [], detailed=False)
    assert "## File Connectivity: a.py" in short
    assert "via x, y, z" in short
