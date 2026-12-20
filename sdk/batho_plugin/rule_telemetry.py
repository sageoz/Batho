"""batho_plugin/rule_telemetry.py — rule error recording and telemetry.

Structured per-rule runtime error records and build/patch telemetry
aggregation from entity ``bsg.rules`` provenance.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from batho.utils.logging import get_logger

from batho_plugin.rule_models import RuleDefinition

_LOGGER = get_logger(__name__, component="bsg_rules")


def _plugin_display_name(plugin_id: str) -> str:
    name = plugin_id.strip()
    if name.startswith("bsg_"):
        name = name[4:]
    elif name.startswith("bsg-"):
        name = name[4:]
    words = [item for item in name.replace("-", "_").split("_") if item]
    if not words:
        return plugin_id
    return " ".join(word.capitalize() for word in words)


def _record_rule_error(
    rule: RuleDefinition,
    *,
    entity_id: str,
    rel_file_path: str,
    exc: Exception,
    logger: Any | None = None,
) -> dict[str, Any]:
    record = {
        "rule_id": rule.rule_id,
        "rule": rule.name,
        "plugin": rule.plugin,
        "entity_id": entity_id,
        "file": rel_file_path,
        "exception": type(exc).__name__,
        "error": str(exc),
    }
    (logger or _LOGGER).warning(
        "bsg_rule_runtime_error",
        rule_id=rule.rule_id,
        rule=rule.name,
        plugin=rule.plugin,
        entity_id=entity_id,
        file=rel_file_path,
        error_type=type(exc).__name__,
        error=str(exc),
    )
    return record


def build_rule_telemetry(
    entities: Any,
    rules: Iterable[RuleDefinition],
) -> list[dict[str, Any]]:
    """Per-rule match telemetry for a build/patch run (T05).

    Aggregates entity ``bsg.rules`` metadata (stable rule_id stamped by
    :func:`apply_bsg_rules_to_entities`) into per-rule counters joined back
    to the loaded :class:`RuleDefinition` records for display name, plugin,
    severity and emitted-tag context.

    Args:
        entities: Iterable of entity objects with ``.metadata`` and ``.file``.
        rules: The effective rule set applied during extraction.

    Returns:
        Sorted list of per-rule dicts::

            [{"rule_id", "rule", "plugin", "severity",
              "entities_matched", "files_touched", "tags_emitted"}, ...]

    Persisted into run_artifacts telemetry_json by the orchestrator; feeds
    the batho-calibrate score script (T12).
    """
    per_rule_entities: dict[str, int] = {}
    per_rule_files: dict[str, set[str]] = {}
    for ent in entities:
        meta = getattr(ent, "metadata", None) or {}
        applied = meta.get("bsg.rules")
        if not isinstance(applied, list):
            continue
        for rule_id in applied:
            key = str(rule_id)
            per_rule_entities[key] = per_rule_entities.get(key, 0) + 1
            per_rule_files.setdefault(key, set()).add(
                getattr(ent, "file", "") or ""
            )

    rule_defs = {r.rule_id: r for r in rules}
    telemetry: list[dict[str, Any]] = []
    for rule_id in sorted(per_rule_entities):
        rd = rule_defs.get(rule_id)
        telemetry.append(
            {
                "rule_id": rule_id,
                "rule": rd.name if rd else rule_id,
                "plugin": getattr(rd, "plugin", "") or "",
                "severity": getattr(rd, "severity", "") or "",
                "entities_matched": per_rule_entities[rule_id],
                "files_touched": len(per_rule_files[rule_id]),
                "tags_emitted": sorted(rd.actions.add_usn_tags) if rd else [],
            }
        )
    return telemetry


def rule_referenced_metadata_keys(rule: RuleDefinition) -> set[str]:
    """Metadata keys a rule reads in matchers or action when-clauses.

    Single scan implementation shared by the ENR-05 persistence check
    (plugins_apply) and the build-time completion pass: both need to know
    exactly which non-``bsg.*`` metadata keys a rule's match outcome can
    depend on — regex patterns targeting metadata, metadata_conditions,
    target_metadata_equals, and when-clause conditions.
    """
    keys: set[str] = set()
    match = getattr(rule, "match", None)
    if match is not None:
        for rm in getattr(match, "regex_patterns", ()) or ():
            if (
                getattr(rm, "target", "") == "metadata"
                and getattr(rm, "metadata_key", None)
            ):
                keys.add(rm.metadata_key)
        for k, _v in getattr(match, "target_metadata_equals", ()) or ():
            keys.add(k)
        for cond in getattr(match, "metadata_conditions", ()) or ():
            keys.add(cond.key)
    when = getattr(getattr(rule, "actions", None), "when", None)
    if when is not None:
        for cond in (*getattr(when, "all_", ()), *getattr(when, "any_", ())):
            keys.add(cond.key)
    return keys
