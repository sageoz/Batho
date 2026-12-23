"""Merged metadata presets, refine-plan scopes, and view options coverage.

Exercises batho_metadata presets/filters/grouping, batho_refine_plan scope
filtering and section toggles, and batho_file/batho_communities option
matrices against a built artifact.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from tests.integration.mcp.test_mcp_merged_admin_and_views import _app




@pytest.mark.asyncio
async def test_metadata_presets_groups_and_samples(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    catalog = await app.call_tool("batho_metadata", {"repo": "sample"})
    assert not catalog.is_error, catalog.content
    assert catalog.structured_content["key_catalog"]

    for preset in (
        "stub_disposition",
        "domain_coverage",
        "noise_paths",
        "category_coverage",
    ):
        res = await app.call_tool(
            "batho_metadata", {"repo": "sample", "preset": preset, "samples": 2}
        )
        assert not res.is_error, (preset, res.content)

    # Regression: the collision check derives first-party namespaces from the
    # TARGET repo's own file layout — never from hardcoded namespaces of any
    # particular repo. The flat sample repo yields its module stems.
    stub = await app.call_tool(
        "batho_metadata", {"repo": "sample", "preset": "stub_disposition", "samples": 1}
    )
    assert not stub.is_error, stub.content
    collision = next(
        s for s in stub.structured_content["sections"]
        if s["label"] == "first_party_collision_check"
    )
    derived = collision["first_party_segments"]
    for stem in ("main", "utils", "models"):
        assert stem in derived, f"missing derived stem {stem}: {derived}"
    for foreign in ("batho", "batho_plugin", "db"):
        assert foreign not in derived, f"hardcoded foreign namespace {foreign} leaked"

    grouped = await app.call_tool(
        "batho_metadata",
        {
            "repo": "sample",
            "group_by": "type",
            "limit": 5,
            "offset": 0,
            "key_top_values": 3,
            "samples": 1,
            "include_quarantined": True,
        },
    )
    assert not grouped.is_error, grouped.content
    assert "groups" in grouped.structured_content

    filtered = await app.call_tool(
        "batho_metadata",
        {
            "repo": "sample",
            "metadata_filters": [
                {"key": "bsg.category", "op": "exists", "value": True}
            ],
            "keys": ["bsg.category"],
            "entity_types": ["FUNCTION"],
            "file_patterns": ["*.py"],
            "name_globs": ["main*"],
            "top_n": 3,
        },
    )
    assert not filtered.is_error, filtered.content

    bad = await app.call_tool(
        "batho_metadata", {"repo": "sample", "preset": "not-a-preset"}
    )
    assert bad.is_error


@pytest.mark.asyncio
async def test_refine_plan_scopes_and_section_toggles(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    base = await app.call_tool("batho_refine_plan", {"repo": "sample"})
    assert not base.is_error, base.content

    for kwargs in (
        {"scope": {"dir": "main.py"}},
        {"scope": {"file": "main.py"}},
        {"scope": {"dir": "missing-dir"}},
        {"include_samples": False, "sample_limit": 1},
        {"community_limit": 1},
        {"section": "communities"},
        {"section": "candidates"},
        {"section": "journal"},
        {"section": "fitness"},
    ):
        res = await app.call_tool(
            "batho_refine_plan", {"repo": "sample", **kwargs}
        )
        assert not res.is_error, (kwargs, res.content)

    for kwargs, expected in (
        ({"scope": {"dir": "../escape"}}, "must not contain '..'"),
        ({"scope": {"dir": "/abs"}}, "repo-relative"),
        ({"scope": {"nope": "x"}}, "Unknown scope keys"),
        ({"scope": {"file": ""}}, "non-empty string"),
        ({"sample_limit": -1}, "sample_limit"),
        ({"community_limit": -1}, "community_limit"),
    ):
        res = await app.call_tool("batho_refine_plan", {"repo": "sample", **kwargs})
        assert res.is_error, kwargs
        assert expected in str(res.structured_content.get("message", "")), kwargs


@pytest.mark.asyncio
async def test_file_and_communities_option_matrix(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    file_res = await app.call_tool(
        "batho_file",
        {
            "repo": "sample",
            "file_path": "main.py",
            "fields": ["name", "type", "start_line", "end_line"],
            "relation_types": ["CALLS"],
            "min_confidence": 0.0,
            "include_connectivity": False,
            "include_cross_file_refs": False,
            "include_metadata": False,
            "response_format": "concise",
        },
    )
    assert not file_res.is_error, file_res.content
    assert file_res.structured_content["connectivity"] is None
    assert file_res.structured_content["cross_file_refs"] is None

    for kwargs in (
        {"file_path": "main.py", "fields": ["not-a-field"]},
        {"file_path": "main.py", "min_confidence": 2.0},
        {"file_path": "main.py", "relation_direction": "sideways"},
        {"file_path": "../escape.py"},
    ):
        res = await app.call_tool("batho_file", {"repo": "sample", **kwargs})
        assert res.is_error, kwargs

    comm = await app.call_tool(
        "batho_communities",
        {
            "repo": "sample",
            "detail": "summary",
            "include_absorbed": True,
            "community_ids": [0, 1],
            "limit": 10,
            "offset": 0,
            "response_format": "detailed",
        },
    )
    assert not comm.is_error, comm.content

    paged = await app.call_tool(
        "batho_communities",
        {"repo": "sample", "detail": "summary", "limit": 1, "offset": 1},
    )
    assert not paged.is_error, paged.content
