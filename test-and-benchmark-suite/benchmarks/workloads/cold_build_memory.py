"""benchmarks/workloads/cold_build_memory.py — peak RSS of an in-process cold build.

Builds a small deterministic synthetic corpus in-process and measures
peak resident memory across a cold build. Emits one JSON object on stdout
with the budget metric key.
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


def _rss_to_mb(maxrss: int, platform: str) -> float:
    if platform == "darwin":
        return round(maxrss / (1024 * 1024), 1)
    return round(maxrss / 1024, 1)


def measure(root: Path) -> dict[str, float]:
    import resource

    from batho.orchestrator.build import BuildOptions, run_build

    result = run_build(BuildOptions(root=root, force_full=True, no_plugins=True, no_progress=True))
    after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if not result.success:
        return {"error": 1.0, "peak_rss_mb": 0.0}
    return {
        "peak_rss_mb": _rss_to_mb(after, sys.platform),
        "peak_rss_bytes": float(after if sys.platform == "darwin" else after * 1024),
        "entities": float(result.entity_count),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--files", type=int, default=12)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="batho-cold_build_memory-") as td:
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
