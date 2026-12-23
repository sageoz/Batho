"""Integration coverage for FixEngine's graph phase on a built artifact."""

from __future__ import annotations

from pathlib import Path

from batho.modules.integrity import CheckStatus, FixEngine
from tests.support.mcp_fixtures import built_artifact, sample_repo  # noqa: F401


def test_fix_engine_graph_phase_dry_run_on_built_artifact(
    built_artifact: Path,
) -> None:
    result = FixEngine(
        root=built_artifact, dry_run=True, deep_mode=True, target="graph"
    ).run()
    assert result.bundle_dir
    assert len(result.check_results) == 1
    report = result.check_results[0]
    assert report.phase == "graph"
    assert report.status == CheckStatus.PASSED, report.issues
    assert result.summary.checks_passed == 1
    assert result.summary.exit_code == 0


def test_fix_engine_parallel_all_phases_on_built_artifact(
    built_artifact: Path,
) -> None:
    result = FixEngine(
        root=built_artifact, dry_run=True, target="all", parallel=True
    ).run()
    phases = {r.phase for r in result.check_results}
    assert phases == {"bundle", "state", "blobs", "graph"}
    assert result.summary.total_checks == 4
