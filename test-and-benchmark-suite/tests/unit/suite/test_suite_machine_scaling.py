"""Contract tests for machine-relative benchmark budget scaling."""

from __future__ import annotations

from benchmarks.lib.machine import (
    machine_factor,
    scaled_budget_value,
    scaling_mode,
)


def _spec(unit: str, op: str, value: float, **extra) -> dict:
    spec = {"unit": unit, "budget": {"op": op, "value": value}}
    spec.update(extra)
    return spec


class TestMachineFactor:
    def test_reference_machine_is_one(self) -> None:
        assert machine_factor(280.0, 280.0) == 1.0

    def test_slow_machine_scales_up(self) -> None:
        assert machine_factor(420.0, 280.0) == 1.5

    def test_fast_machine_scales_down(self) -> None:
        assert machine_factor(140.0, 280.0) == 0.5

    def test_clamp_bounds_extreme_machines(self) -> None:
        assert machine_factor(2800.0, 280.0) == 3.0
        assert machine_factor(10.0, 280.0) == 0.5

    def test_degenerate_inputs_fall_back_to_one(self) -> None:
        assert machine_factor(0.0, 280.0) == 1.0
        assert machine_factor(280.0, 0.0) == 1.0

    def test_custom_clamps(self) -> None:
        assert machine_factor(560.0, 280.0, clamp_min=0.8, clamp_max=1.5) == 1.5
        assert machine_factor(100.0, 280.0, clamp_min=0.8, clamp_max=1.5) == 0.8


class TestScalingMode:
    def test_time_units_scale_up(self) -> None:
        assert scaling_mode(_spec("ms", "<=", 100.0)) == "up"
        assert scaling_mode(_spec("s", "<=", 100.0)) == "up"

    def test_throughput_units_scale_down(self) -> None:
        assert scaling_mode(_spec("mbps", ">=", 100.0)) == "down"
        assert scaling_mode(_spec("eps", ">=", 100.0)) == "down"

    def test_invariant_units_never_scale(self) -> None:
        assert scaling_mode(_spec("percent", ">=", 95.0)) == "none"
        assert scaling_mode(_spec("bytes", "<=", 1000.0)) == "none"
        assert scaling_mode(_spec("mb", "<=", 250.0)) == "none"

    def test_time_unit_with_floor_op_does_not_scale(self) -> None:
        # a >= budget on a time unit is not a latency ceiling; leave it alone
        assert scaling_mode(_spec("ms", ">=", 100.0)) == "none"

    def test_explicit_override_beats_inference(self) -> None:
        assert scaling_mode(_spec("ms", "<=", 100.0, machine_scaled=False)) == "none"
        assert scaling_mode(_spec("percent", ">=", 95.0, machine_scaled=True)) == "down"
        assert scaling_mode(_spec("mb", "<=", 250.0, machine_scaled=True)) == "up"


class TestScaledBudgetValue:
    def test_time_budget_scales_up_with_slow_machine(self) -> None:
        spec = _spec("s", "<=", 150.0)
        assert scaled_budget_value(spec, 1.5) == 225.0

    def test_time_budget_unchanged_on_reference_machine(self) -> None:
        spec = _spec("ms", "<=", 1000.0)
        assert scaled_budget_value(spec, 1.0) == 1000.0

    def test_throughput_floor_drops_on_slow_machine(self) -> None:
        spec = _spec("mbps", ">=", 100.0)
        assert scaled_budget_value(spec, 2.0) == 50.0

    def test_invariant_budget_never_moves(self) -> None:
        spec = _spec("percent", ">=", 95.0)
        assert scaled_budget_value(spec, 2.5) == 95.0
        assert scaled_budget_value(spec, 0.5) == 95.0

    def test_override_disables_scaling(self) -> None:
        spec = _spec("ms", "<=", 1000.0, machine_scaled=False)
        assert scaled_budget_value(spec, 2.0) == 1000.0


class TestHarnessIntegration:
    def test_run_benchmark_records_scaling_transparency(self) -> None:
        from benchmarks.cli import run_benchmark
        from tests.support.paths import REPO_ROOT

        spec = {
            "implemented": False,
            "budget": {"op": "<=", "value": 150.0},
            "unit": "s",
        }
        row = run_benchmark("nonexistent_probe", spec, root=REPO_ROOT, machine_speed_factor=1.5)
        assert row["status"] == "skip"
        assert "budget_effective" in row
        assert "scaling_mode" in row

    def test_machine_scaling_disabled_without_reference(self) -> None:
        from benchmarks.cli import _machine_scaling

        assert _machine_scaling({})["scaling_active"] is False
        assert _machine_scaling({"machine_scaling": {"enabled": True}})["scaling_active"] is False
        assert _machine_scaling(
            {"machine_scaling": {"enabled": False, "reference_cpu_ms": 280.0}}
        )["scaling_active"] is False

    def test_machine_scaling_active_probe_shape(self) -> None:
        from benchmarks.cli import _machine_scaling

        machine = _machine_scaling(
            {"machine_scaling": {"enabled": True, "reference_cpu_ms": 280.0}}
        )
        assert machine["scaling_active"] is True
        assert machine["factor"] > 0
        assert machine["probe_cpu_ms"] > 0
        assert machine["probe_io_ms"] > 0
        assert machine["reference_cpu_ms"] == 280.0
        assert "factor_raw" in machine
        assert "clamped" in machine

    def test_engine_regression_cannot_inflate_factor(self) -> None:
        # the probe source must not import anything from batho — its fixed
        # work is the guarantee that regressions cannot normalize themselves
        from pathlib import Path

        source = (Path(__file__).resolve().parents[3] / "benchmarks" / "lib" / "machine.py").read_text(
            encoding="utf-8"
        )
        assert "import batho" not in source
        assert "from batho" not in source
