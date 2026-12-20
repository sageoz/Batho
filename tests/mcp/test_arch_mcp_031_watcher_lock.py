"""ARCH-MCP-031: registry persistence outside the watcher engine lock."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

from batho.mcp.registry import RepoRegistry
from batho.mcp.watcher import BathoWatcherEngine, WatchEntry


class _TrackingLock:
    def __init__(self, inner: threading.RLock) -> None:
        self._inner = inner
        self.held = False

    def __enter__(self):
        self.held = True
        self._inner.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.held = False
        self._inner.release()
        return False

    def acquire(self, *args, **kwargs):
        return self._inner.acquire(*args, **kwargs)

    def release(self):
        return self._inner.release()


def _watch_entry(repo_path: Path) -> WatchEntry:
    return WatchEntry(
        repo_name="sample",
        path=repo_path,
        debounce_ms=2000,
        max_file_size_kb=None,
        mode="fs",
        max_staleness_ms=60_000,
        flush_threshold=300,
        git_settle_ms=300,
        vcs_op_hold_ms=30_000,
        git_dir=None,
        common_dir=None,
        sync_state="idle",
    )


def _watcher_with_spy(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    reg = RepoRegistry(config_path=tmp_path / "repos.json")
    watcher = BathoWatcherEngine(reg)
    tracker = _TrackingLock(threading.RLock())
    watcher._lock = tracker  # type: ignore[assignment]
    watcher._running = True
    watcher._watches["sample"] = _watch_entry(repo)
    calls: list[tuple[str, str, bool]] = []

    def _update_sync_state(name, sync_state, last_synced=None):
        calls.append((name, sync_state, tracker.held))
        return None

    watcher.registry.update_sync_state = _update_sync_state  # type: ignore[method-assign]
    return watcher, tracker, calls, repo


def _cleanup_watcher(watcher) -> None:
    for watch in list(watcher._watches.values()):
        for attr in ("debounce_timer", "staleness_timer", "settle_timer", "hold_timer"):
            timer = getattr(watch, attr)
            if timer is not None:
                timer.cancel()
    watcher._running = False
    watcher._watches.clear()


def test_arch_mcp_031_on_change_persists_outside_lock(tmp_path: Path) -> None:
    watcher, _tracker, calls, repo = _watcher_with_spy(tmp_path)
    try:
        target = repo / "a.py"
        target.write_text("def a(): pass\n", encoding="utf-8")
        watcher._on_change("sample", "a.py", target)
        assert calls, "expected sync_state persistence call"
        assert all(not held for _name, _state, held in calls), calls
    finally:
        _cleanup_watcher(watcher)


def test_arch_mcp_031_run_patch_paths_persist_outside_lock(
    tmp_path: Path, monkeypatch
) -> None:
    import batho.orchestrator.patch as patch_mod

    watcher, _tracker, calls, _repo = _watcher_with_spy(tmp_path)
    try:
        _run_patch_scenarios(watcher, calls, patch_mod, monkeypatch)
    finally:
        _cleanup_watcher(watcher)


def _run_patch_scenarios(watcher, calls, patch_mod, monkeypatch) -> None:
    watch = watcher._watches["sample"]
    watch.sync_state = "pending"
    watch.pending_files = set()
    watch.inflight_files = set()
    watch.boundary_pending = False
    watch.dirty = False
    watch.debounce_timer = None
    watch.staleness_timer = None
    watch.settle_timer = None
    watch.hold_timer = None
    watcher._run_patch("sample", reason="debounce")
    assert calls and all(not held for _n, _s, held in calls), calls

    calls.clear()
    monkeypatch.setattr(
        patch_mod,
        "run_patch",
        lambda options: SimpleNamespace(success=True, warnings=[]),
    )
    watcher._on_change("sample", "a.py", Path(watch.path) / "a.py")
    watch = watcher._watches["sample"]
    watch.pending_files = {"a.py"}
    watch.inflight_files = set()
    watch.sync_state = "pending"
    calls.clear()
    watcher._run_patch("sample", reason="manual")
    assert {state for _n, state, _h in calls} >= {"patching", "idle"}
    assert all(not held for _n, _s, held in calls), calls

    calls.clear()

    def _failing(options):
        raise RuntimeError("boom")

    monkeypatch.setattr(patch_mod, "run_patch", _failing)
    watch.sync_state = "pending"
    watch.pending_files = {"b.py"}
    watcher._run_patch("sample", reason="manual")
    assert any(state == "error" for _n, state, _h in calls)
    assert all(not held for _n, _s, held in calls), calls
