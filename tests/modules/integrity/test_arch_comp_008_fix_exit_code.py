"""ARCH-COMP-008: FixSummary.exit_code reflects genuinely unresolved issues."""

from __future__ import annotations

from pathlib import Path

from batho.modules.integrity.checkers.bundle_checker import BundleHealthChecker
from batho.modules.integrity.engine import FixEngine, FixSummary
from batho.modules.integrity.models import (
    CheckReport,
    CheckStatus,
    Issue,
    RepairResult,
    Severity,
    unresolved_issue_counts,
)
from batho.modules.storage.arrow_bundle.bundle import BathoBundle


def test_arch_comp_008_repaired_critical_does_not_fail_summary() -> None:
    summary = FixSummary(
        findings_critical=1, repairs_attempted=1, repairs_successful=1
    )
    assert summary.exit_code == 0


def test_arch_comp_008_unattempted_error_still_fails_summary() -> None:
    summary = FixSummary(findings_error=1, repairs_attempted=0)
    assert summary.exit_code == 1


def test_arch_comp_008_unrepaired_critical_is_exit_two() -> None:
    summary = FixSummary(findings_critical=1)
    assert summary.exit_code == 2


def test_arch_comp_008_tracked_unresolved_counts_override_aggregates() -> None:
    repaired_summary = FixSummary(
        findings_critical=2,
        findings_error=1,
        repairs_attempted=3,
        repairs_successful=3,
        unresolved_critical=0,
        unresolved_error=0,
    )
    assert repaired_summary.exit_code == 0

    error_summary = FixSummary(
        findings_critical=1,
        repairs_attempted=1,
        repairs_successful=0,
        unresolved_critical=0,
        unresolved_error=1,
    )
    assert error_summary.exit_code == 1

    critical_summary = FixSummary(
        unresolved_critical=1,
        unresolved_error=3,
    )
    assert critical_summary.exit_code == 2


def test_arch_comp_008_unresolved_issue_counts_match_repairs() -> None:
    repaired_issue = Issue(
        type="t", severity=Severity.CRITICAL, description="repaired"
    )
    unrepaired_issue = Issue(
        type="t", severity=Severity.ERROR, description="unrepaired"
    )
    failed_repair_issue = Issue(
        type="t", severity=Severity.ERROR, description="failed repair"
    )
    warning_issue = Issue(
        type="t", severity=Severity.WARNING, description="warning"
    )
    report = CheckReport(
        phase="blobs",
        status=CheckStatus.FIXED,
        issues=[repaired_issue, unrepaired_issue, failed_repair_issue, warning_issue],
        repairs=[
            RepairResult(issue=repaired_issue, success=True),
            RepairResult(
                issue=failed_repair_issue,
                success=False,
                error="nope",
            ),
        ],
    )

    assert unresolved_issue_counts([report]) == (0, 2)


def _make_bundle(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    db = BathoBundle(root)
    db.create_run("r1", root_path=str(root))
    db.complete_run("r1", entity_count=0, file_count=0)


def test_arch_comp_008_engine_sets_unresolved_error_exit_code(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "repo"
    _make_bundle(root)
    issue = Issue(
        type="corrupt_ipc_file",
        severity=Severity.ERROR,
        description="unrepairable error",
    )

    def _run(self):
        return CheckReport(
            phase="bundle",
            status=CheckStatus.FAILED,
            issues=[issue],
        )

    monkeypatch.setattr(BundleHealthChecker, "run", _run)
    result = FixEngine(root=root, target="db", parallel=False).run()

    assert result.summary.unresolved_error == 1
    assert result.summary.unresolved_critical == 0
    assert result.summary.exit_code == 1


def test_arch_comp_008_engine_repaired_critical_exits_zero(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "repo"
    _make_bundle(root)
    issue = Issue(
        type="orphaned_ipc_files",
        severity=Severity.CRITICAL,
        description="repaired critical",
    )

    def _run(self):
        return CheckReport(
            phase="bundle",
            status=CheckStatus.FIXED,
            issues=[issue],
            repairs=[RepairResult(issue=issue, success=True, rows_affected=1)],
        )

    monkeypatch.setattr(BundleHealthChecker, "run", _run)
    result = FixEngine(root=root, target="db", parallel=False).run()

    assert result.summary.unresolved_critical == 0
    assert result.summary.unresolved_error == 0
    assert result.summary.exit_code == 0
