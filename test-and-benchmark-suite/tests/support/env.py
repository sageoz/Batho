"""tests/support/env.py — environment isolation helpers.

Deterministic subprocess environments and wait helpers shared across the
suite (spec section 8.1/8.3).
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping

DETERMINISTIC_ENV: dict[str, str] = {
    "PYTHONHASHSEED": "0",
    "TZ": "UTC",
    "LC_ALL": "C",
    "LANG": "C",
    "BATHO_NO_PROGRESS": "1",
}

BATHO_ENV_PREFIX = "BATHO_"


def deterministic_env(base: Mapping[str, str] | None = None, **overrides: str) -> dict[str, str]:
    """Return a subprocess environment pinned for determinism."""
    env = dict(base if base is not None else os.environ)
    env.update(DETERMINISTIC_ENV)
    env.update({k: v for k, v in overrides.items() if v is not None})
    return env


def scrub_batho_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a copy of *env* with every ``BATHO_*`` key removed."""
    source = dict(env if env is not None else os.environ)
    return {k: v for k, v in source.items() if not k.startswith(BATHO_ENV_PREFIX)}


def wait_until(predicate: Callable[[], bool], timeout_s: float = 5.0, interval_s: float = 0.02) -> bool:
    """Poll *predicate* until true or *timeout_s* elapses.

    Event-driven waits replace fixed ``time.sleep`` calls in integration
    tests; returns False on timeout so callers can assert with context.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval_s)
    return predicate()
