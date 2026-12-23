"""batho_plugin/rule_compile.py — plugin normalization, compilation and
serialization.

Canonicalizes raw v2 plugin documents, compiles normalized rule dicts into
immutable ``RuleDefinition`` objects (validating capture references and
regex safety), and serializes rules back to cache/document dicts.
"""

from __future__ import annotations

from typing import Any

from batho_plugin.rule_actions import _validate_capture_references
from batho_plugin.rule_discovery import _normalize_edge_name
from batho_plugin.rule_models import (
    _SCHEMA_VERSION,
    ASTEdgeMatcher,
    MetadataCondition,
    RegexMatcher,
    RuleActions,
    RuleDefinition,
    RuleMatch,
    WhenClause,
    _RuleValidationError,
    _validate_metadata_condition,
)
from batho_plugin.rule_regex import _is_safe_regex


def _as_str_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"'{field_name}' must be a list")

    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError(f"'{field_name}' entries must be strings")
        text = item.strip()
        if text:
            result.append(text)
    return result


def _as_dict(value: Any, field_name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"'{field_name}' must be a mapping")
    return dict(value)


def _normalize_edge_matcher(raw_matcher: Any) -> dict[str, Any]:
    if isinstance(raw_matcher, str):
        raw_matcher = {"edge": raw_matcher}

    if not isinstance(raw_matcher, dict):
        raise ValueError("ast edge matcher must be a mapping")

    edge = raw_matcher.get("edge")
    if not isinstance(edge, str) or not edge.strip():
        raise ValueError("ast edge matcher requires an 'edge' string")

    direction = raw_matcher.get("direction", "either")
    if not isinstance(direction, str):
        raise ValueError("ast edge matcher direction must be a string")

    min_count = raw_matcher.get("min_count", 1)
    if not isinstance(min_count, int) or min_count < 1:
        raise ValueError("ast edge matcher min_count must be an integer >= 1")

    normalized: dict[str, Any] = {
        "edge": _normalize_edge_name(edge),
        "direction": direction,
        "target_entity_types": _as_str_list(
            raw_matcher.get("target_entity_types"), "target_entity_types"
        ),
        "target_usn_tags_any": _as_str_list(
            raw_matcher.get("target_usn_tags_any"), "target_usn_tags_any"
        ),
        "target_name_patterns": _as_str_list(
            raw_matcher.get("target_name_patterns"), "target_name_patterns"
        ),
        "min_count": min_count,
    }

    target_metadata_equals = raw_matcher.get("target_metadata_equals")
    if target_metadata_equals is not None:
        if not isinstance(target_metadata_equals, dict):
            raise ValueError("target_metadata_equals must be a mapping")
        normalized["target_metadata_equals"] = dict(target_metadata_equals)

    return normalized


def _normalize_ast_edges(raw_ast_edges: Any) -> dict[str, list[dict[str, Any]]]:
    if raw_ast_edges is None:
        return {"any": [], "all": []}

    if isinstance(raw_ast_edges, list):
        any_edges = raw_ast_edges
        all_edges: list[Any] = []
    elif isinstance(raw_ast_edges, dict):
        any_edges = raw_ast_edges.get("any") or []
        all_edges = raw_ast_edges.get("all") or []
    else:
        raise ValueError("'ast_edges' must be a list or mapping")

    if not isinstance(any_edges, list) or not isinstance(all_edges, list):
        raise ValueError("'ast_edges.any' and 'ast_edges.all' must be lists")

    return {
        "any": [_normalize_edge_matcher(item) for item in any_edges],
        "all": [_normalize_edge_matcher(item) for item in all_edges],
    }


def _normalize_regex_matchers(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("'regex_patterns' must be a list")

    normalized: list[dict[str, Any]] = []
    allowed_targets = {"name", "file_path", "signature", "metadata"}
    for item in raw:
        if isinstance(item, str):
            item = {"pattern": item}
        if not isinstance(item, dict):
            raise ValueError("each regex_patterns entry must be a mapping or string")
        pattern = item.get("pattern")
        if not isinstance(pattern, str) or not pattern.strip():
            raise ValueError("regex_patterns entry requires a non-empty 'pattern'")
        target = str(item.get("target", "name")).strip() or "name"
        if target not in allowed_targets:
            raise ValueError(
                f"regex_patterns.target must be one of {sorted(allowed_targets)}"
            )
        metadata_key = item.get("metadata_key")
        if target == "metadata" and (
            not isinstance(metadata_key, str) or not metadata_key.strip()
        ):
            raise ValueError(
                "regex_patterns with target='metadata' require a 'metadata_key'"
            )
        case_insensitive = bool(item.get("case_insensitive", True))
        entry: dict[str, Any] = {
            "pattern": pattern,
            "target": target,
            "case_insensitive": case_insensitive,
        }
        if isinstance(metadata_key, str) and metadata_key.strip():
            entry["metadata_key"] = metadata_key.strip()
        normalized.append(entry)
    return normalized


def _normalize_matchers(raw_matchers: Any) -> dict[str, Any]:
    if raw_matchers is None:
        raw_matchers = {}
    if not isinstance(raw_matchers, dict):
        raise ValueError("'matchers' must be a mapping")

    result: dict[str, Any] = {
        "entity_types": _as_str_list(raw_matchers.get("entity_types"), "entity_types"),
        "name_patterns": _as_str_list(
            raw_matchers.get("name_patterns"), "name_patterns"
        ),
        "file_patterns": _as_str_list(
            raw_matchers.get("file_patterns"), "file_patterns"
        ),
        "content_patterns": _as_str_list(
            raw_matchers.get("content_patterns"), "content_patterns"
        ),
        "usn_tags_any": _as_str_list(raw_matchers.get("usn_tags_any"), "usn_tags_any"),
        "metadata_conditions": raw_matchers.get(
            "metadata_conditions", []
        ),  # Keep as list for schema validation
        "ast_edges": _normalize_ast_edges(raw_matchers.get("ast_edges")),
    }

    # Only include regex_patterns when explicitly declared so the normalised
    # document stays minimal for plugins that don't use them.
    if raw_matchers.get("regex_patterns") is not None:
        result["regex_patterns"] = _normalize_regex_matchers(
            raw_matchers.get("regex_patterns")
        )

    # Bidirectional matchers (v2 only)
    if raw_matchers.get("gap_entity_types") is not None:
        result["gap_entity_types"] = _as_str_list(
            raw_matchers.get("gap_entity_types"), "gap_entity_types"
        )
    if raw_matchers.get("has_raw_content") is not None:
        result["has_raw_content"] = raw_matchers.get("has_raw_content")
    if raw_matchers.get("has_coverage_gap") is not None:
        result["has_coverage_gap"] = raw_matchers.get("has_coverage_gap")
    if raw_matchers.get("byte_range_start") is not None:
        result["byte_range_start"] = raw_matchers.get("byte_range_start")
    if raw_matchers.get("byte_range_end") is not None:
        result["byte_range_end"] = raw_matchers.get("byte_range_end")
    if raw_matchers.get("content_hash_pattern") is not None:
        result["content_hash_pattern"] = raw_matchers.get("content_hash_pattern")

    return result


def _normalize_when_clause(raw: Any) -> dict[str, Any]:
    """Normalize an `actions.when` block into schema-compatible dict form."""

    if raw is None:
        return {"all": [], "any": []}
    if not isinstance(raw, dict):
        raise ValueError("'actions.when' must be a mapping")

    all_list = raw.get("all") or []
    any_list = raw.get("any") or []
    if not isinstance(all_list, list) or not isinstance(any_list, list):
        raise ValueError("'actions.when.all' and 'actions.when.any' must be lists")

    def _coerce(conditions: list[Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for cond in conditions:
            if not isinstance(cond, dict):
                raise ValueError("actions.when conditions must be mappings")
            out.append(dict(cond))
        return out

    return {
        "all": _coerce(all_list),
        "any": _coerce(any_list),
    }


def _normalize_actions(raw_actions: Any) -> dict[str, Any]:
    if raw_actions is None:
        raw_actions = {}
    if not isinstance(raw_actions, dict):
        raise ValueError("'actions' must be a mapping")

    metadata = raw_actions.get("metadata")
    set_metadata = raw_actions.get("set_metadata")
    if metadata is not None and not isinstance(metadata, dict):
        raise ValueError("'actions.metadata' must be a mapping")
    if set_metadata is not None and not isinstance(set_metadata, dict):
        raise ValueError("'actions.set_metadata' must be a mapping")
    merged_metadata: dict[str, Any] = {}
    if isinstance(set_metadata, dict):
        merged_metadata.update(set_metadata)
    if isinstance(metadata, dict):
        merged_metadata.update(metadata)

    result: dict[str, Any] = {
        "metadata": merged_metadata,
        "add_usn_tags": _as_str_list(raw_actions.get("add_usn_tags"), "add_usn_tags"),
        "derive_scope_tier": bool(raw_actions.get("derive_scope_tier", False)),
        "derive_service_tag": bool(raw_actions.get("derive_service_tag", False)),
        # BSG Optimization transformations
        "truncate_docstring": bool(raw_actions.get("truncate_docstring", False)),
        "max_docstring_length": int(raw_actions.get("max_docstring_length", 150)),
        # Detection actions
        "detect_language": _as_dict(
            raw_actions.get("detect_language"), "detect_language"
        ),
        "detect_framework": _as_dict(
            raw_actions.get("detect_framework"), "detect_framework"
        ),
        "detect_package_manager": _as_dict(
            raw_actions.get("detect_package_manager"), "detect_package_manager"
        ),
        "detect_infra": _as_dict(raw_actions.get("detect_infra"), "detect_infra"),
        "assign_category": _as_dict(
            raw_actions.get("assign_category"), "assign_category"
        ),
    }

    # Bidirectional actions (v2 only)
    if raw_actions.get("verify_coverage") is not None:
        result["verify_coverage"] = bool(raw_actions.get("verify_coverage"))
    if raw_actions.get("verify_integrity") is not None:
        result["verify_integrity"] = bool(raw_actions.get("verify_integrity"))
    if raw_actions.get("add_reconstruction_metadata") is not None:
        result["add_reconstruction_metadata"] = dict(
            raw_actions.get("add_reconstruction_metadata")
        )
    if raw_actions.get("flag_for_reconstruction") is not None:
        result["flag_for_reconstruction"] = bool(
            raw_actions.get("flag_for_reconstruction")
        )

    # Preserve the `when` block only when declared so the normalised document
    # stays minimal for plugins that don't use action gates.
    if raw_actions.get("when") is not None:
        result["when"] = _normalize_when_clause(raw_actions.get("when"))

    return result


def _normalize_rule_dict(raw_rule: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw_rule, dict):
        raise ValueError("Rule entries must be mappings")

    normalized = dict(raw_rule)

    # Normalize severity aliases before schema validation so that
    # "warn" -> "warning" and "error"/"critical" -> "block".
    sev_raw = normalized.get("severity")
    if isinstance(sev_raw, str):
        sev_lower = sev_raw.lower().strip()
        if sev_lower in ("warn", "warning"):
            normalized["severity"] = "warning"
        elif sev_lower in ("error", "critical", "block"):
            normalized["severity"] = "block"
        elif sev_lower == "info":
            normalized["severity"] = "info"

    matchers_raw = normalized.get("matchers")
    if matchers_raw is None:
        matchers_raw = normalized.get("match")
    if matchers_raw is None:
        matchers_raw = {}

    for key in (
        "entity_types",
        "name_patterns",
        "file_patterns",
        "content_patterns",
        "usn_tags_any",
        "metadata_conditions",
        "ast_edges",
        "regex_patterns",
        "gap_entity_types",
        "has_raw_content",
        "has_coverage_gap",
        "byte_range_start",
        "byte_range_end",
        "content_hash_pattern",
    ):
        if key in normalized:
            if not isinstance(matchers_raw, dict):
                raise ValueError("'matchers' must be a mapping")
            matchers_raw[key] = normalized[key]

    actions_raw = normalized.get("actions")
    if actions_raw is None:
        actions_raw = {}
    for key in (
        "metadata",
        "set_metadata",
        "add_usn_tags",
        "derive_scope_tier",
        "derive_service_tag",
        "truncate_docstring",
        "max_docstring_length",
        "detect_language",
        "detect_framework",
        "detect_package_manager",
        "detect_infra",
        "assign_category",
        "verify_coverage",
        "verify_integrity",
        "add_reconstruction_metadata",
        "flag_for_reconstruction",
        "when",
    ):
        if key in normalized:
            if not isinstance(actions_raw, dict):
                raise ValueError("'actions' must be a mapping")
            actions_raw[key] = normalized[key]

    rule_name = normalized.get("name") or normalized.get("rule_id")
    if not isinstance(rule_name, str) or not rule_name.strip():
        raise ValueError("Rule requires a non-empty 'name' or 'rule_id'")

    rule_id = normalized.get("rule_id") or rule_name
    if not isinstance(rule_id, str) or not rule_id.strip():
        raise ValueError("Rule requires a non-empty 'rule_id'")

    severity = str(normalized.get("severity", "warning")).lower().strip()
    priority = normalized.get("priority", 0)

    score_raw = normalized.get("score")
    has_score = score_raw is not None
    if has_score:
        try:
            score = int(score_raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Rule '{rule_id}' has invalid 'score': {exc}") from exc
        if score < 0 or score > 1000:
            raise ValueError(
                f"Rule '{rule_id}' score must be between 0 and 1000 (got {score})"
            )
    else:
        score = 0

    tags_raw = normalized.get("tags")
    has_tags = tags_raw is not None
    tags_list = _as_str_list(tags_raw, "tags") if has_tags else []

    result: dict[str, Any] = {
        "rule_id": rule_id.strip(),
        "name": rule_name.strip(),
        "description": str(normalized.get("description", "")),
        "severity": severity,
        "priority": priority,
        "enabled": bool(normalized.get("enabled", True)),
        "matchers": _normalize_matchers(matchers_raw),
        "actions": _normalize_actions(actions_raw),
    }
    if "bidirectional" in normalized:
        result["bidirectional"] = bool(normalized["bidirectional"])
    # Only emit optional fields when they are explicitly declared, so the
    # normalised document mirrors the source plugin faithfully.
    if has_score:
        result["score"] = score
    if has_tags:
        result["tags"] = tags_list
    return result


def _normalize_plugin_document(
    raw_data: Any,
    plugin_id: str,
    fallback_name: str,
) -> dict[str, Any]:
    """Canonicalize a raw-validated v2 plugin document.

    Callers MUST validate the raw payload against bsg-plugin-schema-v2.json
    before invoking this function; missing required keys, unknown keys and
    legacy list/rule-mapping shorthands are rejected at the raw boundary.
    """
    if not isinstance(raw_data, dict):
        raise ValueError(
            "Plugin YAML must be a v2 plugin document mapping with a 'rules' list"
        )
    rules_raw = raw_data.get("rules")
    if not isinstance(rules_raw, list):
        raise ValueError(
            "Plugin YAML must be a v2 plugin document mapping with a 'rules' list"
        )

    normalized_rules: list[dict[str, Any]] = []
    for raw_rule in rules_raw:
        if not isinstance(raw_rule, dict):
            raise ValueError("Rule entries must be mappings")
        normalized_rules.append(_normalize_rule_dict(raw_rule))

    schema_version = str(raw_data.get("schema_version", _SCHEMA_VERSION))
    doc: dict[str, Any] = {
        "schema_version": schema_version,
        "plugin_id": str(raw_data.get("plugin_id", plugin_id)),
        "name": str(raw_data.get("name", fallback_name)),
        "version": str(raw_data.get("version", "1.0.0")),
        "enabled": bool(raw_data.get("enabled", True)),
        "description": str(raw_data.get("description", "")),
        "rules": normalized_rules,
    }
    if "bidirectional" in raw_data:
        doc["bidirectional"] = bool(raw_data["bidirectional"])

    depends_on_raw = raw_data.get("depends_on")
    if depends_on_raw is not None:
        doc["depends_on"] = _as_str_list(depends_on_raw, "depends_on")

    for optional_key in ("class", "state", "state_reason"):
        if optional_key in raw_data:
            doc[optional_key] = raw_data[optional_key]

    return doc


def _metadata_conditions_from_list(raw_list: Any) -> tuple[MetadataCondition, ...]:
    if raw_list is None:
        return ()
    if not isinstance(raw_list, (list, tuple)):
        raise _RuleValidationError("metadata_conditions must be a list")
    conditions: list[MetadataCondition] = []
    for cond in raw_list:
        if not isinstance(cond, dict):
            raise _RuleValidationError("metadata condition must be a mapping")
        key = cond.get("key")
        operator = cond.get("operator", "exists")
        value = cond.get("value")
        _validate_metadata_condition(key, operator, value)
        conditions.append(
            MetadataCondition(
                key=str(key),
                operator=str(operator),
                value=value,
            )
        )
    return tuple(conditions)


def _regex_matcher_from_dict(raw: dict[str, Any]) -> RegexMatcher:
    pattern = str(raw.get("pattern", ""))
    if not _is_safe_regex(pattern):
        raise ValueError(
            f"Dangerous/complex regex pattern rejected to prevent ReDoS: {pattern!r}"
        )
    return RegexMatcher(
        pattern=pattern,
        target=str(raw.get("target", "name") or "name"),
        metadata_key=(
            str(raw.get("metadata_key")).strip()
            if isinstance(raw.get("metadata_key"), str)
            and raw.get("metadata_key").strip()
            else None
        ),
        case_insensitive=bool(raw.get("case_insensitive", True)),
    )


def _regex_matcher_to_dict(matcher: RegexMatcher) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "pattern": matcher.pattern,
        "target": matcher.target,
        "case_insensitive": matcher.case_insensitive,
    }
    if matcher.metadata_key:
        payload["metadata_key"] = matcher.metadata_key
    return payload


def _when_clause_from_dict(raw: Any) -> WhenClause:
    if not isinstance(raw, dict):
        return WhenClause()
    return WhenClause(
        all_=_metadata_conditions_from_list(raw.get("all") or []),
        any_=_metadata_conditions_from_list(raw.get("any") or []),
    )


def _when_clause_to_dict(clause: WhenClause) -> dict[str, list[dict[str, Any]]]:
    return {
        "all": [
            {"key": c.key, "operator": c.operator, "value": c.value}
            for c in clause.all_
        ],
        "any": [
            {"key": c.key, "operator": c.operator, "value": c.value}
            for c in clause.any_
        ],
    }


def _rule_from_plugin_rule(
    plugin_name: str,
    raw_rule: dict[str, Any],
    schema_version: str = _SCHEMA_VERSION,
    plugin_bidirectional: bool = False,
) -> RuleDefinition:
    matchers = raw_rule.get("matchers", {})
    ast_edges = matchers.get("ast_edges", {})

    metadata_conditions = _metadata_conditions_from_list(
        matchers.get("metadata_conditions", [])
    )

    regex_patterns = tuple(
        _regex_matcher_from_dict(item) for item in matchers.get("regex_patterns", [])
    )

    actions_raw = raw_rule.get("actions", {}) or {}

    bidirectional = bool(raw_rule.get("bidirectional", plugin_bidirectional))

    # T36: capture-group templating is validated at load — a metadata value
    # referencing captures must be addressable by the rule's FIRST regex
    # pattern (fail fast at the boundary, never a silent substitution miss
    # at apply time).
    _validate_capture_references(
        str(raw_rule["rule_id"]),
        dict(actions_raw.get("metadata", {})),
        regex_patterns,
    )

    return RuleDefinition(
        rule_id=str(raw_rule["rule_id"]),
        name=str(raw_rule["name"]),
        description=str(raw_rule.get("description", "")),
        severity=str(raw_rule.get("severity", "warning")),
        priority=int(raw_rule.get("priority", 0)),
        enabled=bool(raw_rule.get("enabled", True)),
        plugin=plugin_name,
        score=int(raw_rule.get("score", 0) or 0),
        tags=tuple(str(t) for t in raw_rule.get("tags", []) or []),
        schema_version=schema_version,
        bidirectional=bidirectional,
        match=RuleMatch(
            entity_types=tuple(
                item.lower() for item in matchers.get("entity_types", [])
            ),
            name_patterns=tuple(matchers.get("name_patterns", [])),
            file_patterns=tuple(matchers.get("file_patterns", [])),
            content_patterns=tuple(matchers.get("content_patterns", [])),
            regex_patterns=regex_patterns,
            usn_tags_any=tuple(
                item.lower() for item in matchers.get("usn_tags_any", [])
            ),
            metadata_conditions=metadata_conditions,
            ast_edges_any=tuple(
                _edge_matcher_from_dict(item) for item in ast_edges.get("any", [])
            ),
            ast_edges_all=tuple(
                _edge_matcher_from_dict(item) for item in ast_edges.get("all", [])
            ),
            # Bidirectional matchers (v2)
            gap_entity_types=tuple(matchers.get("gap_entity_types", [])),
            has_raw_content=matchers.get("has_raw_content"),
            has_coverage_gap=matchers.get("has_coverage_gap"),
            byte_range_start=matchers.get("byte_range_start"),
            byte_range_end=matchers.get("byte_range_end"),
            content_hash_pattern=matchers.get("content_hash_pattern"),
        ),
        actions=RuleActions(
            metadata=dict(actions_raw.get("metadata", {})),
            add_usn_tags=tuple(actions_raw.get("add_usn_tags", [])),
            derive_scope_tier=bool(actions_raw.get("derive_scope_tier", False)),
            derive_service_tag=bool(actions_raw.get("derive_service_tag", False)),
            truncate_docstring=bool(actions_raw.get("truncate_docstring", False)),
            max_docstring_length=int(actions_raw.get("max_docstring_length", 150)),
            detect_language=dict(actions_raw.get("detect_language", {})),
            detect_framework=dict(actions_raw.get("detect_framework", {})),
            detect_package_manager=dict(actions_raw.get("detect_package_manager", {})),
            detect_infra=dict(actions_raw.get("detect_infra", {})),
            assign_category=dict(actions_raw.get("assign_category", {})),
            when=_when_clause_from_dict(actions_raw.get("when")),
            # Bidirectional actions (v2)
            verify_coverage=bool(actions_raw.get("verify_coverage", False)),
            verify_integrity=bool(actions_raw.get("verify_integrity", False)),
            add_reconstruction_metadata=dict(
                actions_raw.get("add_reconstruction_metadata", {})
            ),
            flag_for_reconstruction=bool(
                actions_raw.get("flag_for_reconstruction", False)
            ),
        ),
    )


def _edge_matcher_from_dict(raw: dict[str, Any]) -> ASTEdgeMatcher:
    metadata_equals_raw = raw.get("target_metadata_equals")
    metadata_equals: tuple[tuple[str, Any], ...] = ()
    if isinstance(metadata_equals_raw, dict):
        metadata_equals = tuple((str(k), v) for k, v in metadata_equals_raw.items())

    return ASTEdgeMatcher(
        edge=_normalize_edge_name(str(raw.get("edge", ""))),
        direction=str(raw.get("direction", "either")),
        target_entity_types=tuple(
            str(item).lower()
            for item in raw.get("target_entity_types", [])
            if str(item).strip()
        ),
        target_usn_tags_any=tuple(
            str(item).lower()
            for item in raw.get("target_usn_tags_any", [])
            if str(item).strip()
        ),
        target_name_patterns=tuple(
            str(item)
            for item in raw.get("target_name_patterns", [])
            if str(item).strip()
        ),
        target_metadata_equals=metadata_equals,
        min_count=int(raw.get("min_count", 1)),
    )


def _edge_matcher_to_dict(matcher: ASTEdgeMatcher) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "edge": matcher.edge,
        "direction": matcher.direction,
        "target_entity_types": list(matcher.target_entity_types),
        "target_usn_tags_any": list(matcher.target_usn_tags_any),
        "target_name_patterns": list(matcher.target_name_patterns),
        "min_count": matcher.min_count,
    }
    if matcher.target_metadata_equals:
        payload["target_metadata_equals"] = {
            key: value for key, value in matcher.target_metadata_equals
        }
    return payload


def _rule_to_document(rule: RuleDefinition) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "rule_id": rule.rule_id,
        "name": rule.name,
        "description": rule.description,
        "severity": rule.severity,
        "priority": rule.priority,
        "enabled": rule.enabled,
        "bidirectional": rule.bidirectional,
        "matchers": {
            "entity_types": list(rule.match.entity_types),
            "name_patterns": list(rule.match.name_patterns),
            "file_patterns": list(rule.match.file_patterns),
            "content_patterns": list(rule.match.content_patterns),
            "usn_tags_any": list(rule.match.usn_tags_any),
            "metadata_conditions": [
                {"key": c.key, "operator": c.operator, "value": c.value}
                for c in rule.match.metadata_conditions
            ],
            "ast_edges": {
                "any": [
                    _edge_matcher_to_dict(item) for item in rule.match.ast_edges_any
                ],
                "all": [
                    _edge_matcher_to_dict(item) for item in rule.match.ast_edges_all
                ],
            },
        },
        "actions": {
            "metadata": dict(rule.actions.metadata),
            "add_usn_tags": list(rule.actions.add_usn_tags),
            "derive_scope_tier": rule.actions.derive_scope_tier,
            "derive_service_tag": rule.actions.derive_service_tag,
            "truncate_docstring": rule.actions.truncate_docstring,
            "max_docstring_length": rule.actions.max_docstring_length,
            "detect_language": dict(rule.actions.detect_language),
            "detect_framework": dict(rule.actions.detect_framework),
            "detect_package_manager": dict(rule.actions.detect_package_manager),
            "detect_infra": dict(rule.actions.detect_infra),
            "assign_category": dict(rule.actions.assign_category),
        },
    }

    if rule.score:
        doc["score"] = rule.score
    if rule.tags:
        doc["tags"] = list(rule.tags)
    if rule.match.regex_patterns:
        doc["matchers"]["regex_patterns"] = [
            _regex_matcher_to_dict(item) for item in rule.match.regex_patterns
        ]
    if not rule.actions.when.is_empty:
        doc["actions"]["when"] = _when_clause_to_dict(rule.actions.when)
    if rule.actions.verify_coverage:
        doc["actions"]["verify_coverage"] = True
    if rule.actions.verify_integrity:
        doc["actions"]["verify_integrity"] = True
    if rule.actions.add_reconstruction_metadata:
        doc["actions"]["add_reconstruction_metadata"] = dict(
            rule.actions.add_reconstruction_metadata
        )
    if rule.actions.flag_for_reconstruction:
        doc["actions"]["flag_for_reconstruction"] = True

    # Bidirectional matchers (v2) — emit only when non-default
    if rule.match.gap_entity_types:
        doc["matchers"]["gap_entity_types"] = list(rule.match.gap_entity_types)
    if rule.match.has_raw_content is not None:
        doc["matchers"]["has_raw_content"] = rule.match.has_raw_content
    if rule.match.has_coverage_gap is not None:
        doc["matchers"]["has_coverage_gap"] = rule.match.has_coverage_gap
    if rule.match.byte_range_start is not None:
        doc["matchers"]["byte_range_start"] = rule.match.byte_range_start
    if rule.match.byte_range_end is not None:
        doc["matchers"]["byte_range_end"] = rule.match.byte_range_end
    if rule.match.content_hash_pattern is not None:
        doc["matchers"]["content_hash_pattern"] = rule.match.content_hash_pattern

    return doc


def _merge_dict(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_dict(merged[key], value)
        else:
            merged[key] = value
    return merged
