"""tests/determinism/test_arch_sdk_007_plugin_discovery.py — plugin directory order probes.

Two related fixtures:
  * discovery-order invariance of ``load_effective_rules`` when directory
    enumeration is shuffled (``Path.glob`` returns reversed entries);
  * rule-application order invariance for rules discovered from that plugin
    directory when graph entities are inserted in reversed order.

Baseline note (ARCH-SDK-007): rule outcomes depend on graph insertion order
(the same-pass tag cache is consulted while entities are still unvisited), so
the insertion-order probe fails on baseline and is strict-xfail.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
from batho.modules.graph.builder.codegraph import InMemoryGraph
from batho_plugin.rule_engine import apply_rule_plugins, load_effective_rules
from tests.determinism.support import copy_fixture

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


def test_arch_sdk_007_shuffled_plugin_directory_discovery_is_deterministic(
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


def _apply_chain_rules(
    root: Path, insertion_order: tuple[str, ...]
) -> dict[str, dict]:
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


@pytest.mark.xfail(
    strict=True,
    reason=(
        "ARCH-SDK-007: full-graph rule outcomes depend on graph entity "
        "insertion order (same-pass tag cache)"
    ),
)
def test_arch_sdk_007_plugin_directory_rules_entity_order_invariant(tmp_path: Path) -> None:
    root = copy_fixture("plugin_dir", tmp_path / "plugin_repo")

    forward = _apply_chain_rules(root, ("entity-target", "entity-caller"))
    reversed_order = _apply_chain_rules(root, ("entity-caller", "entity-target"))
    assert forward == reversed_order, (
        "rule metadata differs by entity insertion order: "
        f"target-first={forward!r} caller-first={reversed_order!r}"
    )
