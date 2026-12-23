"""tests/utils/test_arch_core_005_gc_metric.py — ARCH-CORE-005.

GC object metrics use ``gc.get_count()`` instead of a nonexistent ``count`` key
in ``gc.get_stats()``; dead monitor APIs are removed and ``MemoryStats`` is
immutable.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from batho.utils import memory_monitor
from batho.utils.memory_monitor import (
    LARGE_ALLOCATION_GC_THRESHOLDS,
    MemoryMonitor,
    MemoryStats,
    force_garbage_collection,
    large_allocation_scope,
)


class _FakeMemoryInfo:
    rss = 100 * 1024 * 1024
    vms = 200 * 1024 * 1024


class _FakeVirtualMemory:
    available = 1024 * 1024 * 1024


class _FakeProcess:
    def memory_info(self):
        return _FakeMemoryInfo()

    def memory_percent(self) -> float:
        return 1.5


class _FakePsutil:
    def Process(self, pid: int):
        return _FakeProcess()

    def virtual_memory(self):
        return _FakeVirtualMemory()


def _install_fake_psutil(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(memory_monitor, "_psutil", _FakePsutil())
    monkeypatch.setattr(memory_monitor, "_PSUTIL_AVAILABLE", True)


def test_gc_objects_matches_gc_get_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_psutil(monkeypatch)
    monkeypatch.setattr(memory_monitor.gc, "get_count", lambda: (2, 3, 5))

    stats = MemoryMonitor().get_memory_stats()

    assert stats.gc_objects == 10


def test_force_garbage_collection_reports_real_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = iter([(4, 5, 6), (1, 0, 2)])
    monkeypatch.setattr(memory_monitor.gc, "get_count", lambda: next(counts))
    monkeypatch.setattr(memory_monitor.gc, "collect", lambda: 42)

    result = force_garbage_collection()

    assert result == {
        "collected_objects": 42,
        "objects_before": 15,
        "objects_after": 3,
        "objects_freed": 12,
        "collections_performed": 1,
    }


def test_large_allocation_scope_restores_collector_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(memory_monitor.gc, "get_threshold", lambda: (700, 10, 10))
    monkeypatch.setattr(
        memory_monitor.gc,
        "set_threshold",
        lambda *thresholds: calls.append(("set_threshold", thresholds)),
    )
    monkeypatch.setattr(
        memory_monitor.gc, "freeze", lambda: calls.append(("freeze", None))
    )
    monkeypatch.setattr(
        memory_monitor.gc, "unfreeze", lambda: calls.append(("unfreeze", None))
    )

    with large_allocation_scope():
        pass

    assert calls == [
        ("set_threshold", LARGE_ALLOCATION_GC_THRESHOLDS),
        ("freeze", None),
        ("unfreeze", None),
        ("set_threshold", (700, 10, 10)),
    ]


def test_dead_monitor_apis_removed() -> None:
    for name in (
        "log_memory_stats",
        "get_system_memory_info",
        "check_memory_pressure",
    ):
        assert not hasattr(memory_monitor, name)
    assert not hasattr(MemoryMonitor, "log_memory_stats")


def test_memory_stats_is_frozen() -> None:
    stats = MemoryStats(
        rss_mb=1.0, vms_mb=2.0, percent=3.0, available_mb=4.0, gc_objects=5
    )
    with pytest.raises(FrozenInstanceError):
        stats.rss_mb = 2.0  # type: ignore[misc]
