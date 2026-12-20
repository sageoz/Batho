"""batho/mcp/merged/entity.py — merged read-only entity dossier tool (MT-3)."""

from __future__ import annotations

import difflib
import json
import re
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations

from batho.core.schemas import INVERSE_TO_FORWARD
from batho.modules.storage.arrow_bundle.paths import resolve_bundle_dir
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from batho.mcp.community_summaries import load_communities
from batho.mcp.delta_reader import find_latest_patch_run
from batho.mcp.errors import CLIENT_ERROR, EXTERNAL_ERROR, err
from batho.mcp.graph_builder import (
    build_edge_dict,
    build_node_dict,
    normalize_legacy_rel_rows,
    select_storage_row,
    truncate_to_budget,
)
from batho.mcp.metadata import validate_metadata_keys
from batho.mcp.search_ranking import score_hit
from batho.mcp.tools import (
    _coerce_limits,
    _file_paths_map,
    _manifest_gen,
    _mark_schema,
    _resolve_repo,
    _resolve_repo_target,
    _tool_meta,
    _tool_output_schema,
    _validate_rel_filters,
)
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.merged.entity")

TOOL_NAMES: tuple[str, ...] = ("batho_entity",)

MAX_EDGES = 200
MAX_CANDIDATES = 10
MAX_NEAREST = 5
MAX_HISTORY = 10
MAX_DELTA = 10
_NEAREST_CUTOFF = 0.45
_TOKEN_SPLIT_RE = re.compile(r"[^A-Za-z0-9_]+")

_SCHEMA_SOURCE: dict[str, Any] = {
    "type": ["object", "null"],
    "properties": {
        "raw_content": {"type": "string"},
        "original_chars": {"type": "integer"},
        "truncated": {"type": "boolean"},
        "raw_bytes": {"type": ["integer", "null"]},
        "leading_ws": {"type": ["string", "null"]},
        "trailing_ws": {"type": ["string", "null"]},
        "ast_node_type": {"type": ["string", "null"]},
        "parent_id": {"type": ["string", "null"]},
        "start_byte": {"type": ["integer", "null"]},
        "end_byte": {"type": ["integer", "null"]},
    },
    "required": ["raw_content", "original_chars", "truncated"],
    "additionalProperties": True,
}

_SCHEMA_NODE: dict[str, Any] = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "type": {"type": "string"},
        "name": {"type": "string"},
        "file": {"type": "string"},
        "start_line": {"type": ["integer", "null"]},
        "end_line": {"type": ["integer", "null"]},
        "signature": {"type": ["string", "null"]},
        "is_exported": {"type": "boolean"},
        "fqn": {"type": ["string", "null"]},
        "parent_id": {"type": ["string", "null"]},
        "start_byte": {"type": ["integer", "null"]},
        "end_byte": {"type": ["integer", "null"]},
        "metadata": {"type": "object"},
        "metadata_truncated": {"type": "array", "items": {"type": "string"}},
        "source": _SCHEMA_SOURCE,
    },
    # fields projection may omit node fields; no node field is required
    "additionalProperties": True,
}

_SCHEMA_EDGE: dict[str, Any] = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "source": {"type": "string"},
        "target": {"type": "string"},
        "relation_type": {"type": "string"},
        "metadata": {"type": "object"},
        "roles": {"type": ["integer", "null"]},
        "confidence": {"type": ["number", "null"]},
        "source_file": {"type": "string"},
        "target_file": {"type": "string"},
        "resolution": {"type": "string"},
    },
    "required": ["source", "target", "relation_type"],
    "additionalProperties": True,
}

_SCHEMA_COMMUNITY: dict[str, Any] = {
    "type": ["object", "null"],
    "properties": {
        "community_id": {"type": "integer"},
        "label": {"type": ["string", "null"]},
        "label_source": {"type": ["string", "null"]},
        "label_model": {"type": ["string", "null"]},
        "level": {"type": ["integer", "null"]},
        "parent_id": {"type": ["integer", "null"]},
        "is_singleton": {"type": "boolean"},
    },
    "required": [
        "community_id",
        "label",
        "label_source",
        "label_model",
        "level",
        "parent_id",
        "is_singleton",
    ],
    "additionalProperties": True,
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

_SCHEMA_META: dict[str, Any] = {
    "type": "object",
    "properties": {
        "repo": {"type": "string"},
        "resolved_via": {"type": "string"},
        "artifact_generation": {"type": "integer"},
        "edges_total": {"type": "integer"},
        "edges_truncated": {"type": "boolean"},
        "truncated": {"type": "boolean"},
        "pagination": {"type": "object"},
    },
    "required": ["repo", "resolved_via", "artifact_generation"],
    "additionalProperties": True,
}

SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "node": _SCHEMA_NODE,
        "edges": {"type": "array", "items": _SCHEMA_EDGE},
        "edges_truncated": {"type": "boolean"},
        "community": _SCHEMA_COMMUNITY,
        "history": {"type": "array", "items": {"type": "object"}},
        "delta": {"type": "array", "items": {"type": "object"}},
        "citations": {"type": "array", "items": _SCHEMA_CITATION},
        "meta": _SCHEMA_META,
    },
    "required": [
        "node",
        "edges",
        "edges_truncated",
        "community",
        "history",
        "delta",
        "citations",
        "meta",
    ],
    "additionalProperties": True,
})

ENTITY_OUTPUT_SCHEMA = SCHEMA


def _safe_table(reader: Any, logical_name: str) -> pa.Table:
    try:
        table = reader.read_table(logical_name)
    except Exception as exc:
        LOGGER.warning(
            "entity_table_read_failed",
            table=logical_name,
            error_type=type(exc).__name__,
        )
        return pa.table({})
    if not isinstance(table, pa.Table):
        return pa.table({})
    return table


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


def _normalize_file_path(path: str | None) -> str | None:
    if path is None:
        return None
    normalized = str(path).replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _candidate_dict(row: dict[str, Any], file_paths: dict[int, str]) -> dict[str, Any]:
    file_id = row.get("file_id", -1)
    return {
        "entity_id": str(row.get("entity_id") or ""),
        "entity_type": str(row.get("entity_type") or ""),
        "file": file_paths.get(file_id, ""),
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
    *,
    is_id: bool = False,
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

    tail = query.rsplit("::", 1)[-1]
    tail = tail.rsplit(".", 1)[-1]
    rank_query = tail if tail and tail != query else query
    terms: list[str] = []
    for term in (query, tail):
        if term and len(term) >= 2 and term not in terms:
            terms.append(term)
    for token in _TOKEN_SPLIT_RE.split(query):
        if len(token) >= 2 and token not in terms:
            terms.append(token)
    terms = terms[:6]

    mask = None
    for term in terms:
        cols = ("name", "entity_id") if is_id else ("name",)
        for col_name in cols:
            if col_name not in names:
                continue
            try:
                part = pc.match_substring(base.column(col_name), term, ignore_case=True)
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
        unique_names = sorted({str(r.get("name") or "") for r in all_rows if r.get("name")})
        close = difflib.get_close_matches(
            rank_query, unique_names, n=20, cutoff=_NEAREST_CUTOFF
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
    *,
    entity_id: str | None,
    name: str | None,
    file_path: str | None,
) -> tuple[dict[str, Any] | None, ToolResult | None]:
    names = set(agent_table.schema.names)
    if "entity_id" not in names or "name" not in names:
        return None, err(
            "No entities found in artifact.",
            error_type=EXTERNAL_ERROR,
            hint="Run 'batho build' to populate the artifact with entities.",
        )

    if entity_id is not None:
        try:
            matched = agent_table.filter(
                pc.equal(agent_table.column("entity_id"), entity_id)
            ).to_pylist()
        except Exception:
            matched = []
        if matched:
            return matched[0], None
        nearest = _rank_nearest(
            agent_table, entity_id, file_paths, is_id=True
        )
        return None, err(
            f"ENTITY_NOT_FOUND: no entity with id '{entity_id}'.",
            error_type=CLIENT_ERROR,
            hint="Use search_entities or graph_query to find a valid entity_id.",
            details={
                "code": "ENTITY_NOT_FOUND",
                "error_code": "ENTITY_NOT_FOUND",
                "nearest_matches": nearest,
                "nearest": nearest,
            },
        )

    assert name is not None
    try:
        exact = agent_table.filter(
            pc.equal(agent_table.column("name"), name)
        ).to_pylist()
    except Exception:
        exact = []

    scope = _normalize_file_path(file_path)
    if scope is not None:
        exact = [
            row
            for row in exact
            if _normalize_file_path(file_paths.get(row.get("file_id", -1), ""))
            == scope
        ]

    real = [
        row
        for row in exact
        if not str(row.get("entity_id") or "").startswith("unresolved:")
    ]
    pool = real if real else exact
    if len(pool) == 1:
        return pool[0], None
    if len(pool) > 1:
        candidates = sorted(
            (_candidate_dict(row, file_paths) for row in pool),
            key=_candidate_sort_key,
        )[:MAX_CANDIDATES]
        return None, err(
            f"AMBIGUOUS_ENTITY: multiple entities named '{name}' found.",
            error_type=CLIENT_ERROR,
            hint="Pass entity_id from candidates, or add file_path to narrow the match.",
            details={
                "code": "AMBIGUOUS_ENTITY",
                "error_code": "AMBIGUOUS_ENTITY",
                "candidates": candidates,
            },
        )
    nearest = _rank_nearest(agent_table, name, file_paths)
    return None, err(
        f"ENTITY_NOT_FOUND: no entity named '{name}' found.",
        error_type=CLIENT_ERROR,
        hint="Use search_entities or graph_query to find the correct entity name or id.",
        details={
            "code": "ENTITY_NOT_FOUND",
            "error_code": "ENTITY_NOT_FOUND",
            "nearest_matches": nearest,
            "nearest": nearest,
        },
    )


def _collect_edges(
    reader: Any,
    entity_id: str,
    file_paths: dict[int, str],
    *,
    relation_direction: str,
    relation_types: list[str] | None,
) -> tuple[list[dict[str, Any]], bool, int]:
    rels_table = _safe_table(reader, "rels_views")
    if rels_table.num_rows == 0:
        return [], False, 0
    names = set(rels_table.schema.names)
    if not {"source_id", "target_id", "relation_type"} <= names:
        return [], False, 0

    src_mask = pc.equal(rels_table.column("source_id"), entity_id)
    tgt_mask = pc.equal(rels_table.column("target_id"), entity_id)
    combined = pc.or_(src_mask, tgt_mask)
    stub_refs: list[str] = []
    try:
        from batho.mcp.entity_resolution import get_resolver

        stub_refs = get_resolver(reader).stub_refs_for(entity_id)
    except Exception as exc:
        LOGGER.debug(
            "entity_stub_refs_unavailable",
            error_type=type(exc).__name__,
        )
        stub_refs = []
    if stub_refs:
        try:
            combined = pc.or_(
                combined,
                pc.is_in(
                    rels_table.column("target_id"),
                    value_set=pa.array(stub_refs, type=pa.large_utf8()),
                ),
            )
        except Exception:
            pass

    rows = rels_table.filter(combined).to_pylist()
    rows = normalize_legacy_rel_rows(rows)
    if stub_refs:
        stub_set = set(stub_refs)
        for row in rows:
            if row.get("target_id") in stub_set:
                row["target_id"] = entity_id
                try:
                    meta = json.loads(row.get("metadata_json") or "{}")
                except (ValueError, TypeError):
                    meta = {}
                if not isinstance(meta, dict):
                    meta = {}
                meta["via_stub"] = True
                row["metadata_json"] = json.dumps(meta)

    if relation_direction == "outgoing":
        rows = [r for r in rows if r.get("source_id") == entity_id]
    elif relation_direction == "incoming":
        rows = [r for r in rows if r.get("target_id") == entity_id]
    else:
        rows = [
            r
            for r in rows
            if r.get("source_id") == entity_id or r.get("target_id") == entity_id
        ]

    if relation_types:
        requested = set(relation_types)
        rows = [r for r in rows if r.get("relation_type") in requested]

    edges = [build_edge_dict(row) for row in rows]
    edges.sort(
        key=lambda edge: (
            str(edge.get("relation_type") or ""),
            str(edge.get("source") or ""),
            str(edge.get("target") or ""),
        )
    )
    total = len(edges)
    truncated = total > MAX_EDGES
    return edges[:MAX_EDGES], truncated, total


def _lookup_community(reader: Any, entity_id: str) -> dict[str, Any] | None:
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
    row = matches[0]
    label = (
        row.get("llm_label")
        or row.get("heuristic_label")
        or row.get("name")
    )
    label_source = row.get("label_source") or None
    label_model = row.get("label_model") or None
    parent_raw = row.get("parent_id")
    return {
        "community_id": int(row.get("community_id")),
        "label": label,
        "label_source": label_source,
        "label_model": label_model,
        "level": int(row.get("level") or 0),
        "parent_id": int(parent_raw) if parent_raw is not None else None,
        "is_singleton": bool(row.get("is_singleton", False)),
    }


def _history_rows(
    reader: Any,
    entity_id: str,
    file_paths: dict[int, str],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        rows = list(reader.get_file_node_history(entity_id))
    except Exception as exc:
        LOGGER.warning(
            "entity_history_read_failed",
            error_type=type(exc).__name__,
        )
        table = _safe_table(reader, "file_changelog")
        if table.num_rows > 0 and "entity_id" in table.schema.names:
            try:
                rows = table.filter(
                    pc.equal(table.column("entity_id"), entity_id)
                ).to_pylist()
            except Exception:
                rows = []
    if not rows:
        return []

    try:
        runs = list(reader.get_all_runs())
    except Exception:
        runs = []
    run_order = {
        str(row.get("run_uuid")): idx
        for idx, row in enumerate(runs)
        if row.get("run_uuid") is not None
    }

    indexed: list[tuple[int, dict[str, Any]]] = []
    for idx, row in enumerate(rows):
        item = dict(row)
        if not item.get("file_path"):
            item["file_path"] = file_paths.get(item.get("file_id", -1), "")
        indexed.append((idx, item))
    indexed.sort(
        key=lambda pair: (
            run_order.get(str(pair[1].get("run_uuid") or ""), -1),
            pair[0],
        ),
        reverse=True,
    )
    return [item for _idx, item in indexed[:MAX_HISTORY]]


def _delta_rows(
    reader: Any,
    entity_id: str,
    file_paths: dict[int, str],
) -> list[dict[str, Any]]:
    try:
        run_id = find_latest_patch_run(reader)
    except Exception as exc:
        LOGGER.warning(
            "entity_delta_run_lookup_failed",
            error_type=type(exc).__name__,
        )
        run_id = None
    if not run_id:
        return []
    try:
        rows = list(reader.get_file_changelog_raw(since_run_uuid=run_id))
    except Exception as exc:
        LOGGER.warning(
            "entity_delta_read_failed",
            error_type=type(exc).__name__,
        )
        return []
    rows = [dict(row) for row in rows if row.get("entity_id") == entity_id]
    if not rows:
        return []
    for item in rows:
        if not item.get("file_path"):
            item["file_path"] = file_paths.get(item.get("file_id", -1), "")
    indexed = list(enumerate(rows))
    indexed.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _idx, item in indexed[:MAX_DELTA]]


def _render_markdown(
    node: dict[str, Any],
    edges: list[dict[str, Any]],
    edges_truncated: bool,
    community: dict[str, Any] | None,
    history: list[dict[str, Any]],
    delta: list[dict[str, Any]],
    citations: list[dict[str, Any]],
    *,
    include_source: bool,
    response_format: str,
) -> str:
    lines: list[str] = [f"## Entity: {node.get('name', '')}", ""]
    lines.append(f"- ID: `{node.get('id', '')}`")
    lines.append(f"- Type: {node.get('type', '')}")
    lines.append(f"- File: `{node.get('file', '')}`")
    if node.get("start_line") is not None:
        end_line = node.get("end_line")
        span = (
            f"{node.get('start_line')}-{end_line}"
            if end_line is not None
            else f"{node.get('start_line')}"
        )
        lines.append(f"- Lines: {span}")
    if node.get("fqn"):
        lines.append(f"- FQN: `{node.get('fqn')}`")
    if node.get("signature"):
        lines.append(f"- Signature: `{node.get('signature')}`")

    metadata = node.get("metadata") or {}
    if metadata:
        rendered = json.dumps(metadata, sort_keys=True, ensure_ascii=False, default=str)
        lines.append(f"- Metadata: {rendered}")

    if include_source:
        lines.append("")
        lines.append("### Source")
        source = node.get("source")
        if source is None:
            lines.append("Source unavailable.")
        else:
            lines.append("```")
            lines.append(str(source.get("raw_content") or ""))
            lines.append("```")
            if source.get("truncated"):
                lines.append(
                    f"Source truncated from {source.get('original_chars', 0)} chars."
                )

    lines.append("")
    lines.append(f"### Relations ({len(edges)}{'+' if edges_truncated else ''})")
    if not edges:
        lines.append("No relations.")
    else:
        limit = len(edges) if response_format == "detailed" else min(len(edges), 10)
        for edge in edges[:limit]:
            lines.append(
                f"- [{edge.get('relation_type', '')}] "
                f"`{edge.get('source', '')}` -> `{edge.get('target', '')}`"
            )
        if limit < len(edges):
            lines.append(f"- ... {len(edges) - limit} more (structured payload carries all)")
    if edges_truncated:
        lines.append(f"- Truncated at {MAX_EDGES} relations.")

    lines.append("")
    lines.append("### Community")
    if community is None:
        lines.append("No community.")
    else:
        lines.append(
            f"- #{community.get('community_id')} {community.get('label') or ''}"
            f" (level {community.get('level')}, singleton={community.get('is_singleton')})"
        )
        if community.get("label_source") or community.get("label_model"):
            lines.append(
                f"- Label source: {community.get('label_source') or '-'} / "
                f"model: {community.get('label_model') or '-'}"
            )

    if history:
        lines.append("")
        lines.append(f"### History ({len(history)})")
        for entry in history:
            lines.append(
                f"- [{entry.get('change_kind', '')}] "
                f"`{entry.get('run_uuid', '')}` {entry.get('entity_name', '')}"
            )
    if delta:
        lines.append("")
        lines.append(f"### Delta ({len(delta)})")
        for entry in delta:
            lines.append(
                f"- [{entry.get('change_kind', '')}] "
                f"`{entry.get('run_uuid', '')}` {entry.get('entity_name', '')}"
            )

    lines.append("")
    lines.append("### Citations")
    for citation in citations:
        lines.append(
            f"- `{citation.get('file', '')}:{citation.get('start_line')}-"
            f"{citation.get('end_line')}` (`{citation.get('entity_id', '')}`)"
        )
    return "\n".join(lines)


def _validate_relation_types(relation_types: Any) -> tuple[list[str] | None, ToolResult | None]:
    if relation_types is None:
        return None, None
    if not isinstance(relation_types, (list, tuple)):
        return None, err(
            "relation_types must be a list of strings.",
            error_type=CLIENT_ERROR,
            hint="Pass relation type names like ['CALLS', 'IMPORTS'].",
        )
    normalized: list[str] = []
    for item in relation_types:
        if not isinstance(item, str) or not item.strip():
            return None, err(
                "relation_types must contain only non-empty strings.",
                error_type=CLIENT_ERROR,
                hint="Pass relation type names like ['CALLS', 'IMPORTS'].",
            )
        upper = item.strip().upper()
        inverse = INVERSE_TO_FORWARD.get(upper)
        normalized.append(inverse.name if inverse is not None else upper)
    return sorted(set(normalized)), None


def register(app: Any, ctx: Any) -> None:
    if "batho_entity" not in ctx.allowed_names:
        return

    @app.tool(
        title="Batho Entity",
        output_schema=_tool_output_schema(SCHEMA),
        meta=_tool_meta("retrieval", True),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            openWorldHint=False,
            destructiveHint=False,
            idempotentHint=True,
        ),
    )
    def batho_entity(
        repo: str | None = None,
        entity_id: str | None = None,
        name: str | None = None,
        file_path: str | None = None,
        include_metadata: bool = True,
        metadata_keys: list[str] | None = None,
        include_source: bool = False,
        max_source_chars: int = 4000,
        include_relations: bool = True,
        relation_direction: str = "both",
        relation_types: list[str] | None = None,
        include_community: bool = True,
        include_history: bool = False,
        include_delta: bool = False,
        response_format: str = "detailed",
        max_tokens: int = 25000,
    ) -> ToolResult:
        """Get a complete read-only dossier for one entity by exact id or unique name.

        USE instead of chaining get_entity + file_connectivity + get_communities +
        batho_history/get_delta for docs, specs, reviews, and QA. Resolves by
        exact entity_id (including unresolved: stubs) or unique exact name with
        optional file_path scope; ambiguous names return AMBIGUOUS_ENTITY with
        ranked candidates and missing entities return ENTITY_NOT_FOUND with
        nearest real matches. Returns metadata (default on), optional source
        with byte/line spans, bounded deterministic relations, leaf community,
        optional capped history/delta, citations, and meta.

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            entity_id: Exact entity id (including unresolved: stubs). Mutually exclusive with name.
            name: Exact entity display name. Mutually exclusive with entity_id.
            file_path: Optional repo-relative file path scope for name resolution.
            include_metadata: Include persisted entity metadata. Default True.
            metadata_keys: Optional subset of metadata keys to include.
            include_source: Include source code from storage_views with spans. Default False.
            max_source_chars: Maximum source characters returned when include_source=True.
            include_relations: Include relations touching the entity. Default True.
            relation_direction: 'both' (default), 'outgoing', or 'incoming'.
            relation_types: Optional list of relation types to include.
            include_community: Include the leaf non-absorbed community. Default True.
            include_history: Include up to 10 newest history rows. Default False.
            include_delta: Include up to 10 newest delta rows. Default False.
            response_format: 'detailed' (default) or 'concise'.
            max_tokens: Maximum tokens for the markdown content. Default 25000.
        """
        limits_obj = _coerce_limits(ctx.limits)

        if (entity_id is None) == (name is None):
            return err(
                "Provide exactly one of entity_id or name.",
                error_type=CLIENT_ERROR,
                hint="Pass entity_id for an exact id, or name for unique exact-name resolution.",
            )
        if entity_id is not None and (not isinstance(entity_id, str) or not entity_id.strip()):
            return err(
                "entity_id must be a non-empty string.",
                error_type=CLIENT_ERROR,
                hint="Pass the exact entity id from search_entities/graph_query.",
            )
        if name is not None and (not isinstance(name, str) or not name.strip()):
            return err(
                "name must be a non-empty string.",
                error_type=CLIENT_ERROR,
                hint="Pass the exact entity display name.",
            )
        if response_format not in ("detailed", "concise"):
            return err(
                f"Invalid response_format: '{response_format}'. Valid values: ['detailed', 'concise'].",
                error_type=CLIENT_ERROR,
                hint="Use 'detailed' (default) or 'concise'.",
            )
        if isinstance(max_source_chars, bool) or not isinstance(max_source_chars, int) or max_source_chars < 0:
            return err(
                "max_source_chars must be a non-negative integer.",
                error_type=CLIENT_ERROR,
                hint=f"Use e.g. max_source_chars=4000 (max {limits_obj.max_source_chars}).",
            )
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1:
            return err(
                "max_tokens must be a positive integer.",
                error_type=CLIENT_ERROR,
                hint="Use e.g. max_tokens=25000.",
            )
        try:
            metadata_keys = validate_metadata_keys(metadata_keys)
        except ValueError as exc:
            return err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="metadata_keys must be a list of non-empty strings.",
            )
        _role_mask, direction_err = _validate_rel_filters(None, None, relation_direction)
        if direction_err is not None:
            return direction_err
        clean_relation_types, rel_err = _validate_relation_types(relation_types)
        if rel_err is not None:
            return rel_err

        max_source_chars = min(max_source_chars, limits_obj.max_source_chars)

        try:
            repo_name, reader, resolved_via = _resolve_repo_for_ctx(repo, ctx)
        except ValueError as exc:
            return err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="Call list_repos to see available repos.",
            )

        agent_table = _safe_table(reader, "agent_views")
        if agent_table.num_rows == 0:
            return err(
                "No entities found.",
                error_type=EXTERNAL_ERROR,
                hint="Run 'batho build' to populate the artifact with entities.",
            )

        file_paths = _file_paths_map(reader)
        entity_row, resolve_err = _resolve_entity_row(
            agent_table,
            file_paths,
            entity_id=entity_id,
            name=name,
            file_path=file_path,
        )
        if resolve_err is not None:
            return resolve_err
        assert entity_row is not None
        resolved_id = str(entity_row.get("entity_id") or "")

        storage_row = None
        if include_source:
            storage_table = _safe_table(reader, "storage_views")
            if storage_table.num_rows > 0 and "entity_id" in storage_table.schema.names:
                try:
                    storage_rows = storage_table.filter(
                        pc.equal(storage_table.column("entity_id"), resolved_id)
                    ).to_pylist()
                except Exception:
                    storage_rows = []
                storage_row = select_storage_row(storage_rows)

        node = build_node_dict(
            entity_row,
            storage_row=storage_row,
            include_metadata=include_metadata,
            metadata_keys=metadata_keys,
            max_metadata_value_chars=limits_obj.max_metadata_value_chars,
            include_source=include_source,
            max_source_chars=max_source_chars,
        )
        node["file"] = file_paths.get(entity_row.get("file_id", -1), "")

        if include_relations:
            edges, edges_truncated, edges_total = _collect_edges(
                reader,
                resolved_id,
                file_paths,
                relation_direction=relation_direction,
                relation_types=clean_relation_types,
            )
        else:
            edges, edges_truncated, edges_total = [], False, 0

        community = _lookup_community(reader, resolved_id) if include_community else None
        history = _history_rows(reader, resolved_id, file_paths) if include_history else []
        delta = _delta_rows(reader, resolved_id, file_paths) if include_delta else []

        citations = [
            {
                "entity_id": resolved_id,
                "file": node.get("file", ""),
                "start_line": node.get("start_line"),
                "end_line": node.get("end_line"),
            }
        ]

        markdown = _render_markdown(
            node,
            edges,
            edges_truncated,
            community,
            history,
            delta,
            citations,
            include_source=include_source,
            response_format=response_format,
        )
        markdown, content_truncated = truncate_to_budget(markdown, max_tokens)

        meta: dict[str, Any] = {
            "repo": repo_name,
            "resolved_via": resolved_via,
            "artifact_generation": _manifest_gen(reader),
            "edges_total": edges_total,
            "edges_truncated": edges_truncated,
        }
        if content_truncated:
            meta["truncated"] = True

        structured = {
            "node": node,
            "edges": edges,
            "edges_truncated": edges_truncated,
            "community": community,
            "history": history,
            "delta": delta,
            "citations": citations,
            "meta": meta,
        }
        return ToolResult(
            content=[TextContent(type="text", text=markdown)],
            structured_content=structured,
        )
