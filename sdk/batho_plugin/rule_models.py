"""batho_plugin/rule_models.py — immutable rule domain models and ordering.

Core value objects for the Tier-3 rule engine: match criteria, actions,
compiled rule definitions, cache serialization, canonical ordering
(``priority desc, rule_id asc``) and the boundary validation error types.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from batho_plugin.rule_regex import _is_safe_regex


class _FrozenMapping(Mapping[str, Any]):
    """Read-only mapping wrapper that stays picklable across worker spawn.

    ``types.MappingProxyType`` is not picklable, and rule definitions are
    shipped to extraction workers via initargs — a proxy would break spawn
    pools. This wrapper exposes only the read-only Mapping API.
    """

    __slots__ = ("_data",)

    def __init__(self, data: Mapping[str, Any] | None = None) -> None:
        self._data: dict[str, Any] = dict(data or {})

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __repr__(self) -> str:
        return repr(self._data)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Mapping):
            return self._data == dict(other)
        return NotImplemented

    def __reduce__(self) -> tuple[Any, ...]:
        return (self.__class__, (dict(self._data),))


_SCHEMA_VERSION = "bsg-plugin.v2"


_CACHE_SCHEMA_VERSION = "bsg-rules-cache.v3"


_CACHE_FILENAME = "rules_cache.bin"


_VALID_METADATA_OPERATORS = frozenset(
    {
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
    }
)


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


@dataclass(frozen=True)
class ASTEdgeMatcher:
    edge: str
    direction: str = "either"
    target_entity_types: tuple[str, ...] = ()
    target_usn_tags_any: tuple[str, ...] = ()
    target_name_patterns: tuple[str, ...] = ()
    target_metadata_equals: tuple[tuple[str, Any], ...] = ()
    min_count: int = 1

    _target_entity_types_set: frozenset[str] = field(
        init=False, repr=False, compare=False, default_factory=frozenset
    )
    _target_usn_tags_any_set: frozenset[str] = field(
        init=False, repr=False, compare=False, default_factory=frozenset
    )
    _target_name_patterns_lower: tuple[str, ...] = field(
        init=False, repr=False, compare=False, default_factory=tuple
    )

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "_target_entity_types_set", frozenset(self.target_entity_types)
        )
        object.__setattr__(
            self,
            "_target_usn_tags_any_set",
            frozenset(str(t).strip().lower() for t in self.target_usn_tags_any),
        )
        object.__setattr__(
            self,
            "_target_name_patterns_lower",
            tuple(p.lower() for p in self.target_name_patterns),
        )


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

    _entity_types_set: frozenset[str] = field(
        init=False, repr=False, compare=False, default_factory=frozenset
    )
    _usn_tags_any_set: frozenset[str] = field(
        init=False, repr=False, compare=False, default_factory=frozenset
    )
    _name_patterns_lower: tuple[str, ...] = field(
        init=False, repr=False, compare=False, default_factory=tuple
    )
    _file_patterns_lower: tuple[str, ...] = field(
        init=False, repr=False, compare=False, default_factory=tuple
    )
    # FIX 15: pre-lower content_patterns once at construction time instead of
    # calling pattern.lower() per entity match in _matches_content_patterns.
    _content_patterns_lower: tuple[str, ...] = field(
        init=False, repr=False, compare=False, default_factory=tuple
    )
    _gap_entity_types_lower: tuple[str, ...] = field(
        init=False, repr=False, compare=False, default_factory=tuple
    )
    _compiled_hash_pattern: "re.Pattern[str] | None" = field(
        init=False, repr=False, compare=False, default=None
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "_entity_types_set", frozenset(self.entity_types))
        object.__setattr__(
            self,
            "_usn_tags_any_set",
            frozenset(str(t).strip().lower() for t in self.usn_tags_any),
        )
        object.__setattr__(
            self, "_name_patterns_lower", tuple(p.lower() for p in self.name_patterns)
        )
        object.__setattr__(
            self, "_file_patterns_lower", tuple(p.lower() for p in self.file_patterns)
        )
        # FIX 15: pre-lower content_patterns at construction time
        object.__setattr__(
            self,
            "_content_patterns_lower",
            tuple(p.lower() for p in self.content_patterns),
        )
        object.__setattr__(
            self,
            "_gap_entity_types_lower",
            tuple(t.lower() for t in self.gap_entity_types),
        )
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
    metadata: Mapping[str, Any] = field(default_factory=dict)
    add_usn_tags: tuple[str, ...] = ()
    derive_scope_tier: bool = False
    derive_service_tag: bool = False
    # BSG Optimization transformations
    truncate_docstring: bool = False
    max_docstring_length: int = 150
    # Detection actions
    detect_language: Mapping[str, Any] = field(default_factory=dict)
    detect_framework: Mapping[str, Any] = field(default_factory=dict)
    detect_package_manager: Mapping[str, Any] = field(default_factory=dict)
    detect_infra: Mapping[str, Any] = field(default_factory=dict)
    assign_category: Mapping[str, Any] = field(default_factory=dict)
    # Conditional action gate: suppresses actions when clause does not match.
    when: WhenClause = field(default_factory=WhenClause)
    # Bidirectional actions (v2)
    verify_coverage: bool = False
    verify_integrity: bool = False
    add_reconstruction_metadata: Mapping[str, Any] = field(default_factory=dict)
    flag_for_reconstruction: bool = False

    def __post_init__(self) -> None:
        for field_name in (
            "metadata",
            "detect_language",
            "detect_framework",
            "detect_package_manager",
            "detect_infra",
            "assign_category",
            "add_reconstruction_metadata",
        ):
            value = getattr(self, field_name)
            if value is None:
                frozen: Mapping[str, Any] = _FrozenMapping()
            elif isinstance(value, Mapping):
                frozen = _FrozenMapping(value)
            else:
                raise ValueError(
                    f"RuleActions.{field_name} must be a mapping, "
                    f"got {type(value).__name__}"
                )
            object.__setattr__(self, field_name, frozen)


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
        from batho_plugin.rule_compile import (
            _edge_matcher_to_dict,
            _regex_matcher_to_dict,
            _when_clause_to_dict,
        )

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
                "add_reconstruction_metadata": dict(
                    self.actions.add_reconstruction_metadata
                ),
                "flag_for_reconstruction": self.actions.flag_for_reconstruction,
            },
        }

    @classmethod
    def from_cache_dict(cls, raw: dict[str, Any]) -> "RuleDefinition":
        from batho_plugin.rule_compile import (
            _normalize_rule_dict,
            _rule_from_plugin_rule,
        )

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
