"""ARCH-SDK-002 regression tests: canonical rule order + first-writer-wins.

Order is (priority desc, rule_id asc) on every apply path, independent of
display names and input order. A higher-priority rule's scalar metadata write
wins over a lower-priority rule in the same apply pass; add_usn_tags chains
from higher- to lower-priority rules on the same entity.
"""

from __future__ import annotations

from pathlib import Path

from batho_plugin.rule_engine import (
    RuleActions,
    RuleDefinition,
    RuleMatch,
    apply_bsg_rules_to_entities,
    apply_rule_plugins,
    load_effective_rules,
)

from batho.core.schemas import Entity, EntityType
from batho.modules.graph.builder.codegraph import InMemoryGraph


def _rule(
    rule_id: str,
    *,
    name: str | None = None,
    priority: int,
    metadata: dict | None = None,
    tags: tuple[str, ...] = (),
    usn_tags_any: tuple[str, ...] = (),
) -> RuleDefinition:
    return RuleDefinition(
        rule_id=rule_id,
        name=name or rule_id,
        description="probe",
        severity="info",
        priority=priority,
        enabled=True,
        plugin="probe",
        match=RuleMatch(
            entity_types=("function",),
            usn_tags_any=usn_tags_any,
        ),
        actions=RuleActions(metadata=metadata or {}, add_usn_tags=tags),
    )


def test_loader_orders_priority_desc_then_rule_id_asc(tmp_path: Path) -> None:
    plugin = tmp_path / "order.yaml"
    plugin.write_text(
        """schema_version: bsg-plugin.v2
plugin_id: order_probe
name: Order Probe
version: 1.0.0
enabled: true
rules:
  - rule_id: a-low
    name: Zeta Display
    description: low priority, early id
    severity: info
    priority: 1
    enabled: true
    matchers:
      entity_types: [function]
    actions:
      metadata:
        bsg.order: "1"
  - rule_id: z-high
    name: Alpha Display
    description: high priority, late id
    severity: info
    priority: 10
    enabled: true
    matchers:
      entity_types: [function]
    actions:
      metadata:
        bsg.order: "2"
  - rule_id: b-mid
    name: Beta Display
    description: same priority tiebreak probe
    severity: info
    priority: 10
    enabled: true
    matchers:
      entity_types: [function]
    actions:
      metadata:
        bsg.order: "3"
""",
        encoding="utf-8",
    )
    cfg = {
        "enabled": True,
        "auto_load_all_plugins": False,
        "builtin_plugins": [],
        "custom_rules_path": str(plugin),
        "custom_rules_dir": "",
    }
    rules, stats = load_effective_rules(cfg, tmp_path, quiet=True)
    assert stats["errors"] == []
    assert [r.rule_id for r in rules] == ["b-mid", "z-high", "a-low"]


def test_per_file_apply_resorts_and_first_writer_wins(tmp_path: Path) -> None:
    rule_high = _rule(
        "high-rule", name="Zeta", priority=10, metadata={"bsg.winner": "high"}
    )
    rule_low = _rule(
        "low-rule", name="Alpha", priority=5, metadata={"bsg.winner": "low"}
    )
    entity = Entity(
        type=EntityType.FUNCTION,
        name="fn",
        file=str(tmp_path / "app.py"),
        start_line=1,
        end_line=1,
    )
    # Deliberately reversed input order: engine must canonicalize.
    updated, _audit = apply_bsg_rules_to_entities(
        [entity], [], [rule_low, rule_high], str(tmp_path), str(tmp_path / "app.py")
    )
    metadata = updated[0].metadata or {}
    assert metadata.get("bsg.winner") == "high"
    assert metadata.get("bsg.rules") == ["high-rule", "low-rule"]


def test_per_file_priority_chaining_same_entity(tmp_path: Path) -> None:
    rule_high = _rule("00-high", priority=10, tags=("HighTag",))
    rule_low = _rule(
        "99-low",
        priority=1,
        metadata={"bsg.low_seen_high": True},
        usn_tags_any=("HighTag",),
    )
    entity = Entity(
        type=EntityType.FUNCTION,
        name="fn",
        file=str(tmp_path / "app.py"),
        start_line=1,
        end_line=1,
    )
    updated, _audit = apply_bsg_rules_to_entities(
        [entity], [], [rule_low, rule_high], str(tmp_path), str(tmp_path / "app.py")
    )
    metadata = updated[0].metadata or {}
    assert metadata.get("bsg.low_seen_high") is True
    assert "HighTag" in (metadata.get("bsg.usn") or [])


def test_full_graph_priority_chaining_and_first_writer_wins(
    tmp_path: Path, monkeypatch
) -> None:
    plugin = tmp_path / "chain.yaml"
    plugin.write_text(
        """schema_version: bsg-plugin.v2
plugin_id: chain_probe
name: Chain Probe
version: 1.0.0
enabled: true
rules:
  - rule_id: a-low-tag
    name: "00 Low Priority"
    description: sees high priority tag and should not overwrite winner
    severity: info
    priority: 1
    enabled: true
    matchers:
      entity_types: [function]
      usn_tags_any: [HighTag]
    actions:
      metadata:
        bsg.low_seen_high: true
        bsg.winner: low
  - rule_id: z-high-tag
    name: "99 High Priority"
    description: high priority tag + scalar write
    severity: info
    priority: 10
    enabled: true
    matchers:
      entity_types: [function]
    actions:
      metadata:
        bsg.winner: high
      add_usn_tags: [HighTag]
""",
        encoding="utf-8",
    )
    cfg = {
        "enabled": True,
        "auto_load_all_plugins": False,
        "builtin_plugins": [],
        "custom_rules_path": str(plugin),
        "custom_rules_dir": "",
    }
    entity = Entity(
        type=EntityType.FUNCTION,
        name="fn",
        file=str(tmp_path / "app.py"),
        start_line=1,
        end_line=1,
    )
    graph = InMemoryGraph(entities={entity.id: entity})
    stats = apply_rule_plugins(graph, tmp_path, cfg)
    metadata = graph.get_entity(entity.id).metadata or {}
    assert metadata.get("bsg.low_seen_high") is True
    assert metadata.get("bsg.winner") == "high"
    assert list(stats["rule_hits"].keys()) == ["a-low-tag", "z-high-tag"]


def test_rule_sort_key_is_publicly_consistent() -> None:
    from batho_plugin.rule_engine import rule_sort_key

    high = _rule("b", name="A", priority=10)
    low = _rule("a", name="Z", priority=1)
    assert sorted([low, high], key=rule_sort_key) == [high, low]
