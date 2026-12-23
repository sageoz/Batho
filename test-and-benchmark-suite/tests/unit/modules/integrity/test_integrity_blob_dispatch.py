"""tests/modules/integrity/test_arch_comp_002_blob_dispatch.py — ARCH-COMP-002.

BlobIntegrityChecker must emit a repair strategy that BlobRepairer actually
handles, repairs must be row/column precise, and the overbroad whole-run
changelog deletion must not survive.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from batho.modules.integrity.checkers.blob_checker import BlobIntegrityChecker
from batho.modules.integrity.models import CheckStatus, Issue, Severity
from batho.modules.integrity.repairers.blob_repairer import BlobRepairer
from batho.modules.storage.arrow_bundle.schemas import RUN_ARTIFACTS_SCHEMA
from batho.modules.storage.arrow_bundle.writer import read_ipc_table, write_simple_ipc


class _FakeReader:
    def __init__(self, runs, rows):
        self._runs = runs
        self._rows = rows
        self.invalidated: list[str] = []

    def get_all_runs(self):
        return list(self._runs)

    def get_run_artifacts(self, run_uuid):
        return self._rows.get(run_uuid)

    def get_file_changelog_raw(self, **_kwargs):
        return self._changelog_rows

    def invalidate(self, name: str):
        self.invalidated.append(name)


class _FakeManager:
    def __init__(self, active: dict[str, Path]):
        self._active = active
        self.commits: list[tuple[dict[str, Path], str]] = []

    def commit_patch(self, updates: dict[str, Path], run_uuid: str) -> int:
        self.commits.append((dict(updates), run_uuid))
        for name, tmp_path in updates.items():
            dest = self._active[name]
            shutil.copyfile(tmp_path, dest)
        return 1


class _FakeDB:
    def __init__(self, tmp_path: Path, rows: list[dict], changelog=None):
        self._artifact_dir = tmp_path
        run_path = tmp_path / "run_artifacts.ipc"
        write_simple_ipc(rows, RUN_ARTIFACTS_SCHEMA, run_path)
        self._active = {"run_artifacts": run_path}
        self._reader = _FakeReader(
            [{"run_uuid": r["run_uuid"], "status": "completed"} for r in rows],
            {r["run_uuid"]: r for r in rows},
        )
        self._reader._changelog_rows = changelog or []
        self._manager = _FakeManager(self._active)

    def _active_or_empty(self, name: str) -> Path:
        return self._active.get(name, self._artifact_dir / f"{name}.missing.ipc")

    def get_file_tracking(self, file_path):
        return None

    def upsert_file_tracking(self, rows):
        return len(rows)


def _artifact_row(run_uuid: str, overview: str | None, telemetry: str | None) -> dict:
    return {
        "run_uuid": run_uuid,
        "context_overview_json": overview,
        "telemetry_json": telemetry,
        "structural_json": None,
        "security_audit_json": None,
        "artifact_payload_json": None,
        "delta_stats_json": None,
        "rule_stats_json": None,
        "enrich_profile_json": None,
        "enrich_score_json": None,
        "community_review_json": None,
        "plugin_report_json": None,
        "created_at": "2026-12-20T00:00:00+00:00",
    }


def test_checker_emits_repairable_strategy_and_repairs_only_corrupt_cell(
    tmp_path: Path,
):
    rows = [
        _artifact_row("run-1", "{broken json", '{"ok": true}'),
        _artifact_row("run-2", '{"keep": 1}', '{"keep": 2}'),
    ]
    db = _FakeDB(tmp_path, rows)
    checker = BlobIntegrityChecker(db, dry_run=False, deep=True)
    report = checker.run()

    corrupt = [i for i in report.issues if i.type == "corrupt_artifact_blob"]
    assert len(corrupt) == 1
    issue = corrupt[0]
    assert issue.identifier == {
        "run_uuid": "run-1",
        "column": "context_overview_json",
    }
    assert issue.repair_strategy == "clear_corrupt_run_artifact"
    assert len(report.repairs) == 1
    repair = report.repairs[0]
    assert repair.success is True, repair.error
    assert report.status == CheckStatus.FIXED
    assert "run_artifacts" in db._reader.invalidated

    table = read_ipc_table(db._active["run_artifacts"]).to_pylist()
    by_run = {row["run_uuid"]: row for row in table}
    assert set(by_run) == {"run-1", "run-2"}
    assert by_run["run-1"]["context_overview_json"] is None
    assert by_run["run-1"]["telemetry_json"] == '{"ok": true}'
    assert by_run["run-2"]["context_overview_json"] == '{"keep": 1}'
    assert by_run["run-2"]["telemetry_json"] == '{"keep": 2}'


def test_repairer_rejects_non_whitelisted_column(tmp_path: Path):
    db = _FakeDB(tmp_path, [_artifact_row("run-1", "{}", "{}")])
    repairer = BlobRepairer(db)
    issue = Issue(
        type="corrupt_artifact_blob",
        severity=Severity.ERROR,
        table="run_artifacts",
        identifier={"run_uuid": "run-1", "column": "run_uuid"},
        description="forbidden column",
        repair_strategy="clear_corrupt_run_artifact",
    )
    result = repairer.repair(issue)
    assert result.success is False
    assert "forbidden" in (result.error or "") or "Invalid" in (result.error or "")


def test_overbroad_changelog_deletion_strategy_removed():
    import inspect

    repairer = BlobRepairer(object())
    assert not hasattr(repairer, "repair_changelog")
    source = inspect.getsource(BlobRepairer.repair)
    assert "delete_corrupt_changelog" not in source


def test_corrupt_changelog_reports_without_auto_repair_strategy(tmp_path: Path):
    rows = [_artifact_row("run-1", "{}", "{}")]
    changelog = [
        {"run_uuid": "run-1", "entity_id": "e1", "change_kind": "added"},
        {"run_uuid": "run-1", "entity_id": "", "change_kind": ""},
    ]
    db = _FakeDB(tmp_path, rows, changelog=changelog)
    checker = BlobIntegrityChecker(db, dry_run=False, deep=True)
    report = checker.run()

    issues = [i for i in report.issues if i.type == "corrupt_changelog"]
    assert len(issues) == 1
    assert issues[0].repair_strategy is None
    assert report.repairs == []
