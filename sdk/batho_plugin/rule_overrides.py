"""batho_plugin/rule_overrides.py — plugin override resolution.

Applies flat ``{rule_id: patch}`` and nested ``{plugin_id: {rule_id: patch}}``
override patches keyed on stable ``rule_id`` only, re-validating and
re-compiling each patched rule.
"""

from __future__ import annotations

from typing import Any

from batho_plugin.rule_compile import (
    _merge_dict,
    _normalize_rule_dict,
    _rule_from_plugin_rule,
    _rule_to_document,
)
from batho_plugin.rule_discovery import _plugin_alias
from batho_plugin.rule_models import RuleDefinition, _register_rule
from batho_plugin.rule_schema import _make_error_handler, _validate_plugin_document


def _plugin_matches(rule_plugin: str, override_plugin: str) -> bool:
    if override_plugin == "*":
        return True

    normalized_override = _plugin_alias(override_plugin)
    normalized_plugin = _plugin_alias(rule_plugin)
    return normalized_plugin == normalized_override


def _apply_rule_overrides(
    rules_by_id: dict[str, RuleDefinition],
    overrides: Any,
    strict_validation: bool,
    stats: dict[str, Any],
    logger: Any,
) -> dict[str, RuleDefinition]:
    if not overrides:
        return rules_by_id

    updated = dict(rules_by_id)
    _handle_error = _make_error_handler(
        stats,
        strict_validation,
        logger,
        "bsg_rule_override_error",
    )

    if not isinstance(overrides, dict):
        _handle_error("plugins.overrides must be a mapping")
        return updated

    def _apply_patch_to_rule(
        existing: RuleDefinition,
        patch: dict[str, Any],
        override_key: str,
    ) -> None:
        """Apply a single patch dict to an existing rule and re-register it."""
        merged_rule = _merge_dict(_rule_to_document(existing), patch)
        try:
            wrapper_doc = {
                "schema_version": existing.schema_version,
                "plugin_id": existing.plugin,
                "name": existing.plugin,
                "version": "1.0.0",
                "enabled": True,
                "rules": [merged_rule],
            }
            _validate_plugin_document(
                wrapper_doc,
                f"override:{override_key}",
                "",
                schema_version=existing.schema_version,
            )
            normalized = _normalize_rule_dict(merged_rule)
            compiled = _rule_from_plugin_rule(
                existing.plugin,
                normalized,
                schema_version=existing.schema_version,
                plugin_bidirectional=existing.bidirectional,
            )
        except Exception as exc:
            _handle_error(f"Invalid override for {override_key}: {exc}")
            return

        lookup = existing.rule_id
        if compiled.rule_id != lookup:
            updated.pop(lookup, None)
        _register_rule(updated, compiled, stats)
        stats["overrides_applied"] = int(stats.get("overrides_applied", 0)) + 1

    # Flat format: {rule_id: patch} vs nested plugins_overrides format:
    # {plugin_id: {rule_id: patch}}. Both key on stable rule_id only.
    rule_ids = set(updated.keys())
    override_keys = [str(k).strip() for k in overrides.keys()]
    is_flat = bool(rule_ids) and all(k in rule_ids for k in override_keys)
    if (
        not is_flat
        and override_keys
        and all(
            isinstance(value, dict)
            and not any(isinstance(inner, dict) for inner in value.values())
            for value in overrides.values()
        )
    ):
        # Flat map targeting missing rule_id(s): report not-found rather than
        # misinterpreting the unknown rule id as a plugin namespace.
        is_flat = True

    if is_flat:
        for rule_id, patch in overrides.items():
            if not isinstance(patch, dict):
                _handle_error(f"rule_overrides.{rule_id} must be a mapping")
                continue
            lookup = str(rule_id).strip()
            if not lookup:
                _handle_error("rule_overrides contains an empty rule id")
                continue
            existing = updated.get(lookup)
            if existing is None:
                _handle_error(f"Override target not found: rule={rule_id}")
                continue
            _apply_patch_to_rule(existing, patch, f"rule:{rule_id}")
        return updated

    for plugin_name, plugin_overrides in overrides.items():
        plugin_key = str(plugin_name)
        if not isinstance(plugin_overrides, dict):
            _handle_error(f"plugins.overrides.{plugin_key} must be a mapping")
            continue

        for rule_id, patch in plugin_overrides.items():
            if not isinstance(patch, dict):
                _handle_error(
                    f"plugins.overrides.{plugin_key}.{rule_id} must be a mapping"
                )
                continue

            lookup = str(rule_id).strip()
            if not lookup:
                _handle_error(
                    f"plugins.overrides.{plugin_key} contains an empty rule id"
                )
                continue

            existing = updated.get(lookup)
            if existing is None or not _plugin_matches(existing.plugin, plugin_key):
                _handle_error(
                    f"Override target not found: plugin={plugin_key} rule={rule_id}"
                )
                continue

            _apply_patch_to_rule(existing, patch, f"{plugin_key}.{rule_id}")

    return updated
