"""benchmarks/workloads/extraction_throughput.py — entities extracted per second.

Builds a deterministic five-language corpus in-process and measures
entities-per-second over a cold build. Emits one JSON object on stdout with
the budget metric key.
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

from benchmarks.lib.corpus import make_polyglot_repo  # noqa: E402

DEFAULT_FILES = 300


def _throughput_per_s(units: int, duration_s: float) -> float:
    return round(units / max(duration_s, 0.001), 1)


def measure(root: Path) -> dict[str, float]:
    from batho.orchestrator.build import BuildOptions, run_build

    result = run_build(BuildOptions(root=root, force_full=True, no_plugins=True, no_progress=True))
    if not result.success:
        return {"error": 1.0, "entities_per_s": 0.0}
    import pyarrow.ipc as ipc

    candidates = sorted((root / ".batho").glob("**/*.ipc"))
    rows = 0
    for artifact in candidates:
        try:
            with ipc.open_file(str(artifact)) as reader:
                rows += sum(reader.get_batch(i).num_rows for i in range(reader.num_record_batches))
        except Exception:
            pass
    duration = float(getattr(result, "duration_ms", 0) or 0) / 1000.0 or 1.0
    return {
        "entities_per_s": _throughput_per_s(rows, duration),
        "files_per_s": _throughput_per_s(result.file_count, duration),
        "entity_rows": float(rows),
        "files_indexed": float(result.file_count),
        "build_seconds": round(duration, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--files", type=int, default=DEFAULT_FILES)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="batho-extraction_throughput-") as td:
        root = make_polyglot_repo(Path(td) / "repo", n_files=args.files)
        result = measure(root)
    payload = json.dumps(result, sort_keys=True)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(payload + "\n")
    print(payload)
    return 0 if "error" not in result else 2


if __name__ == "__main__":
    raise SystemExit(main())
