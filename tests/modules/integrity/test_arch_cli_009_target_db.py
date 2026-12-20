"""ARCH-CLI-009 regression: target db maps to bundle; unknown targets fail loudly."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.modules.integrity.engine import FixEngine
from batho.modules.storage.arrow_bundle.bundle import BathoBundle


def _bootstrap_bundle(root: Path) -> None:
    db = BathoBundle(root)
    run_uuid = "build_arch_cli_009"
    db.create_run(run_uuid, root_path=str(root))
    db.complete_run(
        run_uuid, entity_count=0, rel_count=0, file_count=0, duration_ms=1
    )
    db.close()


def test_arch_cli_009_target_db_schedules_bundle_phase(tmp_path: Path):
    _bootstrap_bundle(tmp_path)

    result = FixEngine(root=tmp_path, dry_run=True, target="db").run()

    assert [report.phase for report in result.check_results] == ["bundle"]
    assert result.summary.total_checks >= 1
    assert result.summary.checks_passed >= 1


def test_arch_cli_009_unknown_target_and_phase_fail_loudly(tmp_path: Path):
    _bootstrap_bundle(tmp_path)

    with pytest.raises(ValueError):
        FixEngine(root=tmp_path, dry_run=True, target="not-a-phase").run()
    with pytest.raises(ValueError):
        FixEngine(root=tmp_path, dry_run=True, phase=99).run()
