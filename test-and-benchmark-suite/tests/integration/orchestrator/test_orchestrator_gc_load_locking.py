"""ARCH-ORCH-002: gc/load mutate under the repo lock; failed force-load restores prior generation."""

from __future__ import annotations

import json
import shutil
import threading
import zipfile
from pathlib import Path

from batho.modules.storage.arrow_bundle import resolve_bundle_dir
from batho.modules.storage.arrow_bundle.bundle import BathoBundle
from batho.modules.storage.arrow_bundle.manager import BathoBundleManager
from batho.modules.storage.arrow_bundle.schemas import (
    BUNDLE_SCHEMA_VERSION,
    RUNS_SCHEMA,
)
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc
from batho.orchestrator.gc import GCOptions, run_gc
from batho.orchestrator.load import LoadOptions, run_load
from batho.utils.file_io import InterProcessLock


def _make_bundle_with_run(root: Path) -> tuple[BathoBundle, str]:
    db = BathoBundle(root)
    run_uuid = "build_test_lock_0001"
    db.create_run(run_uuid, root_path=str(root))
    db.complete_run(run_uuid, entity_count=1, rel_count=0, file_count=1)
    return db, run_uuid


def _export_bundle(src_root: Path) -> Path:
    artifact_dir = resolve_bundle_dir(src_root)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    mgr = BathoBundleManager(artifact_dir)
    write_simple_ipc(
        [
            {
                "run_uuid": "build_001",
                "schema_version": BUNDLE_SCHEMA_VERSION,
                "started_at": "2024-01-01T00:00:00Z",
                "completed_at": "2024-01-01T00:00:01Z",
                "status": "completed",
                "git_commit": None,
                "git_branch": None,
                "root_path": "/test/repo",
                "entity_count": 1,
                "rel_count": 0,
                "file_count": 1,
                "duration_ms": 10,
                "error_message": None,
            }
        ],
        RUNS_SCHEMA,
        artifact_dir / "runs.tmp.ipc",
    )
    mgr.commit_patch({"runs": artifact_dir / "runs.tmp.ipc"}, "build_001")
    zip_path = src_root / "export.batho"
    mgr.export_artifact(zip_path)
    return zip_path


def _hold_lock(lock_file: Path):
    ready = threading.Event()
    release = threading.Event()

    def _hold() -> None:
        with InterProcessLock(lock_file):
            ready.set()
            release.wait(timeout=30)

    thread = threading.Thread(target=_hold, daemon=True)
    thread.start()
    assert ready.wait(timeout=30)
    return thread, release


def test_gc_refuses_mutation_when_lock_held(tmp_path: Path):
    _make_bundle_with_run(tmp_path)
    bundle_dir = resolve_bundle_dir(tmp_path)
    orphan = bundle_dir / "agent_views.v999.ipc"
    orphan.write_bytes(b"fake")
    lock_file = tmp_path / ".batho" / "batho.lock"
    thread, release = _hold_lock(lock_file)
    try:
        result = run_gc(GCOptions(root=tmp_path, command="vacuum"))
        assert not result["success"], "gc vacuum mutated despite held lock"
        assert (
            "lock" in result["message"].lower()
            or "running" in result["message"].lower()
        )
        assert orphan.exists(), "locked gc deleted an orphan"
    finally:
        release.set()
        thread.join(timeout=30)


def test_load_refuses_when_lock_held(tmp_path: Path):
    src = tmp_path / "src"
    src.mkdir()
    zip_path = _export_bundle(src)
    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / ".batho").mkdir()
    lock_file = dst / ".batho" / "batho.lock"
    thread, release = _hold_lock(lock_file)
    try:
        result = run_load(LoadOptions(root=dst, artifact_path=zip_path))
        assert not result.success, "load succeeded despite held lock"
        assert "lock" in result.message.lower() or "running" in result.message.lower()
        assert not (resolve_bundle_dir(dst) / "meta.json").exists()
    finally:
        release.set()
        thread.join(timeout=30)


def test_corrupt_force_load_restores_prior_generation(tmp_path: Path):
    good_src = tmp_path / "good_src"
    good_src.mkdir()
    good_zip = _export_bundle(good_src)
    dst = tmp_path / "dst"
    dst.mkdir()
    first = run_load(LoadOptions(root=dst, artifact_path=good_zip))
    assert first.success, first.message
    bundle_dir = resolve_bundle_dir(dst)
    meta_before = (bundle_dir / "meta.json").read_text(encoding="utf-8")

    bad_zip = tmp_path / "bad.batho"
    shutil.copy(good_zip, bad_zip)
    tmp_zip = bad_zip.with_suffix(".tmp.batho")
    with (
        zipfile.ZipFile(bad_zip, "r") as src_zf,
        zipfile.ZipFile(tmp_zip, "w") as dst_zf,
    ):
        manifest = json.loads(src_zf.read("manifest.json"))
        manifest["schema_version"] = "batho-bundle.v999"
        for item in src_zf.infolist():
            if item.filename != "manifest.json":
                dst_zf.writestr(item, src_zf.read(item.filename))
        dst_zf.writestr("manifest.json", json.dumps(manifest))
    shutil.move(str(tmp_zip), str(bad_zip))

    result = run_load(LoadOptions(root=dst, artifact_path=bad_zip, force=True))
    assert not result.success
    assert (
        bundle_dir / "meta.json"
    ).exists(), "corrupt force-load destroyed prior generation"
    assert (bundle_dir / "meta.json").read_text(encoding="utf-8") == meta_before
    assert BathoBundle(dst).get_latest_run_id() == "build_001"
