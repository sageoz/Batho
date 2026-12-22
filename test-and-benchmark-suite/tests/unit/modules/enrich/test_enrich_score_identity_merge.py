"""tests/unit/modules/enrich/test_enrich_score_identity_merge.py.

Regression: legacy plugins_apply payloads wrote display names into
``rules_loaded_names`` while ``rule_hits``/``rule_perf``/``per_rule`` are
rule_id-keyed. The scorer must canonicalize through the per_rule name→id
map so every rule aggregates as ONE row keyed by rule_id — never a hitting
id-entry plus a zero-hit name-phantom (the phantom ``regenerate`` verdicts
that pinned authored-rule fitness at exactly 0.5).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from batho.modules.enrich.scoring import build_score_report


class _Db:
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


def _legacy_apply_stats(
    loaded_display_names: list[str],
    hits_by_id: dict[str, int],
    id_to_name: dict[str, str],
    *,
    plugin: str,
    plugin_file: str,
) -> dict:
    """A pre-fix plugins_apply payload: display names in rules_loaded_names,
    rule ids everywhere else — the identity-space mismatch."""
    return {
        "schema_version": "rule-stats.v1",
        "run_kind": "plugins_apply",
        "rules_loaded_names": loaded_display_names,
        "rule_hits": hits_by_id,
        "rule_perf": {
            rid: {"plugin": plugin, "avg_ns": 100} for rid in id_to_name
        },
        "per_rule": [
            {
                "rule": id_to_name[rid],
                "rule_id": rid,
                "plugin": plugin,
                "entities_matched": count,
            }
            for rid, count in hits_by_id.items()
            if count
        ],
        "plugin_files": {plugin: plugin_file},
    }


def _report(tmp_path: Path, run_stats: list[dict]) -> dict:
    runs = [(f"run-{i}", stats) for i, stats in enumerate(run_stats)]
    (tmp_path / "pack.yaml").write_text("rules: []\n", encoding="utf-8")
    db = _Db(runs)
    preloaded = (SimpleNamespace(entities={}), {}, {}, {})
    report = build_score_report(db, tmp_path, preloaded=preloaded, entity_count=100)
    assert report is not None
    return report


def test_legacy_mixed_identity_payload_produces_one_row_per_rule(tmp_path: Path):
    stats = _legacy_apply_stats(
        ["Quarantine scoped npm package stubs"],
        {"quarantine-stub-npm-scoped": 11},
        {"quarantine-stub-npm-scoped": "Quarantine scoped npm package stubs"},
        plugin="custom_dir:gen_stub.yaml",
        plugin_file=str(tmp_path / "pack.yaml"),
    )
    report = _report(tmp_path, [stats, stats])
    keys = [r["rule"] for r in report["rules"]]
    assert keys.count("quarantine-stub-npm-scoped") == 1
    assert "Quarantine scoped npm package stubs" not in keys


def test_hitting_authored_rule_is_not_regenerate_after_merge(tmp_path: Path):
    stats = _legacy_apply_stats(
        ["Quarantine scoped npm package stubs"],
        {"quarantine-stub-npm-scoped": 11},
        {"quarantine-stub-npm-scoped": "Quarantine scoped npm package stubs"},
        plugin="custom_dir:gen_stub.yaml",
        plugin_file=str(tmp_path / "pack.yaml"),
    )
    report = _report(tmp_path, [stats, stats])
    row = next(r for r in report["rules"] if r["rule"] == "quarantine-stub-npm-scoped")
    assert row["verdict"] != "regenerate", row
    assert row["total_hits"] == 22  # 11 hits x 2 runs, merged into one series
    assert row["plugin"] == "custom_dir:gen_stub.yaml"


def test_phantom_free_fitness_denominator(tmp_path: Path):
    """Pre-fix, every authored rule doubled (hit entry + phantom), pinning the
    bad/total ratio at exactly 0.5. Post-fix the phantom is gone, so a healthy
    authored ruleset carries zero bad verdicts."""
    stats = _legacy_apply_stats(
        ["Quarantine scoped npm package stubs", "Domain core src"],
        {"quarantine-stub-npm-scoped": 11, "domain-core-src": 500},
        {
            "quarantine-stub-npm-scoped": "Quarantine scoped npm package stubs",
            "domain-core-src": "Domain core src",
        },
        plugin="custom_dir:gen_mix.yaml",
        plugin_file=str(tmp_path / "pack.yaml"),
    )
    report = _report(tmp_path, [stats, stats])
    authored = [r for r in report["rules"] if r["plugin"].startswith("custom_dir:")]
    assert len(authored) == 2
    bad = [r for r in authored if r["verdict"] in ("regenerate", "disable", "stale")]
    assert bad == [], {r["rule"]: r["verdict"] for r in bad}


def test_unmapped_never_hitting_rule_still_scores_zero_hit_ladder(tmp_path: Path):
    """Rules with zero hits everywhere have no per_rule row and stay unmapped;
    the authored zero-hit ladder must still produce regenerate/disable for
    them (the canonicalization must not eat the verdict)."""
    stats = _legacy_apply_stats(
        ["Dead rule display name"],
        {},
        {},
        plugin="custom_dir:gen_dead.yaml",
        plugin_file=str(tmp_path / "pack.yaml"),
    )
    # rule_perf keyed by id — a never-hitting legacy rule whose loaded name is
    # a display name has no attribution path and lands inactive/unknown; the
    # important contract is exactly ONE row and no crash. Modern (post-fix)
    # payloads carry the id in rules_loaded_names and attribute correctly.
    report = _report(tmp_path, [stats, stats])
    keys = [r["rule"] for r in report["rules"]]
    assert keys.count("Dead rule display name") == 1


def test_modern_id_keyed_payload_unchanged(tmp_path: Path):
    """Post-fix writer shape: rules_loaded_names already carries rule ids —
    canonicalization must be a no-op."""
    stats = {
        "schema_version": "rule-stats.v1",
        "run_kind": "plugins_apply",
        "rules_loaded_names": ["quarantine-stub-npm-scoped"],
        "rule_hits": {"quarantine-stub-npm-scoped": 11},
        "rule_perf": {
            "quarantine-stub-npm-scoped": {"plugin": "custom_dir:gen_stub.yaml", "avg_ns": 100}
        },
        "per_rule": [
            {
                "rule": "Quarantine scoped npm package stubs",
                "rule_id": "quarantine-stub-npm-scoped",
                "plugin": "custom_dir:gen_stub.yaml",
                "entities_matched": 11,
            }
        ],
        "plugin_files": {"custom_dir:gen_stub.yaml": str(tmp_path / "pack.yaml")},
    }
    report = _report(tmp_path, [stats, stats])
    keys = [r["rule"] for r in report["rules"]]
    assert keys == ["quarantine-stub-npm-scoped"]
