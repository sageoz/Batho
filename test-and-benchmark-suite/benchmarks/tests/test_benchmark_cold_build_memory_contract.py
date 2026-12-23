"""Contract tests for the cold-build memory benchmark workload."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import yaml

from tests.support.paths import BENCHMARKS_ROOT

_BENCH = BENCHMARKS_ROOT / "workloads" / "cold_build_memory.py"
_BUDGETS = BENCHMARKS_ROOT / "budgets.yaml"


def _load_bench():
    spec = importlib.util.spec_from_file_location("bench_cold_build_memory", _BENCH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_rss_to_mb_platform_units() -> None:
    module = _load_bench()
    assert module._rss_to_mb(2 * 1024 * 1024, "darwin") == 2.0
    assert module._rss_to_mb(2048, "linux") == 2.0
    assert module._rss_to_mb(0, "darwin") == 0.0


def test_memory_budget_metric_contract() -> None:
    budgets = yaml.safe_load(_BUDGETS.read_text(encoding="utf-8"))
    spec = budgets["benchmarks"]["cold_build_memory"]
    assert spec["metric"] == "peak_rss_mb"
    assert spec["module"] == "orchestrator"
    assert spec["budget"]["op"] == "<="
    assert float(spec["timeout_s"]) > 0
    source = _BENCH.read_text(encoding="utf-8")
    assert "from __future__ import annotations" in source
