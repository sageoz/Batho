"""tests/sdk/test_arch_sdk_004_rule_isolation.py — ARCH-SDK-004 regression tests.

Rule operand validation at the boundary plus per-rule runtime isolation in both
the per-file (``apply_bsg_rules_to_entities``) and full-graph
(``apply_rule_plugins``) application paths. A poisoned rule must never abort
application or suppress the sibling good rule; errors are structured.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from batho_plugin import rule_engine
from batho_plugin.rule_engine import (
    apply_bsg_rules_to_entities,
    apply_rule_plugins,
    load_effective_rules,
    validate_plugin_content,
)

from batho.core.schemas import Entity, EntityType
from batho.modules.graph.builder.codegraph import InMemoryGraph

_ROOT = "/repo"


def _plugin_yaml(*, condition: dict, in_when: bool = False) -> str:
    if in_when:
        matcher_block = "      entity_types: [function]\n"
        action_block = (
            "      when:\n"
            "        all:\n"
            '          - key: "%(key)s"\n'
            '            operator: "%(op)s"\n'
            "            value: %(val)s\n"
            "      metadata:\n"
            "        bsg.good: true\n"
        ) % {
            "key": condition.get("key", ""),
            "op": condition.get("operator", "exists"),
            "val": _yaml_repr(condition.get("value")),
        }
    else:
        matcher_block = (
            "      entity_types: [function]\n"
            "      metadata_conditions:\n"
            '        - key: "%(key)s"\n'
            '          operator: "%(op)s"\n'
            "          value: %(val)s\n"
        ) % {
            "key": condition.get("key", ""),
            "op": condition.get("operator", "exists"),
            "val": _yaml_repr(condition.get("value")),
        }
        action_block = "      metadata:\n" "        bsg.good: true\n"
    return (
        "schema_version: bsg-plugin.v2\n"
        "plugin_id: isolation_candidate\n"
        "name: Isolation Candidate\n"
        "version: 1.0.0\n"
        "enabled: true\n"
        "rules:\n"
        "  - rule_id: operand-rule\n"
        "    name: operand-rule\n"
        "    description: operand validation probe\n"
        "    severity: warning\n"
        "    priority: 10\n"
        "    enabled: true\n"
        "    matchers:\n"
        f"{matcher_block}"
        "    actions:\n"
        f"{action_block}"
    )


def _yaml_repr(value: object) -> str:
    import json

    return json.dumps(value)


_VALID_CONDITIONS = [
    {"key": "docstring", "operator": "exists"},
    {"key": "docstring", "operator": "length_gt", "value": 150},
    {"key": "docstring", "operator": "length_lt", "value": 5.5},
    {"key": "docstring", "operator": "contains_any", "value": ["a", "b"]},
    {"key": "docstring", "operator": "contains_all", "value": ["a"]},
    {"key": "value_type", "operator": "in", "value": ["array", "sequence"]},
    {"key": "value_type", "operator": "not_in", "value": ["scalar"]},
    {"key": "kind", "operator": "eq", "value": "module"},
    {"key": "kind", "operator": "neq", "value": "module"},
    {"key": "name", "operator": "regex_match", "value": "^foo_.*$"},
]

_INVALID_CONDITIONS = [
    {"key": "docstring", "operator": "length_gt", "value": "not-an-int"},
    {"key": "docstring", "operator": "length_lt", "value": None},
    {"key": "docstring", "operator": "length_gt", "value": True},
    {"key": "docstring", "operator": "contains_any", "value": "not-a-list"},
    {"key": "docstring", "operator": "contains_all", "value": 3},
    {"key": "kind", "operator": "in", "value": "scalar"},
    {"key": "kind", "operator": "not_in", "value": None},
    {"key": "name", "operator": "regex_match", "value": 123},
    {"key": "name", "operator": "regex_match", "value": "[unterminated("},
    {"key": "name", "operator": "bogus_op", "value": 1},
    {"key": "", "operator": "exists"},
    {"key": "   ", "operator": "exists"},
]


class TestOperandValidation:
    @pytest.mark.parametrize("condition", _VALID_CONDITIONS)
    def test_valid_operand_types_accepted(self, condition: dict):
        result = validate_plugin_content(_plugin_yaml(condition=condition))
        assert result["valid"] is True, result
        assert result["errors"] == []

    @pytest.mark.parametrize("condition", _INVALID_CONDITIONS)
    def test_invalid_operand_types_are_validation_errors(self, condition: dict):
        for strict in (False, True):
            result = validate_plugin_content(
                _plugin_yaml(condition=condition), strict=strict
            )
            assert result["valid"] is False, (condition, strict, result)
            assert result["errors"], (condition, strict, result)

    def test_when_clause_operand_validation(self):
        result = validate_plugin_content(
            _plugin_yaml(
                condition={
                    "key": "docstring",
                    "operator": "length_gt",
                    "value": "not-an-int",
                },
                in_when=True,
            )
        )
        assert result["valid"] is False
        assert result["errors"]

    def test_invalid_operand_plugin_rejected_at_load(self, tmp_path: Path):
        path = tmp_path / "poisoned.yaml"
        path.write_text(
            _plugin_yaml(
                condition={
                    "key": "docstring",
                    "operator": "length_gt",
                    "value": "not-an-int",
                }
            ),
            encoding="utf-8",
        )
        cfg = {
            "enabled": True,
            "auto_load_all_plugins": False,
            "builtin_plugins": [],
            "custom_rules_path": str(path),
            "custom_rules_dir": "",
        }
        rules, stats = load_effective_rules(cfg, tmp_path)
        assert rules == []
        assert stats["errors"]


def _two_rule_plugin(tmp_path: Path) -> Path:
    path = tmp_path / "two_rules.yaml"
    path.write_text(
        """schema_version: bsg-plugin.v2
plugin_id: custom_file
name: Two Rule Plugin
version: 1.0.0
enabled: true
rules:
  - rule_id: good-rule
    name: good-rule
    description: applies metadata to functions
    severity: warning
    priority: 10
    enabled: true
    matchers:
      entity_types: [function]
    actions:
      metadata:
        bsg.good: true
  - rule_id: poison-rule
    name: poison-rule
    description: runtime failure injected by the test
    severity: warning
    priority: 20
    enabled: true
    matchers:
      entity_types: [function]
    actions:
      metadata:
        bsg.poisoned: true
""",
        encoding="utf-8",
    )
    return path


def _load_two_rules(tmp_path: Path):
    path = _two_rule_plugin(tmp_path)
    cfg = {
        "enabled": True,
        "auto_load_all_plugins": False,
        "builtin_plugins": [],
        "custom_rules_path": str(path),
        "custom_rules_dir": "",
    }
    rules, stats = load_effective_rules(cfg, tmp_path)
    assert stats["errors"] == []
    assert {r.rule_id for r in rules} == {"good-rule", "poison-rule"}
    return rules, cfg


def _entity(tmp_path: Path) -> Entity:
    return Entity(
        type=EntityType.FUNCTION,
        name="target_fn",
        file=str(tmp_path / "src" / "mod.py"),
        start_line=1,
        end_line=3,
    )


def _inject_poison(monkeypatch):
    real_apply = rule_engine._apply_rule_actions

    def _apply(
        rule, entity, rel_file_path, metadata, entity_tags_cache, regex_match=None
    ):
        if rule.rule_id == "poison-rule":
            raise RuntimeError("injected rule action explosion")
        return real_apply(
            rule, entity, rel_file_path, metadata, entity_tags_cache, regex_match
        )

    monkeypatch.setattr(rule_engine, "_apply_rule_actions", _apply)


class TestRuntimeIsolation:
    def test_poisoned_rule_does_not_abort_per_file_apply(
        self, tmp_path: Path, monkeypatch
    ):
        rules, _cfg = _load_two_rules(tmp_path)
        _inject_poison(monkeypatch)
        entity = _entity(tmp_path)

        updated, audit = apply_bsg_rules_to_entities(
            entities=[entity],
            relationships=[],
            rules=rules,
            root_path=str(tmp_path),
            file_path=entity.file,
        )

        assert len(updated) == 1
        metadata = updated[0].metadata or {}
        assert metadata.get("bsg.good") is True
        assert metadata.get("bsg.poisoned") is None
        assert metadata.get("bsg.rules") == ["good-rule"]
        errors = audit.get("rule_errors") or []
        assert len(errors) == 1
        err = errors[0]
        assert err["rule_id"] == "poison-rule"
        assert err["plugin"] == "custom_file"
        assert err["entity_id"] == entity.id
        assert err["file"] == "src/mod.py"
        assert err["exception"] == "RuntimeError"
        assert "injected rule action explosion" in err["error"]
        # errored rule must not be counted as a successful hit
        assert audit["plugins"]["custom_file"]["interceptions"] == 1
        names = [d["rule"] for d in audit["plugins"]["custom_file"]["rule_details"]]
        assert names == ["good-rule"]

    def test_poisoned_rule_does_not_abort_full_graph_apply(
        self, tmp_path: Path, monkeypatch
    ):
        rules, cfg = _load_two_rules(tmp_path)
        _inject_poison(monkeypatch)
        entity = _entity(tmp_path)
        graph = InMemoryGraph(entities={entity.id: entity})

        stats = apply_rule_plugins(
            graph=graph,
            root_path=tmp_path,
            rules_config=cfg,
        )

        metadata = graph.get_entity(entity.id).metadata or {}
        assert metadata.get("bsg.good") is True
        assert metadata.get("bsg.poisoned") is None
        assert stats["rule_hits"] == {"good-rule": 1}
        assert stats["rules_applied"] == 1
        errors = stats.get("rule_errors") or []
        assert len(errors) == 1
        err = errors[0]
        assert err["rule_id"] == "poison-rule"
        assert err["plugin"] == "custom_file"
        assert err["entity_id"] == entity.id
        assert err["file"] == "src/mod.py"
        assert err["exception"] == "RuntimeError"

    def test_fail_on_rule_error_escalates(self, tmp_path: Path, monkeypatch):
        _rules, cfg = _load_two_rules(tmp_path)
        _inject_poison(monkeypatch)
        entity = _entity(tmp_path)
        graph = InMemoryGraph(entities={entity.id: entity})

        cfg_fail = dict(cfg)
        cfg_fail["fail_on_rule_error"] = True
        with pytest.raises(Exception) as excinfo:
            apply_rule_plugins(
                graph=graph,
                root_path=tmp_path,
                rules_config=cfg_fail,
            )
        from batho_plugin.rule_engine import RuleApplicationError

        assert isinstance(excinfo.value, RuleApplicationError)
        assert excinfo.value.errors
        assert excinfo.value.errors[0]["rule_id"] == "poison-rule"

    def test_per_file_fail_flag_escalates(self, tmp_path: Path, monkeypatch):
        rules, _cfg = _load_two_rules(tmp_path)
        _inject_poison(monkeypatch)
        entity = _entity(tmp_path)
        from batho_plugin.rule_engine import RuleApplicationError

        with pytest.raises(RuleApplicationError) as excinfo:
            apply_bsg_rules_to_entities(
                entities=[entity],
                relationships=[],
                rules=rules,
                root_path=str(tmp_path),
                file_path=entity.file,
                fail_on_rule_error=True,
            )
        assert excinfo.value.errors[0]["rule_id"] == "poison-rule"
