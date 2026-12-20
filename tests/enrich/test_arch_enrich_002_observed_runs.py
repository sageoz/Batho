"""tests/enrich/test_arch_enrich_002_observed_runs.py — ARCH-ENRICH-002 regression tests.

The authored zero-hit verdict ladder must use per-rule observed runs, not the
global telemetry depth. A new authored rule loaded only in the latest of >=3
telemetry runs must be ``regenerate`` (insufficient evidence), never ``disable``.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from batho.modules.enrich.scoring import build_score_report


class _Reader:
    def __init__(self, runs: list[dict]):
        self._runs = runs

    def get_all_runs(self) -> list[dict]:
        return list(self._runs)


class _DB:
    def __init__(self, runs: list[dict], artifacts: dict[int, dict]):
        self._reader = _Reader(runs)
        self._artifacts = artifacts

    def list_runs(self) -> list[dict]:
        return self._reader.get_all_runs()

    def get_run_internal_id(self, run_uuid: str) -> int:
        return int(run_uuid.split("-")[-1])

    def get_run_artifacts(self, internal: int) -> dict:
        return self._artifacts.get(internal, {})


def _stats(loaded: list[str], plugin: str | None = None) -> dict:
    plugin = plugin or "custom_dir:new_rule.yaml"
    return {
        "schema_version": "rule-stats.v1",
        "run_kind": "build",
        "rules_loaded": len(loaded),
        "rules_loaded_names": loaded,
        "rule_hits": {},
        "per_rule": [{"rule": name, "plugin": plugin} for name in loaded],
    }


def _report(tmp_path: Path, run_stats: list[dict]) -> dict:
    runs = [
        {"run_uuid": f"run-{i}", "status": "completed"}
        for i in range(len(run_stats))
    ]
    artifacts = {
        i: {"rule_stats": stats} for i, stats in enumerate(run_stats)
    }
    plugin_files: dict[str, str] = {}
    for stats in run_stats:
        for row in stats.get("per_rule") or []:
            plugin = row["plugin"]
            if plugin.startswith("custom_dir:") and plugin not in plugin_files:
                path = tmp_path / plugin.split("custom_dir:", 1)[1]
                path.write_text("schema_version: bsg-plugin.v2\n", encoding="utf-8")
                plugin_files[plugin] = str(path)
        stats["plugin_files"] = dict(plugin_files)
    db = _DB(runs, artifacts)
    preloaded = (SimpleNamespace(entities={}), {}, {}, {})
    report = build_score_report(
        db, tmp_path, preloaded=preloaded, entity_count=10
    )
    assert report is not None
    return report


def test_new_authored_rule_in_latest_of_three_runs_is_regenerate(tmp_path: Path):
    stats = [
        _stats(["other_authored"], plugin="custom_dir:other.yaml"),
        _stats(["other_authored"], plugin="custom_dir:other.yaml"),
        _stats(["new_authored"], plugin="custom_dir:new_rule.yaml"),
    ]
    report = _report(tmp_path, stats)
    by_rule = {r["rule"]: r for r in report["rules"]}
    row = by_rule["new_authored"]
    assert row["verdict"] == "regenerate", row
    reason = " ".join(row["reasons"])
    assert "1 observed run" in reason
    assert "disable" not in row["verdict"]


def test_authored_rule_zero_hits_for_three_observed_runs_is_disable(tmp_path: Path):
    stats = [_stats(["old_authored"], plugin="custom_dir:old.yaml") for _ in range(3)]
    report = _report(tmp_path, stats)
    by_rule = {r["rule"]: r for r in report["rules"]}
    assert by_rule["old_authored"]["verdict"] == "disable"
    assert "3 observed run" in " ".join(by_rule["old_authored"]["reasons"])


def test_authored_rule_observed_in_two_of_three_runs_is_regenerate(tmp_path: Path):
    stats = [
        _stats(["mid_authored"], plugin="custom_dir:mid.yaml"),
        _stats(["other_rule"], plugin="custom_dir:other.yaml"),
        _stats(["mid_authored"], plugin="custom_dir:mid.yaml"),
    ]
    report = _report(tmp_path, stats)
    by_rule = {r["rule"]: r for r in report["rules"]}
    row = by_rule["mid_authored"]
    assert row["verdict"] == "regenerate", row
    assert "2 observed run" in " ".join(row["reasons"])
