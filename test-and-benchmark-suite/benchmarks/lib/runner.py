"""benchmarks/lib/runner.py — subprocess execution with timeouts and repeats.

Every workload runs as a subprocess with a hard ``timeout_s`` (spec section
7.2): the runner repeats per the budget profile, aggregates median/min/max,
and never leaves a timed-out process running.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

DETERMINISTIC_ENV = {
    "PYTHONHASHSEED": "0",
    "TZ": "UTC",
    "LC_ALL": "C",
    "LANG": "C",
    "BATHO_NO_PROGRESS": "1",
}


@dataclass(slots=True)
class RunOutcome:
    command: list[str]
    exit_code: int
    duration_ms: float
    stdout: str
    stderr: str
    timed_out: bool = False


@dataclass(slots=True)
class RepeatResult:
    durations_ms: list[float] = field(default_factory=list)
    outcomes: list[RunOutcome] = field(default_factory=list)

    @property
    def median_ms(self) -> float:
        ordered = sorted(self.durations_ms)
        if not ordered:
            return 0.0
        mid = len(ordered) // 2
        if len(ordered) % 2:
            return ordered[mid]
        return (ordered[mid - 1] + ordered[mid]) / 2

    @property
    def min_ms(self) -> float:
        return min(self.durations_ms) if self.durations_ms else 0.0

    @property
    def max_ms(self) -> float:
        return max(self.durations_ms) if self.durations_ms else 0.0


def deterministic_env(base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(base if base is not None else os.environ)
    env.update(DETERMINISTIC_ENV)
    return env


def run_once(command: list[str], *, cwd: Path, timeout_s: float, env: dict[str, str] | None = None) -> RunOutcome:
    started = time.monotonic()
    try:
        proc = subprocess.run(
            command,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=env or deterministic_env(),
        )
        duration_ms = round((time.monotonic() - started) * 1000, 1)
        return RunOutcome(
            command=list(command),
            exit_code=proc.returncode,
            duration_ms=duration_ms,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )
    except subprocess.TimeoutExpired as exc:
        duration_ms = round((time.monotonic() - started) * 1000, 1)
        return RunOutcome(
            command=list(command),
            exit_code=124,
            duration_ms=duration_ms,
            stdout=(exc.stdout or "") if isinstance(exc.stdout, str) else "",
            stderr=(exc.stderr or "") if isinstance(exc.stderr, str) else "",
            timed_out=True,
        )


def run_repeated(command: list[str], *, cwd: Path, timeout_s: float, repeats: int, env: dict[str, str] | None = None) -> RepeatResult:
    result = RepeatResult()
    for _ in range(max(1, repeats)):
        outcome = run_once(command, cwd=cwd, timeout_s=timeout_s, env=env)
        result.outcomes.append(outcome)
        result.durations_ms.append(outcome.duration_ms)
        if outcome.timed_out:
            break
    return result


def python_cmd(script: Path, args: list[str]) -> list[str]:
    return [sys.executable, str(script), *args]
