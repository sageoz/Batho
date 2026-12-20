"""ARCH-XCUT-004: read-only storage access never creates layout directories."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.modules.storage.arrow_bundle import resolve_bundle_dir
from batho.modules.storage.arrow_bundle.manager import BathoBundleManager
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader


def test_arch_xcut_004_reader_does_not_create_artifact_dir(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    artifact = resolve_bundle_dir(root)

    reader = BathoBundleReader(artifact)

    assert reader.get_manifest()["generation"] == 0
    assert reader.get_all_runs() == []
    assert reader.read_table("agent_views").num_rows == 0
    assert not (root / ".batho").exists()


def test_arch_xcut_004_manager_read_paths_do_not_create_layout(tmp_path: Path) -> None:
    artifact = tmp_path / "custom" / "artifact"

    manager = BathoBundleManager(artifact)

    assert manager.load_manifest()["generation"] == 0
    assert manager.active_path("runs") is None
    assert not artifact.exists()

    manager.create_layout()

    assert manager.artifact_dir.is_dir()


def test_arch_xcut_004_bare_root_has_no_side_effect(tmp_path: Path) -> None:
    root = tmp_path / "bare"
    root.mkdir()
    before = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))

    reader = BathoBundleReader(resolve_bundle_dir(root))
    reader.get_manifest()
    reader.read_table("file_tracking")
    reader.get_file_artifacts_by_id(1)
    reader.get_all_file_tracking()

    after = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
    assert after == before == []
