"""Storage Wave 2E tests for manifest RMW serialization (ARCH-STOR-005).

Invariants:
- Manifest read-modify-write mutations acquire the repository mutation lock.
- Concurrent manifest mutations from independent managers/processes do not
  lose ``active_files`` entries.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

from batho.modules.storage.arrow_bundle.bundle import resolve_bundle_dir
from batho.modules.storage.arrow_bundle.manager import BathoBundleManager
from batho.modules.storage.arrow_bundle.schemas import COMMUNITIES_SCHEMA
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc

_REPO_ROOT = Path(__file__).resolve().parents[5]


def _community_row(community_id: int, name: str) -> dict:
    return {
        "community_id": community_id,
        "name": name,
        "entity_count": 2,
        "file_count": 1,
        "top_entities": ["a", "b"],
        "description": "test",
        "file_paths": ["a.py"],
        "member_entity_ids": ["a", "b"],
        "is_singleton": False,
    }


def _write_table(path: Path, name: str) -> None:
    write_simple_ipc([_community_row(0, name)], COMMUNITIES_SCHEMA, path)


def _spawn_lock_holder(lock_file: Path) -> subprocess.Popen[str]:
    script = textwrap.dedent(
        """
        import sys
        from batho.utils.file_io import InterProcessLock

        lock = InterProcessLock(sys.argv[1])
        with lock:
            print("LOCKED", flush=True)
            sys.stdin.readline()
        """
    )
    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        f"{_REPO_ROOT}{os.pathsep}{existing}" if existing else str(_REPO_ROOT)
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(lock_file)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(_REPO_ROOT),
        env=env,
    )
    assert proc.stdout is not None
    line = proc.stdout.readline().strip()
    if line != "LOCKED":
        stderr = proc.stderr.read() if proc.stderr is not None else ""
        proc.kill()
        proc.wait(timeout=10)
        raise AssertionError(f"lock holder failed to start: {line!r} stderr={stderr!r}")
    return proc


def _release_lock_holder(proc: subprocess.Popen[str]) -> None:
    try:
        if proc.poll() is None:
            if proc.stdin is not None:
                proc.stdin.write("\n")
                proc.stdin.flush()
                proc.stdin.close()
            proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()


def test_arch_stor_005_manifest_mutation_waits_for_repository_lock(tmp_path):
    artifact_dir = resolve_bundle_dir(tmp_path)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    mgr = BathoBundleManager(artifact_dir)
    tmp1 = artifact_dir / "first.tmp.ipc"
    _write_table(tmp1, "first")
    mgr.update_simple_table("communities", tmp1, "r1")

    lock_file = tmp_path / ".batho" / "batho.lock"
    holder = _spawn_lock_holder(lock_file)
    done = threading.Event()
    errors: list[BaseException] = []

    def _mutate() -> None:
        try:
            tmp2 = artifact_dir / "second.tmp.ipc"
            _write_table(tmp2, "second")
            mgr.update_simple_table("communities", tmp2, "r2")
        except BaseException as exc:  # pragma: no cover - surfaced in assertion
            errors.append(exc)
        finally:
            done.set()

    worker = threading.Thread(target=_mutate)
    worker.start()
    try:
        assert not done.wait(timeout=0.3), (
            "manifest RMW completed while another process held the repository lock"
        )
    finally:
        _release_lock_holder(holder)
    worker.join(timeout=10)
    assert not worker.is_alive()
    assert errors == []
    assert mgr.load_manifest()["generation"] == 2


def test_arch_stor_005_concurrent_managers_no_lost_active_files(tmp_path):
    artifact_dir = tmp_path / "artifact"
    artifact_dir.mkdir()
    mgr_a = BathoBundleManager(artifact_dir)
    mgr_b = BathoBundleManager(artifact_dir)

    tmp_a = artifact_dir / "a.tmp.ipc"
    tmp_b = artifact_dir / "b.tmp.ipc"
    _write_table(tmp_a, "a")
    _write_table(tmp_b, "b")

    a_at_write = threading.Event()
    release_a = threading.Event()
    b_loaded = threading.Event()
    real_write_a = mgr_a._write_manifest_atomic
    real_load_b = mgr_b.load_manifest

    def blocking_write_a(manifest: dict) -> None:
        a_at_write.set()
        assert release_a.wait(timeout=5), "A was never released"
        real_write_a(manifest)

    def signalling_load_b() -> dict:
        snapshot = real_load_b()
        b_loaded.set()
        return snapshot

    mgr_a._write_manifest_atomic = blocking_write_a  # type: ignore[method-assign]
    mgr_b.load_manifest = signalling_load_b  # type: ignore[method-assign]

    errors: list[BaseException] = []

    def _run(mgr: BathoBundleManager, name: str, tmp: Path) -> None:
        try:
            mgr.update_simple_table(name, tmp, "r")
        except BaseException as exc:  # pragma: no cover - surfaced in assertion
            errors.append(exc)

    thread_a = threading.Thread(target=_run, args=(mgr_a, "communities", tmp_a))
    thread_a.start()
    assert a_at_write.wait(timeout=5)

    thread_b = threading.Thread(target=_run, args=(mgr_b, "workspace_manifests", tmp_b))
    thread_b.start()
    # Baseline: B loads/writes while A is paused before its write. Fixed: B
    # blocks on the repository/manifest transaction lock until A releases.
    b_loaded.wait(timeout=0.3)
    release_a.set()
    thread_a.join(timeout=10)
    thread_b.join(timeout=10)
    assert not thread_a.is_alive()
    assert not thread_b.is_alive()
    assert errors == []

    active = mgr_a.load_manifest()["active_files"]
    assert "communities" in active
    assert "workspace_manifests" in active


def test_arch_stor_005_two_process_commits_preserve_active_files(tmp_path):
    artifact_dir = tmp_path / "artifact"
    artifact_dir.mkdir()
    lock_file = tmp_path / ".batho" / "batho.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)

    script = textwrap.dedent(
        """
        import sys
        from pathlib import Path
        from batho.modules.storage.arrow_bundle.manager import BathoBundleManager
        from batho.modules.storage.arrow_bundle.schemas import COMMUNITIES_SCHEMA
        from batho.modules.storage.arrow_bundle.writer import write_simple_ipc

        artifact = Path(sys.argv[1])
        lock_path = Path(sys.argv[2])
        logical = sys.argv[3]
        mgr = BathoBundleManager(artifact, lock_path=lock_path)
        row = {
            "community_id": 0, "name": logical, "entity_count": 2,
            "file_count": 1, "top_entities": ["a", "b"], "description": "t",
            "file_paths": ["a.py"], "member_entity_ids": ["a", "b"],
            "is_singleton": False,
        }
        for i in range(5):
            tmp = artifact / f"{logical}.{i}.tmp.ipc"
            write_simple_ipc([row], COMMUNITIES_SCHEMA, tmp)
            mgr.update_simple_table(logical, tmp, f"run_{logical}_{i}")
        """
    )
    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        f"{_REPO_ROOT}{os.pathsep}{existing}" if existing else str(_REPO_ROOT)
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(artifact_dir), str(lock_file), logical],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=str(_REPO_ROOT),
            env=env,
        )
        for logical in ("communities", "workspace_manifests")
    ]
    outputs = []
    for proc in procs:
        stdout, stderr = proc.communicate(timeout=30)
        outputs.append((proc.returncode, stdout, stderr))
    assert all(rc == 0 for rc, _, _ in outputs), outputs
    active = BathoBundleManager(artifact_dir, lock_path=lock_file).load_manifest()["active_files"]
    assert "communities" in active
    assert "workspace_manifests" in active
