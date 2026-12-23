"""benchmarks/workloads/mcp_query_latency.py — MCP tool-call latency.

Builds a small deterministic repo, creates the harness MCP app in-process,
and times repeated ``call_tool`` invocations for the query-family tools
(overview, query, entity, path, table). Emits one JSON object on stdout with
per-tool ``p95_ms``/``p50_ms`` plus the worst-tool aggregate ``p95_ms`` (the
budget metric).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SUITE_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_SUITE_ROOT))

from benchmarks.lib.corpus import make_python_repo  # noqa: E402

QUERY_CALLS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("batho_overview", {}),
    ("batho_query", {"query": "fn_0"}),
    ("batho_entity", {"name": "fn_0"}),
    ("batho_path", {"source_entity_id": "fn_0", "target_entity_id": "helper"}),
    ("batho_table", {"table": "agent_views", "describe": True}),
)

TOOLS: tuple[str, ...] = tuple(name for name, _ in QUERY_CALLS)


def _p95(samples: list[float]) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    index = min(len(ordered) - 1, int(len(ordered) * 0.95 + 0.9999) - 1)
    return ordered[index]


def _summarize(per_tool: dict[str, list[float]], measured_count: int) -> dict[str, float]:
    worst = 0.0
    summary: dict[str, float] = {}
    for tool in sorted(per_tool):
        samples = per_tool[tool]
        if not samples:
            continue
        tool_p95 = _p95(samples)
        summary[f"{tool}_p50_ms"] = float(statistics.median(samples))
        summary[f"{tool}_p95_ms"] = tool_p95
        worst = max(worst, tool_p95)
    summary["p95_ms"] = worst
    summary["tools_measured"] = float(measured_count)
    return summary


async def _measure(root: Path, repeats: int) -> dict[str, float]:
    from batho.mcp.registry import RepoRegistry
    from batho.mcp.server import create_app
    from batho.orchestrator.build import BuildOptions, run_build

    result = run_build(BuildOptions(root=root, force_full=True, no_plugins=True, no_progress=True))
    if not result.success:
        return {"error": 1.0, "p95_ms": 0.0}

    cfg = root / "mcp-repos.json"
    RepoRegistry(config_path=cfg).add("bench", str(root))
    app = create_app(
        registry_path=cfg,
        profile="harness",
        disabled_tools=set(),
        limits={},
        sessions_config={"enabled": False},
    )
    per_tool: dict[str, list[float]] = {tool: [] for tool in TOOLS}
    try:
        tools_map = await app.get_tools()
        available = set(tools_map) if isinstance(tools_map, dict) else {t.name for t in tools_map}
    except AttributeError:
        available = set(TOOLS)
    measured = [tool for tool in TOOLS if tool in available]
    calls = dict(QUERY_CALLS)
    for tool in measured:
        args = {"repo": "bench", **calls[tool]}
        await app.call_tool(tool, args)
        for _ in range(max(1, repeats)):
            started = time.monotonic()
            await app.call_tool(tool, args)
            per_tool[tool].append(round((time.monotonic() - started) * 1000, 2))
    return _summarize(per_tool, len(measured))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="batho-mcp-bench-") as td:
        root = make_python_repo(Path(td) / "repo")
        result = asyncio.run(_measure(root, args.repeats))
    payload = json.dumps(result, sort_keys=True)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(payload + "\n")
    print(payload)
    return 0 if "error" not in result else 2


if __name__ == "__main__":
    raise SystemExit(main())
