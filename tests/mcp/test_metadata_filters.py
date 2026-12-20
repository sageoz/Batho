"""Tests for PR-3 (task-40): metadata_filters on graph_query/search_entities + shared predicates."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.mcp.metadata import (
    METADATA_FILTER_OPS,
    MetadataFilterError,
    metadata_matches,
    validate_metadata_filters,
)
from batho.mcp.server import create_app
from batho.mcp._support import reader_for_root as _get_reader


def _make_app(built_artifact: Path):
    return create_app(root=str(built_artifact), disabled_tools=set())


def _metadata_rows(built_artifact: Path) -> list[dict]:
    reader = _get_reader(str(built_artifact))
    return reader._get_table("agent_views").to_pylist()


def test_metadata_filter_ops_match_semantics():
    md = {
        "bsg.category": "SOURCE",
        "bsg.usn": ["TestArtifact", "Documentation"],
        "bsg.count": 3,
        "bsg.flag": True,
    }
    assert metadata_matches(md, [{"key": "bsg.category", "op": "eq", "value": "SOURCE"}])
    assert not metadata_matches(md, [{"key": "bsg.category", "op": "eq", "value": "TEST"}])
    assert metadata_matches(md, [{"key": "bsg.category", "op": "neq", "value": "TEST"}])
    assert metadata_matches(md, [{"key": "bsg.usn", "op": "eq", "value": ["TestArtifact", "Documentation"]}])
    assert metadata_matches(md, [{"key": "bsg.usn", "op": "in", "value": [["TestArtifact", "Documentation"], "x"]}])
    assert metadata_matches(md, [{"key": "bsg.category", "op": "in", "value": ["SOURCE", "TEST"]}])
    assert metadata_matches(md, [{"key": "bsg.category", "op": "not_in", "value": ["TEST"]}])
    assert metadata_matches(md, [{"key": "bsg.category", "op": "exists"}])
    assert not metadata_matches(md, [{"key": "bsg.nope", "op": "exists"}])
    assert metadata_matches(md, [{"key": "bsg.nope", "op": "missing"}])
    assert not metadata_matches(md, [{"key": "bsg.nope", "op": "eq", "value": None}])  # fail-closed

    # list-aware ops
    assert metadata_matches(md, [{"key": "bsg.usn", "op": "contains", "value": "Documentation"}])
    assert not metadata_matches(md, [{"key": "bsg.usn", "op": "contains", "value": "Nope"}])
    assert metadata_matches(md, [{"key": "bsg.category", "op": "contains", "value": "OUR"}])  # substring
    assert metadata_matches(md, [{"key": "bsg.usn", "op": "contains_any", "value": ["Nope", "TestArtifact"]}])
    assert not metadata_matches(md, [{"key": "bsg.usn", "op": "contains_any", "value": ["Nope"]}])
    assert metadata_matches(md, [{"key": "bsg.usn", "op": "contains_all", "value": ["TestArtifact", "Documentation"]}])
    assert not metadata_matches(md, [{"key": "bsg.usn", "op": "contains_all", "value": ["TestArtifact", "Nope"]}])
    assert not metadata_matches(md, [{"key": "bsg.count", "op": "contains", "value": 3}])

    # AND combination
    assert metadata_matches(
        md,
        [
            {"key": "bsg.category", "op": "eq", "value": "SOURCE"},
            {"key": "bsg.usn", "op": "contains", "value": "Documentation"},
        ],
    )
    assert not metadata_matches(
        md,
        [
            {"key": "bsg.category", "op": "eq", "value": "SOURCE"},
            {"key": "bsg.usn", "op": "contains", "value": "Nope"},
        ],
    )


def test_validate_metadata_filters_errors():
    assert validate_metadata_filters(None) is None
    assert validate_metadata_filters([]) == []
    assert validate_metadata_filters([{"key": "k", "op": "exists"}]) == [{"key": "k", "op": "exists"}]
    allowed = set(METADATA_FILTER_OPS)

    with pytest.raises(MetadataFilterError):
        validate_metadata_filters("not-a-list")  # type: ignore[arg-type]
    with pytest.raises(MetadataFilterError):
        validate_metadata_filters(["not-a-dict"])  # type: ignore[list-item]
    with pytest.raises(MetadataFilterError):
        validate_metadata_filters([{"op": "eq", "value": 1}])
    with pytest.raises(MetadataFilterError):
        validate_metadata_filters([{"key": "", "op": "eq", "value": 1}])
    with pytest.raises(MetadataFilterError):
        validate_metadata_filters([{"key": "k", "op": "regex", "value": "x"}])
    with pytest.raises(MetadataFilterError):
        validate_metadata_filters([{"key": "k", "op": "eq"}])  # value required
    with pytest.raises(MetadataFilterError):
        validate_metadata_filters([{"key": "k", "op": "in", "value": "x"}])
    with pytest.raises(MetadataFilterError):
        validate_metadata_filters([{"key": "k", "op": "contains_any", "value": "x"}])
    with pytest.raises(MetadataFilterError):
        validate_metadata_filters([{"key": "k", "op": "contains_all", "value": 1}])
    with pytest.raises(MetadataFilterError):
        validate_metadata_filters([{"key": "k", "op": "contains", "value": ["x"]}])
    with pytest.raises(MetadataFilterError):
        validate_metadata_filters([{"key": f"k{i}", "op": "exists"} for i in range(257)])
    # error message names index and allowed ops
    with pytest.raises(MetadataFilterError) as ei:
        validate_metadata_filters([{"key": "k", "op": "bogus"}])
    assert "metadata_filters[0]" in str(ei.value)
    assert all(op in str(ei.value) for op in allowed)


@pytest.mark.asyncio
async def test_graph_query_metadata_filters(built_artifact: Path):
    app = _make_app(built_artifact)
    rows = _metadata_rows(built_artifact)
    category_counts: dict[str, int] = {}
    for row in rows:
        try:
            import json
            md = json.loads(row.get("metadata_json") or "{}")
        except Exception:
            md = {}
        cat = md.get("bsg.category")
        if cat:
            category_counts[cat] = category_counts.get(cat, 0) + 1
    assert category_counts, "fixture has no bsg.category metadata"
    target_cat = sorted(category_counts, key=lambda c: (-category_counts[c], c))[0]

    res = await app.call_tool(
        "graph_query",
        {
            "metadata_filters": [{"key": "bsg.category", "op": "eq", "value": target_cat}],
            "include_metadata": True,
            "limit": 5,
        },
    )
    assert not res.is_error
    sc = res.structured_content
    assert sc["meta"]["applied_filters"]["metadata_filters"] == [
        {"key": "bsg.category", "op": "eq", "value": target_cat}
    ]
    # total_nodes reflects post-filter total (>= returned nodes)
    assert sc["meta"]["total_nodes"] >= sc["meta"]["returned_nodes"] > 0
    for node in sc["graph"]["nodes"]:
        assert node["metadata"]["bsg.category"] == target_cat

    # pagination: second page is disjoint and offset works
    res2 = await app.call_tool(
        "graph_query",
        {
            "metadata_filters": [{"key": "bsg.category", "op": "eq", "value": target_cat}],
            "limit": 5,
            "offset": 5,
        },
    )
    assert not res2.is_error
    assert res2.structured_content["meta"]["offset"] == 5
    ids1 = {n["id"] for n in sc["graph"]["nodes"]}
    ids2 = {n["id"] for n in res2.structured_content["graph"]["nodes"]}
    assert ids1.isdisjoint(ids2)

    # combined with entity_types (AND semantics)
    res_combo = await app.call_tool(
        "graph_query",
        {
            "entity_types": ["CLASS"],
            "metadata_filters": [{"key": "bsg.category", "op": "eq", "value": "SOURCE"}],
            "include_metadata": True,
        },
    )
    assert not res_combo.is_error
    for node in res_combo.structured_content["graph"]["nodes"]:
        assert node["type"] == "CLASS"
        assert node["metadata"]["bsg.category"] == "SOURCE"


@pytest.mark.asyncio
async def test_graph_query_metadata_filter_list_ops(built_artifact: Path):
    app = _make_app(built_artifact)
    rows = _metadata_rows(built_artifact)
    import json
    tag = None
    for row in rows:
        md = json.loads(row.get("metadata_json") or "{}")
        usn = md.get("bsg.usn")
        if isinstance(usn, list) and usn:
            tag = usn[0]
            break
    assert tag is not None, "fixture has no list-valued bsg.usn metadata"

    res = await app.call_tool(
        "graph_query",
        {
            "metadata_filters": [{"key": "bsg.usn", "op": "contains", "value": tag}],
            "include_metadata": True,
            "limit": 10,
        },
    )
    assert not res.is_error
    nodes = res.structured_content["graph"]["nodes"]
    assert nodes
    for node in nodes:
        assert tag in node["metadata"]["bsg.usn"]

    res_any = await app.call_tool(
        "graph_query",
        {"metadata_filters": [{"key": "bsg.usn", "op": "contains_any", "value": ["Nope", tag]}]},
    )
    assert not res_any.is_error
    assert res_any.structured_content["graph"]["nodes"]

    res_all = await app.call_tool(
        "graph_query",
        {"metadata_filters": [{"key": "bsg.usn", "op": "contains_all", "value": [tag]}]},
    )
    assert not res_all.is_error


@pytest.mark.asyncio
async def test_search_entities_metadata_filters(built_artifact: Path):
    app = _make_app(built_artifact)
    res = await app.call_tool(
        "search_entities",
        {
            "query": "main",
            "metadata_filters": [{"key": "bsg.category", "op": "eq", "value": "SOURCE"}],
            "include_metadata": True,
        },
    )
    assert not res.is_error
    sc = res.structured_content
    assert sc["meta"]["applied_filters"]["metadata_filters"] == [
        {"key": "bsg.category", "op": "eq", "value": "SOURCE"}
    ]
    assert sc["meta"]["total_matches"] >= len(sc["results"])
    for result in sc["results"]:
        assert result["metadata"]["bsg.category"] == "SOURCE"

    invalid = await app.call_tool(
        "graph_query",
        {"metadata_filters": [{"key": "bsg.category", "op": "bogus", "value": "x"}]},
    )
    assert invalid.is_error
    assert invalid.structured_content["error_type"] == "client_error"
    assert "metadata_filters[0]" in invalid.structured_content["message"]


@pytest.mark.asyncio
async def test_profile_entities_accepts_new_ops(built_artifact: Path):
    app = _make_app(built_artifact)
    rows = _metadata_rows(built_artifact)
    import json
    tag = None
    for row in rows:
        md = json.loads(row.get("metadata_json") or "{}")
        usn = md.get("bsg.usn")
        if isinstance(usn, list) and usn:
            tag = usn[0]
            break
    assert tag is not None

    res = await app.call_tool(
        "profile_entities",
        {
            "group_by": "type",
            "metadata_filters": [{"key": "bsg.usn", "op": "contains", "value": tag}],
            "top_n": 5,
        },
    )
    assert not res.is_error
    groups = res.structured_content.get("groups") or []
    assert groups and sum(g.get("count", 0) for g in groups) > 0

    invalid = await app.call_tool(
        "profile_entities",
        {"metadata_filters": [{"key": "x", "op": "regex_match"}]},
    )
    assert invalid.is_error
    assert invalid.structured_content["error_type"] == "client_error"
