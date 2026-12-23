"""test-and-benchmark-suite/tests/integration/suite/test_suite_analyzer.py — analyzer determinism and scoring."""

from __future__ import annotations

import json
from pathlib import Path

from tools.suite.analyzer import analyze, data_digest
from tools.suite.scoring import risk_score

from tests.support.paths import REPO_ROOT as REPO
_CACHE: dict = {}


def _analysis():
    if "payload" not in _CACHE:
        _CACHE["payload"] = analyze(REPO, generated_at="2026-01-01T00:00:00Z")
    return _CACHE["payload"]


def test_analyzer_emits_sorted_deterministic_payload():
    first = _analysis()
    second = _analysis()
    assert first == second, "analyzer output must be deterministic for identical inputs"
    files = first["files"]
    assert files == sorted(files, key=lambda f: f["file"])
    assert first["data_digest"] == data_digest(first)


def test_analyzer_schema_and_required_sections():
    payload = _analysis()
    assert payload["schema"] == "batho.suite.data.v1"
    for key in ("summary", "modules", "gaps", "files", "benchmarks", "split_tasks", "known_failures"):
        assert key in payload, key
    findings = payload["summary"]["findings"]
    assert findings["total"] >= findings["mapped"]


def test_gap_ordering_is_severity_then_risk():
    payload = _analysis()
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    keys = [order.get(g["severity"], 9) for g in payload["gaps"]]
    assert keys == sorted(keys), "gaps must be severity-ordered"


def test_benchmark_required_modules_are_mapped_from_catalog():
    payload = _analysis()
    required = {mid for mid, entry in payload["modules"].items() if entry["benchmark_required"]}
    assert required, "manifest should declare benchmark_required modules"
    unmapped = sorted(mid for mid in required if not payload["modules"][mid]["benchmarks"])
    assert not unmapped, f"required modules without catalog mapping: {unmapped}"
    bench_gaps = [g for g in payload["gaps"] if g["rule"] == "GAP-BENCH-001"]
    assert not bench_gaps, f"unexpected benchmark gaps: {bench_gaps}"
    assert "mcp_query_latency" in payload["modules"]["mcp"]["benchmarks"]
    assert "storage_roundtrip" in payload["modules"]["modules.storage"]["benchmarks"]
    assert "extraction_throughput" in payload["modules"]["modules.extraction"]["benchmarks"]
    assert "artifact_size" in payload["modules"]["modules.compression"]["benchmarks"]
    assert "cold_build" in payload["modules"]["orchestrator"]["benchmarks"]


def test_risk_score_bounds_and_monotonicity():
    base = risk_score(
        floor=80, line_pct=80, unit_tests=10, integration_required=False,
        integration_tests=0, benchmark_required=False, benchmark_count=0,
        timeout_violations=0, total_tests=10, weighted_gap_count=0, criticality="medium",
    )
    worse = risk_score(
        floor=80, line_pct=20, unit_tests=0, integration_required=True,
        integration_tests=0, benchmark_required=True, benchmark_count=0,
        timeout_violations=5, total_tests=10, weighted_gap_count=8, criticality="high",
    )
    assert 0.0 <= base <= 100.0
    assert worse > base
    assert worse <= 100.0


def test_zero_coverage_full_deficit_scores_max_coverage_component():
    score = risk_score(
        floor=80, line_pct=0.0, unit_tests=5, integration_required=False,
        integration_tests=0, benchmark_required=False, benchmark_count=0,
        timeout_violations=0, total_tests=5, weighted_gap_count=0, criticality="high",
    )
    # coverage component alone: 100 * 1.0 * 0.40 * 1.0 = 40 (+ zero others)
    assert score >= 39.9


def _write_json(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _synthetic_gap_repo(tmp_path: Path) -> dict[str, Path]:
    repo = tmp_path / "repo"
    unit_core = repo / "test-and-benchmark-suite" / "tests" / "unit" / "core"
    integration_core = repo / "test-and-benchmark-suite" / "tests" / "integration" / "core"
    unit_mcp = repo / "test-and-benchmark-suite" / "tests" / "unit" / "mcp"
    benchmark_dir = repo / "test-and-benchmark-suite" / "benchmarks" / "tests"
    for directory in (unit_core, integration_core, unit_mcp, benchmark_dir):
        directory.mkdir(parents=True, exist_ok=True)

    (unit_core / "test_core_sample.py").write_text(
        '''from __future__ import annotations
import time
import pytest


def _shared_helper(value):
    return {"v": value, "n": len(str(value))}


def test_core_fast():
    assert _shared_helper(1)["v"] == 1


def test_core_second():
    assert True


def test_core_third():
    assert True


def test_core_sleeps():
    time.sleep(0.001)


@pytest.mark.xfail(reason="ARCH-CORE-999: pending")
def test_core_xfail_probe():
    assert False


@pytest.mark.quarantine(reason="flaky", expires="2020-01-01")
def test_core_quarantined():
    assert True
''',
        encoding="utf-8",
    )
    (integration_core / "test_core_integration.py").write_text(
        '''from __future__ import annotations
import time


def test_core_sleeps():
    time.sleep(0.1)


def test_core_times_out():
    assert True
''',
        encoding="utf-8",
    )
    (unit_mcp / "test_mcp_unit_only.py").write_text(
        '''from __future__ import annotations


def _shared_helper(value):
    return {"v": value, "n": len(str(value))}


def test_mcp_unit_only():
    assert _shared_helper(2)["v"] == 2
''',
        encoding="utf-8",
    )
    (unit_core / "test_core_no_tests.py").write_text(
        "from __future__ import annotations\n\n\ndef _only_helper(x):\n    return x + 1\n",
        encoding="utf-8",
    )
    (benchmark_dir / "test_benchmark_probe_contract.py").write_text(
        'def test_probe_contract():\n    assert "probe_valid"\n',
        encoding="utf-8",
    )

    def entry(test_type: str, module: str, finding_ids: list[str] | None = None) -> dict:
        return {
            "type": test_type,
            "module": module,
            "kinds": [],
            "soft_budget_ms": 250,
            "hard_timeout_ms": 5000,
            "provenance": {
                "finding_ids": finding_ids or [],
                "tasks": [],
                "specs": [],
                "legacy_paths": [],
            },
        }

    manifest = {
        "schema": "batho.test_suite.manifest.v1",
        "generated_at": "2026-12-21T00:00:00Z",
        "modules": {
            "core": {
                "source_globs": ["batho/core/**"],
                "criticality": "high",
                "coverage_floor": 80,
                "benchmark_required": False,
            },
            "mcp": {
                "source_globs": ["batho/mcp/**"],
                "criticality": "high",
                "coverage_floor": 70,
                "benchmark_required": False,
            },
            "scripts": {
                "source_globs": ["scripts/**"],
                "criticality": "low",
                "coverage_floor": 0,
                "benchmark_required": False,
            },
            "architecture": {
                "source_globs": [],
                "criticality": "medium",
                "coverage_floor": 0,
                "benchmark_required": False,
            },
        },
        "files": {
            "test-and-benchmark-suite/tests/unit/core/test_core_sample.py": entry("unit", "core", ["ARCH-CORE-001"]),
            "test-and-benchmark-suite/tests/unit/core/test_core_no_tests.py": entry("unit", "core", ["ARCH-CORE-002"]),
            "test-and-benchmark-suite/tests/integration/core/test_core_integration.py": entry("integration", "core"),
            "test-and-benchmark-suite/tests/unit/mcp/test_mcp_unit_only.py": entry("unit", "mcp"),
            "test-and-benchmark-suite/benchmarks/tests/test_benchmark_probe_contract.py": entry("benchmark", "architecture"),
        },
        "dedupe": [],
        "removed_tests": [],
        "split_tasks": [],
        "retired_findings": {},
        "known_failures": {},
    }
    _write_json(repo / "test-and-benchmark-suite" / "tests" / "suite_manifest.json", manifest)

    results = {
        "schema": "batho.suite.pytest_results.v1",
        "tests": [
            {
                "nodeid": "test-and-benchmark-suite/tests/unit/core/test_core_sample.py::test_core_fast",
                "file": "test-and-benchmark-suite/tests/unit/core/test_core_sample.py",
                "outcome": "passed",
                "duration_ms": 10.0,
                "markers": ["unit"],
                "error": "",
            },
            {
                "nodeid": "test-and-benchmark-suite/tests/unit/core/test_core_sample.py::test_core_second",
                "file": "test-and-benchmark-suite/tests/unit/core/test_core_sample.py",
                "outcome": "passed",
                "duration_ms": 10.0,
                "markers": [],
                "error": "",
            },
            {
                "nodeid": "test-and-benchmark-suite/tests/unit/core/test_core_sample.py::test_core_third",
                "file": "test-and-benchmark-suite/tests/unit/core/test_core_sample.py",
                "outcome": "passed",
                "duration_ms": 10.0,
                "markers": ["unit", "integration"],
                "error": "",
            },
            {
                "nodeid": "test-and-benchmark-suite/tests/integration/core/test_core_integration.py::test_core_sleeps",
                "file": "test-and-benchmark-suite/tests/integration/core/test_core_integration.py",
                "outcome": "passed",
                "duration_ms": 200.0,
                "markers": ["integration"],
                "error": "",
            },
            {
                "nodeid": "test-and-benchmark-suite/tests/integration/core/test_core_integration.py::test_core_times_out",
                "file": "test-and-benchmark-suite/tests/integration/core/test_core_integration.py",
                "outcome": "failed",
                "duration_ms": 5001.0,
                "markers": ["integration"],
                "error": "Failed: Timeout >120.0s",
            },
        ],
        "summary": {
            "total": 5,
            "passed": 4,
            "failed": 1,
            "skipped": 0,
            "duration_ms": 5231.0,
        },
    }
    results_path = _write_json(tmp_path / "pytest-results.json", results)

    coverage = {
        "files": {
            "batho/core/a.py": {
                "summary": {
                    "num_statements": 120,
                    "covered_lines": 30,
                    "missing_lines": 90,
                    "percent_covered": 25.0,
                }
            },
            "batho/core/b.py": {
                "summary": {
                    "num_statements": 10,
                    "covered_lines": 10,
                    "missing_lines": 0,
                    "percent_covered": 100.0,
                }
            },
        },
        "totals": {"percent_covered": 30.8},
    }
    coverage_path = _write_json(tmp_path / "coverage.json", coverage)

    budgets_path = repo / "test-and-benchmark-suite" / "benchmarks" / "budgets.yaml"
    budgets_path.parent.mkdir(parents=True, exist_ok=True)
    budgets_path.write_text(
        """schema: batho.budgets.v1
profiles:
  quick: [probe_valid]
benchmarks:
  probe_valid:
    metric: x
    module: core
    unit: ms
    budget:
      op: "<="
      value: 1.0
    timeout_s: 10
    repeats: 1
    implemented: false
  probe_missing:
    metric: x
    module: core
    unit: ms
""",
        encoding="utf-8",
    )
    return {
        "repo": repo,
        "results": results_path,
        "coverage": coverage_path,
        "budgets": budgets_path,
    }


def test_analyzer_emits_extended_gap_rules(tmp_path: Path):
    fixture = _synthetic_gap_repo(tmp_path)
    payload = analyze(
        fixture["repo"],
        generated_at="2026-06-01T00:00:00Z",
        pytest_results_path=fixture["results"],
        coverage_path=fixture["coverage"],
        budgets_path=fixture["budgets"],
    )
    rules = {g["rule"] for g in payload["gaps"]}
    expected = {
        "GAP-COV-003",
        "GAP-TYPE-002",
        "GAP-TIME-002",
        "GAP-DUP-003",
        "GAP-FLAKE-001",
        "GAP-MARK-001",
        "GAP-PROV-001",
        "GAP-QUAR-001",
        "GAP-SCRIPT-001",
        "GAP-BENCH-002",
        "GAP-BENCH-004",
    }
    assert expected <= rules, sorted(expected - rules)
    assert any("expired" in g["message"] for g in payload["gaps"] if g["rule"] == "GAP-QUAR-001")
    assert any("unregistered finding ID ARCH-CORE-999" in g["message"] for g in payload["gaps"] if g["rule"] == "GAP-PROV-001")
    assert any(g["rule"] == "GAP-MARK-001" and "missing type marker" in g["message"] for g in payload["gaps"])
    assert any(g["rule"] == "GAP-MARK-001" and "conflicting type markers" in g["message"] for g in payload["gaps"])
    assert any(g["rule"] == "GAP-DUP-003" for g in payload["gaps"])
    assert any(g["rule"] == "GAP-FLAKE-001" and "100ms" in g["message"] for g in payload["gaps"])


def test_verify_repo_reports_clean_repository():
    from tools.suite.verify import verify_repo

    results = verify_repo(REPO)
    assert results == {"manifest": [], "naming": [], "budgets": []}
