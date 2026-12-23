"""benchmarks/workloads/mcp_write_lock_latency.py — MCP write path + contention.

Builds a small fixture repo, creates the harness MCP app, warms the write
path with one ``batho_refine_apply`` call, then measures repeated calls
while another thread holds the canonical repository mutation lock. Emits
one JSON object on stdout with ``write_ms`` and ``contended_p95_ms`` (the
budget metric), plus samples.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SUITE_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_SUITE_ROOT))

_FIXTURE_REPO = _SUITE_ROOT / "tests" / "fixtures" / "enrich_repo"


def _p95(samples: list[float]) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    index = min(len(ordered) - 1, int(len(ordered) * 0.95 + 0.9999) - 1)
    return ordered[index]


async def _run_tool(app, tool: str, args: dict):
    return await app.call_tool(tool, args)


def measure(root: Path, repeats: int) -> dict:
    from batho.core.config.loader import reload_config
    from batho.orchestrator.build import BuildOptions, run_build
    from batho.orchestrator.lifecycle import open_repo_lock
    from batho.mcp.registry import RepoRegistry
    from batho.mcp.server import create_app

    shutil.copytree(_FIXTURE_REPO, root)
    reload_config()
    build = run_build(
        BuildOptions(root=root, force_full=True, no_progress=True)
    )
    if not build.success:
        return {"error": 1.0, "contended_p95_ms": 0.0, "p95_ms": 0.0}

    cfg = root / "mcp-repos.json"
    RepoRegistry(config_path=cfg).add("bench", str(root))
    app = create_app(
        registry_path=cfg,
        profile="harness",
        disabled_tools=set(),
        limits={},
        sessions_config={"enabled": False},
    )

    async def _measure() -> dict:
        args = {"repo": "bench"}
        started = time.monotonic()
        warm = await _run_tool(app, "batho_refine_apply", args)
        warm_ms = round((time.monotonic() - started) * 1000, 2)
        warm_sc = warm.structured_content or {}
        if warm.is_error and not (warm_sc.get("aborted") == "locked"):
            # A failed write (e.g. validation/reporting) is a workload error.
            return {
                "error": 1.0,
                "contended_p95_ms": 0.0,
                "p95_ms": 0.0,
                "detail": str(warm_sc)[:200],
            }

        ready = threading.Event()
        release = threading.Event()
        lock_holder: dict[str, object] = {}

        def _hold() -> None:
            lock = open_repo_lock(root)
            try:
                lock.__enter__()
                lock_holder["lock"] = lock
                ready.set()
                release.wait(timeout=60)
            except Exception as exc:  # pragma: no cover - surfaced below
                lock_holder["error"] = str(exc)
                ready.set()
            finally:
                if "lock" in lock_holder:
                    lock.__exit__(None, None, None)

        holder = threading.Thread(target=_hold, daemon=True)
        holder.start()
        ready.wait(timeout=10)
        if "error" in lock_holder or not holder.is_alive():
            release.set()
            holder.join(timeout=5)
            return {
                "error": 1.0,
                "contended_p95_ms": 0.0,
                "p95_ms": 0.0,
                "detail": f"lock holder failed: {lock_holder.get('error', '')}",
            }

        contended: list[float] = []
        lock_rejections = 0
        try:
            for _ in range(max(1, repeats)):
                started = time.monotonic()
                contended_res = await _run_tool(app, "batho_refine_apply", args)
                contended.append(
                    round((time.monotonic() - started) * 1000, 2)
                )
                sc = contended_res.structured_content or {}
                if (
                    contended_res.is_error
                    or sc.get("aborted") == "locked"
                    or "lock" in str(sc).lower()
                    or "already running" in str(sc).lower()
                ):
                    lock_rejections += 1
        finally:
            release.set()
            holder.join(timeout=5)

        ordered = sorted(contended)
        return {
            "write_ms": float(warm_ms),
            "contended_p50_ms": float(statistics.median(ordered)),
            "contended_p95_ms": float(_p95(contended)),
            "p95_ms": float(_p95(contended)),
            "contended_samples": contended,
            "contended_rejections": float(lock_rejections),
            "repeats": float(len(contended)),
        }

    return asyncio.run(_measure())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="batho-mcp-write-latency-") as td:
        root = Path(td) / "repo"
        result = measure(root, args.repeats)
    payload = json.dumps(result, sort_keys=True)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(payload + "\n")
    print(payload)
    return 0 if "error" not in result else 2


if __name__ == "__main__":
    raise SystemExit(main())
