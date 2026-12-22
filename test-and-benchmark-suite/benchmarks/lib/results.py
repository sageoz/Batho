"""benchmarks/lib/results.py — result bundle schema validation + history."""

from __future__ import annotations

import json
import platform
from pathlib import Path

SCHEMA = "batho.benchmark.result.v1"


def environment_fingerprint() -> dict:
    return {
        "python": platform.python_version(),
        "platform": platform.system(),
        "machine": platform.machine(),
        "cpu_count": str(platform.python_implementation()) and __import__("os").cpu_count(),
    }


def validate_bundle(bundle: dict) -> list[str]:
    """Structural validation of a benchmark result bundle."""
    problems: list[str] = []
    if bundle.get("schema") != SCHEMA:
        problems.append(f"schema != {SCHEMA}")
    results = bundle.get("results")
    if not isinstance(results, list):
        problems.append("results missing/not a list")
        return problems
    for index, entry in enumerate(results):
        for key in ("id", "module", "metric", "unit", "value", "status", "timeout_s"):
            if key not in entry:
                problems.append(f"results[{index}] missing {key}")
        if entry.get("status") not in ("pass", "fail", "timeout", "error", "skip"):
            problems.append(f"results[{index}] bad status {entry.get('status')!r}")
    summary = bundle.get("summary", {})
    for key in ("total", "passed", "failed"):
        if key not in summary:
            problems.append(f"summary missing {key}")
    return problems


def append_history(history_path: Path, bundle: dict) -> None:
    history_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(bundle, sort_keys=True)
    with history_path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def load_previous(history_path: Path) -> dict | None:
    if not history_path.exists():
        return None
    lines = [line for line in history_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        return None
    return json.loads(lines[-1])
