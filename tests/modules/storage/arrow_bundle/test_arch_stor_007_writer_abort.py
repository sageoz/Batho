"""ARCH-STOR-007: writer IPC handles are closed on abort, fail_run, close, and GC."""

from __future__ import annotations

import gc
import os
import shutil
import subprocess
import weakref
from pathlib import Path

from batho.modules.storage.arrow_bundle.bundle import BathoBundle
from batho.modules.storage.arrow_bundle.writer import BathoBundleWriter


def _write_one_entity(writer: BathoBundleWriter) -> None:
    writer.write_file_artifact(
        file_id=1,
        agent={
            "entities": [
                {
                    "id": "e1",
                    "name": "fn",
                    "type": "FUNCTION",
                    "start_line": 1,
                }
            ]
        },
        storage={"entities": []},
        rels=[],
        content_hash="h",
    )
    writer._flush_buffers_locked()
    assert writer._agent_writer is not None


def _open_handle_count(path: Path) -> int:
    """Count open OS file descriptors referencing *path* (POSIX lsof probe)."""
    if os.name == "nt" or shutil.which("lsof") is None:
        return 0
    out = subprocess.run(
        ["lsof", "-p", str(os.getpid()), "-Fn"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    needle = str(path.resolve())
    return sum(
        1 for line in out.splitlines() if line.startswith("n") and line[1:] == needle
    )


def _force_cleanup(writer: BathoBundleWriter) -> None:
    for attr in ("_agent_writer", "_storage_writer", "_rels_writer"):
        handle = getattr(writer, attr, None)
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass
            setattr(writer, attr, None)


def test_arch_stor_007_abort_closes_open_writer_handles(tmp_path: Path) -> None:
    writer = BathoBundleWriter(tmp_path / "artifact", run_id=1)
    _write_one_entity(writer)
    ipc_path = writer._agent_path
    try:
        writer.abort()
        assert writer._agent_writer is None
        assert _open_handle_count(ipc_path) == 0
    finally:
        _force_cleanup(writer)


def test_arch_stor_007_fail_run_aborts_writer_handles(tmp_path: Path) -> None:
    bundle = BathoBundle(tmp_path)
    run_id = bundle.create_run("run-fail")
    writer = bundle._writers[run_id]
    _write_one_entity(writer)
    ipc_path = writer._agent_path
    try:
        bundle.fail_run("run-fail", error_message="boom")
        assert writer._agent_writer is None
        assert _open_handle_count(ipc_path) == 0
        assert bundle.get_run("run-fail")["status"] == "failed"
    finally:
        _force_cleanup(writer)
        bundle.close()


def test_arch_stor_007_close_aborts_open_writers(tmp_path: Path) -> None:
    bundle = BathoBundle(tmp_path)
    run_id = bundle.create_run("run-close")
    writer = bundle._writers[run_id]
    _write_one_entity(writer)
    ipc_path = writer._agent_path
    try:
        bundle.close()
        assert writer._agent_writer is None
        assert _open_handle_count(ipc_path) == 0
        assert bundle._writers == {}
    finally:
        _force_cleanup(writer)


def test_arch_stor_007_weakref_gc_aborts_open_writers(tmp_path: Path) -> None:
    bundle = BathoBundle(tmp_path)
    run_id = bundle.create_run("run-gc")
    writer = bundle._writers[run_id]
    _write_one_entity(writer)
    ipc_path = writer._agent_path
    bundle_ref = weakref.ref(bundle)
    del bundle
    gc.collect()
    try:
        assert bundle_ref() is None
        assert writer._agent_writer is None
        assert _open_handle_count(ipc_path) == 0
    finally:
        _force_cleanup(writer)
