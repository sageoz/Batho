"""tests/sdk/test_stub_disposition_rules.py — resolution-aware stub disposition.

Finding cbd15997764a: the generated stub-disposition rules
(``batho-plugins/gen_unresolved_stub_disposition.yaml``) previously matched
bare name patterns with no resolution guard, stamping contextually RESOLVED
stubs (``tmp_path.unlink``, ``monkeypatch.setattr``, …) with quarantine
metadata. The rewritten rules positively key on
``stub_resolution_state eq pending`` — resolved stubs never carry the
generated quarantine stamp, pending stubs of unresolvable classes still do.
"""

from __future__ import annotations

from pathlib import Path

from tests.support.paths import FIXTURES_ROOT, REPO_ROOT

import pytest
from batho_plugin.rule_engine import (
    apply_bsg_rules_to_entities,
    load_effective_rules,
)

from batho.core.schemas import Entity, EntityType

# Self-contained fixture (the live-session plugin moved to .batho/agent/
# discarded/ and must never be a test dependency — session state churns).
# Resolution-aware stub disposition: every rule positively keys on
# stub_resolution_state eq pending; first-party-looking targets excluded.
DISPOSITION_PLUGIN = """schema_version: bsg-plugin.v2
plugin_id: gen_unresolved_stub_density
name: Generated Unresolved Stub Disposition
version: 1.0.0
enabled: true
description: Quarantines permanently external unresolved stub symbols while preserving first-party pending-resolution targets.
rules:
  - rule_id: stub-quarantine-python-builtins
    name: Quarantine unresolved Python builtin ghosts
    description: Builtin functions observed as unresolved stubs cannot resolve to in-repo definitions.
    severity: info
    priority: 90
    enabled: true
    matchers:
      entity_types:
        - external_symbol
      metadata_conditions:
        - key: stub_resolution_state
          operator: eq
          value: pending
      name_patterns:
        - sorted
        - round
    actions:
      metadata:
        bsg.generated: true
        bsg.gen.reason: "unresolved stub density \u2014 Python builtins cannot resolve in-repo"
        bsg.quarantined: true
      add_usn_tags:
        - ExternalGhost
  - rule_id: stub-quarantine-path-method-ghosts
    name: Quarantine unresolved path method ghosts
    description: Path-like receiver methods observed in unresolved stubs are external filesystem operations.
    severity: info
    priority: 90
    enabled: true
    matchers:
      entity_types:
        - external_symbol
      metadata_conditions:
        - key: stub_resolution_state
          operator: eq
          value: pending
      name_patterns:
        - write_text
        - '*.write_text'
        - mkdir
        - '*.mkdir'
        - exists
        - '*.exists'
        - resolve
        - '*.resolve'
        - unlink
        - '*.unlink'
    actions:
      metadata:
        bsg.generated: true
        bsg.gen.reason: "unresolved stub density \u2014 external path receiver methods cannot resolve in-repo"
        bsg.quarantined: true
      add_usn_tags:
        - ExternalGhost
  - rule_id: stub-quarantine-data-object-method-ghosts
    name: Quarantine unresolved data object method ghosts
    description: String, table, and regex receiver methods observed in unresolved stubs are external object operations.
    severity: info
    priority: 90
    enabled: true
    matchers:
      entity_types:
        - external_symbol
      metadata_conditions:
        - key: stub_resolution_state
          operator: eq
          value: pending
      name_patterns:
        - startswith
        - '*.startswith'
        - lower
        - '*.lower'
        - to_pylist
        - '*.to_pylist'
        - column
        - '*.column'
        - m.group
        - match.group
    actions:
      metadata:
        bsg.generated: true
        bsg.gen.reason: "unresolved stub density \u2014 external data object methods cannot resolve in-repo"
        bsg.quarantined: true
      add_usn_tags:
        - ExternalGhost
  - rule_id: stub-quarantine-framework-ghosts
    name: Quarantine unresolved framework ghosts
    description: FastMCP and pytest fixture symbols observed as unresolved stubs are external framework entry points.
    severity: info
    priority: 90
    enabled: true
    matchers:
      entity_types:
        - external_symbol
      metadata_conditions:
        - key: stub_resolution_state
          operator: eq
          value: pending
      name_patterns:
        - app.call_tool
        - mcp_app.call_tool
        - monkeypatch.setattr
        - monkeypatch.undo
        - fastmcp.FastMCP
        - fastmcp.tools.ToolResult
    actions:
      metadata:
        bsg.generated: true
        bsg.gen.reason: "unresolved stub density \u2014 external framework symbols cannot resolve in-repo"
        bsg.quarantined: true
      add_usn_tags:
        - ExternalGhost
  - rule_id: stub-quarantine-logger-method-ghosts
    name: Quarantine unresolved module logger method ghosts
    description: Module-level logger methods observed as unresolved stubs are external logging calls; self.* logger targets remain pending-resolution workload.
    severity: info
    priority: 90
    enabled: true
    matchers:
      entity_types:
        - external_symbol
      metadata_conditions:
        - key: stub_resolution_state
          operator: eq
          value: pending
      name_patterns:
        - LOGGER.warning
        - logger.warning
        - _logger.warning
        - _LOGGER.warning
        - LOGGER.info
        - logger.info
        - _logger.info
        - _LOGGER.info
        - LOGGER.debug
        - logger.debug
        - _logger.debug
        - _LOGGER.debug
    actions:
      metadata:
        bsg.generated: true
        bsg.gen.reason: "unresolved stub density \u2014 external module logger methods cannot resolve in-repo"
        bsg.quarantined: true
      add_usn_tags:
        - ExternalGhost
"""


def _stub(name: str, state: str) -> Entity:
    return Entity(
        type=EntityType.EXTERNAL_SYMBOL,
        name=name,
        file="tests/test_example.py",
        start_line=1,
        end_line=1,
        metadata={"stub_resolution_state": state},
        id_override=f"unresolved:test:{name}",
    )


@pytest.fixture(scope="module")
def disposition_rules():
    """Isolated load: `custom_rules_dir: ""` disables ALL directory
    scanning (repo home and agent home) — only `custom_rules_path` (the
    committed fixture under tests/fixtures/plugins/) loads."""
    plugin_path = FIXTURES_ROOT / "plugins" / "gen_unresolved_stub_density.yaml"
    cfg = {
        "enabled": True,
        "auto_load_all_plugins": False,
        "builtin_plugins": [],
        "custom_rules_path": str(plugin_path),
        "custom_rules_dir": "",
        "custom_rules_inline": [],
    }
    rules, stats = load_effective_rules(cfg, REPO_ROOT, quiet=True)
    assert stats["errors"] == []
    assert rules, "disposition plugin must compile"
    return rules


def _apply(rules, entities):
    updated, _audit = apply_bsg_rules_to_entities(
        entities, [], rules, str(REPO_ROOT), "tests/test_example.py"
    )
    return updated


@pytest.mark.parametrize("name", ["tmp_path.unlink", "monkeypatch.setattr"])
def test_resolved_stubs_carry_no_quarantine_stamp(disposition_rules, name: str):
    """The exact regression: resolved fixture-shaped stubs stay clean."""
    (updated,) = _apply(disposition_rules, [_stub(name, "resolved")])
    md = updated.metadata or {}
    assert not md.get("bsg.quarantined"), f"resolved {name} must not be quarantined"
    assert not md.get("bsg.generated")
    assert not md.get("bsg.rules")


@pytest.mark.parametrize(
    "name",
    [
        "monkeypatch.setattr",
        "tmp_path.unlink",
        "sorted",
        "LOGGER.info",
        "fastmcp.FastMCP",
    ],
)
def test_pending_unresolvable_stubs_still_quarantined(disposition_rules, name: str):
    """Pending stubs of permanently-unresolvable classes keep the stamp."""
    (updated,) = _apply(disposition_rules, [_stub(name, "pending")])
    md = updated.metadata or {}
    assert md.get("bsg.quarantined") is True, f"pending {name} must be quarantined"
    assert md.get("bsg.generated") is True


def test_pruned_stub_not_double_stamped_by_disposition(disposition_rules):
    """Pruned stubs are quarantine.yaml's domain — the disposition rules
    (pending-only) leave them alone."""
    (updated,) = _apply(disposition_rules, [_stub("sorted", "pruned")])
    md = updated.metadata or {}
    assert not md.get("bsg.rules")
