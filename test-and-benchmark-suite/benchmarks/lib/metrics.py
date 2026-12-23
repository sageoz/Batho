"""benchmarks/lib/metrics.py — timing/RSS/size measurement helpers."""

from __future__ import annotations

import statistics
import time
from pathlib import Path


def median(values: list[float]) -> float:
    return statistics.median(values) if values else 0.0


def p95(values: list[float]) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return values[0]
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(len(ordered) * 0.95 + 0.9999) - 1)
    return ordered[index]


def dir_size_bytes(root: Path) -> int:
    total = 0
    for path in root.rglob("*"):
        if path.is_file():
            total += path.stat().st_size
    return total


class Timer:
    def __init__(self) -> None:
        self.started = time.monotonic()

    def elapsed_ms(self) -> float:
        return round((time.monotonic() - self.started) * 1000, 1)
