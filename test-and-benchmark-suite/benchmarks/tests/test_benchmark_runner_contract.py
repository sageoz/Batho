"""Contract tests for the unified benchmark runner (python -m test-and-benchmark-suite.benchmarks)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from tests.support.paths import BENCHMARKS_ROOT, REPO_ROOT, SUITE_ROOT

BUDGETS = BENCHMARKS_ROOT / "budgets.yaml"
WORKLOADS = BENCHMARKS_ROOT / "workloads"


def _budgets() -> dict:
    return yaml.safe_load(BUDGETS.read_text(encoding="utf-8"))


def test_catalog_has_all_registered_workloads():
    data = _budgets()
    expected = {
        "artifact_size",
        "cli_startup",
        "cold_build",
        "cold_build_memory",
        "community_detection",
        "community_refine_replay",
        "extraction_throughput",
        "graph_resolution",
        "mcp_query_latency",
        "mcp_write_lock_latency",
        "patch_fixed_cost",
        "refine_plugins_apply",
        "stdlib_resolution",
        "storage_roundtrip",
    }
    assert set(data["benchmarks"]) == expected


def test_every_workload_has_finite_timeout_and_budget():
    data = _budgets()
    for bench_id, spec in sorted(data["benchmarks"].items()):
        assert spec.get("timeout_s"), f"{bench_id} missing finite timeout_s"
        budget = spec.get("budget", {})
        assert budget.get("op") in ("<=", ">=", "=="), f"{bench_id} bad budget op"
        assert isinstance(budget.get("value"), (int, float)), f"{bench_id} missing budget value"
        assert spec.get("metric"), f"{bench_id} missing metric key"


def test_implemented_workloads_have_files():
    data = _budgets()
    for bench_id, spec in sorted(data["benchmarks"].items()):
        workload = WORKLOADS / f"{bench_id}.py"
        if spec.get("implemented", True):
            assert workload.exists(), f"{bench_id} implemented but {workload} missing"


def test_profiles_reference_only_catalog_entries():
    data = _budgets()
    catalog = set(data["benchmarks"])
    for profile, members in data.get("profiles", {}).items():
        unknown = set(members) - catalog
        assert not unknown, f"profile {profile} references unknown workloads: {unknown}"


def test_result_row_schema_keys():
    from benchmarks.cli import run_benchmark

    spec = {"module": "m", "metric": "x", "unit": "ms", "timeout_s": 10, "budget": {"op": "<=", "value": 10.0}, "implemented": False}
    row = run_benchmark("nonexistent_probe", spec, root=REPO_ROOT)
    for key in ("module", "metric", "value", "unit", "budget", "status", "timeout_s", "duration_ms", "repeats", "detail"):
        assert key in row, key
    assert row["status"] == "skip"


def test_budget_evaluation_operators():
    from benchmarks.lib.budget import evaluate

    assert evaluate("<=", 9.0, 10.0) is True
    assert evaluate("<=", 11.0, 10.0) is False
    assert evaluate(">=", 95.0, 90.0) is True
    assert evaluate(">=", 80.0, 90.0) is False
    assert evaluate("==", 3.0, 3.0) is True


def test_corpus_generator_is_deterministic(tmp_path: Path):
    import sys

    sys.path.insert(0, str(SUITE_ROOT))
    from benchmarks.lib.corpus import make_python_repo

    first = make_python_repo(tmp_path / "a", n_files=4)
    second = make_python_repo(tmp_path / "b", n_files=4)
    files_a = sorted(p.name for p in first.iterdir())
    files_b = sorted(p.name for p in second.iterdir())
    assert files_a == files_b
    for name in files_a:
        assert (first / name).read_bytes() == (second / name).read_bytes(), name
