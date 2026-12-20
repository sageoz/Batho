"""batho_plugin/rule_engine.py — public facade for the Tier-3 rule engine.

The former monolithic rule-engine module is decomposed into cohesive
modules (models, schema validation, discovery, compilation, matching,
action application, semantic overlay, telemetry and apply orchestration).
This module preserves the historical export surface by re-exporting every
public and internal helper name used across the engine, CLI, MCP and tests.

Runtime identity is the stable ``rule_id``: registration, disable/override
selection, provenance (``bsg.rules``), hit counters, telemetry and conflict
diagnostics key on ``rule_id``; ``name`` is display-only. Rules execute in
canonical order ``(priority desc, rule_id asc)`` with first-writer-wins scalar
metadata ownership; full-graph application is two-phase per rule so a rule
never observes another rule's uncommitted writes.
"""

from __future__ import annotations

from batho.core.schemas import (
    ANNOTATION_RELATIONS,
    Entity,
    EntityType,
    Relationship,
    RelationshipType,
    entity_is_quarantined,
)
from batho.utils.logging import get_logger

from batho_plugin.rule_actions import (
    _CAPTURE_REF_BODY_RE,
    _CAPTURE_REF_NAME_RE,
    _CaptureReferenceError,
    _RuleApplyState,
    _apply_rule_actions,
    _build_coverage_reports,
    _capture_group_text,
    _derive_scope_tier,
    _derive_service_tag,
    _substitute_capture_refs,
    _validate_capture_references,
    _validate_group_ref,
    _validate_value_captures,
    _verify_entity_coverage,
    _verify_entity_integrity,
)
from batho_plugin.rule_apply import (
    apply_bsg_rules_to_entities,
    apply_rule_plugins,
)
from batho_plugin.rule_cache import (
    _compute_source_hashes,
    _hash_bytes,
    _hash_file,
    _load_rules_from_cache,
    _read_cache,
    _rules_cache_path,
    _rules_config_fingerprint,
    _write_cache,
)
from batho_plugin.rule_compile import (
    _as_dict,
    _as_str_list,
    _edge_matcher_from_dict,
    _edge_matcher_to_dict,
    _merge_dict,
    _metadata_conditions_from_list,
    _normalize_actions,
    _normalize_ast_edges,
    _normalize_edge_matcher,
    _normalize_matchers,
    _normalize_plugin_document,
    _normalize_regex_matchers,
    _normalize_rule_dict,
    _normalize_when_clause,
    _regex_matcher_from_dict,
    _regex_matcher_to_dict,
    _rule_from_plugin_rule,
    _rule_to_document,
    _when_clause_from_dict,
    _when_clause_to_dict,
)
from batho_plugin.rule_conflicts import (
    _detect_rule_conflicts,
    _rule_match_overlap,
)
from batho_plugin.rule_discovery import (
    _DEPRECATED_ALIAS_WARNED,
    _EDGE_ALIASES,
    _GENERATED_MARKER_KEY,
    _PLUGIN_ALIASES,
    _agent_plugins_dir_for,
    _alias_or_warn,
    _detect_dependency_issues,
    _discover_packaged_plugins,
    _edge_alias,
    _effective_custom_rules_dir,
    _normalize_edge_name,
    _packaged_plugin_is_generated,
    _plugin_alias,
    _plugin_file_state,
    _read_yaml_with_text,
    _resolve_custom_rules_path,
    _rule_ids_by_plugin_file,
    _sdk_core_dir,
    _topological_plugin_order,
    effective_rules_config,
    list_builtin_plugins,
)
from batho_plugin.rule_loader import (
    load_effective_rules,
    rules_fingerprint_for_config,
)
from batho_plugin.rule_match import (
    FULL_GRAPH_MATCH_CAPABILITIES,
    PER_FILE_MATCH_CAPABILITIES,
    MatchCapabilities,
    _count_edge_matches,
    _entity_type_matches,
    _entity_usn_tags,
    _evaluate_metadata_condition,
    _has_bidirectional_matcher,
    _matches_ast_edges,
    _matches_content_patterns,
    _matches_metadata_conditions,
    _matches_regex_patterns,
    _matches_rule,
    _matches_when_clause,
    _pattern_matches,
    _pattern_matches_lower,
    _target_matches_filters,
    _to_relative_posix,
)
from batho_plugin.rule_models import (
    ASTEdgeMatcher,
    MetadataCondition,
    RegexMatcher,
    RuleActions,
    RuleApplicationError,
    RuleDefinition,
    RuleMatch,
    WhenClause,
    _CACHE_FILENAME,
    _CACHE_SCHEMA_VERSION,
    _CONTAINS_METADATA_OPERATORS,
    _LENGTH_METADATA_OPERATORS,
    _RuleValidationError,
    _SCHEMA_VERSION,
    _SET_MEMBERSHIP_METADATA_OPERATORS,
    _VALID_METADATA_OPERATORS,
    _register_rule,
    _sort_rules_canonical,
    _validate_metadata_condition,
    rule_sort_key,
)
from batho_plugin.rule_overrides import (
    _apply_rule_overrides,
    _plugin_matches,
)
from batho_plugin.rule_regex import (
    _is_safe_regex,
    _split_alternatives,
)
from batho_plugin.rule_schema import (
    _PLUGIN_SCHEMA_CACHE,
    _PLUGIN_VALIDATORS,
    _PLUGIN_VALIDATOR_LOCK,
    _detect_plugin_schema_version,
    _engine_compression_dir,
    _find_line_hint,
    _get_plugin_validator,
    _json_pointer,
    _load_plugin_document_raw,
    _make_error_handler,
    _plugins_root,
    _schema_path,
    _schema_v1_path,
    _validate_plugin_document,
    validate_plugin_content,
    validate_plugin_file,
)
from batho_plugin.rule_telemetry import (
    _plugin_display_name,
    _record_rule_error,
    build_rule_telemetry,
    rule_referenced_metadata_keys,
)
from batho_plugin.semantic_edges import (
    _EDGE_DERIVATIONS,
    _EDGE_HINT_CONFIDENCE,
    _EDGE_HINT_MAX_PER_SOURCE,
    _EdgeDerivation,
    _FAMILY_EDGE_MAX_DEGREE,
    _FAMILY_IMPLICIT_CONFIDENCE,
    _FAMILY_MAX_GROUP,
    _FAMILY_TAG_CONFIDENCE,
    _HINT_TARGET_MAX,
    _RATIONALE_RESIDUAL_CONFIDENCE,
    _RATIONALE_RESIDUAL_TARGET_TYPES,
    _TESTED_BY_CONFIDENCE,
    _TESTED_BY_NAME_ONLY_CONFIDENCE,
    _append_semantic_relations,
    _derive_semantic_relations,
    _derive_tag_driven_relations,
    _file_stem_lower,
    _looks_like_cleanup_target,
    _rationale_residual_target,
    _relationship_sort_key,
    _relationship_type_name,
    _resolve_hint_targets,
    _test_name_bases,
)
from batho_plugin.semantic_overlay import apply_semantic_overlay
from batho_plugin.semantic_tags import (
    _API_HINT_TOKENS,
    _AUTH_HINT_TOKENS,
    _CLEANUP_HINT_TOKENS,
    _DB_HINT_TOKENS,
    _ENV_HINT_TOKENS,
    _EXCEPTION_HINT_TOKENS,
    _INFRA_FILE_SUFFIXES,
    _INFRA_PATH_HINT_TOKENS,
    _KEY_TOKEN_STOPWORDS,
    _LOOP_HINT_TOKENS,
    _ORM_HINT_TOKENS,
    _RE_CAMEL_BOUNDARY,
    _RE_NON_ALNUM,
    _REFERENCED_IN_GENERIC_TOKENS,
    _RESOURCE_HINT_TOKENS,
    _apply_semantic_usn_tags,
    _infer_semantic_tags,
    _path_has_hint_tokens,
    _path_token_set,
    _semantic_key_tokens,
    _semantic_tokens_for_entity,
    _tokenize_identifier,
)

_LOGGER = get_logger(__name__, component="bsg_rules")
