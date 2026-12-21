"""ARCH-COMP-015: sequential phase runners isolate crashes per phase."""

from __future__ import annotations

import argparse
from pathlib import Path

from batho.modules.integrity.checkers.bundle_checker import BundleHealthChecker
from batho.modules.integrity.checkers.graph_checker import GraphSyncChecker
from batho.modules.integrity.engine import FixEngine
from batho.modules.integrity.models import CheckStatus, Severity
from batho.modules.storage.arrow_bundle.bundle import BathoBundle


def _make_bundle(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    db = BathoBundle(root)
    db.create_run("r1", root_path=str(root))
    db.complete_run("r1", entity_count=0, file_count=0)


def test_arch_comp_015_phase_one_crash_returns_report(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "repo"
    _make_bundle(root)

    def _boom(self):
        raise RuntimeError("malformed meta boom")

    monkeypatch.setattr(BundleHealthChecker, "run", _boom)
    result = FixEngine(root=root, target="all", parallel=False).run()

    reports = {report.phase: report for report in result.check_results}
    assert reports["bundle"].status == CheckStatus.FAILED
    issue = reports["bundle"].issues[0]
    assert issue.type == "runner_error"
    assert issue.severity == Severity.ERROR
    assert "malformed meta boom" in issue.description
    assert reports["state"].status == CheckStatus.SKIPPED
    assert reports["blobs"].status == CheckStatus.SKIPPED
    assert reports["graph"].status == CheckStatus.SKIPPED
    assert result.summary.exit_code == 1


def test_arch_comp_015_late_phase_crash_preserves_earlier_reports(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "repo"
    _make_bundle(root)

    def _boom(self):
        raise RuntimeError("graph runner exploded")

    monkeypatch.setattr(GraphSyncChecker, "run", _boom)
    result = FixEngine(root=root, target="all", parallel=False).run()

    reports = {report.phase: report for report in result.check_results}
    assert reports["bundle"].status != CheckStatus.SKIPPED
    assert reports["state"].status != CheckStatus.SKIPPED
    assert reports["blobs"].status != CheckStatus.SKIPPED
    assert reports["graph"].status == CheckStatus.FAILED
    assert reports["graph"].issues[0].type == "runner_error"
    assert "graph runner exploded" in reports["graph"].issues[0].description


def test_arch_comp_015_cmd_fix_reports_runner_crash(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from batho.cli.fix import cmd_fix

    root = tmp_path / "repo"
    _make_bundle(root)

    def _boom(self):
        raise RuntimeError("dead phase")

    monkeypatch.setattr(BundleHealthChecker, "run", _boom)
    args = argparse.Namespace(
        root=root,
        deep=False,
        dry_run=False,
        target="all",
        phase=None,
        parallel=False,
        verbose=False,
        format="text",
        output=None,
    )

    exit_code = cmd_fix(args)

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "Phase execution crashed: dead phase" in captured.out
