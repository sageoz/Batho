"""benchmarks/workloads/artifact_size.py — artifact size in bytes after build.

Builds a small deterministic synthetic corpus in-process and measures
artifact byte size and row counts across the `.batho` IPC tables. Emits one
JSON object on stdout with the budget metric key.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Iterable

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SUITE_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_SUITE_ROOT))

from benchmarks.lib.corpus import make_python_repo  # noqa: E402


def _artifact_stats(paths: Iterable[Path]) -> tuple[int, int]:
    import pyarrow.ipc as ipc

    files = [path for path in paths if path.exists()]
    size = sum(path.stat().st_size for path in files)
    rows = 0
    for artifact in files:
        try:
            with ipc.open_file(str(artifact)) as reader:
                rows += sum(reader.get_batch(i).num_rows for i in range(reader.num_record_batches))
        except Exception:
            continue
    return size, rows


def measure(root: Path) -> dict[str, float]:
    from batho.orchestrator.build import BuildOptions, run_build

    result = run_build(BuildOptions(root=root, force_full=True, no_plugins=True, no_progress=True))
    if not result.success:
        return {"error": 1.0, "artifact_bytes": 0.0}
    candidates = sorted((root / ".batho").glob("**/*.ipc"))
    size, rows = _artifact_stats(candidates)
    return {
        "artifact_bytes": float(size),
        "artifact_rows": float(rows),
        "artifact_files": float(len(candidates)),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--files", type=int, default=12)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="batho-artifact_size-") as td:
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
