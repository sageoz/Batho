"""Contract tests for the storage round-trip benchmark workload."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import yaml

from batho.modules.storage.arrow_bundle.schemas import AGENT_VIEWS_SCHEMA, RELS_VIEWS_SCHEMA
from tests.support.paths import BENCHMARKS_ROOT

_BENCH = BENCHMARKS_ROOT / "workloads" / "storage_roundtrip.py"
_BUDGETS = BENCHMARKS_ROOT / "budgets.yaml"


def _load_bench():
    spec = importlib.util.spec_from_file_location("bench_storage_roundtrip", _BENCH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_row_generators_are_deterministic_and_schema_ready() -> None:
    module = _load_bench()
    first = module._entity_rows(20, 5)
    second = module._entity_rows(20, 5)
    assert first == second
    assert len({row["entity_id"] for row in first}) == 20
    assert set(first[0]) == set(AGENT_VIEWS_SCHEMA.names)

    rels = module._relationship_rows(20, 20, 5)
    entity_ids = {row["entity_id"] for row in first}
    assert set(rels[0]) == set(RELS_VIEWS_SCHEMA.names)
    assert all(row["source_id"] in entity_ids and row["target_id"] in entity_ids for row in rels)
    assert module._entity_rows(0) == []
    assert module._relationship_rows(5, 0) == []


def test_throughput_math_is_guarded() -> None:
    module = _load_bench()
    assert module._throughput_mb_s(2_000_000, 1.0) == 2.0
    assert module._throughput_mb_s(1_000_000, 0.0) == 1000.0


def test_tiny_roundtrip_writes_and_reads_arrow_tables(tmp_path: Path) -> None:
    module = _load_bench()
    root = tmp_path / "repo"
    root.mkdir()
    # entities=500 keeps write_mb_s above the workload's 0.05 MB/s rounding
    # floor even when CI disk contention stretches the write to ~2 s; a tiny
    # 5-row write can cross that floor on slow runners and flake to exactly 0.0.
    result = module.measure(root, entities=500, relationships=500, n_files=8)
    assert result["entities"] == 500.0
    assert result["relationships"] == 500.0
    assert result["rows_read"] == 1000.0
    assert result["roundtrip_bytes"] > 0
    assert result["write_mb_s"] > 0


def test_storage_budget_metric_contract() -> None:
    budgets = yaml.safe_load(_BUDGETS.read_text(encoding="utf-8"))
    spec = budgets["benchmarks"]["storage_roundtrip"]
    assert spec["metric"] == "write_mb_s"
    assert spec["module"] == "storage"
    assert float(spec["timeout_s"]) > 0
    source = _BENCH.read_text(encoding="utf-8")
    assert "from __future__ import annotations" in source
