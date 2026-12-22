"""Integration coverage for the live batho_path tool and traversal index."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from tests.integration.mcp.test_mcp_merged_admin_and_views import _app


def _find_trace_entity(
    repo: Path, name_prefix: str, entity_type: str | None = None
) -> tuple[str, str]:
    reader = BathoBundleReader(repo / ".batho" / "artifact")
    for row in reader.read_table("agent_views").to_pylist():
        eid = str(row.get("entity_id") or "")
        name = str(row.get("name") or "")
        if eid.startswith("unresolved:"):
            continue
        if name.startswith(name_prefix) and (
            entity_type is None or row.get("entity_type") == entity_type
        ):
            return eid, name
    raise AssertionError(f"no entity starting with {name_prefix!r}")


@pytest.mark.asyncio
async def test_path_trace_resolves_names_formats_and_reverse(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    run_id, _run_name = _find_trace_entity(built_artifact, "App.run")
    helper_id, helper_name = _find_trace_entity(built_artifact, "helper_")

    basic = await app.call_tool(
        "batho_path",
        {"repo": "sample", "source_entity_id": "App.run", "target_entity_id": helper_name},
    )
    assert not basic.is_error, basic.content
    sc = basic.structured_content
    assert sc["path"][0]["entity_id"] == run_id
    assert sc["path"][-1]["entity_id"] == helper_id
    assert sc["depth"] == len(sc["path"]) - 1
    assert "CALLS" in sc["meta"]["edge_priority"]["preference"]
    assert "Depth:" in basic.content[0].text

    detailed = await app.call_tool(
        "batho_path",
        {
            "repo": "sample",
            "source_entity_id": run_id,
            "target_entity_id": helper_id,
            "response_format": "detailed",
            "include_metadata": True,
            "metadata_keys": ["bsg.category"],
            "fields": ["name", "metadata"],
        },
    )
    assert not detailed.is_error, detailed.content
    detailed_sc = detailed.structured_content
    assert all("name" in entry for entry in detailed_sc["path"])
    assert all("metadata" in entry for entry in detailed_sc["path"])
    assert "(type=" in detailed.content[0].text
    assert "metadata:" in detailed.content[0].text

    reverse = await app.call_tool(
        "batho_path",
        {
            "repo": "sample",
            "source_entity_id": helper_id,
            "target_entity_id": run_id,
            "relation_direction": "incoming",
        },
    )
    assert not reverse.is_error, reverse.content
    reverse_sc = reverse.structured_content
    assert reverse_sc["path"][0]["entity_id"] == helper_id
    assert reverse_sc["path"][-1]["entity_id"] == run_id
    assert reverse_sc["path"][1]["direction"] == "reverse"
    assert reverse_sc["meta"]["applied_filters"]["relation_direction"] == "incoming"


@pytest.mark.asyncio
async def test_path_trace_relation_filters_non_traversable_and_limits(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    run_id, run_name = _find_trace_entity(built_artifact, "App.run")
    helper_id, _helper_name = _find_trace_entity(built_artifact, "helper_")

    filtered = await app.call_tool(
        "batho_path",
        {
            "repo": "sample",
            "source_entity_id": run_id,
            "target_entity_id": helper_id,
            "relation_types": ["RATIONALE_FOR", "CALLS", "IMPORTS"],
            "symbol_roles": ["ReadAccess"],
            "confidence_threshold": 0.1,
        },
    )
    assert not filtered.is_error, filtered.content
    fsc = filtered.structured_content
    assert fsc["meta"]["edge_priority"]["non_traversable_requested"] == ["RATIONALE_FOR"]
    assert fsc["meta"]["applied_filters"]["relation_types"] == ["CALLS", "IMPORTS"]
    assert fsc["meta"]["applied_filters"]["symbol_roles"] == ["ReadAccess"]
    assert fsc["meta"]["applied_filters"]["confidence_threshold"] == 0.1

    only_non_traversable = await app.call_tool(
        "batho_path",
        {
            "repo": "sample",
            "source_entity_id": run_id,
            "target_entity_id": helper_id,
            "relation_types": ["RATIONALE_FOR"],
        },
    )
    assert only_non_traversable.is_error
    assert "traversable structural edges" in only_non_traversable.structured_content["message"]

    too_shallow = await app.call_tool(
        "batho_path",
        {
            "repo": "sample",
            "source_entity_id": run_id,
            "target_entity_id": helper_id,
            "max_depth": 1,
        },
    )
    assert too_shallow.is_error
    assert "No path found" in too_shallow.structured_content["message"]

    no_edges = await app.call_tool(
        "batho_path",
        {
            "repo": "sample",
            "source_entity_id": _find_trace_entity(
                built_artifact, "format_output_"
            )[0],
            "target_entity_id": helper_id,
        },
    )
    assert no_edges.is_error
    assert "has no outgoing edges" in no_edges.structured_content["message"]

    same = await app.call_tool(
        "batho_path",
        {"repo": "sample", "source_entity_id": run_id, "target_entity_id": run_id},
    )
    assert not same.is_error, same.content
    assert same.structured_content["depth"] == 0


@pytest.mark.asyncio
async def test_path_trace_validation_and_resolution_errors(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    run_id, _run_name = _find_trace_entity(built_artifact, "App.run")
    helper_id, _helper_name = _find_trace_entity(built_artifact, "helper_")
    error_cases = [
        ({"source_entity_id": run_id, "target_entity_id": helper_id, "max_depth": 0}, "max_depth"),
        ({"source_entity_id": run_id, "target_entity_id": helper_id, "max_depth": 21}, "max_depth"),
        ({"source_entity_id": run_id, "target_entity_id": helper_id, "response_format": "verbose"}, "response_format"),
        ({"source_entity_id": run_id, "target_entity_id": helper_id, "relation_direction": "sideways"}, "relation_direction"),
        ({"source_entity_id": run_id, "target_entity_id": helper_id, "symbol_roles": ["Bogus"]}, "symbol_roles"),
        ({"source_entity_id": run_id, "target_entity_id": helper_id, "confidence_threshold": 2.0}, "confidence_threshold"),
        ({"source_entity_id": run_id, "target_entity_id": helper_id, "metadata_keys": [""]}, "metadata_keys"),
        ({"source_entity_id": run_id, "target_entity_id": helper_id, "fields": ["bogus"]}, "fields"),
        ({"source_entity_id": "no-such-entity", "target_entity_id": helper_id}, "Entity not found"),
        ({"source_entity_id": run_id, "target_entity_id": "no-such-entity"}, "Entity not found"),
    ]
    for kwargs, expected in error_cases:
        res = await app.call_tool("batho_path", {"repo": "sample", **kwargs})
        assert res.is_error, kwargs
        assert expected in str(res.structured_content.get("message", "")), (kwargs, res.structured_content)

    bad_repo = await app.call_tool(
        "batho_path",
        {"repo": "ghost", "source_entity_id": run_id, "target_entity_id": helper_id},
    )
    assert bad_repo.is_error
