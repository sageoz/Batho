"""ARCH-SDK-020 regression: PluginTelemetry uses collision-free tuple keys
and preserves per-stage granularity in the deterministic snapshot.
"""

from __future__ import annotations

from batho_plugin.telemetry import PluginTelemetry


def test_plugin_id_at_sign_does_not_collide() -> None:
    telemetry = PluginTelemetry()
    telemetry.record("a@b", "stage", 10, False)
    snap = telemetry.snapshot()
    assert set(snap["plugins"]) == {"a@b"}
    assert snap["plugins"]["a@b"]["calls"] == 1
    assert set(snap["stages"]["a@b"]) == {"stage"}
    assert snap["stages"]["a@b"]["stage"]["calls"] == 1


def test_snapshot_preserves_stage_breakdown() -> None:
    telemetry = PluginTelemetry()
    telemetry.record("p", "stage1", 10, changed=True)
    telemetry.record("p", "stage2", 20, error=True)
    snap = telemetry.snapshot()
    assert snap["schema_version"] == "plugin-telemetry.v1"
    assert snap["plugins"]["p"] == {
        "calls": 2,
        "total_ns": 30,
        "changed": 1,
        "errors": 1,
        "avg_ns": 15,
    }
    assert list(snap["stages"]["p"]) == ["stage1", "stage2"]
    assert snap["stages"]["p"]["stage1"] == {
        "calls": 1,
        "total_ns": 10,
        "changed": 1,
        "errors": 0,
        "avg_ns": 10,
    }
    assert snap["stages"]["p"]["stage2"] == {
        "calls": 1,
        "total_ns": 20,
        "changed": 0,
        "errors": 1,
        "avg_ns": 20,
    }


def test_record_decision_preserves_op_stage() -> None:
    telemetry = PluginTelemetry()
    telemetry.record_decision("hook", "should_prune", 42)
    snap = telemetry.snapshot()
    assert snap["plugins"]["hook"]["calls"] == 1
    assert snap["stages"]["hook"]["should_prune"]["total_ns"] == 42
    assert bool(telemetry) is True
    assert bool(PluginTelemetry()) is False
