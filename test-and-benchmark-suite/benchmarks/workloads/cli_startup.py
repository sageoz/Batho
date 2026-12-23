"""benchmarks/workloads/cli_startup.py — CLI cold-start latency.

Measures ``batho --version`` subprocess startup time (p50/p95 over
repeats). Emits one JSON object on stdout: ``{"p50_ms": …, "p95_ms": …,
"min_ms": …, "max_ms": …, "samples": [...]}``.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

_CLI = Path(__file__).resolve().parents[3] / "batho_cli.py"


def measure(repeats: int, cli_args: list[str]) -> dict:
    samples: list[float] = []
    for _ in range(max(1, repeats)):
        started = time.monotonic()
        subprocess.run(
            [sys.executable, str(_CLI), *cli_args],
            capture_output=True,
            timeout=30,
            env=None,
        )
        samples.append(round((time.monotonic() - started) * 1000, 1))
    ordered = sorted(samples)
    p95_index = min(len(ordered) - 1, int(len(ordered) * 0.95 + 0.9999) - 1)
    return {
        "samples": samples,
        "p50_ms": statistics.median(ordered),
        "p95_ms": ordered[p95_index],
        "min_ms": ordered[0],
        "max_ms": ordered[-1],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    result = measure(args.repeats, ["--version"])
    payload = json.dumps(result, sort_keys=True)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(payload + "\n")
    print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
