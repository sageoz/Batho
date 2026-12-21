"""ARCH-COMP-017: ReportGenerator markdown format and honest summary lines."""

from __future__ import annotations

import pytest

from batho.modules.integrity.engine import FixResult, FixSummary
from batho.modules.integrity.models import (
    CheckReport,
    CheckStatus,
    Issue,
    RepairResult,
    Severity,
)
from batho.modules.integrity.report import ReportGenerator


def _result(
    summary: FixSummary,
    reports: list[CheckReport] | None = None,
    repairs: list[RepairResult] | None = None,
) -> FixResult:
    return FixResult(
        started_at="2026-01-01T00:00:00+00:00",
        completed_at="2026-01-01T00:00:01+00:00",
        root="/repo",
        bundle_dir="/repo/.batho/artifact",
        mode="quick",
        summary=summary,
        check_results=reports or [],
        repairs=repairs or [],
    )


def test_arch_comp_017_markdown_format_emits_markdown() -> None:
    issue = Issue(
        type="corrupt_row",
        severity=Severity.CRITICAL,
        table="artifact",
        identifier={"id": 1},
        description="critical corruption",
    )
    report = CheckReport(
        phase="blobs",
        status=CheckStatus.FAILED,
        issues=[issue],
    )
    summary = FixSummary(
        checks_passed=1,
        checks_failed=1,
        findings_critical=1,
        unresolved_critical=1,
    )
    result = _result(summary, [report])

    text = ReportGenerator(format="text").generate(result)
    markdown = ReportGenerator(format="markdown").generate(result)

    assert text != markdown
    assert markdown.startswith("# Batho Fix Report")
    assert "## Summary" in markdown
    assert "Checks Passed | 1/2" in markdown
    assert "## Unresolved Issues" in markdown
    assert "critical corruption" in markdown
    assert "orange" not in text


def test_arch_comp_017_fixed_phase_counts_as_passed_in_text_footer() -> None:
    summary = FixSummary(
        checks_passed=1,
        checks_fixed=1,
        findings_warning=1,
        repairs_attempted=1,
        repairs_successful=1,
    )
    result = _result(summary)

    text = ReportGenerator(format="text").generate(result)

    assert "Checks Passed:   2/2" in text
    assert "All checks passed or issues were fixed!" in text


def test_arch_comp_017_markdown_lists_repairs_and_rejects_unknown_format() -> None:
    issue = Issue(
        type="bad_row",
        severity=Severity.ERROR,
        description="bad row",
    )
    repair = RepairResult(issue=issue, success=True, rows_affected=1)
    report = CheckReport(
        phase="blobs",
        status=CheckStatus.FIXED,
        issues=[issue],
        repairs=[repair],
    )
    summary = FixSummary(
        checks_passed=2,
        checks_fixed=1,
        findings_error=1,
        repairs_attempted=1,
        repairs_successful=1,
        unresolved_critical=0,
        unresolved_error=0,
    )
    result = _result(summary, [report], [repair])

    markdown = ReportGenerator(format="markdown").generate(result)
    assert "## Repairs Made" in markdown
    assert "bad row" in markdown
    assert "3/3" in markdown

    with pytest.raises(ValueError, match="Unknown report format"):
        ReportGenerator(format="yaml")
