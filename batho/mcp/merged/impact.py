"""batho/mcp/merged/impact.py — MT-5 merged blast-radius impact analysis tool."""

from __future__ import annotations

import difflib
import re
from collections import Counter
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations

from batho.core.schemas import DEPRECATED_RELATIONSHIP_TYPES, INVERSE_TO_FORWARD
from batho.mcp._support import (
    PAGINATION_SCHEMA,
    TRACE_TRAVERSABLE_RELATIONS,
    artifact_preflight_error,
    candidate_dict,
    candidate_sort_key,
    canonicalize_input_path,
    check_rel_filter_columns,
    coerce_limits,
    file_paths_map,
    load_tracking,
    manifest_gen,
    mark_schema,
    pagination_block,
    quarantined_entity_ids,
    resolve_repo_for_ctx,
    result_meta,
    safe_table,
    suffix_matches,
    tool_meta,
    tool_output_schema,
    validate_rel_filters,
    validate_relation_types,
)
from batho.mcp.community_summaries import load_communities
from batho.mcp.entity_resolution import (
    EndpointResolver,
    get_resolver,
    is_unresolved,
    redirect_endpoint,
)
from batho.mcp.errors import CLIENT_ERROR, EXTERNAL_ERROR, SERVER_ERROR, err
from batho.mcp.graph_builder import normalize_legacy_rel_rows, truncate_to_budget
from batho.mcp.metadata import parse_metadata
from batho.mcp.search_ranking import score_hit
from batho.utils.logging import get_logger
from batho.utils.path_sanitizer import PathSecurityError

LOGGER = get_logger(__name__, component="mcp.merged.impact")

TOOL_NAMES: tuple[str, ...] = ("batho_impact",)

DEFAULT_LIMIT: int = 100
MAX_LIMIT: int = 500
DEFAULT_MAX_DEPTH: int = 2
MIN_MAX_DEPTH: int = 1
MAX_MAX_DEPTH: int = 4
RISK_EVIDENCE_CAP: int = 10
MAX_CANDIDATES: int = 10
MAX_NEAREST: int = 5
NEAREST_CUTOFF: float = 0.45
MAX_SUFFIX_MATCHES: int = 5
TOKEN_SPLIT_RE = re.compile(r"[^A-Za-z0-9_]+")

VALID_DIRECTIONS: frozenset[str] = frozenset({"incoming", "outgoing", "both"})
VALID_RESPONSE_FORMATS: frozenset[str] = frozenset({"concise", "detailed"})
VALID_SCOPE_KINDS: frozenset[str] = frozenset({"entity", "file"})

_SCHEMA_SCOPE: dict[str, Any] = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": sorted(VALID_SCOPE_KINDS)},
        "value": {"type": "string"},
        "resolved_entity_id": {"type": ["string", "null"]},
    },
    "required": ["kind", "value"],
    "additionalProperties": True,
}

_SCHEMA_ENTITY: dict[str, Any] = {
    "type": "object",
    "properties": {
        "entity_id": {"type": "string"},
        "name": {"type": "string"},
        "entity_type": {"type": "string"},
        "file": {"type": "string"},
        "start_line": {"type": ["integer", "null"]},
        "end_line": {"type": ["integer", "null"]},
        "depth": {"type": "integer"},
    },
    "required": [
        "entity_id",
        "name",
        "entity_type",
        "file",
        "start_line",
        "end_line",
        "depth",
    ],
    "additionalProperties": True,
}

_SCHEMA_FILE: dict[str, Any] = {
    "type": "object",
    "properties": {
        "file_path": {"type": "string"},
        "entity_count": {"type": "integer"},
        "relation_types": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["file_path", "entity_count", "relation_types"],
    "additionalProperties": True,
}

_SCHEMA_COMMUNITY: dict[str, Any] = {
    "type": "object",
    "properties": {
        "community_id": {"type": "integer"},
        "label": {"type": "string"},
        "affected_entity_count": {"type": "integer"},
    },
    "required": ["community_id", "label", "affected_entity_count"],
    "additionalProperties": True,
}

_SCHEMA_RISK_HINT: dict[str, Any] = {
    "type": "object",
    "properties": {
        "code": {"type": "string"},
        "message": {"type": "string"},
        "evidence_entity_ids": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["code", "message", "evidence_entity_ids"],
    "additionalProperties": True,
}

_SCHEMA_META: dict[str, Any] = {
    "type": "object",
    "properties": {
        "repo": {"type": "string"},
        "resolved_via": {"type": "string"},
        "artifact_generation": {"type": "integer"},
        "truncated": {"type": "boolean"},
        "pagination": PAGINATION_SCHEMA,
        "communities_unavailable": {"type": "boolean"},
        "content_truncated": {"type": "boolean"},
    },
    "required": [
        "repo",
        "resolved_via",
        "artifact_generation",
        "truncated",
        "pagination",
    ],
    "additionalProperties": True,
}

SCHEMA: dict[str, Any] = mark_schema({
    "type": "object",
    "properties": {
        "scope": _SCHEMA_SCOPE,
        "affected_entities": {"type": "array", "items": _SCHEMA_ENTITY},
        "affected_files": {"type": "array", "items": _SCHEMA_FILE},
        "affected_communities": {"type": "array", "items": _SCHEMA_COMMUNITY},
        "relation_counts": {
            "type": "object",
            "additionalProperties": {"type": "integer"},
        },
        "risk_hints": {"type": "array", "items": _SCHEMA_RISK_HINT},
        "meta": _SCHEMA_META,
    },
    "required": [
        "scope",
        "affected_entities",
        "affected_files",
        "affected_communities",
        "relation_counts",
        "risk_hints",
        "meta",
    ],
    "additionalProperties": True,
})

IMPACT_OUTPUT_SCHEMA = SCHEMA
















def _rank_nearest(
    agent_table: pa.Table,
    query: str,
    file_paths: dict[int, str],
) -> list[dict[str, Any]]:
    if agent_table.num_rows == 0:
        return []
    query = str(query or "").strip()
    if not query:
        return []
    names = set(agent_table.schema.names)
    if "entity_id" not in names or "name" not in names:
        return []
    base = agent_table
    if not query.startswith("unresolved:") and "entity_id" in names:
        try:
            base = base.filter(
                pc.invert(pc.starts_with(base.column("entity_id"), "unresolved:"))
            )
        except Exception:
            pass
    if base.num_rows == 0:
        return []
    tail = query.rsplit("::", 1)[-1].rsplit(".", 1)[-1]
    rank_query = tail if tail and tail != query else query
    terms: list[str] = []
    for term in (query, tail):
        if term and len(term) >= 2 and term not in terms:
            terms.append(term)
    for token in TOKEN_SPLIT_RE.split(query):
        if len(token) >= 2 and token not in terms:
            terms.append(token)
    terms = terms[:6]
    mask = None
    for term in terms:
        if "name" not in names:
            continue
        try:
            part = pc.match_substring(base.column("name"), term, ignore_case=True)
        except Exception:
            continue
        mask = part if mask is None else pc.or_(mask, part)
    candidate_rows: list[dict[str, Any]] = []
    if mask is not None:
        try:
            candidate_rows = base.filter(mask).to_pylist()
        except Exception:
            candidate_rows = []
    if not candidate_rows:
        try:
            all_rows = base.to_pylist()
        except Exception:
            return []
        unique_names = sorted(
            {str(row.get("name") or "") for row in all_rows if row.get("name")}
        )
        close = difflib.get_close_matches(
            rank_query, unique_names, n=20, cutoff=NEAREST_CUTOFF
        )
        close_lower = {name.lower() for name in close}
        candidate_rows = [
            row
            for row in all_rows
            if str(row.get("name") or "").lower() in close_lower
        ]
        if not candidate_rows:
            return []
    q_lower = rank_query.lower()
    scored: list[tuple[float, dict[str, Any]]] = []
    for row in candidate_rows:
        name = str(row.get("name") or "")
        name_lower = name.lower()
        if name_lower == q_lower:
            base_score = 100.0
        elif name_lower.startswith(q_lower):
            base_score = 70.0
        elif q_lower and q_lower in name_lower:
            base_score = 50.0
        elif name_lower and name_lower in q_lower:
            base_score = 40.0
        else:
            base_score = 0.0
        ratio = difflib.SequenceMatcher(None, q_lower, name_lower).ratio()
        file_path = file_paths.get(row.get("file_id", -1), "")
        try:
            kind_score = score_hit(row, rank_query, file_path)
        except Exception:
            kind_score = 0
        relevance = base_score + ratio * 50.0 + kind_score * 0.05
        scored.append((relevance, row))
    scored.sort(
        key=lambda item: (
            -round(item[0], 6),
            str(item[1].get("entity_id") or ""),
            file_paths.get(item[1].get("file_id", -1), ""),
            item[1].get("start_line") or 0,
        )
    )
    seen: set[str] = set()
    nearest: list[dict[str, Any]] = []
    for _score, row in scored:
        candidate = candidate_dict(row, file_paths)
        if candidate["entity_id"] in seen:
            continue
        seen.add(candidate["entity_id"])
        nearest.append(candidate)
        if len(nearest) >= MAX_NEAREST:
            break
    return nearest


def _resolve_entity_scope(
    agent_table: pa.Table,
    file_paths: dict[int, str],
    value: str,
) -> tuple[dict[str, Any] | None, ToolResult | None]:
    names = set(agent_table.schema.names)
    if "entity_id" not in names or "name" not in names:
        return None, err(
            "No entities found in artifact.",
            error_type=EXTERNAL_ERROR,
            hint="Run 'batho build' to populate the artifact with entities.",
        )
    try:
        matched = agent_table.filter(
            pc.equal(agent_table.column("entity_id"), value)
        ).to_pylist()
    except Exception:
        matched = []
    if matched:
        matched.sort(
            key=lambda row: (
                file_paths.get(row.get("file_id", -1), ""),
                row.get("start_line") is None,
                row.get("start_line")
                if row.get("start_line") is not None
                else 0,
                str(row.get("entity_id") or ""),
            )
        )
        return matched[0], None
    try:
        exact = agent_table.filter(
            pc.equal(agent_table.column("name"), value)
        ).to_pylist()
    except Exception:
        exact = []
    real = [
        row
        for row in exact
        if not is_unresolved(str(row.get("entity_id") or ""))
    ]
    pool = real if real else exact
    if len(pool) == 1:
        return pool[0], None
    if len(pool) > 1:
        candidates = sorted(
            (candidate_dict(row, file_paths) for row in pool),
            key=candidate_sort_key,
        )[:MAX_CANDIDATES]
        return None, err(
            f"AMBIGUOUS_ENTITY: multiple entities named '{value}' found.",
            error_type=CLIENT_ERROR,
            hint="Pass the exact entity_id from candidates as scope.value.",
            details={
                "code": "AMBIGUOUS_ENTITY",
                "error_code": "AMBIGUOUS_ENTITY",
                "candidates": candidates,
            },
        )
    nearest = _rank_nearest(agent_table, value, file_paths)
    return None, err(
        f"ENTITY_NOT_FOUND: no entity with id or name '{value}' found.",
        error_type=CLIENT_ERROR,
        hint="Use search_entities or graph_query to find the correct entity name or id.",
        details={
            "code": "ENTITY_NOT_FOUND",
            "error_code": "ENTITY_NOT_FOUND",
            "nearest_matches": nearest,
            "nearest": nearest,
        },
    )


def _rows_for_ids(agent_table: pa.Table, ids: set[str]) -> dict[str, dict[str, Any]]:
    if not ids or agent_table.num_rows == 0:
        return {}
    if "entity_id" not in agent_table.schema.names:
        return {}
    try:
        id_col = agent_table.column("entity_id")
        value_set = pa.array(sorted(ids), type=id_col.type)
        filtered = agent_table.filter(pc.is_in(id_col, value_set=value_set))
        return {
            str(row.get("entity_id") or ""): row
            for row in filtered.to_pylist()
        }
    except Exception as exc:
        LOGGER.warning(
            "impact_rows_for_ids_failed",
            error_type=type(exc).__name__,
        )
        try:
            wanted = set(ids)
            return {
                str(row.get("entity_id") or ""): row
                for row in agent_table.to_pylist()
                if str(row.get("entity_id") or "") in wanted
            }
        except Exception:
            return {}


def _load_communities(reader: Any) -> list[dict[str, Any]] | None:
    try:
        artifact_dir = Path(reader.artifact_dir)
    except Exception:
        return None
    try:
        from batho.modules.storage.arrow_bundle.manager import BathoBundleManager

        if not artifact_dir.is_dir():
            return None
        if BathoBundleManager(artifact_dir).active_path("communities") is None:
            return None
    except Exception:
        return None
    try:
        rows = load_communities(artifact_dir)
    except Exception as exc:
        LOGGER.warning(
            "impact_communities_load_failed",
            error_type=type(exc).__name__,
        )
        return None
    return list(rows) if isinstance(rows, list) else []




def _empty_indexed_rel_table() -> pa.Table:
    return pa.table(
        {
            "source_id": pa.array([], type=pa.string()),
            "target_id": pa.array([], type=pa.string()),
            "relation_type": pa.array([], type=pa.string()),
            "_row_idx": pa.array([], type=pa.int64()),
        }
    )


def _prepare_rel_scan(
    rels_table: pa.Table,
    relation_filter: list[str] | None,
    role_mask: int | None,
    confidence_threshold: float | None,
) -> tuple[pa.Table, pa.Table]:
    """Project rels once into a traversal table and a TESTED_BY endpoint table."""
    empty_tested = pa.table(
        {
            "source_id": pa.array([], type=pa.string()),
            "target_id": pa.array([], type=pa.string()),
        }
    )
    if rels_table.num_rows == 0:
        return _empty_indexed_rel_table(), empty_tested
    names = set(rels_table.schema.names)
    if not {"source_id", "target_id", "relation_type"} <= names:
        return _empty_indexed_rel_table(), empty_tested
    needed = ["source_id", "target_id", "relation_type"]
    if role_mask is not None and "roles" in names:
        needed.append("roles")
    if confidence_threshold is not None and "confidence" in names:
        needed.append("confidence")
    base = rels_table.select(needed)
    try:
        tested = base.filter(
            pc.equal(base.column("relation_type"), "TESTED_BY")
        ).select(["source_id", "target_id"])
    except Exception as exc:
        LOGGER.debug(
            "impact_tested_by_scan_failed",
            error_type=type(exc).__name__,
        )
        tested = empty_tested
    table = base
    rel_col = table.column("relation_type")
    if relation_filter is None:
        allowed = sorted(
            TRACE_TRAVERSABLE_RELATIONS | DEPRECATED_RELATIONSHIP_TYPES
        )
        try:
            table = table.filter(
                pc.is_in(rel_col, value_set=pa.array(allowed, type=rel_col.type))
            )
        except Exception:
            table = table.slice(0, 0)
    else:
        inverse_map = {
            forward.name: legacy
            for legacy, forward in INVERSE_TO_FORWARD.items()
        }
        names_to_match = sorted(
            set(relation_filter)
            | {
                inverse_map[rt]
                for rt in relation_filter
                if rt in inverse_map
            }
        )
        mask = None
        for name in names_to_match:
            part = pc.equal(rel_col, name)
            mask = part if mask is None else pc.or_(mask, part)
        table = table.filter(mask) if mask is not None else table.slice(0, 0)
    if table.num_rows == 0:
        return _empty_indexed_rel_table(), tested
    if role_mask is not None and "roles" in table.schema.names:
        roles_field = table.schema.field("roles")
        roles_col = pc.fill_null(
            table.column("roles"), pa.scalar(0, type=roles_field.type)
        )
        bit = pc.bit_wise_and(
            roles_col, pa.scalar(role_mask, type=roles_field.type)
        )
        table = table.filter(pc.not_equal(bit, 0))
    if table.num_rows == 0:
        return _empty_indexed_rel_table(), tested
    if confidence_threshold is not None and "confidence" in table.schema.names:
        conf_field = table.schema.field("confidence")
        conf_col = pc.fill_null(
            table.column("confidence"), pa.scalar(1.0, type=conf_field.type)
        )
        table = table.filter(
            pc.greater_equal(
                conf_col,
                pa.scalar(float(confidence_threshold), type=conf_field.type),
            )
        )
    if table.num_rows == 0:
        return _empty_indexed_rel_table(), tested
    selected = table.select(["source_id", "target_id", "relation_type"])
    indexed = selected.append_column(
        "_row_idx", pa.array(range(selected.num_rows), type=pa.int64())
    )
    return indexed, tested


def _tested_by_incident_from_table(
    tested_table: pa.Table,
    seed_ids: set[str],
    resolver: EndpointResolver | None,
) -> bool:
    if not seed_ids or tested_table.num_rows == 0:
        return False
    names = set(tested_table.schema.names)
    if not {"source_id", "target_id"} <= names:
        return False
    src_col = tested_table.column("source_id")
    tgt_col = tested_table.column("target_id")
    seed_list = sorted(seed_ids)
    try:
        src_seeds = pa.array(seed_list, type=src_col.type)
        tgt_seeds = pa.array(seed_list, type=tgt_col.type)
        direct_mask = pc.or_(
            pc.is_in(src_col, value_set=src_seeds),
            pc.is_in(tgt_col, value_set=tgt_seeds),
        )
        if pc.any(direct_mask).as_py():
            return True
        unresolved_mask = pc.or_(
            pc.starts_with(src_col, "unresolved:"),
            pc.starts_with(tgt_col, "unresolved:"),
        )
        unresolved_rows = tested_table.filter(unresolved_mask).select(
            ["source_id", "target_id"]
        ).to_pylist()
    except Exception as exc:
        LOGGER.debug(
            "impact_tested_by_filter_failed",
            error_type=type(exc).__name__,
        )
        unresolved_rows = tested_table.select(
            ["source_id", "target_id"]
        ).to_pylist()
    cache: dict[str, str] = {}
    for row in unresolved_rows:
        sid = str(row.get("source_id") or "")
        tid = str(row.get("target_id") or "")
        if sid in seed_ids or tid in seed_ids:
            return True
        if resolver is not None:
            if (
                is_unresolved(sid)
                and redirect_endpoint(resolver, sid, cache) in seed_ids
            ):
                return True
            if (
                is_unresolved(tid)
                and redirect_endpoint(resolver, tid, cache) in seed_ids
            ):
                return True
    return False


def _unresolved_alias_map(
    traversal_table: pa.Table,
    resolver: EndpointResolver | None,
    redirect_cache: dict[str, str],
) -> dict[str, set[str]]:
    aliases: dict[str, set[str]] = {}
    if resolver is None or traversal_table.num_rows == 0:
        return aliases
    stubs: set[str] = set()
    for column_name in ("source_id", "target_id"):
        column = traversal_table.column(column_name)
        try:
            mask = pc.starts_with(column, "unresolved:")
            filtered = pc.filter(column, mask)
            if len(filtered):
                for value in pc.unique(filtered).to_pylist():
                    if value:
                        stubs.add(str(value))
        except Exception as exc:
            LOGGER.debug(
                "impact_unresolved_scan_failed",
                column=column_name,
                error_type=type(exc).__name__,
            )
    for stub in sorted(stubs):
        resolved = redirect_endpoint(resolver, stub, redirect_cache)
        if resolved and resolved != stub:
            aliases.setdefault(resolved, set()).add(stub)
    return aliases


def _fetch_frontier_table(
    traversal_table: pa.Table,
    frontier: set[str],
    aliases: dict[str, set[str]],
) -> pa.Table:
    if not frontier or traversal_table.num_rows == 0:
        return traversal_table.slice(0, 0)
    match_ids: set[str] = set(frontier)
    for node_id in frontier:
        extra = aliases.get(node_id)
        if extra:
            match_ids.update(extra)
    if not match_ids:
        return traversal_table.slice(0, 0)
    src_col = traversal_table.column("source_id")
    tgt_col = traversal_table.column("target_id")
    try:
        sorted_ids = sorted(match_ids)
        src_set = pa.array(sorted_ids, type=src_col.type)
        tgt_set = pa.array(sorted_ids, type=tgt_col.type)
        mask = pc.or_(
            pc.is_in(src_col, value_set=src_set),
            pc.is_in(tgt_col, value_set=tgt_set),
        )
        return traversal_table.filter(mask)
    except Exception as exc:
        LOGGER.debug(
            "impact_frontier_arrow_filter_failed",
            error_type=type(exc).__name__,
        )
        try:
            rows = [
                row
                for row in traversal_table.to_pylist()
                if str(row.get("source_id") or "") in match_ids
                or str(row.get("target_id") or "") in match_ids
            ]
            if not rows:
                return traversal_table.slice(0, 0)
            return pa.Table.from_pylist(rows, schema=traversal_table.schema)
        except Exception as fallback_exc:
            LOGGER.debug(
                "impact_frontier_fallback_failed",
                error_type=type(fallback_exc).__name__,
            )
            return traversal_table.slice(0, 0)


def _edge_from_rel_row(
    row: dict[str, Any],
    resolver: EndpointResolver | None,
    redirect_cache: dict[str, str],
) -> tuple[int, dict[str, str]] | None:
    idx = row.get("_row_idx")
    try:
        row_idx = int(idx)
    except (TypeError, ValueError):
        row_idx = -1
    normalized_rows = normalize_legacy_rel_rows([row])
    if not normalized_rows:
        return None
    norm = normalized_rows[0]
    sid = str(norm.get("source_id") or "")
    tid = str(norm.get("target_id") or "")
    if resolver is not None:
        if is_unresolved(sid):
            sid = redirect_endpoint(resolver, sid, redirect_cache)
        if is_unresolved(tid):
            tid = redirect_endpoint(resolver, tid, redirect_cache)
    rt = str(norm.get("relation_type") or "")
    if not sid or not tid or not rt or sid == tid:
        return None
    return row_idx, {
        "source_id": sid,
        "target_id": tid,
        "relation_type": rt,
    }


def _collect_frontier_edges(
    traversal_table: pa.Table,
    seed_ids: set[str],
    *,
    max_depth: int,
    direction: str,
    quarantined_ids: set[str],
    resolver: EndpointResolver | None,
    redirect_cache: dict[str, str],
) -> tuple[list[dict[str, str]], dict[str, int], set[str]]:
    aliases = _unresolved_alias_map(
        traversal_table, resolver, redirect_cache
    )
    depth_map: dict[str, int] = {seed_id: 0 for seed_id in seed_ids}
    visited = set(seed_ids)
    frontier = set(seed_ids)
    affected_ids: set[str] = set()
    edge_by_idx: dict[int, dict[str, str]] = {}
    frontier_depth = 0
    while frontier and frontier_depth < max_depth:
        candidates = _fetch_frontier_table(
            traversal_table, frontier, aliases
        )
        new_edges: list[tuple[int, dict[str, str]]] = []
        if candidates.num_rows:
            for row in candidates.to_pylist():
                parsed = _edge_from_rel_row(row, resolver, redirect_cache)
                if parsed is None:
                    continue
                idx, edge = parsed
                if idx in edge_by_idx:
                    continue
                edge_by_idx[idx] = edge
                new_edges.append((idx, edge))
        next_frontier: set[str] = set()
        for _idx, edge in new_edges:
            sid = edge["source_id"]
            tid = edge["target_id"]
            neighbors: list[str] = []
            if direction in ("outgoing", "both") and sid in frontier:
                neighbors.append(tid)
            if direction in ("incoming", "both") and tid in frontier:
                neighbors.append(sid)
            for neighbor in neighbors:
                if neighbor in visited:
                    continue
                if is_unresolved(neighbor) or neighbor in quarantined_ids:
                    continue
                visited.add(neighbor)
                depth_map[neighbor] = frontier_depth + 1
                affected_ids.add(neighbor)
                if frontier_depth + 1 < max_depth:
                    next_frontier.add(neighbor)
        frontier = next_frontier
        frontier_depth += 1
    edges = sorted(
        edge_by_idx.values(),
        key=lambda edge: (
            edge["source_id"],
            edge["target_id"],
            edge["relation_type"],
        ),
    )
    return edges, depth_map, affected_ids


def _metadata_values(meta: dict[str, Any], key: str) -> list[str]:
    value = meta.get(key)
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return sorted({str(item) for item in value if item not in (None, "")})
    if isinstance(value, dict):
        return []
    text = str(value)
    return [text] if text else []


def _hint(
    code: str,
    message: str,
    evidence: list[str] | set[str] | tuple[str, ...],
) -> dict[str, Any]:
    return {
        "code": code,
        "message": message,
        "evidence_entity_ids": sorted(set(evidence))[:RISK_EVIDENCE_CAP],
    }


def _build_risk_hints(
    *,
    seed_rows: list[dict[str, Any]],
    affected_rows: list[dict[str, Any]],
    affected_edges: list[dict[str, str]],
    affected_ids: set[str],
    seed_ids: set[str],
    limit: int,
    tested_by_incident: bool,
) -> list[dict[str, Any]]:
    hints: list[dict[str, Any]] = []
    all_rows = seed_rows + affected_rows
    public_ids = sorted({
        str(row.get("entity_id") or "")
        for row in all_rows
        if row.get("is_exported") is True
    })
    if public_ids:
        hints.append(
            _hint(
                "public_api",
                "Seed or affected entities are exported public API.",
                public_ids,
            )
        )
    entry_ids = sorted({
        str(row.get("entity_id") or "")
        for row in all_rows
        if str(row.get("entity_type") or "").upper() == "ENTRY_POINT"
    })
    if entry_ids:
        hints.append(
            _hint(
                "entry_point",
                "Seed or affected entities include an entry point.",
                entry_ids,
            )
        )
    affected_count = len(affected_ids)
    if affected_count > (limit / 2) or affected_count > 50:
        hints.append(
            _hint(
                "high_fanout",
                "Affected entity count exceeds the high-fanout threshold.",
                sorted(affected_ids),
            )
        )
    domains_by_entity: dict[str, list[str]] = {}
    for row in affected_rows:
        eid = str(row.get("entity_id") or "")
        meta = parse_metadata(row.get("metadata_json"))
        domains = _metadata_values(meta, "bsg.domain")
        if domains:
            domains_by_entity[eid] = domains
    all_domains = {
        domain
        for domains in domains_by_entity.values()
        for domain in domains
    }
    if len(all_domains) > 1:
        hints.append(
            _hint(
                "cross_domain",
                "Affected entities span more than one domain.",
                sorted(domains_by_entity),
            )
        )
    has_affected_test = any(
        "TEST" in _metadata_values(parse_metadata(row.get("metadata_json")), "bsg.category")
        for row in affected_rows
    )
    if seed_ids and not tested_by_incident and not has_affected_test:
        hints.append(
            _hint(
                "no_test_coverage",
                "No TESTED_BY edge incident to seed and no affected test entities.",
                sorted(seed_ids),
            )
        )
    write_evidence: list[str] = []
    for edge in affected_edges:
        if edge.get("relation_type") == "WRITES":
            write_evidence.append(edge.get("source_id", ""))
            write_evidence.append(edge.get("target_id", ""))
    write_evidence = [eid for eid in write_evidence if eid]
    if write_evidence:
        hints.append(
            _hint(
                "write_access",
                "Affected edges include WRITES relationships.",
                write_evidence,
            )
        )
    hints.sort(key=lambda hint: hint["code"])
    return hints


def _affected_communities(
    community_rows: list[dict[str, Any]] | None,
    affected_ids: set[str],
) -> tuple[list[dict[str, Any]], bool]:
    if community_rows is None:
        return [], True
    has_children: set[int] = set()
    for row in community_rows:
        parent = row.get("parent_id")
        if parent is None:
            continue
        try:
            has_children.add(int(parent))
        except (TypeError, ValueError):
            continue
    entries: list[dict[str, Any]] = []
    for row in community_rows:
        if row.get("absorbed_into") is not None:
            continue
        cid_raw = row.get("community_id")
        if cid_raw is None:
            continue
        try:
            cid = int(cid_raw)
        except (TypeError, ValueError):
            continue
        if cid in has_children:
            continue
        members = row.get("member_entity_ids") or []
        if not isinstance(members, (list, tuple, set)):
            members = []
        member_ids = {
            str(member)
            for member in members
            if member is not None
        }
        overlap = affected_ids.intersection(member_ids)
        if not overlap:
            continue
        label = (
            row.get("llm_label")
            or row.get("heuristic_label")
            or row.get("name")
            or f"community-{cid}"
        )
        entries.append({
            "community_id": cid,
            "label": str(label),
            "affected_entity_count": len(overlap),
        })
    entries.sort(
        key=lambda entry: (
            entry["community_id"],
            entry["label"],
        )
    )
    return entries, False


def _render_markdown(structured: dict[str, Any], response_format: str) -> str:
    scope = structured["scope"]
    meta = structured["meta"]
    entities = structured["affected_entities"]
    files = structured["affected_files"]
    communities = structured["affected_communities"]
    relation_counts = structured["relation_counts"]
    risk_hints = structured["risk_hints"]
    lines: list[str] = [
        f"## Batho Impact — {scope.get('kind')}: {scope.get('value')}"
    ]
    if scope.get("resolved_entity_id"):
        lines.append(f"- Resolved entity: `{scope['resolved_entity_id']}`")
    lines.append(
        f"- Artifact generation: {meta.get('artifact_generation', 0)} "
        f"(resolved via: {meta.get('resolved_via', '')})"
    )
    total_affected = meta.get("_total_affected", len(entities))
    trunc_note = " (truncated)" if meta.get("truncated") else ""
    lines.append(
        f"- Affected entities: {total_affected} (shown: {len(entities)}){trunc_note}"
    )
    lines.append("")
    lines.append("### Affected Entities")
    if not entities:
        lines.append("- (none)")
    else:
        for entity in entities:
            loc = str(entity.get("file") or "")
            start = entity.get("start_line")
            end = entity.get("end_line")
            if start is not None:
                loc += f":{start}"
                if end is not None and end != start:
                    loc += f"-{end}"
            if response_format == "detailed":
                lines.append(
                    f"- `{entity['entity_id']}` — {entity['name']} "
                    f"[{entity['entity_type']}] @ `{loc}` (depth {entity['depth']})"
                )
            else:
                lines.append(
                    f"- {entity['name']} [{entity['entity_type']}] @ `{loc}` "
                    f"(depth {entity['depth']})"
                )
    lines.append("")
    lines.append("### Affected Files")
    if not files:
        lines.append("- (none)")
    else:
        for item in files:
            rels = ", ".join(item.get("relation_types") or []) or "none"
            lines.append(
                f"- `{item['file_path']}` — {item['entity_count']} entities; "
                f"relations: {rels}"
            )
    lines.append("")
    lines.append("### Relation Counts")
    if relation_counts:
        for rel_type in sorted(relation_counts):
            lines.append(f"- {rel_type}: {relation_counts[rel_type]}")
    else:
        lines.append("- (none)")
    lines.append("")
    lines.append("### Risk Hints")
    if not risk_hints:
        lines.append("- (none)")
    else:
        for hint in risk_hints:
            evidence = ", ".join(hint.get("evidence_entity_ids") or []) or "none"
            lines.append(
                f"- `{hint['code']}`: {hint['message']} (evidence: {evidence})"
            )
    lines.append("")
    lines.append("### Affected Communities")
    if meta.get("communities_unavailable"):
        lines.append("- (communities table unavailable)")
    elif not communities:
        lines.append("- (none)")
    else:
        for community in communities:
            lines.append(
                f"- [{community['community_id']}] {community['label']} — "
                f"{community['affected_entity_count']} affected entities"
            )
    return "\n".join(lines)


def register(app: FastMCP, ctx: Any) -> None:
    if "batho_impact" not in ctx.allowed_names:
        return

    @app.tool(
        title="Batho Impact",
        output_schema=tool_output_schema(SCHEMA),
        meta=tool_meta("retrieval", True),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            openWorldHint=False,
            destructiveHint=False,
            idempotentHint=True,
        ),
    )
    def batho_impact(
        scope: dict[str, Any],
        repo: str | None = None,
        direction: str = "incoming",
        max_depth: int = DEFAULT_MAX_DEPTH,
        relation_types: list[str] | None = None,
        symbol_roles: list[str] | None = None,
        confidence_threshold: float | None = None,
        limit: int = DEFAULT_LIMIT,
        include_communities: bool = True,
        response_format: str = "concise",
        max_tokens: int = 25000,
    ) -> ToolResult:
        """Compute a deterministic, read-only blast-radius impact report.

        USE to answer "what depends on X / what breaks if I change X" for an
        entity (exact id or unique name) or a tracked file. Performs a bounded
        BFS with direction/max_depth(1..4)/relation_types(default 18 structural)/
        symbol_roles/confidence filters, excludes the seed, unresolved stubs,
        and quarantined entities from affected sets, and aggregates affected
        entities, files, leaf non-absorbed communities, relation counts, and
        fixed deterministic risk hints. Nothing is written and repeated calls
        are byte-identical.

        Args:
            scope: Object {"kind": "entity" | "file", "value": "..."}.
            repo: Registered repo name; omitted resolves via the artifact-aware ladder.
            direction: 'incoming' (default), 'outgoing', or 'both'.
            max_depth: BFS depth limit, clamped to 1..4. Default 2.
            relation_types: Optional structural relation types; defaults to the 18 trace-traversable types.
            symbol_roles: Optional symbol role filter list (OR semantics).
            confidence_threshold: Optional minimum edge confidence in [0.0, 1.0].
            limit: Maximum affected_entities returned, clamped to 1..500. Default 100.
            include_communities: Include affected leaf non-absorbed communities. Default True.
            response_format: 'concise' (default) or 'detailed'.
            max_tokens: Token budget for markdown content. Default 25000.
        """
        limits_obj = coerce_limits(getattr(ctx, "limits", None))

        if not isinstance(scope, dict):
            return err(
                "scope must be an object with 'kind' and 'value'.",
                error_type=CLIENT_ERROR,
                hint="Pass scope={'kind': 'entity', 'value': '<id-or-name>'} or scope={'kind': 'file', 'value': '<tracked-path>'}.",
                details={"code": "INVALID_SCOPE"},
            )
        kind = scope.get("kind")
        raw_value = scope.get("value")
        if kind not in VALID_SCOPE_KINDS:
            return err(
                f"Invalid scope.kind: '{kind}'. Valid values: ['entity', 'file'].",
                error_type=CLIENT_ERROR,
                hint="Use scope.kind='entity' or scope.kind='file'.",
                details={"code": "INVALID_SCOPE"},
            )
        if not isinstance(raw_value, str) or not raw_value.strip():
            return err(
                "scope.value must be a non-empty string.",
                error_type=CLIENT_ERROR,
                hint="Pass an entity id/name or a repo-relative tracked file path.",
                details={"code": "INVALID_SCOPE"},
            )
        value = raw_value.strip()
        if direction not in VALID_DIRECTIONS:
            return err(
                f"Invalid direction: '{direction}'. Valid values: ['incoming', 'outgoing', 'both'].",
                error_type=CLIENT_ERROR,
                hint="Use 'incoming' (default), 'outgoing', or 'both'.",
            )
        if isinstance(max_depth, bool) or not isinstance(max_depth, int):
            return err(
                "max_depth must be an integer between 1 and 4.",
                error_type=CLIENT_ERROR,
                hint="Use max_depth=2 (default), or a value from 1 to 4.",
            )
        max_depth = min(max(max_depth, MIN_MAX_DEPTH), MAX_MAX_DEPTH)
        if isinstance(limit, bool) or not isinstance(limit, int):
            return err(
                f"limit must be an integer between 1 and {MAX_LIMIT}.",
                error_type=CLIENT_ERROR,
                hint=f"Use limit={DEFAULT_LIMIT} (default), capped at {MAX_LIMIT}.",
            )
        limit = min(max(limit, 1), MAX_LIMIT)
        if not isinstance(include_communities, bool):
            return err(
                "include_communities must be a boolean.",
                error_type=CLIENT_ERROR,
                hint="Use include_communities=true or false.",
            )
        if response_format not in VALID_RESPONSE_FORMATS:
            return err(
                f"Invalid response_format: '{response_format}'. Valid values: ['concise', 'detailed'].",
                error_type=CLIENT_ERROR,
                hint="Use 'concise' (default) or 'detailed'.",
            )
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1:
            return err(
                "max_tokens must be a positive integer.",
                error_type=CLIENT_ERROR,
                hint="Use e.g. max_tokens=25000.",
            )
        for list_name, list_value in (
            ("relation_types", relation_types),
            ("symbol_roles", symbol_roles),
        ):
            if isinstance(list_value, (list, tuple)) and len(list_value) > limits_obj.max_filter_list:
                return err(
                    f"{list_name} exceeds the maximum of {limits_obj.max_filter_list} entries.",
                    error_type=CLIENT_ERROR,
                    hint=f"Narrow {list_name} to at most {limits_obj.max_filter_list} values.",
                )
        if confidence_threshold is not None:
            if isinstance(confidence_threshold, bool) or not isinstance(
                confidence_threshold, (int, float)
            ):
                return err(
                    "confidence_threshold must be a number between 0.0 and 1.0.",
                    error_type=CLIENT_ERROR,
                    hint="Use e.g. confidence_threshold=0.85.",
                )
            if not 0.0 <= float(confidence_threshold) <= 1.0:
                return err(
                    f"confidence_threshold must be between 0.0 and 1.0 (got {confidence_threshold}).",
                    error_type=CLIENT_ERROR,
                    hint="Use a value like 0.85 for high-confidence edges, or 0.0 for all edges.",
                )
        role_mask, filter_err = validate_rel_filters(
            symbol_roles, confidence_threshold, direction
        )
        if filter_err is not None:
            return filter_err
        relation_filter, rel_err = validate_relation_types(relation_types, structural_only=True)
        if rel_err is not None:
            return rel_err
        min_conf = (
            float(confidence_threshold)
            if confidence_threshold is not None
            else None
        )

        try:
            repo_name, reader, resolved_via = resolve_repo_for_ctx(repo, ctx)
        except ValueError as exc:
            return err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="Call list_repos to see available repos.",
            )
        entry = ctx.registry.get(repo_name) if getattr(ctx, "registry", None) else None
        artifact_err = artifact_preflight_error(repo_name, entry)
        if artifact_err is not None:
            return artifact_err
        column_err = check_rel_filter_columns(reader, role_mask, min_conf)
        if column_err is not None:
            return column_err

        try:
            agent_table = safe_table(reader, "agent_views")
            if not agent_table.schema.names:
                return err(
                    "No entity data found in artifact.",
                    error_type=EXTERNAL_ERROR,
                    hint="Run 'batho build' to populate the artifact with entities.",
                )
            rels_table = safe_table(reader, "rels_views")
            file_paths = file_paths_map(reader)
            tracking = load_tracking(reader)
            generation = manifest_gen(reader)
            quarantined_ids = quarantined_entity_ids(agent_table)

            if kind == "entity":
                seed_row, seed_err = _resolve_entity_scope(
                    agent_table, file_paths, value
                )
                if seed_err is not None:
                    return seed_err
                assert seed_row is not None
                seed_id = str(seed_row.get("entity_id") or "")
                seed_ids = {seed_id}
                seed_rows = [seed_row]
                scope_payload: dict[str, Any] = {
                    "kind": "entity",
                    "value": value,
                    "resolved_entity_id": seed_id,
                }
            else:
                try:
                    norm_fp = canonicalize_input_path(value)
                    while norm_fp.startswith("./"):
                        norm_fp = norm_fp[2:]
                except PathSecurityError as exc:
                    return err(
                        str(exc),
                        error_type=CLIENT_ERROR,
                        hint="scope.value must be a repo-relative path with forward slashes and no '..' components.",
                        details={"code": "FILE_NOT_FOUND"},
                    )
                if not norm_fp:
                    return err(
                        "scope.value must be a non-empty repo-relative path.",
                        error_type=CLIENT_ERROR,
                        hint="Pass a repo-relative tracked path like 'src/app.py'.",
                        details={"code": "FILE_NOT_FOUND"},
                    )
                if not tracking:
                    return err(
                        "No file tracking data found in artifact.",
                        error_type=EXTERNAL_ERROR,
                        hint="Run 'batho build' to populate the artifact with tracked files.",
                    )
                file_row = tracking.get(norm_fp)
                if file_row is None:
                    matches = suffix_matches(norm_fp, list(tracking.keys()))
                    return err(
                        f"FILE_NOT_FOUND: no tracked file '{norm_fp}'.",
                        error_type=CLIENT_ERROR,
                        hint="Check the path or use one of the nearest matches.",
                        details={
                            "code": "FILE_NOT_FOUND",
                            "error_code": "FILE_NOT_FOUND",
                            "file_path": norm_fp,
                            "matches": matches,
                            "nearest_matches": matches,
                        },
                    )
                fid_raw = file_row.get("file_id")
                if fid_raw is None:
                    return err(
                        f"FILE_NOT_FOUND: tracked file '{norm_fp}' has no file_id.",
                        error_type=CLIENT_ERROR,
                        hint="Rebuild the artifact with 'batho build'.",
                        details={
                            "code": "FILE_NOT_FOUND",
                            "error_code": "FILE_NOT_FOUND",
                            "file_path": norm_fp,
                            "matches": suffix_matches(norm_fp, list(tracking.keys())),
                        },
                    )
                try:
                    fid = int(fid_raw)
                except (TypeError, ValueError):
                    return err(
                        f"Tracked file '{norm_fp}' has an invalid file_id.",
                        error_type=EXTERNAL_ERROR,
                        hint="Rebuild the artifact with 'batho build'.",
                    )
                if "file_id" not in agent_table.schema.names:
                    seed_rows = []
                else:
                    try:
                        seed_rows = agent_table.filter(
                            pc.equal(agent_table.column("file_id"), fid)
                        ).to_pylist()
                    except Exception:
                        seed_rows = [
                            row
                            for row in agent_table.to_pylist()
                            if row.get("file_id") == fid
                        ]
                seed_rows = [
                    row
                    for row in seed_rows
                    if not is_unresolved(str(row.get("entity_id") or ""))
                    and str(row.get("entity_id") or "") not in quarantined_ids
                ]
                seed_ids = {
                    str(row.get("entity_id") or "")
                    for row in seed_rows
                    if row.get("entity_id")
                }
                scope_payload = {"kind": "file", "value": norm_fp}

            resolver: EndpointResolver | None = None
            try:
                resolver = get_resolver(reader)
            except Exception as exc:
                LOGGER.warning(
                    "impact_resolver_unavailable",
                    error_type=type(exc).__name__,
                )
                resolver = None
            traversal_table, tested_table = _prepare_rel_scan(
                rels_table, relation_filter, role_mask, min_conf
            )
            redirect_cache: dict[str, str] = {}
            edges, depth_map, affected_ids = _collect_frontier_edges(
                traversal_table,
                seed_ids,
                max_depth=max_depth,
                direction=direction,
                quarantined_ids=quarantined_ids,
                resolver=resolver,
                redirect_cache=redirect_cache,
            )

            rows_by_id = _rows_for_ids(agent_table, affected_ids | seed_ids)
            missing = {
                eid for eid in affected_ids if eid not in rows_by_id
            }
            if missing:
                affected_ids -= missing
                for eid in missing:
                    depth_map.pop(eid, None)
            affected_ids = {
                eid
                for eid in affected_ids
                if eid not in seed_ids
                and not is_unresolved(eid)
                and eid not in quarantined_ids
            }
            seed_ids = {eid for eid in seed_ids if eid in rows_by_id}
            for eid in list(depth_map):
                if eid in seed_ids or eid in affected_ids:
                    continue
                depth_map.pop(eid, None)

            affected_records: list[dict[str, Any]] = []
            for eid in sorted(affected_ids):
                row = rows_by_id.get(eid)
                if row is None:
                    continue
                file_id = row.get("file_id", -1)
                affected_records.append({
                    "entity_id": eid,
                    "name": str(row.get("name") or ""),
                    "entity_type": str(row.get("entity_type") or ""),
                    "file": file_paths.get(file_id, ""),
                    "start_line": row.get("start_line"),
                    "end_line": row.get("end_line"),
                    "depth": int(depth_map.get(eid, 0)),
                })
            affected_records.sort(
                key=lambda record: (
                    record["depth"],
                    record["file"],
                    record["start_line"] is None,
                    record["start_line"] if record["start_line"] is not None else 0,
                    record["entity_id"],
                )
            )
            total_affected = len(affected_records)
            truncated = total_affected > limit
            returned_records = affected_records[:limit]
            pagination = pagination_block(
                limit=limit,
                offset=0,
                total=total_affected,
                returned=len(returned_records),
            )

            included_depth = {
                eid: depth_y
                for eid, depth_y in depth_map.items()
                if eid in seed_ids or eid in affected_ids
            }
            affected_edges: list[dict[str, str]] = []
            for edge in edges:
                sid = edge["source_id"]
                tid = edge["target_id"]
                matched = False
                if direction in ("outgoing", "both"):
                    src_depth = included_depth.get(sid)
                    if (
                        src_depth is not None
                        and src_depth < max_depth
                        and tid in affected_ids
                    ):
                        matched = True
                if not matched and direction in ("incoming", "both"):
                    tgt_depth = included_depth.get(tid)
                    if (
                        tgt_depth is not None
                        and tgt_depth < max_depth
                        and sid in affected_ids
                    ):
                        matched = True
                if (
                    not matched
                    and sid in seed_ids
                    and tid in seed_ids
                ):
                    matched = True
                if matched:
                    affected_edges.append(edge)

            relation_counter = Counter(
                edge["relation_type"] for edge in affected_edges
            )
            relation_counts = {
                rel_type: relation_counter[rel_type]
                for rel_type in sorted(relation_counter)
            }

            id_to_file: dict[str, str] = {}
            for eid in affected_ids | seed_ids:
                row = rows_by_id.get(eid)
                if row is not None:
                    id_to_file[eid] = file_paths.get(row.get("file_id", -1), "")
            file_aggregates: dict[str, dict[str, Any]] = {}
            for record in affected_records:
                file_path = record["file"]
                entry_agg = file_aggregates.setdefault(
                    file_path,
                    {"entity_count": 0, "relation_types": set()},
                )
                entry_agg["entity_count"] += 1
            for edge in affected_edges:
                rel_type = edge["relation_type"]
                for endpoint in (edge["source_id"], edge["target_id"]):
                    if endpoint not in affected_ids:
                        continue
                    file_path = id_to_file.get(endpoint, "")
                    if file_path in file_aggregates:
                        file_aggregates[file_path]["relation_types"].add(rel_type)
            affected_files = [
                {
                    "file_path": file_path,
                    "entity_count": file_aggregates[file_path]["entity_count"],
                    "relation_types": sorted(
                        file_aggregates[file_path]["relation_types"]
                    ),
                }
                for file_path in sorted(file_aggregates)
            ]

            seed_rows_final = [
                rows_by_id[eid]
                for eid in sorted(seed_ids)
                if eid in rows_by_id
            ]
            affected_rows_final = [
                rows_by_id[eid]
                for eid in sorted(affected_ids)
                if eid in rows_by_id
            ]
            tested_by_incident = _tested_by_incident_from_table(
                tested_table, seed_ids, resolver
            )
            risk_hints = _build_risk_hints(
                seed_rows=seed_rows_final,
                affected_rows=affected_rows_final,
                affected_edges=affected_edges,
                affected_ids=affected_ids,
                seed_ids=seed_ids,
                limit=limit,
                tested_by_incident=tested_by_incident,
            )

            if include_communities:
                community_rows = _load_communities(reader)
                affected_communities, communities_unavailable = (
                    _affected_communities(community_rows, affected_ids)
                )
            else:
                affected_communities = []
                communities_unavailable = False

            meta: dict[str, Any] = {
                "repo": repo_name,
                "resolved_via": resolved_via,
                "artifact_generation": generation,
                "truncated": truncated,
                "pagination": pagination,
            }
            if include_communities and communities_unavailable:
                meta["communities_unavailable"] = True
            meta["_total_affected"] = total_affected
            structured: dict[str, Any] = {
                "scope": scope_payload,
                "affected_entities": returned_records,
                "affected_files": affected_files,
                "affected_communities": affected_communities,
                "relation_counts": relation_counts,
                "risk_hints": risk_hints,
                "meta": meta,
            }
            markdown = _render_markdown(structured, response_format)
            markdown, content_truncated = truncate_to_budget(markdown, max_tokens)
            if content_truncated:
                markdown += f"\n\n---\nTruncated to fit {max_tokens} token budget."
                meta["truncated"] = True
                meta["content_truncated"] = True
            meta.pop("_total_affected", None)
            return ToolResult(
                content=[TextContent(type="text", text=markdown)],
                structured_content=structured,
                meta=result_meta(structured),
            )
        except Exception as exc:
            LOGGER.warning(
                "impact_analysis_failed",
                error_type=type(exc).__name__,
            )
            return err(
                "Impact analysis failed due to an internal error.",
                error_type=SERVER_ERROR,
                retryable=True,
                hint="Retry; if the error persists, rebuild the artifact with 'batho build'.",
            )
