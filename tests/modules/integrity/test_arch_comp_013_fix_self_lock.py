"""ARCH-COMP-013: fix's own lock must not mark recent running rows as stuck."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from batho.modules.integrity.checkers.state_checker import StateConsistencyChecker
from batho.modules.storage.arrow_bundle.bundle import BathoBundle
from batho.modules.storage.arrow_bundle.schemas import RUNS_SCHEMA
from batho.modules.storage.arrow_bundle.writer import read_ipc_table, write_simple_ipc
from batho.utils.file_io import InterProcessLock


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    return root


def _make_running_run(root: Path, run_uuid: str, started_at: str | None = None) -> None:
    bundle = BathoBundle(root)
    bundle.create_run(run_uuid, root_path=str(root))
    if started_at is not None:
        active = bundle._manager.active_path("runs")
        assert active is not None
        rows = read_ipc_table(active).to_pylist()
        for row in rows:
            if row["run_uuid"] == run_uuid:
                row["started_at"] = started_at
        tmp = bundle.artifact_dir / "runs.rewrite.tmp.ipc"
        write_simple_ipc(rows, RUNS_SCHEMA, tmp)
        bundle.update_simple_table("runs", tmp, run_uuid)


def test_arch_comp_013_lock_api_reports_self_held_lock(tmp_path: Path) -> None:
    lock_file = tmp_path / "batho.lock"
    lock = InterProcessLock(lock_file)
    assert InterProcessLock.is_locked(lock_file) is False
    with lock:
        assert InterProcessLock.is_held_by_current_process(lock_file) is True
        assert InterProcessLock.is_locked_by_other(lock_file) is False
        assert InterProcessLock.is_locked(lock_file) is True
    assert InterProcessLock.is_held_by_current_process(lock_file) is False
    assert InterProcessLock.is_locked(lock_file) is False


def test_arch_comp_013_self_locked_checker_does_not_fail_recent_running_run(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _make_running_run(root, "fresh-run")
    bundle = BathoBundle(root)

    lock = InterProcessLock(root / ".batho" / "batho.lock")
    with lock:
        report = StateConsistencyChecker(bundle, dry_run=False).run()

    assert not [issue for issue in report.issues if issue.type == "stuck_run"]
    assert bundle.get_run("fresh-run")["status"] == "running"


def test_arch_comp_013_self_locked_checker_still_fails_old_running_run(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    old_started = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    _make_running_run(root, "old-run", started_at=old_started)
    bundle = BathoBundle(root)

    lock = InterProcessLock(root / ".batho" / "batho.lock")
    with lock:
        report = StateConsistencyChecker(bundle, dry_run=False).run()

    issues = [issue for issue in report.issues if issue.type == "stuck_run"]
    assert len(issues) == 1
    assert bundle.get_run("old-run")["status"] == "failed"


def test_arch_comp_013_cmd_fix_does_not_auto_fail_recent_running_run(
    tmp_path: Path, capsys
) -> None:
    from batho.cli.fix import cmd_fix

    root = _repo(tmp_path)
    _make_running_run(root, "cli-fresh-run")
    args = argparse.Namespace(
        root=root,
        deep=False,
        dry_run=False,
        target="state",
        phase=None,
        parallel=False,
        verbose=False,
        format="json",
        output=tmp_path / "fix-report.json",
    )

    exit_code = cmd_fix(args)
    capsys.readouterr()

    assert exit_code == 0
    fresh = BathoBundle(root)
    assert fresh.get_run("cli-fresh-run")["status"] == "running"
    report = json.loads((tmp_path / "fix-report.json").read_text(encoding="utf-8"))
    assert report["summary"]["repairs_attempted"] == 0
