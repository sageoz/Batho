"""ARCH-COMP-014: tracking consistency flags only dangling run references."""

from __future__ import annotations

from pathlib import Path

from batho.modules.integrity.checkers.state_checker import StateConsistencyChecker
from batho.modules.storage.arrow_bundle.bundle import BathoBundle


def _track(db: BathoBundle, file_path: str, run_uuid: str, indexed: bool = True) -> None:
    db.upsert_file_tracking(
        [
            {
                "file_path": file_path,
                "content_hash": "h",
                "mtime_ns": 1,
                "inode": None,
                "size": 1,
                "is_indexed": indexed,
                "last_run_id": run_uuid,
            }
        ]
    )


def test_arch_comp_014_known_older_run_is_not_flagged(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    db = BathoBundle(root)
    db.create_run("r1", root_path=str(root))
    db.complete_run("r1", entity_count=1, file_count=1)
    _track(db, "a.py", "r1")
    db.create_run("r2", root_path=str(root))
    db.complete_run("r2", entity_count=1, file_count=1)

    checker = StateConsistencyChecker(db, dry_run=True)
    issues = checker.check_file_tracking_consistency()

    assert issues == []


def test_arch_comp_014_dangling_run_reference_is_flagged(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    db = BathoBundle(root)
    db.create_run("r1", root_path=str(root))
    db.complete_run("r1", entity_count=1, file_count=1)
    _track(db, "a.py", "r1")
    _track(db, "b.py", "ghost-run")
    db.create_run("r2", root_path=str(root))
    db.complete_run("r2", entity_count=1, file_count=1)

    checker = StateConsistencyChecker(db, dry_run=True)
    issues = checker.check_file_tracking_consistency()

    assert [issue.identifier["file_path"] for issue in issues] == ["b.py"]
    assert issues[0].type == "tracking_stale_run_ref"
    assert issues[0].severity.value == "info"
    assert "ghost-run" in issues[0].description


def test_arch_comp_014_unindexed_dangling_row_is_not_flagged(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    db = BathoBundle(root)
    db.create_run("r1", root_path=str(root))
    db.complete_run("r1", entity_count=1, file_count=1)
    _track(db, "b.py", "ghost-run", indexed=False)

    checker = StateConsistencyChecker(db, dry_run=True)

    assert checker.check_file_tracking_consistency() == []
