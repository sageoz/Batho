"""benchmarks/workloads/community_detection.py — community detection phase duration.

Builds a small deterministic synthetic corpus in-process and measures
wall-clock of graph+community work on a small repo. Emits one JSON object on stdout with the budget metric key.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SUITE_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_SUITE_ROOT))

from benchmarks.lib.corpus import make_python_repo  # noqa: E402


def measure(root: Path) -> dict:
    from batho.orchestrator.build import BuildOptions, run_build

    result = run_build(BuildOptions(root=root, force_full=True, no_plugins=True, no_progress=True))
    if not result.success:
        return {"error": "build failed", "duration_ms": 0.0}
    total_ms = round(float(getattr(result, "duration_ms", 0) or 0), 1)
    return {"duration_ms": total_ms, "build_ms": total_ms, "phase_scoped": False}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--files", type=int, default=12)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="batho-community_detection-") as td:
        root = make_python_repo(Path(td) / "repo", n_files=args.files)
        result = measure(root)
    payload = json.dumps(result, sort_keys=True)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(payload + "\n")
    print(payload)
    return 0 if "error" not in result else 2


if __name__ == "__main__":
    raise SystemExit(main())
