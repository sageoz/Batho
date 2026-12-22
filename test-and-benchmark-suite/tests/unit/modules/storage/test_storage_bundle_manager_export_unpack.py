"""tests/unit/modules/storage/test_storage_bundle_manager_export_unpack.py — behaviour-split from tests/unit/modules/storage/test_storage_bundle_manager.py."""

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
from tests.unit.modules.storage.test_storage_bundle_manager import _run_row
from tests.unit.modules.storage.test_storage_bundle_manager import _write_tmp_ipc



class TestExportUnpack:
    def _build_bundle(self, artifact_dir: Path) -> BathoBundleManager:
        mgr = BathoBundleManager(artifact_dir)
        tmp = _write_tmp_ipc(artifact_dir, "runs", [_run_row("r1")], RUNS_SCHEMA)
        mgr.commit_patch({"runs": tmp}, "r1")
        return mgr

    def test_export_creates_zip(self, tmp_path):
        """Verify export_artifact packages active files into a ZIP archive.

        Scenario:
            A bundle with committed files is ready to be exported.

        Execution Flow:
            1. Set up a bundle and commit a "runs" table.
            2. Call export_artifact pointing to a target zip path.
            3. Verify the zip file exists and is not empty.

        Expectations:
            - A zip file is created successfully.
        """
        artifact_dir = tmp_path / "artifact"
        artifact_dir.mkdir()
        mgr = self._build_bundle(artifact_dir)

        zip_path = tmp_path / "export.batho"
        mgr.export_artifact(zip_path)
        assert zip_path.exists()
        assert zip_path.stat().st_size > 0

    def test_export_zip_contains_manifest_and_ipc_zst(self, tmp_path):
        """Verify the exported ZIP contains manifest.json and compressed zstd files.

        Scenario:
            An export has been successfully performed.

        Execution Flow:
            1. Export active bundle files to a zip.
            2. Open the ZIP archive and read its file list.
            3. Assert `manifest.json` and `.ipc.zst` files exist in the archive.

        Expectations:
            - Exported archive conforms to the specified file list format.
        """
        artifact_dir = tmp_path / "artifact"
        artifact_dir.mkdir()
        mgr = self._build_bundle(artifact_dir)

        zip_path = tmp_path / "export.batho"
        mgr.export_artifact(zip_path)

        with zipfile.ZipFile(zip_path, "r") as zf:
            names = zf.namelist()
        assert "manifest.json" in names
        assert any(n.endswith(".ipc.zst") for n in names)

    def test_export_empty_bundle_raises(self, tmp_path):
        """Verify export_artifact raises RuntimeError when trying to export an empty bundle.

        Scenario:
            Attempting to export a bundle with zero active files.

        Execution Flow:
            1. Initialize an empty BathoBundleManager.
            2. Call export_artifact.
            3. Assert that a RuntimeError is raised matching "No active artifact files".

        Expectations:
            - Aborts export with an appropriate error message.
        """
        mgr = BathoBundleManager(tmp_path)
        with pytest.raises(RuntimeError, match="No active artifact files"):
            mgr.export_artifact(tmp_path / "out.batho")

    def test_unpack_roundtrip(self, tmp_path):
        """Verify unpack_artifact extracts and registers files back into another manager directory.

        Scenario:
            A bundle is exported to a zip file, and then unpacked into a new destination directory.

        Execution Flow:
            1. Create a bundle, commit a run, and export it.
            2. Initialize a destination manager.
            3. Call unpack_artifact with the exported zip.
            4. Verify the unpacked manifest is returned and the active path of "runs" is resolved.

        Expectations:
            - The round-trip export and unpack operations reconstruct the bundle successfully.
        """
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        mgr = self._build_bundle(src_dir)

        zip_path = tmp_path / "bundle.batho"
        mgr.export_artifact(zip_path)

        dst_dir = tmp_path / "dst"
        dst_dir.mkdir()
        dst_mgr = BathoBundleManager(dst_dir)
        manifest = dst_mgr.unpack_artifact(zip_path)

        assert manifest["schema_version"] == BUNDLE_SCHEMA_VERSION
        assert "runs" in manifest["active_files"]
        assert dst_mgr.active_path("runs") is not None

    def test_unpack_restores_readable_ipc(self, tmp_path):
        """Verify that unpacked IPC tables are valid and readable.

        Scenario:
            An export zip is unpacked and the resulting IPC files must be read.

        Execution Flow:
            1. Export a bundle containing a run "r1".
            2. Unpack the zip in a destination directory.
            3. Resolve the active "runs" path.
            4. Read the IPC table and verify it has 1 row containing "r1".

        Expectations:
            - Extracted IPC files are uncorrupted and can be loaded back into memory.
        """
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        mgr = self._build_bundle(src_dir)

        zip_path = tmp_path / "bundle.batho"
        mgr.export_artifact(zip_path)

        dst_dir = tmp_path / "dst"
        dst_dir.mkdir()
        dst_mgr = BathoBundleManager(dst_dir)
        dst_mgr.unpack_artifact(zip_path)

        path = dst_mgr.active_path("runs")
        assert path is not None
        table = read_ipc_table(path)
        assert table.num_rows == 1
        assert table.column("run_uuid").to_pylist() == ["r1"]

    def test_unpack_wrong_schema_version_raises(self, tmp_path):
        """Verify unpack_artifact raises a schema mismatch error if the ZIP version is incompatible.

        Scenario:
            An archive with a different/incompatible bundle version is being unpacked.

        Execution Flow:
            1. Export a valid bundle.
            2. Rebuild the ZIP with a modified, incompatible schema version in manifest.json.
            3. Attempt to unpack the modified zip in a destination directory.
            4. Assert that a RuntimeError matching "schema mismatch" is raised.

        Expectations:
            - Rejects incompatible/unsupported bundle schema versions.
        """
        artifact_dir = tmp_path / "artifact"
        artifact_dir.mkdir()
        mgr = self._build_bundle(artifact_dir)

        zip_path = tmp_path / "export.batho"
        mgr.export_artifact(zip_path)

        # Rebuild the ZIP replacing manifest.json to avoid duplicate-name warnings
        import io
        import shutil as _shutil

        tmp_zip = zip_path.with_suffix(".tmp.batho")
        with (
            zipfile.ZipFile(zip_path, "r") as src_zf,
            zipfile.ZipFile(tmp_zip, "w") as dst_zf,
        ):
            manifest = json.loads(src_zf.read("manifest.json"))
            manifest["schema_version"] = "batho-bundle.v999"
            for item in src_zf.infolist():
                if item.filename != "manifest.json":
                    dst_zf.writestr(item, src_zf.read(item.filename))
            dst_zf.writestr("manifest.json", json.dumps(manifest))
        _shutil.move(str(tmp_zip), str(zip_path))

        dst_dir = tmp_path / "dst"
        dst_dir.mkdir()
        dst_mgr = BathoBundleManager(dst_dir)
        with pytest.raises(RuntimeError, match="schema mismatch"):
            dst_mgr.unpack_artifact(zip_path)

    def test_export_unpack_communities_roundtrip(self, tmp_path):
        """Verify a versioned communities table survives export → unpack."""
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        mgr = self._build_bundle(src_dir)

        communities_rows = [
            {
                "community_id": 0,
                "name": "test_community",
                "entity_count": 5,
                "file_count": 2,
                "top_entities": ["A", "B"],
                "description": "test",
                "file_paths": ["a.py", "b.py"],
                "member_entity_ids": ["1", "2"],
                "is_singleton": False,
            },
        ]
        comm_path = src_dir / "communities.tmp.ipc"
        write_simple_ipc(communities_rows, COMMUNITIES_SCHEMA, comm_path)
        mgr.update_simple_table("communities", comm_path, "r1")

        zip_path = tmp_path / "bundle.batho"
        mgr.export_artifact(zip_path)

        with zipfile.ZipFile(zip_path, "r") as zf:
            assert "communities.ipc.zst" in zf.namelist()

        dst_dir = tmp_path / "dst"
        dst_dir.mkdir()
        dst_mgr = BathoBundleManager(dst_dir)
        manifest = dst_mgr.unpack_artifact(zip_path)

        assert manifest["active_files"]["communities"] == "communities.v2.ipc"
        assert (dst_dir / "communities.v2.ipc").exists()
        assert not (dst_dir / "communities.ipc").exists()

        table = read_ipc_table(dst_dir / "communities.v2.ipc")
        assert table.num_rows == 1
        assert table.column("name").to_pylist() == ["test_community"]

    def test_unpack_versioned_table_keeps_generation_stamp(self, tmp_path):
        """Verify unpack_artifact restores MVCC .vN.ipc naming for versioned tables.

        Scenario:
            A versioned table (runs) is committed at generation 1, exported,
            and unpacked into a fresh destination. The previous bug overwrote
            active_files with ZIP member names, causing unpack to write
            "runs.ipc" instead of "runs.v1.ipc" and break the MVCC contract.

        Execution Flow:
            1. Build a bundle and commit a "runs" table (generation 1).
            2. Export to ZIP.
            3. Unpack into a fresh destination directory.
            4. Assert the unpacked file is named runs.v1.ipc (not runs.ipc)
               and that active_files maps "runs" to "runs.v1.ipc".

        Expectations:
            - MVCC generation stamps survive the export → unpack round-trip.
        """
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        mgr = self._build_bundle(src_dir)

        zip_path = tmp_path / "bundle.batho"
        mgr.export_artifact(zip_path)

        dst_dir = tmp_path / "dst"
        dst_dir.mkdir()
        dst_mgr = BathoBundleManager(dst_dir)
        manifest = dst_mgr.unpack_artifact(zip_path)

        # The unpacked file must retain its generation stamp.
        assert manifest["active_files"]["runs"] == "runs.v1.ipc"
        assert (dst_dir / "runs.v1.ipc").exists()
        assert not (dst_dir / "runs.ipc").exists()

        # No stray non-versioned runs file should be left behind.
        assert not any(p.name == "runs.ipc" for p in dst_dir.glob("runs*.ipc"))

    def test_unpack_versioned_table_higher_generation(self, tmp_path):
        """Verify unpack restores the correct stamp across multiple generations.

        Scenario:
            A bundle is committed twice (generation 2 active) before export.

        Execution Flow:
            1. Commit runs twice so generation == 2.
            2. Export and unpack into a fresh destination.
            3. Assert the unpacked file is runs.v2.ipc.

        Expectations:
            - The active generation's stamp is preserved on unpack.
        """
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        mgr = BathoBundleManager(src_dir)
        tmp = _write_tmp_ipc(src_dir, "runs", [_run_row("r1")], RUNS_SCHEMA)
        mgr.commit_patch({"runs": tmp}, "r1")
        tmp = _write_tmp_ipc(src_dir, "runs", [_run_row("r2")], RUNS_SCHEMA)
        mgr.commit_patch({"runs": tmp}, "r2")
        assert mgr.load_manifest()["generation"] == 2

        zip_path = tmp_path / "bundle.batho"
        mgr.export_artifact(zip_path)

        dst_dir = tmp_path / "dst"
        dst_dir.mkdir()
        dst_mgr = BathoBundleManager(dst_dir)
        manifest = dst_mgr.unpack_artifact(zip_path)

        assert manifest["active_files"]["runs"] == "runs.v2.ipc"
        assert (dst_dir / "runs.v2.ipc").exists()

    def test_unpack_legacy_export_forces_generation_stamp(self, tmp_path):
        """Verify unpack_artifact forces the MVCC stamp for legacy exports.

        Scenario:
            Legacy batho export stored ZIP member names (e.g. "runs.ipc.zst")
            in active_files instead of the on-disk generation-stamped name
            (e.g. "runs.v1.ipc"). The unpacker must detect this and force
            the f"{logical}.v{generation}.ipc" stamp so the MVCC contract
            (active_files name matches manifest generation) is preserved.

        Execution Flow:
            1. Build a bundle, commit runs at generation 1, and export.
            2. Rewrite the ZIP manifest to simulate a legacy export: set
               active_files["runs"] = "runs.ipc.zst" (the ZIP member name).
            3. Unpack into a fresh destination.
            4. Assert the unpacked file is runs.v1.ipc (not runs.ipc) and
               active_files maps "runs" to "runs.v1.ipc".

        Expectations:
            - Legacy versioned tables are restored with the generation stamp.
            - No non-versioned runs.ipc is left on disk.
        """
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        mgr = self._build_bundle(src_dir)

        zip_path = tmp_path / "legacy.batho"
        mgr.export_artifact(zip_path)

        # Simulate a legacy export: rewrite manifest.json so active_files
        # contains ZIP member names (with .zst suffix) instead of on-disk names.
        import shutil as _shutil

        tmp_zip = zip_path.with_suffix(".tmp.batho")
        with (
            zipfile.ZipFile(zip_path, "r") as src_zf,
            zipfile.ZipFile(tmp_zip, "w") as dst_zf,
        ):
            manifest = json.loads(src_zf.read("manifest.json"))
            # Legacy format: active_files held ZIP member names, not on-disk names
            manifest["active_files"] = {
                name: f"{name}.ipc.zst" for name in manifest["active_files"]
            }
            for item in src_zf.infolist():
                if item.filename != "manifest.json":
                    dst_zf.writestr(item, src_zf.read(item.filename))
            dst_zf.writestr("manifest.json", json.dumps(manifest))
        _shutil.move(str(tmp_zip), str(zip_path))

        dst_dir = tmp_path / "dst"
        dst_dir.mkdir()
        dst_mgr = BathoBundleManager(dst_dir)
        manifest = dst_mgr.unpack_artifact(zip_path)

        assert manifest["active_files"]["runs"] == "runs.v1.ipc"
        assert (dst_dir / "runs.v1.ipc").exists()
        assert not (
            dst_dir / "runs.ipc"
        ).exists(), "legacy unpack must not restore a non-versioned runs.ipc"

    def test_unpack_legacy_export_stamps_side_table(self, tmp_path):
        """Legacy exports stamp every table, including communities."""
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        mgr = self._build_bundle(src_dir)

        communities_rows = [
            {
                "community_id": 0,
                "name": "test",
                "entity_count": 1,
                "file_count": 1,
                "top_entities": ["A"],
                "description": "d",
                "file_paths": ["a.py"],
                "member_entity_ids": ["1"],
                "is_singleton": False,
            },
        ]
        comm_path = src_dir / "communities.tmp.ipc"
        write_simple_ipc(communities_rows, COMMUNITIES_SCHEMA, comm_path)
        mgr.update_simple_table("communities", comm_path, "r2")

        zip_path = tmp_path / "legacy.batho"
        mgr.export_artifact(zip_path)

        import shutil as _shutil

        tmp_zip = zip_path.with_suffix(".tmp.batho")
        with (
            zipfile.ZipFile(zip_path, "r") as src_zf,
            zipfile.ZipFile(tmp_zip, "w") as dst_zf,
        ):
            manifest = json.loads(src_zf.read("manifest.json"))
            manifest["active_files"] = {
                name: f"{name}.ipc.zst" for name in manifest["active_files"]
            }
            for item in src_zf.infolist():
                if item.filename != "manifest.json":
                    dst_zf.writestr(item, src_zf.read(item.filename))
            dst_zf.writestr("manifest.json", json.dumps(manifest))
        _shutil.move(str(tmp_zip), str(zip_path))

        dst_dir = tmp_path / "dst"
        dst_dir.mkdir()
        dst_mgr = BathoBundleManager(dst_dir)
        manifest = dst_mgr.unpack_artifact(zip_path)

        assert manifest["active_files"]["runs"] == "runs.v2.ipc"
        assert (dst_dir / "runs.v2.ipc").exists()
        assert manifest["active_files"]["communities"] == "communities.v2.ipc"
        assert (dst_dir / "communities.v2.ipc").exists()
        assert not (dst_dir / "communities.ipc").exists()

    def test_update_simple_table_rejects_unsafe_logical_name(self, tmp_path):
        """Verify update_simple_table rejects path-traversal logical names."""
        mgr = BathoBundleManager(tmp_path)
        bad_names = [
            "../evil",
            "subdir/evil",
            "..\\evil",
            "evil\0",
            "/etc/passwd",
        ]
        tmp = tmp_path / "safe.tmp.ipc"
        write_simple_ipc([], COMMUNITIES_SCHEMA, tmp)
        for bad in bad_names:
            with pytest.raises(PathSecurityError):
                mgr.update_simple_table(bad, tmp, "r1")
        assert not (tmp_path / "meta.json").exists()

        mgr.update_simple_table("communities", tmp, "r1")
        assert (
            mgr.load_manifest()["active_files"]["communities"] == "communities.v1.ipc"
        )
