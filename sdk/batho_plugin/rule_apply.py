"""batho_plugin/rule_apply.py — full-graph and per-file rule application.

Orchestrates canonical rule execution: two-phase evaluate-then-commit for
full-graph rules, per-file application for extraction workers, per-rule error
isolation, deterministic security-audit fragments and rule hit telemetry.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from batho_plugin.rule_actions import (
    _apply_rule_actions,
    _build_coverage_reports,
    _RuleApplyState,
)
from batho_plugin.rule_loader import load_effective_rules
from batho_plugin.rule_match import (
    FULL_GRAPH_MATCH_CAPABILITIES,
    PER_FILE_MATCH_CAPABILITIES,
    _entity_type_matches,
    _entity_usn_tags,
    _matches_rule,
    _matches_when_clause,
    _to_relative_posix,
)
from batho_plugin.rule_models import (
    RuleApplicationError,
    RuleDefinition,
    _sort_rules_canonical,
)
from batho_plugin.rule_seam import facade_callable
from batho_plugin.rule_telemetry import (
    _plugin_display_name,
    _record_rule_error,
)
from batho_plugin.semantic_edges import (
    _append_semantic_relations,
    _derive_semantic_relations,
)
from batho_plugin.semantic_overlay import apply_semantic_overlay

from batho.core.schemas import Entity, Relationship
from batho.utils.logging import get_logger

if TYPE_CHECKING:
    from batho.modules.graph.builder.protocol import GraphBackend

_LOGGER = get_logger(__name__, component="bsg_rules")


def apply_rule_plugins(
    graph: "GraphBackend",
    root_path: Path,
    rules_config: dict[str, Any] | None,
    logger: Any | None = None,
    profile: bool = False,
    trace: bool = False,
    bidirectional_only: bool = False,
) -> dict[str, Any]:
    """Apply configured BSG rules in-place and return execution stats.

    Args:
        graph: "GraphBackend" to annotate.
        root_path: Repository root; used for relative path matching and artifacts.
        rules_config: The `rules` block from batho.yaml (or equivalent dict).
        logger: Optional structured logger.
        profile: When True, collect per-rule match/apply timing metrics in memory.
        trace: When True, the returned summary includes a `trace_log` entry per
            entity/rule with match outcomes and actions.
        bidirectional_only: When True, only run bidirectional flow plugins.
    """

    log = logger or _LOGGER
    loader = facade_callable("load_effective_rules", load_effective_rules)
    rules, load_stats = loader(
        rules_config=rules_config, root_path=root_path, logger=log
    )

    # Filter rules if bidirectional_only is True
    if bidirectional_only:
        rules = [r for r in rules if r.bidirectional]

    if not load_stats.get("enabled", False):
        return {
            **load_stats,
            "entities_updated": 0,
            "rules_applied": 0,
            "rule_hits": {},
        }

    overlay = facade_callable("apply_semantic_overlay", apply_semantic_overlay)
    semantic_stats = overlay(graph=graph, root_path=root_path, logger=log)
    apply_actions = facade_callable("_apply_rule_actions", _apply_rule_actions)
    semantic_tags_added = int(semantic_stats.get("semantic_tags_added", 0))
    semantic_edges_added = int(semantic_stats.get("semantic_edges_added", 0))

    # Canonical execution order on every path: (priority desc, rule_id asc).
    rules = _sort_rules_canonical(rules)
    outbound: dict[str, list[Any]] = {}
    inbound: dict[str, list[Any]] = {}
    for relation in graph.relationships:
        outbound.setdefault(relation.source_id, []).append(relation)
        inbound.setdefault(relation.target_id, []).append(relation)

    rule_hits: dict[str, int] = {rule.rule_id: 0 for rule in rules}
    rule_timings_ns: dict[str, int] = {rule.rule_id: 0 for rule in rules}
    rule_match_calls: dict[str, int] = {rule.rule_id: 0 for rule in rules}
    rule_when_skipped: dict[str, int] = {rule.rule_id: 0 for rule in rules}
    updated_entities = 0

    # File content cache to avoid repeated I/O for content_patterns matching
    file_content_cache: dict[str, str] = {}
    # Compiled regex cache shared across rule evaluations
    regex_cache: dict[tuple[str, bool], re.Pattern[str]] = {}
    trace_log: list[dict[str, Any]] = []
    rule_errors: list[dict[str, Any]] = []

    entity_ids = sorted(str(eid) for eid in graph.entities.keys())
    entity_tags_cache: dict[str, set[str]] = {
        eid: _entity_usn_tags(graph.get_entity(eid))
        for eid in entity_ids
        if graph.get_entity(eid) is not None
    }
    owned_keys_by_entity: dict[str, set[str]] = {eid: set() for eid in entity_ids}
    coverage_reports = _build_coverage_reports(
        (
            graph.get_entity(eid)
            for eid in entity_ids
            if graph.get_entity(eid) is not None
        ),
        root_path,
    )

    def get_entity_tags(ent_id: str, ent: Entity) -> set[str]:
        if ent_id not in entity_tags_cache:
            entity_tags_cache[ent_id] = _entity_usn_tags(ent)
        return set(entity_tags_cache[ent_id])

    overall_start_ns = time.perf_counter_ns()

    # Two-phase per rule (ARCH-SDK-007): evaluate every canonically ordered
    # entity against the committed state snapshot, stage metadata/tag writes,
    # then commit the rule's writes before the next rule evaluates. No rule
    # observes another rule's uncommitted writes; entity insertion order can
    # never affect outcomes. Per-entity/per-rule isolation is preserved: one
    # failing entity/rule records an error and keeps the rest of the pass.
    for rule in rules:
        staged: list[tuple[str, dict[str, Any], set[str], set[str]]] = []
        for entity_id in entity_ids:
            entity = graph.get_entity(entity_id)
            if entity is None:
                continue
            entity_type_lower = str(entity.type).lower()
            if (
                rule.match.entity_types
                and "*" not in rule.match._entity_types_set
                and entity_type_lower not in rule.match._entity_types_set
            ):
                continue
            rel_file_path = _to_relative_posix(entity.file, root_path)
            rel_file_path_lower = rel_file_path.lower()
            entity_name_lower = entity.name.lower()

            match_start_ns = time.perf_counter_ns() if profile else 0
            rule_match_calls[rule.rule_id] += 1
            first_regex_match: list[Any] = []
            match_exc: Exception | None = None
            matched = False
            try:
                matched = _matches_rule(
                    rule=rule,
                    entity_id=entity_id,
                    entity=entity,
                    rel_file_path=rel_file_path,
                    graph=graph,
                    outbound=outbound,
                    inbound=inbound,
                    file_content_cache=file_content_cache,
                    regex_cache=regex_cache,
                    entity_type_lower=entity_type_lower,
                    entity_name_lower=entity_name_lower,
                    rel_file_path_lower=rel_file_path_lower,
                    entity_tags=set(entity_tags_cache.get(entity_id, set())),
                    get_entity_tags_fn=get_entity_tags,
                    root_path=root_path,
                    regex_match_out=first_regex_match,
                    capabilities=FULL_GRAPH_MATCH_CAPABILITIES,
                )
            except Exception as exc:
                match_exc = exc
            finally:
                if profile:
                    rule_timings_ns[rule.rule_id] += (
                        time.perf_counter_ns() - match_start_ns
                    )
            if match_exc is not None:
                rule_errors.append(
                    _record_rule_error(
                        rule,
                        entity_id=entity_id,
                        rel_file_path=rel_file_path,
                        exc=match_exc,
                        logger=log,
                    )
                )
                continue

            if not matched:
                if trace:
                    trace_log.append(
                        {
                            "entity_id": entity_id,
                            "entity_name": entity.name,
                            "file": rel_file_path,
                            "rule_id": rule.rule_id,
                            "rule": rule.name,
                            "rule_name": rule.name,
                            "plugin": rule.plugin,
                            "matched": False,
                        }
                    )
                continue

            if not _matches_when_clause(entity, rule.actions.when):
                rule_when_skipped[rule.rule_id] += 1
                if trace:
                    trace_log.append(
                        {
                            "entity_id": entity_id,
                            "entity_name": entity.name,
                            "file": rel_file_path,
                            "rule_id": rule.rule_id,
                            "rule": rule.name,
                            "rule_name": rule.name,
                            "plugin": rule.plugin,
                            "matched": True,
                            "when_skipped": True,
                        }
                    )
                continue

            metadata = dict(entity.metadata or {})
            local_owned = set(owned_keys_by_entity.get(entity_id, set()))
            state = _RuleApplyState(
                {entity_id: set(entity_tags_cache.get(entity_id, set()))},
                owned_keys=local_owned,
                coverage_reports=coverage_reports,
            )
            try:
                action_changed, new_tags = apply_actions(
                    rule,
                    entity,
                    rel_file_path,
                    metadata,
                    state,
                    first_regex_match[0] if first_regex_match else None,
                )
            except Exception as exc:
                rule_errors.append(
                    _record_rule_error(
                        rule,
                        entity_id=entity_id,
                        rel_file_path=rel_file_path,
                        exc=exc,
                        logger=log,
                    )
                )
                continue

            existing_rules = metadata.get("bsg.rules")
            existing_list = existing_rules if isinstance(existing_rules, list) else []
            if rule.rule_id not in existing_list:
                metadata["bsg.rules"] = sorted(
                    {str(item) for item in existing_list} | {rule.rule_id}
                )
                action_changed = True

            staged.append((entity_id, metadata, local_owned, set(new_tags)))
            rule_hits[rule.rule_id] += 1
            if trace:
                trace_log.append(
                    {
                        "entity_id": entity_id,
                        "entity_name": entity.name,
                        "file": rel_file_path,
                        "rule_id": rule.rule_id,
                        "rule": rule.name,
                        "rule_name": rule.name,
                        "plugin": rule.plugin,
                        "matched": True,
                        "when_skipped": False,
                    }
                )

        for entity_id, metadata, local_owned, new_tags in staged:
            entity = graph.get_entity(entity_id)
            if entity is None:
                continue
            owned_keys_by_entity.setdefault(entity_id, set()).update(local_owned)
            entity_tags_cache[entity_id] = set(new_tags)
            if metadata != (entity.metadata or {}):
                graph.update_entity(
                    entity_id, entity.model_copy(update={"metadata": metadata})
                )
                updated_entities += 1

    if rule_errors and bool((rules_config or {}).get("fail_on_rule_error", False)):
        raise RuleApplicationError(rule_errors)

    applied_count = sum(1 for count in rule_hits.values() if count > 0)
    plugin_hits: dict[str, int] = {}
    for rule in rules:
        hit_count = int(rule_hits.get(rule.rule_id, 0))
        if hit_count <= 0:
            continue
        plugin_hits[rule.plugin] = int(plugin_hits.get(rule.plugin, 0)) + hit_count

    interception_totals: dict[str, int] = {}
    for plugin_id, hit_count in sorted(plugin_hits.items()):
        if hit_count > 0:
            interception_totals[plugin_id] = hit_count

    # Build per-plugin rule_details with severity for J10 override compliance.
    # Maps plugin_id -> list of {rule, severity, hits} for rules with hits > 0.
    plugin_rule_details: dict[str, list[dict[str, Any]]] = {}
    for rule in rules:
        hit_count = int(rule_hits.get(rule.rule_id, 0))
        if hit_count <= 0:
            continue
        plugin_rule_details.setdefault(rule.plugin, []).append(
            {
                "rule_id": rule.rule_id,
                "rule": rule.name,
                "severity": rule.severity,
                "hits": hit_count,
            }
        )

    security_audit = {
        "schema_version": "interception-stats.v1",
        "plugins": {
            plugin_id: {
                "plugin_id": plugin_id,
                "name": _plugin_display_name(plugin_id),
                "interceptions": hit_count,
                "rule_details": plugin_rule_details.get(plugin_id, []),
            }
            for plugin_id, hit_count in interception_totals.items()
        },
    }

    # T04 postpass: re-derive annotation edges AFTER the rule loop — the
    # pre-loop overlay ran before rules stamped their tags/metadata, so on
    # the plugins-apply path bsg.edge_hints / bsg.semantic_family / TESTED_BY
    # edges would never materialize from freshly-stamped tags. `seen` is
    # rebuilt from current graph state, making the second pass idempotent.
    semantic_relations = _derive_semantic_relations(graph)
    semantic_edges_added += _append_semantic_relations(
        graph=graph, relations=semantic_relations
    )

    overall_elapsed_ns = time.perf_counter_ns() - overall_start_ns

    summary = {
        **load_stats,
        "entities_updated": updated_entities,
        "rules_applied": applied_count,
        "semantic_tags_added": semantic_tags_added,
        "semantic_edges_added": semantic_edges_added,
        "plugin_hits": {
            name: count for name, count in sorted(plugin_hits.items()) if count > 0
        },
        "rule_hits": {
            name: count for name, count in sorted(rule_hits.items()) if count > 0
        },
        "rule_when_skipped": {
            name: count
            for name, count in sorted(rule_when_skipped.items())
            if count > 0
        },
        "interception_totals": {
            name: count for name, count in sorted(interception_totals.items())
        },
        "interception_stats_path": None,
        "security_audit": security_audit,
        "rule_errors": rule_errors,
    }

    if profile:
        rule_perf = {}
        for rule in rules:
            hits = int(rule_hits.get(rule.rule_id, 0))
            match_calls = int(rule_match_calls.get(rule.rule_id, 0))
            total_ns = int(rule_timings_ns.get(rule.rule_id, 0))
            when_skipped = int(rule_when_skipped.get(rule.rule_id, 0))
            rule_perf[rule.rule_id] = {
                "plugin": rule.plugin,
                "priority": rule.priority,
                "hits": hits,
                "match_calls": match_calls,
                "when_skipped": when_skipped,
                "total_ns": total_ns,
                "avg_ns": int(total_ns / match_calls) if match_calls else 0,
            }

        perf_payload = {
            "schema_version": "bsg-perf.v1",
            "total_elapsed_ns": int(overall_elapsed_ns),
            "entities_scanned": len(graph.entities),
            "rule_count": len(rules),
            "rules": dict(sorted(rule_perf.items())),
        }
        summary["perf_stats_path"] = None
        summary["rule_perf"] = perf_payload

    if trace:
        summary["trace_log"] = trace_log

    log.info(
        "bsg_rules_applied",
        rules_loaded=summary.get("rules_loaded", 0),
        rules_applied=summary["rules_applied"],
        entities_updated=summary["entities_updated"],
        cache_hit=summary.get("cache_hit", False),
    )

    return summary


def apply_bsg_rules_to_entities(
    entities: list[Entity],
    relationships: list[Relationship],
    rules: list[RuleDefinition],
    root_path: str,
    file_path: str,
    fail_on_rule_error: bool = False,
    perf_out: dict[str, dict[str, int]] | None = None,
) -> tuple[list[Entity], dict[str, Any]]:
    """Apply non-bidirectional BSG rules to a single file's entities.

    Skips rules with bidirectional=True (those need full graph topology).
    Returns the updated entities list with BSG metadata applied, plus a
    per-file security_audit fragment. Per-plugin audit detail is always
    collected from the hit counters computed during application.

    When ``perf_out`` is a dict, per-rule match-call counts and total
    evaluation nanoseconds are accumulated into it
    (``{rule_id: {"match_calls": int, "total_ns": int}}``) — the extraction
    workers forward this through ``local_hits`` so the orchestrator can
    persist real `rule_perf` telemetry.
    """
    if not entities or not rules:
        return entities, {}

    root = Path(root_path)
    rel_file_path = _to_relative_posix(file_path, root)
    rel_file_path_lower = rel_file_path.lower()

    # Filter to non-bidirectional rules only, then force canonical order.
    applicable_rules = _sort_rules_canonical([r for r in rules if not r.bidirectional])
    if not applicable_rules:
        return entities, {}

    # Pre-compute file content for content_patterns matching
    file_content_cache: dict[str, str] = {}
    regex_cache: dict[tuple[str, bool], re.Pattern[str]] = {}
    apply_actions = facade_callable("_apply_rule_actions", _apply_rule_actions)

    # Rules pre-filter by entity type cache
    rules_by_type_cache: dict[str, list[RuleDefinition]] = {}

    def get_rules_for_type(ent_type_lower: str) -> list[RuleDefinition]:
        if ent_type_lower not in rules_by_type_cache:
            rules_by_type_cache[ent_type_lower] = [
                r
                for r in applicable_rules
                if _entity_type_matches(r.match, ent_type_lower)
            ]
        return rules_by_type_cache[ent_type_lower]

    coverage_reports = _build_coverage_reports(entities, root)

    updated_entities = []
    file_security_audit: dict[str, Any] = {
        "schema_version": "interception-stats.v1",
        "plugins": {},
    }
    plugin_hits: dict[str, int] = {}
    file_rule_hits: dict[str, int] = {}  # rule_id -> hit count (per-file)
    rule_errors: list[dict[str, Any]] = []

    for entity in entities:
        entity_id = entity.id
        ent_type_lower = str(entity.type).lower()
        entity_name_lower = entity.name.lower()

        metadata = dict(entity.metadata or {})
        matched_rules: list[str] = []
        changed = False
        owned_keys: set[str] = set()

        entity_rules = get_rules_for_type(ent_type_lower)
        entity_tags = set(_entity_usn_tags(entity))

        for rule in entity_rules:
            _rule_t0 = time.perf_counter_ns() if perf_out is not None else 0
            try:
                first_regex_match: list[Any] = []
                matched = _matches_rule(
                    rule,
                    entity_id,
                    entity,
                    rel_file_path,
                    file_content_cache=file_content_cache,
                    regex_cache=regex_cache,
                    entity_type_lower=ent_type_lower,
                    entity_name_lower=entity_name_lower,
                    rel_file_path_lower=rel_file_path_lower,
                    entity_tags=set(entity_tags),
                    root_path=root,
                    regex_match_out=first_regex_match,
                    capabilities=PER_FILE_MATCH_CAPABILITIES,
                )
                if not matched:
                    continue
                if not _matches_when_clause(entity, rule.actions.when):
                    continue

                rule_metadata = dict(metadata)
                rule_state = _RuleApplyState(
                    {entity_id: set(entity_tags)},
                    owned_keys=set(owned_keys),
                    coverage_reports=coverage_reports,
                )
                action_changed, new_tags = apply_actions(
                    rule,
                    entity,
                    rel_file_path,
                    rule_metadata,
                    rule_state,
                    first_regex_match[0] if first_regex_match else None,
                )
            except Exception as exc:
                rule_errors.append(
                    _record_rule_error(
                        rule,
                        entity_id=entity_id,
                        rel_file_path=rel_file_path,
                        exc=exc,
                    )
                )
                continue
            finally:
                if perf_out is not None:
                    pr = perf_out.setdefault(
                        rule.rule_id, {"match_calls": 0, "total_ns": 0}
                    )
                    pr["match_calls"] += 1
                    pr["total_ns"] += time.perf_counter_ns() - _rule_t0

            metadata = rule_metadata
            owned_keys.update(rule_state.owned_keys or set())
            entity_tags = set(new_tags)

            matched_rules.append(rule.rule_id)
            plugin_hits[rule.plugin] = plugin_hits.get(rule.plugin, 0) + 1
            file_rule_hits[rule.rule_id] = file_rule_hits.get(rule.rule_id, 0) + 1
            if action_changed:
                changed = True

        if matched_rules:
            existing_rules = metadata.get("bsg.rules")
            existing_list = existing_rules if isinstance(existing_rules, list) else []
            combined = sorted(set(existing_list) | set(matched_rules))
            if existing_rules != combined:
                metadata["bsg.rules"] = combined
                changed = True

        if changed:
            updated_entities.append(entity.model_copy(update={"metadata": metadata}))
        else:
            updated_entities.append(entity)

    # Build per-file security_audit fragment from the already-computed hit
    # counters (no extra config gate: production callers always get detail).
    rule_severity_map = {r.rule_id: r.severity for r in rules}
    rule_plugin_map = {r.rule_id: r.plugin for r in rules}
    rule_name_map = {r.rule_id: r.name for r in rules}
    for plugin_id, hits in plugin_hits.items():
        if hits > 0:
            details = [
                {
                    "rule_id": rule_id,
                    "rule": rule_name_map.get(rule_id, rule_id),
                    "severity": rule_severity_map.get(rule_id, "unknown"),
                    "hits": count,
                }
                for rule_id, count in sorted(file_rule_hits.items())
                if count > 0 and rule_plugin_map.get(rule_id) == plugin_id
            ]
            file_security_audit["plugins"][plugin_id] = {
                "plugin_id": plugin_id,
                "name": _plugin_display_name(plugin_id),
                "interceptions": hits,
                "rule_details": details,
            }
    if rule_errors:
        file_security_audit["rule_errors"] = rule_errors
        if fail_on_rule_error:
            raise RuleApplicationError(rule_errors)

    return updated_entities, file_security_audit
