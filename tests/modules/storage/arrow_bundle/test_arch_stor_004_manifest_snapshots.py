"""Storage Wave 2E tests for manifest snapshot semantics (ARCH-STOR-004).

Invariants:
- ``load_manifest`` returns an isolated snapshot; caller mutation cannot poison
  the manager's private cache or later callers.
- A concurrent reader never observes uncommitted manifest mutations.
- A ``BathoBundle`` shares one manager (and manifest state) with its reader.
"""

from __future__ import annotations

import json
import threading

from batho.modules.storage.arrow_bundle.bundle import BathoBundle
from batho.modules.storage.arrow_bundle.manager import BathoBundleManager
from batho.modules.storage.arrow_bundle.schemas import BUNDLE_SCHEMA_VERSION, RUNS_SCHEMA
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc


def _run_row(uuid: str) -> dict:
    return {
        "run_uuid": uuid,
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "started_at": "2024-01-01T00:00:00Z",
        "completed_at": None,
        "status": "completed",
        "git_commit": None,
        "git_branch": None,
        "root_path": "/tmp/repo",
        "entity_count": 0,
        "rel_count": 0,
        "file_count": 0,
        "duration_ms": None,
        "error_message": None,
    }


def test_arch_stor_004_load_manifest_returns_isolated_snapshot(tmp_path):
    meta = tmp_path / "meta.json"
    meta.write_text(
        json.dumps(
            {
                "schema_version": BUNDLE_SCHEMA_VERSION,
                "generation": 1,
                "active_files": {"runs": "runs.v1.ipc"},
                "last_run_uuid": "r1",
            }
        ),
        encoding="utf-8",
    )
    mgr = BathoBundleManager(tmp_path)

    first = mgr.load_manifest()
    first["generation"] = 99
    first["active_files"]["runs"] = "evil.v99.ipc"
    first["active_files"]["injected"] = "injected.v1.ipc"

    second = mgr.load_manifest()
    assert second["generation"] == 1
    assert second["active_files"] == {"runs": "runs.v1.ipc"}


def test_arch_stor_004_concurrent_reader_never_sees_uncommitted_generation(tmp_path):
    mgr = BathoBundleManager(tmp_path)
    tmp1 = tmp_path / "runs.tmp.ipc"
    write_simple_ipc([_run_row("r1")], RUNS_SCHEMA, tmp1)
    mgr.commit_patch({"runs": tmp1}, "r1")

    tmp2 = tmp_path / "runs2.tmp.ipc"
    write_simple_ipc([_run_row("r2")], RUNS_SCHEMA, tmp2)

    entered_write = threading.Event()
    release_write = threading.Event()
    real_write = mgr._write_manifest_atomic

    def blocking_write(manifest: dict) -> None:
        entered_write.set()
        assert release_write.wait(timeout=5), "writer was never released"
        real_write(manifest)

    mgr._write_manifest_atomic = blocking_write  # type: ignore[method-assign]

    errors: list[BaseException] = []

    def _commit() -> None:
        try:
            mgr.commit_patch({"runs": tmp2}, "r2")
        except BaseException as exc:  # pragma: no cover - surfaced in assertion
            errors.append(exc)

    writer = threading.Thread(target=_commit)
    writer.start()
    try:
        assert entered_write.wait(timeout=5)
        snapshot = mgr.load_manifest()
        assert snapshot["generation"] == 1
        assert snapshot["active_files"]["runs"] == "runs.v1.ipc"
        on_disk = json.loads((tmp_path / "meta.json").read_text(encoding="utf-8"))
        assert on_disk["generation"] == 1
    finally:
        release_write.set()
        writer.join(timeout=10)
    assert not writer.is_alive()
    assert errors == []
    assert mgr.load_manifest()["generation"] == 2


def test_arch_stor_004_bundle_reader_shares_manager(tmp_path):
    db = BathoBundle(tmp_path)
    assert db._reader._manager is db._manager
