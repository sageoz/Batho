"""benchmarks/lib/machine.py — machine-speed probe and budget scaling.

CI runner pools are heterogeneous: the same workload measures up to ~1.5x
slower on one machine class than another with byte-identical code, so no
absolute time budget can be both tight enough to catch regressions and
loose enough to survive the slow class. The probe measures the machine
itself — fixed work that never depends on batho code, so an engine
regression can never inflate the factor and normalize itself away — and
time-based budgets scale by ``measured / reference`` before evaluation.

Scaling inference by unit (overridable per spec with ``machine_scaled``):

  - time units (``ms``, ``s``) with ``<=``  -> budget scales up by factor
  - throughput units (``eps``, ``mbps``) with ``>=`` -> floor scales down
  - everything else (``percent``, ``bytes``, ``mb``, counts) -> invariant
"""

from __future__ import annotations

import statistics
import tempfile
import time
from pathlib import Path

TIME_UNITS: frozenset[str] = frozenset({"ms", "s"})
THROUGHPUT_UNITS: frozenset[str] = frozenset({"eps", "mbps"})

_CPU_ITERATIONS = 2_000_000
_CPU_REPS = 5
_IO_BYTES = 16 * 1024 * 1024
_IO_CHUNK = 64 * 1024
_IO_REPS = 3

DEFAULT_CLAMP_MIN = 0.5
DEFAULT_CLAMP_MAX = 3.0


def _cpu_work(iterations: int) -> int:
    """Dependent integer recurrence — sequential, unoptimizable, fixed cost."""
    acc = 0
    for i in range(iterations):
        acc = (acc * 1103515245 + 12345 + i) % 2147483648
    return acc


def probe_cpu_ms(reps: int = _CPU_REPS) -> float:
    """Median wall time of fixed pure-Python CPU work across ``reps``."""
    samples: list[float] = []
    _cpu_work(1000)  # warmup: bytecode cache, allocator arenas
    for _ in range(max(1, reps)):
        started = time.perf_counter()
        _cpu_work(_CPU_ITERATIONS)
        samples.append((time.perf_counter() - started) * 1000)
    return statistics.median(samples)


def probe_io_ms(reps: int = _IO_REPS) -> float:
    """Median wall time of a fixed write+fsync+read pattern."""
    payload = b"x" * _IO_CHUNK
    chunks = _IO_BYTES // _IO_CHUNK
    samples: list[float] = []
    for _ in range(max(1, reps)):
        with tempfile.TemporaryDirectory(prefix="batho-probe-") as td:
            path = Path(td) / "probe.bin"
            started = time.perf_counter()
            with path.open("wb") as fh:
                for _ in range(chunks):
                    fh.write(payload)
                fh.flush()
                import os

                os.fsync(fh.fileno())
            with path.open("rb") as fh:
                while fh.read(_IO_CHUNK):
                    pass
            samples.append((time.perf_counter() - started) * 1000)
    return statistics.median(samples)


def machine_factor(
    measured_cpu_ms: float,
    reference_cpu_ms: float,
    *,
    clamp_min: float = DEFAULT_CLAMP_MIN,
    clamp_max: float = DEFAULT_CLAMP_MAX,
) -> float:
    """Clamped machine-speed factor; 1.0 means reference-class machine."""
    if reference_cpu_ms <= 0 or measured_cpu_ms <= 0:
        return 1.0
    raw = measured_cpu_ms / reference_cpu_ms
    return min(clamp_max, max(clamp_min, raw))


def scaling_mode(spec: dict) -> str:
    """How a budget scales with machine speed: ``up``, ``down`` or ``none``.

    ``machine_scaled`` in the spec overrides unit inference explicitly.
    """
    override = spec.get("machine_scaled")
    if override is False:
        return "none"
    if override is True:
        op = spec.get("budget", {}).get("op", "<=")
        return "down" if op == ">=" else "up"
    unit = str(spec.get("unit", "")).lower()
    op = spec.get("budget", {}).get("op", "<=")
    if unit in TIME_UNITS and op == "<=":
        return "up"
    if unit in THROUGHPUT_UNITS and op == ">=":
        return "down"
    return "none"


def scaled_budget_value(spec: dict, factor: float) -> float:
    """Effective budget limit for ``spec`` at machine-speed ``factor``."""
    limit = float(spec.get("budget", {}).get("value", 0.0))
    mode = scaling_mode(spec)
    if mode == "up":
        return limit * factor
    if mode == "down":
        return limit / factor
    return limit
