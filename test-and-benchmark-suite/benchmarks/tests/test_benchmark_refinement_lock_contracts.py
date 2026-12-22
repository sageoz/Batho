"""Contract tests for refine/apply, community replay, and MCP lock workloads."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import yaml

from tests.support.paths import BENCHMARKS_ROOT

_WORKLOADS = BENCHMARKS_ROOT / "workloads"
_BUDGETS = BENCHMARKS_ROOT / "budgets.yaml"


def _load(name: str):
    path = _WORKLOADS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"bench_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_catalog_entries_and_profiles_cover_gap_workloads() -> None:
    budgets = yaml.safe_load(_BUDGETS.read_text(encoding="utf-8"))
    expected = {
        "refine_plugins_apply": ("orchestrator", "p95_ms"),
        "community_refine_replay": ("graph", "p95_ms"),
        "mcp_write_lock_latency": ("mcp", "contended_p95_ms"),
    }
    for name, (module, metric) in expected.items():
        spec = budgets["benchmarks"][name]
        assert spec["module"] == module
        assert spec["metric"] == metric
        assert spec["implemented"] is True
        assert spec["budget"]["op"] == "<="
        assert float(spec["budget"]["value"]) > 0
        assert float(spec["timeout_s"]) > 0
        assert (_WORKLOADS / f"{name}.py").is_file()
        assert name in budgets["profiles"]["full"]
        assert name in budgets["profiles"]["ci"]


def test_community_replay_workload_is_deterministic_and_replays() -> None:
    module = _load("community_refine_replay")
    rows1, journal1 = module.build_workload()
    rows2, journal2 = module.build_workload()
    assert rows1 == rows2 and journal1 == journal2
    assert len(rows1) == module.N_COMMUNITIES
    assert len(journal1) > module.MERGED_GROUPS
    assert {e["op"] for e in journal1} == {"merge", "label"}
    result = module.measure(repeats=1)
    assert "error" not in result
    assert result["replayed"] > 0
    assert result["p95_ms"] >= 0.0


def test_refine_workload_uses_publication_pipeline() -> None:
    module = _load("refine_plugins_apply")
    source = (_WORKLOADS / "refine_plugins_apply.py").read_text(encoding="utf-8")
    assert "from __future__ import annotations" in source
    assert "run_plugins_apply" in source
    assert "PluginsApplyOptions" in source
    assert "no_plugins=True" not in source  # keep rules path enabled
    assert module._p95([]) == 0.0
    assert module._p95([1.0, 5.0, 3.0]) == 5.0


def test_mcp_write_lock_workload_exercises_lock_contention() -> None:
    source = (_WORKLOADS / "mcp_write_lock_latency.py").read_text(encoding="utf-8")
    assert "from __future__ import annotations" in source
    assert "open_repo_lock" in source
    assert "batho_refine_apply" in source
    assert "contended_p95_ms" in source
    module = _load("mcp_write_lock_latency")
    assert module._p95([]) == 0.0
    assert module._p95([2.0, 10.0, 4.0]) == 10.0
