"""tests/architecture/test_benchmark_gate_harness.py — fast harness unit tests.

Exercises ``benchmarks/gate_harness.py`` parsing and exit-code propagation
with an injected fake subprocess runner; never invokes the real long-running
benchmarks.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HARNESS_PATH = _REPO_ROOT / "benchmarks" / "gate_harness.py"


def _load_harness():
    spec = importlib.util.spec_from_file_location(
        "remediation_gate_harness", _HARNESS_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


HARNESS = _load_harness()


@dataclass
class _Proc:
    returncode: int
    stdout: str = ""
    stderr: str = ""


def test_parse_cold_build_seconds_and_reject_malformed() -> None:
    output = (
        "copy: 1.2s  (repo -> copy)\n"
        "cold build: 12.5s — budget 60.0s -> PASS\n"
    )
    assert HARNESS.parse_cold_build_seconds(output) == 12.5
    with pytest.raises(ValueError):
        HARNESS.parse_cold_build_seconds("no summary here")


def test_parse_patch_rows_and_max_fixed_cost() -> None:
    payload = [
        {"files": 500, "changed": 1, "fixed_cost_ms": 1912.4},
        {"files": 1000, "changed": 10, "fixed_cost_ms": 2431.7},
    ]
    rows = HARNESS.parse_fixed_cost_rows(payload)
    assert HARNESS.max_patch_fixed_cost_ms(rows) == 2431.7
    with pytest.raises(ValueError):
        HARNESS.parse_fixed_cost_rows([])
    with pytest.raises(ValueError):
        HARNESS.parse_fixed_cost_rows([{"files": 500}])
    with pytest.raises(ValueError):
        HARNESS.parse_fixed_cost_rows([{"fixed_cost_ms": "slow"}])


def test_cold_gate_propagates_build_failure_exit_code(tmp_path: Path) -> None:
    def runner(cmd: list[str], **_: Any) -> _Proc:
        return _Proc(returncode=2, stdout="", stderr="cold build failed hard")

    config = HARNESS.HarnessConfig(
        root=tmp_path,
        gates=("cold",),
        cold_budget_s=60.0,
    )
    exit_code, results = HARNESS.run_harness(config, runner=runner)
    assert exit_code == 2
    assert len(results) == 1
    assert not results[0].passed
    assert results[0].exit_code == 2
    assert "exited 2" in results[0].detail


def test_cold_gate_fails_when_over_budget(tmp_path: Path) -> None:
    def runner(cmd: list[str], **_: Any) -> _Proc:
        return _Proc(
            returncode=0,
            stdout="cold build: 129.0s — budget 60.0s -> FAIL\n",
        )

    config = HARNESS.HarnessConfig(root=tmp_path, gates=("cold",), cold_budget_s=60.0)
    exit_code, results = HARNESS.run_harness(config, runner=runner)
    assert exit_code == 1
    assert not results[0].passed
    assert "exceeds budget" in results[0].detail


def test_patch_gate_reads_out_json_and_enforces_budget(tmp_path: Path) -> None:
    def runner(cmd: list[str], **_: Any) -> _Proc:
        out_path = Path(cmd[cmd.index("--out") + 1])
        out_path.write_text(
            json.dumps(
                [
                    {"files": 500, "fixed_cost_ms": 1000.0},
                    {"files": 1000, "fixed_cost_ms": 2500.0},
                ]
            ),
            encoding="utf-8",
        )
        return _Proc(returncode=0, stdout="wrote patch.json\n")

    config = HARNESS.HarnessConfig(
        root=tmp_path,
        gates=("patch",),
        patch_fixed_budget_ms=2000.0,
        patch_files=500,
        patch_files2=1000,
    )
    exit_code, results = HARNESS.run_harness(config, runner=runner)
    assert exit_code == 1
    assert not results[0].passed
    assert "2500.0" in results[0].detail

    config_ok = HARNESS.HarnessConfig(
        root=tmp_path,
        gates=("patch",),
        patch_fixed_budget_ms=3000.0,
        patch_files=500,
        patch_files2=1000,
    )
    exit_code_ok, results_ok = HARNESS.run_harness(config_ok, runner=runner)
    assert exit_code_ok == 0
    assert results_ok[0].passed


def test_patch_gate_propagates_nonzero_exit_code(tmp_path: Path) -> None:
    def runner(cmd: list[str], **_: Any) -> _Proc:
        return _Proc(returncode=3, stderr="patch build failed")

    config = HARNESS.HarnessConfig(root=tmp_path, gates=("patch",))
    exit_code, results = HARNESS.run_harness(config, runner=runner)
    assert exit_code == 3
    assert not results[0].passed


def test_stdlib_gate_propagates_nonzero_exit_code(tmp_path: Path) -> None:
    artifact = tmp_path / "artifact"
    artifact.mkdir()

    def runner(cmd: list[str], **_: Any) -> _Proc:
        return _Proc(
            returncode=1,
            stderr="ImportError: cannot import name 'BathoBundleReader'",
        )

    config = HARNESS.HarnessConfig(
        root=tmp_path,
        gates=("stdlib",),
        artifact_dir=artifact,
    )
    exit_code, results = HARNESS.run_harness(config, runner=runner)
    assert exit_code == 1
    assert not results[0].passed
    assert "ImportError" in results[0].detail


def test_stdlib_gate_accepts_resolution_marker(tmp_path: Path) -> None:
    artifact = tmp_path / "artifact"
    artifact.mkdir()

    def runner(cmd: list[str], **_: Any) -> _Proc:
        return _Proc(returncode=0, stdout="I1 (resolution rate): 2/2 = 100.0%\n")

    config = HARNESS.HarnessConfig(
        root=tmp_path,
        gates=("stdlib",),
        artifact_dir=artifact,
    )
    exit_code, results = HARNESS.run_harness(config, runner=runner)
    assert exit_code == 0
    assert results[0].passed


def test_harness_fails_without_artifact_or_i1_marker(tmp_path: Path) -> None:
    artifact = tmp_path / "artifact"
    artifact.mkdir()

    def runner(cmd: list[str], **_: Any) -> _Proc:
        return _Proc(returncode=0, stdout="something else\n")

    config = HARNESS.HarnessConfig(
        root=tmp_path,
        gates=("stdlib",),
        artifact_dir=artifact,
    )
    exit_code, results = HARNESS.run_harness(config, runner=runner)
    assert exit_code == 1
    assert not results[0].passed
    assert "without I1 resolution output" in results[0].detail


def test_stdlib_gate_builds_throwaway_artifact_when_unset(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def runner(cmd: list[str], **_: Any) -> _Proc:
        calls.append(cmd)
        if "build" in cmd:
            repo = Path(cmd[cmd.index("--root") + 1])
            artifact = repo / ".batho" / "artifact"
            artifact.mkdir(parents=True)
            return _Proc(returncode=0, stdout="built\n")
        return _Proc(returncode=0, stdout="I1 (resolution rate): 1/1 = 100.0%\n")

    config = HARNESS.HarnessConfig(root=_REPO_ROOT, gates=("stdlib",))
    exit_code, results = HARNESS.run_harness(config, runner=runner, benchmarks_dir=_REPO_ROOT / "benchmarks")
    assert exit_code == 0
    assert results[0].passed
    assert len(calls) == 2
    assert "build" in calls[0]
    assert calls[1][1].endswith("bench_stdlib_resolution.py")


def test_success_path_returns_zero_across_all_gates(tmp_path: Path) -> None:
    def runner(cmd: list[str], **_: Any) -> _Proc:
        if cmd[1].endswith("bench_cold_build.py"):
            return _Proc(
                returncode=0,
                stdout="cold build: 9.5s — budget 60.0s -> PASS\n",
            )
        if cmd[1].endswith("bench_patch.py"):
            out_path = Path(cmd[cmd.index("--out") + 1])
            out_path.write_text(
                json.dumps([{"files": 500, "fixed_cost_ms": 1000.0}]),
                encoding="utf-8",
            )
            return _Proc(returncode=0, stdout="wrote\n")
        return _Proc(returncode=0, stdout="I1 (resolution rate): 3/3 = 100.0%\n")

    config = HARNESS.HarnessConfig(
        root=_REPO_ROOT,
        gates=("cold", "patch", "stdlib"),
        artifact_dir=tmp_path,
    )
    exit_code, results = HARNESS.run_harness(
        config, runner=runner, benchmarks_dir=_REPO_ROOT / "benchmarks"
    )
    assert exit_code == 0
    assert [result.passed for result in results] == [True, True, True]


def test_parse_args_splits_gates_and_rejects_unknown() -> None:
    config = HARNESS.parse_args(
        [
            "--root",
            str(_REPO_ROOT),
            "--gates",
            "cold,stdlib",
            "--cold-budget",
            "45",
            "--patch-fixed-budget-ms",
            "2500",
        ]
    )
    assert config.gates == ("cold", "stdlib")
    assert config.cold_budget_s == 45.0
    assert config.patch_fixed_budget_ms == 2500.0
    with pytest.raises(SystemExit):
        HARNESS.parse_args(["--gates", "nope"])
