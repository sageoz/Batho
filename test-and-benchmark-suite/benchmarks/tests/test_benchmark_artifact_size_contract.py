"""Contract tests for the artifact-size benchmark workload."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import yaml

from batho.modules.storage.arrow_bundle.schemas import AGENT_VIEWS_SCHEMA
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc
from tests.support.paths import BENCHMARKS_ROOT

_BENCH = BENCHMARKS_ROOT / "workloads" / "artifact_size.py"
_BUDGETS = BENCHMARKS_ROOT / "budgets.yaml"


def _load_bench():
    spec = importlib.util.spec_from_file_location("bench_artifact_size", _BENCH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_artifact_stats_counts_bytes_and_rows(tmp_path: Path) -> None:
    module = _load_bench()
    path = tmp_path / "agent_views.v1.ipc"
    row = {
        "file_id": 1,
        "entity_id": "e1",
        "name": "fn",
        "entity_type": "FUNCTION",
        "start_line": 1,
        "end_line": 1,
        "signature": None,
        "content_hash": None,
        "is_exported": False,
        "fqn": "fn",
        "metadata_json": None,
    }
    write_simple_ipc([row], AGENT_VIEWS_SCHEMA, path)
    size, rows = module._artifact_stats([path])
    assert size == path.stat().st_size
    assert rows == 1
    assert module._artifact_stats([]) == (0, 0)
    assert module._artifact_stats([tmp_path / "missing.ipc"]) == (0, 0)


def test_artifact_budget_metric_contract() -> None:
    budgets = yaml.safe_load(_BUDGETS.read_text(encoding="utf-8"))
    spec = budgets["benchmarks"]["artifact_size"]
    assert spec["metric"] == "artifact_bytes"
    assert spec["module"] == "compression"
    assert float(spec["timeout_s"]) > 0
    source = _BENCH.read_text(encoding="utf-8")
    assert "from __future__ import annotations" in source
