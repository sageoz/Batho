"""tests/determinism/test_arch_sdk_007_plugin_discovery.py — plugin directory order probes.

Two related fixtures:
  * discovery-order invariance of ``load_effective_rules`` when directory
    enumeration is shuffled (``Path.glob`` returns reversed entries);
  * rule-application order invariance for rules discovered from that plugin
    directory when graph entities are inserted in reversed order.

ARCH-SDK-007 closure: full-graph rule application is two-phase (per canonical
rule order) and derived-edge emission is canonical, so both entity insertion
order and reversed relationship input are invariant.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from batho_plugin.rule_engine import apply_rule_plugins, load_effective_rules

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
from batho.modules.graph.builder.codegraph import InMemoryGraph
from tests.support.determinism import copy_fixture

_CFG = {
    "enabled": True,
    "auto_load_all_plugins": False,
    "builtin_plugins": [],
    "custom_rules_dir": "batho-plugins",
}


def _write_plugin(directory: Path, filename: str, suffix: str) -> None:
    (directory / filename).write_text(
        f"""schema_version: bsg-plugin.v2
plugin_id: test_{suffix}
name: Test {suffix}
version: 1.0.0
enabled: true
rules:
  - rule_id: rule-{suffix}
    name: rule-{suffix}
    severity: info
    priority: 10
    enabled: true
    matchers:
      name_patterns: ["*"]
    actions:
      metadata:
        bsg.test.{suffix}: true
""",
        encoding="utf-8",
    )


def test_shuffled_plugin_directory_discovery_is_deterministic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    plugin_dir = root / "batho-plugins"
    plugin_dir.mkdir(parents=True)
    _write_plugin(plugin_dir, "alpha.yaml", "alpha")
    _write_plugin(plugin_dir, "beta.yaml", "beta")
    _write_plugin(plugin_dir, "gamma.yml", "gamma")

    real_glob = Path.glob
    state = {"reverse": False}

    def _shuffled_glob(self: Path, pattern: str):
        entries = list(real_glob(self, pattern))
        if state["reverse"]:
            entries.reverse()
        return iter(entries)

    monkeypatch.setattr(Path, "glob", _shuffled_glob)

    state["reverse"] = False
    rules_forward, stats_forward = load_effective_rules(_CFG, root, quiet=True)
    shutil.rmtree(root / ".batho", ignore_errors=True)
    state["reverse"] = True
    rules_reverse, stats_reverse = load_effective_rules(_CFG, root, quiet=True)

    assert [rule.rule_id for rule in rules_forward] == [
        rule.rule_id for rule in rules_reverse
    ]
    assert [rule.plugin for rule in rules_forward] == [
        rule.plugin for rule in rules_reverse
    ]
    assert stats_forward["plugin_files"] == stats_reverse["plugin_files"]
    assert stats_forward["rules_fingerprint"] == stats_reverse["rules_fingerprint"]


def _apply_chain_rules(root: Path, insertion_order: tuple[str, ...]) -> dict[str, dict]:
    target = Entity(
        type=EntityType.FUNCTION,
        name="target",
        file=str(root / "target.py"),
        start_line=1,
        end_line=1,
        id_override="entity-target",
    )
    caller = Entity(
        type=EntityType.FUNCTION,
        name="caller",
        file=str(root / "caller.py"),
        start_line=1,
        end_line=1,
        id_override="entity-caller",
    )
    entities = {
        "entity-target": target,
        "entity-caller": caller,
    }
    ordered = {key: entities[key] for key in insertion_order}
    graph = InMemoryGraph(
        entities=ordered,
        relationships=[
            Relationship(
                source_id="entity-caller",
                target_id="entity-target",
                type=RelationshipType.CALLS,
            )
        ],
    )
    apply_rule_plugins(graph, root, _CFG)
    return {
        eid: dict(entity.metadata or {})
        for eid, entity in sorted(graph.entities.items())
    }


def test_plugin_directory_rules_entity_order_invariant(
    tmp_path: Path,
) -> None:
    root = copy_fixture("plugin_dir", tmp_path / "plugin_repo")

    forward = _apply_chain_rules(root, ("entity-target", "entity-caller"))
    reversed_order = _apply_chain_rules(root, ("entity-caller", "entity-target"))
    assert forward == reversed_order, (
        "rule metadata differs by entity insertion order: "
        f"target-first={forward!r} caller-first={reversed_order!r}"
    )


def test_reversed_relationships_derived_edge_order(tmp_path: Path) -> None:
    from batho_plugin.rule_engine import apply_semantic_overlay

    def _keys(order_reversed: bool) -> list[tuple[str, str, str]]:
        src = Entity(
            type=EntityType.FUNCTION,
            name="api_handler",
            file="src/api.py",
            start_line=1,
            end_line=3,
            id_override="e-api",
        )
        auth = Entity(
            type=EntityType.FUNCTION,
            name="auth_middleware_check",
            file="src/auth.py",
            start_line=1,
            end_line=3,
            id_override="e-auth",
        )
        loop = Entity(
            type=EntityType.FUNCTION,
            name="loop_query",
            file="src/db.py",
            start_line=1,
            end_line=3,
            id_override="e-loop",
        )
        db = Entity(
            type=EntityType.FUNCTION,
            name="database_execute",
            file="src/db.py",
            start_line=5,
            end_line=8,
            id_override="e-db",
        )
        rels = [
            Relationship(
                source_id="e-api",
                target_id="e-auth",
                type=RelationshipType.USES,
            ),
            Relationship(
                source_id="e-api",
                target_id="e-loop",
                type=RelationshipType.CALLS,
            ),
            Relationship(
                source_id="e-loop",
                target_id="e-db",
                type=RelationshipType.CALLS,
            ),
        ]
        if order_reversed:
            rels = list(reversed(rels))
        graph = InMemoryGraph(
            entities={
                "e-api": src,
                "e-auth": auth,
                "e-loop": loop,
                "e-db": db,
            },
            relationships=rels,
        )
        apply_semantic_overlay(graph, tmp_path)
        return [
            (
                str(r.source_id),
                str(r.target_id),
                r.type.name if hasattr(r.type, "name") else str(r.type),
            )
            for r in graph.relationships
            if (getattr(r, "metadata", None) or {}).get("semantic")
        ]

    forward = _keys(False)
    reversed_ = _keys(True)
    assert forward, "fixture must produce derived semantic edges"
    assert forward == reversed_
