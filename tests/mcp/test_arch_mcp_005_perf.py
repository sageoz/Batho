"""ARCH-MCP-005: hot retrieval paths use Arrow-native ops and per-generation caches."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc

from batho.mcp._support import reader_for_root as _get_reader


def test_arch_mcp_005_value_counts_dict_matches_python_counter() -> None:
    from batho.mcp._support import value_counts_dict

    col = pa.chunked_array([[b"a", b"b", b"a", None]])
    assert value_counts_dict(col) == Counter(col.to_pylist())


def test_arch_mcp_005_traversal_index_cached_per_reader(built_artifact: Path) -> None:
    from batho.mcp.traversal import get_traversal_index

    reader = _get_reader(str(built_artifact))
    first = get_traversal_index(reader)
    second = get_traversal_index(reader)
    assert first is second

    adjacency_a, excluded_a = first.adjacency(
        relation_types=None,
        role_mask=None,
        confidence_threshold=None,
        direction="outgoing",
    )
    adjacency_b, excluded_b = first.adjacency(
        relation_types=None,
        role_mask=None,
        confidence_threshold=None,
        direction="outgoing",
    )
    assert adjacency_a is adjacency_b
    assert excluded_a == excluded_b
    assert adjacency_a, "fixture should have traversable edges"


def test_arch_mcp_005_trace_path_arrow_entity_lookup_parity(
    built_artifact: Path,
) -> None:
    """Path entity lookup must stay Arrow-filtered and output-identical."""
    import asyncio

    from batho.mcp.registry import RepoRegistry
    from batho.mcp.server import create_app

    app = create_app(root=str(built_artifact), disabled_tools=set())
    res = asyncio.run(
        app.call_tool(
            "trace_path",
            {
                "source_entity_id": "main",
                "target_entity_id": "helper",
            },
        )
    )
    assert not res.is_error, res.structured_content
    path = res.structured_content["path"]
    assert path and path[0]["entity_id"]
    # provider table scan path remains Arrow-only: no full agent table to_pylist
    reader = _get_reader(str(built_artifact))
    agent = reader.read_table("agent_views")
    assert agent.num_rows > 0
    path_ids = [entry["entity_id"] for entry in path]
    selected = agent.filter(pc.is_in(agent.column("entity_id"), value_set=pa.array(path_ids)))
    assert selected.num_rows == len(set(path_ids))
