"""tests/sdk/test_arch_sdk_006_security_audit.py — ARCH-SDK-006 regression tests.

Production callers invoke ``apply_bsg_rules_to_entities`` without any keyword;
the default call must return non-empty per-plugin audit detail.
"""

from __future__ import annotations

import inspect
from pathlib import Path

from batho_plugin.rule_engine import (
    apply_bsg_rules_to_entities,
    load_effective_rules,
)

from batho.core.schemas import Entity, EntityType


def _plugin_yaml() -> str:
    return """schema_version: bsg-plugin.v2
plugin_id: custom_file
name: Audit Probe Plugin
version: 1.0.0
enabled: true
rules:
  - rule_id: audit-hit
    name: audit-hit
    description: tags every function
    severity: block
    priority: 10
    enabled: true
    matchers:
      entity_types: [function]
    actions:
      metadata:
        bsg.audit_probe: true
"""


def test_default_call_produces_nonempty_plugin_audit(tmp_path: Path):
    plugin = tmp_path / "audit_probe.yaml"
    plugin.write_text(_plugin_yaml(), encoding="utf-8")
    cfg = {
        "enabled": True,
        "auto_load_all_plugins": False,
        "builtin_plugins": [],
        "custom_rules_path": str(plugin),
        "custom_rules_dir": "",
    }
    rules, stats = load_effective_rules(cfg, tmp_path)
    assert stats["errors"] == []
    assert len(rules) == 1

    entity = Entity(
        type=EntityType.FUNCTION,
        name="probe_fn",
        file=str(tmp_path / "src" / "probe.py"),
        start_line=1,
        end_line=2,
    )
    _updated, audit = apply_bsg_rules_to_entities(
        entities=[entity],
        relationships=[],
        rules=rules,
        root_path=str(tmp_path),
        file_path=entity.file,
    )

    assert audit.get("schema_version") == "interception-stats.v1"
    plugins = audit.get("plugins") or {}
    assert plugins, "default call must collect per-plugin security audit detail"
    entry = plugins["custom_file"]
    assert entry["plugin_id"] == "custom_file"
    assert entry["interceptions"] == 1
    assert entry["rule_details"] == [
        {
            "rule_id": "audit-hit",
            "rule": "audit-hit",
            "severity": "block",
            "hits": 1,
        }
    ]


def test_no_manual_enable_keyword_on_public_api():
    params = inspect.signature(apply_bsg_rules_to_entities).parameters
    assert "security_audit_enabled" not in params
