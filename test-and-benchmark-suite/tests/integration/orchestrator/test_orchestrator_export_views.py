"""Integration coverage for batho export JSON views on a built artifact."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from batho.orchestrator.export import ExportOptions, run_export
from tests.support.mcp_fixtures import built_artifact, sample_repo  # noqa: F401


@pytest.mark.parametrize(
    "view", ["storage", "agent", "overview", "files", "symbols", "dependencies", "rel"]
)
def test_export_json_views_on_built_artifact(
    built_artifact: Path, tmp_path: Path, view: str
) -> None:
    out = tmp_path / f"{view}.json"
    result = run_export(
        ExportOptions(
            root=built_artifact,
            view=view,
            pack=False,
            output=out,
            include_relationships=True,
        )
    )
    assert result.success, result.errors
    assert result.output_path == out
    data = json.loads(out.read_text(encoding="utf-8"))
    if view in ("overview", "files"):
        assert data
    else:
        assert data["view_type"] == view
    if view in ("storage", "agent", "overview", "files"):
        assert data["relationships"]


def test_export_filters_and_default_output(
    built_artifact: Path, tmp_path: Path
) -> None:
    filtered = run_export(
        ExportOptions(
            root=built_artifact,
            pack=False,
            view="symbols",
            filter_pattern="main.py",
            category="source",
            output=tmp_path / "filtered.json",
            format="pretty",
        )
    )
    assert filtered.success, filtered.errors
    assert filtered.file_count == 1
    assert filtered.entity_count >= 1
    data = json.loads((tmp_path / "filtered.json").read_text(encoding="utf-8"))
    assert all(s["file"] == "main.py" for s in data["symbols"])

    empty = run_export(
        ExportOptions(
            root=built_artifact,
            pack=False,
            view="symbols",
            category="test",
            output=tmp_path / "empty.json",
        )
    )
    assert empty.success, empty.errors
    assert empty.file_count == 0

    default_out = run_export(
        ExportOptions(root=built_artifact, pack=False, view="files")
    )
    assert default_out.success, default_out.errors
    assert default_out.output_path == built_artifact.resolve() / "batho_export.json"


def test_export_delta_requires_baseline_and_rejects_bad_view(
    built_artifact: Path, tmp_path: Path
) -> None:
    delta = run_export(
        ExportOptions(
            root=built_artifact,
            pack=False,
            view="delta",
            output=tmp_path / "delta.json",
        )
    )
    assert not delta.success
    assert any("baseline" in err for err in delta.errors)

    bad = run_export(
        ExportOptions(
            root=built_artifact,
            pack=False,
            view="not-a-view",
            output=tmp_path / "bad.json",
        )
    )
    assert not bad.success
    assert any("Unknown view" in err for err in bad.errors)
