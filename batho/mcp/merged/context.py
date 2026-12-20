"""batho/mcp/merged/context.py — MT-6 merged read-only evidence bundle tool."""

from __future__ import annotations

import difflib
import hashlib
import json
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations

from batho.mcp.community_summaries import load_communities
from batho.mcp.entity_resolution import (
    KIND_EXTERNAL_PACKAGE,
    KIND_EXTERNAL_STDLIB,
    KIND_EXTERNAL_UNRESOLVED,
    external_ref_root,
    get_resolver,
    is_unresolved,
)
from batho.mcp.errors import CLIENT_ERROR, EXTERNAL_ERROR, SERVER_ERROR, err
from batho.mcp.graph_builder import (
    build_edge_dict,
    build_node_dict,
    build_source_dict,
    estimate_tokens,
    normalize_legacy_rel_rows,
    select_storage_row,
    truncate_to_budget,
)
from batho.mcp.metadata import validate_metadata_keys
from batho.mcp.search_ranking import language_for_path, rank_hits
from batho.mcp.status import artifact_identity
from batho.mcp.tools import (
    _canonicalize_untrusted_path,
    _coerce_limits,
    _file_paths_map,
    _mark_schema,
    _quarantined_entity_ids,
    _resolve_repo,
    _resolve_repo_target,
    _tool_meta,
    _tool_output_schema,
)
from batho.modules.storage.arrow_bundle.paths import resolve_bundle_dir
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from batho.utils.logging import get_logger
from batho.utils.path_sanitizer import PathSecurityError

LOGGER = get_logger(__name__, component="mcp.merged.context")

TOOL_NAMES: tuple[str, ...] = ("batho_context",)

DEFAULT_DEPTH = 1
MIN_DEPTH = 0
MAX_DEPTH = 3
DEFAULT_TOKEN_BUDGET = 8000
MIN_TOKEN_BUDGET = 256
MAX_TOKEN_BUDGET = 50000
MAX_NEIGHBORS = 50
MAX_FILE_ENTITIES = 2000
MAX_COMMUNITY_MEMBERS = 500
MAX_QUERY_RESULTS = 20
MAX_RELATIONS = 200
MAX_FILE_EDGES = 2000
MAX_QUERY_CHARS = 200
MAX_CANDIDATES = 10
MAX_NEAREST = 5
NEAREST_CUTOFF = 0.45
MAX_SUFFIX_MATCHES = 5

VALID_SCOPE_KINDS: frozenset[str] = frozenset(
    {"entity", "file", "community", "query"}
)
KIND_PRIORITY: dict[str, int] = {
    "entity": 0,
    "file": 1,
    "community": 2,
    "relation": 3,
    "source": 4,
}

_SCHEMA_CITATION: dict[str, Any] = {
    "type": "object",
    "properties": {
        "entity_id": {"type": "string"},
        "file": {"type": "string"},
        "start_line": {"type": ["integer", "null"]},
        "end_line": {"type": ["integer", "null"]},
    },
    "required": ["entity_id", "file", "start_line", "end_line"],
    "additionalProperties": True,
}

_SCHEMA_SCOPE: dict[str, Any] = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": sorted(VALID_SCOPE_KINDS)},
        "value": {"type": ["string", "integer"]},
        "resolved": {"type": ["string", "integer", "null"]},
    },
    "required": ["kind", "value", "resolved"],
    "additionalProperties": True,
}

_SCHEMA_EVIDENCE_ITEM: dict[str, Any] = {
    "type": "object",
    "properties": {
        "evidence_id": {"type": "string"},
        "kind": {
            "type": "string",
            "enum": ["entity", "file", "community", "relation", "source"],
        },
        "ref": {"type": ["string", "integer"]},
        "data": {"type": "object"},
        "citations": {"type": "array", "items": _SCHEMA_CITATION},
    },
    "required": ["evidence_id", "kind", "ref", "data", "citations"],
    "additionalProperties": True,
}

_SCHEMA_META: dict[str, Any] = {
    "type": "object",
    "properties": {
        "repo": {"type": "string"},
        "resolved_via": {"type": "string"},
        "artifact_generation": {"type": "integer"},
        "scope_kind": {"type": "string"},
        "depth": {"type": "integer"},
        "token_budget": {"type": "integer"},
        "offset": {"type": "integer"},
        "total_evidence": {"type": "integer"},
        "returned_evidence": {"type": "integer"},
        "truncated": {"type": "boolean"},
        "next_offset": {"type": ["integer", "null"]},
        "content_truncated": {"type": "boolean"},
    },
    "required": [
        "repo",
        "resolved_via",
        "artifact_generation",
        "scope_kind",
        "token_budget",
        "offset",
        "total_evidence",
        "returned_evidence",
        "truncated",
    ],
    "additionalProperties": True,
}

SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "artifact_generation": {"type": "integer"},
        "scope": _SCHEMA_SCOPE,
        "evidence": {"type": "array", "items": _SCHEMA_EVIDENCE_ITEM},
        "citations": {"type": "array", "items": _SCHEMA_CITATION},
        "truncated": {"type": "boolean"},
        "next_offset": {"type": ["integer", "null"]},
        "ordering_digest": {
            "type": "string",
            "pattern": "^[0-9a-f]{64}$",
        },
        "token_estimate": {"type": "integer"},
        "meta": _SCHEMA_META,
    },
    "required": [
        "artifact_generation",
        "scope",
        "evidence",
        "citations",
        "truncated",
        "next_offset",
        "ordering_digest",
        "token_estimate",
        "meta",
    ],
    "additionalProperties": True,
})

CONTEXT_OUTPUT_SCHEMA = SCHEMA


def _safe_table(reader: Any, logical_name: str) -> pa.Table:
    try:
        table = reader.read_table(logical_name)
    except Exception as exc:
        LOGGER.warning(
            "context_table_read_failed",
            table=logical_name,
            error_type=type(exc).__name__,
        )
        return pa.table({})
    if not isinstance(table, pa.Table):
        return pa.table({})
    return table


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )


def _resolve_repo_for_ctx(
    repo: str | None,
    ctx: Any,
) -> tuple[str, BathoBundleReader, str]:
    try:
        return _resolve_repo(repo, ctx.default_root)
    except ValueError:
        registry = getattr(ctx, "registry", None)
        if registry is None:
            raise
        target, resolved_via = _resolve_repo_target(
            repo, registry, ctx.default_root
        )
        entry = registry.get(target)
        if entry is not None:
            return target, BathoBundleReader(entry.artifact_dir), resolved_via
        artifact_dir = resolve_bundle_dir(target)
        return target, BathoBundleReader(artifact_dir), resolved_via


def _normalize_tracking_path(path: str | None) -> str:
    if path is None:
        return ""
    normalized = str(path).replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    while "//" in normalized:
        normalized = normalized.replace("//", "/")
    return normalized


def _load_tracking(reader: Any) -> dict[str, dict[str, Any]]:
    try:
        raw = reader.get_all_file_tracking()
    except Exception as exc:
        LOGGER.warning(
            "context_file_tracking_read_failed",
            error_type=type(exc).__name__,
        )
        raw = {}
    normalized: dict[str, dict[str, Any]] = {}
    if isinstance(raw, dict):
        for path, row in raw.items():
            if not isinstance(row, dict):
                continue
            key = _normalize_tracking_path(str(path))
            if key:
                normalized.setdefault(key, row)
    if normalized:
        return normalized
    table = _safe_table(reader, "file_tracking")
    if table.num_rows == 0:
        return {}
    try:
        rows = table.to_pylist()
    except Exception:
        return {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = _normalize_tracking_path(str(row.get("file_path") or ""))
        if key:
            normalized[key] = row
    return normalized


def _suffix_matches(target: str, candidates: list[str]) -> list[str]:
    target_norm = _normalize_tracking_path(target)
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
    return [candidate for _score, candidate in scored[:MAX_SUFFIX_MATCHES]]


def _rows_for_ids(
    agent_table: pa.Table,
    ids: set[str],
) -> dict[str, dict[str, Any]]:
    if not ids or agent_table.num_rows == 0 or "entity_id" not in agent_table.schema.names:
        return {}
    arr = pa.array(sorted(ids), type=pa.large_utf8())
    try:
        rows = agent_table.filter(
            pc.is_in(agent_table.column("entity_id"), arr)
        ).to_pylist()
    except Exception:
        rows = [
            row
            for row in agent_table.to_pylist()
            if str(row.get("entity_id") or "") in ids
        ]
    return {
        str(row.get("entity_id") or ""): row
        for row in rows
        if row.get("entity_id")
    }


def _fetch_rels_touching(reader: Any, ids: set[str]) -> list[dict[str, Any]]:
    if not ids:
        return []
    table = _safe_table(reader, "rels_views")
    names = set(table.schema.names)
    if table.num_rows == 0 or not {"source_id", "target_id", "relation_type"} <= names:
        return []
    arr = pa.array(sorted(ids), type=pa.large_utf8())
    try:
        mask = pc.or_(
            pc.is_in(table.column("source_id"), arr),
            pc.is_in(table.column("target_id"), arr),
        )
        rows = table.filter(mask).to_pylist()
    except Exception:
        rows = [
            row
            for row in table.to_pylist()
            if str(row.get("source_id") or "") in ids
            or str(row.get("target_id") or "") in ids
        ]
    return normalize_legacy_rel_rows(rows)


def _storage_map_for_ids(
    reader: Any,
    ids: set[str],
) -> dict[str, dict[str, Any]]:
    if not ids:
        return {}
    table = _safe_table(reader, "storage_views")
    if table.num_rows == 0 or "entity_id" not in table.schema.names:
        return {}
    arr = pa.array(sorted(ids), type=pa.large_utf8())
    try:
        rows = table.filter(
            pc.is_in(table.column("entity_id"), arr)
        ).to_pylist()
    except Exception:
        rows = [
            row
            for row in table.to_pylist()
            if str(row.get("entity_id") or "") in ids
        ]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        eid = str(row.get("entity_id") or "")
        if eid:
            grouped.setdefault(eid, []).append(row)
    out: dict[str, dict[str, Any]] = {}
    for eid, grouped_rows in grouped.items():
        selected = select_storage_row(grouped_rows)
        if selected is not None:
            out[eid] = selected
    return out


def _citation_for_row(row: dict[str, Any], file_path: str) -> dict[str, Any]:
    return {
        "entity_id": str(row.get("entity_id") or ""),
        "file": file_path,
        "start_line": row.get("start_line"),
        "end_line": row.get("end_line"),
    }


def _node_for_row(
    row: dict[str, Any],
    file_paths: dict[int, str],
    *,
    include_metadata: bool,
    metadata_keys: list[str] | None,
    limits: Any,
) -> dict[str, Any]:
    node = build_node_dict(
        row,
        storage_row=None,
        include_metadata=include_metadata,
        metadata_keys=metadata_keys,
        max_metadata_value_chars=limits.max_metadata_value_chars,
        include_source=False,
    )
    node["file"] = file_paths.get(row.get("file_id", -1), "")
    return node


def _relation_citations(
    source_id: str,
    target_id: str,
    rows_by_id: dict[str, dict[str, Any]],
    file_paths: dict[int, str],
) -> list[dict[str, Any]]:
    cites: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for eid in (source_id, target_id):
        row = rows_by_id.get(eid)
        if row is None:
            continue
        cite = _citation_for_row(
            row, file_paths.get(row.get("file_id", -1), "")
        )
        key = (
            cite["entity_id"],
            cite["file"],
            cite["start_line"],
            cite["end_line"],
        )
        if key not in seen:
            seen.add(key)
            cites.append(cite)
    return cites


def _make_relation_evidence(
    row: dict[str, Any],
    rows_by_id: dict[str, dict[str, Any]],
    file_paths: dict[int, str],
    resolver: Any,
) -> dict[str, Any]:
    source_id = str(row.get("source_id") or "")
    target_id = str(row.get("target_id") or "")
    relation_type = str(row.get("relation_type") or "")
    edge = build_edge_dict(row, resolver=resolver)
    ref = f"{source_id}->{target_id}:{relation_type}"
    return {
        "evidence_id": f"rel:{ref}",
        "kind": "relation",
        "ref": ref,
        "data": edge,
        "citations": _relation_citations(
            source_id, target_id, rows_by_id, file_paths
        ),
    }


def _candidate_dict(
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


def _candidate_sort_key(candidate: dict[str, Any]) -> tuple[Any, ...]:
    start_line = candidate.get("start_line")
    return (
        str(candidate.get("file") or ""),
        start_line is None,
        start_line if start_line is not None else 0,
        str(candidate.get("entity_id") or ""),
    )


def _rank_nearest(
    agent_table: pa.Table,
    query: str,
    file_paths: dict[int, str],
) -> list[dict[str, Any]]:
    if agent_table.num_rows == 0:
        return []
    names_set = set(agent_table.schema.names)
    if not {"entity_id", "name"} <= names_set:
        return []
    query = str(query or "").strip()
    if not query:
        return []
    rows = agent_table.to_pylist()
    real_rows = [
        row
        for row in rows
        if not is_unresolved(str(row.get("entity_id") or ""))
    ]
    pool = real_rows or rows
    unique_names = sorted(
        {str(row.get("name") or "") for row in pool if row.get("name")}
    )
    close = difflib.get_close_matches(
        query, unique_names, n=20, cutoff=NEAREST_CUTOFF
    )
    close_lower = {name.lower() for name in close}
    query_lower = query.lower()
    candidates = [
        row
        for row in pool
        if str(row.get("name") or "").lower() in close_lower
        or query_lower in str(row.get("name") or "").lower()
        or str(row.get("name") or "").lower() in query_lower
    ]
    scored: list[tuple[float, dict[str, Any]]] = []
    for row in candidates:
        name = str(row.get("name") or "")
        ratio = difflib.SequenceMatcher(
            None, query_lower, name.lower()
        ).ratio()
        bonus = 1.0 if name.lower() == query_lower else 0.0
        scored.append((ratio + bonus, row))
    scored.sort(
        key=lambda item: (
            -round(item[0], 6),
            str(item[1].get("entity_id") or ""),
            file_paths.get(item[1].get("file_id", -1), ""),
            item[1].get("start_line") or 0,
        )
    )
    nearest: list[dict[str, Any]] = []
    seen: set[str] = set()
    for _score, row in scored:
        candidate = _candidate_dict(row, file_paths)
        if candidate["entity_id"] in seen:
            continue
        seen.add(candidate["entity_id"])
        nearest.append(candidate)
        if len(nearest) >= MAX_NEAREST:
            break
    return nearest


def _resolve_entity_row(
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
        exact_id = agent_table.filter(
            pc.equal(agent_table.column("entity_id"), value)
        ).to_pylist()
    except Exception:
        exact_id = []
    if exact_id:
        exact_id.sort(
            key=lambda row: (
                file_paths.get(row.get("file_id", -1), ""),
                row.get("start_line") is None,
                row.get("start_line") if row.get("start_line") is not None else 0,
                str(row.get("entity_id") or ""),
            )
        )
        return exact_id[0], None

    try:
        exact_name = agent_table.filter(
            pc.equal(agent_table.column("name"), value)
        ).to_pylist()
    except Exception:
        exact_name = []
    real = [
        row
        for row in exact_name
        if not is_unresolved(str(row.get("entity_id") or ""))
    ]
    pool = real if real else exact_name
    if len(pool) == 1:
        return pool[0], None
    if len(pool) > 1:
        candidates = sorted(
            (_candidate_dict(row, file_paths) for row in pool),
            key=_candidate_sort_key,
        )[:MAX_CANDIDATES]
        return None, err(
            f"AMBIGUOUS_ENTITY: multiple entities named '{value}' found.",
            error_type=CLIENT_ERROR,
            hint="Pass an exact entity_id from candidates to disambiguate.",
            details={
                "code": "AMBIGUOUS_ENTITY",
                "error_code": "AMBIGUOUS_ENTITY",
                "candidates": candidates,
            },
        )
    nearest = _rank_nearest(agent_table, value, file_paths)
    return None, err(
        f"ENTITY_NOT_FOUND: no entity '{value}' found.",
        error_type=CLIENT_ERROR,
        hint="Use search_entities or batho_query to find a valid entity id or name.",
        details={
            "code": "ENTITY_NOT_FOUND",
            "error_code": "ENTITY_NOT_FOUND",
            "nearest_matches": nearest,
            "nearest": nearest,
        },
    )


def _load_community_rows(reader: Any) -> list[dict[str, Any]]:
    table = _safe_table(reader, "communities")
    rows: list[dict[str, Any]] = []
    if table.num_rows > 0:
        try:
            rows = table.to_pylist()
        except Exception:
            rows = []
    if not rows:
        try:
            rows = load_communities(reader.artifact_dir)
        except Exception:
            rows = []
    return [row for row in rows if isinstance(row, dict)]


def _lookup_leaf_community(
    rows: list[dict[str, Any]],
    entity_id: str,
) -> dict[str, Any] | None:
    if not rows:
        return None
    has_children: set[int] = set()
    for row in rows:
        parent = row.get("parent_id")
        if parent is None:
            continue
        try:
            has_children.add(int(parent))
        except (TypeError, ValueError):
            continue
    matches: list[dict[str, Any]] = []
    for row in rows:
        if row.get("absorbed_into") is not None:
            continue
        members = row.get("member_entity_ids") or []
        if entity_id not in members:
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
        matches.append(row)
    if not matches:
        return None
    matches.sort(
        key=lambda row: (
            int(row.get("level") or 0),
            int(row.get("community_id") or 0),
        )
    )
    return matches[0]


def _community_summary(row: dict[str, Any]) -> dict[str, Any]:
    parent_raw = row.get("parent_id")
    cid_raw = row.get("community_id")
    return {
        "community_id": int(cid_raw) if cid_raw is not None else 0,
        "label": (
            row.get("llm_label")
            or row.get("heuristic_label")
            or row.get("name")
        ),
        "label_source": row.get("label_source") or None,
        "label_model": row.get("label_model") or None,
        "level": int(row.get("level") or 0),
        "parent_id": int(parent_raw) if parent_raw is not None else None,
        "is_singleton": bool(row.get("is_singleton", False)),
        "entity_count": int(row.get("entity_count") or 0),
        "file_count": int(row.get("file_count") or 0),
        "name": row.get("name") or "",
        "heuristic_label": row.get("heuristic_label"),
        "llm_label": row.get("llm_label"),
    }


def _community_detail(
    row: dict[str, Any],
    members: list[str],
) -> dict[str, Any]:
    cid_raw = row.get("community_id")
    parent_raw = row.get("parent_id")
    capped = members[:MAX_COMMUNITY_MEMBERS]
    detail = _community_summary(row)
    detail.update(
        {
            "community_id": int(cid_raw) if cid_raw is not None else 0,
            "description": row.get("description"),
            "top_entities": list(row.get("top_entities") or []),
            "file_paths": list(row.get("file_paths") or []),
            "absorbed_into": row.get("absorbed_into"),
            "parent_id": int(parent_raw) if parent_raw is not None else None,
            "label_input_hash": row.get("label_input_hash"),
            "member_count": len(members),
            "member_entity_ids": capped,
            "members_truncated": len(members) > len(capped),
        }
    )
    return detail


def _safe_resolver(reader: Any) -> Any:
    try:
        return get_resolver(reader)
    except Exception as exc:
        LOGGER.warning(
            "context_resolver_unavailable",
            error_type=type(exc).__name__,
        )
        return None


def _neighbors_for_entity(
    reader: Any,
    agent_table: pa.Table,
    seed_id: str,
    *,
    depth: int,
    quarantined_ids: set[str],
    rows_by_id: dict[str, dict[str, Any]],
) -> list[str]:
    if depth <= 0:
        return []
    visited: set[str] = {seed_id}
    frontier: set[str] = {seed_id}
    neighbor_ids: list[str] = []
    for _level in range(depth):
        rel_rows = _fetch_rels_touching(reader, frontier)
        candidates: set[str] = set()
        for row in rel_rows:
            source_id = str(row.get("source_id") or "")
            target_id = str(row.get("target_id") or "")
            if source_id in frontier and target_id not in visited:
                candidates.add(target_id)
            if target_id in frontier and source_id not in visited:
                candidates.add(source_id)
        candidates -= visited
        candidates = {
            cid
            for cid in candidates
            if cid and not is_unresolved(cid) and cid not in quarantined_ids
        }
        if not candidates:
            break
        candidate_rows = _rows_for_ids(agent_table, candidates)
        valid_ids = sorted(
            cid for cid in candidates if cid in candidate_rows
        )
        remaining = MAX_NEIGHBORS - len(neighbor_ids)
        if remaining <= 0:
            break
        selected = valid_ids[:remaining]
        for cid in selected:
            rows_by_id[cid] = candidate_rows[cid]
            neighbor_ids.append(cid)
            visited.add(cid)
        frontier = set(selected)
        if len(neighbor_ids) >= MAX_NEIGHBORS or not selected:
            break
    return neighbor_ids


def _collect_entity_scope(
    reader: Any,
    value: Any,
    *,
    depth: int,
    include_source: bool,
    include_metadata: bool,
    metadata_keys: list[str] | None,
    include_relations: bool,
    include_community: bool,
    limits: Any,
    file_paths: dict[int, str],
) -> tuple[Any, list[dict[str, Any]] | None, ToolResult | None]:
    agent_table = _safe_table(reader, "agent_views")
    if agent_table.num_rows == 0:
        return None, None, err(
            "No entities found in artifact.",
            error_type=EXTERNAL_ERROR,
            hint="Run 'batho build' to populate the artifact with entities.",
        )
    row, resolve_err = _resolve_entity_row(
        agent_table, file_paths, str(value)
    )
    if resolve_err is not None:
        return None, None, resolve_err
    assert row is not None
    seed_id = str(row.get("entity_id") or "")
    quarantined_ids = _quarantined_entity_ids(agent_table)
    rows_by_id: dict[str, dict[str, Any]] = {seed_id: row}
    neighbor_ids = _neighbors_for_entity(
        reader,
        agent_table,
        seed_id,
        depth=depth,
        quarantined_ids=quarantined_ids,
        rows_by_id=rows_by_id,
    )

    evidence: list[dict[str, Any]] = []
    ordered_entity_ids = [seed_id, *neighbor_ids]
    for eid in ordered_entity_ids:
        erow = rows_by_id.get(eid)
        if erow is None:
            continue
        file_path = file_paths.get(erow.get("file_id", -1), "")
        node = _node_for_row(
            erow,
            file_paths,
            include_metadata=include_metadata,
            metadata_keys=metadata_keys,
            limits=limits,
        )
        cite = _citation_for_row(erow, file_path)
        evidence.append(
            {
                "evidence_id": f"ent:{eid}",
                "kind": "entity",
                "ref": eid,
                "data": node,
                "citations": [cite],
            }
        )

    if include_source:
        storage_map = _storage_map_for_ids(reader, {seed_id})
        storage_row = storage_map.get(seed_id)
        if storage_row is not None:
            source = build_source_dict(
                storage_row, limits.max_source_chars
            )
            seed_cite = _citation_for_row(
                row, file_paths.get(row.get("file_id", -1), "")
            )
            evidence.append(
                {
                    "evidence_id": f"src:{seed_id}",
                    "kind": "source",
                    "ref": seed_id,
                    "data": source,
                    "citations": [seed_cite],
                }
            )

    if include_community:
        community_rows = _load_community_rows(reader)
        community_row = _lookup_leaf_community(
            community_rows, seed_id
        )
        if community_row is not None:
            summary = _community_summary(community_row)
            cid = summary["community_id"]
            evidence.append(
                {
                    "evidence_id": f"com:{cid}",
                    "kind": "community",
                    "ref": cid,
                    "data": summary,
                    "citations": [],
                }
            )

    if include_relations:
        included_ids = {seed_id, *neighbor_ids}
        rel_rows = _fetch_rels_touching(reader, included_ids)
        kept: list[dict[str, Any]] = []
        for rel_row in rel_rows:
            source_id = str(rel_row.get("source_id") or "")
            target_id = str(rel_row.get("target_id") or "")
            if (
                source_id in quarantined_ids
                or target_id in quarantined_ids
            ):
                continue
            if (
                source_id == seed_id
                or target_id == seed_id
                or (source_id in included_ids and target_id in included_ids)
            ):
                kept.append(rel_row)
        kept.sort(
            key=lambda rel: (
                str(rel.get("relation_type") or ""),
                str(rel.get("source_id") or ""),
                str(rel.get("target_id") or ""),
                str(rel.get("metadata_json") or ""),
            )
        )
        seen: set[tuple[str, str, str]] = set()
        edge_rows: list[tuple[tuple[str, str, str], dict[str, Any]]] = []
        for rel_row in kept:
            key = (
                str(rel_row.get("relation_type") or ""),
                str(rel_row.get("source_id") or ""),
                str(rel_row.get("target_id") or ""),
            )
            if key in seen:
                continue
            seen.add(key)
            edge_rows.append((key, rel_row))
        edge_rows.sort(key=lambda pair: pair[0])
        edge_rows = edge_rows[:MAX_RELATIONS]
        resolver = _safe_resolver(reader)
        for _key, rel_row in edge_rows:
            evidence.append(
                _make_relation_evidence(
                    rel_row, rows_by_id, file_paths, resolver
                )
            )

    return seed_id, evidence, None


def _file_rows(
    reader: Any,
    fid: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    try:
        artifacts = reader.get_file_artifacts_by_id(fid)
        if isinstance(artifacts, dict):
            return (
                list(artifacts.get("agent_view") or []),
                list(artifacts.get("rels_view") or []),
            )
    except Exception:
        pass

    def _filtered(logical_name: str) -> list[dict[str, Any]]:
        table = _safe_table(reader, logical_name)
        if table.num_rows == 0 or "file_id" not in table.schema.names:
            return []
        try:
            return [
                row
                for row in table.to_pylist()
                if row.get("file_id") == fid
            ]
        except Exception:
            return []

    return _filtered("agent_views"), _filtered("rels_views")


def _file_connectivity_summary(
    fid: int,
    rels_rows: list[dict[str, Any]],
    *,
    resolver: Any,
    generation: int,
) -> dict[str, Any]:
    outgoing_rows: list[tuple[dict[str, Any], int, int]] = []
    incoming_rows: list[tuple[dict[str, Any], int, int]] = []
    if resolver is not None:
        try:
            cross_edges = list(resolver.cross_file_edges())
        except Exception as exc:
            LOGGER.warning(
                "context_connectivity_resolver_failed",
                error_type=type(exc).__name__,
            )
            cross_edges = []
        outgoing_rows = [item for item in cross_edges if item[1] == fid]
        incoming_rows = [item for item in cross_edges if item[2] == fid]

    def _aggregate(
        rows: list[tuple[dict[str, Any], int, int]],
    ) -> list[dict[str, Any]]:
        buckets: dict[str, dict[str, dict[str, Any]]] = {}
        for rel, sf, tf in rows:
            relation_type = str(rel.get("relation_type") or "")
            other_fid = tf if sf == fid else sf
            other_file = (
                resolver.path_for_file(other_fid)
                if resolver is not None
                else None
            ) or f"file:{other_fid}"
            confidence = rel.get("confidence")
            effective_conf = (
                float(confidence) if confidence is not None else 1.0
            )
            cell = buckets.setdefault(other_file, {}).setdefault(
                relation_type,
                {"count": 0, "max_confidence": 0.0, "via": []},
            )
            cell["count"] += 1
            cell["max_confidence"] = max(
                cell["max_confidence"], effective_conf
            )
            via_eid = (
                rel.get("target_id", "") if sf == fid else rel.get("source_id", "")
            )
            via_name = (
                resolver.name_for(via_eid) if resolver is not None else ""
            )
            if via_name and via_name not in cell["via"]:
                cell["via"].append(via_name)
        return [
            {
                "file": other_file,
                "relations": {
                    relation_type: {
                        "count": cell["count"],
                        "max_confidence": round(
                            cell["max_confidence"], 3
                        ),
                        "via": cell["via"],
                    }
                    for relation_type, cell in sorted(rels.items())
                },
            }
            for other_file, rels in sorted(buckets.items())
        ]

    depends_on = _aggregate(outgoing_rows)
    depended_on_by = _aggregate(incoming_rows)
    external: dict[str, Any] = {
        "stdlib": [],
        "packages": [],
        "unresolved_count": 0,
    }
    if resolver is not None:
        for rel in rels_rows:
            if rel.get("relation_type") == "CONTAINS":
                continue
            raw_target = str(rel.get("target_id") or "")
            try:
                target = resolver.resolve(raw_target)
            except Exception:
                continue
            if target.kind == KIND_EXTERNAL_STDLIB:
                root = external_ref_root(raw_target)
                if root:
                    external["stdlib"].append(root)
            elif target.kind == KIND_EXTERNAL_PACKAGE:
                root = external_ref_root(raw_target)
                if root:
                    external["packages"].append(root)
            elif target.kind == KIND_EXTERNAL_UNRESOLVED:
                external["unresolved_count"] += 1
    external["stdlib"] = sorted(set(external["stdlib"]))
    external["packages"] = sorted(set(external["packages"]))
    stats = {
        "outgoing_files": len(depends_on),
        "incoming_files": len(depended_on_by),
        "unresolved_stubs": external["unresolved_count"],
        "artifact_generation": generation,
    }
    return {
        "depends_on": depends_on,
        "depended_on_by": depended_on_by,
        "external": external,
        "stats": stats,
    }


def _collect_file_scope(
    reader: Any,
    value: Any,
    *,
    include_relations: bool,
    include_metadata: bool,
    metadata_keys: list[str] | None,
    limits: Any,
    file_paths: dict[int, str],
    generation: int,
) -> tuple[Any, list[dict[str, Any]] | None, ToolResult | None]:
    try:
        norm_fp = _canonicalize_untrusted_path(str(value))
        while norm_fp.startswith("./"):
            norm_fp = norm_fp[2:]
    except PathSecurityError as exc:
        return None, None, err(
            f"Invalid file path: {exc}",
            error_type=CLIENT_ERROR,
            hint="scope.value must be a repo-relative path with forward slashes and no '..' components.",
            details={"code": "INVALID_SCOPE"},
        )
    if not norm_fp:
        return None, None, err(
            "scope.value must be a non-empty repo-relative path.",
            error_type=CLIENT_ERROR,
            hint="Pass a repo-relative tracked path like 'pkg/seed.py'.",
            details={"code": "INVALID_SCOPE"},
        )
    tracking = _load_tracking(reader)
    file_row = tracking.get(norm_fp)
    if file_row is None:
        if not tracking:
            return None, None, err(
                "No file tracking data found in artifact.",
                error_type=EXTERNAL_ERROR,
                hint="Run 'batho build' to populate the artifact with tracked files.",
            )
        matches = _suffix_matches(norm_fp, list(tracking.keys()))
        return None, None, err(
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
    try:
        fid = int(fid_raw)
    except (TypeError, ValueError):
        return None, None, err(
            f"Tracked file '{norm_fp}' has an invalid file_id.",
            error_type=EXTERNAL_ERROR,
            hint="Rebuild the artifact with 'batho build'.",
        )

    agent_rows, rels_rows = _file_rows(reader, fid)
    if file_row.get("is_indexed") is False:
        file_info: dict[str, Any] = {
            "file_path": norm_fp,
            "indexed": False,
        }
    else:
        file_info = {
            "file_id": fid,
            "file_path": norm_fp,
            "content_hash": str(file_row.get("content_hash") or ""),
            "size": int(file_row.get("size") or 0),
            "updated_at": str(file_row.get("updated_at") or ""),
            "language": language_for_path(norm_fp),
        }

    sorted_rows = sorted(
        agent_rows,
        key=lambda row: (
            row.get("start_line") is None,
            row.get("start_line") if row.get("start_line") is not None else 0,
            str(row.get("entity_id") or ""),
        ),
    )
    entities_truncated = len(sorted_rows) > MAX_FILE_ENTITIES
    capped_rows = sorted_rows[:MAX_FILE_ENTITIES]
    all_rows_by_id = {
        str(row.get("entity_id") or ""): row
        for row in agent_rows
        if row.get("entity_id")
    }

    resolver = _safe_resolver(reader)
    connectivity = _file_connectivity_summary(
        fid, rels_rows, resolver=resolver, generation=generation
    )

    internal_edges: list[dict[str, Any]] = []
    if include_relations and rels_rows:
        own_ids = set(all_rows_by_id)
        normalized = normalize_legacy_rel_rows(
            [dict(row) for row in rels_rows]
        )
        normalized.sort(
            key=lambda row: (
                str(row.get("relation_type") or ""),
                str(row.get("source_id") or ""),
                str(row.get("target_id") or ""),
                str(row.get("metadata_json") or ""),
            )
        )
        seen_edges: set[tuple[str, str, str]] = set()
        kept_edges: list[tuple[tuple[str, str, str], dict[str, Any]]] = []
        for rel_row in normalized:
            source_id = str(rel_row.get("source_id") or "")
            target_id = str(rel_row.get("target_id") or "")
            if source_id not in own_ids:
                continue
            is_internal = target_id in own_ids
            if not is_internal and resolver is not None:
                try:
                    is_internal = resolver.file_id_for(target_id) == fid
                except Exception:
                    is_internal = False
            if not is_internal:
                continue
            key = (
                str(rel_row.get("relation_type") or ""),
                source_id,
                target_id,
            )
            if key in seen_edges:
                continue
            seen_edges.add(key)
            kept_edges.append((key, rel_row))
        kept_edges.sort(key=lambda pair: pair[0])
        kept_edges = kept_edges[:MAX_FILE_EDGES]
        for _key, rel_row in kept_edges:
            internal_edges.append(
                _make_relation_evidence(
                    rel_row, all_rows_by_id, file_paths, resolver
                )
            )

    evidence: list[dict[str, Any]] = []
    for row in capped_rows:
        entity_id = str(row.get("entity_id") or "")
        node = _node_for_row(
            row,
            file_paths,
            include_metadata=include_metadata,
            metadata_keys=metadata_keys,
            limits=limits,
        )
        cite = _citation_for_row(
            row, file_paths.get(row.get("file_id", -1), norm_fp)
        )
        evidence.append(
            {
                "evidence_id": f"ent:{entity_id}",
                "kind": "entity",
                "ref": entity_id,
                "data": node,
                "citations": [cite],
            }
        )

    evidence.append(
        {
            "evidence_id": f"file:{norm_fp}",
            "kind": "file",
            "ref": norm_fp,
            "data": {
                **file_info,
                "entity_count": len(capped_rows),
                "entities_truncated": entities_truncated,
                "internal_edges_count": len(internal_edges),
                "connectivity": connectivity,
            },
            "citations": [],
        }
    )
    evidence.extend(internal_edges)
    return norm_fp, evidence, None


def _collect_community_scope(
    reader: Any,
    value: Any,
    *,
    include_source: bool,
    include_metadata: bool,
    metadata_keys: list[str] | None,
    limits: Any,
    file_paths: dict[int, str],
) -> tuple[Any, list[dict[str, Any]] | None, ToolResult | None]:
    if isinstance(value, bool):
        return None, None, err(
            "scope.value must be a community id.",
            error_type=CLIENT_ERROR,
            hint="Pass a numeric community_id from batho_communities or graph_overview.",
            details={"code": "INVALID_SCOPE"},
        )
    try:
        cid = int(str(value).strip())
    except (TypeError, ValueError):
        return None, None, err(
            f"INVALID_SCOPE: community id '{value}' is not an integer.",
            error_type=CLIENT_ERROR,
            hint="Pass a numeric community_id from batho_communities or graph_overview.",
            details={"code": "INVALID_SCOPE"},
        )
    community_rows = _load_community_rows(reader)
    if not community_rows:
        return None, None, err(
            "No community data found in artifact.",
            error_type=EXTERNAL_ERROR,
            hint="Run 'batho build' to populate communities.",
        )
    matches: list[dict[str, Any]] = []
    for row in community_rows:
        row_cid = row.get("community_id")
        try:
            if int(row_cid) == cid:
                matches.append(row)
        except (TypeError, ValueError):
            continue
    if not matches:
        return None, None, err(
            f"COMMUNITY_NOT_FOUND: no community with id {cid}.",
            error_type=CLIENT_ERROR,
            hint="Use batho_communities or graph_overview to list valid community ids.",
            details={
                "code": "COMMUNITY_NOT_FOUND",
                "error_code": "COMMUNITY_NOT_FOUND",
                "community_id": cid,
            },
        )
    matches.sort(
        key=lambda row: (
            int(row.get("level") or 0),
            row.get("absorbed_into") is not None,
            int(row.get("community_id") or 0),
        )
    )
    community_row = matches[0]
    members = sorted(
        {
            str(member)
            for member in (community_row.get("member_entity_ids") or [])
            if member is not None
        }
    )
    evidence: list[dict[str, Any]] = [
        {
            "evidence_id": f"com:{cid}",
            "kind": "community",
            "ref": cid,
            "data": _community_detail(community_row, members),
            "citations": [],
        }
    ]

    capped_members = members[:MAX_COMMUNITY_MEMBERS]
    member_rows: dict[str, dict[str, Any]] = {}
    if capped_members:
        agent_table = _safe_table(reader, "agent_views")
        rows_by_id = _rows_for_ids(agent_table, set(capped_members))
        for member_id in capped_members:
            row = rows_by_id.get(member_id)
            if row is None:
                continue
            member_rows[member_id] = row
            node = _node_for_row(
                row,
                file_paths,
                include_metadata=include_metadata,
                metadata_keys=metadata_keys,
                limits=limits,
            )
            cite = _citation_for_row(
                row, file_paths.get(row.get("file_id", -1), "")
            )
            evidence.append(
                {
                    "evidence_id": f"ent:{member_id}",
                    "kind": "entity",
                    "ref": member_id,
                    "data": node,
                    "citations": [cite],
                }
            )

    if include_source and member_rows:
        storage_map = _storage_map_for_ids(
            reader, set(member_rows)
        )
        for member_id in capped_members:
            if member_id not in member_rows:
                continue
            storage_row = storage_map.get(member_id)
            if storage_row is None:
                continue
            row = member_rows[member_id]
            cite = _citation_for_row(
                row, file_paths.get(row.get("file_id", -1), "")
            )
            evidence.append(
                {
                    "evidence_id": f"src:{member_id}",
                    "kind": "source",
                    "ref": member_id,
                    "data": build_source_dict(
                        storage_row, limits.max_source_chars
                    ),
                    "citations": [cite],
                }
            )
    return cid, evidence, None


def _collect_query_scope(
    reader: Any,
    value: Any,
    *,
    include_metadata: bool,
    metadata_keys: list[str] | None,
    include_relations: bool,
    limits: Any,
    file_paths: dict[int, str],
) -> tuple[Any, list[dict[str, Any]] | None, ToolResult | None]:
    query = str(value)
    if len(query) > MAX_QUERY_CHARS:
        return None, None, err(
            f"scope.value too long (max {MAX_QUERY_CHARS} chars).",
            error_type=CLIENT_ERROR,
            hint="Use a shorter query value.",
            details={"code": "INVALID_SCOPE"},
        )
    agent_table = _safe_table(reader, "agent_views")
    if agent_table.num_rows == 0:
        return None, None, err(
            "No entities found in artifact.",
            error_type=EXTERNAL_ERROR,
            hint="Run 'batho build' to populate the artifact with entities.",
        )
    if "name" not in agent_table.schema.names:
        return None, None, err(
            "No entity names found in artifact.",
            error_type=EXTERNAL_ERROR,
            hint="Rebuild the artifact with 'batho build'.",
        )
    table = agent_table
    try:
        table = table.filter(
            pc.match_substring_regex(table.column("name"), query)
        )
    except Exception:
        table = table.filter(pc.match_substring(table.column("name"), query))
    if "entity_id" in table.schema.names:
        try:
            stub_mask = pc.starts_with(
                table.column("entity_id"), "unresolved:"
            )
            table = table.filter(pc.invert(stub_mask))
        except Exception:
            pass
    quarantined_ids = _quarantined_entity_ids(table)
    if quarantined_ids and "entity_id" in table.schema.names:
        try:
            table = table.filter(
                pc.invert(
                    pc.is_in(
                        table.column("entity_id"),
                        pa.array(
                            sorted(quarantined_ids), type=pa.large_utf8()
                        ),
                    )
                )
            )
        except Exception:
            pass
    rows = table.to_pylist()
    if quarantined_ids:
        rows = [
            row
            for row in rows
            if str(row.get("entity_id") or "") not in quarantined_ids
        ]
    ranked = rank_hits(rows, query, file_paths)
    selected = [row for row, _score in ranked[:MAX_QUERY_RESULTS]]
    rows_by_id = {
        str(row.get("entity_id") or ""): row
        for row in selected
        if row.get("entity_id")
    }

    evidence: list[dict[str, Any]] = []
    for row in selected:
        entity_id = str(row.get("entity_id") or "")
        file_path = file_paths.get(row.get("file_id", -1), "")
        node = _node_for_row(
            row,
            file_paths,
            include_metadata=include_metadata,
            metadata_keys=metadata_keys,
            limits=limits,
        )
        cite = _citation_for_row(row, file_path)
        evidence.append(
            {
                "evidence_id": f"ent:{entity_id}",
                "kind": "entity",
                "ref": entity_id,
                "data": node,
                "citations": [cite],
            }
        )

    if include_relations and len(rows_by_id) > 1:
        rels_table = _safe_table(reader, "rels_views")
        rel_names = set(rels_table.schema.names)
        if rels_table.num_rows > 0 and {
            "source_id",
            "target_id",
            "relation_type",
        } <= rel_names:
            arr = pa.array(sorted(rows_by_id), type=pa.large_utf8())
            try:
                mask = pc.and_(
                    pc.is_in(rels_table.column("source_id"), arr),
                    pc.is_in(rels_table.column("target_id"), arr),
                )
                raw_rows = rels_table.filter(mask).to_pylist()
            except Exception:
                raw_rows = [
                    row
                    for row in rels_table.to_pylist()
                    if str(row.get("source_id") or "") in rows_by_id
                    and str(row.get("target_id") or "") in rows_by_id
                ]
            normalized = normalize_legacy_rel_rows(raw_rows)
            normalized = [
                row
                for row in normalized
                if str(row.get("source_id") or "") in rows_by_id
                and str(row.get("target_id") or "") in rows_by_id
            ]
            normalized.sort(
                key=lambda row: (
                    str(row.get("relation_type") or ""),
                    str(row.get("source_id") or ""),
                    str(row.get("target_id") or ""),
                    str(row.get("metadata_json") or ""),
                )
            )
            seen_edges: set[tuple[str, str, str]] = set()
            kept_edges: list[tuple[tuple[str, str, str], dict[str, Any]]] = []
            for rel_row in normalized:
                key = (
                    str(rel_row.get("relation_type") or ""),
                    str(rel_row.get("source_id") or ""),
                    str(rel_row.get("target_id") or ""),
                )
                if key in seen_edges:
                    continue
                seen_edges.add(key)
                kept_edges.append((key, rel_row))
            kept_edges.sort(key=lambda pair: pair[0])
            kept_edges = kept_edges[:MAX_RELATIONS]
            resolver = _safe_resolver(reader)
            for _key, rel_row in kept_edges:
                evidence.append(
                    _make_relation_evidence(
                        rel_row, rows_by_id, file_paths, resolver
                    )
                )

    return query, evidence, None


def _evidence_sort_key(item: dict[str, Any]) -> tuple[Any, ...]:
    citations = item.get("citations") or []
    first = citations[0] if citations else {}
    file_path = str(first.get("file") or "")
    start_line = first.get("start_line")
    start_value = (
        start_line if isinstance(start_line, int) and not isinstance(start_line, bool) else 0
    )
    return (
        KIND_PRIORITY.get(str(item.get("kind") or ""), 99),
        file_path,
        start_line is None,
        start_value,
        str(item.get("evidence_id") or ""),
    )


def _order_evidence(
    evidence: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    deduped: dict[str, dict[str, Any]] = {}
    for item in evidence:
        evidence_id = str(item.get("evidence_id") or "")
        if evidence_id and evidence_id not in deduped:
            deduped[evidence_id] = item
    return sorted(deduped.values(), key=_evidence_sort_key)


def _dedupe_citations(
    evidence: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    seen: set[tuple[Any, ...]] = set()
    citations: list[dict[str, Any]] = []
    for item in evidence:
        for cite in item.get("citations") or []:
            key = (
                cite.get("entity_id"),
                cite.get("file"),
                cite.get("start_line"),
                cite.get("end_line"),
            )
            if key in seen:
                continue
            seen.add(key)
            citations.append(cite)
    return citations


def _render_markdown(
    structured: dict[str, Any],
    *,
    total_evidence: int,
) -> str:
    scope = structured["scope"]
    meta = structured["meta"]
    evidence = structured["evidence"]
    citations = structured["citations"]
    lines = [
        f"## Batho Context — {scope.get('kind')}: {scope.get('value')}",
        f"- Resolved: {scope.get('resolved')}",
        (
            f"- Artifact generation: {structured['artifact_generation']} "
            f"(repo: {meta.get('repo', '')}, via: {meta.get('resolved_via', '')})"
        ),
        (
            f"- Evidence: {len(evidence)} returned / {total_evidence} total "
            f"(truncated={str(structured['truncated']).lower()})"
        ),
        f"- Ordering digest: {structured['ordering_digest']}",
        (
            f"- Token estimate: {structured['token_estimate']} / "
            f"{meta.get('token_budget', 0)}"
        ),
    ]
    if evidence:
        lines.append("")
        lines.append(f"### Evidence ({len(evidence)})")
        for item in evidence:
            item_citations = item.get("citations") or []
            location = ""
            if item_citations:
                first = item_citations[0]
                location = (
                    f" ({first.get('file', '')}:{first.get('start_line')})"
                )
            lines.append(
                f"- [{item.get('kind', '')}] `{item.get('evidence_id', '')}`{location}"
            )
    if citations:
        lines.append("")
        lines.append(f"### Citations ({len(citations)})")
        for cite in citations:
            lines.append(
                f"- `{cite.get('file', '')}:{cite.get('start_line')}-"
                f"{cite.get('end_line')}` (`{cite.get('entity_id', '')}`)"
            )
    return "\n".join(lines)


def register(app: FastMCP, ctx: Any) -> None:
    if "batho_context" not in ctx.allowed_names:
        return

    @app.tool(
        title="Batho Context",
        output_schema=_tool_output_schema(SCHEMA),
        meta=_tool_meta("retrieval", True),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            openWorldHint=False,
            destructiveHint=False,
            idempotentHint=True,
        ),
    )
    def batho_context(
        scope: dict[str, Any],
        repo: str | None = None,
        artifact_generation: int | None = None,
        depth: int = DEFAULT_DEPTH,
        token_budget: int = DEFAULT_TOKEN_BUDGET,
        include_source: bool = True,
        include_metadata: bool = True,
        metadata_keys: list[str] | None = None,
        include_relations: bool = True,
        include_community: bool = True,
        offset: int = 0,
    ) -> ToolResult:
        """Build a deterministic, token-budgeted evidence bundle for a scope.

        USE for grounded evidence gathering over one entity, file, community,
        or query: returns ordered evidence items (entity/file/community/
        relation/source) with citations, a canonical ordering digest that
        pins repeatable retrieval, greedy token budgeting, and offset
        continuation. DO NOT USE for raw table reads (read_artifact_table) or
        for mutations — this tool is read-only.

        Args:
            scope: Object {kind: "entity"|"file"|"community"|"query", value}.
            repo: Registered repo name. None resolves via the artifact-aware ladder.
            artifact_generation: Optional expected artifact generation; mismatch returns STALE_GENERATION.
            depth: Entity neighbor traversal depth, 0..3. Default 1.
            token_budget: Maximum estimated tokens of evidence, 256..50000. Default 8000.
            include_source: Include source evidence when available. Default True.
            include_metadata: Include persisted entity metadata. Default True.
            metadata_keys: Optional subset of metadata keys to include.
            include_relations: Include relation evidence. Default True.
            include_community: Include community evidence for entity scope. Default True.
            offset: Zero-based evidence offset for continuation. Default 0.
        """
        limits_obj = _coerce_limits(ctx.limits)

        if not isinstance(scope, dict):
            return err(
                "scope must be an object with kind and value.",
                error_type=CLIENT_ERROR,
                hint="Pass scope={'kind': 'entity', 'value': '<entity_id>'}.",
                details={"code": "INVALID_SCOPE"},
            )
        kind = scope.get("kind")
        value = scope.get("value")
        if kind not in VALID_SCOPE_KINDS:
            return err(
                f"INVALID_SCOPE: unknown scope kind '{kind}'. Valid kinds: {sorted(VALID_SCOPE_KINDS)}.",
                error_type=CLIENT_ERROR,
                hint="Use kind 'entity', 'file', 'community', or 'query'.",
                details={"code": "INVALID_SCOPE"},
            )
        if kind in ("entity", "file", "query"):
            if not isinstance(value, str) or not value.strip():
                return err(
                    "INVALID_SCOPE: scope.value must be a non-empty string.",
                    error_type=CLIENT_ERROR,
                    hint="Pass a non-empty scope.value for this scope kind.",
                    details={"code": "INVALID_SCOPE"},
                )
        else:
            if value is None or (isinstance(value, str) and not value.strip()):
                return err(
                    "INVALID_SCOPE: scope.value must be a community id.",
                    error_type=CLIENT_ERROR,
                    hint="Pass a numeric community_id as scope.value.",
                    details={"code": "INVALID_SCOPE"},
                )
        if (
            isinstance(depth, bool)
            or not isinstance(depth, int)
            or not MIN_DEPTH <= depth <= MAX_DEPTH
        ):
            return err(
                f"depth must be an integer between {MIN_DEPTH} and {MAX_DEPTH}.",
                error_type=CLIENT_ERROR,
                hint="Use depth=1 (default) or 0..3.",
            )
        if (
            isinstance(token_budget, bool)
            or not isinstance(token_budget, int)
            or not MIN_TOKEN_BUDGET <= token_budget <= MAX_TOKEN_BUDGET
        ):
            return err(
                f"token_budget must be an integer between {MIN_TOKEN_BUDGET} and {MAX_TOKEN_BUDGET}.",
                error_type=CLIENT_ERROR,
                hint="Use token_budget=8000 (default) or within 256..50000.",
            )
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            return err(
                "offset must be a non-negative integer.",
                error_type=CLIENT_ERROR,
                hint="Use offset=0 for the first page and next_offset for continuation.",
            )
        if artifact_generation is not None and (
            isinstance(artifact_generation, bool)
            or not isinstance(artifact_generation, int)
        ):
            return err(
                "artifact_generation must be an integer or null.",
                error_type=CLIENT_ERROR,
                hint="Pass the artifact_generation from a previous response.",
            )
        try:
            metadata_keys = validate_metadata_keys(metadata_keys)
        except ValueError as exc:
            return err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="metadata_keys must be a list of non-empty strings.",
            )

        try:
            repo_name, reader, resolved_via = _resolve_repo_for_ctx(repo, ctx)
        except ValueError as exc:
            return err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="Call list_repos to see available repos.",
            )

        try:
            generation = int(
                artifact_identity(reader).get("generation", 0)
            )
        except (TypeError, ValueError):
            generation = 0
        if artifact_generation is not None and artifact_generation != generation:
            return err(
                f"STALE_GENERATION: requested artifact_generation {artifact_generation} does not match current generation {generation}.",
                error_type=CLIENT_ERROR,
                hint="Re-fetch the current context without artifact_generation or with the current generation.",
                details={
                    "code": "STALE_GENERATION",
                    "error_code": "STALE_GENERATION",
                    "requested_generation": artifact_generation,
                    "artifact_generation": generation,
                },
            )

        try:
            file_paths = _file_paths_map(reader)
            if kind == "entity":
                resolved, evidence, bundle_err = _collect_entity_scope(
                    reader,
                    value,
                    depth=depth,
                    include_source=include_source,
                    include_metadata=include_metadata,
                    metadata_keys=metadata_keys,
                    include_relations=include_relations,
                    include_community=include_community,
                    limits=limits_obj,
                    file_paths=file_paths,
                )
            elif kind == "file":
                resolved, evidence, bundle_err = _collect_file_scope(
                    reader,
                    value,
                    include_relations=include_relations,
                    include_metadata=include_metadata,
                    metadata_keys=metadata_keys,
                    limits=limits_obj,
                    file_paths=file_paths,
                    generation=generation,
                )
            elif kind == "community":
                resolved, evidence, bundle_err = _collect_community_scope(
                    reader,
                    value,
                    include_source=include_source,
                    include_metadata=include_metadata,
                    metadata_keys=metadata_keys,
                    limits=limits_obj,
                    file_paths=file_paths,
                )
            else:
                resolved, evidence, bundle_err = _collect_query_scope(
                    reader,
                    value,
                    include_metadata=include_metadata,
                    metadata_keys=metadata_keys,
                    include_relations=include_relations,
                    limits=limits_obj,
                    file_paths=file_paths,
                )
            if bundle_err is not None:
                return bundle_err
            assert evidence is not None

            ordered = _order_evidence(evidence)
            ordered_ids = [item["evidence_id"] for item in ordered]
            scope_payload = {
                "kind": kind,
                "value": value,
                "resolved": resolved,
            }
            digest_payload = {
                "artifact_generation": generation,
                "evidence_ids": ordered_ids,
                "scope": scope_payload,
            }
            ordering_digest = hashlib.sha256(
                _canonical_json(digest_payload).encode("utf-8")
            ).hexdigest()

            included: list[dict[str, Any]] = []
            tokens_used = 0
            budget_exceeded = False
            for item in ordered[offset:]:
                cost = estimate_tokens(_canonical_json(item))
                if tokens_used + cost > token_budget:
                    if not included:
                        # Progress guarantee: an oversized first candidate is
                        # still returned (flagged over budget) so pagination
                        # always advances past the current offset.
                        included.append(item)
                        tokens_used += cost
                        budget_exceeded = True
                    break
                included.append(item)
                tokens_used += cost
            next_cursor = offset + len(included)
            next_offset = (
                next_cursor if next_cursor < len(ordered) else None
            )
            truncated = next_offset is not None or budget_exceeded
            citations = _dedupe_citations(included)

            meta: dict[str, Any] = {
                "repo": repo_name,
                "resolved_via": resolved_via,
                "artifact_generation": generation,
                "scope_kind": kind,
                "depth": depth,
                "token_budget": token_budget,
                "offset": offset,
                "total_evidence": len(ordered),
                "returned_evidence": len(included),
                "truncated": truncated,
                "next_offset": next_offset,
            }
            if budget_exceeded:
                meta["content_truncated"] = True
            structured: dict[str, Any] = {
                "artifact_generation": generation,
                "scope": scope_payload,
                "evidence": included,
                "citations": citations,
                "truncated": truncated,
                "next_offset": next_offset,
                "ordering_digest": ordering_digest,
                "token_estimate": tokens_used,
                "meta": meta,
            }
            markdown = _render_markdown(
                structured, total_evidence=len(ordered)
            )
            markdown, content_truncated = truncate_to_budget(
                markdown, token_budget
            )
            if content_truncated:
                markdown += (
                    f"\n\n---\nTruncated to fit {token_budget} token budget."
                )
                meta["content_truncated"] = True
            return ToolResult(
                content=[TextContent(type="text", text=markdown)],
                structured_content=structured,
                meta={
                    "repo": repo_name,
                    "resolved_via": resolved_via,
                    "artifact_generation": generation,
                },
            )
        except Exception as exc:
            LOGGER.warning(
                "context_bundle_failed",
                error_type=type(exc).__name__,
            )
            return err(
                "Context bundle failed due to an internal error.",
                error_type=SERVER_ERROR,
                retryable=True,
                hint="Retry; if the error persists, rebuild the artifact with 'batho build'.",
            )
