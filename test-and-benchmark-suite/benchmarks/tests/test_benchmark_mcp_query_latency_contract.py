"""Contract tests for the MCP query-latency benchmark workload."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import yaml

from tests.support.paths import BENCHMARKS_ROOT

_BENCH = BENCHMARKS_ROOT / "workloads" / "mcp_query_latency.py"
_BUDGETS = BENCHMARKS_ROOT / "budgets.yaml"


def _load_bench():
    spec = importlib.util.spec_from_file_location("bench_mcp_query_latency", _BENCH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_query_latency_covers_query_family_tools() -> None:
    module = _load_bench()
    required = {
        "batho_overview",
        "batho_query",
        "batho_entity",
        "batho_path",
        "batho_table",
    }
    assert required <= set(module.TOOLS)
    assert len(module.TOOLS) == len(set(module.TOOLS))
    assert all(args.get("repo") is None for _, args in module.QUERY_CALLS)


def test_p95_and_summary_aggregate_worst_tool() -> None:
    module = _load_bench()
    assert module._p95([]) == 0.0
    assert module._p95([5.0, 1.0, 3.0]) == 5.0

    summary = module._summarize({"b": [10.0, 20.0], "a": [1.0, 2.0]}, 2)
    assert summary["a_p50_ms"] == 1.5
    assert summary["a_p95_ms"] == 2.0
    assert summary["b_p95_ms"] == 20.0
    assert summary["p95_ms"] == 20.0
    assert summary["tools_measured"] == 2.0


def test_mcp_latency_budget_metric_contract() -> None:
    budgets = yaml.safe_load(_BUDGETS.read_text(encoding="utf-8"))
    spec = budgets["benchmarks"]["mcp_query_latency"]
    assert spec["metric"] == "p95_ms"
    assert spec["module"] == "mcp"
    assert float(spec["timeout_s"]) > 0
    source = _BENCH.read_text(encoding="utf-8")
    assert "from __future__ import annotations" in source
