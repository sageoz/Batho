"""tools/suite/scoring.py — deterministic module risk scoring (spec 9.3)."""

from __future__ import annotations

CRITICALITY_WEIGHT = {"high": 1.0, "medium": 0.7, "low": 0.4}

WEIGHTS = {
    "coverage": 0.40,
    "type": 0.25,
    "bench": 0.15,
    "time": 0.10,
    "gap": 0.10,
}

SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}
SEVERITY_WEIGHT = {"critical": 4.0, "high": 2.5, "medium": 1.5, "low": 1.0}


def clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def risk_score(
    *,
    floor: float,
    line_pct: float,
    unit_tests: int,
    integration_required: bool,
    integration_tests: int,
    benchmark_required: bool,
    benchmark_count: int,
    timeout_violations: int,
    total_tests: int,
    weighted_gap_count: float,
    criticality: str,
) -> float:
    coverage_deficit = clamp((floor - line_pct) / floor) if floor else 0.0
    type_deficit = (0.5 if unit_tests == 0 else 0.0) + (
        0.25 if integration_required and integration_tests == 0 else 0.0
    )
    bench_deficit = 1.0 if benchmark_required and benchmark_count == 0 else 0.0
    time_penalty = min(1.0, timeout_violations / max(1, total_tests)) * 0.5
    gap_penalty = min(1.0, weighted_gap_count / 10)
    crit = CRITICALITY_WEIGHT.get(criticality, 0.7)
    score = (
        100
        * crit
        * (
            WEIGHTS["coverage"] * coverage_deficit
            + WEIGHTS["type"] * type_deficit
            + WEIGHTS["bench"] * bench_deficit
            + WEIGHTS["time"] * time_penalty
            + WEIGHTS["gap"] * gap_penalty
        )
    )
    return round(score, 1)
