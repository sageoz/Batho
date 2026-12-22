"""tests/unit/modules/storage/test_storage_bundle_manager.py — behaviour-split from tests/unit/modules/storage/test_storage_bundle_manager.py."""

from __future__ import annotations

import json

import tempfile

import zipfile

from pathlib import Path

import pyarrow as pa

import pytest

from batho.modules.storage.arrow_bundle.bundle import resolve_bundle_dir

from batho.modules.storage.arrow_bundle.manager import BathoBundleManager

from batho.modules.storage.arrow_bundle.schemas import (
    BUNDLE_SCHEMA_VERSION,
    COMMUNITIES_SCHEMA,
    FILE_TRACKING_SCHEMA,
    RUNS_SCHEMA,
)

from batho.modules.storage.arrow_bundle.writer import read_ipc_table, write_simple_ipc

from batho.utils.path_sanitizer import PathSecurityError

def _write_tmp_ipc(
    artifact_dir: Path, name: str, rows: list[dict], schema: pa.Schema
) -> Path:
    tmp = artifact_dir / f"{name}.tmp.ipc"
    write_simple_ipc(rows, schema, tmp)
    return tmp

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

class TestManifest:
    def test_load_manifest_missing_returns_default(self, tmp_path):
        """Verify load_manifest returns default values when meta.json is missing.

        Scenario:
            A BathoBundleManager is initialized in a directory without any meta.json file.

        Execution Flow:
            1. Initialize BathoBundleManager.
            2. Call load_manifest.
            3. Verify generation is 0, active_files is empty, and schema_version matches default.

        Expectations:
            - A default manifest structure is returned gracefully without raising errors.
        """
        mgr = BathoBundleManager(tmp_path)
        manifest = mgr.load_manifest()
        assert manifest["generation"] == 0
        assert manifest["active_files"] == {}
        assert manifest["schema_version"] == BUNDLE_SCHEMA_VERSION

    def test_load_manifest_roundtrip(self, tmp_path):
        """Verify load_manifest correctly reads and parses an existing meta.json file.

        Scenario:
            A valid meta.json exists on disk with specific manifest values.

        Execution Flow:
            1. Write a valid JSON object to meta.json with generation 5 and runs file mapping.
            2. Initialize BathoBundleManager.
            3. Load manifest and verify the generation and runs path are returned correctly.

        Expectations:
            - The returned dictionary matches the values in the JSON file.
        """
        mgr = BathoBundleManager(tmp_path)
        data = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "generation": 5,
            "active_files": {"runs": "runs.v5.ipc"},
            "last_run_uuid": "r5",
        }
        (tmp_path / "meta.json").write_text(json.dumps(data))
        manifest = mgr.load_manifest()
        assert manifest["generation"] == 5
        assert manifest["active_files"]["runs"] == "runs.v5.ipc"

    def test_load_manifest_corrupted_returns_default(self, tmp_path):
        """Verify load_manifest returns default values when meta.json is corrupted.

        Scenario:
            An invalid/corrupted JSON file is written as meta.json.

        Execution Flow:
            1. Write invalid JSON content to meta.json.
            2. Initialize BathoBundleManager and call load_manifest.
            3. Verify generation is 0, returning default manifest.

        Expectations:
            - The manager handles JSON parsing errors gracefully and defaults the manifest.
        """
        (tmp_path / "meta.json").write_text("not valid json{{")
        mgr = BathoBundleManager(tmp_path)
        manifest = mgr.load_manifest()
        assert manifest["generation"] == 0


class TestCommitPatch:
    def test_first_commit_generation_1(self, tmp_path):
        """Verify the first committed patch has generation 1 and moves files correctly.

        Scenario:
            A new patch is committed in a fresh BathoBundleManager repository.

        Execution Flow:
            1. Write temporary IPC data for "runs".
            2. Call commit_patch with the temp file mapping.
            3. Assert the returned generation is 1.
            4. Verify the file is renamed to `runs.v1.ipc` and the temporary file is deleted.

        Expectations:
            - The patch is successfully committed with generation 1.
            - Temporary files are correctly cleaned up/renamed.
        """
        mgr = BathoBundleManager(tmp_path)
        tmp = _write_tmp_ipc(tmp_path, "runs", [_run_row("r1")], RUNS_SCHEMA)
        gen = mgr.commit_patch({"runs": tmp}, "r1")
        assert gen == 1
        assert (tmp_path / "runs.v1.ipc").exists()
        assert not (tmp_path / "runs.tmp.ipc").exists()

    def test_manifest_updated_atomically(self, tmp_path):
        """Verify the manifest is updated atomically when committing a patch.

        Scenario:
            A patch is committed and we inspect the resulting meta.json file.

        Execution Flow:
            1. Write temporary IPC data and call commit_patch.
            2. Load the manifest and assert generation is 1, last_run_uuid matches the run, and the active files dictionary points to `runs.v1.ipc`.

        Expectations:
            - meta.json is updated with correct metadata reflecting the committed patch.
        """
        mgr = BathoBundleManager(tmp_path)
        tmp = _write_tmp_ipc(tmp_path, "runs", [_run_row("r1")], RUNS_SCHEMA)
        mgr.commit_patch({"runs": tmp}, "r1")

        manifest = mgr.load_manifest()
        assert manifest["generation"] == 1
        assert manifest["last_run_uuid"] == "r1"
        assert manifest["active_files"]["runs"] == "runs.v1.ipc"

    def test_second_commit_increments_generation(self, tmp_path):
        """Verify a second commit increments the generation count.

        Scenario:
            Two successive patches are committed.

        Execution Flow:
            1. Commit the first patch for "r1" and verify it completes.
            2. Commit a second patch for "r2".
            3. Assert the returned generation is 2.
            4. Verify `runs.v2.ipc` exists and is referenced as the active file.

        Expectations:
            - Generations increment sequentially.
            - The manifest's active files point to the latest generation version.
        """
        mgr = BathoBundleManager(tmp_path)
        tmp1 = _write_tmp_ipc(tmp_path, "runs", [_run_row("r1")], RUNS_SCHEMA)
        mgr.commit_patch({"runs": tmp1}, "r1")

        tmp2 = _write_tmp_ipc(tmp_path, "runs", [_run_row("r2")], RUNS_SCHEMA)
        gen = mgr.commit_patch({"runs": tmp2}, "r2")
        assert gen == 2
        assert (tmp_path / "runs.v2.ipc").exists()
        manifest = mgr.load_manifest()
        assert manifest["active_files"]["runs"] == "runs.v2.ipc"

    def test_multi_stream_commit(self, tmp_path):
        """Verify committing multiple streams in a single patch updates manifest references for all.

        Scenario:
            A patch contains modifications for both "runs" and "file_tracking" streams.

        Execution Flow:
            1. Write temporary files for both "runs" and "file_tracking".
            2. Call commit_patch with both files mapped.
            3. Verify both streams are recorded in the active files dictionary of the loaded manifest.

        Expectations:
            - Multiple files/tables can be updated and committed atomically.
        """
        mgr = BathoBundleManager(tmp_path)
        runs_tmp = _write_tmp_ipc(tmp_path, "runs", [_run_row("r1")], RUNS_SCHEMA)
        ft_tmp = _write_tmp_ipc(tmp_path, "file_tracking", [], FILE_TRACKING_SCHEMA)
        mgr.commit_patch({"runs": runs_tmp, "file_tracking": ft_tmp}, "r1")

        manifest = mgr.load_manifest()
        assert "runs" in manifest["active_files"]
        assert "file_tracking" in manifest["active_files"]

    def test_active_path_returns_correct_file(self, tmp_path):
        """Verify active_path returns the path to the currently active generation's file.

        Scenario:
            A stream has been committed and is active.

        Execution Flow:
            1. Commit a patch for "runs".
            2. Call active_path for "runs".
            3. Assert the returned path matches `runs.v1.ipc`.

        Expectations:
            - The active file path is successfully resolved.
        """
        mgr = BathoBundleManager(tmp_path)
        tmp = _write_tmp_ipc(tmp_path, "runs", [_run_row("r1")], RUNS_SCHEMA)
        mgr.commit_patch({"runs": tmp}, "r1")

        path = mgr.active_path("runs")
        assert path is not None
        assert path.name == "runs.v1.ipc"

    def test_active_path_missing_table_returns_none(self, tmp_path):
        """Verify active_path returns None if the table is not tracked.

        Scenario:
            Querying the active file path for a non-existent or untracked table.

        Execution Flow:
            1. Initialize BathoBundleManager.
            2. Call active_path with "agent_views".
            3. Assert that the returned path is None.

        Expectations:
            - Returns None for tables with no active committed files.
        """
        mgr = BathoBundleManager(tmp_path)
        assert mgr.active_path("agent_views") is None


class TestGarbageCollect:
    def test_gc_deletes_orphaned_ipc(self, tmp_path):
        """Verify garbage_collect deletes old, unreferenced IPC generations.

        Scenario:
            Two sequential commits exist, leaving the first commit's IPC files orphaned.

        Execution Flow:
            1. Commit generation 1, creating `runs.v1.ipc`.
            2. Commit generation 2, creating `runs.v2.ipc` (manifest is updated to generation 2).
            3. Call garbage_collect.
            4. Assert that `runs.v1.ipc` is deleted while `runs.v2.ipc` remains on disk.

        Expectations:
            - Only files not referenced by the current manifest are deleted.
            - Exactly one orphaned file is removed.
        """
        mgr = BathoBundleManager(tmp_path)
        tmp1 = _write_tmp_ipc(tmp_path, "runs", [_run_row("r1")], RUNS_SCHEMA)
        mgr.commit_patch({"runs": tmp1}, "r1")

        tmp2 = _write_tmp_ipc(tmp_path, "runs", [_run_row("r2")], RUNS_SCHEMA)
        mgr.commit_patch({"runs": tmp2}, "r2")

        assert (tmp_path / "runs.v1.ipc").exists()
        assert (tmp_path / "runs.v2.ipc").exists()

        deleted = mgr.garbage_collect()
        assert deleted == 1
        assert not (tmp_path / "runs.v1.ipc").exists()
        assert (tmp_path / "runs.v2.ipc").exists()

    def test_gc_no_orphans_returns_zero(self, tmp_path):
        """Verify garbage_collect returns 0 and deletes nothing when no orphaned files exist.

        Scenario:
            Only the active files are present on disk.

        Execution Flow:
            1. Commit generation 1.
            2. Call garbage_collect.
            3. Assert that it returns 0.

        Expectations:
            - No active files are deleted.
        """
        mgr = BathoBundleManager(tmp_path)
        tmp = _write_tmp_ipc(tmp_path, "runs", [_run_row("r1")], RUNS_SCHEMA)
        mgr.commit_patch({"runs": tmp}, "r1")

        deleted = mgr.garbage_collect()
        assert deleted == 0

    def test_gc_empty_dir_returns_zero(self, tmp_path):
        """Verify garbage_collect returns 0 when the directory is empty.

        Scenario:
            GC is called on a fresh manager directory.

        Execution Flow:
            1. Initialize manager.
            2. Call garbage_collect.
            3. Assert that it returns 0.

        Expectations:
            - No operations/errors occur when no files exist.
        """
        mgr = BathoBundleManager(tmp_path)
        assert mgr.garbage_collect() == 0

    def test_gc_preserves_scratch_tmp_ipc(self, tmp_path):
        """Verify garbage_collect does NOT delete un-stamped scratch .ipc files."""
        mgr = BathoBundleManager(tmp_path)
        tmp = _write_tmp_ipc(tmp_path, "runs", [_run_row("r1")], RUNS_SCHEMA)
        mgr.commit_patch({"runs": tmp}, "r1")

        scratch_path = tmp_path / "communities.tmp.ipc"
        write_simple_ipc(
            [], RUNS_SCHEMA, scratch_path
        )  # any schema; content irrelevant
        assert scratch_path.exists()

        mgr.garbage_collect()
        assert scratch_path.exists(), "scratch .ipc was deleted by garbage_collect"

    def test_gc_preserves_versioned_simple_table(self, tmp_path):
        """Verify a versioned side-table committed via update_simple_table survives GC."""
        mgr = BathoBundleManager(tmp_path)
        tmp1 = _write_tmp_ipc(tmp_path, "runs", [_run_row("r1")], RUNS_SCHEMA)
        mgr.commit_patch({"runs": tmp1}, "r1")

        comm_tmp = tmp_path / "communities.tmp.ipc"
        write_simple_ipc([], COMMUNITIES_SCHEMA, comm_tmp)
        mgr.update_simple_table("communities", comm_tmp, "r1")

        tmp2 = _write_tmp_ipc(tmp_path, "runs", [_run_row("r2")], RUNS_SCHEMA)
        mgr.commit_patch({"runs": tmp2}, "r2")

        deleted = mgr.garbage_collect()
        assert deleted == 1
        assert not (tmp_path / "runs.v1.ipc").exists()
        assert (tmp_path / "runs.v3.ipc").exists()
        manifest = mgr.load_manifest()
        assert manifest["active_files"]["communities"] == "communities.v2.ipc"
        assert (tmp_path / "communities.v2.ipc").exists()
        assert not (tmp_path / "communities.ipc").exists()
