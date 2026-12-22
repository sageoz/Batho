"""Integration coverage for changes filters, summary formatting, and errors."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.integration.mcp.test_mcp_merged_admin_and_views import _app


@pytest.mark.asyncio
async def test_changes_filters_community_toggle_and_summary(
    patched_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, patched_artifact)
    no_communities = await app.call_tool(
        "batho_changes",
        {"repo": "sample", "include_community_impact": False, "response_format": "detailed"},
    )
    assert not no_communities.is_error, no_communities.content
    sc = no_communities.structured_content
    assert sc["affected_communities"] == []
    assert "### Changes" in no_communities.content[0].text

    summary = await app.call_tool(
        "batho_changes",
        {"repo": "sample", "summary_only": True, "response_format": "concise"},
    )
    assert not summary.is_error
    assert "changes" not in summary.structured_content
    assert "(omitted; summary_only=true)" in summary.content[0].text

    filtered_none = await app.call_tool(
        "batho_changes",
        {
            "repo": "sample",
            "entity_type": "CLASS",
            "file_path": "utils.py",
        },
    )
    assert not filtered_none.is_error
    assert filtered_none.structured_content["changes"] == []
    assert filtered_none.structured_content["stats"]["total"] == 0
    assert filtered_none.structured_content["meta"]["applied_filters"]["entity_type"] == "CLASS"
    assert "### Changes (0)" in filtered_none.content[0].text


@pytest.mark.asyncio
async def test_changes_range_errors_and_to_bound(
    patched_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, patched_artifact)
    from batho.modules.storage.arrow_bundle.reader import BathoBundleReader

    reader = BathoBundleReader(patched_artifact / ".batho" / "artifact")
    run_ids = [str(r["run_uuid"]) for r in reader._get_table("runs").to_pylist()]
    builds = [r for r in run_ids if r.startswith("build_")]
    patches = [r for r in run_ids if r.startswith("patch_")]
    assert builds and patches

    to_only = await app.call_tool(
        "batho_changes", {"repo": "sample", "to_run_id": builds[0]}
    )
    assert not to_only.is_error, to_only.content
    assert len(to_only.structured_content["runs"]) >= 1
    assert to_only.structured_content["meta"]["applied_filters"]["to_run_id"] == builds[0]

    inverted = await app.call_tool(
        "batho_changes",
        {"repo": "sample", "since": patches[-1], "to_run_id": builds[0]},
    )
    assert inverted.is_error
    assert "Empty run range" in inverted.structured_content["message"]
