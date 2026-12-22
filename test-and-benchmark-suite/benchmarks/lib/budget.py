"""benchmarks/lib/budget.py — budget evaluation for benchmark results."""

from __future__ import annotations

OPS = {
    "<=": lambda value, limit: value <= limit,
    ">=": lambda value, limit: value >= limit,
    "==": lambda value, limit: value == limit,
    "<": lambda value, limit: value < limit,
    ">": lambda value, limit: value > limit,
}


def evaluate(op: str, value: float, limit: float) -> bool:
    """Evaluate ``value <op> limit``; unknown ops fail closed."""
    fn = OPS.get(op)
    if fn is None:
        return False
    return bool(fn(value, limit))


def verdict(status: bool) -> str:
    return "pass" if status else "fail"
