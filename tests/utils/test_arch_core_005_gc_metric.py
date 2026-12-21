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
    MemoryMonitor,
    MemoryStats,
    force_garbage_collection,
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


def test_arch_core_005_gc_objects_matches_gc_get_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_psutil(monkeypatch)
    monkeypatch.setattr(memory_monitor.gc, "get_count", lambda: (2, 3, 5))

    stats = MemoryMonitor().get_memory_stats()

    assert stats.gc_objects == 10


def test_arch_core_005_force_garbage_collection_reports_real_counts(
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


def test_arch_core_005_dead_monitor_apis_removed() -> None:
    for name in (
        "log_memory_stats",
        "get_system_memory_info",
        "check_memory_pressure",
    ):
        assert not hasattr(memory_monitor, name)
    assert not hasattr(MemoryMonitor, "log_memory_stats")


def test_arch_core_005_memory_stats_is_frozen() -> None:
    stats = MemoryStats(rss_mb=1.0, vms_mb=2.0, percent=3.0, available_mb=4.0, gc_objects=5)
    with pytest.raises(FrozenInstanceError):
        stats.rss_mb = 2.0  # type: ignore[misc]
