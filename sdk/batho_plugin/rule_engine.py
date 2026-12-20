"""batho_plugin/rule_engine.py — Rule plugins for Batho Structured Graph (BSG).

Moved from ``batho/modules/compression/rules.py`` (T05).

Runtime identity is the stable ``rule_id``: registration, disable/override
selection, provenance (``bsg.rules``), hit counters, telemetry and conflict
diagnostics key on ``rule_id``; ``name`` is display-only. Rules execute in
canonical order ``(priority desc, rule_id asc)`` with first-writer-wins scalar
metadata ownership; full-graph application is two-phase per rule so a rule
never observes another rule's uncommitted writes.

This module is the Tier-3 rule backend inside the
SDK: it is deliberately ENGINE-COUPLED (imports ``batho.core.schemas`` and
resolves engine-owned resources via :func:`_engine_compression_dir`), unlike
the engine-agnostic contract surface (stages/context/api/host/fingerprint).

This module implements a deterministic plugin loader and rule-application
pipeline backed by JSON Schema validation and a local Green Cache.
"""

from __future__ import annotations

import copy
import fnmatch
import hashlib
import json
import math
import re
import threading
import time
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from batho.core.schemas import (
    ANNOTATION_RELATIONS,
    Entity,
    EntityType,
    Relationship,
    RelationshipType,
    entity_is_quarantined,
)

from batho.utils.logging import get_logger
from batho.utils.path_sanitizer import sanitize_path

if TYPE_CHECKING:
    from batho.modules.graph.builder.protocol import GraphBackend


_LOGGER = get_logger(__name__, component="bsg_rules")

# FIX 17: Module-level compiled regex for _tokenize_identifier.
# Compiling once at module load is cheaper than relying on re's bounded LRU
# cache, especially when _tokenize_identifier is called millions of times.
_RE_CAMEL_BOUNDARY = re.compile(r"([a-z0-9])([A-Z])")
_RE_NON_ALNUM = re.compile(r"[^a-zA-Z0-9]+")

# T36: capture-group templating in metadata action values. `{1}`/`{name}`
# reference the rule's FIRST regex pattern's groups; `{{`/`}}` escape
# literal braces. Load-time validation enforces the grammar; the name/body
# split mirrors what _substitute_capture_refs parses at apply time.
_CAPTURE_REF_NAME_RE = re.compile(r"[A-Za-z_]\w*\Z")
_CAPTURE_REF_BODY_RE = re.compile(r"\d+|[A-Za-z_]\w*\Z")

_SCHEMA_VERSION = "bsg-plugin.v2"
_CACHE_SCHEMA_VERSION = "bsg-rules-cache.v3"
_CACHE_FILENAME = "rules_cache.bin"

_VALID_METADATA_OPERATORS = frozenset({
    "exists",
    "length_gt",
    "length_lt",
    "contains_any",
    "contains_all",
    "in",
    "not_in",
    "eq",
    "neq",
    "regex_match",
})
_LENGTH_METADATA_OPERATORS = frozenset({"length_gt", "length_lt"})
_CONTAINS_METADATA_OPERATORS = frozenset({"contains_any", "contains_all"})
_SET_MEMBERSHIP_METADATA_OPERATORS = frozenset({"in", "not_in"})


class _RuleValidationError(ValueError):
    """Boundary validation error for rule operands and metadata conditions."""


class RuleApplicationError(RuntimeError):
    """Raised when rule runtime errors are escalated (``fail_on_rule_error``)."""

    def __init__(self, errors: list[dict[str, Any]]):
        self.errors = list(errors)
        first = self.errors[0] if self.errors else {}
        summary = ", ".join(
            f"{err.get('rule_id', '?')}:{err.get('exception', '?')}"
            for err in self.errors
        )
        super().__init__(
            f"{len(self.errors)} rule runtime error(s): {summary}"
            if self.errors
            else f"rule runtime error: {first}"
        )


def _validate_metadata_condition(key: Any, operator: Any, value: Any) -> None:
    if not isinstance(key, str) or not key.strip():
        raise _RuleValidationError(
            "metadata condition requires a non-empty string 'key'"
        )
    if not isinstance(operator, str) or operator not in _VALID_METADATA_OPERATORS:
        raise _RuleValidationError(
            f"metadata condition '{key}' has unsupported operator {operator!r}; "
            f"expected one of {sorted(_VALID_METADATA_OPERATORS)}"
        )
    if operator in _LENGTH_METADATA_OPERATORS:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            raise _RuleValidationError(
                f"metadata condition '{key}' operator '{operator}' requires a "
                f"numeric value, got {type(value).__name__}"
            )
    elif operator in _CONTAINS_METADATA_OPERATORS:
        if not isinstance(value, (list, tuple)):
            raise _RuleValidationError(
                f"metadata condition '{key}' operator '{operator}' requires a "
                f"list value, got {type(value).__name__}"
            )
    elif operator in _SET_MEMBERSHIP_METADATA_OPERATORS:
        if not isinstance(value, (list, tuple, set)):
            raise _RuleValidationError(
                f"metadata condition '{key}' operator '{operator}' requires a "
                f"list value, got {type(value).__name__}"
            )
    elif operator == "regex_match":
        if not isinstance(value, str) or not value:
            raise _RuleValidationError(
                f"metadata condition '{key}' operator 'regex_match' requires a "
                f"non-empty string value, got {type(value).__name__}"
            )
        try:
            re.compile(value)
        except re.error as exc:
            raise _RuleValidationError(
                f"metadata condition '{key}' operator 'regex_match' has an "
                f"invalid regex {value!r}: {exc}"
            ) from exc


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

# DEPRECATED (spec F5 / T31): alias resolution is kept for backward
# compatibility but emits a DeprecationWarning the first time each alias is
# actually used. Internal configs already reference the canonical ids;
# removal is scheduled for the next minor release.
#
# T32: the map also carries the §16.3 pack-relocation stems — rule YAMLs moved
# engine → SDK under their spec names (bsg_file_categorization →
# classification, bsg_detection_* → detection/*, bsg_framework_* →
# detection/frameworks/*, test_bidirectional_* → bidirectional/*, external
# interceptors dropped their bsg_ prefix). Aliases translate a file STEM (the
# rules.builtin_plugins vocabulary), not plugin_ids — those are unchanged.
_PLUGIN_ALIASES: dict[str, str] = {
    "bsg_core": "graph_foundation",
    "bsg_graph_foundation": "graph_foundation",
    "bsg_file_categorization": "classification",
    "bsg_token_optimization": "token_optimization",
    "bsg_detection_foundation": "manifests",
    "bsg_detection_cicd": "cicd",
    "bsg_detection_cloud_providers": "cloud_providers",
    "bsg_detection_test_frameworks": "test_frameworks",
    "bsg_detection_cpp": "cpp",
    "bsg_detection_csharp": "csharp",
    "bsg_detection_dart": "dart",
    "bsg_detection_elixir": "elixir",
    "bsg_detection_kotlin": "kotlin",
    "bsg_detection_php": "php",
    "bsg_detection_ruby": "ruby",
    "bsg_detection_scala": "scala",
    "bsg_detection_swift": "swift",
    "bsg_framework_angular": "angular",
    "bsg_framework_django": "django",
    "bsg_framework_flask": "flask",
    "bsg_framework_nodejs": "nodejs",
    "bsg_framework_other": "other",
    "bsg_framework_python": "python",
    "bsg_framework_react": "react",
    "bsg_framework_vue": "vue",
    "bsg_bidirectional_foundation": "bidirectional_foundation",
    "bsg_api_contract_guardian": "api_contract_guardian",
    "bsg_auth_boundary_shield": "auth_boundary_shield",
    "bsg_dependency_blast_radius": "dependency_blast_radius",
    "bsg_hardcoded_secret_catcher": "hardcoded_secret_catcher",
    "bsg_iac_drift_sentinel": "iac_drift_sentinel",
    "bsg_nplus1_query_catcher": "nplus1_query_catcher",
    "bsg_reconstruction_interceptors": "reconstruction",
    "bsg_resource_leak_preventer": "resource_leak_preventer",
    "bsg_schema_migration_enforcer": "schema_migration_enforcer",
    "bsg_silent_failure_catcher": "silent_failure_catcher",
}

_EDGE_ALIASES: dict[str, str] = {
    "INHERITS_FROM": "INHERITS",
}

_DEPRECATED_ALIAS_WARNED: set[str] = set()


def _plugin_alias(name: str) -> str:
    canonical = _PLUGIN_ALIASES.get(name)
    if canonical is None:
        return name
    if name not in _DEPRECATED_ALIAS_WARNED:
        _DEPRECATED_ALIAS_WARNED.add(name)
        import warnings

        warnings.warn(
            f"Plugin alias '{name}' is deprecated — use '{canonical}'. "
            "Aliases are removed in the next minor release (spec F5/T31).",
            DeprecationWarning,
            stacklevel=3,
        )
    return canonical


def _edge_alias(edge: str) -> str:
    canonical = _EDGE_ALIASES.get(edge)
    if canonical is None:
        return edge
    if edge not in _DEPRECATED_ALIAS_WARNED:
        _DEPRECATED_ALIAS_WARNED.add(edge)
        import warnings

        warnings.warn(
            f"Edge alias '{edge}' is deprecated — use '{canonical}'. "
            "Aliases are removed in the next minor release (spec F5/T31).",
            DeprecationWarning,
            stacklevel=3,
        )
    return canonical

_API_HINT_TOKENS = {
    "api",
    "route",
    "routes",
    "controller",
    "controllers",
    "endpoint",
    "endpoints",
    "handler",
    "handlers",
    "request",
    "response",
    "graphql",
}

_AUTH_HINT_TOKENS = {
    "auth",
    "oauth",
    "jwt",
    "token",
    "session",
    "guard",
    "permission",
    "authorize",
    "authentication",
    "middleware",
    "security",
}

_ORM_HINT_TOKENS = {
    "orm",
    "model",
    "models",
    "entity",
    "entities",
    "schema",
    "table",
    "column",
    "migration",
}

_DB_HINT_TOKENS = {
    "db",
    "database",
    "query",
    "queries",
    "sql",
    "repo",
    "repository",
    "select",
    "insert",
    "update",
    "delete",
    "find",
    "fetch",
    "execute",
    "cursor",
}

_ENV_HINT_TOKENS = {
    "env",
    "environment",
    "config",
    "setting",
    "settings",
    "secret",
    "token",
    "apikey",
    "api",
    "key",
    "variable",
}

_INFRA_PATH_HINT_TOKENS = {
    "infra",
    "infrastructure",
    "terraform",
    "k8s",
    "kubernetes",
    "helm",
    "deploy",
    "deployment",
    "manifests",
    "docker",
    "iac",
}

_INFRA_FILE_SUFFIXES = {".tf", ".tfvars", ".hcl"}

_LOOP_HINT_TOKENS = {
    "loop",
    "iterate",
    "iterator",
    "batch",
    "foreach",
    "for",
    "while",
}

_RESOURCE_HINT_TOKENS = {
    "open",
    "connect",
    "connection",
    "client",
    "socket",
    "stream",
    "session",
    "resource",
    "acquire",
    "allocate",
    "create",
}

_CLEANUP_HINT_TOKENS = {
    "close",
    "disconnect",
    "release",
    "cleanup",
    "dispose",
    "teardown",
    "shutdown",
    "stop",
}

_EXCEPTION_HINT_TOKENS = {
    "except",
    "catch",
    "handler",
    "rescue",
    "error",
    "fallback",
    "ignore",
    "noop",
}

_KEY_TOKEN_STOPWORDS = {
    "env",
    "environment",
    "config",
    "configuration",
    "variable",
    "variables",
    "setting",
    "settings",
    "key",
    "keys",
    "secret",
    "token",
    "value",
}

_REFERENCED_IN_GENERIC_TOKENS = {
    "app",
    "service",
    "name",
    "env",
    "environment",
    "config",
    "setting",
    "settings",
    "key",
    "secret",
    "token",
    "url",
    "host",
    "port",
    "path",
}


@dataclass(frozen=True)
class ASTEdgeMatcher:
    edge: str
    direction: str = "either"
    target_entity_types: tuple[str, ...] = ()
    target_usn_tags_any: tuple[str, ...] = ()
    target_name_patterns: tuple[str, ...] = ()
    target_metadata_equals: tuple[tuple[str, Any], ...] = ()
    min_count: int = 1

    _target_entity_types_set: set[str] = field(init=False, repr=False, compare=False, default_factory=set)
    _target_usn_tags_any_set: set[str] = field(init=False, repr=False, compare=False, default_factory=set)
    _target_name_patterns_lower: tuple[str, ...] = field(init=False, repr=False, compare=False, default_factory=tuple)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_target_entity_types_set", set(self.target_entity_types))
        object.__setattr__(
            self, "_target_usn_tags_any_set", {str(t).strip().lower() for t in self.target_usn_tags_any}
        )
        object.__setattr__(self, "_target_name_patterns_lower", tuple(p.lower() for p in self.target_name_patterns))



@dataclass(frozen=True)
class MetadataCondition:
    """Condition for matching entity metadata.

    Supported operators: exists, length_gt, length_lt, contains_any,
    contains_all, in, not_in, eq, neq, regex_match.
    """

    key: str
    operator: str
    value: Any = None
    # FIX 16: pre-compiled regex for operator=="regex_match". None means either
    # not a regex_match condition or the pattern failed to compile (safe→False).
    _compiled_regex: "re.Pattern[str] | None" = field(
        init=False, repr=False, compare=False, default=None
    )

    def __post_init__(self) -> None:
        _validate_metadata_condition(self.key, self.operator, self.value)
        if self.operator == "regex_match" and isinstance(self.value, str):
            try:
                object.__setattr__(self, "_compiled_regex", re.compile(self.value))
            except re.error:
                object.__setattr__(self, "_compiled_regex", None)


@dataclass(frozen=True)
class RegexMatcher:
    """Compiled regex matcher applied to an entity field."""

    pattern: str
    target: str = "name"  # name | file_path | signature | metadata
    metadata_key: str | None = None
    case_insensitive: bool = True


@dataclass(frozen=True)
class WhenClause:
    """Condition gate evaluated before action side-effects fire."""

    all_: tuple[MetadataCondition, ...] = ()
    any_: tuple[MetadataCondition, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.all_ and not self.any_


@dataclass(frozen=True)
class RuleMatch:
    entity_types: tuple[str, ...] = ()
    name_patterns: tuple[str, ...] = ()
    file_patterns: tuple[str, ...] = ()
    content_patterns: tuple[str, ...] = ()
    regex_patterns: tuple[RegexMatcher, ...] = ()
    usn_tags_any: tuple[str, ...] = ()
    ast_edges_any: tuple[ASTEdgeMatcher, ...] = ()
    ast_edges_all: tuple[ASTEdgeMatcher, ...] = ()
    metadata_conditions: tuple[MetadataCondition, ...] = ()
    # Bidirectional matchers (v2)
    gap_entity_types: tuple[str, ...] = ()
    has_raw_content: bool | None = None
    has_coverage_gap: bool | None = None
    byte_range_start: int | None = None
    byte_range_end: int | None = None
    content_hash_pattern: str | None = None

    _entity_types_set: set[str] = field(init=False, repr=False, compare=False, default_factory=set)
    _usn_tags_any_set: set[str] = field(init=False, repr=False, compare=False, default_factory=set)
    _name_patterns_lower: tuple[str, ...] = field(init=False, repr=False, compare=False, default_factory=tuple)
    _file_patterns_lower: tuple[str, ...] = field(init=False, repr=False, compare=False, default_factory=tuple)
    # FIX 15: pre-lower content_patterns once at construction time instead of
    # calling pattern.lower() per entity match in _matches_content_patterns.
    _content_patterns_lower: tuple[str, ...] = field(init=False, repr=False, compare=False, default_factory=tuple)
    _gap_entity_types_lower: tuple[str, ...] = field(init=False, repr=False, compare=False, default_factory=tuple)
    _compiled_hash_pattern: "re.Pattern[str] | None" = field(init=False, repr=False, compare=False, default=None)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_entity_types_set", set(self.entity_types))
        object.__setattr__(
            self, "_usn_tags_any_set", {str(t).strip().lower() for t in self.usn_tags_any}
        )
        object.__setattr__(self, "_name_patterns_lower", tuple(p.lower() for p in self.name_patterns))
        object.__setattr__(self, "_file_patterns_lower", tuple(p.lower() for p in self.file_patterns))
        # FIX 15: pre-lower content_patterns at construction time
        object.__setattr__(self, "_content_patterns_lower", tuple(p.lower() for p in self.content_patterns))
        object.__setattr__(self, "_gap_entity_types_lower", tuple(t.lower() for t in self.gap_entity_types))
        if self.content_hash_pattern is not None:
            if not _is_safe_regex(self.content_hash_pattern):
                raise ValueError(
                    f"Dangerous/complex content_hash_pattern regex rejected to prevent ReDoS: {self.content_hash_pattern!r}"
                )
            try:
                compiled = re.compile(self.content_hash_pattern)
                object.__setattr__(self, "_compiled_hash_pattern", compiled)
            except re.error as exc:
                raise ValueError(
                    f"Invalid content_hash_pattern regex {self.content_hash_pattern!r}: {exc}"
                ) from exc



@dataclass(frozen=True)
class RuleActions:
    metadata: dict[str, Any] = field(default_factory=dict)
    add_usn_tags: tuple[str, ...] = ()
    derive_scope_tier: bool = False
    derive_service_tag: bool = False
    # BSG Optimization transformations
    truncate_docstring: bool = False
    max_docstring_length: int = 150
    # Detection actions
    detect_language: dict[str, Any] = field(default_factory=dict)
    detect_framework: dict[str, Any] = field(default_factory=dict)
    detect_package_manager: dict[str, Any] = field(default_factory=dict)
    detect_infra: dict[str, Any] = field(default_factory=dict)
    assign_category: dict[str, Any] = field(default_factory=dict)
    # Conditional action gate: suppresses actions when clause does not match.
    when: WhenClause = field(default_factory=WhenClause)
    # Bidirectional actions (v2)
    verify_coverage: bool = False
    verify_integrity: bool = False
    add_reconstruction_metadata: dict[str, Any] = field(default_factory=dict)
    flag_for_reconstruction: bool = False



@dataclass(frozen=True)
class RuleDefinition:
    rule_id: str
    name: str
    description: str
    severity: str
    priority: int
    enabled: bool
    plugin: str
    match: RuleMatch
    actions: RuleActions
    score: int = 0
    tags: tuple[str, ...] = ()
    schema_version: str = _SCHEMA_VERSION
    bidirectional: bool = False

    def to_cache_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "name": self.name,
            "description": self.description,
            "severity": self.severity,
            "score": self.score,
            "tags": list(self.tags),
            "schema_version": self.schema_version,
            "priority": self.priority,
            "enabled": self.enabled,
            "plugin": self.plugin,
            "bidirectional": self.bidirectional,
            "match": {
                "entity_types": list(self.match.entity_types),
                "name_patterns": list(self.match.name_patterns),
                "file_patterns": list(self.match.file_patterns),
                "content_patterns": list(self.match.content_patterns),
                "regex_patterns": [
                    _regex_matcher_to_dict(item) for item in self.match.regex_patterns
                ],
                "usn_tags_any": list(self.match.usn_tags_any),
                "metadata_conditions": [
                    {"key": c.key, "operator": c.operator, "value": c.value}
                    for c in self.match.metadata_conditions
                ],
                "ast_edges": {
                    "any": [
                        _edge_matcher_to_dict(item) for item in self.match.ast_edges_any
                    ],
                    "all": [
                        _edge_matcher_to_dict(item) for item in self.match.ast_edges_all
                    ],
                },
                # Bidirectional matchers (v2)
                "gap_entity_types": list(self.match.gap_entity_types),
                "has_raw_content": self.match.has_raw_content,
                "has_coverage_gap": self.match.has_coverage_gap,
                "byte_range_start": self.match.byte_range_start,
                "byte_range_end": self.match.byte_range_end,
                "content_hash_pattern": self.match.content_hash_pattern,
            },
            "actions": {
                "metadata": dict(self.actions.metadata),
                "add_usn_tags": list(self.actions.add_usn_tags),
                "derive_scope_tier": self.actions.derive_scope_tier,
                "derive_service_tag": self.actions.derive_service_tag,
                "truncate_docstring": self.actions.truncate_docstring,
                "max_docstring_length": self.actions.max_docstring_length,
                "detect_language": dict(self.actions.detect_language),
                "detect_framework": dict(self.actions.detect_framework),
                "detect_package_manager": dict(self.actions.detect_package_manager),
                "detect_infra": dict(self.actions.detect_infra),
                "assign_category": dict(self.actions.assign_category),
                "when": _when_clause_to_dict(self.actions.when),
                # Bidirectional actions (v2)
                "verify_coverage": self.actions.verify_coverage,
                "verify_integrity": self.actions.verify_integrity,
                "add_reconstruction_metadata": dict(self.actions.add_reconstruction_metadata),
                "flag_for_reconstruction": self.actions.flag_for_reconstruction,
            },
        }

    @classmethod
    def from_cache_dict(cls, raw: dict[str, Any]) -> "RuleDefinition":
        normalized = _normalize_rule_dict(raw)
        schema_version = str(raw.get("schema_version", _SCHEMA_VERSION))
        return _rule_from_plugin_rule(
            str(raw.get("plugin", "custom")),
            normalized,
            schema_version=schema_version,
            plugin_bidirectional=bool(raw.get("bidirectional", False)),
        )


def rule_sort_key(rule: RuleDefinition) -> tuple[int, str]:
    """Canonical execution key: priority descending, then rule_id ascending."""
    return (-int(rule.priority), str(rule.rule_id))


def _sort_rules_canonical(rules: Iterable[RuleDefinition]) -> list[RuleDefinition]:
    return sorted(rules, key=rule_sort_key)


_PLUGIN_SCHEMA_CACHE: dict[str, dict[str, Any]] = {}
_PLUGIN_VALIDATORS: dict[str, Any] = {}
_PLUGIN_VALIDATOR_LOCK: threading.Lock = threading.Lock()


def _engine_compression_dir() -> Path:
    """Engine-owned schema JSONs stay in the ``batho`` package (spec §16.2 —
    the JSON Schemas are the engine's validation contract). Builtin rule
    YAMLs all moved to ``batho_plugin/core`` + ``batho_plugin/external``
    (T32); resolved lazily so the SDK never hardcodes paths."""
    import batho.modules.compression as _compression

    return Path(_compression.__file__).resolve().parent


def _schema_path() -> Path:
    return _engine_compression_dir() / "schemas" / "bsg-plugin-schema-v2.json"


def _schema_v1_path() -> Path:
    return _engine_compression_dir() / "schemas" / "bsg-plugin-schema-v1.json"


def _plugins_root() -> Path:
    """REMOVED (T32): builtin rule YAMLs no longer live in the engine —
    ``batho/modules/compression/plugins/`` was deleted after the §16.3
    relocation. Kept as a tombstone for introspection; nothing scans it."""
    return _engine_compression_dir() / "plugins"


def _get_plugin_validator(schema_version: str = _SCHEMA_VERSION) -> Any:
    """Return a cached JSON Schema validator for the plugin schema.

    Thread-safe: uses double-checked locking so the validator is built at most
    once per schema version even under concurrent BSG build calls.
    """

    if schema_version != _SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported plugin schema_version '{schema_version}'. "
            f"Expected '{_SCHEMA_VERSION}'."
        )

    validator = _PLUGIN_VALIDATORS.get(schema_version)
    if validator is not None:
        return validator

    with _PLUGIN_VALIDATOR_LOCK:
        validator = _PLUGIN_VALIDATORS.get(schema_version)
        if validator is not None:
            return validator

        try:
            from jsonschema import Draft202012Validator
        except Exception as exc:
            raise RuntimeError(
                "jsonschema is required for BSG plugin validation; "
                "install the 'jsonschema' package "
                f"({type(exc).__name__}: {exc})"
            ) from exc

        schema_file = _schema_path()
        try:
            schema_doc = json.loads(schema_file.read_text(encoding="utf-8"))
        except OSError as exc:
            raise RuntimeError(f"Failed to read plugin schema: {schema_file}") from exc
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"Invalid plugin schema JSON at {schema_file}: {exc}"
            ) from exc

        _PLUGIN_SCHEMA_CACHE[schema_version] = schema_doc
        validator = Draft202012Validator(schema_doc)
        _PLUGIN_VALIDATORS[schema_version] = validator
        return validator


def _detect_plugin_schema_version(raw_data: Any) -> str:
    """Best-effort schema version detection from a raw plugin YAML payload."""

    if isinstance(raw_data, dict):
        declared = raw_data.get("schema_version")
        if isinstance(declared, str) and declared.strip():
            return declared.strip()
    return _SCHEMA_VERSION


def _hash_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _hash_file(path: Path) -> str:
    try:
        return _hash_bytes(path.read_bytes())
    except OSError:
        return "__missing__"


def _rules_cache_path(root_path: Path) -> Path:
    from batho.core.config.loader import get_config_with_root
    try:
        cfg = get_config_with_root(root_path)
        cache_dir = cfg.get("paths", {}).get("cache_dir")
    except Exception:
        cache_dir = ".batho/cache"
    cache_path = root_path / cache_dir
    cache_path.mkdir(parents=True, exist_ok=True)
    return cache_path / _CACHE_FILENAME






def _read_cache(cache_path: Path) -> dict[str, Any] | None:
    if not cache_path.exists():
        return None
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception as exc:
        _LOGGER.debug("rules_cache_read_failed", path=str(cache_path), error=str(exc))
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("schema_version") != _CACHE_SCHEMA_VERSION:
        return None
    return payload


def _write_cache(cache_path: Path, payload: dict[str, Any]) -> None:
    """Write cache atomically using tempfile + os.replace to avoid race conditions.

    Uses batho.utils.file_io.write_atomically for proper multiprocessing safety.
    """
    from batho.utils.file_io import write_atomically
    success = write_atomically(
        cache_path,
        payload,
        is_json=True,
        indent=None,  # Compact JSON for cache
        ensure_parent=True,
    )
    if not success:
        raise OSError(f"Failed to write cache atomically to {cache_path}")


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






_GENERATED_MARKER_KEY = "bsg.generated"


def _packaged_plugin_is_generated(path: Path) -> bool:
    """True when a packaged rule plugin carries ``bsg.generated: true``.

    Generated plugins are per-repo calibrate output — their only legitimate
    home is ``rules.custom_rules_dir``. Packaged packs (core/external) are
    product surface and must never ship them (plugin-pack-hygiene guardrail).

    The check parses the YAML and inspects ``rules[].actions.metadata`` plus
    top-level plugin metadata with strict ``is True`` identity — text
    scanning false-positived on comments (``false # ... true``) and
    false-negatived on YAML boolean variants (``yes``/``on``/``1``), quoted
    keys, and space-before-colon. Unreadable/unparseable files fail closed:
    treated as generated (rejected with a loud warning) rather than silently
    cataloged.
    """
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:
        _LOGGER.warning(
            "packaged_plugin_unreadable",
            path=str(path),
            error=str(exc),
            reason="treating as generated (fail-closed)",
        )
        return True
    if not isinstance(doc, dict):
        return False
    metadata_sources: list[Any] = [doc.get("metadata")]
    for raw_rule in doc.get("rules") or []:
        if not isinstance(raw_rule, dict):
            continue
        actions = raw_rule.get("actions")
        if isinstance(actions, dict):
            metadata_sources.append(actions.get("metadata"))
    return any(
        isinstance(metadata, dict) and metadata.get(_GENERATED_MARKER_KEY) is True
        for metadata in metadata_sources
    )


def _discover_packaged_plugins(external_cfg: dict[str, Any] | None = None) -> dict[str, Path]:
    plugin_paths: dict[str, Path] = {}

    from batho_plugin.packs import _is_rule_plugin_file

    # T09/T10/T32: the SDK core pack carries every builtin v2 rule plugin
    # alongside the data packs (batho_plugin/core/**). Only files declaring a
    # bsg-plugin schema count — data packs share the tree and must not enter
    # the rule catalog.
    sdk_core = _sdk_core_dir()
    if sdk_core is not None and sdk_core.exists():
        for ext in ("*.yaml", "*.yml"):
            for path in sorted(sdk_core.rglob(ext)):
                if not _is_rule_plugin_file(path):
                    continue
                if _packaged_plugin_is_generated(path):
                    _LOGGER.warning(
                        "packaged_generated_plugin_rejected",
                        path=str(path),
                        reason=(
                            "generated plugins are per-repo artifacts; they "
                            "are only valid in rules.custom_rules_dir"
                        ),
                    )
                    continue
                plugin_paths[path.stem] = path

    # T26: the external pack is opt-in — its rule plugins enter the catalog
    # only when plugins.external.enabled; `select` allowlists by stem.
    ext_cfg = external_cfg or {}
    if ext_cfg.get("enabled", False):
        try:
            from batho_plugin.external import discover_external_rule_files

            select = ext_cfg.get("select") or []
            for path in discover_external_rule_files(select=select):
                # T32: a stem already claimed by the core pack must not be
                # silently shadowed (spec §16.3 has core/bidirectional/
                # reconstruction.yaml vs external/interceptors/
                # reconstruction.yaml) — namespace the external key.
                stem = path.stem
                if _packaged_plugin_is_generated(path):
                    _LOGGER.warning(
                        "packaged_generated_plugin_rejected",
                        path=str(path),
                        reason=(
                            "generated plugins are per-repo artifacts; they "
                            "are only valid in rules.custom_rules_dir"
                        ),
                    )
                    continue
                plugin_paths[
                    stem if stem not in plugin_paths else f"external/{stem}"
                ] = path
        except ImportError as exc:
            # The external pack is opt-in — a broken/missing module while
            # enabled must surface, not silently yield zero external rules.
            _LOGGER.warning(
                "external_pack_import_failed", module="batho_plugin.external", error=str(exc)
            )
    return plugin_paths


def _sdk_core_dir() -> Path | None:
    """``batho_plugin/core/`` — the mandatory foundation pack's directory."""
    try:
        import batho_plugin.core as _core

        return Path(_core.__file__).resolve().parent
    except ImportError as exc:
        _LOGGER.warning("core_pack_dir_unavailable", error=str(exc))
        return None


def list_builtin_plugins() -> list[str]:
    discovered = set(_discover_packaged_plugins().keys())
    discovered.update(_PLUGIN_ALIASES.keys())
    return sorted(discovered)


def effective_rules_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Fold ``plugins.overrides`` into the rules config as ``plugins_overrides``.

    Single construction site for the merge — every rules consumer (serial
    ``_bsg_rules``, the parallel ``bsg_cfg_payload["rules"]`` passed to
    ``extract_and_emit_parallel``, and ``plugins_apply``'s narrowed config)
    must see the same effective config or the rules_fingerprint and loaded
    rule set silently diverge between paths.
    """
    rules_cfg = cfg.get("rules", {}) if isinstance(cfg, dict) else {}
    plugins_cfg = cfg.get("plugins", {}) if isinstance(cfg, dict) else {}
    if isinstance(rules_cfg, dict) and isinstance(plugins_cfg, dict):
        overrides = plugins_cfg.get("overrides")
        if overrides:
            rules_cfg = {**rules_cfg, "plugins_overrides": overrides}
        external = plugins_cfg.get("external")
        if isinstance(external, dict) and external:
            rules_cfg = {**rules_cfg, "plugins_external": external}
    return rules_cfg if isinstance(rules_cfg, dict) else {}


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


def _normalize_edge_name(edge: str) -> str:
    return _edge_alias(edge.upper())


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
        result["gap_entity_types"] = _as_str_list(raw_matchers.get("gap_entity_types"), "gap_entity_types")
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
        result["add_reconstruction_metadata"] = dict(raw_actions.get("add_reconstruction_metadata"))
    if raw_actions.get("flag_for_reconstruction") is not None:
        result["flag_for_reconstruction"] = bool(raw_actions.get("flag_for_reconstruction"))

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


def _json_pointer(path_tokens: list[Any]) -> str:
    if not path_tokens:
        return "$"

    pointer = "$"
    for token in path_tokens:
        if isinstance(token, int):
            pointer = f"{pointer}[{token}]"
        else:
            pointer = f"{pointer}.{token}"
    return pointer


def _find_line_hint(source_text: str, pointer: str) -> int | None:
    if not source_text:
        return None

    if pointer == "$":
        return 1

    lines = source_text.splitlines()
    tokens = [token for token in pointer.replace("$.", "").split(".") if token]
    for token in reversed(tokens):
        if token.endswith("]") and "[" in token:
            token = token.split("[", 1)[0]
        if not token:
            continue
        marker = f"{token}:"
        for idx, line in enumerate(lines, start=1):
            if marker in line:
                return idx

    return None


def _validate_plugin_document(
    plugin_doc: Any,
    source_name: str,
    source_text: str,
    schema_version: str | None = None,
) -> None:
    if not isinstance(plugin_doc, dict):
        raise ValueError(
            f"{source_name}: plugin document must be a mapping "
            f"({_SCHEMA_VERSION})"
        )
    declared = plugin_doc.get("schema_version")
    target_version = schema_version or (
        declared if isinstance(declared, str) and declared.strip() else _SCHEMA_VERSION
    )
    if target_version != _SCHEMA_VERSION:
        raise ValueError(
            f"{source_name}: unsupported schema_version '{target_version}'. "
            f"Expected '{_SCHEMA_VERSION}'."
        )

    validator = _get_plugin_validator(target_version)
    errors = sorted(
        validator.iter_errors(plugin_doc),
        key=lambda item: (list(item.path), item.message),
    )
    if not errors:
        return

    first_error = errors[0]
    pointer = _json_pointer(list(first_error.path))
    line_hint = _find_line_hint(source_text, pointer)
    if line_hint is not None:
        raise ValueError(
            f"{source_name}: line {line_hint}: {first_error.message} ({pointer})"
        )
    raise ValueError(f"{source_name}: {first_error.message} ({pointer})")


def _load_plugin_document_raw(
    raw_data: Any,
    source_name: str,
    source_text: str,
    fallback_plugin_id: str,
    fallback_name: str,
) -> dict[str, Any]:
    """Validate raw v2 plugin YAML first, then canonicalize it."""
    if not isinstance(raw_data, dict):
        raise ValueError(
            f"{source_name}: plugin document must be a mapping "
            f"({_SCHEMA_VERSION})"
        )
    declared = raw_data.get("schema_version")
    if isinstance(declared, str) and declared.strip() and declared.strip() != _SCHEMA_VERSION:
        raise ValueError(
            f"{source_name}: unsupported schema_version '{declared.strip()}'. "
            f"Expected '{_SCHEMA_VERSION}'."
        )
    _validate_plugin_document(
        raw_data,
        source_name,
        source_text,
        schema_version=(declared.strip() if isinstance(declared, str) and declared.strip() else _SCHEMA_VERSION),
    )
    return _normalize_plugin_document(raw_data, fallback_plugin_id, fallback_name)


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


def _split_alternatives(text: str) -> list[str]:
    alts = []
    current = []
    depth = 0
    in_class = False
    skip = False
    for c in text:
        if skip:
            current.append(c)
            skip = False
            continue
        if c == '\\':
            current.append(c)
            skip = True
            continue
        if in_class:
            if c == ']':
                in_class = False
            current.append(c)
            continue
        if c == '[':
            in_class = True
            current.append(c)
            continue
        if c == '(':
            depth += 1
            current.append(c)
            continue
        if c == ')':
            depth -= 1
            current.append(c)
            continue
        if c == '|' and depth == 0:
            alts.append("".join(current))
            current = []
        else:
            current.append(c)
    alts.append("".join(current))
    return alts


def _is_safe_regex(pattern: str) -> bool:
    if len(pattern) > 250:
        return False

    stack = []
    skip_next = False
    in_char_class = False
    
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if skip_next:
            skip_next = False
            i += 1
            continue
        if char == '\\':
            # Skip the next character — it is the escaped literal, not a metachar.
            skip_next = True
            i += 1
            continue

        if in_char_class:
            if char == ']':
                in_char_class = False
            i += 1
            continue

        if char == '[':
            in_char_class = True
            i += 1
            continue

        if char == '(':
            stack.append({'has_quantifier': False, 'start_idx': i})
        elif char == ')':
            if stack:
                group_info = stack.pop()
                next_char = None
                if i + 1 < len(pattern):
                    next_char = pattern[i+1]

                is_group_quantified = next_char in ('*', '+', '?') or (next_char == '{')

                if group_info['has_quantifier'] and is_group_quantified:
                    return False

                if is_group_quantified:
                    group_text = pattern[group_info['start_idx'] + 1 : i]
                    alts = _split_alternatives(group_text)
                    if len(alts) > 1:
                        cleaned_alts = []
                        for alt in alts:
                            alt_stripped = alt.lstrip('^$()[]\\')
                            if alt_stripped:
                                cleaned_alts.append(alt_stripped)
                        for idx1, alt1 in enumerate(cleaned_alts):
                            for idx2, alt2 in enumerate(cleaned_alts):
                                if idx1 != idx2 and (alt2.startswith(alt1) or alt1.startswith(alt2)):
                                    return False

                if stack and (group_info['has_quantifier'] or is_group_quantified):
                    stack[-1]['has_quantifier'] = True
        elif char in ('*', '+', '?', '{'):
            if stack:
                stack[-1]['has_quantifier'] = True

        i += 1

    # Count overall quantifiers (non-escaped, outside char classes)
    quantifier_count = 0
    skip_next = False
    in_char_class = False
    for char in pattern:
        if skip_next:
            skip_next = False
            continue
        if char == '\\':
            skip_next = True
            continue
        if in_char_class:
            if char == ']':
                in_char_class = False
            continue
        if char == '[':
            in_char_class = True
            continue
        if char in ('*', '+', '?', '{'):
            quantifier_count += 1

    if quantifier_count > 8:
        return False

    return True


def _regex_matcher_from_dict(raw: dict[str, Any]) -> RegexMatcher:
    pattern = str(raw.get("pattern", ""))
    if not _is_safe_regex(pattern):
        raise ValueError(f"Dangerous/complex regex pattern rejected to prevent ReDoS: {pattern!r}")
    return RegexMatcher(
        pattern=pattern,
        target=str(raw.get("target", "name") or "name"),
        metadata_key=(
            str(raw.get("metadata_key")).strip()
            if isinstance(raw.get("metadata_key"), str) and raw.get("metadata_key").strip()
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
            add_reconstruction_metadata=dict(actions_raw.get("add_reconstruction_metadata", {})),
            flag_for_reconstruction=bool(actions_raw.get("flag_for_reconstruction", False)),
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


def _read_yaml_with_text(path: Path) -> tuple[Any, str]:
    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    return data, text


def _plugin_file_state(path: Path) -> str:
    """Declared lifecycle ``state`` of a plugin file (bsg-plugin.v2
    optional key, val_bpb spec RB-1). Unknown/unreadable ⇒ ``active``
    (fail-open for loading; a malformed file still fails validation loudly
    rather than being silently skipped)."""
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:
        return "active"
    if isinstance(doc, dict) and doc.get("state"):
        return str(doc["state"])
    return "active"


def _resolve_custom_rules_path(path_value: str, root_path: Path) -> Path:
    """Resolve a user-supplied custom rules path relative to the repo root.

    The result is routed through `sanitize_path` so that absolute paths,
    traversal, and other unsafe inputs are rejected before the file is read.
    """
    return sanitize_path(path_value, base_dir=root_path, allow_absolute=True)


def _effective_custom_rules_dir(
    dir_value: str,
    root_path: Path,
    logger: Any | None = None,
) -> Path:
    """Effective custom rules directory for a configured value.

    Single source of truth for the default-only legacy fallback (shared by
    runtime rule loading and `batho plugins validate`). The custom dir has
    historical homes, newest first: the agent-layer plugins dir
    (``.batho/agent/plugins`` — the current default), ``batho-plugins/``
    (the 2.0.x default), and the legacy ``.batho/plugins``. When the
    configured value — under ANY spelling of one of those homes — resolves
    to a home that is absent, fall back to the NEXT home in the chain that
    exists, so upgrading repositories keep loading their rules. Explicitly
    configured paths outside the chain never fall back.
    """
    log = logger or _LOGGER
    resolved = _resolve_custom_rules_path(str(dir_value), root_path)
    if not resolved.exists():
        chain = [
            _agent_plugins_dir_for(root_path),
            (root_path / "batho-plugins").resolve(),
            (root_path / ".batho" / "plugins").resolve(),
        ]
        for index, home in enumerate(chain):
            if resolved.resolve() == home:
                for legacy in chain[index + 1 :]:
                    if legacy.is_dir():
                        log.warning(
                            "legacy_custom_rules_dir_fallback",
                            legacy=str(legacy),
                            current=str(resolved),
                        )
                        return legacy
                break
    return resolved


def _agent_plugins_dir_for(root_path: Path) -> Path:
    """Default agent-layer plugins dir for a root (layout-independent).

    Resolves through the agent layer so a custom ``paths.artifact_dir``
    layout moves the default home with it; falls back to the literal
    default-layout path when the bundle layout cannot be resolved.
    """
    try:
        from batho.modules.agent_layer import plugins_dir as _plugins_dir

        return _plugins_dir(root_path).resolve()
    except Exception:
        return (root_path / ".batho" / "agent" / "plugins").resolve()


def _compute_source_hashes(
    builtin_plugin_paths: list[Path],
    custom_rules_path: Path | None,
    custom_rules_dir_files: list[Path] | None = None,
) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for path in sorted(builtin_plugin_paths, key=lambda item: item.as_posix()):
        hashes[path.as_posix()] = _hash_file(path)
    if custom_rules_path is not None:
        hashes[custom_rules_path.as_posix()] = _hash_file(custom_rules_path)
    for path in sorted(
        custom_rules_dir_files or [], key=lambda item: item.as_posix()
    ):
        hashes[path.as_posix()] = _hash_file(path)
    return hashes


def _rules_config_fingerprint(
    rules_config: dict[str, Any], source_hashes: dict[str, str]
) -> str:
    relevant = {
        "enabled": bool(rules_config.get("enabled", False)),
        "builtin_plugins": rules_config.get("builtin_plugins"),
        "disabled_rules": rules_config.get("disabled_rules"),
        "custom_rules_path": rules_config.get("custom_rules_path"),
        "custom_rules_dir": rules_config.get("custom_rules_dir"),
        "custom_rules_inline": rules_config.get("custom_rules_inline"),
        "strict_validation": bool(rules_config.get("strict_validation", False)),
        "plugins_overrides": rules_config.get("plugins_overrides") or {},
        "schema_version": _SCHEMA_VERSION,
        "cache_schema_version": _CACHE_SCHEMA_VERSION,
        "source_hashes": source_hashes,
    }
    payload = json.dumps(relevant, sort_keys=True, separators=(",", ":"), default=str)
    return _hash_bytes(payload.encode("utf-8"))


def _topological_plugin_order(
    entries: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Stable topological order over plugin entries by declared plugin_id.

    Dependencies are plugin_ids from ``depends_on``. Missing dependencies add
    no edge (reported separately). Cyclic components are appended in original
    deterministic order so their rules still load/validate in lenient mode.
    """
    id_to_indices: dict[str, list[int]] = defaultdict(list)
    for index, entry in enumerate(entries):
        id_to_indices[str(entry["plugin_id"])].append(index)
    n = len(entries)
    dependencies: dict[int, set[int]] = {i: set() for i in range(n)}
    dependents: dict[int, set[int]] = defaultdict(set)
    for index, entry in enumerate(entries):
        for dep in entry.get("deps") or []:
            for target_index in id_to_indices.get(str(dep), ()):
                # Self-dependency is a cycle; keep the edge so cycle detection
                # sees it, but never let it block compiling the plugin.
                if target_index != index:
                    dependencies[index].add(target_index)
                    dependents[target_index].add(index)
    indegree = {i: len(dependencies[i]) for i in range(n)}
    import heapq

    ready = [i for i in range(n) if indegree[i] == 0]
    heapq.heapify(ready)
    ordered_indices: list[int] = []
    while ready:
        current = heapq.heappop(ready)
        ordered_indices.append(current)
        for dependent in sorted(dependents.get(current, ())):
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                heapq.heappush(ready, dependent)

    remaining = [i for i in range(n) if i not in set(ordered_indices)]
    cycle_issues: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        if str(entry["plugin_id"]) in (entry.get("deps") or []):
            pid = str(entry["plugin_id"])
            cycle_issues.append(
                {
                    "plugin": pid,
                    "cycle": [pid],
                    "resolution": "remove the self-dependency from depends_on",
                }
            )
    # Deterministic SCC decomposition (Tarjan) over remaining cyclic nodes.
    index_counter = [0]
    stack: list[int] = []
    on_stack: set[int] = set()
    indices: dict[int, int] = {}
    lowlinks: dict[int, int] = {}

    def _strongconnect(v: int) -> None:
        indices[v] = index_counter[0]
        lowlinks[v] = index_counter[0]
        index_counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(dependencies.get(v, ())):
            if w not in remaining_set:
                continue
            if w not in indices:
                _strongconnect(w)
                lowlinks[v] = min(lowlinks[v], lowlinks[w])
            elif w in on_stack:
                lowlinks[v] = min(lowlinks[v], indices[w])
        if lowlinks[v] == indices[v]:
            component: list[int] = []
            while True:
                w = stack.pop()
                on_stack.discard(w)
                component.append(w)
                if w == v:
                    break
            # Only cycles (size > 1) or explicit self-dependencies.
            if len(component) > 1:
                ids = sorted({str(entries[i]["plugin_id"]) for i in component})
                cycle_issues.append(
                    {
                        "plugin": ids[0],
                        "cycle": ids,
                        "resolution": "remove or break the depends_on cycle",
                    }
                )

    remaining_set = set(remaining)
    for node in sorted(remaining):
        if node in remaining_set and node not in indices:
            _strongconnect(node)
    cycle_issues.sort(
        key=lambda item: (item.get("plugin", ""), tuple(item.get("cycle", [])))
    )
    ordered = [entries[i] for i in ordered_indices] + [entries[i] for i in remaining]
    return ordered, cycle_issues


def _detect_dependency_issues(
    plugin_dependencies: dict[str, list[str]],
    loaded_plugins: set[str],
    cycle_issues: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Identify missing and cyclic plugin dependencies.

    Missing issues carry keys: plugin, missing, resolution. Cycle issues carry
    keys: plugin, cycle, resolution.
    """
    issues: list[dict[str, Any]] = []
    for plugin_id, deps in sorted(plugin_dependencies.items()):
        for dep in deps:
            if dep not in loaded_plugins:
                issues.append(
                    {
                        "plugin": plugin_id,
                        "missing": dep,
                        "resolution": (
                            f"add plugin_id '{dep}' (or enable its plugin) in "
                            "rules.builtin_plugins / custom plugin sources"
                        ),
                    }
                )
    if cycle_issues:
        issues.extend(cycle_issues)
    return issues


def _rule_match_overlap(a: RuleDefinition, b: RuleDefinition) -> list[str]:
    """Return a list of overlap reasons between two rules, or [] when disjoint.

    Overlap is a heuristic: two rules can both fire on the same entity only when
    their entity_types intersect AND any of (name_patterns, file_patterns,
    usn_tags_any) overlap. Rules that set the same metadata key with different
    values on the same scope are considered conflicting.
    """

    # Disjoint scopes: different entity types (excluding wildcard)
    a_types = set(a.match.entity_types)
    b_types = set(b.match.entity_types)
    if a_types and b_types and not a_types.intersection(b_types) and "*" not in a_types and "*" not in b_types:
        return []

    # If neither rule has any scope restriction at all, they trivially overlap on everything.
    a_restrictive = bool(
        a.match.entity_types
        or a.match.name_patterns
        or a.match.file_patterns
        or a.match.usn_tags_any
    )
    b_restrictive = bool(
        b.match.entity_types
        or b.match.name_patterns
        or b.match.file_patterns
        or b.match.usn_tags_any
    )
    if a_restrictive and b_restrictive:
        # Require at least one overlap axis (name/file/tags). Entity types alone
        # are too coarse to count as an overlap reason.
        axes = 0
        if a.match.name_patterns and b.match.name_patterns:
            shared = set(a.match.name_patterns).intersection(b.match.name_patterns)
            if shared:
                axes += 1
        if a.match.file_patterns and b.match.file_patterns:
            shared = set(a.match.file_patterns).intersection(b.match.file_patterns)
            if shared:
                axes += 1
        if a.match.usn_tags_any and b.match.usn_tags_any:
            shared = set(a.match.usn_tags_any).intersection(b.match.usn_tags_any)
            if shared:
                axes += 1
        if axes == 0:
            return []

    reasons: list[str] = []

    # Metadata key conflict: same key, different constant values assigned.
    shared_keys = set(a.actions.metadata.keys()).intersection(
        b.actions.metadata.keys()
    )
    for key in sorted(shared_keys):
        if a.actions.metadata[key] != b.actions.metadata[key]:
            reasons.append(
                f"metadata key '{key}' assigned different values "
                f"({a.actions.metadata[key]!r} vs {b.actions.metadata[key]!r})"
            )

    # Category / scope_tier / language collisions are particularly noisy.
    if (
        a.actions.assign_category.get("category")
        and b.actions.assign_category.get("category")
        and a.actions.assign_category["category"]
        != b.actions.assign_category["category"]
    ):
        reasons.append(
            f"assign_category conflict "
            f"({a.actions.assign_category['category']!r} vs "
            f"{b.actions.assign_category['category']!r})"
        )

    return reasons


def _detect_rule_conflicts(
    rules: list[RuleDefinition],
) -> list[dict[str, Any]]:
    """Pairwise scan rules for overlapping scopes + conflicting actions."""

    warnings: list[dict[str, Any]] = []
    rule_list = list(rules)
    for i in range(len(rule_list)):
        for j in range(i + 1, len(rule_list)):
            reasons = _rule_match_overlap(rule_list[i], rule_list[j])
            for reason in reasons:
                warnings.append(
                    {
                        "rule_a": rule_list[i].rule_id,
                        "rule_b": rule_list[j].rule_id,
                        "rule_a_name": rule_list[i].name,
                        "rule_b_name": rule_list[j].name,
                        "plugin_a": rule_list[i].plugin,
                        "plugin_b": rule_list[j].plugin,
                        "priority_a": rule_list[i].priority,
                        "priority_b": rule_list[j].priority,
                        "overlap": reason,
                    }
                )
    return warnings


def _load_rules_from_cache(cache_payload: dict[str, Any]) -> list[RuleDefinition]:
    raw_rules = cache_payload.get("rules")
    if not isinstance(raw_rules, list):
        return []

    rules: list[RuleDefinition] = []
    for raw_rule in raw_rules:
        if not isinstance(raw_rule, dict):
            continue
        try:
            rules.append(RuleDefinition.from_cache_dict(raw_rule))
        except Exception as exc:
            _LOGGER.debug("cached_rule_restore_skipped", error=str(exc))
            continue
    return _sort_rules_canonical(rules)


def _rule_ids_by_plugin_file(paths: list[Path]) -> dict[str, Path]:
    """Map rule_id → declaring file for a plugin home's YAMLs (cheap scan).

    Drives dual-home rule-id precedence (spec-03 A4). Tolerant by design:
    unparseable files contribute no ids here — the main loader surfaces
    their errors when it compiles them.
    """
    ids: dict[str, Path] = {}
    for path in sorted(paths, key=lambda item: item.as_posix()):
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(doc, dict):
            continue
        for raw_rule in doc.get("rules") or []:
            if not isinstance(raw_rule, dict):
                continue
            rule_id = str(raw_rule.get("rule_id") or "").strip()
            if rule_id and rule_id not in ids:
                ids[rule_id] = path
    return ids


def _register_rule(
    rules_by_id: dict[str, RuleDefinition],
    rule: RuleDefinition,
    stats: dict[str, Any],
) -> None:
    key = rule.rule_id
    previous = rules_by_id.get(key)
    if previous is not None:
        stats.setdefault("shadowed_rules", []).append(
            {
                "rule_id": rule.rule_id,
                "rule": rule.name,
                "previous_plugin": previous.plugin,
                "new_plugin": rule.plugin,
            }
        )
    rules_by_id[key] = rule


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

    def _handle_error(message: str) -> None:
        stats["errors"].append(message)
        if strict_validation:
            raise ValueError(message)
        logger.warning("bsg_rule_override_error", error=message)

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
    if not is_flat and override_keys and all(
        isinstance(value, dict)
        and not any(isinstance(inner, dict) for inner in value.values())
        for value in overrides.values()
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


def load_effective_rules(
    rules_config: dict[str, Any] | None,
    root_path: Path,
    logger: Any | None = None,
    quiet: bool = False,
) -> tuple[list[RuleDefinition], dict[str, Any]]:
    """Load, validate, and cache enabled built-in and custom rules.

    Args:
        quiet: When True, suppress info-level plugin discovery logging
               (used in worker processes to avoid log spam).
    """

    log = logger or _LOGGER
    cfg = rules_config or {}
    enabled = bool(cfg.get("enabled", False))
    strict_validation = bool(cfg.get("strict_validation", False))

    cache_path = _rules_cache_path(root_path)

    stats: dict[str, Any] = {
        "enabled": enabled,
        "cache_hit": False,
        "cache_path": cache_path.as_posix(),
        "builtin_plugins_requested": 0,
        "builtin_plugins_loaded": 0,
        "rules_loaded": 0,
        "rules_disabled": 0,
        "custom_inline_count": 0,
        "custom_file_count": 0,
        "custom_dir_files": 0,
        "custom_dir_rule_count": 0,
        "overrides_applied": 0,
        "shadowed_rules": [],
        "errors": [],
    }

    if not enabled:
        return [], stats

    disabled_rules = {
        str(name).strip().lower()
        for name in (cfg.get("disabled_rules") or [])
        if str(name).strip()
    }

    auto_load_all = bool(cfg.get("auto_load_all_plugins", True))
    builtin_plugins = cfg.get("builtin_plugins")
    external_cfg = cfg.get("plugins_external") or {}

    if auto_load_all:
        plugin_catalog = _discover_packaged_plugins(external_cfg)
        builtin_plugins = list(plugin_catalog.keys())
        if quiet:
            log.debug(
                "bsg_auto_loading_all_plugins",
                plugin_count=len(builtin_plugins),
                plugins=builtin_plugins,
            )
        else:
            log.info(
                "bsg_auto_loading_all_plugins",
                plugin_count=len(builtin_plugins),
                plugins=builtin_plugins,
            )
    elif builtin_plugins is None:
        builtin_plugins = ["graph_foundation"]

    def _handle_error(message: str) -> None:
        stats["errors"].append(message)
        if strict_validation:
            raise ValueError(message)
        log.warning("bsg_rule_validation_error", error=message)

    if not isinstance(builtin_plugins, list):
        _handle_error("rules.builtin_plugins must be a list")
        builtin_plugins = []

    plugin_catalog = _discover_packaged_plugins(external_cfg)
    selected_plugins: list[tuple[str, str, Path]] = []
    seen_plugins: set[str] = set()

    for raw_name in builtin_plugins:
        alias_name = str(raw_name).strip()
        if not alias_name:
            continue
        canonical_name = _plugin_alias(alias_name)

        if canonical_name in seen_plugins:
            continue

        plugin_path = plugin_catalog.get(canonical_name)
        if plugin_path is None:
            _handle_error(f"Unknown built-in rule plugin: {alias_name}")
            continue

        selected_plugins.append((alias_name, canonical_name, plugin_path))
        seen_plugins.add(canonical_name)

    stats["builtin_plugins_requested"] = len(builtin_plugins)

    custom_rules_path: Path | None = None
    custom_rules_path_value = cfg.get("custom_rules_path")
    if custom_rules_path_value:
        try:
            custom_rules_path = _resolve_custom_rules_path(
                str(custom_rules_path_value), root_path
            )
        except Exception as exc:
            _handle_error(
                f"Failed to resolve custom rule file '{custom_rules_path_value}': {exc}"
            )

    custom_rules_dir: Path | None = None
    custom_rules_dir_value = cfg.get("custom_rules_dir")
    if custom_rules_dir_value is None:
        # Unset/null → the agent-layer plugins dir, derived dynamically from
        # paths.artifact_dir (default layout .batho/agent/plugins). Routed
        # through the effective-dir helper so the historical-home fallback
        # chain still applies when the derived dir is absent.
        custom_rules_dir = _effective_custom_rules_dir(
            str(_agent_plugins_dir_for(root_path)), root_path, logger=log
        )
    elif str(custom_rules_dir_value).strip():
        try:
            # Backwards compatibility is centralized in the helper: any
            # spelling of a historical home (agent-layer default,
            # `batho-plugins`, legacy `.batho/plugins`) falls back to the
            # next home in the chain when absent; explicit non-chain paths
            # never fall back.
            custom_rules_dir = _effective_custom_rules_dir(
                str(custom_rules_dir_value), root_path, logger=log
            )
        except Exception as exc:
            _handle_error(
                f"Failed to resolve custom rules directory '{custom_rules_dir_value}': {exc}"
            )
    # else: explicit empty string → directory scanning disabled entirely.

    custom_rules_dir_files: list[Path] = []
    if custom_rules_dir is not None:
        if custom_rules_dir.is_dir():
            custom_rules_dir_files = sorted(
                {
                    path
                    for pattern in ("*.yaml", "*.yml")
                    for path in custom_rules_dir.glob(pattern)
                },
                key=lambda item: item.as_posix(),
            )
        elif custom_rules_dir.exists():
            _handle_error(
                f"rules.custom_rules_dir '{custom_rules_dir}' is not a directory"
            )

    # Spec-03 A4 (ratified deviation, finding 3578e6bccd29): plugin
    # dual-home with RULE-ID precedence. ``.batho/agent/plugins/`` is the
    # artifact-scoped home for generated rule plugins — it survives rebuilds
    # by contract and may be committed. Both homes load; on rule-id conflict
    # the agent-layer definition replaces the repo-root one (logged per rule
    # id via ``rule_shadowed`` with both paths). Repo-home rules whose ids
    # the agent layer does not claim always load — consolidating one rule
    # into the agent layer never deletes its repo-home siblings.
    repo_shadowed_rule_ids: dict[str, set[str]] = {}
    try:
        from batho.modules.agent_layer import plugins_dir as _agent_plugins_dir

        agent_plugins = _agent_plugins_dir(root_path)
        # The agent home is a directory scan: it is skipped only when the
        # user explicitly disabled directory scanning
        # (`custom_rules_dir: ""`). Default-home dedup: when the configured
        # dir resolves to the agent-layer plugins dir itself (the default —
        # explicitly or via the null sentinel), the repo-home scan above
        # already collected those files — scanning the agent home again
        # would double-load every plugin.
        explicitly_disabled = (
            custom_rules_dir_value is not None
            and not str(custom_rules_dir_value).strip()
        )
        if explicitly_disabled:
            agent_plugins = None  # type: ignore[assignment]
        elif custom_rules_dir is not None:
            try:
                if custom_rules_dir.resolve() == agent_plugins.resolve():
                    agent_plugins = None  # type: ignore[assignment]
            except OSError:
                pass
        if agent_plugins is not None and agent_plugins.is_dir():
            agent_files = sorted(
                {
                    path
                    for pattern in ("*.yaml", "*.yml")
                    for path in agent_plugins.glob(pattern)
                },
                key=lambda item: item.as_posix(),
            )
            if agent_files:
                repo_rule_files = _rule_ids_by_plugin_file(custom_rules_dir_files)
                agent_rule_files = _rule_ids_by_plugin_file(agent_files)
                for rule_id in sorted(
                    set(repo_rule_files) & set(agent_rule_files)
                ):
                    repo_path = repo_rule_files[rule_id]
                    log.warning(
                        "rule_shadowed",
                        rule_id=rule_id,
                        shadowed_path=repo_path.as_posix(),
                        shadowing_path=agent_rule_files[rule_id].as_posix(),
                        reason=(
                            "agent-layer plugin takes precedence over the "
                            "repo-root definition"
                        ),
                    )
                    repo_shadowed_rule_ids.setdefault(
                        repo_path.as_posix(), set()
                    ).add(rule_id)
                # Agent files load LAST: for same-name rules the
                # later-registration-wins dedup in _register_rule then also
                # resolves in the agent layer's favor (precedence direction
                # pinned by the ordering, not just the dedup logic).
                custom_rules_dir_files = list(custom_rules_dir_files) + agent_files
    except Exception as exc:
        log.warning("agent_plugins_dir_scan_failed", error=str(exc))

    # RB-1 (val_bpb spec): lifecycle state — ``state: discarded`` plugins
    # leave the effective ruleset (the applier's subtractive re-derive
    # removes their stamps on the next apply). Unreadable files fail OPEN
    # to "active" so a malformed plugin still fails validation loudly
    # instead of being silently skipped.
    active_dir_files: list[Path] = []
    for _state_path in custom_rules_dir_files:
        if _plugin_file_state(_state_path) == "discarded":
            log.warning(
                "plugin_skipped_state",
                path=_state_path.as_posix(),
                state="discarded",
                reason="plugin lifecycle state is discarded (val_bpb RB-1)",
            )
            continue
        active_dir_files.append(_state_path)
    custom_rules_dir_files = active_dir_files
    if (
        custom_rules_path is not None
        and _plugin_file_state(custom_rules_path) == "discarded"
    ):
        log.warning(
            "plugin_skipped_state",
            path=custom_rules_path.as_posix(),
            state="discarded",
            reason="plugin lifecycle state is discarded (val_bpb RB-1)",
        )
        custom_rules_path = None

    stats["custom_dir_files"] = len(custom_rules_dir_files)

    source_hashes = _compute_source_hashes(
        builtin_plugin_paths=[item[2] for item in selected_plugins],
        custom_rules_path=custom_rules_path,
        custom_rules_dir_files=custom_rules_dir_files,
    )
    config_fingerprint = _rules_config_fingerprint(cfg, source_hashes)
    stats["rules_fingerprint"] = config_fingerprint

    cache_payload = _read_cache(cache_path)
    if cache_payload is not None:
        if (
            cache_payload.get("config_fingerprint") == config_fingerprint
            and cache_payload.get("source_hashes") == source_hashes
        ):
            cached_rules = _load_rules_from_cache(cache_payload)
            cached_stats = cache_payload.get("load_stats")
            if isinstance(cached_stats, dict):
                stats.update({k: v for k, v in cached_stats.items() if k != "errors"})
                cached_errors = cached_stats.get("errors")
                if isinstance(cached_errors, list):
                    stats["errors"] = cached_errors
            stats["cache_hit"] = True
            stats["rules_loaded"] = len(cached_rules)
            return cached_rules, stats

    rules_by_id: dict[str, RuleDefinition] = {}
    loaded_plugin_versions: dict[str, str] = {}
    loaded_plugin_schema_versions: dict[str, str] = {}
    plugin_dependencies: dict[str, list[str]] = {}
    # plugin attribution name (as stamped on rules) -> source YAML path —
    # persisted into run_artifacts.rule_stats so fitness scores attribute
    # rules to files.
    plugin_files: dict[str, str] = {}
    plugin_entries: list[dict[str, Any]] = []

    def _add_plugin_entry(
        *,
        kind: str,
        plugin_name: str,
        plugin_doc: dict[str, Any],
        plugin_schema_version: str,
        plugin_path: Path | None,
        alias_name: str = "",
        skip_rule_ids: set[str] | None = None,
    ) -> None:
        plugin_id = str(plugin_doc.get("plugin_id") or plugin_name)
        version = str(plugin_doc.get("version", "1.0.0"))
        deps = [str(dep).strip() for dep in (plugin_doc.get("depends_on") or []) if str(dep).strip()]
        if deps:
            plugin_dependencies.setdefault(plugin_id, [])
            for dep in deps:
                if dep not in plugin_dependencies[plugin_id]:
                    plugin_dependencies[plugin_id].append(dep)
        loaded_plugin_versions[plugin_id] = version
        loaded_plugin_schema_versions[plugin_id] = plugin_schema_version
        if plugin_path is not None:
            plugin_files[plugin_name] = plugin_path.as_posix()
        plugin_entries.append(
            {
                "kind": kind,
                "plugin_name": plugin_name,
                "plugin_id": plugin_id,
                "plugin_doc": plugin_doc,
                "schema_version": plugin_schema_version,
                "path": plugin_path,
                "alias_name": alias_name,
                "deps": deps,
                "skip_rule_ids": skip_rule_ids or set(),
            }
        )

    for alias_name, plugin_name, plugin_path in selected_plugins:
        try:
            raw_data, source_text = _read_yaml_with_text(plugin_path)
            plugin_doc = _load_plugin_document_raw(
                raw_data,
                plugin_path.as_posix(),
                source_text,
                plugin_name,
                plugin_name,
            )
        except Exception as exc:
            _handle_error(f"Invalid built-in plugin '{alias_name}': {exc}")
            continue
        if not plugin_doc.get("enabled", True):
            continue
        stats["builtin_plugins_loaded"] += 1
        _add_plugin_entry(
            kind="builtin",
            plugin_name=plugin_name,
            plugin_doc=plugin_doc,
            plugin_schema_version=str(plugin_doc.get("schema_version", _SCHEMA_VERSION)),
            plugin_path=plugin_path,
            alias_name=alias_name,
        )

    custom_inline = cfg.get("custom_rules_inline") or []
    if not isinstance(custom_inline, list):
        _handle_error("rules.custom_rules_inline must be a list")
        custom_inline = []
    stats["custom_inline_count"] = len(custom_inline)
    if custom_inline:
        try:
            inline_raw = {
                "schema_version": _SCHEMA_VERSION,
                "plugin_id": "custom_inline",
                "name": "custom_inline",
                "version": "1.0.0",
                "enabled": True,
                "rules": custom_inline,
            }
            _validate_plugin_document(
                inline_raw,
                "rules.custom_rules_inline",
                "",
                schema_version=_SCHEMA_VERSION,
            )
            inline_doc = _normalize_plugin_document(
                inline_raw, "custom_inline", "custom_inline"
            )
            _add_plugin_entry(
                kind="inline",
                plugin_name="custom_inline",
                plugin_doc=inline_doc,
                plugin_schema_version=_SCHEMA_VERSION,
                plugin_path=None,
            )
        except Exception as exc:
            _handle_error(f"Invalid inline custom rules: {exc}")

    custom_plugin_files: list[tuple[Path, str, str]] = []
    if custom_rules_path is not None:
        custom_plugin_files.append((custom_rules_path, "custom_file", "custom_file"))
    for path in custom_rules_dir_files:
        # RUL-08: a custom_rules_path inside custom_rules_dir would load the
        # same YAML twice (double stats + spurious shadowed_rules).
        if custom_rules_path is not None and path == custom_rules_path:
            continue
        # RUL-07: full filename keeps same-stem .yaml/.yml pairs distinct
        # (retry.yaml vs retry.yml) instead of colliding on the stem.
        custom_plugin_files.append((path, f"custom_dir:{path.name}", "custom_dir"))

    for plugin_path, plugin_name, kind in custom_plugin_files:
        try:
            raw_data, source_text = _read_yaml_with_text(plugin_path)
            plugin_doc = _load_plugin_document_raw(
                raw_data,
                plugin_path.as_posix(),
                source_text,
                plugin_name,
                plugin_path.stem,
            )
            rules_in_file = len(plugin_doc.get("rules", []))
            stats["custom_file_count"] += rules_in_file
            if kind == "custom_dir":
                stats["custom_dir_rule_count"] += rules_in_file
            if not plugin_doc.get("enabled", True):
                continue
            # Dual-home rule-id precedence (A4): repo-home rules whose ids
            # the agent layer claims are replaced, not double-loaded.
            skip_rule_ids = repo_shadowed_rule_ids.get(plugin_path.as_posix())
            _add_plugin_entry(
                kind=kind,
                plugin_name=plugin_name,
                plugin_doc=plugin_doc,
                plugin_schema_version=str(plugin_doc.get("schema_version", _SCHEMA_VERSION)),
                plugin_path=plugin_path,
                skip_rule_ids=skip_rule_ids,
            )
        except yaml.YAMLError as exc:
            line_hint = None
            mark = getattr(exc, "problem_mark", None)
            if mark is not None:
                line_hint = int(mark.line) + 1
            if line_hint is not None:
                _handle_error(
                    f"Failed to parse custom rule file '{plugin_path}': line {line_hint}: {exc}"
                )
            else:
                _handle_error(
                    f"Failed to parse custom rule file '{plugin_path}': {exc}"
                )
        except Exception as exc:
            _handle_error(
                f"Failed to load custom rule file '{plugin_path}': {exc}"
            )

    ordered_entries, cycle_issues = _topological_plugin_order(plugin_entries)
    for entry in ordered_entries:
        plugin_doc = entry["plugin_doc"]
        plugin_name = entry["plugin_name"]
        plugin_schema_version = entry["schema_version"]
        plugin_bidirectional = bool(plugin_doc.get("bidirectional", False))
        skip_rule_ids = entry["skip_rule_ids"]
        kind = entry["kind"]
        plugin_path = entry["path"]
        alias_name = entry["alias_name"]
        for raw_rule in plugin_doc.get("rules", []):
            try:
                if (
                    skip_rule_ids
                    and isinstance(raw_rule, dict)
                    and str(raw_rule.get("rule_id") or "").strip() in skip_rule_ids
                ):
                    continue
                compiled = _rule_from_plugin_rule(
                    plugin_name,
                    raw_rule,
                    schema_version=plugin_schema_version,
                    plugin_bidirectional=plugin_bidirectional,
                )
                _register_rule(rules_by_id, compiled, stats)
            except Exception as exc:
                rule_label = (
                    str(raw_rule.get("rule_id") or "?")
                    if isinstance(raw_rule, dict)
                    else "?"
                )
                if kind == "builtin":
                    _handle_error(
                        f"Invalid built-in plugin '{alias_name}': rule '{rule_label}': {exc}"
                    )
                elif kind == "inline":
                    _handle_error(f"Invalid inline custom rules: rule '{rule_label}': {exc}")
                else:
                    _handle_error(
                        f"Failed to load custom rule file '{plugin_path}': rule '{rule_label}': {exc}"
                    )

    rules_by_id = _apply_rule_overrides(
        rules_by_id=rules_by_id,
        overrides=cfg.get("plugins_overrides") or cfg.get("rule_overrides") or {},
        strict_validation=strict_validation,
        stats=stats,
        logger=log,
    )

    effective_rules: list[RuleDefinition] = []
    for rule in _sort_rules_canonical(rules_by_id.values()):
        if not rule.enabled:
            stats["rules_disabled"] += 1
            continue
        if rule.rule_id in disabled_rules:
            stats["rules_disabled"] += 1
            continue
        effective_rules.append(rule)

    stats["rules_loaded"] = len(effective_rules)

    dependency_issues = _detect_dependency_issues(
        plugin_dependencies,
        loaded_plugins=set(loaded_plugin_versions.keys()),
        cycle_issues=cycle_issues,
    )
    conflict_warnings = _detect_rule_conflicts(effective_rules)

    stats["plugin_files"] = dict(sorted(plugin_files.items()))
    stats["plugin_versions"] = dict(sorted(loaded_plugin_versions.items()))
    stats["plugin_schema_versions"] = dict(
        sorted(loaded_plugin_schema_versions.items())
    )
    stats["dependency_issues"] = dependency_issues
    stats["conflict_warnings"] = conflict_warnings

    for issue in dependency_issues:
        if issue.get("cycle"):
            msg = (
                "plugin dependency cycle: "
                + " -> ".join(issue.get("cycle"))
            )
        else:
            msg = (
                f"plugin dependency issue: {issue.get('plugin')} -> "
                f"{issue.get('missing')}"
            )
        if strict_validation:
            stats["errors"].append(msg)
        else:
            log.warning("bsg_plugin_dependency_issue", **issue)

    if strict_validation and conflict_warnings:
        for warning in conflict_warnings:
            stats["errors"].append(
                f"conflict: rules {warning['rule_a']} and {warning['rule_b']} overlap "
                f"on {warning['overlap']}"
            )

    cache_to_store = {
        "schema_version": _CACHE_SCHEMA_VERSION,
        "config_fingerprint": config_fingerprint,
        "source_hashes": source_hashes,
        "rules": [rule.to_cache_dict() for rule in effective_rules],
        "load_stats": {
            "enabled": enabled,
            "builtin_plugins_requested": stats.get("builtin_plugins_requested", 0),
            "builtin_plugins_loaded": stats.get("builtin_plugins_loaded", 0),
            "rules_loaded": stats.get("rules_loaded", 0),
            "rules_disabled": stats.get("rules_disabled", 0),
            "custom_inline_count": stats.get("custom_inline_count", 0),
            "custom_file_count": stats.get("custom_file_count", 0),
            "custom_dir_files": stats.get("custom_dir_files", 0),
            "custom_dir_rule_count": stats.get("custom_dir_rule_count", 0),
            "overrides_applied": stats.get("overrides_applied", 0),
            "shadowed_rules": list(stats.get("shadowed_rules", [])),
            "errors": list(stats.get("errors", [])),
            "plugin_versions": dict(stats.get("plugin_versions", {})),
            "plugin_schema_versions": dict(stats.get("plugin_schema_versions", {})),
            "plugin_files": dict(stats.get("plugin_files", {})),
            "dependency_issues": list(stats.get("dependency_issues", [])),
            "conflict_warnings": list(stats.get("conflict_warnings", [])),
        },
    }

    try:
        _write_cache(cache_path, cache_to_store)
    except Exception as exc:
        log.warning(
            "bsg_rule_cache_write_failed",
            cache_path=cache_path.as_posix(),
            error=str(exc),
        )

    return effective_rules, stats


def rules_fingerprint_for_config(
    rules_config: dict[str, Any] | None,
    root_path: Path,
) -> str:
    """Stable digest of the effective rules config + plugin source contents.

    Used to key AST cache variants: per-file rules stamp metadata onto
    entities before caching, so a changed rule set (plugin file edits,
    disabled_rules, builtin_plugins, plugins.overrides, custom_rules_dir
    contents) must produce a new variant or pre-rule entities resurface
    from cache.

    Returns "" when rules are disabled/absent or fingerprinting fails
    (callers treat "" as "no rules dimension in the variant").
    """
    if not rules_config or not bool(rules_config.get("enabled", False)):
        return ""
    try:
        _, stats = load_effective_rules(rules_config, Path(root_path), quiet=True)
    except Exception:
        return ""
    return str(stats.get("rules_fingerprint") or "")


def _to_relative_posix(file_path: str, root_path: Path | str) -> str:
    """Best-effort relative path normalization for glob matching."""
    file_path_str = str(file_path).replace('\\', '/')
    root_str = str(root_path).replace('\\', '/')
    if not root_str.endswith('/'):
        root_str += '/'
        
    # FAST PATH: String slicing avoids disk I/O
    if file_path_str.startswith(root_str):
        return file_path_str[len(root_str):]

    # Fallback for paths outside the root
    candidate = Path(file_path)
    if candidate.is_absolute():
        try:
            return candidate.resolve().relative_to(Path(root_path).resolve()).as_posix()
        except Exception:  # noqa: BLE001
            return candidate.as_posix()
    return candidate.as_posix()


def _pattern_matches_lower(text_lower: str, patterns_lower: tuple[str, ...]) -> bool:
    if not patterns_lower:
        return True
    for pattern_lower in patterns_lower:
        # Handle ** glob pattern (matches zero or more directory levels)
        if "**" in pattern_lower:
            # Convert **/*.py to */*.py and *.py and check both
            # This handles cases like **/pyproject.toml matching both
            # pyproject.toml and src/pyproject.toml
            pattern_variants = [
                pattern_lower,
                pattern_lower.replace("**/", ""),  # */pyproject.toml -> pyproject.toml
                pattern_lower.replace("**/", "*/"),  # keep the * prefix
            ]
            for variant in pattern_variants:
                if fnmatch.fnmatch(text_lower, variant):
                    return True
        elif fnmatch.fnmatch(text_lower, pattern_lower):
            return True
    return False


def _pattern_matches(text: str, patterns: tuple[str, ...]) -> bool:
    if not patterns:
        return True
    return _pattern_matches_lower(text.lower(), tuple(p.lower() for p in patterns))



def _matches_content_patterns(
    file_path: str,
    patterns: tuple[str, ...],
    graph: "GraphBackend",
    file_content_cache: dict[str, str],
    root_path: Path,
) -> bool:
    """Check if file content matches any of the given patterns.

    Args:
        file_path: Relative file path
        patterns: Tuple of patterns to match (case-insensitive substring match)
        graph: "GraphBackend" instance
        file_content_cache: Cache dict to avoid repeated file reads

    Returns:
        True if any pattern matches, False otherwise
    """
    if not patterns:
        return True

    # Check cache first to avoid repeated file I/O
    if file_path not in file_content_cache:
        try:
            full_path = root_path / file_path

            if not full_path.exists():
                file_content_cache[file_path] = ""
            else:
                content = full_path.read_text(encoding="utf-8", errors="ignore")
                file_content_cache[file_path] = content.lower()
        except Exception as exc:
            _LOGGER.debug(
                "content_pattern_read_failed",
                file_path=file_path,
                error=str(exc),
            )
            file_content_cache[file_path] = ""

    content_lower = file_content_cache[file_path]
    if not content_lower:
        return False

    # FIX 15: patterns are pre-lowered by the caller (RuleMatch._content_patterns_lower),
    # so no per-entity .lower() call needed here.
    for pattern in patterns:
        if pattern in content_lower:
            return True

    return False


def _entity_usn_tags(entity: Entity) -> set[str]:
    metadata = entity.metadata if isinstance(entity.metadata, dict) else {}
    tags = metadata.get("bsg.usn")
    if not isinstance(tags, list):
        return set()
    return {str(item).strip().lower() for item in tags if str(item).strip()}


def _tokenize_identifier(value: str) -> set[str]:
    if not value:
        return set()
    # FIX 17: use module-level compiled patterns instead of string literals
    with_spaces = _RE_CAMEL_BOUNDARY.sub(r"\1 \2", value)
    return {token for token in _RE_NON_ALNUM.split(with_spaces.lower()) if token}


def _path_token_set(rel_file_path: str) -> set[str]:
    tokens: set[str] = set()
    # FAST PATH: String split instead of Path.parts
    parts = rel_file_path.replace('\\', '/').split('/')
    for part in parts:
        if part and part != ".":
            tokens.update(_tokenize_identifier(part))
    return tokens


def _path_has_hint_tokens(rel_file_path: str, hints: set[str]) -> bool:
    return bool(_path_token_set(rel_file_path).intersection(hints))


def _semantic_tokens_for_entity(entity: Entity, rel_file_path: str) -> set[str]:
    tokens = _tokenize_identifier(entity.name)
    if entity.signature:
        tokens.update(_tokenize_identifier(entity.signature))
    tokens.update(_path_token_set(rel_file_path))
    return tokens


def _semantic_key_tokens(value: str) -> set[str]:
    return {
        token
        for token in _tokenize_identifier(value)
        if len(token) > 2 and token not in _KEY_TOKEN_STOPWORDS
    }


def _infer_semantic_tags(entity: Entity, rel_file_path: str) -> set[str]:
    tokens = _semantic_tokens_for_entity(entity, rel_file_path)
    
    # FAST PATH: String slicing instead of Path.suffix
    idx = rel_file_path.rfind('.')
    suffix = rel_file_path[idx:].lower() if idx != -1 else ""
    
    tags: set[str] = set()

    if entity.type in {
        EntityType.FUNCTION,
        EntityType.METHOD,
        EntityType.CLASS,
        EntityType.STRUCT,
        EntityType.INTERFACE,
        EntityType.ENTRY_POINT,
    } and (
        tokens.intersection(_API_HINT_TOKENS)
        or _path_has_hint_tokens(rel_file_path, _API_HINT_TOKENS)
    ):
        tags.add("ApiBoundary")

    # Decorator-based ApiBoundary detection: check entity metadata for
    # decorators that indicate an externally exposed API route, regardless
    # of the function name. This catches functions like `admin_action` that
    # are decorated with `@app.route` / `@router.get` / `@GetMapping`.
    if entity.type in {
        EntityType.FUNCTION,
        EntityType.METHOD,
        EntityType.CLASS,
        EntityType.ENTRY_POINT,
    } and "ApiBoundary" not in tags:
        metadata = entity.metadata if isinstance(entity.metadata, dict) else {}
        decorators = metadata.get("decorators")
        if isinstance(decorators, list):
            for dec in decorators:
                dec_str = str(dec).lower()
                if any(token in dec_str for token in _API_HINT_TOKENS):
                    tags.add("ApiBoundary")
                    break
                # Route decorator patterns not covered by _API_HINT_TOKENS
                if any(
                    pat in dec_str
                    for pat in ("@app.route", "@router.", "@api_view", "mapping", "endpoint")
                ):
                    tags.add("ApiBoundary")
                    break

    if tokens.intersection(_AUTH_HINT_TOKENS) or _path_has_hint_tokens(
        rel_file_path,
        _AUTH_HINT_TOKENS,
    ):
        tags.add("AuthMiddleware")

    if entity.type in {
        EntityType.CLASS,
        EntityType.STRUCT,
        EntityType.INTERFACE,
        EntityType.FIELD,
        EntityType.CONSTANT,
    } and tokens.intersection(_ORM_HINT_TOKENS):
        tags.add("Orm_Model")

    if entity.type in {
        EntityType.CLASS,
        EntityType.STRUCT,
        EntityType.INTERFACE,
        EntityType.SECTION,
        EntityType.SETTING,
        EntityType.CONSTANT,
        EntityType.VARIABLE,
    } and tokens.intersection(_ORM_HINT_TOKENS):
        tags.add("DatabaseSchema")

    if entity.type in {
        EntityType.VARIABLE,
        EntityType.CONSTANT,
        EntityType.SETTING,
        EntityType.FIELD,
        EntityType.PROPERTY,
        EntityType.SECTION,
    } and (
        tokens.intersection(_ENV_HINT_TOKENS)
        or (entity.name.isupper() and "_" in entity.name)
    ):
        tags.add("EnvironmentVariable")

    if suffix in _INFRA_FILE_SUFFIXES or _path_has_hint_tokens(
        rel_file_path,
        _INFRA_PATH_HINT_TOKENS,
    ):
        tags.add("InfrastructureConfig")

    if entity.type in {
        EntityType.FUNCTION,
        EntityType.METHOD,
        EntityType.VARIABLE,
        EntityType.CONSTANT,
        EntityType.FIELD,
        EntityType.PROPERTY,
    } and tokens.intersection(_DB_HINT_TOKENS):
        tags.add("DatabaseExecution")

    if entity.type in {EntityType.FUNCTION, EntityType.METHOD} and tokens.intersection(
        _LOOP_HINT_TOKENS
    ):
        tags.add("LoopStatement")

    if entity.type in {
        EntityType.FUNCTION,
        EntityType.METHOD,
        EntityType.VARIABLE,
        EntityType.CONSTANT,
        EntityType.FIELD,
        EntityType.CLASS,
        EntityType.STRUCT,
    } and tokens.intersection(_RESOURCE_HINT_TOKENS):
        tags.add("ResourceAllocation")

    if entity.type in {EntityType.FUNCTION, EntityType.METHOD} and tokens.intersection(
        _EXCEPTION_HINT_TOKENS
    ):
        tags.add("ExceptionHandler")
        tags.add("CatchClause")

    return tags


def _apply_semantic_usn_tags(graph: "GraphBackend", root_path: Path) -> int:
    updated = 0

    for entity_id in sorted(graph.entities):
        entity = graph.entities[entity_id]
        rel_file_path = _to_relative_posix(entity.file, root_path)
        inferred = _infer_semantic_tags(entity, rel_file_path)
        if not inferred:
            continue

        metadata = dict(entity.metadata or {})
        existing_raw = metadata.get("bsg.usn")
        existing = (
            {str(item) for item in existing_raw}
            if isinstance(existing_raw, list)
            else set()
        )
        merged = sorted(existing | inferred)

        new_type = entity.type
        merged_lower = [t.lower() for t in merged]
        if "infrastructureconfig" in merged_lower:
            new_type = EntityType.INFRASTRUCTURE_CONFIG
        elif "environmentvariable" in merged_lower:
            new_type = EntityType.ENVIRONMENT_VARIABLE

        if (
            isinstance(existing_raw, list)
            and sorted({str(item) for item in existing_raw}) == merged
            and new_type == entity.type
        ):
            continue

        metadata["bsg.usn"] = merged
        updated_entity = entity.model_copy(update={"metadata": metadata, "type": new_type})
        # update_entity keeps the graph's secondary indexes (_by_type/_by_file)
        # in sync on both backends.
        graph.update_entity(entity_id, updated_entity)

        updated += 1

    return updated


def _relationship_type_name(relation: Any) -> str:
    rel_type = getattr(relation, "type", "")
    if hasattr(rel_type, "name"):
        return _normalize_edge_name(str(rel_type.name))
    return _normalize_edge_name(str(rel_type))


def _relationship_sort_key(relation: Any) -> tuple[str, str, str, str]:
    """Canonical input-relationship order for deterministic derivations."""
    metadata = getattr(relation, "metadata", None)
    if isinstance(metadata, dict):
        metadata_key = repr(sorted((str(k), repr(v)) for k, v in metadata.items()))
    else:
        metadata_key = ""
    return (
        str(getattr(relation, "source_id", "")),
        str(getattr(relation, "target_id", "")),
        _relationship_type_name(relation),
        metadata_key,
    )


def _looks_like_cleanup_target(entity: Entity) -> bool:
    tokens = _tokenize_identifier(entity.name)
    if entity.signature:
        tokens.update(_tokenize_identifier(entity.signature))
    return bool(tokens.intersection(_CLEANUP_HINT_TOKENS))


def _derive_semantic_relations(graph: "GraphBackend") -> list[Relationship]:
    semantic_relations: list[Relationship] = []
    tags_by_entity = {
        entity_id: _entity_usn_tags(graph.entities[entity_id])
        for entity_id in sorted(graph.entities)
    }
    key_tokens_by_entity = {
        entity_id: _semantic_key_tokens(graph.entities[entity_id].name)
        for entity_id in sorted(graph.entities)
    }
    seen = {
        (str(rel.source_id), str(rel.target_id), _relationship_type_name(rel))
        for rel in graph.relationships
    }

    def _add(
        source_id: str, target_id: str, rel_type: RelationshipType, reason: str
    ) -> None:
        if source_id == target_id:
            return
        if source_id not in graph.entities or target_id not in graph.entities:
            return

        key = (source_id, target_id, rel_type.name)
        if key in seen:
            return

        seen.add(key)
        semantic_relations.append(
            Relationship(
                source_id=source_id,
                target_id=target_id,
                type=rel_type,
                metadata={"semantic": True, "reason": reason},
            )
        )

    for relation in sorted(graph.relationships, key=_relationship_sort_key):
        source_id = str(getattr(relation, "source_id", ""))
        target_id = str(getattr(relation, "target_id", ""))
        if source_id not in graph.entities or target_id not in graph.entities:
            continue

        source_tags = tags_by_entity.get(source_id, set())
        target_tags = tags_by_entity.get(target_id, set())
        rel_type_name = _relationship_type_name(relation)

        if rel_type_name in {"CALLS", "IMPORTS", "USES"}:
            if "apiboundary" in target_tags:
                _add(
                    source_id,
                    target_id,
                    RelationshipType.DEPENDS_ON_API,
                    "depends_on_api",
                )

            if "apiboundary" in source_tags and "authmiddleware" in target_tags:
                _add(
                    source_id, target_id, RelationshipType.WRAPPED_BY, "wrapped_by_auth"
                )

            if "loopstatement" in source_tags and "databaseexecution" in target_tags:
                # T15: forward CONTAINS (loop contains db) replaces the
                # deprecated CONTAINED_WITHIN inverse edge.
                _add(
                    source_id,
                    target_id,
                    RelationshipType.CONTAINS,
                    "db_inside_loop_call",
                )

            if "resourceallocation" in source_tags:
                target_entity = graph.get_entity(target_id)
                if target_entity is not None and _looks_like_cleanup_target(
                    target_entity
                ):
                    _add(
                        source_id,
                        target_id,
                        RelationshipType.CLEANED_BY,
                        "resource_cleanup_call",
                    )

            if (
                "environmentvariable" in source_tags
                and "infrastructureconfig" in target_tags
            ):
                # T15: forward READS (infra reads env) replaces the deprecated
                # REFERENCED_IN inverse edge.
                _add(
                    target_id,
                    source_id,
                    RelationshipType.READS,
                    "env_to_infra_reference",
                )

            if (
                "environmentvariable" in target_tags
                and "infrastructureconfig" in source_tags
            ):
                _add(
                    source_id,
                    target_id,
                    RelationshipType.READS,
                    "env_to_infra_reference",
                )

        if rel_type_name == "CONTAINS":
            if "loopstatement" in source_tags and "databaseexecution" in target_tags:
                # T15: the triggering CONTAINS edge already encodes this
                # relationship; keep the semantic marker via a forward-type
                # edge (deduped against the existing triple by _add).
                _add(
                    source_id,
                    target_id,
                    RelationshipType.CONTAINS,
                    "db_inside_loop_scope",
                )

    infra_entities = sorted(
        graph.entity_ids_by_type(EntityType.INFRASTRUCTURE_CONFIG)
    )
    env_entities = sorted(
        graph.entity_ids_by_type(EntityType.ENVIRONMENT_VARIABLE)
    )

    infra_token_index: dict[str, set[str]] = defaultdict(set)
    infra_tokens_by_id: dict[str, set[str]] = {}
    for infra_id in infra_entities:
        infra_tokens = key_tokens_by_entity.get(infra_id, set())
        infra_tokens_by_id[infra_id] = infra_tokens
        for token in infra_tokens:
            infra_token_index[token].add(infra_id)

    scored_env_cache: dict[tuple[str, ...], list[str]] = {}

    for env_id in env_entities:
        env_tokens = key_tokens_by_entity.get(env_id, set())
        env_key = tuple(sorted(env_tokens))
        best_infra = scored_env_cache.get(env_key)

        if best_infra is None:
            candidate_infra: set[str] = set()
            for token in env_tokens:
                candidate_infra.update(infra_token_index.get(token, set()))

            scored_candidates: list[tuple[int, str]] = []
            for infra_id in candidate_infra:
                infra_tokens = infra_tokens_by_id.get(infra_id, set())
                shared = env_tokens.intersection(infra_tokens)
                if not shared:
                    continue

                strong = {
                    token
                    for token in shared
                    if len(token) >= 4 and token not in _REFERENCED_IN_GENERIC_TOKENS
                }

                # Guardrails: require either multiple shared tokens or at least one
                # non-generic strong token to avoid REFERENCED_IN fan-out.
                if len(shared) < 2 and not strong:
                    continue

                score = (len(shared) * 10) + len(strong)
                scored_candidates.append((score, infra_id))

            best_infra = [
                infra_id
                for _, infra_id in sorted(
                    scored_candidates, key=lambda item: (-item[0], item[1])
                )[:3]
            ]
            scored_env_cache[env_key] = best_infra

        for infra_id in best_infra:
            # T15: forward READS (infra reads env) replaces the deprecated
            # REFERENCED_IN inverse edge.
            _add(infra_id, env_id, RelationshipType.READS, "env_name_overlap")

    # T04 (batho-calibrate): tag-driven annotation-edge derivations — plugin
    # tags, bsg.edge_hints, family similarity, TESTED_BY, rationale residual.
    # Shares `seen` so derived edges dedupe against extracted AND overlay edges.
    semantic_relations.extend(
        _derive_tag_driven_relations(
            graph, seen, tags_by_entity, key_tokens_by_entity
        )
    )

    return semantic_relations


# ---------------------------------------------------------------------------
# T04 (batho-calibrate): Tag-driven edge derivation layer
# ---------------------------------------------------------------------------
# Tag/metadata -> annotation-edge derivations. The `_EDGE_DERIVATIONS`
# registry declares confidence + reason per edge type; the four hand-coded
# passes below do the actual matching/selection:
#   pass 4 enclosing_or_nearest — smallest enclosing FUNCTION/METHOD/CLASS in
#       the same file, else the immediately-following symbol (mirrors the
#       extractor's rationale target chain; only fires when no extracted edge
#       already exists — dedupe via `seen`)
#   pass 2 same_family_topk     — directory-bounded top-K pairs within a family
#   pass 3 name_affinity        — computed TESTED_BY (test_<stem> naming +
#       optional existing IMPORTS/CALLS/USES link as affinity evidence)
#   pass 1 edge_hints           — explicit bsg.edge_hints metadata resolution
# All emitted edges are annotation-class (excluded from structural clustering
# by default-deny whitelist) and INFERRED confidence.
_EDGE_HINT_MAX_PER_SOURCE = 50
_FAMILY_EDGE_MAX_DEGREE = 5
_FAMILY_MAX_GROUP = 200
_EDGE_HINT_CONFIDENCE = 0.75
_FAMILY_TAG_CONFIDENCE = 0.80
_FAMILY_IMPLICIT_CONFIDENCE = 0.65
_TESTED_BY_CONFIDENCE = 0.85
_TESTED_BY_NAME_ONLY_CONFIDENCE = 0.65
_RATIONALE_RESIDUAL_CONFIDENCE = 0.75
_HINT_TARGET_MAX = 10

_RATIONALE_RESIDUAL_TARGET_TYPES: frozenset[EntityType] = frozenset(
    {EntityType.FUNCTION, EntityType.METHOD, EntityType.CLASS}
)


@dataclass(frozen=True)
class _EdgeDerivation:
    """Declared confidence + reason for a derived annotation edge type.

    NOTE: this registry is a lookup table only — dispatch is the hand-coded
    pass loops below (edge_hints, same_family_topk, name_affinity,
    enclosing_or_nearest). Adding a new derivation requires wiring a pass,
    not just a registry row.
    """

    edge_type: RelationshipType
    confidence: float
    reason: str


_EDGE_DERIVATIONS: tuple[_EdgeDerivation, ...] = (
    _EdgeDerivation(
        RelationshipType.RATIONALE_FOR,
        _RATIONALE_RESIDUAL_CONFIDENCE,
        "plugin_rationale_tag",
    ),
    # Two SEMANTICALLY_SIMILAR_TO rows would collide in an edge_type-keyed
    # dict — the family pass carries conf+reason in its bucket instead and
    # only TESTED_BY / RATIONALE_FOR read this registry.
    _EdgeDerivation(
        RelationshipType.SEMANTICALLY_SIMILAR_TO,
        _FAMILY_TAG_CONFIDENCE,
        "plugin_family_tag",
    ),
    _EdgeDerivation(
        RelationshipType.TESTED_BY,
        _TESTED_BY_CONFIDENCE,
        "test_naming_affinity",
    ),
)


def _file_stem_lower(fpath: str) -> str:
    """Lowercased file stem (no dir, no extension) — `a/test_foo.py` -> `test_foo`."""
    base = fpath.rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[0].lower()


def _test_name_bases(entity: Entity) -> set[str]:
    """Convention names a test entity may cover: test_foo -> foo, foo_test -> foo,
    foo.test.py / foo.spec.ts -> foo (applied to file stem AND entity name)."""
    bases: set[str] = set()
    for raw in (_file_stem_lower(getattr(entity, "file", "") or ""), str(entity.name).lower()):
        if not raw:
            continue
        if raw.startswith("test_"):
            bases.add(raw[len("test_"):])
        if raw.endswith("_test"):
            bases.add(raw[: -len("_test")])
        for marker in (".test", ".spec"):
            # Anchor: marker must be a full dot-segment — `foo.test`,
            # `foo.test.util` match; `foo.testdata`/`a.specular` do not.
            if raw.endswith(marker):
                bases.add(raw[: -len(marker)])
            elif marker + "." in raw:
                bases.add(raw.split(marker + ".")[0])
    return {b for b in bases if b}


def _resolve_hint_targets(
    hint: dict[str, Any],
    graph: "GraphBackend",
    fqn_index: dict[str, list[str]] | None = None,
    pattern_cache: dict[str, list[str]] | None = None,
) -> list[str]:
    """Resolve one bsg.edge_hints entry to target entity ids (deterministic, capped).

    `fqn_index` / `pattern_cache` are pass-level memoization built once per
    derivation run — without them every hint linearly scans all entities.
    """
    if hint.get("target_entity_id"):
        tid = str(hint["target_entity_id"])
        return [tid] if tid in graph.entities else []
    if hint.get("target_fqn"):
        val = str(hint["target_fqn"])
        return sorted((fqn_index or {}).get(val, ()))[:_HINT_TARGET_MAX]
    if hint.get("target_name_pattern"):
        pat = str(hint["target_name_pattern"]).lower()
        if pattern_cache is not None and pat in pattern_cache:
            return pattern_cache[pat]
        hits = sorted(
            eid
            for eid, e in graph.entities.items()
            if fnmatch.fnmatchcase(str(e.name).lower(), pat)
        )[:_HINT_TARGET_MAX]
        if pattern_cache is not None:
            pattern_cache[pat] = hits
        return hits
    return []


def _rationale_residual_target(
    eid: str, ent: Entity, file_members: list[tuple[str, Entity]]
) -> str | None:
    """Smallest enclosing FUNCTION/METHOD/CLASS, else nearest following symbol —
    mirrors the extractor's `_rationale_target_id` chain for tags applied
    post-extraction (plugins see what extraction could not)."""
    best_enclosing: str | None = None
    best_span: int | None = None
    best_following: str | None = None
    best_gap: int | None = None
    for tid, cand in file_members:
        if tid == eid or cand.type not in _RATIONALE_RESIDUAL_TARGET_TYPES:
            continue
        if cand.start_line <= ent.start_line <= cand.end_line:
            span = cand.end_line - cand.start_line
            if best_span is None or span < best_span or (
                span == best_span and tid < str(best_enclosing)
            ):
                best_enclosing, best_span = tid, span
        elif cand.start_line > ent.end_line:
            gap = cand.start_line - ent.end_line
            if best_gap is None or gap < best_gap or (
                gap == best_gap and tid < str(best_following)
            ):
                best_following, best_gap = tid, gap
    return best_enclosing or best_following


def _derive_tag_driven_relations(
    graph: "GraphBackend",
    seen: set[tuple[str, str, str]],
    tags_by_entity: dict[str, set[str]],
    key_tokens_by_entity: dict[str, set[str]],
) -> list[Relationship]:
    """Materialize declared annotation edges from plugin-applied tags/metadata.

    Registry-driven (`_EDGE_DERIVATIONS`) plus explicit `metadata["bsg.edge_hints"]`
    resolution — plugins mint declarative edges via the existing `metadata`
    action with no schema change. Hint types are restricted to
    ANNOTATION_RELATIONS so a generated rule can never forge structural edges.
    """
    derivations = {d.edge_type: d for d in _EDGE_DERIVATIONS}
    out: list[Relationship] = []

    def _emit(source_id: str, target_id: str, rel_type: RelationshipType, reason: str, confidence: float) -> bool:
        if source_id == target_id:
            return False
        if source_id not in graph.entities or target_id not in graph.entities:
            return False
        key = (source_id, target_id, rel_type.name)
        if key in seen:
            return False
        seen.add(key)
        out.append(
            Relationship(
                source_id=source_id,
                target_id=target_id,
                type=rel_type,
                metadata={
                    "semantic": True,
                    "edge_class": "annotation",
                    "source": "tag_postpass",
                    "reason": reason,
                },
                confidence=confidence,
            )
        )
        return True

    # File grouping shared by the enclosing_or_nearest selector.
    ents_by_file: dict[str, list[tuple[str, Entity]]] = defaultdict(list)
    for eid in sorted(graph.entities):
        ent = graph.entities[eid]
        ents_by_file[getattr(ent, "file", "") or ""].append((eid, ent))
    for members in ents_by_file.values():
        members.sort(key=lambda item: (item[1].start_line, item[0]))

    # --- Pass 1: explicit bsg.edge_hints (declarative, annotation-only) ---
    # RUL-06: one-time indexes — without them each hint linearly scans all
    # entities (O(hints × N), quadratic when hints ~ N).
    fqn_index: dict[str, list[str]] = defaultdict(list)
    for _eid in sorted(graph.entities):
        _ent = graph.entities[_eid]
        fqn_index[getattr(_ent, "fqn", "")].append(_eid)
    pattern_cache: dict[str, list[str]] = {}
    for eid in sorted(graph.entities):
        ent = graph.entities[eid]
        md = ent.metadata if isinstance(ent.metadata, dict) else {}
        # RUL-04: same quarantine guard as passes 2-4 — a quarantined source
        # must not emit edges, nor a quarantined target receive them.
        if entity_is_quarantined(eid, md):
            continue
        hints = md.get("bsg.edge_hints")
        if not isinstance(hints, list):
            continue
        resolved = 0
        for hint in hints:
            if resolved >= _EDGE_HINT_MAX_PER_SOURCE:
                break
            if not isinstance(hint, dict):
                continue
            type_name = str(hint.get("type") or "").upper()
            rel_type = next(
                (t for t in ANNOTATION_RELATIONS if t.name == type_name), None
            )
            if rel_type is None:
                continue  # annotation-only: structural type names are rejected
            confidence = _EDGE_HINT_CONFIDENCE
            raw_conf = hint.get("confidence")
            if isinstance(raw_conf, (int, float)):
                confidence = max(0.1, min(0.95, float(raw_conf)))
            for tid in _resolve_hint_targets(hint, graph, fqn_index, pattern_cache):
                if resolved >= _EDGE_HINT_MAX_PER_SOURCE:
                    break
                tmd = graph.entities[tid].metadata
                if not isinstance(tmd, dict):
                    tmd = {}
                if entity_is_quarantined(tid, tmd):
                    continue
                if _emit(eid, tid, rel_type, "edge_hint", confidence):
                    resolved += 1

    # --- Pass 2: semantic-family similarity (directory-bounded, top-K) ---
    families: dict[str, tuple[float, list[str]]] = {}
    for eid in sorted(graph.entities):
        ent = graph.entities[eid]
        md = ent.metadata if isinstance(ent.metadata, dict) else {}
        if entity_is_quarantined(eid, md):
            continue  # ghosts/noise never enter similarity edges
        fam_val = md.get("bsg.semantic_family")
        fams: list[str] = (
            [str(fam_val)]
            if isinstance(fam_val, str) and fam_val.strip()
            else [str(v) for v in fam_val if str(v).strip()]
            if isinstance(fam_val, list)
            else []
        )
        for fam in fams:
            key = f"key::{fam.strip()}"
            conf, _reason, members = families.get(
                key, (_FAMILY_TAG_CONFIDENCE, "plugin_family_tag", [])
            )
            members.append(eid)
            families[key] = (conf, "plugin_family_tag", members)
        if not fams and "semantic_family" in tags_by_entity.get(eid, set()):
            conf, _reason, members = families.get(
                "__tag__", (_FAMILY_IMPLICIT_CONFIDENCE, "family_tag_no_key", [])
            )
            members.append(eid)
            families["__tag__"] = (conf, "family_tag_no_key", members)

    for fam_key in sorted(families):
        # RUL-03: the reason rides with the bucket — the edge_type-keyed
        # derivations dict collapsed the two SEMANTICALLY_SIMILAR_TO rows,
        # so an explicit-key family would have been stamped
        # 'family_tag_no_key' instead of 'plugin_family_tag'.
        fam_conf, fam_reason, members = families[fam_key]
        by_scope: dict[str, list[str]] = defaultdict(list)
        for eid in members:
            fpath = getattr(graph.entities[eid], "file", "") or ""
            scope = fpath.rsplit("/", 1)[0] if "/" in fpath else "."
            by_scope[scope].append(eid)
        for scope in sorted(by_scope):
            scoped = sorted(by_scope[scope])[:_FAMILY_MAX_GROUP]
            if len(scoped) < 2:
                continue
            scored: list[tuple[int, str, str]] = []
            for i, a in enumerate(scoped):
                ta = key_tokens_by_entity.get(a, set())
                for b in scoped[i + 1:]:
                    shared = len(ta & key_tokens_by_entity.get(b, set()))
                    if shared:
                        scored.append((shared, a, b))
            scored.sort(key=lambda s: (-s[0], s[1], s[2]))
            degree: dict[str, int] = {}
            for _shared, a, b in scored:
                if (
                    degree.get(a, 0) >= _FAMILY_EDGE_MAX_DEGREE
                    or degree.get(b, 0) >= _FAMILY_EDGE_MAX_DEGREE
                ):
                    continue
                if _emit(
                    a, b,
                    RelationshipType.SEMANTICALLY_SIMILAR_TO,
                    fam_reason,
                    fam_conf,
                ):
                    degree[a] = degree.get(a, 0) + 1
                    degree[b] = degree.get(b, 0) + 1

    # --- Pass 3: TESTED_BY (computed naming + import/call affinity) ---
    deriv = derivations[RelationshipType.TESTED_BY]
    direct: set[tuple[str, str]] = {
        (str(r.source_id), str(r.target_id))
        for r in graph.relationships
        if _relationship_type_name(r) in {"IMPORTS", "CALLS", "USES"}
    }
    name_index: dict[str, list[str]] = defaultdict(list)
    stem_index: dict[str, list[str]] = defaultdict(list)
    for eid in sorted(graph.entities):
        ent = graph.entities[eid]
        name_index[str(ent.name).lower()].append(eid)
        stem = _file_stem_lower(getattr(ent, "file", "") or "")
        if stem:
            stem_index[stem].append(eid)

    for eid in sorted(graph.entities):
        ent = graph.entities[eid]
        md = ent.metadata if isinstance(ent.metadata, dict) else {}
        if entity_is_quarantined(eid, md):
            continue
        bases = _test_name_bases(ent)
        if not bases:
            continue
        targets: set[str] = set()
        for base in bases:
            targets.update(name_index.get(base, ()))
            targets.update(stem_index.get(base, ()))
        for tid in sorted(targets)[:_EDGE_HINT_MAX_PER_SOURCE]:
            tgt = graph.entities[tid]
            if _test_name_bases(tgt):
                continue  # never link test -> test
            tmd = tgt.metadata if isinstance(tgt.metadata, dict) else {}
            if entity_is_quarantined(tid, tmd):
                continue  # never link test -> ghost/noise
            conf = (
                deriv.confidence
                if (eid, tid) in direct
                else _TESTED_BY_NAME_ONLY_CONFIDENCE
            )
            _emit(eid, tid, RelationshipType.TESTED_BY, deriv.reason, conf)

    # --- Pass 4: rationale residual (plugin tags extraction could not see) ---
    deriv = derivations[RelationshipType.RATIONALE_FOR]
    rationale_sources = {s for s, _t, ty in seen if ty == "RATIONALE_FOR"}
    for eid in sorted(graph.entities):
        if eid in rationale_sources:
            continue
        ent = graph.entities[eid]
        md = ent.metadata if isinstance(ent.metadata, dict) else {}
        if entity_is_quarantined(eid, md):
            continue  # quarantined comments/docs never emit rationale edges
        if not md.get("bsg.rationale") and "rationale" not in tags_by_entity.get(
            eid, set()
        ):
            continue
        target = _rationale_residual_target(
            eid, ent, ents_by_file.get(getattr(ent, "file", "") or "", [])
        )
        if target:
            _emit(
                eid, target, RelationshipType.RATIONALE_FOR,
                deriv.reason, deriv.confidence,
            )

    return out


def _append_semantic_relations(
    graph: "GraphBackend", relations: list[Relationship]
) -> int:
    if not relations:
        return 0

    existing = {
        (str(rel.source_id), str(rel.target_id), _relationship_type_name(rel))
        for rel in graph.relationships
    }

    added = 0
    for relation in relations:
        key = (
            relation.source_id,
            relation.target_id,
            _relationship_type_name(relation),
        )
        if key in existing:
            continue

        existing.add(key)
        graph.add_relationship(relation)
        added += 1

    return added


def _target_matches_filters(
    target_entity: Entity | None,
    matcher: ASTEdgeMatcher,
    get_entity_tags_fn = None,
) -> bool:
    if target_entity is None:
        if (
            matcher.target_entity_types
            or matcher.target_usn_tags_any
            or matcher.target_name_patterns
            or matcher.target_metadata_equals
        ):
            return False
        return True

    if matcher.target_entity_types:
        entity_type = str(target_entity.type).lower()
        if (
            "*" not in matcher._target_entity_types_set
            and entity_type not in matcher._target_entity_types_set
        ):
            return False

    if matcher.target_usn_tags_any:
        if get_entity_tags_fn is not None:
            target_tags = get_entity_tags_fn(target_entity.id, target_entity)
        else:
            target_tags = _entity_usn_tags(target_entity)
        if not target_tags.intersection(matcher._target_usn_tags_any_set):
            return False

    if matcher.target_name_patterns and not _pattern_matches_lower(
        target_entity.name.lower(), matcher._target_name_patterns_lower
    ):
        return False

    if matcher.target_metadata_equals:
        target_meta = target_entity.metadata or {}
        for key, expected in matcher.target_metadata_equals:
            if target_meta.get(key) != expected:
                return False

    return True


def _count_edge_matches(
    entity_id: str,
    matcher: ASTEdgeMatcher,
    graph: "GraphBackend",
    outbound: dict[str, list[Any]],
    inbound: dict[str, list[Any]],
    get_entity_tags_fn = None,
) -> int:
    candidates: list[tuple[Any, str]] = []
    if matcher.direction == "outbound":
        candidates.extend(
            (relation, str(getattr(relation, "target_id", "")))
            for relation in outbound.get(entity_id, [])
        )
    elif matcher.direction == "inbound":
        candidates.extend(
            (relation, str(getattr(relation, "source_id", "")))
            for relation in inbound.get(entity_id, [])
        )
    else:
        candidates.extend(
            (relation, str(getattr(relation, "target_id", "")))
            for relation in outbound.get(entity_id, [])
        )
        candidates.extend(
            (relation, str(getattr(relation, "source_id", "")))
            for relation in inbound.get(entity_id, [])
        )

    count = 0
    for relation, other_id in candidates:
        rel_type_name = _normalize_edge_name(
            relation.type.name if hasattr(relation.type, "name") else str(relation.type)
        )
        if rel_type_name != matcher.edge:
            continue

        target_entity = graph.get_entity(other_id)
        if _target_matches_filters(target_entity, matcher, get_entity_tags_fn):
            count += 1

    return count


def _matches_ast_edges(
    entity_id: str,
    match: RuleMatch,
    graph: "GraphBackend",
    outbound: dict[str, list[Any]],
    inbound: dict[str, list[Any]],
    get_entity_tags_fn = None,
) -> bool:
    for matcher in match.ast_edges_all:
        if (
            _count_edge_matches(entity_id, matcher, graph, outbound, inbound, get_entity_tags_fn)
            < matcher.min_count
        ):
            return False

    if match.ast_edges_any:
        for matcher in match.ast_edges_any:
            if (
                _count_edge_matches(entity_id, matcher, graph, outbound, inbound, get_entity_tags_fn)
                >= matcher.min_count
            ):
                return True
        return False

    return True



def _evaluate_metadata_condition(
    metadata: dict[str, Any], cond: MetadataCondition
) -> bool:
    """Evaluate a single metadata condition. Unknown operators fail-safe to False."""

    value = metadata.get(cond.key)

    if cond.operator == "exists":
        return value is not None
    if cond.operator == "length_gt":
        return isinstance(value, str) and len(value) > int(cond.value)
    if cond.operator == "length_lt":
        return isinstance(value, str) and len(value) < int(cond.value)
    if cond.operator == "contains_any":
        if not isinstance(value, str) or not isinstance(cond.value, (list, tuple)):
            return False
        return any(str(marker) in value for marker in cond.value)
    if cond.operator == "contains_all":
        if not isinstance(value, str) or not isinstance(cond.value, (list, tuple)):
            return False
        return all(str(marker) in value for marker in cond.value)
    if cond.operator == "in":
        if not isinstance(cond.value, (list, tuple, set)):
            return False
        return value in cond.value
    if cond.operator == "not_in":
        if not isinstance(cond.value, (list, tuple, set)):
            return False
        return value not in cond.value
    if cond.operator == "eq":
        return value == cond.value
    if cond.operator == "neq":
        return value != cond.value
    if cond.operator == "regex_match":
        if not isinstance(value, str):
            return False
        # FIX 16: use the pre-compiled regex (compiled once in __post_init__).
        # _compiled_regex is None when the pattern was invalid — fail-safe False.
        compiled = cond._compiled_regex
        if compiled is None:
            return False
        return compiled.search(value) is not None
    return False


def _matches_metadata_conditions(
    entity: Entity,
    conditions: tuple[MetadataCondition, ...],
) -> bool:
    """Check if entity metadata matches all conditions."""
    metadata = entity.metadata or {}
    for cond in conditions:
        if not _evaluate_metadata_condition(metadata, cond):
            return False
    return True


def _matches_when_clause(entity: Entity, clause: WhenClause) -> bool:
    """Evaluate an action `when` gate against an entity's metadata."""

    if clause.is_empty:
        return True
    metadata = entity.metadata or {}
    if clause.all_ and not all(
        _evaluate_metadata_condition(metadata, c) for c in clause.all_
    ):
        return False
    if clause.any_ and not any(
        _evaluate_metadata_condition(metadata, c) for c in clause.any_
    ):
        return False
    return True


def _matches_regex_patterns(
    entity: Entity,
    rel_file_path: str,
    matchers: tuple[RegexMatcher, ...],
    compiled_cache: dict[tuple[str, bool], re.Pattern[str]],
) -> tuple[bool, "re.Match[str] | None"]:
    """All regex matchers must match (AND semantics).

    Returns ``(matched, first_match)`` — the match object of the FIRST
    declared matcher when all matched (the capture source for metadata
    value templating, T36), else ``(False, None)``. The match is reused,
    never re-scanned.
    """

    if not matchers:
        return True, None

    first_match = None
    for index, matcher in enumerate(matchers):
        flags = re.IGNORECASE if matcher.case_insensitive else 0
        key = (matcher.pattern, matcher.case_insensitive)
        compiled = compiled_cache.get(key)
        if compiled is None:
            try:
                compiled = re.compile(matcher.pattern, flags)
            except re.error:
                return False, None
            compiled_cache[key] = compiled

        if matcher.target == "name":
            target_value = entity.name
        elif matcher.target == "file_path":
            target_value = rel_file_path
        elif matcher.target == "signature":
            target_value = entity.signature or ""
        elif matcher.target == "metadata" and matcher.metadata_key:
            raw = (entity.metadata or {}).get(matcher.metadata_key)
            target_value = "" if raw is None else str(raw)
        else:
            return False, None

        found = compiled.search(target_value)
        if found is None:
            return False, None
        if index == 0:
            first_match = found

    return True, first_match


def _matches_rule(
    rule: RuleDefinition,
    entity_id: str,
    entity: Entity,
    rel_file_path: str,
    graph: "GraphBackend",
    outbound: dict[str, list[Any]],
    inbound: dict[str, list[Any]],
    file_content_cache: dict[str, str],
    regex_cache: dict[tuple[str, bool], re.Pattern[str]] | None = None,
    entity_type_lower: str | None = None,
    entity_name_lower: str | None = None,
    rel_file_path_lower: str | None = None,
    entity_tags: set[str] | None = None,
    get_entity_tags_fn = None,
    root_path: Path | None = None,
    regex_match_out: "list[re.Match[str] | None] | None" = None,
) -> bool:
    if rule.match.entity_types:
        ent_type = entity_type_lower if entity_type_lower is not None else str(entity.type).lower()
        if (
            "*" not in rule.match._entity_types_set
            and ent_type not in rule.match._entity_types_set
        ):
            return False

    if rule.match.usn_tags_any:
        ent_tags = entity_tags if entity_tags is not None else _entity_usn_tags(entity)
        if not ent_tags.intersection(rule.match._usn_tags_any_set):
            return False

    if rule.match.name_patterns:
        ent_name = entity_name_lower if entity_name_lower is not None else entity.name.lower()
        if not _pattern_matches_lower(ent_name, rule.match._name_patterns_lower):
            return False

    if rule.match.file_patterns:
        fp_lower = rel_file_path_lower if rel_file_path_lower is not None else rel_file_path.lower()
        if not _pattern_matches_lower(fp_lower, rule.match._file_patterns_lower):
            return False

    if rule.match.regex_patterns:
        local_cache = regex_cache if regex_cache is not None else {}
        matched, first_match = _matches_regex_patterns(
            entity, rel_file_path, rule.match.regex_patterns, local_cache
        )
        if not matched:
            return False
        if regex_match_out is not None:
            regex_match_out.append(first_match)

    if rule.match.content_patterns:
        if not _matches_content_patterns(
            rel_file_path,
            rule.match._content_patterns_lower,
            graph,
            file_content_cache,
            root_path if root_path is not None else Path("."),
        ):
            return False

    if not _matches_ast_edges(entity_id, rule.match, graph, outbound, inbound, get_entity_tags_fn):
        return False

    if rule.match.metadata_conditions:
        if not _matches_metadata_conditions(entity, rule.match.metadata_conditions):
            return False

    # Bidirectional matchers (v2)
    if rule.match.gap_entity_types:
        ent_type = entity_type_lower if entity_type_lower is not None else str(entity.type).lower()
        if ent_type not in rule.match._gap_entity_types_lower:
            return False

    if rule.match.has_raw_content is not None:
        has_raw = entity.raw_content is not None
        if has_raw != rule.match.has_raw_content:
            return False

    if rule.match.has_coverage_gap is not None:
        if entity.start_byte > entity.end_byte:
            return False
        # Check if entity has coverage gap (end_byte - start_byte != raw_content length)
        if entity.raw_content is None and entity.raw_bytes is None:
            return False
        byte_length = len(entity.raw_bytes) if entity.raw_bytes is not None else len(entity.raw_content.encode("utf-8"))
        has_gap = (entity.end_byte - entity.start_byte) != byte_length
        if has_gap != rule.match.has_coverage_gap:
            return False

    if rule.match.byte_range_start is not None:
        if entity.start_byte < rule.match.byte_range_start:
            return False

    if rule.match.byte_range_end is not None:
        if entity.end_byte > rule.match.byte_range_end:
            return False

    if rule.match._compiled_hash_pattern is not None:
        if not entity.content_hash:
            return False
        if not rule.match._compiled_hash_pattern.search(entity.content_hash):
            return False

    return True



def _derive_scope_tier(entity: Entity) -> str:
    """Map entity shape to one of GLOBAL/MODULE/CLASS/LOCAL tiers."""

    if entity.type in {
        EntityType.MODULE,
        EntityType.NAMESPACE,
        EntityType.ENTRY_POINT,
        EntityType.DOCUMENT,
    }:
        return "GLOBAL"

    if entity.type in {
        EntityType.CLASS,
        EntityType.STRUCT,
        EntityType.INTERFACE,
        EntityType.TRAIT,
        EntityType.ENUM,
        EntityType.SECTION,
    }:
        return "MODULE"

    if entity.type in {EntityType.METHOD, EntityType.FIELD, EntityType.PROPERTY}:
        return "CLASS"

    if entity.parent_id:
        return "LOCAL"

    return "MODULE"


def _derive_service_tag(rel_file_path: str) -> str | None:
    # FAST PATH: String split instead of Path.parts
    parts = [part for part in rel_file_path.replace('\\', '/').split('/') if part and part != "."]
    if not parts:
        return None

    for marker in ("services", "service", "apps", "modules"):
        if marker in parts:
            idx = parts.index(marker)
            if idx + 1 < len(parts):
                return parts[idx + 1]

    if len(parts) >= 2 and parts[0] in {"backend", "frontend", "api"}:
        return parts[1]

    return None


def _capture_group_text(match: "re.Match[str]", ref: "str | int") -> str:
    """Text of a capture group; non-participating groups substitute empty."""
    try:
        text = match.group(ref)
    except (IndexError, KeyError):
        return ""
    return text or ""


def _substitute_capture_refs(value: str, match: "re.Match[str] | None") -> str:
    """Substitute ``{1}``/``{name}`` capture references in a metadata value.

    ``{{``/``}}`` escape literal braces; a reference to a group that did not
    participate in the match substitutes as empty string. Values without
    brace references never reach here (callers gate on ``"{" in value``),
    and load-time validation guarantees every reference is addressable by
    the rule's first regex pattern — unparseable input is left literal as a
    defensive fallback only.
    """
    if match is None:
        return value
    out: list[str] = []
    i = 0
    n = len(value)
    while i < n:
        ch = value[i]
        if ch == "{":
            if value.startswith("{{", i):
                out.append("{")
                i += 2
                continue
            end = value.find("}", i + 1)
            if end > i + 1:
                ref = value[i + 1 : end]
                if ref.isdigit():
                    out.append(_capture_group_text(match, int(ref)))
                    i = end + 1
                    continue
                if ref and _CAPTURE_REF_NAME_RE.fullmatch(ref) and ref in match.re.groupindex:
                    out.append(_capture_group_text(match, ref))
                    i = end + 1
                    continue
            out.append("{")
            i += 1
        elif ch == "}":
            if value.startswith("}}", i):
                out.append("}")
                i += 2
            else:
                out.append("}")
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


class _CaptureReferenceError(ValueError):
    """T36: a metadata action value references captures the rule's first
    regex pattern cannot supply — a load-time validation failure, never a
    silent empty substitution at apply time."""


def _validate_group_ref(
    rule_id: str, key: str, ref: str, compiled: re.Pattern[str],
) -> None:
    """One capture reference must be addressable by the first pattern."""
    if ref.isdigit():
        index = int(ref)
        if index == 0:
            raise _CaptureReferenceError(
                f"rule '{rule_id}': metadata '{key}' references {{0}} — "
                "group numbering starts at 1 (the whole match is not "
                "addressable)"
            )
        if index > compiled.groups:
            raise _CaptureReferenceError(
                f"rule '{rule_id}': metadata '{key}' references {{{index}}} "
                f"but the rule's first regex pattern defines only "
                f"{compiled.groups} capture group(s)"
            )
        return
    if ref not in compiled.groupindex:
        raise _CaptureReferenceError(
            f"rule '{rule_id}': metadata '{key}' references {{{ref}}} but "
            "the rule's first regex pattern defines no such named group"
        )


def _validate_value_captures(
    rule_id: str, key: str, value: str, compiled: re.Pattern[str],
) -> None:
    """Scan one metadata value for well-formed capture references."""
    i = 0
    n = len(value)
    while i < n:
        if value[i] != "{":
            i += 1  # a bare '}' is always literal
            continue
        if value.startswith("{{", i):
            i += 2
            continue
        end = value.find("}", i + 1)
        ref = value[i + 1 : end] if end > i + 1 else None
        if ref is None or not _CAPTURE_REF_BODY_RE.fullmatch(ref):
            raise _CaptureReferenceError(
                f"rule '{rule_id}': metadata '{key}' has a malformed brace "
                f"reference in {value!r} — use {{1}}/{{name}} and escape "
                "literal braces as {{ and }}"
            )
        _validate_group_ref(rule_id, key, ref, compiled)
        i = end + 1


def _validate_capture_references(
    rule_id: str,
    metadata_values: dict[str, Any],
    regex_patterns: tuple[RegexMatcher, ...],
) -> None:
    """Load-time gate for capture-group templating (T36 F1.4/F1.6).

    Fails fast on: a brace reference with no `regex_patterns` declared,
    ``{0}``, positional references beyond the first pattern's group count,
    unknown named-group references, and malformed braces. Regex patterns
    themselves are compiled here read-only; pattern validity is reported by
    the existing structural pass, so an uncompilable pattern defers to it
    rather than raising twice.
    """
    templated = [
        (key, value) for key, value in sorted(metadata_values.items())
        if isinstance(value, str) and "{" in value
    ]
    if not templated:
        return
    if not regex_patterns:
        key, _value = templated[0]
        raise _CaptureReferenceError(
            f"rule '{rule_id}': metadata '{key}' uses a capture reference "
            "but the rule declares no regex_patterns"
        )
    try:
        compiled = re.compile(
            regex_patterns[0].pattern,
            re.IGNORECASE if regex_patterns[0].case_insensitive else 0,
        )
    except re.error:
        return
    for key, value in templated:
        _validate_value_captures(rule_id, key, value, compiled)


class _RuleApplyState(dict):
    """Per-entity tag cache carrying ownership + verification context.

    A dict subclass keeps the public ``_apply_rule_actions`` positional
    signature unchanged (Wave 1D isolation tests monkeypatch it) while giving
    the action engine out-of-band state: ``owned_keys`` implements
    first-writer-wins scalar metadata ownership, ``coverage_reports`` carries
    the per-file grouping used by ``verify_coverage``.
    """

    def __init__(
        self,
        initial: dict[str, set[str]] | None = None,
        *,
        owned_keys: set[str] | None = None,
        coverage_reports: dict[str, tuple[bool, str]] | None = None,
    ) -> None:
        super().__init__(initial or {})
        self.owned_keys: set[str] | None = owned_keys
        self.coverage_reports = coverage_reports


def _build_coverage_reports(
    entities: Iterable[Entity], root_path: Path
) -> dict[str, tuple[bool, str]]:
    """Per-file contiguity/overlap check over entity byte spans."""
    grouped: dict[str, list[Entity]] = defaultdict(list)
    for entity in entities:
        rel = _to_relative_posix(getattr(entity, "file", "") or "", root_path)
        grouped[rel].append(entity)
    reports: dict[str, tuple[bool, str]] = {}
    for rel, file_entities in grouped.items():
        ordered = sorted(
            file_entities,
            key=lambda ent: (
                int(ent.start_byte or 0),
                int(ent.end_byte or 0),
                str(ent.id),
            ),
        )
        cursor = 0
        ok = True
        reason = ""
        for ent in ordered:
            start = int(ent.start_byte or 0)
            end = int(ent.end_byte or 0)
            if end < start:
                ok, reason = False, "invalid_byte_range"
                break
            if start > cursor:
                ok, reason = False, "coverage_gap"
                break
            if start < cursor:
                ok, reason = False, "coverage_overlap"
                break
            cursor = end
        if ok and rel:
            candidate = Path(root_path) / rel
            try:
                if candidate.is_file():
                    file_size = candidate.stat().st_size
                    if cursor < file_size:
                        ok, reason = False, "coverage_gap"
                    elif cursor > file_size:
                        ok, reason = False, "coverage_beyond_file"
            except OSError as exc:
                _LOGGER.debug(
                    "coverage_file_stat_failed", path=rel, error=str(exc)
                )
        reports[rel] = (ok, reason)
    return reports


def _verify_entity_coverage(
    entity: Entity,
    rel_file_path: str,
    coverage_reports: dict[str, tuple[bool, str]] | None,
) -> tuple[bool, str]:
    raw_bytes = getattr(entity, "raw_bytes", None)
    raw_content = getattr(entity, "raw_content", None)
    if raw_bytes is None and raw_content is None:
        return False, "missing_raw_content"
    start = int(entity.start_byte or 0)
    end = int(entity.end_byte or 0)
    if end < start:
        return False, "invalid_byte_range"
    if raw_bytes is not None:
        byte_length = len(raw_bytes)
    else:
        byte_length = len(str(raw_content).encode("utf-8"))
    if end - start != byte_length:
        return False, "byte_span_mismatch"
    if coverage_reports is not None:
        report = coverage_reports.get(rel_file_path)
        if report is not None and not report[0]:
            return False, report[1] or "coverage_gap"
    return True, ""


def _verify_entity_integrity(entity: Entity) -> tuple[bool, str]:
    content_hash = getattr(entity, "content_hash", None)
    if not isinstance(content_hash, str) or not content_hash.strip():
        return False, "missing_content_hash"
    raw_bytes = getattr(entity, "raw_bytes", None)
    raw_content = getattr(entity, "raw_content", None)
    if raw_bytes is not None:
        payload = bytes(raw_bytes)
    elif raw_content is not None:
        payload = str(raw_content).encode("utf-8")
    else:
        return False, "missing_raw_content"
    actual = hashlib.sha256(payload).hexdigest()
    if actual != content_hash.strip().lower():
        return False, "hash_mismatch"
    return True, ""


def _apply_rule_actions(
    rule: "RuleDefinition",
    entity: "Entity",
    rel_file_path: str,
    metadata: dict[str, Any],
    entity_tags_cache: dict[str, set[str]],
    regex_match: "re.Match[str] | None" = None,
) -> tuple[bool, set[str]]:
    """Apply all actions of a matched rule to *metadata* in-place.

    Returns ``(changed, updated_entity_tags)`` so callers can propagate tag
    cache updates without re-deriving them. ``entity_tags_cache`` is mutated
    when ``add_usn_tags`` fires; callers may pass a :class:`_RuleApplyState`
    to enable first-writer-wins scalar ownership and verification context.

    ``regex_match`` is the rule's first regex-pattern match (T36): metadata
    string values carrying capture references are substituted from it.
    Values without brace references pass through byte-identical (the
    zero-capture special case — no per-entity work).
    """
    changed = False
    entity_id = entity.id
    entity_tags = entity_tags_cache.get(entity_id, set())
    owned_keys: set[str] | None = getattr(entity_tags_cache, "owned_keys", None)
    coverage_reports = getattr(entity_tags_cache, "coverage_reports", None)

    def _claim_key(key: str) -> bool:
        if owned_keys is None:
            return True
        if key in owned_keys:
            return False
        owned_keys.add(key)
        return True

    for key, value in rule.actions.metadata.items():
        if not _claim_key(key):
            continue
        final_value = value
        if isinstance(value, str) and "{" in value:
            final_value = _substitute_capture_refs(value, regex_match)
        if metadata.get(key) != final_value:
            metadata[key] = final_value
            changed = True

    if rule.actions.add_usn_tags:
        current_tags = metadata.get("bsg.usn")
        existing = current_tags if isinstance(current_tags, list) else []
        merged_tags = sorted(
            {str(item) for item in existing} | set(rule.actions.add_usn_tags)
        )
        if existing != merged_tags:
            metadata["bsg.usn"] = merged_tags
            changed = True
            entity_tags = {str(t).strip().lower() for t in merged_tags if str(t).strip()}
            entity_tags_cache[entity_id] = entity_tags

    if rule.actions.derive_scope_tier and _claim_key("bsg.scope_tier"):
        scope_tier = _derive_scope_tier(entity)
        if metadata.get("bsg.scope_tier") != scope_tier:
            metadata["bsg.scope_tier"] = scope_tier
            changed = True

    if rule.actions.derive_service_tag and _claim_key("bsg.service_tag"):
        service_tag = _derive_service_tag(rel_file_path)
        if service_tag and metadata.get("bsg.service_tag") != service_tag:
            metadata["bsg.service_tag"] = service_tag
            changed = True

    if rule.actions.truncate_docstring:
        docstring = metadata.get("docstring")
        if docstring and isinstance(docstring, str):
            max_len = rule.actions.max_docstring_length
            if max_len > 0 and len(docstring) > max_len and _claim_key("docstring"):
                metadata["docstring"] = docstring[:max_len] + "..."
                changed = True

    if rule.actions.detect_language and _claim_key("bsg.language"):
        language = rule.actions.detect_language.get("language")
        if language and metadata.get("bsg.language") != language:
            metadata["bsg.language"] = language
            changed = True

    if rule.actions.detect_framework:
        framework = rule.actions.detect_framework.get("framework")
        language = rule.actions.detect_framework.get("language")
        if framework:
            current_frameworks = metadata.get("bsg.frameworks", [])
            if not isinstance(current_frameworks, list):
                current_frameworks = []
            framework_added = False
            if framework not in current_frameworks:
                metadata["bsg.frameworks"] = current_frameworks + [framework]
                framework_added = True
            if language and _claim_key("bsg.language") and metadata.get("bsg.language") != language:
                metadata["bsg.language"] = language
                changed = True
            elif framework_added:
                changed = True

    if rule.actions.detect_package_manager and _claim_key("bsg.package_manager"):
        package_manager = rule.actions.detect_package_manager.get("package_manager")
        if package_manager and metadata.get("bsg.package_manager") != package_manager:
            metadata["bsg.package_manager"] = package_manager
            changed = True

    if rule.actions.detect_infra:
        infra_type = rule.actions.detect_infra.get("infra_type")
        if infra_type:
            current_infra = metadata.get("bsg.infra", [])
            if not isinstance(current_infra, list):
                current_infra = []
            if infra_type not in current_infra:
                metadata["bsg.infra"] = current_infra + [infra_type]
                changed = True

    if rule.actions.assign_category and _claim_key("bsg.category"):
        category = rule.actions.assign_category.get("category")
        if category and metadata.get("bsg.category") != category:
            metadata["bsg.category"] = category
            changed = True

    if rule.actions.verify_coverage and _claim_key("bsg.verify_coverage"):
        passed, reason = _verify_entity_coverage(
            entity, rel_file_path, coverage_reports
        )
        metadata["bsg.verify_coverage"] = passed
        changed = True
        if passed:
            if "bsg.verify_coverage_error" in metadata:
                metadata.pop("bsg.verify_coverage_error", None)
        else:
            metadata["bsg.verify_coverage_error"] = reason
            _LOGGER.warning(
                "bsg_rule_verification_failed",
                rule_id=rule.rule_id,
                rule=rule.name,
                plugin=rule.plugin,
                entity_id=entity_id,
                check="verify_coverage",
                reason=reason,
            )

    if rule.actions.verify_integrity and _claim_key("bsg.verify_integrity"):
        passed, reason = _verify_entity_integrity(entity)
        metadata["bsg.verify_integrity"] = passed
        changed = True
        if passed:
            if "bsg.verify_integrity_error" in metadata:
                metadata.pop("bsg.verify_integrity_error", None)
        else:
            metadata["bsg.verify_integrity_error"] = reason
            _LOGGER.warning(
                "bsg_rule_verification_failed",
                rule_id=rule.rule_id,
                rule=rule.name,
                plugin=rule.plugin,
                entity_id=entity_id,
                check="verify_integrity",
                reason=reason,
            )

    if rule.actions.add_reconstruction_metadata:
        for key, value in rule.actions.add_reconstruction_metadata.items():
            metadata_key = f"bsg.reconstruction.{key}"
            if not _claim_key(metadata_key):
                continue
            if metadata.get(metadata_key) != value:
                metadata[metadata_key] = value
                changed = True

    if rule.actions.flag_for_reconstruction and _claim_key("bsg.flag_for_reconstruction"):
        if metadata.get("bsg.flag_for_reconstruction") is not True:
            metadata["bsg.flag_for_reconstruction"] = True
            changed = True

    return changed, entity_tags


def apply_semantic_overlay(
    graph: "GraphBackend",
    root_path: Path,
    logger: Any | None = None,
) -> dict[str, int]:
    """Infer semantic tags and derive semantic relationships in-place.

    This can be applied independently of rule execution to make semantic
    relationships available to downstream indexing and rendering stages.
    """

    log = logger or _LOGGER
    semantic_tags_added = 0
    semantic_edges_added = 0

    try:
        semantic_tags_added = _apply_semantic_usn_tags(graph=graph, root_path=root_path)
        semantic_relations = _derive_semantic_relations(graph)
        semantic_edges_added = _append_semantic_relations(
            graph=graph, relations=semantic_relations
        )
    except Exception as exc:
        log.warning("bsg_semantic_overlay_failed", error=str(exc))

    return {
        "semantic_tags_added": semantic_tags_added,
        "semantic_edges_added": semantic_edges_added,
    }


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
    rules, load_stats = load_effective_rules(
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

    semantic_stats = apply_semantic_overlay(
        graph=graph, root_path=root_path, logger=log
    )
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
                action_changed, new_tags = _apply_rule_actions(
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
        plugin_rule_details.setdefault(rule.plugin, []).append({
            "rule_id": rule.rule_id,
            "rule": rule.name,
            "severity": rule.severity,
            "hits": hit_count,
        })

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
        }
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
            name: count for name, count in sorted(rule_when_skipped.items()) if count > 0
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


def validate_plugin_content(
    content: str | dict[str, Any],
    *,
    source_name: str = "<inline>",
    strict: bool = False,
) -> dict[str, Any]:
    """Validate inline plugin YAML text or a parsed dict against the BSG schema.

    Performs the same normalization, schema validation, rule compilation,
    structural checks, conflict detection, and strict-warning promotion as
    :func:`validate_plugin_file` without touching the filesystem.
    """

    result: dict[str, Any] = {
        "valid": False,
        "plugin_file": source_name,
        "schema_version": None,
        "rule_count": 0,
        "warnings": [],
        "errors": [],
        "conflict_warnings": [],
        "depends_on": [],
    }

    try:
        if isinstance(content, str):
            source_text = content
            raw_data = yaml.safe_load(source_text)
        elif isinstance(content, dict):
            source_text = ""
            raw_data = copy.deepcopy(content)
        else:
            raise ValueError("Plugin content must be YAML text or a mapping")

        plugin_stem = Path(source_name).stem or source_name
        if isinstance(raw_data, dict) and isinstance(raw_data.get("schema_version"), str):
            result["schema_version"] = raw_data.get("schema_version")
        plugin_doc = _load_plugin_document_raw(
            raw_data,
            source_name,
            source_text,
            plugin_stem,
            plugin_stem,
        )

        schema_version = str(plugin_doc.get("schema_version", _SCHEMA_VERSION))
        result["schema_version"] = schema_version
        result["depends_on"] = list(plugin_doc.get("depends_on", []) or [])

        rules = plugin_doc.get("rules", [])
        result["rule_count"] = len(rules) if isinstance(rules, list) else 0

        if not plugin_doc.get("enabled", True):
            result["warnings"].append("Plugin is marked as disabled")

        compiled_rules: list[RuleDefinition] = []
        seen_rule_ids: dict[str, int] = {}
        plugin_bidirectional = bool(plugin_doc.get("bidirectional", False))
        for idx, raw_rule in enumerate(rules if isinstance(rules, list) else []):
            try:
                compiled = _rule_from_plugin_rule(
                    plugin_stem,
                    raw_rule,
                    schema_version=schema_version,
                    plugin_bidirectional=plugin_bidirectional,
                )
                compiled_rules.append(compiled)
                if compiled.rule_id in seen_rule_ids:
                    result["warnings"].append(
                        f"duplicate rule_id '{compiled.rule_id}' "
                        f"at indexes {seen_rule_ids[compiled.rule_id]} and {idx}"
                    )
                else:
                    seen_rule_ids[compiled.rule_id] = idx
            except (_CaptureReferenceError, _RuleValidationError) as exc:
                result["errors"].append(f"Rule {idx}: {exc}")
            except Exception as exc:
                result["warnings"].append(f"Rule {idx}: {exc}")

        for compiled in compiled_rules:
            for rgx in compiled.match.regex_patterns:
                try:
                    re.compile(
                        rgx.pattern,
                        re.IGNORECASE if rgx.case_insensitive else 0,
                    )
                except re.error as exc:
                    result["warnings"].append(
                        f"rule '{compiled.name}' has invalid regex '{rgx.pattern}': {exc}"
                    )

            m = compiled.match
            if not (
                m.entity_types
                or m.name_patterns
                or m.file_patterns
                or m.content_patterns
                or m.regex_patterns
                or m.usn_tags_any
                or m.metadata_conditions
                or m.ast_edges_any
                or m.ast_edges_all
                or m.gap_entity_types
                or m.has_raw_content is not None
                or m.has_coverage_gap is not None
                or m.byte_range_start is not None
                or m.byte_range_end is not None
                or m.content_hash_pattern is not None
                or compiled.actions.derive_scope_tier
                or compiled.actions.derive_service_tag
            ):
                result["warnings"].append(
                    f"rule '{compiled.name}' has no matchers and no derive actions; "
                    "it will match every entity"
                )

        conflict_warnings = _detect_rule_conflicts(compiled_rules)
        result["conflict_warnings"] = conflict_warnings

        if strict and (result["warnings"] or conflict_warnings):
            for warning in result["warnings"]:
                result["errors"].append(warning)
            for conflict in conflict_warnings:
                result["errors"].append(
                    f"rule conflict: {conflict['rule_a']} <-> {conflict['rule_b']}: "
                    f"{conflict['overlap']}"
                )
            result["valid"] = not result["errors"]
        else:
            result["valid"] = not result["errors"]

    except yaml.YAMLError as exc:
        line_hint = None
        mark = getattr(exc, "problem_mark", None)
        if mark is not None:
            line_hint = int(mark.line) + 1
        if line_hint is not None:
            result["errors"].append(f"YAML parse error at line {line_hint}: {exc}")
        else:
            result["errors"].append(f"YAML parse error: {exc}")
    except ValueError as exc:
        result["errors"].append(str(exc))
    except Exception as exc:
        result["errors"].append(f"Validation failed: {exc}")

    return result


def validate_plugin_file(
    plugin_path: Path,
    strict: bool = False,
) -> dict[str, Any]:
    """Validate a plugin YAML file against the BSG plugin schema.

    Args:
        plugin_path: Path to a plugin YAML file.
        strict: When True, promote structural warnings (unreachable rules,
            duplicate rule_ids, overlap hints) into errors.

    Returns a dict with validation results:
    - valid: bool
    - plugin_file: str
    - schema_version: str
    - rule_count: int
    - warnings: list[str]
    - errors: list[str]
    - conflict_warnings: list[dict]
    - depends_on: list[str]
    """

    result: dict[str, Any] = {
        "valid": False,
        "plugin_file": str(plugin_path),
        "schema_version": None,
        "rule_count": 0,
        "warnings": [],
        "errors": [],
        "conflict_warnings": [],
        "depends_on": [],
    }

    if not plugin_path.exists():
        result["errors"].append(f"File not found: {plugin_path}")
        return result

    try:
        source_text = plugin_path.read_text(encoding="utf-8")
    except ValueError as exc:
        result["errors"].append(str(exc))
        return result
    except Exception as exc:
        result["errors"].append(f"Validation failed: {exc}")
        return result

    result = validate_plugin_content(
        source_text,
        source_name=plugin_path.as_posix(),
        strict=strict,
    )
    result["plugin_file"] = str(plugin_path)
    return result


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

    from pathlib import Path

    root = Path(root_path)
    rel_file_path = _to_relative_posix(file_path, root)
    rel_file_path_lower = rel_file_path.lower()

    # Filter to non-bidirectional rules only, then force canonical order.
    applicable_rules = _sort_rules_canonical(
        [r for r in rules if not r.bidirectional]
    )
    if not applicable_rules:
        return entities, {}

    # Pre-compute file content for content_patterns matching
    file_content_cache: dict[str, str] = {}
    regex_cache: dict[tuple[str, bool], re.Pattern[str]] = {}

    # Build outbound/inbound maps from this file's relationships only
    outbound: dict[str, list[Any]] = {}
    inbound: dict[str, list[Any]] = {}
    entity_ids = {e.id for e in entities}
    for rel in relationships:
        if rel.source_id in entity_ids:
            outbound.setdefault(rel.source_id, []).append(rel)
        if rel.target_id in entity_ids:
            inbound.setdefault(rel.target_id, []).append(rel)

    # Rules pre-filter by entity type cache
    rules_by_type_cache: dict[str, list[RuleDefinition]] = {}

    def get_rules_for_type(ent_type_lower: str) -> list[RuleDefinition]:
        if ent_type_lower not in rules_by_type_cache:
            rules_by_type_cache[ent_type_lower] = [
                r for r in applicable_rules
                if not r.match.entity_types
                or "*" in r.match._entity_types_set
                or ent_type_lower in r.match._entity_types_set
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
                # Check basic matchers (entity_type, name, file, usn_tags, regex, content)
                if rule.match.entity_types:
                    if (
                        "*" not in rule.match._entity_types_set
                        and ent_type_lower not in rule.match._entity_types_set
                    ):
                        continue

                if rule.match.usn_tags_any:
                    if not entity_tags.intersection(rule.match._usn_tags_any_set):
                        continue

                if rule.match.name_patterns:
                    if not _pattern_matches_lower(entity_name_lower, rule.match._name_patterns_lower):
                        continue

                if rule.match.file_patterns:
                    if not _pattern_matches_lower(rel_file_path_lower, rule.match._file_patterns_lower):
                        continue

                if rule.match.regex_patterns:
                    matched, first_regex_match = _matches_regex_patterns(
                        entity, rel_file_path, rule.match.regex_patterns, regex_cache
                    )
                    if not matched:
                        continue
                else:
                    first_regex_match = None

                if rule.match.content_patterns:
                    if not _matches_content_patterns(
                        rel_file_path,
                        rule.match._content_patterns_lower,
                        None,  # graph not needed for per-file
                        file_content_cache,
                        root,
                    ):
                        continue

                if rule.match.metadata_conditions:
                    if not _matches_metadata_conditions(entity, rule.match.metadata_conditions):
                        continue

                # Skip ast_edges matchers for per-file processing
                if rule.match.ast_edges_any or rule.match.ast_edges_all:
                    continue

                # Check bidirectional matchers (v2) - skip if present
                if (
                    rule.match.gap_entity_types
                    or rule.match.has_raw_content is not None
                    or rule.match.has_coverage_gap is not None
                    or rule.match.byte_range_start is not None
                    or rule.match.byte_range_end is not None
                    or rule.match.content_hash_pattern is not None
                ):
                    continue

                # Conditional action gate
                if not _matches_when_clause(entity, rule.actions.when):
                    continue

                rule_metadata = dict(metadata)
                rule_state = _RuleApplyState(
                    {entity_id: set(entity_tags)},
                    owned_keys=set(owned_keys),
                    coverage_reports=coverage_reports,
                )
                action_changed, new_tags = _apply_rule_actions(
                    rule,
                    entity,
                    rel_file_path,
                    rule_metadata,
                    rule_state,
                    first_regex_match,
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
