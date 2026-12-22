"""tests/integration/mcp/test_mcp_watcher_triggers_banner_vcs_hold.py — behaviour-split from tests/integration/mcp/test_mcp_watcher_triggers.py."""

import shutil

import subprocess

import threading

import time

from pathlib import Path

from unittest.mock import MagicMock, patch

import pytest

from batho.core.config.loader import get_config_with_root

from batho.core.config.models import Config, WatchConfig

from batho.mcp import git_sentinel

from batho.mcp.registry import RepoRegistry

from batho.mcp.watcher import BathoWatcherEngine, _is_hidden_path

from batho.modules.graph.incremental import resolve_git_dir

from batho.orchestrator.build import BuildOptions, run_build
from tests.integration.mcp.test_mcp_status import repo_with_artifact
from tests.integration.mcp.test_mcp_watcher_triggers import _wait_timer_dead
from tests.integration.mcp.test_mcp_watcher_triggers import git_repo
from tests.integration.mcp.test_mcp_watcher_triggers import registry
from tests.integration.mcp.test_mcp_watcher_triggers import repo_dir






class _SpyLock:
    """RLock wrapper tracking hold depth — RLock is thread-reentrant, so
    `acquire()` can't prove "not held"; a depth counter can."""

    def __init__(self, real):
        object.__setattr__(self, "_real", real)
        object.__setattr__(self, "depth", 0)

    def __enter__(self):
        self._real.acquire()
        object.__setattr__(self, "depth", self.depth + 1)
        return self

    def __exit__(self, *a):
        object.__setattr__(self, "depth", self.depth - 1)
        self._real.release()
        return False

    def __getattr__(self, name):
        return getattr(self._real, name)

def test_banner_vcs_hold(git_repo: Path, registry: RepoRegistry):
    registry.add("sample", str(git_repo), watch=True)
    engine = BathoWatcherEngine(registry)
    try:
        engine.start()
        watch = engine._watches["sample"]
        watch.sync_state = "pending"
        watch.hold_started_ts = time.monotonic()
        banner = engine.get_staleness_banner("sample")
        assert "Git operation in progress" in banner
    finally:
        engine.stop()


def test_unwatch_cancels_all_timers(repo_with_artifact: Path, registry: RepoRegistry):
    registry.add("sample", str(repo_with_artifact), watch=True, debounce_ms=10_000)
    engine = BathoWatcherEngine(registry)
    try:
        engine.start()
        watch = engine._watches["sample"]
        f = repo_with_artifact / "main.py"
        engine._on_change("sample", "main.py", f)
        engine._on_git_event(
            "sample", repo_with_artifact / "x", False, "created"
        )  # no git_dir → early return
        debounce_timer = watch.debounce_timer
        staleness_timer = watch.staleness_timer
        assert debounce_timer is not None
        assert staleness_timer is not None
        engine.unwatch("sample")
        assert watch.debounce_timer is None and watch.staleness_timer is None
        assert _wait_timer_dead(debounce_timer)
        assert _wait_timer_dead(staleness_timer)
    finally:
        engine.stop()


def test_vcs_op_predicate_never_under_engine_lock(
    git_repo: Path, registry: RepoRegistry, monkeypatch
):
    """WAT-01: vcs_op_in_progress() stat()s .git — under a stalled FS that
    would freeze every repo's event delivery while the engine-wide lock is
    held. Both call sites must evaluate it BEFORE acquiring self._lock."""
    registry.add("sample", str(git_repo), watch=True)
    engine = BathoWatcherEngine(registry)
    patch_mock = MagicMock()
    with (
        patch("batho.orchestrator.patch.run_patch", patch_mock),
        patch("batho.mcp.tools.invalidate_reader_pool"),
    ):
        try:
            engine.start()
            watch = engine._watches["sample"]
            engine._lock = _SpyLock(engine._lock)

            depths = []

            def spy_stat(git_dir, common_dir):
                depths.append(engine._lock.depth)
                return False

            monkeypatch.setattr(git_sentinel, "vcs_op_in_progress", spy_stat)

            # site 1: _run_patch git-mode hold check
            watch.mode = "git"
            engine._run_patch("sample", "test")
            # site 2: _on_git_event lock-removal check (needs a live hold)
            watch.hold_started_ts = time.monotonic()
            engine._on_git_event(
                "sample", watch.git_dir / "index.lock", False, "deleted"
            )

            assert len(depths) == 2, f"predicate not reached: {depths}"
            assert depths == [
                0,
                0,
            ], f"vcs_op_in_progress ran under the engine lock: {depths}"
        finally:
            engine.stop()


def test_boundary_only_failure_restores_trigger_and_arms_retry(
    repo_with_artifact: Path, registry: RepoRegistry
):
    """WAT-03: a flush triggered purely by boundary_pending that fails must
    restore the trigger and arm a retry — the queue may be empty."""
    registry.add("sample", str(repo_with_artifact), watch=True, debounce_ms=100)
    engine = BathoWatcherEngine(registry)
    patch_mock = MagicMock(side_effect=RuntimeError("boom"))
    with (
        patch("batho.orchestrator.patch.run_patch", patch_mock),
        patch("batho.mcp.tools.invalidate_reader_pool"),
    ):
        try:
            engine.start()
            watch = engine._watches["sample"]
            watch.boundary_pending = True
            engine._run_patch("sample", reason="boundary")
            assert patch_mock.call_count == 1
            # trigger restored + retry armed even though pending_files is empty
            assert watch.boundary_pending is True
            assert watch.sync_state == "error"
            assert watch.staleness_timer is not None
            watch.staleness_timer.cancel()
        finally:
            engine.stop()


def test_stale_timer_preserves_patching_and_error_states(
    repo_with_artifact: Path, registry: RepoRegistry
):
    """WAT-04: a stale-timer fire on an empty queue must not downgrade
    patching/error back to idle."""
    registry.add("sample", str(repo_with_artifact), watch=True)
    engine = BathoWatcherEngine(registry)
    patch_mock = MagicMock()
    with (
        patch("batho.orchestrator.patch.run_patch", patch_mock),
        patch("batho.mcp.tools.invalidate_reader_pool"),
    ):
        try:
            engine.start()
            watch = engine._watches["sample"]
            for state in ("patching", "error"):
                watch.sync_state = state
                engine._run_patch("sample", reason="staleness")
                assert watch.sync_state == state
            patch_mock.assert_not_called()
            # pending still downgrades — the no-op path is intact
            watch.sync_state = "pending"
            engine._run_patch("sample", reason="staleness")
            assert watch.sync_state == "idle"
        finally:
            engine.stop()


def test_schedule_prunes_hidden_and_ignored_dirs_on_linux(tmp_path: Path, monkeypatch):
    """WAT-06: Linux scheduling skips hidden subtrees (.git/objects fan-out)
    and ignored dirs instead of spending an inotify watch on each."""
    import sys as _sys

    from batho.mcp.watcher import _schedule_worktree_watches
    from batho.utils.ignore import load_ignore_spec

    monkeypatch.setattr(_sys, "platform", "linux")
    (tmp_path / ".git" / "objects" / "ab").mkdir(parents=True)
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / ".hidden").mkdir()
    (tmp_path / "node_modules" / "dep").mkdir(parents=True)

    observer = MagicMock()
    _schedule_worktree_watches(
        observer, MagicMock(), tmp_path, load_ignore_spec(tmp_path)
    )
    scheduled = {Path(c.args[1]) for c in observer.schedule.call_args_list}
    assert {tmp_path, tmp_path / "src", tmp_path / "src" / "pkg"} <= scheduled
    assert not any(
        ".git" in p.parts or ".hidden" in p.name or "node_modules" in p.parts
        for p in scheduled
    )
    assert all(c.kwargs["recursive"] is False for c in observer.schedule.call_args_list)


def test_schedule_recursive_off_linux(tmp_path: Path, monkeypatch):
    """WAT-06: FSEvents/ReadDirectoryChanges pay no per-dir cost — keep
    recursive=True off Linux."""
    import sys as _sys

    from batho.mcp.watcher import _schedule_worktree_watches

    monkeypatch.setattr(_sys, "platform", "darwin")
    observer = MagicMock()
    _schedule_worktree_watches(observer, MagicMock(), tmp_path, None)
    observer.schedule.assert_called_once()
    assert observer.schedule.call_args.kwargs["recursive"] is True


def test_git_dir_env_does_not_redirect_resolution(
    git_repo: Path, tmp_path: Path, monkeypatch
):
    """WAT-07: an inherited GIT_DIR pointing at a foreign repo must not
    redirect resolve_git_dir's rev-parse output."""
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    subprocess.run(["git", "init"], cwd=foreign, check=True, capture_output=True)
    monkeypatch.setenv("GIT_DIR", str(foreign / ".git"))
    resolved = resolve_git_dir(git_repo)
    assert resolved is not None
    git_dir, _common = resolved
    assert git_dir == (git_repo / ".git").resolve()


def test_watch_bails_when_repo_removed_mid_registration(
    repo_with_artifact: Path, registry: RepoRegistry
):
    """WAT-08: remove_repo between registry.add and watch() registration
    must leave no watch (and no live observer) behind."""
    engine = BathoWatcherEngine(registry)
    try:
        engine.start()  # engine running, no repos registered yet
        entry = registry.add("sample", str(repo_with_artifact), watch=True)
        registry.remove("sample")  # removed between add and watch() — the race
        engine.watch(entry)
        assert "sample" not in engine._watches
        assert entry not in registry.load()
    finally:
        engine.stop()


def test_catch_up_skips_watch_mode_off(
    repo_with_artifact: Path, registry: RepoRegistry
):
    """WAT-09: watch_mode='off' means never auto-patch — patch-on-connect
    included, even when files changed while the server was down."""
    registry.add("sample", str(repo_with_artifact), watch=True, watch_mode="off")
    engine = BathoWatcherEngine(registry)
    patch_mock = MagicMock()
    with (
        patch("batho.orchestrator.patch.run_patch", patch_mock),
        patch("batho.mcp.tools.invalidate_reader_pool"),
    ):
        try:
            engine.start()
            assert engine._watches["sample"].mode == "off"
            # mutate a tracked file so needs_patch would be True
            (repo_with_artifact / "main.py").write_text(
                "def changed(): pass\n", encoding="utf-8"
            )
            engine.catch_up("sample")
            patch_mock.assert_not_called()
        finally:
            engine.stop()
