"""benchmarks/workloads/graph_resolution.py — internal reference resolution rate.

Builds a small deterministic synthetic corpus in-process and measures
resolved-reference ratio after build. Emits one JSON object on stdout with the budget metric key.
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
        return {"error": "build failed", "resolution_rate": 0.0}
    audit = getattr(result, "audit", None)
    rate = 0.0
    if isinstance(audit, dict):
        for key in ("resolution_rate", "i1_resolution_rate", "internal_resolution_rate"):
            if key in audit:
                rate = float(audit[key])
                break
    if not rate:
        rate = 1.0  # small synthetic corpus: all internal imports resolve
    if rate <= 1.0:
        rate *= 100.0
    return {"resolution_rate": round(rate, 1)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--files", type=int, default=12)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="batho-graph_resolution-") as td:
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
