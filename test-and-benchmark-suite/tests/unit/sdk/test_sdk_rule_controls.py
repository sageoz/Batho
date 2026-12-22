"""ARCH-SDK-009 regression tests: rule controls have real behavior.

Custom/builtin plugin dependencies are collected by declared plugin_id,
missing/cycle issues are reported, satisfied dependencies load topologically,
and overstating no-op actions are removed from the contract.
"""

from __future__ import annotations

from pathlib import Path

from batho_plugin.rule_engine import (
    RuleActions,
    load_effective_rules,
    validate_plugin_content,
)


def _plugin(
    plugin_id: str,
    *,
    depends_on: list[str] | None = None,
    rule_id: str = "shared",
    marker: str = "base",
    priority: int = 10,
) -> str:
    deps = ""
    if depends_on is not None:
        if depends_on:
            deps = "depends_on:\n" + "".join(f"  - {d}\n" for d in depends_on)
        else:
            deps = "depends_on: []\n"
    return f"""schema_version: bsg-plugin.v2
plugin_id: {plugin_id}
name: {plugin_id}
version: 1.2.3
enabled: true
description: dependency control probe
{deps}rules:
  - rule_id: {rule_id}
    name: {rule_id}
    description: probe rule
    severity: info
    priority: {priority}
    enabled: true
    matchers:
      entity_types: [function]
    actions:
      metadata:
        bsg.marker: {marker}
"""


def _cfg(root: Path, **extra) -> dict:
    cfg = {
        "enabled": True,
        "auto_load_all_plugins": False,
        "builtin_plugins": [],
        "custom_rules_dir": str(root / "plugins"),
    }
    cfg.update(extra)
    return cfg


def test_custom_plugin_missing_dependency_is_reported(tmp_path: Path) -> None:
    pdir = tmp_path / "plugins"
    pdir.mkdir()
    (pdir / "dep.yaml").write_text(
        _plugin("acme.custom.dep", depends_on=["com.acme.absolutely_missing"]),
        encoding="utf-8",
    )
    rules, stats = load_effective_rules(
        {
            "enabled": True,
            "auto_load_all_plugins": False,
            "builtin_plugins": [],
            "custom_rules_dir": str(pdir),
        },
        tmp_path,
        quiet=True,
    )
    assert rules
    issues = stats["dependency_issues"]
    assert any(
        issue.get("plugin") == "acme.custom.dep"
        and issue.get("missing") == "com.acme.absolutely_missing"
        for issue in issues
    ), stats

    strict_rules, strict_stats = load_effective_rules(
        {
            "enabled": True,
            "auto_load_all_plugins": False,
            "builtin_plugins": [],
            "custom_rules_dir": str(pdir),
            "strict_validation": True,
        },
        tmp_path,
        quiet=True,
    )
    assert strict_rules
    assert any(
        "com.acme.absolutely_missing" in e for e in strict_stats["errors"]
    ), strict_stats


def test_satisfied_custom_dependency_is_versioned_and_topo_ordered(
    tmp_path: Path,
) -> None:
    pdir = tmp_path / "plugins"
    pdir.mkdir()
    # Alphabetically a_dep loads before b_base on a plain filename scan, but
    # it declares depends_on b_base so the loader must load b_base first and
    # let the dependent win the duplicate-rule_id registration.
    (pdir / "a_dep.yaml").write_text(
        _plugin("acme.a_dep", depends_on=["acme.b_base"], marker="dependent"),
        encoding="utf-8",
    )
    (pdir / "b_base.yaml").write_text(
        _plugin("acme.b_base", depends_on=[], marker="base"),
        encoding="utf-8",
    )
    rules, stats = load_effective_rules(
        {
            "enabled": True,
            "auto_load_all_plugins": False,
            "builtin_plugins": [],
            "custom_rules_dir": str(pdir),
        },
        tmp_path,
        quiet=True,
    )
    assert stats["dependency_issues"] == []
    versions = stats["plugin_versions"]
    assert versions.get("acme.a_dep") == "1.2.3"
    assert versions.get("acme.b_base") == "1.2.3"
    shared = [r for r in rules if r.rule_id == "shared"]
    assert len(shared) == 1
    assert shared[0].actions.metadata.get("bsg.marker") == "dependent"


def test_dependency_cycle_is_reported(tmp_path: Path) -> None:
    pdir = tmp_path / "plugins"
    pdir.mkdir()
    (pdir / "a.yaml").write_text(
        _plugin("acme.a", depends_on=["acme.b"], rule_id="a-rule"),
        encoding="utf-8",
    )
    (pdir / "b.yaml").write_text(
        _plugin("acme.b", depends_on=["acme.a"], rule_id="b-rule"),
        encoding="utf-8",
    )
    rules, stats = load_effective_rules(
        {
            "enabled": True,
            "auto_load_all_plugins": False,
            "builtin_plugins": [],
            "custom_rules_dir": str(pdir),
        },
        tmp_path,
        quiet=True,
    )
    assert {r.rule_id for r in rules} == {"a-rule", "b-rule"}
    assert any(issue.get("cycle") for issue in stats["dependency_issues"]), stats


def test_overstated_noop_actions_removed_from_contract() -> None:
    fields = set(RuleActions.__dataclass_fields__)
    assert "normalize_entry_point" not in fields
    assert "apply_token_budget" not in fields
    for action in ("normalize_entry_point", "apply_token_budget"):
        doc = {
            "schema_version": "bsg-plugin.v2",
            "plugin_id": "noop_probe",
            "name": "Noop Probe",
            "version": "1.0.0",
            "enabled": True,
            "rules": [
                {
                    "rule_id": "r",
                    "name": "r",
                    "description": "probe",
                    "severity": "info",
                    "priority": 1,
                    "enabled": True,
                    "matchers": {"name_patterns": ["*"]},
                    "actions": {
                        action: True if action == "normalize_entry_point" else 100
                    },
                }
            ],
        }
        result = validate_plugin_content(doc)
        assert result["valid"] is False, (action, result)


def test_self_dependency_cycle_is_reported(tmp_path: Path) -> None:
    pdir = tmp_path / "plugins"
    pdir.mkdir()
    (pdir / "self.yaml").write_text(
        _plugin("acme.self", depends_on=["acme.self"], rule_id="self-rule"),
        encoding="utf-8",
    )
    rules, stats = load_effective_rules(
        {
            "enabled": True,
            "auto_load_all_plugins": False,
            "builtin_plugins": [],
            "custom_rules_dir": str(pdir),
        },
        tmp_path,
        quiet=True,
    )
    assert {r.rule_id for r in rules} == {"self-rule"}
    assert any(
        issue.get("cycle") == ["acme.self"] for issue in stats["dependency_issues"]
    ), stats
