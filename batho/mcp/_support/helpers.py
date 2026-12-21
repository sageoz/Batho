"""batho/mcp/_support/helpers.py — shared MCP retrieval, validation, and table helpers."""

from __future__ import annotations

import json
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc

from batho.core.schemas import (
    ENTITY_CATEGORIES,
    INVERSE_TO_FORWARD,
    EntityCategory,
    SymbolRole,
    metadata_is_quarantined,
)
from batho.mcp.entity_resolution import (
    get_resolver,
    is_unresolved,
    redirect_endpoint,
)
from batho.mcp.errors import CLIENT_ERROR, err
from batho.mcp.graph_builder import normalize_legacy_rel_rows
from batho.mcp.metadata import (
    NodeProjection,
    effective_metadata_options,
    metadata_matches,
    parse_fields,
    parse_metadata,
    validate_metadata_keys,
)
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.support")

MAX_SUFFIX_MATCHES = 5

VALID_DIRECTIONS: tuple[str, ...] = ("outgoing", "incoming", "both")

VALID_SYMBOL_ROLES: tuple[str, ...] = tuple(SymbolRole.__members__.keys())

_ENTITY_CATEGORY_BY_NAME: dict[str, EntityCategory] = {
    category.name.lower(): category for category in EntityCategory
}
_VALID_ENTITY_CATEGORY_NAMES: list[str] = sorted(_ENTITY_CATEGORY_BY_NAME)

TRACE_EDGE_PRIORITY: dict[str, int] = {
    "CALLS": 0,
    "INHERITS": 1,
    "IMPLEMENTS": 1,
    "IMPORTS": 2,
    "READS": 3,
    "WRITES": 3,
    "CONTAINS": 4,
    "USES": 5,
    "DEFINES": 5,
    "OVERRIDES": 5,
    "STACK_BOUNDARY": 5,
    "WRAPPED_BY": 5,
    "DEPENDS_ON_API": 5,
    "CLEANED_BY": 5,
    "HAS_ATTRIBUTE": 5,
    "LINKS_TO": 5,
    "IMPORTS_STYLE": 5,
    "REFERENCES": 5,
}
TRACE_TRAVERSABLE_RELATIONS: frozenset[str] = frozenset(TRACE_EDGE_PRIORITY)


def filter_table_by_metadata(
    table: pa.Table,
    metadata_filters: list[dict[str, Any]] | None,
) -> pa.Table:
    """Filter an Arrow table by metadata_json predicates."""
    if not metadata_filters or table.num_rows == 0:
        return table
    if "metadata_json" in table.column_names:
        metas = table.column("metadata_json").to_pylist()
    else:
        metas = [None] * table.num_rows
    mask = pa.array(
        [metadata_matches(parse_metadata(m), metadata_filters) for m in metas],
        type=pa.bool_(),
    )
    if mask.true_count == table.num_rows:
        return table
    return table.filter(mask)


def resolve_field_projection(
    fields: list[str] | None,
    include_metadata: bool,
    metadata_keys: list[str] | None,
) -> tuple[NodeProjection | None, bool, list[str] | None]:
    """Validate fields + metadata args and resolve effective metadata options."""
    metadata_keys = validate_metadata_keys(metadata_keys)
    projection = parse_fields(fields)
    eff_include, eff_keys = effective_metadata_options(
        projection, include_metadata, metadata_keys
    )
    return projection, eff_include, eff_keys


def parse_symbol_roles(role_names: list[str]) -> int | None:
    """Parse a list of role names into a combined bitmask, or None if invalid."""
    if not role_names:
        return None
    mask = 0
    for name in role_names:
        key = name.strip()
        matched = None
        for member_name in SymbolRole.__members__:
            if member_name.lower() == key.lower():
                matched = SymbolRole[member_name]
                break
        if matched is None:
            return None
        mask |= int(matched)
    return mask


def check_column_available(reader: Any, column_name: str) -> bool:
    """Return True if the rels_views table has the given column."""
    rels_table = reader.read_table("rels_views")
    return column_name in rels_table.schema.names


def validate_rel_filters(
    symbol_roles: list[str] | None,
    confidence_threshold: float | None,
    relation_direction: str = "both",
) -> tuple[int | None, Any | None]:
    """Validate symbol_roles, confidence_threshold, and relation_direction."""
    if relation_direction not in VALID_DIRECTIONS:
        return None, err(
            f"Invalid relation_direction: '{relation_direction}'. "
            f"Valid values: {list(VALID_DIRECTIONS)}",
            error_type=CLIENT_ERROR,
            hint="Use 'outgoing' (entity is source), 'incoming' (entity is target), or 'both'.",
        )

    role_mask = None
    if symbol_roles:
        role_mask = parse_symbol_roles(symbol_roles)
        if role_mask is None:
            return None, err(
                f"Invalid symbol_roles value. Valid roles: {list(VALID_SYMBOL_ROLES)}",
                error_type=CLIENT_ERROR,
                hint="Use role names like 'WriteAccess', 'ReadAccess', 'Import', etc.",
            )

    if confidence_threshold is not None and not (
        0.0 <= confidence_threshold <= 1.0
    ):
        return None, err(
            f"confidence_threshold must be between 0.0 and 1.0 "
            f"(got {confidence_threshold}).",
            error_type=CLIENT_ERROR,
            hint="Use a value like 0.85 for high-confidence edges, or 0.0 for all edges.",
        )

    return role_mask, None


def expand_entity_categories(
    entity_categories: list[str] | None,
    entity_types: list[str] | None,
) -> tuple[list[str] | None, Any | None]:
    """Expand entity_categories to member EntityType names and merge with entity_types."""
    if entity_types:
        entity_types = sorted({et.upper() for et in entity_types})
    if entity_categories is None:
        return entity_types, None

    expanded_types: set[str] = set()
    for cat_name in entity_categories:
        cat_lower = cat_name.lower()
        cat = _ENTITY_CATEGORY_BY_NAME.get(cat_lower)
        if cat is None:
            return None, err(
                f"Invalid entity_category: '{cat_name}'. "
                f"Valid categories: {_VALID_ENTITY_CATEGORY_NAMES}",
                error_type=CLIENT_ERROR,
                hint=(
                    "Use category names like 'code', 'external', "
                    "'infrastructure', 'markup', 'structural'."
                ),
            )
        for entity_type in ENTITY_CATEGORIES[cat]:
            expanded_types.add(entity_type.name)

    if entity_types:
        for entity_type in entity_types:
            expanded_types.add(entity_type)

    return sorted(expanded_types), None


def check_rel_filter_columns(
    reader: Any,
    role_mask: int | None,
    confidence_threshold: float | None,
) -> Any | None:
    """Check that the artifact has required columns for active filters."""
    if role_mask is not None and not check_column_available(reader, "roles"):
        return err(
            "symbol_roles filter requires a rebuilt artifact with 'roles' column.",
            error_type=CLIENT_ERROR,
            hint="Run 'batho build --force-full' to rebuild the artifact with symbol role metadata.",
        )
    if confidence_threshold is not None and not check_column_available(
        reader, "confidence"
    ):
        return err(
            "confidence_threshold filter requires a rebuilt artifact with 'confidence' column.",
            error_type=CLIENT_ERROR,
            hint="Run 'batho build --force-full' to rebuild the artifact with confidence metadata.",
        )
    return None


def quarantined_entity_ids(table: pa.Table) -> set[str]:
    """IDs of entities whose metadata_json carries a quarantine flag."""
    if table.num_rows == 0 or "metadata_json" not in table.schema.names:
        return set()
    meta_col = table.column("metadata_json")
    candidates = table.filter(
        pc.and_(
            pc.is_valid(meta_col),
            pc.match_substring_regex(meta_col, '"bsg\\.(noise|quarantined)"'),
        )
    )
    if candidates.num_rows == 0:
        return set()
    ids: set[str] = set()
    for eid, meta_str in zip(
        candidates.column("entity_id").to_pylist(),
        candidates.column("metadata_json").to_pylist(),
    ):
        try:
            meta = json.loads(meta_str)
        except (ValueError, TypeError) as exc:
            LOGGER.debug(
                "mcp_metadata_json_invalid",
                error_type=type(exc).__name__,
            )
            continue
        if metadata_is_quarantined(meta):
            ids.add(eid)
    return ids


def file_paths_map(reader: Any) -> dict[int, str]:
    tracking = reader.get_all_file_tracking()
    return {
        tr.get("file_id", -1): fp
        for fp, tr in tracking.items()
        if "file_id" in tr
    }


def manifest_gen(reader: Any) -> int:
    try:
        manifest = reader.get_manifest()
        return manifest.get("generation", 0)
    except Exception as exc:
        LOGGER.debug(
            "mcp_manifest_read_failed",
            error_type=type(exc).__name__,
        )
        return 0


def safe_table(reader: Any, logical_name: str) -> pa.Table:
    try:
        table = reader.read_table(logical_name)
    except Exception as exc:
        LOGGER.warning(
            "mcp_table_read_failed",
            table=logical_name,
            error_type=type(exc).__name__,
        )
        return pa.table({})
    if not isinstance(table, pa.Table):
        return pa.table({})
    return table


def safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def normalize_repo_path(path: Any) -> str:
    if path is None:
        return ""
    normalized = str(path).replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    while "//" in normalized:
        normalized = normalized.replace("//", "/")
    return normalized


def normalize_file_path(path: Any) -> str | None:
    if path is None:
        return None
    return normalize_repo_path(path)


def community_label(row: dict[str, Any]) -> str | None:
    """Canonical community label precedence: llm_label → heuristic_label → name."""
    for key in ("llm_label", "heuristic_label", "name"):
        value = row.get(key)
        if value is None:
            continue
        text = str(value)
        if text.strip():
            return text
    return None


def load_tracking(reader: Any) -> dict[str, dict[str, Any]]:
    try:
        raw = reader.get_all_file_tracking()
    except Exception as exc:
        LOGGER.warning(
            "mcp_file_tracking_read_failed",
            error_type=type(exc).__name__,
        )
        raw = {}
    normalized: dict[str, dict[str, Any]] = {}
    if isinstance(raw, dict):
        for path, row in raw.items():
            if not isinstance(row, dict):
                continue
            key = normalize_repo_path(str(path))
            if key:
                normalized.setdefault(key, row)
    if normalized:
        return normalized
    table = safe_table(reader, "file_tracking")
    if table.num_rows == 0:
        return {}
    try:
        rows = table.to_pylist()
    except Exception as exc:
        LOGGER.warning(
            "mcp_file_tracking_rows_failed",
            error_type=type(exc).__name__,
        )
        return {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = normalize_repo_path(str(row.get("file_path") or ""))
        if key:
            normalized[key] = row
    return normalized


def suffix_matches(
    target: str,
    candidates: list[str],
    *,
    limit: int = MAX_SUFFIX_MATCHES,
) -> list[str]:
    target_norm = normalize_repo_path(target)
    if not target_norm:
        return []
    target_lower = target_norm.lower()
    target_base = target_lower.rsplit("/", 1)[-1]
    scored: list[tuple[int, str]] = []
    for candidate in sorted(set(candidates)):
        cand_lower = candidate.lower()
        cand_base = cand_lower.rsplit("/", 1)[-1]
        if cand_lower == target_lower:
            score = 4
        elif cand_lower.endswith("/" + target_lower) or target_lower.endswith(
            "/" + cand_lower
        ):
            score = 3
        elif cand_base == target_base:
            score = 2
        elif cand_lower.endswith(target_lower) or target_lower.endswith(cand_lower):
            score = 1
        else:
            continue
        scored.append((-score, candidate))
    scored.sort()
    return [candidate for _score, candidate in scored[:limit]]


def candidate_dict(
    row: dict[str, Any],
    file_paths: dict[int, str],
) -> dict[str, Any]:
    return {
        "entity_id": str(row.get("entity_id") or ""),
        "entity_type": str(row.get("entity_type") or ""),
        "file": file_paths.get(row.get("file_id", -1), ""),
        "start_line": row.get("start_line"),
        "end_line": row.get("end_line"),
    }


def candidate_sort_key(candidate: dict[str, Any]) -> tuple[Any, ...]:
    start_line = candidate.get("start_line")
    return (
        str(candidate.get("file") or ""),
        start_line is None,
        start_line if start_line is not None else 0,
        str(candidate.get("entity_id") or ""),
    )


def normalize_relation_type_name(value: str) -> str:
    upper = value.strip().upper()
    inverse = INVERSE_TO_FORWARD.get(upper)
    return inverse.name if inverse is not None else upper


def normalize_relation_type_names(
    relation_types: list[str] | None,
) -> list[str] | None:
    if relation_types is None:
        return None
    return [normalize_relation_type_name(item) for item in relation_types]


def validate_relation_types(
    relation_types: Any,
    *,
    structural_only: bool = False,
) -> tuple[list[str] | None, Any | None]:
    """Validate relation_types and normalize legacy inverse names."""
    if relation_types is None:
        return None, None
    if not isinstance(relation_types, (list, tuple)):
        return None, err(
            "relation_types must be a list of strings.",
            error_type=CLIENT_ERROR,
            hint="Pass relation type names like ['CALLS', 'IMPORTS'].",
        )
    if not relation_types:
        return None, None
    normalized: list[str] = []
    for item in relation_types:
        if not isinstance(item, str) or not item.strip():
            return None, err(
                "relation_types must contain only non-empty strings.",
                error_type=CLIENT_ERROR,
                hint="Pass relation type names like ['CALLS', 'IMPORTS'].",
            )
        normalized.append(normalize_relation_type_name(item))
    requested = sorted(set(normalized))
    if not structural_only:
        return requested, None
    traversable = [
        rt for rt in requested if rt in TRACE_TRAVERSABLE_RELATIONS
    ]
    if not traversable:
        return None, err(
            f"None of the requested relation_types are traversable structural edges: "
            f"{requested}. batho_impact only expands structural relations; "
            "use graph_query(relation_types=...) for annotation/inferred edges.",
            error_type=CLIENT_ERROR,
            hint="Drop the non-structural types, or query them via graph_query.",
        )
    return traversable, None


def value_type_of(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "list"
    return "mixed"


def resolve_value_type(types_seen: set[str]) -> str:
    if len(types_seen) == 1:
        return next(iter(types_seen))
    return "mixed"


def collect_relations(
    reader: Any,
    rows: list[dict[str, Any]],
    *,
    fid: int | None,
    file_path: str | None,
    role_mask: int | None,
    confidence_threshold: float | None,
    relation_types: list[str] | None,
    relation_direction: str,
) -> list[dict[str, Any]]:
    """Collect, normalize, filter, and deterministically dedupe graph relations."""
    rels_table = reader.read_table("rels_views")
    if rels_table.num_rows == 0 or not rows:
        return []

    rels_rows: list[dict[str, Any]] = []
    entity_ids = {row.get("entity_id", "") for row in rows}
    file_ids = {row.get("file_id", -1) for row in rows}
    for file_id in file_ids:
        artifacts = reader.get_file_artifacts_by_id(file_id)
        file_rels = artifacts.get("rels_view", []) if artifacts else []
        if file_rels:
            rels_rows.extend(file_rels)

    if relation_direction in ("incoming", "both") and entity_ids:
        eid_array = pa.array(list(entity_ids), type=pa.large_utf8())
        target_mask = pc.is_in(rels_table.column("target_id"), eid_array)
        cross_file_rels = rels_table.filter(target_mask).to_pylist()
        existing_keys = {
            (
                rel.get("source_id", ""),
                rel.get("target_id", ""),
                rel.get("relation_type", ""),
            )
            for rel in rels_rows
        }
        for rel in cross_file_rels:
            key = (
                rel.get("source_id", ""),
                rel.get("target_id", ""),
                rel.get("relation_type", ""),
            )
            if key not in existing_keys:
                rels_rows.append(rel)
                existing_keys.add(key)

        if file_path and fid is not None:
            resolver = get_resolver(reader)
            stub_mask = pc.starts_with(
                rels_table.column("target_id"), "unresolved:"
            )
            for rel in rels_table.filter(stub_mask).to_pylist():
                if resolver.file_id_for(rel.get("target_id", "")) != fid:
                    continue
                key = (
                    rel.get("source_id", ""),
                    rel.get("target_id", ""),
                    rel.get("relation_type", ""),
                )
                if key not in existing_keys:
                    rels_rows.append(rel)
                    existing_keys.add(key)

    rels_rows = normalize_legacy_rel_rows(rels_rows)

    display_resolver = get_resolver(reader)
    display_cache: dict[str, str] = {}
    for rel in rels_rows:
        target_id = rel.get("target_id", "")
        if is_unresolved(target_id):
            new_target = redirect_endpoint(
                display_resolver, target_id, display_cache
            )
            if new_target != target_id:
                rel["target_id"] = new_target
                try:
                    metadata = json.loads(rel.get("metadata_json") or "{}")
                except (ValueError, TypeError):
                    metadata = {}
                metadata["stub_id"] = target_id
                rel["metadata_json"] = json.dumps(metadata)

    if relation_types:
        rels_rows = [
            rel
            for rel in rels_rows
            if rel.get("relation_type") in relation_types
        ]

    if role_mask is not None:
        rels_rows = [
            rel
            for rel in rels_rows
            if (rel.get("roles") or 0) & role_mask != 0
        ]

    if confidence_threshold is not None:
        rels_rows = [
            rel
            for rel in rels_rows
            if (
                rel.get("confidence")
                if rel.get("confidence") is not None
                else 1.0
            )
            >= confidence_threshold
        ]

    if relation_direction == "outgoing":
        rels_rows = [
            rel for rel in rels_rows if rel.get("source_id") in entity_ids
        ]
    elif relation_direction == "incoming":
        if file_path and fid is not None:
            stub_resolver = get_resolver(reader)
            rels_rows = [
                rel
                for rel in rels_rows
                if rel.get("target_id") in entity_ids
                or stub_resolver.file_id_for(rel.get("target_id", "")) == fid
            ]
        else:
            rels_rows = [
                rel for rel in rels_rows if rel.get("target_id") in entity_ids
            ]
    else:
        rels_rows = [
            rel
            for rel in rels_rows
            if rel.get("source_id") in entity_ids
            or rel.get("target_id") in entity_ids
        ]

    seen: set[tuple[str, str, str]] = set()
    deduped: list[dict[str, Any]] = []
    for rel in rels_rows:
        key = (
            rel.get("source_id", ""),
            rel.get("target_id", ""),
            rel.get("relation_type", ""),
        )
        if key not in seen:
            seen.add(key)
            deduped.append(rel)
    return deduped


# ---------------------------------------------------------------------------
# Calendar/boundary validators shared by legacy and merged MCP surfaces.
# ---------------------------------------------------------------------------

MAX_LIST_LIMIT: int = 500
MAX_PATTERN_CHARS: int = 200


def validate_limit_offset(
    limit: Any,
    offset: Any,
    *,
    max_limit: int = MAX_LIST_LIMIT,
    limit_name: str = "limit",
) -> tuple[int, int, Any | None]:
    """Validate ``limit`` (positive, capped) and ``offset`` (non-negative)."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= max_limit):
        return 0, 0, err(
            f"{limit_name} must be an integer between 1 and {max_limit} (got {limit}).",
            error_type=CLIENT_ERROR,
            retryable=False,
            hint=f"Use {limit_name} <= {max_limit} and paginate with offset.",
        )
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return 0, 0, err(
            f"offset must be a non-negative integer (got {offset}).",
            error_type=CLIENT_ERROR,
            retryable=False,
            hint="Use offset=0 for the first page and advance by returned row count.",
        )
    return limit, offset, None


def validate_response_format(
    response_format: Any,
    *,
    allowed: tuple[str, ...] = ("concise", "detailed"),
) -> Any | None:
    if response_format not in allowed:
        return err(
            f"Invalid response_format '{response_format}'. Valid values: {list(allowed)}.",
            error_type=CLIENT_ERROR,
            retryable=False,
            hint=f"Use response_format in {list(allowed)}.",
        )
    return None


def validate_positive_int(name: str, value: Any, *, hint: str | None = None) -> Any | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return err(
            f"{name} must be a positive integer (got {value}).",
            error_type=CLIENT_ERROR,
            retryable=False,
            hint=hint or f"Use a positive integer for {name} (e.g. 25000).",
        )
    return None


def assess_regex_pattern(
    pattern: str,
    *,
    max_length: int = MAX_PATTERN_CHARS,
) -> tuple[str, str | None]:
    """Classify a user regex as ``ok``, ``invalid``, or ``unsafe`` (ReDoS-risk).

    Invalid syntax is surfaced as a client error; valid-but-unsafe patterns
    (nested quantifiers such as ``(a+)+``) are downgraded to literal substring
    matching by callers so a hostile pattern never reaches the regex engine.
    """
    import re

    if not isinstance(pattern, str):
        return "invalid", "regex pattern must be a string"
    if len(pattern) > max_length:
        return "invalid", f"pattern too long (max {max_length} chars)"
    if not pattern:
        return "ok", None

    # Complexity heuristic BEFORE compilation: track whether each group
    # contains a quantifier; a quantifier applied to such a group is nested
    # (exponential backtracking shape in backtracking engines).
    stack: list[bool] = [False]
    escaped = False
    in_class = False
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\":
            escaped = True
            i += 1
            continue
        if in_class:
            if ch == "]":
                in_class = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            i += 1
            continue
        if ch == "(":
            stack.append(False)
            i += 1
            continue
        if ch == ")":
            inner_has_quant = stack.pop() if len(stack) > 1 else False
            stack[-1] = stack[-1] or inner_has_quant
            nxt = pattern[i + 1] if i + 1 < len(pattern) else ""
            if nxt in {"+", "*", "{"} and inner_has_quant:
                return "unsafe", "nested quantifier detected; falling back to literal match"
            if nxt in {"+", "*", "{"}:
                stack[-1] = True
            i += 1
            continue
        if ch in {"+", "*", "{"}:
            stack[-1] = True
            i += 1
            continue
        i += 1

    if escaped:
        return "invalid", "trailing escape in regex pattern"
    if in_class:
        return "invalid", "unterminated character class in regex pattern"
    if len(stack) != 1:
        return "invalid", "unbalanced parentheses in regex pattern"
    try:
        re.compile(pattern)
    except re.error as exc:
        return "invalid", f"invalid regex pattern: {exc}"
    return "ok", None
