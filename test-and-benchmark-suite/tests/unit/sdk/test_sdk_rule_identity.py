"""ARCH-SDK-003 regression tests: stable rule_id is the only identity key.

Registration, disabled_rules, overrides, provenance (bsg.rules), hit counters,
telemetry and conflict diagnostics use rule_id; display name is presentation
only.
"""

from __future__ import annotations

from pathlib import Path

from batho_plugin.rule_engine import _detect_rule_conflicts as detect_rule_conflicts
from batho_plugin.rule_engine import (
    apply_bsg_rules_to_entities,
    apply_rule_plugins,
    build_rule_telemetry,
    load_effective_rules,
)

from batho.core.schemas import Entity, EntityType
from batho.modules.graph.builder.codegraph import InMemoryGraph


def _plugin_yaml(*, with_override: bool = False) -> str:
    return """schema_version: bsg-plugin.v2
plugin_id: identity_probe
name: Identity Probe
version: 1.0.0
enabled: true
rules:
  - rule_id: rule-alpha
    name: Shared Display Name
    description: first rule with shared display name
    severity: info
    priority: 10
    enabled: true
    matchers:
      entity_types: [function]
    actions:
      metadata:
        bsg.alpha: true
  - rule_id: rule-beta
    name: Shared Display Name
    description: second rule with the same display name
    severity: info
    priority: 5
    enabled: true
    matchers:
      entity_types: [function]
    actions:
      metadata:
        bsg.beta: true
"""


def _write(
    tmp_path: Path, name: str = "identity.yaml", text: str | None = None
) -> Path:
    path = tmp_path / name
    path.write_text(text or _plugin_yaml(), encoding="utf-8")
    return path


def _cfg(path: Path, **extra) -> dict:
    cfg = {
        "enabled": True,
        "auto_load_all_plugins": False,
        "builtin_plugins": [],
        "custom_rules_path": str(path),
        "custom_rules_dir": "",
    }
    cfg.update(extra)
    return cfg


def test_distinct_rule_ids_with_same_display_name_co_load(tmp_path: Path) -> None:
    path = _write(tmp_path)
    rules, stats = load_effective_rules(_cfg(path), tmp_path, quiet=True)
    assert stats["errors"] == []
    assert [r.rule_id for r in rules] == ["rule-alpha", "rule-beta"]
    assert stats.get("shadowed_rules") == []


def test_disabled_rules_keys_on_rule_id_not_display_name(tmp_path: Path) -> None:
    path = _write(tmp_path)
    by_id, _ = load_effective_rules(
        _cfg(path, disabled_rules=["rule-alpha"]), tmp_path, quiet=True
    )
    assert [r.rule_id for r in by_id] == ["rule-beta"]

    by_name, _ = load_effective_rules(
        _cfg(path, disabled_rules=["Shared Display Name"]), tmp_path, quiet=True
    )
    assert {r.rule_id for r in by_name} == {"rule-alpha", "rule-beta"}


def test_overrides_key_on_rule_id_not_display_name(tmp_path: Path) -> None:
    path = _write(tmp_path)
    flat_rules, flat_stats = load_effective_rules(
        _cfg(path, plugins_overrides={"rule-alpha": {"priority": 99}}),
        tmp_path,
        quiet=True,
    )
    assert flat_stats["errors"] == []
    alpha = next(r for r in flat_rules if r.rule_id == "rule-alpha")
    assert alpha.priority == 99

    missing_rules, missing_stats = load_effective_rules(
        _cfg(path, plugins_overrides={"Shared Display Name": {"priority": 99}}),
        tmp_path,
        quiet=True,
    )
    assert any("not found" in e.lower() for e in missing_stats["errors"]), missing_stats
    alpha_missing = next(r for r in missing_rules if r.rule_id == "rule-alpha")
    assert alpha_missing.priority == 10


def test_provenance_and_hits_use_rule_ids_per_file(tmp_path: Path) -> None:
    path = _write(tmp_path)
    rules, _ = load_effective_rules(_cfg(path), tmp_path, quiet=True)
    entity = Entity(
        type=EntityType.FUNCTION,
        name="fn",
        file=str(tmp_path / "app.py"),
        start_line=1,
        end_line=1,
    )
    updated, audit = apply_bsg_rules_to_entities(
        [entity], [], rules, str(tmp_path), str(tmp_path / "app.py")
    )
    metadata = updated[0].metadata or {}
    assert metadata.get("bsg.rules") == ["rule-alpha", "rule-beta"]
    details = audit["plugins"]["custom_file"]["rule_details"]
    assert [d["rule_id"] for d in details] == ["rule-alpha", "rule-beta"]
    assert all(d["rule"] == "Shared Display Name" for d in details)


def test_full_graph_hits_telemetry_and_conflicts_use_rule_ids(tmp_path: Path) -> None:
    path = _write(tmp_path)
    cfg = _cfg(path)
    entity = Entity(
        type=EntityType.FUNCTION,
        name="fn",
        file=str(tmp_path / "app.py"),
        start_line=1,
        end_line=1,
    )
    rules, _ = load_effective_rules(cfg, tmp_path, quiet=True)
    graph = InMemoryGraph(entities={entity.id: entity})
    stats = apply_rule_plugins(graph, tmp_path, cfg, trace=True)
    assert stats["rule_hits"] == {"rule-alpha": 1, "rule-beta": 1}
    trace_rules = {
        (row.get("rule_id"), row.get("rule"), row.get("rule_name"))
        for row in stats["trace_log"]
        if row.get("matched")
    }
    assert {row[0] for row in trace_rules} == {"rule-alpha", "rule-beta"}

    metadata = graph.get_entity(entity.id).metadata or {}
    assert metadata.get("bsg.rules") == ["rule-alpha", "rule-beta"]
    telemetry = build_rule_telemetry(graph.entities.values(), rules)
    assert {row["rule_id"] for row in telemetry} == {"rule-alpha", "rule-beta"}
    assert {row["rule"] for row in telemetry} == {"Shared Display Name"}
    assert {row["plugin"] for row in telemetry} == {"custom_file"}

    conflict_path = _write(
        tmp_path,
        "conflict.yaml",
        """schema_version: bsg-plugin.v2
plugin_id: conflict_probe
name: Conflict Probe
version: 1.0.0
enabled: true
rules:
  - rule_id: rule-a
    name: Alpha Display
    description: first
    severity: info
    priority: 1
    enabled: true
    matchers:
      entity_types: [function]
      name_patterns: ["*"]
    actions:
      metadata:
        bsg.domain: first
  - rule_id: rule-b
    name: Beta Display
    description: second
    severity: info
    priority: 2
    enabled: true
    matchers:
      entity_types: [function]
      name_patterns: ["*"]
    actions:
      metadata:
        bsg.domain: second
""",
    )
    conflict_rules, _ = load_effective_rules(_cfg(conflict_path), tmp_path, quiet=True)
    conflicts = detect_rule_conflicts(conflict_rules)
    assert conflicts
    assert {conflicts[0]["rule_a"], conflicts[0]["rule_b"]} == {"rule-a", "rule-b"}
    assert {conflicts[0]["rule_a_name"], conflicts[0]["rule_b_name"]} == {
        "Alpha Display",
        "Beta Display",
    }
