"""Unit tests for Batho's file input/output and inter-process locking utilities.

This module validates that the lock mechanism works correctly across multiple processes or threads,
preventing concurrent builds or patches, and verifies that checking for locks does not
prematurely create files on the filesystem.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from batho.utils import file_io
from batho.utils.file_io import InterProcessLock, write_atomically


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _spawn_lock_holder(lock_file: Path) -> subprocess.Popen[str]:
    script = textwrap.dedent("""
        import sys
        from batho.utils.file_io import InterProcessLock

        lock = InterProcessLock(sys.argv[1])
        with lock:
            print("LOCKED", flush=True)
            sys.stdin.readline()
        """)
    env = os.environ.copy()
    repo_root = _repo_root()
    existing_pythonpath = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        f"{repo_root}{os.pathsep}{existing_pythonpath}"
        if existing_pythonpath
        else str(repo_root)
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(lock_file)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(repo_root),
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


def test_interprocess_locking(tmp_path: Path):
    """Verify that InterProcessLock prevents concurrent acquisitions of the same lock file.

    Scenario:
        A separate process holds the lock on a lock file. A second acquirer in this
        process must fail with a RuntimeError indicating another process is active.

    Expectations:
        - The lock file is exclusive across processes.
        - RuntimeError is raised during concurrent acquisition attempts.
        - Lock is fully re-acquirable once released by the other process.
    """
    lock_file = tmp_path / "test.lock"
    holder = _spawn_lock_holder(lock_file)
    try:
        lock = InterProcessLock(lock_file)
        with pytest.raises(RuntimeError) as exc_info:
            with lock:
                pass
        assert "Another Batho process is already running" in str(exc_info.value)
    finally:
        _release_lock_holder(holder)

    with InterProcessLock(lock_file):
        pass


def test_is_locked_by_other_no_file_creation(tmp_path: Path):
    """Verify that is_locked_by_other does not create a lock file if it does not exist.

    Scenario:
        We query whether a lock file is held by another process before the file is even created.
        The query should return False, and the filesystem state must remain clean (the lock
        file should NOT be implicitly created by the query).

    Execution Flow:
        1. Specify a path `nonexistent.lock` that does not exist in our temporary directory.
        2. Assert that the file does not exist initially.
        3. Call the static method `InterProcessLock.is_locked_by_other(lock_file)`.
        4. Assert that the returned value is False.
        5. Assert that the lock file still does not exist on disk.

    Expectations:
        - Querying lock status is a read-only operation.
        - No side-effects (file creations) are triggered on the filesystem.
    """
    lock_file = tmp_path / "nonexistent.lock"
    assert not lock_file.exists()
    assert InterProcessLock.is_locked_by_other(lock_file) is False
    assert not lock_file.exists()


def test_arch_core_006_nested_acquire_same_thread_is_reentrant(tmp_path: Path):
    lock_file = tmp_path / "reentrant.lock"

    with InterProcessLock(lock_file):
        with InterProcessLock(lock_file):
            with InterProcessLock(lock_file):
                pass

        errors: list[RuntimeError] = []

        def _try_acquire() -> None:
            try:
                with InterProcessLock(lock_file):
                    pass
            except RuntimeError as exc:
                errors.append(exc)

        thread = threading.Thread(target=_try_acquire)
        thread.start()
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert len(errors) == 1

    errors = []

    def _try_after_release() -> None:
        try:
            with InterProcessLock(lock_file):
                pass
        except RuntimeError as exc:
            errors.append(exc)

    thread = threading.Thread(target=_try_after_release)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert errors == []


def test_arch_core_006_same_instance_nested_acquire_is_reentrant(tmp_path: Path):
    lock_file = tmp_path / "same-instance.lock"
    lock = InterProcessLock(lock_file)

    with lock:
        with lock:
            pass

    with InterProcessLock(lock_file):
        pass


def test_arch_core_006_unlock_failure_is_logged_and_lock_released(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fcntl

    lock_file = tmp_path / "unlock-failure.lock"
    real_flock = fcntl.flock
    unlock_attempts = 0

    def failing_flock(fd: int, op: int) -> None:
        nonlocal unlock_attempts
        if op == fcntl.LOCK_UN:
            unlock_attempts += 1
            raise OSError(errno.EIO, "simulated unlock failure")
        real_flock(fd, op)

    monkeypatch.setattr(fcntl, "flock", failing_flock)

    with capture_logs() as logs:
        with InterProcessLock(lock_file):
            pass

    assert unlock_attempts == 1
    assert any(
        entry.get("event") == "lock_release_failed"
        and entry.get("operation") == "unlock"
        for entry in logs
    )
    assert lock_file.resolve() not in InterProcessLock._acquired_paths

    with InterProcessLock(lock_file):
        pass


def test_arch_core_006_close_failure_is_logged_and_lock_released(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_file = tmp_path / "close-failure.lock"
    real_open = open

    class FailingClose:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def close(self):
            self._inner.close()
            raise OSError(errno.EIO, "simulated close failure")

    def fake_open(path, *args, **kwargs):
        handle = real_open(path, *args, **kwargs)
        if Path(path) == lock_file.resolve():
            return FailingClose(handle)
        return handle

    monkeypatch.setattr("builtins.open", fake_open)

    with capture_logs() as logs:
        with InterProcessLock(lock_file):
            pass

    assert any(
        entry.get("event") == "lock_release_failed"
        and entry.get("operation") == "close"
        for entry in logs
    )
    assert lock_file.resolve() not in InterProcessLock._acquired_paths

    with InterProcessLock(lock_file):
        pass


def test_arch_core_006_blocked_acquire_leaves_no_lock_state(tmp_path: Path):
    lock_file = tmp_path / "blocked.lock"
    holder = _spawn_lock_holder(lock_file)
    try:
        with pytest.raises(RuntimeError):
            with InterProcessLock(lock_file):
                pass
        assert lock_file.resolve() not in InterProcessLock._acquired_paths
    finally:
        _release_lock_holder(holder)

    with InterProcessLock(lock_file):
        pass


def test_arch_sdk_023_write_atomically_fsyncs_temp_before_replace_and_dir_after(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "nested" / "data.json"
    events: list[tuple[str, str]] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def spy_fsync(fd: int) -> None:
        mode = os.fstat(fd).st_mode
        kind = "dir" if stat.S_ISDIR(mode) else "file"
        events.append(("fsync", kind))
        real_fsync(fd)

    def spy_replace(src, dst):
        events.append(("replace", str(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(file_io.os, "fsync", spy_fsync)
    monkeypatch.setattr(file_io.os, "replace", spy_replace)

    assert write_atomically(target, {"value": 1}, is_json=True) is True

    file_sync = events.index(("fsync", "file"))
    replace_idx = events.index(("replace", str(target)))
    dir_sync = events.index(("fsync", "dir"))
    assert file_sync < replace_idx < dir_sync
    assert json.loads(target.read_text(encoding="utf-8")) == {"value": 1}


def test_arch_sdk_023_write_atomically_logs_mode_stat_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "existing.txt"
    target.write_text("old", encoding="utf-8")
    real_exists = Path.exists
    real_stat = Path.stat

    def fake_exists(self: Path) -> bool:
        if self == target:
            return True
        return real_exists(self)

    def fake_stat(self: Path, *args, **kwargs):
        if self == target:
            raise OSError(errno.EACCES, "simulated stat failure")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", fake_exists)
    monkeypatch.setattr(Path, "stat", fake_stat)

    with capture_logs() as logs:
        assert write_atomically(target, "new") is True

    assert any(entry.get("event") == "original_mode_stat_failed" for entry in logs)
    assert target.read_text(encoding="utf-8") == "new"


def test_arch_sdk_023_write_atomically_logs_chmod_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "existing.txt"
    target.write_text("old", encoding="utf-8")

    def failing_chmod(path, mode, *args, **kwargs):
        raise OSError(errno.EPERM, "simulated chmod failure")

    monkeypatch.setattr(file_io.os, "chmod", failing_chmod)

    with capture_logs() as logs:
        assert write_atomically(target, "new") is True

    assert any(entry.get("event") == "temp_file_chmod_failed" for entry in logs)
    assert target.read_text(encoding="utf-8") == "new"


def test_arch_sdk_023_write_atomically_tolerates_directory_fsync_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "data.txt"
    real_open = os.open

    def failing_open(path, flags, *args, **kwargs):
        if Path(path) == tmp_path:
            raise OSError(errno.EACCES, "directory open unsupported")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(file_io.os, "open", failing_open)

    with capture_logs() as logs:
        assert write_atomically(target, "payload") is True

    assert target.read_text(encoding="utf-8") == "payload"
    assert any(entry.get("event") == "directory_fsync_failed" for entry in logs)


def test_arch_sdk_023_read_file_text_removed() -> None:
    import batho.utils as utils

    assert not hasattr(file_io, "read_file_text")
    assert not hasattr(utils, "read_file_text")
