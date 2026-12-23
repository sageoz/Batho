"""tests/unit/modules/enrich/test_enrich_zero_hit_ladder.py.

Regression: the zero-hit ladder must key on per-rule observed runs, not
global telemetry depth — a newly-loaded authored rule in the latest of >=3
runs has insufficient evidence and must verdict ``regenerate`` (check
matchers), never ``disable`` (dead rule). Provenance: ARCH-ENRICH-002.
"""

from __future__ import annotations

from pathlib import Path

from batho.modules.enrich.scoring import build_score_report


class _StubDb:
    """Minimal run-history db double for build_score_report."""

    def __init__(self, runs: list[tuple[str, dict]]):
        self._runs = runs

    def list_runs(self):
        return [{"run_uuid": uuid, "status": "completed"} for uuid, _ in self._runs]

    def get_run_internal_id(self, run_uuid: str):
        for index, (uuid, _stats) in enumerate(self._runs, start=1):
            if uuid == run_uuid:
                return index
        return None

    def get_run_artifacts(self, internal: int):
        uuid, stats = self._runs[internal - 1]
        return {"rule_stats": stats}

    def get_file_artifacts(self, internal: int, include_storage: bool = False):
        return []


def _stats(loaded: list[str], hits: dict[str, int] | None = None, *, plugin_file: str) -> dict:
    hits = hits or {}
    return {
        "schema_version": "rule-stats.v1",
        "run_kind": "build",
        "rules_loaded_names": loaded,
        "rule_hits": hits,
        "rule_perf": {
            name: {"plugin": "custom_dir:rules", "avg_ns": 100} for name in loaded
        },
        "per_rule": [
            {"rule": name, "plugin": "custom_dir:rules"} for name, count in hits.items() if count
        ],
        "plugin_files": {"custom_dir:rules": plugin_file},
    }


def _plant_plugin(root: Path) -> None:
    plugin = root / "rules" / "pack.yaml"
    plugin.parent.mkdir(parents=True, exist_ok=True)
    plugin.write_text("rules: []\n", encoding="utf-8")


def _verdict_for(report: dict, rule: str) -> str:
    rows = report["fitness"]["rules"] if "fitness" in report else report["rules"]
    for row in rows:
        if row["rule"] == rule:
            return row["verdict"]
    raise AssertionError(f"rule {rule} missing from report rows: {[r['rule'] for r in rows]}")


def test_new_rule_in_latest_of_three_runs_is_regenerate_not_disable(tmp_path: Path):
    """Telemetry depth is 3 but the rule was only observed once — the ladder
    must not condemn it as dead."""
    runs = [
        ("run-1", _stats(["other-rule"], {"other-rule": 4}, plugin_file=str(tmp_path / "rules" / "pack.yaml"))),
        ("run-2", _stats(["other-rule"], {"other-rule": 2}, plugin_file=str(tmp_path / "rules" / "pack.yaml"))),
        ("run-3", _stats(["other-rule", "brand-new-rule"], {"other-rule": 3}, plugin_file=str(tmp_path / "rules" / "pack.yaml"))),
    ]
    _plant_plugin(tmp_path)
    db = _StubDb(runs)
    report = build_score_report(db, tmp_path, entity_count=100)
    assert report is not None
    assert _verdict_for(report, "brand-new-rule") == "regenerate"


def test_authored_rule_zero_hits_three_observed_runs_is_disable(tmp_path: Path):
    """Same ladder, full evidence: three observed runs with zero hits — the
    rule genuinely never fired."""
    runs = [
        ("run-1", _stats(["dead-rule"], plugin_file=str(tmp_path / "rules" / "pack.yaml"))),
        ("run-2", _stats(["dead-rule"], plugin_file=str(tmp_path / "rules" / "pack.yaml"))),
        ("run-3", _stats(["dead-rule"], plugin_file=str(tmp_path / "rules" / "pack.yaml"))),
    ]
    _plant_plugin(tmp_path)
    db = _StubDb(runs)
    report = build_score_report(db, tmp_path, entity_count=100)
    assert report is not None
    assert _verdict_for(report, "dead-rule") == "disable"


def test_builtin_zero_hits_is_inactive_not_disabled(tmp_path: Path):
    """Non-authored pack rules never degrade to disable: absent-ecosystem
    detection is terminal-and-healthy."""
    stats = _stats(["detect-cobol"], plugin_file=str(tmp_path / "rules" / "pack.yaml"))
    stats["rule_perf"] = {"detect-cobol": {"plugin": "classification", "avg_ns": 50}}
    stats["plugin_files"] = {"classification": str(tmp_path / "rules" / "pack.yaml")}
    runs = [("run-1", stats), ("run-2", stats), ("run-3", stats)]
    _plant_plugin(tmp_path)
    db = _StubDb(runs)
    report = build_score_report(db, tmp_path, entity_count=100)
    assert report is not None
    assert _verdict_for(report, "detect-cobol") == "inactive"
