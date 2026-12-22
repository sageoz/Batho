"""ARCH-XCUT-007: mutation services serialize on the shared repository lock."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

from tests.support.paths import REPO_ROOT

import pytest
from tests.integration.mcp.test_mcp_registry_process_lock import _env




def _holder_script() -> str:
    return textwrap.dedent("""
        import sys, time
        from contextlib import ExitStack
        from pathlib import Path
        from batho.utils.file_io import InterProcessLock

        ready = Path(sys.argv[-2])
        release = Path(sys.argv[-1])
        lock_paths = [Path(p) for p in sys.argv[1:-2]]
        with ExitStack() as stack:
            for lock_path in lock_paths:
                stack.enter_context(InterProcessLock(lock_path))
            ready.write_text("locked", encoding="utf-8")
            deadline = time.time() + 30
            while not release.exists():
                if time.time() > deadline:
                    break
                time.sleep(0.02)
        """)


def test_shared_lock_serializes_all_mutators(tmp_path: Path):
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
    from batho.orchestrator.patch import PatchOptions, run_patch
    from batho.orchestrator.plugins_apply import PluginsApplyOptions, run_plugins_apply

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "main.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    from batho.orchestrator.build import BuildOptions, run_build

    res = run_build(BuildOptions(root=repo, force_full=True, max_workers=1))
    assert res.success, res.warnings
    assert (repo / ".batho" / "batho.lock").parent.exists()

    src = tmp_path / "src"
    src.mkdir()
    art = resolve_bundle_dir(src)
    art.mkdir(parents=True, exist_ok=True)
    mgr = BathoBundleManager(art)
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
        art / "runs.tmp.ipc",
    )
    mgr.commit_patch({"runs": art / "runs.tmp.ipc"}, "build_001")
    zip_path = src / "export.batho"
    mgr.export_artifact(zip_path)
    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / ".batho").mkdir()

    ready = tmp_path / "ready"
    release = tmp_path / "release"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _holder_script(),
            str(repo / ".batho" / "batho.lock"),
            str(dst / ".batho" / "batho.lock"),
            str(ready),
            str(release),
        ],
        env=_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.time() + 15
        while not ready.exists():
            assert time.time() < deadline, "lock holder did not start"
            time.sleep(0.02)

        (repo / "main.py").write_text("def main():\n    return 2\n", encoding="utf-8")
        patch_res = run_patch(PatchOptions(root=repo, verbose=False))
        assert not patch_res.success
        assert any(
            "lock" in w.lower() or "running" in w.lower() for w in patch_res.warnings
        )

        apply_res = run_plugins_apply(PluginsApplyOptions(root=repo))
        assert not apply_res.success, "plugins apply ran while lock held"
        assert (
            "lock" in apply_res.message.lower()
            or "running" in apply_res.message.lower()
        )

        gc_res = run_gc(GCOptions(root=repo, command="vacuum"))
        assert not gc_res["success"], "gc ran while lock held"
        assert (
            "lock" in gc_res["message"].lower()
            or "running" in gc_res["message"].lower()
        )

        load_res = run_load(LoadOptions(root=dst, artifact_path=zip_path))
        assert not load_res.success, "load ran while lock held"
        assert (
            "lock" in load_res.message.lower() or "running" in load_res.message.lower()
        )
    finally:
        release.write_text("1", encoding="utf-8")
        try:
            holder.wait(timeout=15)
        except subprocess.TimeoutExpired:
            holder.kill()
