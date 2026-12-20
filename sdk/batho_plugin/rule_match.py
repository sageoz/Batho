"""batho_plugin/rule_match.py — single matcher kernel with capabilities.

One shared matcher implementation for the full-graph and per-file apply
paths. Capabilities explicitly declare whether AST-edge and bidirectional
matchers are evaluated; the per-file path declares both unsupported rather
than duplicating the matcher sequence.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from batho.core.schemas import Entity
from batho.utils.logging import get_logger

from batho_plugin.rule_discovery import _normalize_edge_name
from batho_plugin.rule_models import (
    ASTEdgeMatcher,
    MetadataCondition,
    RegexMatcher,
    RuleDefinition,
    RuleMatch,
    WhenClause,
)

if TYPE_CHECKING:
    from batho.modules.graph.builder.protocol import GraphBackend

_LOGGER = get_logger(__name__, component="bsg_rules")


@dataclass(frozen=True, slots=True)
class MatchCapabilities:
    """Explicit matcher capabilities for an application surface."""

    surface: str
    supports_ast_edges: bool
    supports_bidirectional_matchers: bool


FULL_GRAPH_MATCH_CAPABILITIES = MatchCapabilities(
    surface="full_graph",
    supports_ast_edges=True,
    supports_bidirectional_matchers=True,
)
PER_FILE_MATCH_CAPABILITIES = MatchCapabilities(
    surface="per_file",
    supports_ast_edges=False,
    supports_bidirectional_matchers=False,
)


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


def _entity_type_matches(rule_match: RuleMatch, ent_type_lower: str) -> bool:
    if not rule_match.entity_types:
        return True
    return (
        "*" in rule_match._entity_types_set
        or ent_type_lower in rule_match._entity_types_set
    )


def _has_bidirectional_matcher(rule_match: RuleMatch) -> bool:
    return bool(
        rule_match.gap_entity_types
        or rule_match.has_raw_content is not None
        or rule_match.has_coverage_gap is not None
        or rule_match.byte_range_start is not None
        or rule_match.byte_range_end is not None
        or rule_match.content_hash_pattern is not None
    )


def _matches_rule(
    rule: RuleDefinition,
    entity_id: str,
    entity: Entity,
    rel_file_path: str,
    graph: "GraphBackend | None" = None,
    outbound: dict[str, list[Any]] | None = None,
    inbound: dict[str, list[Any]] | None = None,
    file_content_cache: dict[str, str] | None = None,
    regex_cache: dict[tuple[str, bool], re.Pattern[str]] | None = None,
    entity_type_lower: str | None = None,
    entity_name_lower: str | None = None,
    rel_file_path_lower: str | None = None,
    entity_tags: set[str] | None = None,
    get_entity_tags_fn = None,
    root_path: Path | None = None,
    regex_match_out: "list[re.Match[str] | None] | None" = None,
    capabilities: MatchCapabilities = FULL_GRAPH_MATCH_CAPABILITIES,
) -> bool:
    if not capabilities.supports_ast_edges and (
        rule.match.ast_edges_any or rule.match.ast_edges_all
    ):
        return False

    if not capabilities.supports_bidirectional_matchers and _has_bidirectional_matcher(
        rule.match
    ):
        return False

    ent_type = (
        entity_type_lower
        if entity_type_lower is not None
        else str(entity.type).lower()
    )
    if not _entity_type_matches(rule.match, ent_type):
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
            file_content_cache if file_content_cache is not None else {},
            root_path if root_path is not None else Path("."),
        ):
            return False

    if capabilities.supports_ast_edges and not _matches_ast_edges(
        entity_id,
        rule.match,
        graph,
        outbound if outbound is not None else {},
        inbound if inbound is not None else {},
        get_entity_tags_fn,
    ):
        return False

    if rule.match.metadata_conditions:
        if not _matches_metadata_conditions(entity, rule.match.metadata_conditions):
            return False

    if capabilities.supports_bidirectional_matchers:
        if rule.match.gap_entity_types:
            if ent_type not in rule.match._gap_entity_types_lower:
                return False

        if rule.match.has_raw_content is not None:
            has_raw = entity.raw_content is not None
            if has_raw != rule.match.has_raw_content:
                return False

        if rule.match.has_coverage_gap is not None:
            if entity.start_byte > entity.end_byte:
                return False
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
