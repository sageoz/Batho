"""batho_changes run selection, filters, summary mode, and error contracts.

Exercises the merged changes/history tool over a build+patch artifact:
default latest-run selection, run_id / since / to_run_id ranges, change
filters, summary_only, pagination, response formats, and validation.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from tests.integration.mcp.test_mcp_merged_admin_and_views import _app




def _run_ids(repo: Path) -> list[str]:
    reader = BathoBundleReader(repo / ".batho" / "artifact")
    return [str(r.get("run_uuid") or "") for r in reader._get_table("runs").to_pylist()]


@pytest.mark.asyncio
async def test_default_selects_latest_patch_run(
    patched_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, patched_artifact)
    res = await app.call_tool("batho_changes", {"repo": "sample"})
    assert not res.is_error, res.content
    sc = res.structured_content
    assert sc["runs"]
    assert sc["runs"][0]["run_type"] == "patch"
    assert sc["changes"]
    kinds = {c["change_kind"] for c in sc["changes"]}
    assert kinds <= {"added", "removed", "modified", "renamed"}
    assert sc["stats"]["total"] == len(sc["changes"])
    assert "by_change_kind" in sc["stats"]
    assert "by_entity_type" in sc["stats"]
    assert "affected_communities" in sc
    assert sc["meta"]["pagination"]["total"] == len(sc["changes"])


@pytest.mark.asyncio
async def test_run_id_selection_and_filters(
    patched_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, patched_artifact)
    run_ids = _run_ids(patched_artifact)
    patch_run = next(r for r in run_ids if r.startswith("patch_"))
    by_run = await app.call_tool(
        "batho_changes", {"repo": "sample", "run_id": patch_run}
    )
    assert not by_run.is_error, by_run.content
    sc = by_run.structured_content
    assert sc["runs"][0]["run_uuid"] == patch_run
    assert sc["meta"]["applied_filters"]["run_id"] == patch_run

    added = await app.call_tool(
        "batho_changes",
        {
            "repo": "sample",
            "run_id": patch_run,
            "change_kind": "added",
            "entity_type": "function",
            "file_path": "utils.py",
        },
    )
    assert not added.is_error, added.content
    sc_added = added.structured_content
    assert all(c["change_kind"] == "added" for c in sc_added["changes"])
    assert all(c["entity_type"] == "FUNCTION" for c in sc_added["changes"])
    assert all(c["file_path"] == "utils.py" for c in sc_added["changes"])
    assert sc_added["meta"]["applied_filters"] == {
        "run_id": patch_run,
        "change_kind": "added",
        "entity_type": "FUNCTION",
        "file_path": "utils.py",
    }


@pytest.mark.asyncio
async def test_since_range_and_summary_mode(
    patched_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, patched_artifact)
    run_ids = _run_ids(patched_artifact)
    build_run = next(r for r in run_ids if r.startswith("build_"))
    patch_run = next(r for r in run_ids if r.startswith("patch_"))

    ranged = await app.call_tool(
        "batho_changes",
        {"repo": "sample", "since": build_run, "to_run_id": patch_run},
    )
    assert not ranged.is_error, ranged.content
    assert len(ranged.structured_content["runs"]) >= 2

    summary = await app.call_tool(
        "batho_changes",
        {
            "repo": "sample",
            "since": build_run,
            "summary_only": True,
            "response_format": "detailed",
        },
    )
    assert not summary.is_error, summary.content
    sc = summary.structured_content
    assert sc["summary_only"] is True
    assert "changes" not in sc
    assert sc["stats"]["total"] >= 1

    paged = await app.call_tool(
        "batho_changes", {"repo": "sample", "limit": 1, "offset": 0}
    )
    assert not paged.is_error, paged.content
    sc_paged = paged.structured_content
    assert len(sc_paged["changes"]) <= 1
    assert sc_paged["meta"]["pagination"]["limit"] == 1


@pytest.mark.asyncio
async def test_changes_argument_validation(
    patched_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, patched_artifact)
    run_ids = _run_ids(patched_artifact)
    patch_run = next(r for r in run_ids if r.startswith("patch_"))
    cases: list[tuple[dict[str, Any], str]] = [
        ({"run_id": ""}, "run_id must be a non-empty string"),
        ({"since": ""}, "since must be a non-empty string"),
        ({"to_run_id": ""}, "to_run_id must be a non-empty string"),
        (
            {"run_id": patch_run, "since": patch_run},
            "mutually exclusive",
        ),
        ({"change_kind": "exploded"}, "Invalid change_kind"),
        ({"entity_type": ""}, "entity_type must be a non-empty string"),
        ({"file_path": ""}, "file_path must be a non-empty"),
        ({"run_id": "unknown_run"}, "Unknown run_id"),
        ({"since": "unknown_run"}, "Unknown since"),
    ]
    for kwargs, expected in cases:
        res = await app.call_tool("batho_changes", {"repo": "sample", **kwargs})
        assert res.is_error, f"expected error for {kwargs}"
        message = str(res.structured_content.get("message", ""))
        assert expected in message, f"{kwargs}: {message!r}"
