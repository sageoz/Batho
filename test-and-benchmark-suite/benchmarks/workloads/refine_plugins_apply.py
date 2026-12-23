"""benchmarks/workloads/refine_plugins_apply.py — refine/plugins apply loop.

Runs the real plugins-apply publication pipeline (``run_plugins_apply``)
end-to-end on a small deterministic fixture repo with a generated rule
plugin, repeated to report p50/p95 duration in milliseconds. The budget
metric is ``p95_ms``.
"""

from __future__ import annotations

import argparse
import json
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SUITE_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_SUITE_ROOT))

_FIXTURE_REPO = _SUITE_ROOT / "tests" / "fixtures" / "enrich_repo"
_GOLDEN_PLUGIN = _SUITE_ROOT / "tests" / "fixtures" / "plugins" / "golden_plugin.yaml"


def _p95(samples: list[float]) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    index = min(len(ordered) - 1, int(len(ordered) * 0.95 + 0.9999) - 1)
    return ordered[index]


def prepare_repo(root: Path) -> None:
    shutil.copytree(_FIXTURE_REPO, root)


def measure(root: Path, repeats: int) -> dict:
    from batho.core.config.loader import reload_config
    from batho.orchestrator.build import BuildOptions, run_build
    from batho.orchestrator.plugins_apply import (
        PluginsApplyOptions,
        run_plugins_apply,
    )

    reload_config()
    build = run_build(
        BuildOptions(root=root, force_full=True, no_progress=True)
    )
    if not build.success:
        return {"error": 1.0, "p95_ms": 0.0}
    plugin_dir = root / ".batho" / "plugins"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy(_GOLDEN_PLUGIN, plugin_dir / "bench_plugin.yaml")

    samples: list[float] = []
    for _ in range(max(1, repeats)):
        started = time.monotonic()
        result = run_plugins_apply(PluginsApplyOptions(root=root))
        elapsed_ms = round((time.monotonic() - started) * 1000, 2)
        if not result.success:
            return {
                "error": 1.0,
                "p95_ms": 0.0,
                "message": result.message,
            }
        samples.append(elapsed_ms)
    ordered = sorted(samples)
    return {
        "p50_ms": float(statistics.median(ordered)),
        "p95_ms": float(_p95(samples)),
        "min_ms": float(ordered[0]),
        "max_ms": float(ordered[-1]),
        "samples": samples,
        "repeats": float(len(samples)),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="batho-refine-plugins-apply-") as td:
        root = Path(td) / "repo"
        prepare_repo(root)
        result = measure(root, args.repeats)
    payload = json.dumps(result, sort_keys=True)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(payload + "\n")
    print(payload)
    return 0 if "error" not in result else 2


if __name__ == "__main__":
    raise SystemExit(main())
