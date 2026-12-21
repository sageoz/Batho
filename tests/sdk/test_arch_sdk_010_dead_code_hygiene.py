"""ARCH-SDK-010 regression: dead helpers/state removed, constants immutable,
and no silent exception-swallow blocks in SDK modules.
"""

from __future__ import annotations

import ast
from pathlib import Path

from batho_plugin import rule_engine
from batho_plugin.rule_models import ASTEdgeMatcher, RuleActions, RuleMatch
from batho_plugin.rule_schema import _PLUGIN_VALIDATORS
from batho_plugin import rule_match, rule_schema, rule_discovery
from batho_plugin import semantic_tags

_PLUGIN_DIR = Path(__file__).resolve().parents[2] / "sdk" / "batho_plugin"


def test_arch_sdk_010_dead_helpers_and_state_removed() -> None:
    assert not hasattr(rule_schema, "_PLUGIN_SCHEMA_CACHE")
    assert not hasattr(rule_schema, "_detect_plugin_schema_version")
    assert not hasattr(rule_match, "_pattern_matches")
    for name in (
        "_PLUGIN_SCHEMA_CACHE",
        "_detect_plugin_schema_version",
        "_pattern_matches",
    ):
        assert not hasattr(rule_engine, name), name
    # The real validator cache remains live.
    rule_engine.validate_plugin_content(
        {
            "schema_version": "bsg-plugin.v2",
            "plugin_id": "hygiene_probe",
            "name": "Hygiene Probe",
            "version": "1.0.0",
            "enabled": True,
            "rules": [
                {
                    "rule_id": "hygiene-rule",
                    "name": "hygiene-rule",
                    "description": "probe",
                    "severity": "info",
                    "priority": 1,
                    "enabled": True,
                    "matchers": {"name_patterns": ["*"]},
                    "actions": {"metadata": {}},
                }
            ],
        }
    )
    assert "bsg-plugin.v2" in _PLUGIN_VALIDATORS


def test_arch_sdk_010_module_constants_are_immutable() -> None:
    for name in (
        "_API_HINT_TOKENS",
        "_AUTH_HINT_TOKENS",
        "_ORM_HINT_TOKENS",
        "_DB_HINT_TOKENS",
        "_ENV_HINT_TOKENS",
        "_INFRA_PATH_HINT_TOKENS",
        "_INFRA_FILE_SUFFIXES",
        "_LOOP_HINT_TOKENS",
        "_RESOURCE_HINT_TOKENS",
        "_CLEANUP_HINT_TOKENS",
        "_EXCEPTION_HINT_TOKENS",
        "_KEY_TOKEN_STOPWORDS",
        "_REFERENCED_IN_GENERIC_TOKENS",
    ):
        assert isinstance(getattr(semantic_tags, name), frozenset), name
    for name in ("_PLUGIN_ALIASES", "_EDGE_ALIASES"):
        value = getattr(rule_discovery, name)
        assert not isinstance(value, dict), name


def test_arch_sdk_010_rule_models_shallow_freeze_closed() -> None:
    import pickle

    actions = RuleActions(
        metadata={"bsg.x": 1},
        detect_language={"language": "python"},
        add_reconstruction_metadata={"k": "v"},
    )
    assert actions.metadata == {"bsg.x": 1}
    for field_name in (
        "metadata",
        "detect_language",
        "detect_framework",
        "detect_package_manager",
        "detect_infra",
        "assign_category",
        "add_reconstruction_metadata",
    ):
        mapping = getattr(actions, field_name)
        try:
            mapping["mutated"] = True  # type: ignore[index]
        except TypeError:
            pass
        else:  # pragma: no cover - contract failure
            raise AssertionError(f"RuleActions.{field_name} is mutable")
    restored = pickle.loads(pickle.dumps(actions))
    assert restored == actions
    assert restored.metadata["bsg.x"] == 1

    match = RuleMatch(entity_types=("function",), usn_tags_any=("Auth",))
    assert isinstance(match._entity_types_set, frozenset)
    assert isinstance(match._usn_tags_any_set, frozenset)
    edge = ASTEdgeMatcher(edge="CALLS", target_entity_types=("function",))
    assert isinstance(edge._target_entity_types_set, frozenset)
    assert isinstance(edge._target_usn_tags_any_set, frozenset)


def test_arch_sdk_010_no_silent_pass_exception_handlers() -> None:
    """No SDK module swallows an exception with a bare pass handler."""
    offenders: list[str] = []
    for path in sorted(_PLUGIN_DIR.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            body = node.body
            if len(body) == 1 and isinstance(body[0], ast.Pass):
                offenders.append(f"{path.relative_to(_PLUGIN_DIR)}:{node.lineno}")
    assert not offenders, f"silent except-pass handlers: {offenders}"


def test_arch_sdk_010_rules_cache_format_documented() -> None:
    from batho_plugin import rule_cache

    doc = (rule_cache.__doc__ or "").lower()
    assert "rules_cache.bin" in doc
    assert "json" in doc
