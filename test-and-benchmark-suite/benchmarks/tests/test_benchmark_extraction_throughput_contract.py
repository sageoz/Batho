"""Contract tests for the extraction-throughput benchmark workload."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import yaml

from benchmarks.lib.corpus import POLYGLOT_LANGUAGES, make_polyglot_repo
from tests.support.paths import BENCHMARKS_ROOT

_BENCH = BENCHMARKS_ROOT / "workloads" / "extraction_throughput.py"
_BUDGETS = BENCHMARKS_ROOT / "budgets.yaml"


def _load_bench():
    spec = importlib.util.spec_from_file_location("bench_extraction_throughput", _BENCH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_polyglot_corpus_is_deterministic_and_covers_five_languages(tmp_path: Path) -> None:
    first_root = make_polyglot_repo(tmp_path / "a", n_files=10)
    second_root = make_polyglot_repo(tmp_path / "b", n_files=10)
    first_files = sorted(path.relative_to(first_root) for path in first_root.rglob("*") if path.is_file())
    second_files = sorted(path.relative_to(second_root) for path in second_root.rglob("*") if path.is_file())
    assert first_files == second_files
    assert len(first_files) == 10
    assert {path.suffix for path in first_files} == {".py", ".js", ".ts", ".go", ".rs"}
    assert len(POLYGLOT_LANGUAGES) == 5
    for rel in first_files:
        assert (first_root / rel).read_bytes() == (second_root / rel).read_bytes(), rel


def test_extraction_throughput_budget_contract() -> None:
    module = _load_bench()
    assert module._throughput_per_s(1000, 2.0) == 500.0
    assert module._throughput_per_s(10, 0.0) == 10000.0
    assert module.DEFAULT_FILES == 300
    budgets = yaml.safe_load(_BUDGETS.read_text(encoding="utf-8"))
    spec = budgets["benchmarks"]["extraction_throughput"]
    assert spec["metric"] == "entities_per_s"
    assert spec["module"] == "extraction"
    assert float(spec["timeout_s"]) > 0
    source = _BENCH.read_text(encoding="utf-8")
    assert "from __future__ import annotations" in source
