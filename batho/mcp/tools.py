"""Batho MCP tools — 29 core tools (27 legacy + 2 session) plus 13 merged read-only tools (42 canonical).

25 tools are exposed by default; 4 admin tools are disabled by default. With
``mcp.sessions.enabled=false`` the default surface is the legacy 27 tools (23 exposed
by default). See ``batho://schema`` for the authoritative tool list.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Iterator
import dataclasses
import datetime
import json
import re
import time

from pathlib import Path
from typing import Any, TYPE_CHECKING

import pyarrow as pa
import pyarrow.compute as pc
from fastmcp import FastMCP, Context
from fastmcp.exceptions import NotFoundError, ToolError, ValidationError
from fastmcp.server.middleware import Middleware
from fastmcp.tools import Tool, ToolResult
from mcp.types import TextContent, ToolAnnotations

from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from batho.modules.storage.arrow_bundle.paths import (
    batho_lock_path,
    plugin_files,
    resolve_bundle_dir,
    review_dir,
)
from batho.mcp.entity_resolution import (
    KIND_EXTERNAL_PACKAGE,
    KIND_EXTERNAL_STDLIB,
    KIND_EXTERNAL_UNRESOLVED,
    external_ref_root,
    get_resolver,
    is_unresolved,
    redirect_endpoint,
)
from batho.mcp.graph_builder import (
    build_dual_output, build_meta, format_file_connectivity, format_summary,
    estimate_tokens, truncate_to_budget, normalize_legacy_rel_rows,
    DEFAULT_MAX_SOURCE_CHARS,
)
from batho.core.schemas import metadata_is_quarantined
from batho.mcp.community_summaries import load_communities, format_communities_for_overview
from batho.mcp.delta_reader import read_delta, format_delta_markdown, build_delta_structured
from batho.mcp.search_ranking import rank_hits
from batho.mcp.metadata import (
    DEFAULT_MAX_METADATA_VALUE_CHARS,
    MetadataFilterError,
    NodeProjection,
    effective_metadata_options,
    metadata_matches,
    metadata_line_for_row,
    parse_fields,
    parse_metadata,
    project_metadata,
    project_node,
    validate_metadata_filters,
    validate_metadata_keys,
)
from batho.mcp.profiles import PROFILE_TOOLS, resolve_profile
from batho.mcp.registry import RepoRegistry, RepoEntry
from batho.mcp.status import (
    active_tables as status_active_tables,
    artifact_identity as status_artifact_identity,
    metadata_coverage as status_metadata_coverage,
    reconcile_counts as status_reconcile_counts,
    refinement_status as status_refinement_status,
    server_status as status_server_status,
)
from batho.mcp.errors import err, CLIENT_ERROR, EXTERNAL_ERROR, SERVER_ERROR, sanitize_error_text
from batho.mcp.sessions import (
    SessionBindingStore,
    SessionError,
    SessionStoreError,
    compute_args_hash,
    get_active_session_repo,
    get_session_context,
    normalize_connection_context,
    reset_session_context,
    set_session_context,
)
from batho.core.config.models import McpLimitsConfig
from batho.utils.path_sanitizer import sanitize_path, _canonicalize_untrusted_path, PathSecurityError
from batho.core.schemas import (
    DEPRECATED_RELATIONSHIP_TYPES,
    EntityCategory,
    ENTITY_CATEGORIES,
    INVERSE_TO_FORWARD,
    SymbolRole,
)

if TYPE_CHECKING:
    from batho.mcp.watcher import BathoWatcherEngine

import structlog

LOGGER = structlog.get_logger(__name__)


def _filter_table_by_metadata(
    table: "pa.Table",
    metadata_filters: list[dict[str, Any]] | None,
) -> "pa.Table":
    """Filter an Arrow table by metadata_json predicates (PR-3 helper)."""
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


def _project_path_entry(entry: dict[str, Any], projection: NodeProjection | None) -> dict[str, Any]:
    """Project a trace_path entry, retaining structural ids/relations."""
    if projection is None:
        return entry
    out: dict[str, Any] = {
        "entity_id": entry.get("entity_id", ""),
        "relation_type": entry.get("relation_type", ""),
    }
    if "direction" in entry:
        out["direction"] = entry["direction"]
    wanted = set(projection.fields)
    if "name" in wanted and "name" in entry:
        out["name"] = entry["name"]
    if ("metadata" in wanted or projection.metadata_keys) and "metadata" in entry:
        meta = entry.get("metadata") or {}
        if projection.metadata_keys:
            meta = {k: v for k, v in meta.items() if k in set(projection.metadata_keys)}
        out["metadata"] = meta
    if "metadata_truncated" in wanted and "metadata_truncated" in entry:
        out["metadata_truncated"] = entry["metadata_truncated"]
    return out


def _resolve_field_projection(
    fields: list[str] | None,
    include_metadata: bool,
    metadata_keys: list[str] | None,
) -> tuple[NodeProjection | None, bool, list[str] | None]:
    """Validate fields + metadata args and resolve effective metadata options."""
    metadata_keys = validate_metadata_keys(metadata_keys)
    projection = parse_fields(fields)
    eff_include, eff_keys = effective_metadata_options(projection, include_metadata, metadata_keys)
    return projection, eff_include, eff_keys


def _json_default(o: Any) -> Any:
    if isinstance(o, Path):
        return str(o)
    if isinstance(o, Iterator) and not isinstance(o, (str, bytes)):
        return None
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


_VALID_SYMBOL_ROLES = list(SymbolRole.__members__.keys())

_LIST_CAP_PARAMS: tuple[str, ...] = (
    "entity_types",
    "entity_categories",
    "relation_types",
    "symbol_roles",
    "metadata_filters",
    "fields",
    "metadata_keys",
    "community_ids",
    "sample_metadata_keys",
    "columns",
    "file_patterns",
    "name_globs",
)

_RESPONSE_ARRAY_PRIORITY: tuple[str, ...] = (
    "nodes",
    "edges",
    "changes",
    "rows",
    "results",
    "groups",
    "samples",
    "cards",
    "candidates",
    "members",
    "runs",
    "repos",
    "communities",
    "history",
    "path",
    "depends_on",
    "depended_on_by",
    "sections",
    "tables",
    "entries",
)

_TRUNCATION_MARKER = "response_truncated=true"
_FRAC_SCALE = 1_000_000
SCHEMA_MARKER_KEY = "x-batho-schema-version"
SCHEMA_MARKER_VERSION = 1


def _mark_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Stamp the Batho schema marker recursively on a JSON Schema object."""
    schema[SCHEMA_MARKER_KEY] = SCHEMA_MARKER_VERSION
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for sub in properties.values():
            if isinstance(sub, dict):
                _mark_schema(sub)
    items = schema.get("items")
    if isinstance(items, dict):
        _mark_schema(items)
    additional = schema.get("additionalProperties")
    if isinstance(additional, dict):
        _mark_schema(additional)
    for keyword in ("anyOf", "oneOf", "allOf"):
        branches = schema.get(keyword)
        if isinstance(branches, list):
            for sub in branches:
                if isinstance(sub, dict):
                    _mark_schema(sub)
    defs = schema.get("$defs")
    if isinstance(defs, dict):
        for sub in defs.values():
            if isinstance(sub, dict):
                _mark_schema(sub)
    return schema


_ERROR_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "error": {"const": True},
        "error_type": {"type": "string"},
        "message": {"type": "string"},
        "retryable": {"type": "boolean"},
        "hint": {"type": "string"},
        "details": {"type": "object"},
    },
    "required": ["error", "error_type", "message", "retryable"],
    "additionalProperties": True,
}


def _tool_output_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Mark a success output schema and allow the standard error envelope.

    MCP hosts validate structuredContent against outputSchema even for
    isError results. Error ToolResults carry ``{error, error_type, message,
    retryable, hint?, details?}``, so every tool output schema must accept
    either the success shape or the shared error envelope (anyOf).
    """
    success = _mark_schema(schema)
    error = _mark_schema({
        "type": "object",
        "properties": dict(_ERROR_OUTPUT_SCHEMA["properties"]),
        "required": list(_ERROR_OUTPUT_SCHEMA["required"]),
        "additionalProperties": True,
    })
    return {
        "type": "object",
        SCHEMA_MARKER_KEY: SCHEMA_MARKER_VERSION,
        "anyOf": [success, error],
    }


_PAGINATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "limit": {"type": "integer", "description": "Maximum items requested for this page."},
        "offset": {"type": "integer", "description": "Zero-based index of the first returned item."},
        "total": {"type": "integer", "description": "Total matching items before pagination (read_artifact_table: filtered row count, equal to total_unfiltered)."},
        "next_offset": {
            "type": ["integer", "null"],
            "description": "offset + returned_count when more items exist, else null.",
        },
        "truncated": {"type": "boolean", "description": "True iff next_offset is not null."},
    },
    "required": ["limit", "offset", "total", "next_offset", "truncated"],
    "additionalProperties": True,
}


def _pagination_block(*, limit: int, offset: int, total: int, returned: int) -> dict[str, Any]:
    """Build the standard meta.pagination block (PR-9)."""
    next_offset = offset + returned if (offset + returned) < total else None
    return {
        "limit": int(limit),
        "offset": int(offset),
        "total": int(total),
        "next_offset": next_offset,
        "truncated": next_offset is not None,
    }


def _tool_meta(toolset: str, read_only: bool) -> dict[str, Any]:
    """Tool `_meta` payload advertised in the descriptor (PR-9)."""
    return {
        "batho.toolset": toolset,
        "batho.read_only": bool(read_only),
        "batho.output_schema": True,
    }


def _coerce_limits(limits: McpLimitsConfig | dict[str, Any] | None) -> McpLimitsConfig:
    if isinstance(limits, McpLimitsConfig):
        return limits
    if isinstance(limits, dict):
        return McpLimitsConfig(**limits)
    return McpLimitsConfig()


def _json_bytes(value: Any) -> int:
    return len(json.dumps(value, default=_json_default, ensure_ascii=False).encode("utf-8"))


def _content_bytes(blocks: list[Any] | None) -> int:
    total = 0
    for block in blocks or []:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            total += len(text.encode("utf-8"))
    return total


def _validate_list_arg_caps(arguments: Any, max_filter_list: int) -> ToolResult | None:
    if not isinstance(arguments, dict):
        return None
    for param in _LIST_CAP_PARAMS:
        value = arguments.get(param)
        if isinstance(value, (list, tuple)) and len(value) > max_filter_list:
            return err(
                f"Parameter '{param}' exceeds max_filter_list cap of {max_filter_list} ({len(value)} supplied).",
                error_type=CLIENT_ERROR,
                retryable=False,
                hint=f"Reduce '{param}' to at most {max_filter_list} entries (config: mcp.limits.max_filter_list).",
            )
    return None


def _sanitize_error_value(value: Any) -> Any:
    if isinstance(value, str):
        return sanitize_error_text(value)
    if isinstance(value, dict):
        return {k: _sanitize_error_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_error_value(v) for v in value]
    return value


def _normalize_tool_error(result: ToolResult, tool_name: str) -> ToolResult:
    structured = result.structured_content
    is_error = bool(result.is_error) or (
        isinstance(structured, dict) and structured.get("error") is True
    )
    if not is_error:
        return result
    new_content: list[Any] = []
    content_texts: list[str] = []
    for block in result.content or []:
        if isinstance(block, TextContent):
            sanitized = sanitize_error_text(block.text)
            new_content.append(TextContent(type="text", text=sanitized))
            content_texts.append(sanitized)
        else:
            new_content.append(block)
    structured_out: dict[str, Any] = dict(structured) if isinstance(structured, dict) else {}
    combined = "\n".join(content_texts)
    if structured_out.get("message") is None:
        derived = combined.strip()
        if derived.startswith("Error:"):
            derived = derived[len("Error:"):].strip()
        structured_out["message"] = sanitize_error_text(
            derived or f"Tool '{tool_name}' returned an error."
        )
    else:
        structured_out["message"] = sanitize_error_text(str(structured_out["message"]))
    if structured_out.get("hint") is not None:
        structured_out["hint"] = sanitize_error_text(str(structured_out["hint"]))
    if structured_out.get("details") is not None:
        structured_out["details"] = _sanitize_error_value(structured_out["details"])
    structured_out["error"] = True
    if structured_out.get("error_type") not in (CLIENT_ERROR, SERVER_ERROR, EXTERNAL_ERROR):
        lower = structured_out["message"].lower()
        if (
            "no batho artifact" in lower
            or "artifact not found" in lower
            or "artifact is missing" in lower
            or "run 'batho build'" in lower
            or ("artifact" in lower and ("missing" in lower or "not found" in lower))
        ):
            structured_out["error_type"] = EXTERNAL_ERROR
        else:
            structured_out["error_type"] = CLIENT_ERROR
    if not isinstance(structured_out.get("retryable"), bool):
        structured_out["retryable"] = False
    if not new_content:
        text = f"Error: {structured_out['message']}"
        if structured_out.get("hint"):
            text += f"\nHint: {structured_out['hint']}"
        new_content = [TextContent(type="text", text=text)]
    return ToolResult(
        content=new_content,
        structured_content=structured_out,
        meta=result.meta,
        is_error=True,
    )


def _collect_response_arrays(
    structured: dict[str, Any],
) -> list[tuple[dict[str, Any], str, list[Any]]]:
    priority = {key: idx for idx, key in enumerate(_RESPONSE_ARRAY_PRIORITY)}
    found: list[tuple[int, str, dict[str, Any], str, list[Any]]] = []
    seen: set[int] = set()

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for key in sorted(node):
                if key == "meta":
                    continue
                val = node[key]
                child_path = f"{path}.{key}" if path else key
                if isinstance(val, list) and key in priority and id(val) not in seen:
                    seen.add(id(val))
                    found.append((priority[key], child_path, node, key, val))
                _walk(val, child_path)
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")

    _walk(structured, "")
    found.sort(key=lambda item: (item[0], item[1]))
    return [(node, key, arr) for _, _, node, key, arr in found]


def _response_too_large_error(tool_name: str, size: int, max_bytes: int) -> ToolResult:
    return err(
        f"response_too_large: tool '{tool_name}' response is {size} bytes, exceeding max_response_bytes ({max_bytes}) after truncation.",
        error_type=CLIENT_ERROR,
        retryable=False,
        hint="Narrow the query scope, lower limit, or use fields/metadata_keys to reduce the response size (config: mcp.limits.max_response_bytes).",
        details={
            "error_code": "response_too_large",
            "tool": tool_name,
            "response_bytes": size,
            "max_response_bytes": max_bytes,
        },
    )


def _truncate_markdown_to_cap(text: str, max_bytes: int, note: str) -> str:
    note_bytes = len(note.encode("utf-8"))
    budget = max(0, max_bytes - note_bytes)
    encoded = text.encode("utf-8")
    if len(encoded) <= budget:
        cut = text
    else:
        cut = encoded[:budget].decode("utf-8", errors="ignore")
        last_nl = cut.rfind("\n")
        if last_nl > 0:
            cut = cut[:last_nl]
    if cut.count("```") % 2 == 1:
        cut += "\n```"
    return cut + note


def _enforce_response_cap(
    result: ToolResult,
    max_bytes: int,
    tool_name: str,
    arguments: Any,
) -> ToolResult:
    if not isinstance(result, ToolResult):
        return result
    structured = result.structured_content
    structured_size = _json_bytes(structured) if structured is not None else 0
    content_size = _content_bytes(result.content)
    structured_truncated = False
    cut_records: list[tuple[str, int, int]] = []
    meta: dict[str, Any] | None = None

    if structured_size > max_bytes:
        if not isinstance(structured, dict):
            return _response_too_large_error(tool_name, structured_size, max_bytes)
        arrays = _collect_response_arrays(structured)
        records: list[tuple[dict[str, Any], str, list[Any]]] = [
            (parent, key, list(arr)) for parent, key, arr in arrays if arr
        ]
        if not records:
            return _response_too_large_error(tool_name, structured_size, max_bytes)

        def _apply_frac(frac: int) -> int:
            for parent, key, original in records:
                kept = (len(original) * frac) // _FRAC_SCALE
                parent[key] = original[:kept]
            return _json_bytes(structured)

        def _find_frac(budget: int) -> int | None:
            if _apply_frac(0) > budget:
                return None
            if _apply_frac(_FRAC_SCALE) <= budget:
                return _FRAC_SCALE
            low, high = 0, _FRAC_SCALE
            while low + 1 < high:
                mid = (low + high) // 2
                if _apply_frac(mid) <= budget:
                    low = mid
                else:
                    high = mid
            _apply_frac(low)
            return low

        def _stamp_truncation_meta() -> None:
            nonlocal meta, structured_truncated, cut_records
            cut_records = []
            structured_truncated = False
            for parent, key, original in records:
                kept = len(parent.get(key, []))
                if kept < len(original):
                    cut_records.append((key, kept, len(original)))
                    structured_truncated = True
            meta_val = structured.get("meta")
            if not isinstance(meta_val, dict):
                meta_val = {}
                structured["meta"] = meta_val
            meta = meta_val
            meta["response_truncated"] = True
            graph = structured.get("graph")
            if isinstance(graph, dict):
                if isinstance(graph.get("nodes"), list) and "returned_nodes" in meta:
                    meta["returned_nodes"] = len(graph["nodes"])
                if isinstance(graph.get("edges"), list) and "returned_edges" in meta:
                    meta["returned_edges"] = len(graph["edges"])
            if isinstance(structured.get("truncated"), bool):
                structured["truncated"] = True
            if isinstance(meta.get("truncated"), bool):
                meta["truncated"] = True
            if not cut_records:
                return
            first_key, kept, original_len = cut_records[0]
            offsets = arguments if isinstance(arguments, dict) else {}
            existing_pg = meta.get("pagination") if isinstance(meta.get("pagination"), dict) else {}
            offset_raw = meta.get("offset")
            if not isinstance(offset_raw, int):
                pg_offset = existing_pg.get("offset")
                if isinstance(pg_offset, int):
                    offset_raw = pg_offset
                else:
                    arg_offset = offsets.get("offset")
                    offset_raw = arg_offset if isinstance(arg_offset, int) else 0
            total_raw = meta.get("total")
            if not isinstance(total_raw, int):
                pg_total = existing_pg.get("total")
                if isinstance(pg_total, int):
                    total_raw = pg_total
                elif first_key == "nodes" and isinstance(meta.get("total_nodes"), int):
                    total_raw = meta["total_nodes"]
                elif first_key == "edges" and isinstance(meta.get("total_edges"), int):
                    total_raw = meta["total_edges"]
                elif first_key == "rows" and isinstance(structured.get("total_unfiltered"), int):
                    total_raw = structured["total_unfiltered"]
                elif first_key == "results" and isinstance(meta.get("total_matches"), int):
                    total_raw = meta["total_matches"]
                elif first_key == "changes" and isinstance(meta.get("total"), int):
                    total_raw = meta["total"]
                elif first_key == "runs" and isinstance(structured.get("total_runs"), int):
                    total_raw = structured["total_runs"]
                else:
                    total_raw = original_len
            limit_raw = meta.get("limit")
            if not isinstance(limit_raw, int):
                pg_limit = existing_pg.get("limit")
                if isinstance(pg_limit, int):
                    limit_raw = pg_limit
                else:
                    arg_limit = offsets.get("limit")
                    limit_raw = arg_limit if isinstance(arg_limit, int) else original_len
            pagination = dict(existing_pg)
            pagination.update({
                "offset": offset_raw,
                "limit": limit_raw,
                "total": total_raw,
                "next_offset": offset_raw + kept,
                "truncated": True,
            })
            meta["pagination"] = pagination

        # Meta fields (response_truncated + pagination) add bytes after array
        # trimming; iterate so the final serialized payload respects the cap.
        for _attempt in range(3):
            frac = _find_frac(max_bytes)
            if frac is None:
                return _response_too_large_error(tool_name, _json_bytes(structured), max_bytes)
            _stamp_truncation_meta()
            structured_size = _json_bytes(structured)
            if structured_size <= max_bytes:
                break
        else:
            return _response_too_large_error(tool_name, structured_size, max_bytes)
        if not structured_truncated:
            return _response_too_large_error(tool_name, structured_size, max_bytes)

    content_too_big = content_size > max_bytes
    if not structured_truncated and not content_too_big:
        return result

    if meta is None and isinstance(structured, dict):
        meta_val = structured.get("meta")
        if not isinstance(meta_val, dict):
            meta_val = {}
            structured["meta"] = meta_val
        meta = meta_val
        meta["response_truncated"] = True

    next_note = ""
    if isinstance(meta, dict) and isinstance(meta.get("pagination"), dict):
        nxt = meta["pagination"].get("next_offset")
        if isinstance(nxt, int):
            next_note = f" Continue with offset={nxt}."
    note = (
        f"\n\n---\n[{_TRUNCATION_MARKER}: response truncated to fit "
        f"mcp.limits.max_response_bytes={max_bytes}.{next_note} "
        f"Narrow the query, lower limit, or use fields/metadata_keys.]"
    )
    blocks = list(result.content or [])
    text_blocks = [block for block in blocks if isinstance(block, TextContent)]
    new_blocks: list[Any] = []
    if text_blocks:
        combined_text = "\n".join(block.text for block in text_blocks)
        truncated_text = _truncate_markdown_to_cap(combined_text, max_bytes, note)
        placed = False
        for block in blocks:
            if isinstance(block, TextContent):
                if not placed:
                    new_blocks.append(TextContent(type="text", text=truncated_text))
                    placed = True
            else:
                new_blocks.append(block)
    else:
        new_blocks.append(TextContent(type="text", text=note.strip()))
    return ToolResult(
        content=new_blocks,
        structured_content=structured,
        meta=result.meta,
        is_error=result.is_error,
    )


_SESSION_TOOL_NAMES: frozenset[str] = frozenset(
    {"batho_session", "batho_session_status"}
)
_STDIO_TRANSPORTS: frozenset[str] = frozenset({"stdio", "local"})


@dataclasses.dataclass(frozen=True)
class SessionSurface:
    """Session wiring returned by ``register_tools`` for resource registration."""

    service: Any = None
    config: Any = None
    bindings: SessionBindingStore | None = None
    registry: RepoRegistry | None = None
    default_root: str | None = None


def _tool_result_is_error(result: Any) -> bool:
    if result is None:
        return False
    if bool(getattr(result, "is_error", False)):
        return True
    structured = getattr(result, "structured_content", None)
    return isinstance(structured, dict) and structured.get("error") is True


def _tool_result_meta(result: Any) -> dict[str, Any] | None:
    structured = getattr(result, "structured_content", None)
    if not isinstance(structured, dict):
        return None
    meta = structured.get("meta")
    return meta if isinstance(meta, dict) else None


class _SessionMiddleware(Middleware):
    """Per-call session boundary: request context, binding, stats, events (SR-2)."""
    def __init__(
        self,
        service: Any,
        *,
        registry: RepoRegistry | None = None,
        default_root: str | None = None,
        bindings: SessionBindingStore | None = None,
    ) -> None:
        self._service = service
        self._registry = registry
        self._default_root = default_root
        self._store = bindings if bindings is not None else SessionBindingStore()
        self._warned_failure = False
        self._record_failure_logged = False

    def _workspace_root(self) -> str | None:
        root = getattr(self._service, "root", None)
        if root is not None:
            return str(root)
        if self._default_root:
            return str(Path(self._default_root).expanduser().resolve())
        return None

    def _warn_once(self, event: str, **fields: Any) -> None:
        if self._warned_failure:
            return
        self._warned_failure = True
        LOGGER.warning(event, **fields)

    def _binding_get(self, key: tuple[str, str]) -> str | None:
        return self._store.get(key)

    def _binding_set(self, key: tuple[str, str], session_id: str) -> None:
        self._store.set(key, session_id)

    def _binding_remove(self, key: tuple[str, str]) -> None:
        self._store.remove(key)

    def _mark_initialized(self, key: tuple[str, str]) -> None:
        self._store.mark_initialized(key)

    def _is_initialized(self, key: tuple[str, str]) -> bool:
        return self._store.is_initialized(key)

    def _normalize_context(self, base: dict[str, Any]) -> dict[str, Any]:
        normalized = normalize_connection_context(base)
        for key in (
            "_batho_session_tool_runtime",
            "bound_session_id",
            "active_repo",
            "active_repo_has_artifact",
        ):
            normalized.pop(key, None)
        return normalized

    def _auto_resume_allowed(self, ctx: dict[str, Any]) -> bool:
        try:
            if not bool(self._service.config.auto_resume):
                return False
        except Exception:
            return False
        transport = str(ctx.get("transport") or "stdio").lower()
        if transport not in _STDIO_TRANSPORTS:
            return False
        principal = str(ctx.get("principal_id") or "")
        return principal.startswith("local:")

    def _populate_context(self, ctx: dict[str, Any], snapshot: Any) -> None:
        ctx["bound_session_id"] = snapshot.session_id
        repo = snapshot.active_repo if snapshot.state == "active" else None
        if isinstance(repo, str) and repo.strip():
            has_artifact = False
            if self._registry is not None:
                try:
                    entry = self._registry.get(repo)
                    has_artifact = bool(
                        entry is not None and RepoRegistry.has_artifact(entry)
                    )
                except Exception:
                    has_artifact = False
            ctx["active_repo"] = repo
            ctx["active_repo_has_artifact"] = has_artifact
        else:
            ctx.pop("active_repo", None)
            ctx.pop("active_repo_has_artifact", None)

    def _ensure_binding(
        self, ctx: dict[str, Any], raw_bound: Any
    ) -> tuple[Any, str]:
        service = self._service
        principal = ctx["principal_id"]
        key = (principal, ctx["connection_id"])
        existing = self._binding_get(key)
        if not existing and isinstance(raw_bound, str) and raw_bound:
            existing = raw_bound
        if existing:
            try:
                snapshot = service.snapshot(principal, existing)
            except SessionStoreError:
                raise
            except SessionError:
                snapshot = None
            if snapshot is not None and snapshot.state == "active":
                self._binding_set(key, snapshot.session_id)
                self._mark_initialized(key)
                return snapshot, snapshot.session_id
            self._binding_remove(key)
        if not self._is_initialized(key):
            self._mark_initialized(key)
            if self._auto_resume_allowed(ctx):
                candidate = service.candidate_resume_session(
                    principal, self._workspace_root()
                )
                if candidate is not None:
                    resumed = service.record_auto_resumed(
                        principal, candidate.session_id
                    )
                    self._binding_set(key, resumed.snapshot.session_id)
                    return resumed.snapshot, resumed.snapshot.session_id
        created = service.start(
            principal,
            workspace_root=self._workspace_root(),
            explicit=False,
            label=None,
            active_repo=None,
        )
        self._binding_set(key, created.snapshot.session_id)
        return created.snapshot, created.snapshot.session_id

    def _record_call(
        self,
        tool_name: str,
        arguments: Any,
        ctx: dict[str, Any],
        bound_id: str | None,
        duration_ms: int,
        is_error: bool,
        result_meta: dict[str, Any] | None,
    ) -> None:
        try:
            if not bool(self._service.config.track_stats):
                return
            if not bound_id or not bool(getattr(self._service, "available", False)):
                return
            self._service.record_tool_call(
                ctx["principal_id"],
                bound_id,
                tool_name,
                duration_ms=duration_ms,
                is_error=is_error,
                args_hash=compute_args_hash(arguments),
                result_meta=result_meta,
            )
        except Exception as exc:
            if not self._record_failure_logged:
                self._record_failure_logged = True
                LOGGER.warning(
                    "session_record_failed",
                    tool=tool_name,
                    error_type=getattr(exc, "error_type", type(exc).__name__),
                )

    def _sync_session_tool_binding(
        self, ctx: dict[str, Any], result: Any
    ) -> None:
        key = (ctx["principal_id"], ctx["connection_id"])
        structured = getattr(result, "structured_content", None)
        if not isinstance(structured, dict) or structured.get("ok") is not True:
            return
        action = structured.get("action")
        session = structured.get("session")
        if not isinstance(session, dict):
            return
        session_id = session.get("session_id")
        state = session.get("state")
        if not isinstance(session_id, str) or not session_id:
            return
        if action in ("start", "resume"):
            if action == "resume" or state == "active":
                self._binding_set(key, session_id)
                self._mark_initialized(key)
        elif action == "end":
            if self._binding_get(key) == session_id:
                self._binding_remove(key)

    @staticmethod
    def _elapsed_ms(started: float) -> int:
        return max(0, int(round((time.perf_counter() - started) * 1000)))

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        message = getattr(context, "message", None)
        tool_name = getattr(message, "name", None) or "<unknown>"
        arguments = getattr(message, "arguments", None) or {}
        is_session_tool = tool_name in _SESSION_TOOL_NAMES
        raw = get_session_context()
        base = dict(raw) if isinstance(raw, dict) else {}
        raw_bound = base.get("bound_session_id")
        ctx = self._normalize_context(base)
        token = set_session_context(ctx)
        started = time.perf_counter()
        bound_id: str | None = None
        try:
            healthy = bool(getattr(self._service, "available", False))
            if not healthy:
                if bool(getattr(self._service, "enabled", True)):
                    self._warn_once(
                        "session_store_unavailable",
                        tool=tool_name,
                    )
            elif is_session_tool:
                existing = self._binding_get(
                    (ctx["principal_id"], ctx["connection_id"])
                )
                if not existing and isinstance(raw_bound, str) and raw_bound:
                    existing = raw_bound
                if existing:
                    ctx["bound_session_id"] = existing
                    bound_id = existing
                    set_session_context(ctx)
            else:
                try:
                    snapshot, bound_id = self._ensure_binding(ctx, raw_bound)
                    self._populate_context(ctx, snapshot)
                    set_session_context(ctx)
                except Exception as exc:
                    bound_id = None
                    self._warn_once(
                        "session_binding_failed",
                        tool=tool_name,
                        error_type=getattr(exc, "error_type", type(exc).__name__),
                    )
            try:
                result = await call_next(context)
            except BaseException:
                duration = self._elapsed_ms(started)
                if not is_session_tool:
                    self._record_call(
                        tool_name, arguments, ctx, bound_id, duration, True, None
                    )
                raise
            duration = self._elapsed_ms(started)
            if is_session_tool:
                self._sync_session_tool_binding(ctx, result)
            else:
                self._record_call(
                    tool_name,
                    arguments,
                    ctx,
                    bound_id,
                    duration,
                    _tool_result_is_error(result),
                    _tool_result_meta(result),
                )
            return result
        finally:
            reset_session_context(token)


class _SecurityLimitsMiddleware(Middleware):
    """Central tool-call boundary: arg caps, clean errors, response byte cap."""

    def __init__(self, limits: McpLimitsConfig) -> None:
        self._limits = limits

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        message = getattr(context, "message", None)
        tool_name = getattr(message, "name", None) or "<unknown>"
        arguments = getattr(message, "arguments", None) or {}
        cap_err = _validate_list_arg_caps(arguments, self._limits.max_filter_list)
        if cap_err is not None:
            return cap_err
        try:
            result = await call_next(context)
        except (ValidationError, NotFoundError):
            # Protocol-level validation / unknown-tool errors are owned by
            # FastMCP (existing clients and tests expect them to propagate).
            raise
        except ToolError as exc:
            LOGGER.error("mcp_tool_exception", tool=tool_name, error=str(exc), exc_info=True)
            return err(
                f"Tool '{tool_name}' failed with an internal error.",
                error_type=SERVER_ERROR,
                retryable=False,
                hint="Check the Batho server logs for details; retry only if the failure was transient.",
            )
        except Exception as exc:
            LOGGER.error("mcp_tool_exception", tool=tool_name, error=str(exc), exc_info=True)
            return err(
                f"Tool '{tool_name}' failed with an internal error.",
                error_type=SERVER_ERROR,
                retryable=False,
                hint="Check the Batho server logs for details; retry only if the failure was transient.",
            )
        if not isinstance(result, ToolResult):
            return result
        if result.is_error:
            raw_text = "\n".join(getattr(block, "text", "") for block in (result.content or []))
            normalized = _normalize_tool_error(result, tool_name)
            if "Traceback (most recent call last)" in raw_text or 'File "' in raw_text:
                LOGGER.warning("mcp_error_content_sanitized", tool=tool_name)
            result = normalized
        return _enforce_response_cap(result, self._limits.max_response_bytes, tool_name, arguments)

# ---------------------------------------------------------------------------
# outputSchema declarations (MCP 2025-06-18+) for dual-output tools.
# These mirror the structured_content shapes built by build_dual_output,
# format_file_connectivity, and build_delta_structured; the mirrored
# TextContent is kept per spec. Declared so hosts can validate
# structuredContent and render typed UIs.
# ---------------------------------------------------------------------------

_META_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "total_nodes": {"type": "integer"},
        "total_edges": {"type": "integer"},
        "returned_nodes": {"type": "integer"},
        "returned_edges": {"type": "integer"},
        "offset": {"type": "integer"},
        "limit": {"type": "integer"},
        "truncated": {"type": "boolean"},
        "artifact_generation": {"type": "integer"},
        "tokens_used": {"type": "integer"},
        "token_budget": {"type": "integer"},
        "applied_filters": {"type": "object"},
        "staleness_banner": {"type": "string"},
        "resolved_via": {"type": "string"},
        "unresolved_suppressed": {"type": "integer"},
        "quarantined_suppressed": {"type": "integer"},
        "stub_refs_merged": {"type": "integer"},
        "response_truncated": {"type": "boolean"},
        "edges_truncated": {"type": "boolean"},
        "pagination": _PAGINATION_SCHEMA,
    },
    "additionalProperties": True,
}

_NODE_OUTPUT_SCHEMA: dict[str, Any] = {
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
        "source": {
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
        },
    },
    # `fields` projection may omit any node field (e.g. ["id","name"]), so
    # no node fields are required by the schema.
    "additionalProperties": True,
}

_EDGE_OUTPUT_SCHEMA: dict[str, Any] = {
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

_FILE_DEPENDENCIES_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "outgoing": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "file": {"type": "string"},
                    "relations": {"type": "object"},
                },
                "required": ["file", "relations"],
                "additionalProperties": True,
            },
        },
        "incoming": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "file": {"type": "string"},
                    "relations": {"type": "object"},
                },
                "required": ["file", "relations"],
                "additionalProperties": True,
            },
        },
    },
    "required": ["outgoing", "incoming"],
    "additionalProperties": True,
}

# graph_query / get_entity / get_file_graph (build_dual_output shape)
GRAPH_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "graph": {
            "type": "object",
            "properties": {
                "nodes": {"type": "array", "items": _NODE_OUTPUT_SCHEMA},
                "edges": {"type": "array", "items": _EDGE_OUTPUT_SCHEMA},
            },
            "required": ["nodes", "edges"],
            "additionalProperties": True,
        },
        "meta": _META_OUTPUT_SCHEMA,
    },
    "required": ["graph", "meta"],
    "additionalProperties": True,
})

FILE_GRAPH_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        **GRAPH_OUTPUT_SCHEMA["properties"],
        "file_dependencies": _FILE_DEPENDENCIES_SCHEMA,
    },
    "required": ["graph", "meta"],
    "additionalProperties": True,
})

# graph_overview
OVERVIEW_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "overview": {
            "type": "object",
            "properties": {
                "stats": {"type": "object"},
                "communities": {"type": "array", "items": {"type": "object"}},
            },
            "required": ["stats", "communities"],
            "additionalProperties": True,
        },
        "meta": {
            "type": "object",
            "properties": {
                "artifact_generation": {"type": "integer"},
                "tokens_used": {"type": "integer"},
                "token_budget": {"type": "integer"},
                "truncated": {"type": "boolean"},
                "resolved_via": {"type": "string"},
                "staleness_banner": {"type": "string"},
                "response_truncated": {"type": "boolean"},
                "pagination": _PAGINATION_SCHEMA,
            },
            "additionalProperties": True,
        },
    },
    "required": ["overview", "meta"],
    "additionalProperties": True,
})

# trace_path
# T6 (graph-accuracy-overhaul): structural edge kinds trace_path may traverse,
# in tie-break preference order. Default-deny: relation types absent from this
# map — RATIONALE_FOR or any future annotation/inferred relation —
# are never traversed, even when they would produce a shorter path.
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
    "REFERENCES": 5,  # legacy; normalized to READS/WRITES before traversal
}
TRACE_TRAVERSABLE_RELATIONS: frozenset[str] = frozenset(TRACE_EDGE_PRIORITY)

TRACE_PATH_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "path": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "entity_id": {"type": "string"},
                    "relation_type": {"type": "string"},
                    "name": {"type": "string"},
                    "direction": {"type": "string"},
                    "metadata": {"type": "object"},
                    "metadata_truncated": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["entity_id", "relation_type"],
                "additionalProperties": True,
            },
        },
        "depth": {"type": "integer"},
        "meta": {
            "type": "object",
            "properties": {
                "artifact_generation": {"type": "integer"},
                "edge_priority": {
                    "type": "object",
                    "properties": {
                        "preference": {"type": "array", "items": {"type": "string"}},
                        "path_edge_kinds": {"type": "array", "items": {"type": "string"}},
                        "excluded_edge_kinds": {"type": "object"},
                        "non_traversable_requested": {"type": "array", "items": {"type": "string"}},
                    },
                    "additionalProperties": True,
                },
                "applied_filters": {"type": "object"},
                "resolved_via": {"type": "string"},
                "staleness_banner": {"type": "string"},
                "response_truncated": {"type": "boolean"},
                "pagination": _PAGINATION_SCHEMA,
            },
            "additionalProperties": True,
        },
    },
    "required": ["path", "depth", "meta"],
    "additionalProperties": True,
})

# file_connectivity
_FILE_CONNECTIVITY_CELL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "file": {"type": "string"},
        "relations": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "properties": {
                    "count": {"type": "integer"},
                    "max_confidence": {"type": "number"},
                    "via": {"type": "array", "items": {"type": "string"}},
                },
                "additionalProperties": True,
            },
        },
    },
    "required": ["file", "relations"],
    "additionalProperties": True,
}

FILE_CONNECTIVITY_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "file": {"type": "string"},
        "depends_on": {"type": "array", "items": _FILE_CONNECTIVITY_CELL_SCHEMA},
        "depended_on_by": {"type": "array", "items": _FILE_CONNECTIVITY_CELL_SCHEMA},
        "external": {
            "type": "object",
            "properties": {
                "stdlib": {"type": "array", "items": {"type": "string"}},
                "packages": {"type": "array", "items": {"type": "string"}},
                "unresolved_count": {"type": "integer"},
            },
            "additionalProperties": True,
        },
        "stats": {
            "type": "object",
            "properties": {
                "outgoing_files": {"type": "integer"},
                "incoming_files": {"type": "integer"},
                "unresolved_stubs": {"type": "integer"},
                "artifact_generation": {"type": "integer"},
            },
            "additionalProperties": True,
        },
        "meta": _META_OUTPUT_SCHEMA,
    },
    "required": ["file", "depends_on", "depended_on_by", "external", "stats", "meta"],
    "additionalProperties": True,
})

# search_entities
SEARCH_ENTITIES_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "results": {"type": "array", "items": {"type": "object"}},
        "meta": {
            "type": "object",
            "properties": {
                "total_matches": {"type": "integer"},
                "returned": {"type": "integer"},
                "artifact_generation": {"type": "integer"},
                "unresolved_suppressed": {"type": "integer"},
                "quarantined_suppressed": {"type": "integer"},
                "applied_filters": {"type": "object"},
                "pagination": _PAGINATION_SCHEMA,
                "staleness_banner": {"type": "string"},
                "response_truncated": {"type": "boolean"},
            },
            "required": ["total_matches", "returned"],
            "additionalProperties": True,
        },
    },
    "required": ["results", "meta"],
    "additionalProperties": True,
})

# get_delta
GET_DELTA_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "changes": {"type": "array", "items": {"type": "object"}},
        "delta_stats": {"type": "object"},
        "run_info": {"type": ["object", "null"]},
        "meta": {
            "type": "object",
            "properties": {
                "resolved_via": {"type": "string"},
                "pagination": _PAGINATION_SCHEMA,
                "staleness_banner": {"type": "string"},
                "response_truncated": {"type": "boolean"},
            },
            "additionalProperties": True,
        },
    },
    "required": ["changes", "delta_stats", "run_info"],
    "additionalProperties": True,
})

LIST_REPOS_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "repos": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "path": {"type": "string"},
                    "has_artifact": {"type": "boolean"},
                    "entity_count": {"type": "integer"},
                    "watch": {"type": "boolean"},
                    "sync_state": {"type": "string"},
                    "default": {"type": "boolean"},
                },
                "required": ["name", "path", "has_artifact", "entity_count", "watch", "default"],
                "additionalProperties": True,
            },
        },
        "total": {"type": "integer"},
        "sticky_default": {"type": ["string", "null"]},
        "resolved_via": {"type": "string"},
    },
    "required": ["repos", "total", "sticky_default", "resolved_via"],
    "additionalProperties": True,
})

ADD_REPO_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "path": {"type": "string"},
        "watch": {"type": "boolean"},
        "watch_mode": {"type": "string"},
        "debounce_ms": {"type": "integer"},
        "max_staleness_ms": {"type": ["integer", "null"]},
        "flush_threshold": {"type": ["integer", "null"]},
        "max_file_size_kb": {"type": ["integer", "null"]},
        "entity_count": {"type": "integer"},
        "has_artifact": {"type": "boolean"},
        "sticky_default": {"type": ["string", "null"]},
    },
    "required": ["name", "path", "watch", "has_artifact", "entity_count"],
    "additionalProperties": True,
})

REMOVE_REPO_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "removed": {"type": "boolean"},
        "sticky_default": {"type": ["string", "null"]},
    },
    "required": ["name", "removed", "sticky_default"],
    "additionalProperties": True,
})

SET_DEFAULT_REPO_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "sticky_default": {"type": ["string", "null"]},
        "has_artifact": {"type": "boolean"},
        "resolved_via": {"type": "string"},
        "resolved_repo": {"type": ["string", "null"]},
    },
    "required": ["name", "sticky_default", "has_artifact", "resolved_via", "resolved_repo"],
    "additionalProperties": True,
})

_COMMUNITY_SUMMARY_ROW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "community_id": {"type": "integer"},
        "label": {"type": ["string", "null"]},
        "level": {"type": ["integer", "null"]},
        "parent": {"type": ["string", "null"]},
        "entity_count": {"type": "integer"},
        "file_count": {"type": "integer"},
        "dominant_dirs": {"type": "array", "items": {"type": "string"}},
        "member_digest": {"type": "string"},
    },
    "required": ["community_id", "entity_count", "file_count", "member_digest"],
    "additionalProperties": True,
}

_COMMUNITY_META_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "repo": {"type": "string"},
        "resolved_via": {"type": "string"},
        "total_live": {"type": "integer"},
        "detail": {"type": "string"},
        "section": {"type": "string"},
        "hint": {"type": "string"},
        "staleness_banner": {"type": "string"},
        "response_truncated": {"type": "boolean"},
        "pagination": _PAGINATION_SCHEMA,
    },
    "additionalProperties": True,
}

GET_COMMUNITIES_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "communities": {"type": "array", "items": _COMMUNITY_SUMMARY_ROW_SCHEMA},
        "cards": {"type": "array", "items": {"type": "object"}},
        "candidates": {"type": "array", "items": {"type": "object"}},
        "members": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "community_id": {"type": "integer"},
                    "member_count": {"type": "integer"},
                    "member_ids": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["community_id", "member_count", "member_ids"],
                "additionalProperties": True,
            },
        },
        "total": {"type": "integer"},
        "truncated": {"type": "boolean"},
        "bundle_hash": {"type": ["string", "null"]},
        "config": {"type": "object"},
        "candidate_counts": {"type": "object"},
        "candidates_available": {"type": "boolean"},
        "meta": _COMMUNITY_META_SCHEMA,
    },
    "required": ["meta"],
    "additionalProperties": True,
})

_PROFILE_GROUP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "value": {"type": "string"},
        "count": {"type": "integer"},
        "samples": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "entity_id": {"type": "string"},
                    "name": {"type": "string"},
                    "entity_type": {"type": "string"},
                    "file": {"type": ["string", "null"]},
                    "start_line": {"type": ["integer", "null"]},
                    "end_line": {"type": ["integer", "null"]},
                    "metadata": {"type": "object"},
                    "metadata_truncated": {"type": "array", "items": {"type": "string"}},
                },
                "additionalProperties": True,
            },
        },
    },
    "required": ["value", "count"],
    "additionalProperties": True,
}

_PROFILE_SECTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "group_by": {"type": "string"},
        "label": {"type": "string"},
        "total_matched": {"type": "integer"},
        "groups": {"type": "array", "items": _PROFILE_GROUP_SCHEMA},
        "distinct_groups": {"type": "integer"},
        "truncated": {"type": "boolean"},
        "filters_applied": {"type": "object"},
    },
    "required": ["group_by", "total_matched", "groups", "distinct_groups", "truncated"],
    "additionalProperties": True,
}

PROFILE_ENTITIES_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "total_matched": {"type": "integer"},
        "total_rows": {"type": "integer"},
        "groups": {"type": "array", "items": _PROFILE_GROUP_SCHEMA},
        "distinct_groups": {"type": "integer"},
        "truncated": {"type": "boolean"},
        "sections": {"type": "array", "items": _PROFILE_SECTION_SCHEMA},
        "meta": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "resolved_via": {"type": "string"},
                "group_by": {"type": ["string", "array"]},
                "preset": {"type": ["string", "null"]},
                "filters_applied": {"type": "object"},
                "samples_requested": {"type": "integer"},
                "staleness_banner": {"type": "string"},
                "response_truncated": {"type": "boolean"},
                "pagination": _PAGINATION_SCHEMA,
            },
            "additionalProperties": True,
        },
    },
    "required": ["total_rows", "meta"],
    "additionalProperties": True,
})

_REFINE_META_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "repo": {"type": "string"},
        "resolved_via": {"type": "string"},
        "artifact_generation": {"type": ["integer", "null"]},
        "latest_run_uuid": {"type": ["string", "null"]},
        "reported_run_uuid": {"type": ["string", "null"]},
        "enrich_artifacts_available": {"type": "boolean"},
        "bundle_hash": {"type": ["string", "null"]},
        "section": {"type": "string"},
        "aborted": {"type": "string"},
        "staleness_banner": {"type": "string"},
        "response_truncated": {"type": "boolean"},
        "pagination": _PAGINATION_SCHEMA,
    },
    "additionalProperties": True,
}

REFINE_REPORT_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "sections": {
            "type": "object",
            "properties": {
                "summary": {"type": "object"},
                "gaps": {"type": "object"},
                "fitness": {"type": "object"},
                "journal": {"type": "object"},
            },
            "additionalProperties": True,
        },
        "meta": _REFINE_META_SCHEMA,
    },
    "required": ["sections", "meta"],
    "additionalProperties": True,
})

REFINE_TRIAL_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "outcome": {"type": ["string", "null"]},
        "attempt_id": {"type": ["string", "null"]},
        "val_bpb_before": {"type": ["number", "null"]},
        "val_bpb_after": {"type": ["number", "null"]},
        "reason": {"type": ["string", "null"]},
        "declared_target": {"type": "string"},
        "deltas": {"type": "object"},
        "gaps_firing": {"type": "array"},
        "mode": {"type": "string"},
        "flipped_files": {"type": "array", "items": {"type": "string"}},
        "meta": _REFINE_META_SCHEMA,
    },
    "required": ["outcome", "meta"],
    "additionalProperties": True,
})

REFINE_APPLY_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "validation": {
            "type": "object",
            "properties": {
                "validated_files": {"type": "integer"},
                "passed": {"type": "boolean"},
                "errors": {"type": "array"},
                "warnings": {"type": "array"},
            },
            "required": ["validated_files", "passed", "errors", "warnings"],
            "additionalProperties": True,
        },
        "plugins": {"type": "object"},
        "communities": {"type": "object"},
        "bundle_hash": {"type": ["string", "null"]},
        "dry_run": {"type": "boolean"},
        "meta": _REFINE_META_SCHEMA,
    },
    "required": ["validation", "plugins", "communities", "dry_run", "meta"],
    "additionalProperties": True,
})

READ_ARTIFACT_TABLE_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "rows": {"type": "array", "items": {"type": "object"}},
        "total_unfiltered": {
            "type": "integer",
            "description": "Rows matching the predicate (or all rows when where is absent), before limit/offset.",
        },
        "truncated": {"type": "boolean"},
        "columns_returned": {"type": "array", "items": {"type": "string"}},
        "tables": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "table": {"type": "string"},
                    "columns": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "type": {"type": "string"},
                            },
                            "required": ["name", "type"],
                            "additionalProperties": True,
                        },
                    },
                    "row_count": {"type": "integer"},
                    "error": {"type": "string"},
                    "payload_guarded": {"type": "boolean"},
                    "note": {"type": "string"},
                },
                "required": ["table"],
                "additionalProperties": True,
            },
        },
        "meta": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "resolved_via": {"type": "string"},
                "table": {"type": "string"},
                "offset": {"type": "integer"},
                "limit": {"type": "integer"},
                "describe": {"type": "boolean"},
                "pagination": _PAGINATION_SCHEMA,
                "staleness_banner": {"type": "string"},
                "response_truncated": {"type": "boolean"},
            },
            "additionalProperties": True,
        },
    },
    "required": ["meta"],
    "anyOf": [
        {"required": ["rows", "total_unfiltered", "truncated", "columns_returned"]},
        {"required": ["tables"]},
    ],
    "additionalProperties": True,
})

BATHO_STATUS_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "repos": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "path": {"type": "string"},
                    "has_artifact": {"type": "boolean"},
                    "default": {"type": "boolean"},
                    "run_count": {"type": "integer"},
                    "latest_run_uuid": {"type": ["string", "null"]},
                    "unindexed_files": {"type": "integer"},
                    "dangling_edges": {
                        "type": ["object", "null"],
                        "properties": {
                            "count": {"type": "integer"},
                            "pct": {"type": "number"},
                        },
                        "additionalProperties": True,
                    },
                    "watching": {"type": "boolean"},
                    "watch_mode": {"type": "string"},
                    "sync_state": {"type": "string"},
                    "pending_sync_files": {"type": "array", "items": {"type": "string"}},
                    "oldest_pending_age_s": {"type": ["integer", "number"]},
                    "last_flush_reason": {"type": ["string", "null"]},
                    "vcs_op_hold": {"type": "boolean"},
                    "last_synced": {"type": ["string", "null"]},
                    "debounce_ms": {"type": "integer"},
                },
                "additionalProperties": True,
            },
        },
        "total": {"type": "integer"},
        "sticky_default": {"type": ["string", "null"]},
        "resolved_via": {"type": "string"},
        "artifact_schema_version": {"type": ["string", "null"]},
        "generation": {"type": "integer"},
        "active_tables": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "table": {"type": "string"},
                    "rows": {"type": "integer"},
                    "error": {"type": "string"},
                },
                "required": ["table"],
                "additionalProperties": True,
            },
        },
        "count_reconciliation": {
            "type": "object",
            "properties": {
                "status": {"type": "string"},
                "runs_row": {"type": ["object", "null"]},
                "views": {"type": "object"},
                "delta": {"type": ["object", "null"]},
                "note": {"type": "string"},
            },
            "required": ["status", "runs_row", "views", "delta", "note"],
            "additionalProperties": True,
        },
        "metadata_coverage": {
            "type": "object",
            "properties": {
                "rows_total": {"type": "integer"},
                "rows_scanned": {"type": "integer"},
                "keys": {"type": "array", "items": {"type": "object"}},
                "coverage_pct": {"type": "object"},
                "gaps": {"type": "object"},
            },
            "required": ["rows_total", "rows_scanned", "keys", "coverage_pct", "gaps"],
            "additionalProperties": True,
        },
        "refinement": {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean"},
                "mode": {"type": "string"},
                "unattended_enabled": {"type": "boolean"},
                "journal_head": {"type": "integer"},
            },
            "required": ["enabled", "mode", "unattended_enabled", "journal_head"],
            "additionalProperties": True,
        },
        "server": {
            "type": "object",
            "properties": {
                "version": {"type": "string"},
                "tool_count": {"type": "integer"},
                "transport": {"type": "string"},
            },
            "required": ["version", "tool_count", "transport"],
            "additionalProperties": True,
        },
    },
    "required": ["repos", "total", "sticky_default", "resolved_via"],
    "additionalProperties": True,
})

BATHO_LIST_RUNS_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "repo": {"type": "string"},
        "runs": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "run_uuid": {"type": "string"},
                    "run_type": {"type": "string"},
                    "started_at": {"type": ["string", "null"]},
                    "completed_at": {"type": ["string", "null"]},
                    "git_commit": {"type": ["string", "null"]},
                },
                "required": ["run_uuid", "run_type"],
                "additionalProperties": True,
            },
        },
        "total_runs": {"type": "integer"},
        "resolved_via": {"type": "string"},
        "meta": {
            "type": "object",
            "properties": {
                "pagination": _PAGINATION_SCHEMA,
                "response_truncated": {"type": "boolean"},
            },
            "required": ["pagination"],
            "additionalProperties": True,
        },
    },
    "required": ["repo", "runs", "total_runs", "resolved_via", "meta"],
    "additionalProperties": True,
})

_HISTORY_META_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "resolved_via": {"type": "string"},
        "pagination": _PAGINATION_SCHEMA,
        "staleness_banner": {"type": "string"},
        "response_truncated": {"type": "boolean"},
    },
    "required": ["resolved_via"],
    "additionalProperties": True,
}

BATHO_HISTORY_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "run_id": {"type": "string"},
        "entity_id": {"type": "string"},
        "file_path": {"type": "string"},
        "changes": {"type": "array", "items": {"type": "object"}},
        "history": {"type": "array", "items": {"type": "object"}},
        "meta": _HISTORY_META_SCHEMA,
    },
    "required": ["meta"],
    "anyOf": [
        {"required": ["run_id", "changes"]},
        {"required": ["entity_id", "history"]},
        {"required": ["file_path", "changes"]},
    ],
    "additionalProperties": True,
})

BATHO_BUILD_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "success": {"type": "boolean"},
        "repo": {"type": "string"},
        "run_id": {"type": "string"},
        "entity_count": {"type": "integer"},
        "relationship_count": {"type": "integer"},
        "file_count": {"type": "integer"},
        "duration_ms": {"type": ["integer", "number"]},
        "warnings": {"type": "array"},
    },
    "required": ["success"],
    "additionalProperties": True,
})

BATHO_PATCH_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "success": {"type": "boolean"},
        "repo": {"type": "string"},
        "run_id": {"type": "string"},
        "changes_applied": {"type": "integer"},
        "added": {"type": "integer"},
        "modified": {"type": "integer"},
        "deleted": {"type": "integer"},
        "nodes_added": {"type": "integer"},
        "nodes_removed": {"type": "integer"},
        "nodes_modified": {"type": "integer"},
        "nodes_renamed": {"type": "integer"},
        "duration_ms": {"type": ["integer", "number"]},
    },
    "required": ["success", "repo", "run_id"],
    "additionalProperties": True,
})

BATHO_EXPORT_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "success": {"type": "boolean"},
        "output_path": {"type": ["string", "null"]},
        "file_size": {"type": "integer"},
        "tokens": {"type": "integer"},
        "data": {"type": "object"},
        "result": {"type": "object"},
    },
    "required": ["success"],
    "additionalProperties": True,
})

BATHO_GC_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "success": {"type": "boolean"},
        "subcommand": {"type": "string"},
        "result": {"type": "object"},
    },
    "required": ["success", "subcommand", "result"],
    "additionalProperties": True,
})

BATHO_FIX_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "success": {"type": "boolean"},
        "repo": {"type": "string"},
        "issues_found": {"type": "integer"},
        "repaired": {"type": "integer"},
        "repairs_attempted": {"type": "integer"},
        "checks_passed": {"type": "integer"},
        "checks_failed": {"type": "integer"},
        "checks_fixed": {"type": "integer"},
        "checks_skipped": {"type": "integer"},
        "repairs_count": {"type": "integer"},
        "dry_run": {"type": "boolean"},
    },
    "required": ["success", "repo"],
    "additionalProperties": True,
})

BATHO_LOAD_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "success": {"type": "boolean"},
        "repo": {"type": "string"},
        "generation": {"type": "integer"},
        "tables_loaded": {"type": "integer"},
    },
    "required": ["success", "repo", "generation", "tables_loaded"],
    "additionalProperties": True,
})

# Toolsets (mcp.toolsets in batho.yaml) — config-gated groups that resolve
# to disabled/enabled tool sets. Default behavior is unchanged when the
# section is absent (secure-by-default: admin build/export/load/gc disabled).
TOOLSETS: dict[str, set[str]] = {
    "retrieval": {
        "graph_overview", "graph_query", "get_entity", "trace_path",
        "get_file_graph", "file_connectivity", "search_entities", "get_delta",
    },
    "diagnostics": {"batho_status", "batho_list_runs", "batho_history"},
    "registry": {"list_repos", "add_repo", "remove_repo", "set_default_repo"},
    "refinement": {
        # The batho-refine loop surface (docs-local/tasks/task-16): hosts
        # with tool-count limits can enable just this group.
        "refine_report", "get_communities", "profile_entities",
        "refine_trial", "refine_apply", "read_artifact_table",
    },
    "admin": {
        "batho_build", "batho_patch", "batho_export",
        "batho_gc", "batho_fix", "batho_load",
    },
    "session": {"batho_session", "batho_session_status"},
}

# Secure-by-default disabled set (Tier-3 admin subset).
DEFAULT_DISABLED_TOOLS: set[str] = {"batho_build", "batho_export", "batho_load", "batho_gc"}


def resolve_disabled_tools(mcp_cfg: dict[str, Any]) -> set[str] | None:
    """Resolve ``mcp.tools.disabled`` / ``mcp.toolsets`` into a disabled set.

    Returns ``None`` when neither is configured — the caller then applies
    its own secure-by-default fallback. ``tools.enabled`` (allowlist) makes
    ``disabled`` moot and also yields ``None`` here. Shared by the MCP server
    and the ``batho mcp`` CLI entry so both resolve toolsets identically.
    """
    tools_cfg = mcp_cfg.get("tools", {})
    disabled = tools_cfg.get("disabled")
    if disabled is not None:
        return set(disabled)
    if tools_cfg.get("enabled") is not None:
        return None
    toolsets_cfg = mcp_cfg.get("toolsets")
    if not toolsets_cfg:
        return None
    resolved = set(DEFAULT_DISABLED_TOOLS)
    for ts_name, ts_val in toolsets_cfg.items():
        members = TOOLSETS.get(ts_name)
        if members is None:
            LOGGER.warning("batho_mcp_unknown_toolset", toolset=ts_name)
            continue
        if ts_val is False:
            resolved |= members
        elif ts_val is True:
            resolved -= members
        else:
            LOGGER.warning(
                "batho_mcp_toolset_value_not_bool",
                toolset=ts_name, value=ts_val,
            )
    return resolved


def _parse_symbol_roles(role_names: list[str]) -> int | None:
    """Parse a list of role name strings into a combined bitmask.

    Returns the OR-combined bitmask of all valid roles, or None if the
    list is empty or any role name is invalid (caller should handle the error).
    """
    if not role_names:
        return None
    mask = 0
    for name in role_names:
        key = name.strip()
        # Try case-insensitive match against SymbolRole members
        matched = None
        for member_name in SymbolRole.__members__:
            if member_name.lower() == key.lower():
                matched = SymbolRole[member_name]
                break
        if matched is None:
            return None
        mask |= int(matched)
    return mask


def _check_column_available(reader: BathoBundleReader, column_name: str) -> bool:
    """Return True if the rels_views table has the given column."""
    rels_table = reader.read_table("rels_views")
    return column_name in rels_table.schema.names


def _validate_rel_filters(
    symbol_roles: list[str] | None,
    confidence_threshold: float | None,
    relation_direction: str = "both",
) -> tuple[int | None, ToolResult | None]:
    """Validate symbol_roles, confidence_threshold, and relation_direction parameters.

    Returns (role_mask, None) on success, or (None, ToolResult) on validation error.
    """
    _VALID_DIRECTIONS = ("outgoing", "incoming", "both")

    if relation_direction not in _VALID_DIRECTIONS:
        return None, err(
            f"Invalid relation_direction: '{relation_direction}'. Valid values: {list(_VALID_DIRECTIONS)}",
            error_type=CLIENT_ERROR,
            hint="Use 'outgoing' (entity is source), 'incoming' (entity is target), or 'both'.",
        )

    role_mask = None
    if symbol_roles:
        role_mask = _parse_symbol_roles(symbol_roles)
        if role_mask is None:
            return None, err(
                f"Invalid symbol_roles value. Valid roles: {_VALID_SYMBOL_ROLES}",
                error_type=CLIENT_ERROR,
                hint="Use role names like 'WriteAccess', 'ReadAccess', 'Import', etc.",
            )

    if confidence_threshold is not None:
        if not (0.0 <= confidence_threshold <= 1.0):
            return None, err(
                f"confidence_threshold must be between 0.0 and 1.0 (got {confidence_threshold}).",
                error_type=CLIENT_ERROR,
                hint="Use a value like 0.85 for high-confidence edges, or 0.0 for all edges.",
            )
        # Note: confidence values are stored as float32 in Arrow, so values like
        # 0.85 may be stored as 0.84999996 due to binary representation. The
        # filter uses >= comparison which may exclude such rows. Users should
        # use slightly lower thresholds (e.g. 0.84 instead of 0.85) if they
        # need to include edges at exact tier boundaries.

    return role_mask, None


def _expand_entity_categories(
    entity_categories: list[str] | None,
    entity_types: list[str] | None,
) -> tuple[list[str] | None, ToolResult | None]:
    """Expand entity_categories to their member EntityType names and merge with entity_types.

    entity_types values are normalized to uppercase — stored entity_type values
    are uppercase enum names, so lowercase queries (e.g. ["function"]) must
    match, mirroring the relation_types normalization (9b1e47c2).

    Returns (merged_types, None) on success, or (None, ToolResult) on validation error.
    When entity_categories is None, returns the normalized entity_types.
    """
    if entity_types:
        entity_types = sorted({et.upper() for et in entity_types})
    if entity_categories is None:
        return entity_types, None

    # Build a case-insensitive name → EntityCategory lookup
    valid_names = {c.name.lower(): c for c in EntityCategory}
    expanded_types: set[str] = set()

    for cat_name in entity_categories:
        cat_lower = cat_name.lower()
        cat = valid_names.get(cat_lower)
        if cat is None:
            return None, err(
                f"Invalid entity_category: '{cat_name}'. Valid categories: {sorted(valid_names.keys())}",
                error_type=CLIENT_ERROR,
                hint="Use category names like 'code', 'external', 'infrastructure', 'markup', 'structural'.",
            )
        for et in ENTITY_CATEGORIES[cat]:
            expanded_types.add(et.name)

    if entity_types:
        for et in entity_types:
            expanded_types.add(et)

    return sorted(expanded_types), None


def _check_rel_filter_columns(
    reader: BathoBundleReader,
    role_mask: int | None,
    confidence_threshold: float | None,
) -> ToolResult | None:
    """Check that the artifact has required columns for active filters.

    Returns None on success, or a ToolResult error if a column is missing.
    """
    if role_mask is not None and not _check_column_available(reader, "roles"):
        return err(
            "symbol_roles filter requires a rebuilt artifact with 'roles' column.",
            error_type=CLIENT_ERROR,
            hint="Run 'batho build --force-full' to rebuild the artifact with symbol role metadata.",
        )

    if confidence_threshold is not None and not _check_column_available(reader, "confidence"):
        return err(
            "confidence_threshold filter requires a rebuilt artifact with 'confidence' column.",
            error_type=CLIENT_ERROR,
            hint="Run 'batho build --force-full' to rebuild the artifact with confidence metadata.",
        )

    return None


def _as_dict(obj: Any) -> dict:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        data = {f.name: getattr(obj, f.name) for f in dataclasses.fields(obj)}
    elif isinstance(obj, dict):
        data = obj
    else:
        return {}
    try:
        return json.loads(json.dumps(data, default=_json_default))
    except (TypeError, ValueError):
        return {}


class _ReaderPool:
    """Manages BathoBundleReader instances keyed by repo name."""

    def __init__(self, registry: RepoRegistry | None = None) -> None:
        self._registry = registry
        self._readers: dict[str, BathoBundleReader] = {}
        self._root_readers: dict[str, BathoBundleReader] = {}

    def get_by_repo(self, repo_name: str) -> BathoBundleReader:
        """Get or create a reader for a named repo from the registry."""
        if repo_name in self._readers:
            return self._readers[repo_name]
        if not self._registry:
            raise ValueError(f"No registry configured. Cannot resolve repo '{repo_name}'.")
        entry = self._registry.get(repo_name)
        if not entry:
            available = [e.name for e in self._registry.list_all()]
            raise ValueError(
                f"Repo '{repo_name}' not found in registry. "
                f"Available repos: {available}"
            )
        reader = BathoBundleReader(entry.artifact_dir)
        self._readers[repo_name] = reader
        return reader

    def get_by_root(self, root_path: str) -> BathoBundleReader:
        """Get or create a reader for an explicit root path (backward compat)."""
        resolved = str(Path(root_path).resolve())
        if resolved not in self._root_readers:
            artifact_dir = resolve_bundle_dir(resolved)
            self._root_readers[resolved] = BathoBundleReader(artifact_dir)
        return self._root_readers[resolved]

    def invalidate(self, repo_name: str, root_path: str | None = None) -> None:
        """Remove a reader from the pool (e.g. after patch, build, load, or repo removal)."""
        self._readers.pop(repo_name, None)
        if self._registry:
            entry = self._registry.get(repo_name)
            if entry:
                self._root_readers.pop(str(Path(entry.path).resolve()), None)
        if root_path:
            self._root_readers.pop(str(Path(root_path).resolve()), None)


_pool: _ReaderPool | None = None


def invalidate_reader_pool(repo_name: str, root_path: str | None = None) -> None:
    """Public helper to invalidate a reader in the global reader pool."""
    global _pool
    if _pool:
        _pool.invalidate(repo_name, root_path=root_path)


def _get_reader(root_path: str) -> BathoBundleReader:
    """Get or create a reader for an explicit root path (backward compat helper)."""
    global _pool
    if _pool is None:
        _pool = _ReaderPool()
    return _pool.get_by_root(root_path)


def _check_artifact(root_path: str) -> str | None:
    """Check if root path has an artifact (backward compat helper)."""
    resolved = Path(root_path).resolve()
    artifact_dir = resolve_bundle_dir(resolved)
    if not artifact_dir.exists():
        return f"No Batho artifact found at {artifact_dir}."
    return None


def _repo_lock_path(root_path: str) -> Path:
    """Return the cross-process lock file path for a repo root."""
    return batho_lock_path(root_path)


def _with_repo_lock(root_path: str, fn: Any) -> Any:
    """Run ``fn`` while holding the cross-process InterProcessLock for ``root_path``.

    This serializes mutating operations (gc/load/fix) against both manual tool
    calls and the watcher engine's auto-patch, preventing interleaved writes to
    the same artifact. ``run_build`` and ``run_patch`` acquire this lock
    internally, so callers should NOT wrap those two in this helper.
    """
    from batho.utils.file_io import InterProcessLock
    lock_path = _repo_lock_path(root_path)
    # Ensure the .batho directory exists so the lock file can be created. This
    # matters for batho_load, where the target repo may not yet have a .batho/
    # directory (load is what creates it).
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with InterProcessLock(lock_path):
        return fn()


def _repo_ladder_error(registry: RepoRegistry | None) -> ValueError:
    """DR-4 teaching error: no registered repo has a Batho artifact.

    Renders every registered repo with artifact status and the three fixes,
    reusing the message shape of _check_artifact_for_repo.
    """
    lines = ["Repo resolution failed: no registered repo has a Batho artifact."]
    if registry is not None:
        for entry in registry.list_all():
            state = "present" if RepoRegistry.has_artifact(entry) else "MISSING"
            lines.append(f"  - {entry.name} ({entry.path}) — artifact: {state}")
    lines.append(
        'Fix: pass repo="<name>", call set_default_repo("<name>"), '
        "or run `batho build` in a repo root and add_repo it."
    )
    return ValueError("\n".join(lines))


def _resolve_repo_target(
    repo: str | None,
    registry: RepoRegistry | None,
    default_root: str | None,
) -> tuple[str, str]:
    """DR-1 default-repo ladder decision (SPEC_MCP_DEFAULT_REPO).

    Returns (repo_name_or_root, resolved_via) where resolved_via is one of
    ``explicit | sticky | sole_artifact | most_recent | root_fallback``.
    Raises the DR-4 teaching error when nothing resolvable exists. Shared by
    _resolve_repo and _resolve_root_path so both paths agree by construction.
    """
    if repo:
        if registry and registry.get(repo):
            return repo, "explicit"
        raise ValueError(
            f"Repo '{repo}' is not registered in the MCP registry. "
            f"Available: {[e.name for e in registry.list_all()] if registry else 'no registry'}"
        )
    session_target = get_active_session_repo()
    if session_target is not None and registry:
        session_repo, _has_artifact = session_target
        entry = registry.get(session_repo)
        if entry is not None and RepoRegistry.has_artifact(entry):
            return session_repo, "session"
    if registry:
        entry, via = registry.resolve_default()
        if entry is not None:
            return entry.name, via
        # L4: --root fallback (backward compat) before the L5 teaching error.
        if default_root:
            return str(Path(default_root).resolve()), "root_fallback"
        raise _repo_ladder_error(registry)
    if default_root:
        return str(Path(default_root).resolve()), "root_fallback"
    raise ValueError(
        "No repo specified and no registry entries found. "
        "Call list_repos to see registered repos or pass repo parameter."
    )


def _resolve_repo(repo: str | None, default_root: str | None) -> tuple[str, BathoBundleReader, str]:
    """Resolve repo name to (repo_name, reader, resolved_via).

    Priority (DR-1 ladder): explicit repo arg > sticky default > sole repo
    with an artifact > most recently built repo with an artifact (deterministic
    tie-breaks) > --root fallback > teaching error. See
    docs-local/SPEC_MCP_DEFAULT_REPO.md.
    """
    global _pool
    if _pool is None:
        _pool = _ReaderPool()

    target, resolved_via = _resolve_repo_target(repo, _pool._registry, default_root)
    if _pool._registry and _pool._registry.get(target):
        return target, _pool.get_by_repo(target), resolved_via
    return target, _pool.get_by_root(target), resolved_via


def _resolve_root_path(repo: str | None, default_root: str | None, registry: RepoRegistry | None) -> str:
    """Resolve repository filesystem root path securely.

    Resolution order (trust is anchored in the registry / --root CLI flag,
    never in untrusted client-supplied paths) — the DR-1 ladder shared with
    _resolve_repo via _resolve_repo_target, so both paths agree by
    construction:
      1. ``repo`` matches a registered entry → that entry's validated path.
      2. ``repo`` omitted → sticky default → sole/most-recent artifact repo.
      3. ``repo`` omitted, no artifact repo, ``default_root`` set → that path.
      4. Otherwise → teaching error.

    Unregistered ``repo`` strings are rejected so an MCP client cannot target
    arbitrary filesystem locations.
    """
    try:
        target, _via = _resolve_repo_target(repo, registry, default_root)
        if registry:
            entry = registry.get(target)
            if entry:
                return str(sanitize_path(entry.path, allow_absolute=True))
        return str(sanitize_path(target, allow_absolute=True))
    except PathSecurityError as exc:
        raise ValueError(f"Invalid path: {exc}") from exc



def _resolve_lifecycle_target(
    repo: str | None,
    default_root: str | None,
    registry: RepoRegistry | None,
) -> tuple[str, str, str]:
    """Resolve (root_path, canonical_repo_name, resolved_via) via the shared ladder."""
    target, resolved_via = _resolve_repo_target(repo, registry, default_root)
    if registry:
        entry = registry.get(target)
        if entry is not None:
            try:
                root_path = str(sanitize_path(entry.path, allow_absolute=True))
            except PathSecurityError as exc:
                raise ValueError(f"Invalid path: {exc}") from exc
            return root_path, entry.name, resolved_via
    try:
        root_path = str(sanitize_path(target, allow_absolute=True))
    except PathSecurityError as exc:
        raise ValueError(f"Invalid path: {exc}") from exc
    return root_path, target, resolved_via


def _check_artifact_for_repo(entry: RepoEntry) -> str | None:
    if not RepoRegistry.has_artifact(entry):
        return f"No Batho artifact found at {entry.artifact_dir} for repo '{entry.name}'."
    return None


def _artifact_error_for_resolution(
    repo_name: str, entry: RepoEntry | None
) -> ToolResult | None:
    if entry is not None:
        message = _check_artifact_for_repo(entry)
    else:
        message = _check_artifact(repo_name)
    if message:
        return err(
            message,
            error_type=EXTERNAL_ERROR,
            hint="Run 'batho build' first to create the artifact.",
        )
    return None


def _quarantined_entity_ids(table: pa.Table) -> set[str]:
    """IDs of entities whose metadata_json carries a quarantine flag.

    Plugin-flagged entities (`bsg.noise`, `bsg.quarantined`) persist their
    metadata in agent_views; a substring pre-filter narrows candidates to
    the flagged subset, then JSON-parse confirms a truthy value (guards
    against `"bsg.noise": false` rows). Mirrors the ambiguous-edge
    detection pattern in graph_overview.
    """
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
        except (ValueError, TypeError):
            continue
        if metadata_is_quarantined(meta):
            ids.add(eid)
    return ids


def _file_paths_map(reader: BathoBundleReader) -> dict[int, str]:
    tracking = reader.get_all_file_tracking()
    return {tr.get("file_id", -1): fp for fp, tr in tracking.items() if "file_id" in tr}


def _manifest_gen(reader: BathoBundleReader) -> int:
    try:
        manifest = reader.get_manifest()
        return manifest.get("generation", 0)
    except Exception:
        return 0


def _resolve_entity_id(name_or_id: str, reader: BathoBundleReader) -> str | list[dict]:
    """Resolve an entity query to a concrete entity_id.

    Tries exact entity_id match first, then a dotted-path→module lookup,
    then exact name match. Contextual stubs are excluded from the name
    fallback unless nothing else matches — stub display names repeat the
    dotted reference and drown the real definition.
    Returns the entity_id string if uniquely resolved, or a list of candidate
    dicts (with entity_id, name, type, file) for disambiguation if multiple
    name matches exist. Returns an empty list if no match.
    """
    agent_table = reader.read_table("agent_views")
    if agent_table.num_rows == 0:
        return []

    # Try exact entity_id match first
    mask = pc.equal(agent_table.column("entity_id"), name_or_id)
    matched = agent_table.filter(mask)
    if matched.num_rows > 0:
        return name_or_id

    # Dotted-path lookup: `pkg.mod.Name` → module index → name in that file.
    # Runs before the flat-name fallback so FQN-shaped queries never land on
    # stub display names.
    if "." in name_or_id:
        resolver = get_resolver(reader)
        dotted_id = resolver.resolve_dotted(name_or_id)
        if dotted_id:
            return dotted_id

    name_col = agent_table.column("name")
    eid_col = agent_table.column("entity_id")
    not_stub = pc.invert(pc.starts_with(eid_col, "unresolved:"))
    name_mask = pc.and_(pc.equal(name_col, name_or_id), not_stub)
    name_matched = agent_table.filter(name_mask)
    if name_matched.num_rows == 0:
        # Parameter-hash alias: `rank_hits` should find `rank_hits_[01f6f3]`.
        alias_pattern = "^" + re.escape(name_or_id) + r"_\[[a-fA-F0-9]+\]$"
        alias_matched = agent_table.filter(
            pc.and_(pc.match_substring_regex(name_col, alias_pattern), not_stub)
        )
        if alias_matched.num_rows > 0:
            name_matched = alias_matched
    if name_matched.num_rows == 0:
        # Last resort: stub-only matches (provenance surfaces), ranked the
        # same way but never mixed with real definitions.
        stub_matched = agent_table.filter(
            pc.and_(
                pc.equal(name_col, name_or_id),
                pc.starts_with(eid_col, "unresolved:"),
            )
        )
        if stub_matched.num_rows == 0:
            return []
        name_matched = stub_matched
    if name_matched.num_rows == 1:
        return name_matched.to_pylist()[0].get("entity_id", "")

    # Multiple matches — synthesized MODULE entities are deprioritized: a file
    # named `helper.py` collides with the `helper()` function it defines, and
    # callers naming a symbol almost always mean the callable. When dropping
    # MODULE rows leaves exactly one candidate, resolve to it silently.
    rows = name_matched.to_pylist()
    non_module = [r for r in rows if r.get("entity_type") != "MODULE"]
    if len(non_module) == 1:
        return non_module[0].get("entity_id", "")

    file_paths = _file_paths_map(reader)
    # T8: disambiguation candidates ranked by the same deterministic scorer
    # as search_entities — real code definitions first.
    return [
        {
            "entity_id": r.get("entity_id", ""),
            "name": r.get("name", ""),
            "type": r.get("entity_type", ""),
            "file": file_paths.get(r.get("file_id", -1), ""),
            "score": score,
        }
        for r, score in rank_hits(rows, name_or_id, file_paths)
    ]


def _confine_decisions_path(root: Path, decisions_path: str) -> Path:
    from batho.modules.agent_layer import decisions_dir

    root_resolved = root.resolve()
    lexical_allowed = decisions_dir(root)
    allowed_dir = lexical_allowed.resolve()
    try:
        allowed_dir.relative_to(root_resolved)
    except ValueError as exc:
        raise PathSecurityError(
            "decisions_path must be inside .batho/agent/decisions/"
        ) from exc
    try:
        canonical = _canonicalize_untrusted_path(decisions_path, allow_absolute=True)
        candidate = Path(canonical)
        if not candidate.is_absolute():
            candidate = root_resolved / candidate
        resolved = candidate.resolve()
        resolved.relative_to(allowed_dir)
        if resolved == allowed_dir:
            raise ValueError("decisions_path must name a file, not the directory")
    except (PathSecurityError, ValueError) as exc:
        raise PathSecurityError(
            "decisions_path must be inside .batho/agent/decisions/"
        ) from exc
    return resolved


def _changelog_with_paths(
    reader: BathoBundleReader, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    if not rows:
        return rows
    needs_join = [row for row in rows if not row.get("file_path")]
    if not needs_join:
        return rows
    path_by_id: dict[int, str] = {
        row.get("file_id"): path
        for path, row in reader.get_all_file_tracking().items()
        if row.get("file_id") is not None
    }
    for row in needs_join:
        row["file_path"] = path_by_id.get(row.get("file_id"), "")
    return rows


def register_tools(
    app: FastMCP,
    default_root: str | None = None,
    registry: RepoRegistry | None = None,
    watcher: BathoWatcherEngine | None = None,
    disabled_tools: set[str] | None = None,
    enabled_tools: set[str] | None = None,
    limits: McpLimitsConfig | dict[str, Any] | None = None,
    sessions_config: Any = None,
    session_service: Any = None,
    profile: str | None = None,
) -> SessionSurface:
    """Register all Batho MCP tools on the FastMCP app.

    All 29 core tools (27 legacy + 2 session tools) are registered via decorators;
    13 merged tools are auto-discovered from ``batho.mcp.merged`` under non-default
    profiles (harness 18, harness-apply 20, all 42).
    then disabled tools are removed from the app's tool registry so they
    disappear from ``tools/list``. Of the 29, 25 are exposed by default (the 4
    administrative tools batho_build, batho_export, batho_load, batho_gc are
    disabled). With ``mcp.sessions.enabled=false`` only the legacy 27 tools are
    registered (23 exposed). This matches Sourcegraph's ``mcp.tools.disabled``
    semantics and keeps the agent's tool surface focused on retrieval +
    diagnostics by default.

    Args:
        app: FastMCP application to register tools on.
        default_root: Fallback repository root when no registry entries exist.
        registry: Repo registry for multi-repo resolution.
        watcher: Optional watcher engine for staleness banners.
        disabled_tools: blocklist of tool names NOT to register. When None,
            defaults to the secure-by-default Tier-3 set
            (batho_build, batho_export, batho_load, batho_gc).
        enabled_tools: optional allowlist. If set, ONLY tools in this set are
            registered (disabled_tools is ignored). None = no allowlist filtering.
        limits: Optional payload/filter caps (McpLimitsConfig or dict); None
            uses the config defaults.
        sessions_config: Optional McpSessionsConfig or dict; when sessions are
            enabled and no session_service is supplied, a SessionService is
            constructed from this config (root = default_root).
        session_service: Optional pre-constructed SessionService; when its
            config has enabled=false no session tools are registered.
        profile: Optional tool profile name (``default``, ``harness``,
            ``harness-apply``, ``all``). ``None`` preserves the default
            profile surface.
    """
    effective_profile = resolve_profile(profile)
    global _pool
    _pool = _ReaderPool(registry=registry)
    status_server_state: dict[str, Any] = {"tool_count": 0, "transport": "stdio"}
    limits_obj = _coerce_limits(limits)
    session_bindings = SessionBindingStore()

    from batho.core.config.models import McpSessionsConfig

    sessions_cfg_obj: McpSessionsConfig | None
    if isinstance(sessions_config, dict):
        sessions_cfg_obj = McpSessionsConfig(**sessions_config)
    elif isinstance(sessions_config, McpSessionsConfig):
        sessions_cfg_obj = sessions_config
    else:
        sessions_cfg_obj = None

    session_service_obj: Any = None
    if session_service is not None:
        svc_config = getattr(session_service, "config", None)
        if isinstance(svc_config, McpSessionsConfig):
            sessions_cfg_obj = svc_config
        if bool(getattr(session_service, "enabled", True)):
            session_service_obj = session_service
            if sessions_cfg_obj is None:
                sessions_cfg_obj = svc_config
    else:
        if sessions_cfg_obj is None:
            sessions_cfg_obj = McpSessionsConfig()
        if sessions_cfg_obj.enabled:
            from batho.mcp.sessions import SessionService

            session_service_obj = SessionService(
                config=sessions_cfg_obj, root=default_root
            )

    # Secure-by-default: if caller did not specify a filter, disable the
    # expensive/administrative Tier-3 tools so the agent surface stays
    # focused on retrieval + diagnostics. Non-default profiles are
    # profile-scoped and never apply DEFAULT_DISABLED_TOOLS automatically.
    if effective_profile == "default":
        if disabled_tools is None and enabled_tools is None:
            disabled_tools = set(DEFAULT_DISABLED_TOOLS)
        disabled_tools = disabled_tools or set()
    else:
        disabled_tools = set(disabled_tools or ())

    # All 29 core tool names (27 legacy + 2 session tools) — used to compute the
    # removal set when an allowlist is specified (remove everything NOT in
    # the allowlist).
    _ALL_TOOL_NAMES = {
        "list_repos", "add_repo", "remove_repo", "set_default_repo",
        "graph_overview", "graph_query", "get_entity", "trace_path",
        "get_file_graph", "file_connectivity", "search_entities", "get_delta",
        "refine_report", "get_communities", "profile_entities",
        "refine_trial", "refine_apply", "read_artifact_table",
        "batho_status", "batho_list_runs", "batho_history",
        "batho_build", "batho_patch", "batho_export",
        "batho_gc", "batho_fix", "batho_load",
        "batho_session", "batho_session_status",
    }

    def _tools_to_remove() -> set[str]:
        if enabled_tools is not None:
            # Allowlist mode: remove everything not in the allowlist
            return _ALL_TOOL_NAMES - enabled_tools
        return disabled_tools

    allowed_names: frozenset[str] = frozenset()
    if effective_profile != "default":
        effective_allowed = set(PROFILE_TOOLS[effective_profile])
        if enabled_tools is not None:
            effective_allowed &= set(enabled_tools)
        if disabled_tools:
            effective_allowed -= set(disabled_tools)
        allowed_names = frozenset(effective_allowed)

    def _app_tool_names() -> set[str]:
        names: set[str] = set()
        try:
            for component in app.local_provider._components.values():
                if isinstance(component, Tool):
                    name = getattr(component, "name", None)
                    if isinstance(name, str):
                        names.add(name)
        except Exception:
            return set(_ALL_TOOL_NAMES)
        return names

    def _inject_banner(res: ToolResult, repo_name: str, file_path: str | None = None) -> ToolResult:
        if not watcher:
            return res
        banner = watcher.get_staleness_banner(repo_name, file_path=file_path)
        if not banner:
            return res
        if res.content and isinstance(res.content[0], TextContent):
            orig_text = res.content[0].text
            res.content[0] = TextContent(type="text", text=f"{banner}\n\n{orig_text}")
        if isinstance(res.structured_content, dict):
            meta = res.structured_content.setdefault("meta", {})
            if isinstance(meta, dict):
                meta["staleness_banner"] = banner
        return res

    # -------------------------------------------------------------------
    # Existing Tools (v1)
    # -------------------------------------------------------------------

    @app.tool(
        title="List Repos",
        output_schema=_tool_output_schema(LIST_REPOS_OUTPUT_SCHEMA),
        meta=_tool_meta("registry", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def list_repos() -> ToolResult:
        """List all registered repositories in the Batho MCP registry.

        USE when starting a session, switching context, or checking which repos
        have artifacts ready. DO NOT USE for querying code structure (use
        graph_overview / get_entity) and do NOT call repeatedly — call once.
        Returns repo names, paths, entity counts, artifact status, watch state.
        """
        if not registry:
            return err("No registry configured. Start server with a registry or use --root.",
                         error_type=CLIENT_ERROR, hint="Start the server with 'batho mcp --root /path/to/repo' or register repos via add_repo.")
        entries = registry.list_all()
        if not entries:
            return err("No repos registered.",
                         error_type=CLIENT_ERROR, hint="Call add_repo(name, path) to register a repo. The repo must have a .batho artifact (run 'batho build' first).")
        resolved_default, resolved_via = registry.resolve_default()
        sticky_default = registry.default_name()
        lines = ["## Registered Repos", ""]
        structured_repos = []
        for entry in entries:
            has_art = RepoRegistry.has_artifact(entry)
            status = "✓ ready" if has_art else "✗ no artifact"
            entity_count = 0
            if has_art:
                try:
                    r = _pool.get_by_repo(entry.name)
                    agent_table = r.read_table("agent_views")
                    entity_count = agent_table.num_rows
                except Exception:
                    pass
            is_default = resolved_default is not None and entry.name == resolved_default.name
            marker = " — ← default" if is_default else ""
            lines.append(f"- **{entry.name}** — {entry.path} ({status}, {entity_count} entities, watch: {entry.watch}){marker}")
            structured_repos.append({
                "name": entry.name,
                "path": entry.path,
                "has_artifact": has_art,
                "entity_count": entity_count,
                "watch": entry.watch,
                "sync_state": entry.sync_state,
                "default": is_default,
            })
        structured = {
            "repos": structured_repos,
            "total": len(structured_repos),
            "sticky_default": sticky_default,
            "resolved_via": resolved_via,
        }
        return ToolResult(content=[TextContent(type="text", text="\n".join(lines))], structured_content=structured)

    @app.tool(
        title="Add Repo",
        output_schema=_tool_output_schema(ADD_REPO_OUTPUT_SCHEMA),
        meta=_tool_meta("registry", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=True),
    )
    def add_repo(
        name: str,
        path: str,
        watch: bool = False,
        debounce_ms: int = 2000,
        max_file_size_kb: int | None = None,
        watch_mode: str = "auto",
        max_staleness_ms: int | None = None,
        flush_threshold: int | None = None,
    ) -> ToolResult:
        """Register a repository in the Batho MCP registry.

        USE when adding a new repo to the MCP server at runtime (the repo must
        have a .batho artifact — run 'batho build' first). DO NOT USE for
        querying (use list_repos / graph tools) or to re-register an existing
        repo without checking list_repos first. Returns the registered entry
        with entity count and watch state.

        Args:
            name: Unique name for the repo (e.g. 'myapp', 'frontend').
            path: Absolute filesystem path to the repo root.
            watch: If True, watcher engine will auto-patch this repo on file changes.
            debounce_ms: Debounce delay before auto-patch (100-60000 ms). Default: 2000.
            max_file_size_kb: Skip files larger than this during auto-patch.
            watch_mode: 'auto' adds a git-sentinel trigger layer in git repos
                (falls back to file events), 'fs' watches file events only,
                'off' tracks pending state but never auto-patches. Default: auto.
            max_staleness_ms: Hard bound — pending changes flush within this
                window even under continuous edits (5000-600000). None = inherit
                batho.yaml watch.max_staleness_ms (default 60000).
            flush_threshold: Flush immediately when this many files are pending
                (10-100000). None = inherit batho.yaml watch.flush_threshold
                (default 300).
        """
        if not registry:
            return err("No registry configured. Cannot add repos.",
                         error_type=CLIENT_ERROR, hint="Start the server with 'batho mcp --root /path/to/repo' instead.")
        # Canonicalize the untrusted path (rejects percent-encoded traversal,
        # Unicode homoglyphs, URI schemes, null bytes) before resolving. The
        # path is operator-supplied and expected to be absolute, so
        # allow_absolute=True is permitted here.
        try:
            resolved = str(sanitize_path(path, allow_absolute=True))
        except PathSecurityError as exc:
            return err(f"Invalid repo path: {exc}",
                         error_type=CLIENT_ERROR, hint="Provide a valid absolute filesystem path to the repo root.")
        artifact_dir = resolve_bundle_dir(resolved)
        if watch and not artifact_dir.exists():
            return err(f"Cannot watch repo without an artifact at {artifact_dir}.",
                         error_type=CLIENT_ERROR, hint=f"Run 'batho build --root {resolved}' first to create the artifact.")
        if not artifact_dir.exists():
            return err(f"No Batho artifact found at {artifact_dir}.",
                         error_type=EXTERNAL_ERROR, hint=f"Run 'batho build --root {resolved}' first to create the artifact.")
        entry = registry.add(name=name, path=resolved, watch=watch, debounce_ms=debounce_ms, max_file_size_kb=max_file_size_kb, watch_mode=watch_mode, max_staleness_ms=max_staleness_ms, flush_threshold=flush_threshold)
        _pool.invalidate(name)

        if watcher and watch:
            watcher.watch(entry)

        try:
            reader = _pool.get_by_repo(name)
            agent_table = reader.read_table("agent_views")
            entity_count = agent_table.num_rows
        except Exception:
            entity_count = 0
        watch_str = "✓ enabled" if watch else "✗ disabled"
        sticky_default = registry.default_name()
        markdown = f"## Repo Registered\n\n- **{name}** — {resolved}\n- Entities: {entity_count}\n- Artifact: ✓ ready\n- Watch: {watch_str} (mode: {entry.watch_mode})\n- Sticky default: {sticky_default or 'none'} (unchanged)"
        structured = {
            "name": name,
            "path": resolved,
            "watch": watch,
            "watch_mode": entry.watch_mode,
            "debounce_ms": entry.debounce_ms,
            "max_staleness_ms": entry.max_staleness_ms,
            "flush_threshold": entry.flush_threshold,
            "max_file_size_kb": max_file_size_kb,
            "entity_count": entity_count,
            "has_artifact": True,
            "sticky_default": sticky_default,
        }
        return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)

    @app.tool(
        title="Remove Repo",
        output_schema=_tool_output_schema(REMOVE_REPO_OUTPUT_SCHEMA),
        meta=_tool_meta("registry", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=True),
    )
    def remove_repo(name: str) -> ToolResult:
        """Remove a repository from the Batho MCP registry.

        USE when a repo is no longer needed (does NOT delete the .batho
        artifact on disk). DO NOT USE to query repos (use list_repos) or to
        delete artifacts (use batho_gc). Returns the removed repo name.

        Args:
            name: Name of the repo to remove.
        """
        if not registry:
            return err("No registry configured.",
                         error_type=CLIENT_ERROR, hint="Start the server with 'batho mcp --root /path/to/repo' instead.")
        # Registry removal comes FIRST: watch() re-checks registry.get() under
        # the engine lock before installing, so removing here makes a racing
        # watch() bail instead of installing a zombie. unwatch() then tears
        # down any watch that did get registered.
        removed = registry.remove(name)
        if not removed:
            return err(f"Repo '{name}' not found in registry.",
                         error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        if watcher:
            watcher.unwatch(name)
        _pool.invalidate(name)
        sticky_default = registry.default_name()
        markdown = f"## Repo Removed\n\n- **{name}** — removed from registry\n- Sticky default: {sticky_default or 'none'}"
        structured = {"name": name, "removed": True, "sticky_default": sticky_default}
        return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)

    @app.tool(
        title="Set Default Repo",
        output_schema=_tool_output_schema(SET_DEFAULT_REPO_OUTPUT_SCHEMA),
        meta=_tool_meta("registry", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def set_default_repo(name: str) -> ToolResult:
        """Register the sticky default repo used when a tool call omits `repo`.

        USE when multiple registered repos have artifacts and zero-arg tool
        calls should target a specific one (Graphify's set_workspace pattern).
        DO NOT USE for querying (use list_repos / batho_status to inspect the
        current default). The pin persists in the registry document (v4) and
        survives server restarts; it is a preference, not an override — if the
        pinned repo's artifact disappears, resolution falls through the
        artifact-aware ladder (sticky → sole artifact repo → most recently
        built). Pinning a repo without an artifact is allowed (intent to
        build later) but the ladder will skip it until one exists. Returns
        the pinned repo, the current sticky default, and the ladder
        resolution (resolved_via + resolved repo).

        Args:
            name: Name of a registered repo (see list_repos).
        """
        if not registry:
            return err("No registry configured.",
                         error_type=CLIENT_ERROR, hint="Start the server with 'batho mcp --root /path/to/repo' instead.")
        entry = registry.set_default(name)
        if entry is None:
            available = [e.name for e in registry.list_all()]
            return err(f"Repo '{name}' not found in registry.",
                         error_type=CLIENT_ERROR,
                         hint=f"Available repos: {available}. Call list_repos first.")
        has_art = RepoRegistry.has_artifact(entry)
        resolved, via = registry.resolve_default()
        warn = "" if has_art else "\n- ⚠️ No artifact yet — the ladder will skip this default until one exists."
        markdown = (
            f"## Default Repo Set\n\n"
            f"- **{name}** — pinned as sticky default{warn}\n"
            f"- Resolves now via: {via} → {resolved.name if resolved else 'none'}"
        )
        structured = {
            "name": name,
            "sticky_default": registry.default_name(),
            "has_artifact": has_art,
            "resolved_via": via,
            "resolved_repo": resolved.name if resolved else None,
        }
        return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)

    @app.tool(
        title="Graph Overview",
        output_schema=_tool_output_schema(OVERVIEW_OUTPUT_SCHEMA),
        meta=_tool_meta("retrieval", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def graph_overview(
        repo: str | None = None,
        response_format: str = "summary",
        max_tokens: int = 25000,
    ) -> ToolResult:
        """Get a high-level overview of the codebase graph.

        USE FIRST for any unfamiliar codebase — entity counts, relationship
        breakdown, file list, and community summaries give context for all
        subsequent queries. DO NOT USE for entity-level detail (use get_entity)
        or per-file structure (use get_file_graph); and do NOT call graph_query
        or get_file_graph before this on a new codebase. Returns a markdown
        summary plus structured stats and community summaries.

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder: sticky default (set_default_repo) → sole repo with an artifact → most recently built repo with an artifact (deterministic). See batho_status.
            response_format: Output verbosity: 'summary' (default, ~200 tokens), 'concise', or 'detailed'.
            max_tokens: Maximum tokens for the content field. Default: 25000.
        """
        try:
            repo_name, reader, resolved_via = _resolve_repo(repo, default_root)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = _artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error
        entry = registry.get(repo_name) if registry else None
        if entry:
            artifact_err = _check_artifact_for_repo(entry)
            if artifact_err:
                return err(artifact_err, error_type=EXTERNAL_ERROR, hint="Run 'batho build' first to create the artifact.")
        root = str(Path(entry.path).resolve()) if entry else repo_name

        runs = reader.get_all_runs()
        if not runs:
            return err("No runs found.",
                         error_type=EXTERNAL_ERROR, hint="Run 'batho build --root <path>' first to create the artifact.")
        latest = runs[-1]

        agent_table = reader.read_table("agent_views")
        rels_table = reader.read_table("rels_views")
        tracking = reader.get_all_file_tracking()

        entity_type_counts: dict[str, int] = {}
        stub_entity_count = 0
        quarantined_count = 0
        first_party_table = agent_table
        if agent_table.num_rows > 0:
            # T13: contextual stubs are identifiable by the `unresolved:` ID
            # prefix (their type is EXTERNAL_SYMBOL in new artifacts, so the
            # type breakdown alone cannot distinguish them from materialized
            # externals). Arrow pre-filter avoids a full Python scan.
            stub_mask = pc.starts_with(agent_table.column("entity_id"), "unresolved:")
            # Aggregate instead of filter().num_rows — no table materialized
            # just to count (pc.sum of an empty mask is null -> 0).
            stub_entity_count = pc.sum(pc.cast(stub_mask, pa.int64())).as_py() or 0
            # T2-quarantine: entity-type counts and per-file counts report
            # resolved entities only; the stub count stays visible separately.
            first_party_table = agent_table.filter(pc.invert(stub_mask))
            # T3-quarantine: plugin-flagged entities (bsg.noise /
            # bsg.quarantined metadata) are likewise excluded from headline
            # counts and reported as a separate total.
            quarantined_ids = _quarantined_entity_ids(first_party_table)
            quarantined_count = len(quarantined_ids)
            if quarantined_ids:
                first_party_table = first_party_table.filter(
                    pc.invert(
                        pc.is_in(
                            first_party_table.column("entity_id"),
                            value_set=pa.array(list(quarantined_ids)),
                        )
                    )
                )
            etypes = first_party_table.column("entity_type").to_pylist()
            for et in etypes:
                entity_type_counts[et] = entity_type_counts.get(et, 0) + 1

        rel_type_counts: dict[str, int] = {}
        ambiguous_edge_count = 0
        if rels_table.num_rows > 0:
            rtypes = rels_table.column("relation_type").to_pylist()
            for rt in rtypes:
                rel_type_counts[rt] = rel_type_counts.get(rt, 0) + 1
            # T08: Count ambiguous edges. Use Arrow compute to pre-filter
            # metadata_json for rows containing '"ambiguous"' before JSON-parsing
            # only the matched subset (avoids full to_pylist on large repos).
            if "metadata_json" in rels_table.schema.names:
                import json as _json
                meta_col = rels_table.column("metadata_json")
                # Fast null-filter: only non-null rows
                non_null_mask = pc.is_valid(meta_col)
                non_null_table = rels_table.filter(non_null_mask)
                if non_null_table.num_rows > 0:
                    # Substring filter for '"ambiguous"' to narrow candidates
                    amb_mask = pc.match_substring(
                        non_null_table.column("metadata_json"), '"ambiguous"'
                    )
                    amb_table = non_null_table.filter(amb_mask)
                    # Only JSON-parse the small matched subset
                    for meta_str in amb_table.column("metadata_json").to_pylist():
                        if meta_str:
                            try:
                                meta = _json.loads(meta_str)
                                if meta.get("ambiguous"):
                                    ambiguous_edge_count += 1
                            except (ValueError, TypeError):
                                pass

        files_list = []
        entity_counts_by_file: dict[str, int] = {}
        if first_party_table.num_rows > 0:
            file_ids = first_party_table.column("file_id").to_pylist()
            fid_to_path = {tr.get("file_id"): fp for fp, tr in tracking.items()}
            for fid in file_ids:
                fp = fid_to_path.get(fid)
                if fp:
                    entity_counts_by_file[fp] = entity_counts_by_file.get(fp, 0) + 1
        for fp, tr in tracking.items():
            files_list.append({"path": fp, "entities": entity_counts_by_file.get(fp, 0), "indexed": tr.get("is_indexed", False)})
        files_list.sort(key=lambda x: x["path"])

        # Resolution-quality stats: stub states (T5 persistence), dangling
        # edges, duplicate entity rows, and unindexed files with reasons.
        stub_states: dict[str, int] = {}
        if agent_table.num_rows > 0 and "metadata_json" in agent_table.schema.names:
            stub_tbl = agent_table.filter(
                pc.starts_with(agent_table.column("entity_id"), "unresolved:")
            )
            if stub_tbl.num_rows > 0:
                _meta_col = stub_tbl.column("metadata_json")
                _cand = stub_tbl.filter(
                    pc.and_(
                        pc.is_valid(_meta_col),
                        pc.match_substring_regex(_meta_col, '"stub_resolution_state"'),
                    )
                )
                for _ms in _cand.column("metadata_json").to_pylist():
                    try:
                        _m = json.loads(_ms)
                    except (ValueError, TypeError):
                        continue
                    _s = str(_m.get("stub_resolution_state", "pending"))
                    stub_states[_s] = stub_states.get(_s, 0) + 1
                _no_state = stub_tbl.num_rows - _cand.num_rows
                if _no_state:
                    stub_states["unknown"] = stub_states.get("unknown", 0) + _no_state

        dangling_edges = 0
        if rels_table.num_rows > 0:
            dangling_edges = pc.sum(pc.cast(
                pc.starts_with(rels_table.column("target_id"), "unresolved:"),
                pa.int64(),
            )).as_py() or 0

        duplicate_entity_rows = 0
        if agent_table.num_rows > 0:
            _counts = pc.value_counts(agent_table.column("entity_id"))
            duplicate_entity_rows = sum(
                c - 1 for c in _counts.field("counts").to_pylist() if c > 1
            )

        files_skipped = [
            {"path": fp, "reason": "not_indexed"}
            for fp, tr in sorted(tracking.items())
            if not tr.get("is_indexed", False)
        ]

        stats = {
            "total_entities": first_party_table.num_rows,
            "total_relationships": rels_table.num_rows,
            "total_files": len(tracking),
            "entity_breakdown": entity_type_counts,
            "stub_entity_count": stub_entity_count,
            "unresolved_refs": stub_entity_count,
            "stub_states": stub_states,
            "dangling_edges": dangling_edges,
            "duplicate_entity_rows": duplicate_entity_rows,
            "quarantined_entities": quarantined_count,
            "relationship_breakdown": rel_type_counts,
            "ambiguous_edge_count": ambiguous_edge_count,
            "files": files_list,
            "files_skipped": files_skipped,
            "run_id": latest.get("run_uuid"),
            "git_commit": latest.get("git_commit"),
            "artifact_generation": _manifest_gen(reader),
        }

        artifact_dir = resolve_bundle_dir(root)
        communities_raw = load_communities(artifact_dir)
        try:
            from batho.core.config import get_config_cached

            _comm_cfg = get_config_cached().get("community_detection", {})
            _top_n = int(_comm_cfg.get("overview_top_n", 12))
        except Exception:
            _top_n = 12
        communities = format_communities_for_overview(communities_raw, top_n=_top_n)

        markdown = format_summary(stats, communities)
        markdown, truncated = truncate_to_budget(markdown, max_tokens)
        if truncated:
            markdown += f"\n\n---\nTruncated to fit {max_tokens} token budget. Use graph_query with file_path filters for detailed per-file data."

        structured = {
            "overview": {
                "stats": stats,
                "communities": communities,
            },
            "meta": {
                "artifact_generation": stats["artifact_generation"],
                "tokens_used": estimate_tokens(markdown),
                "token_budget": max_tokens,
                "truncated": truncated,
                "resolved_via": resolved_via,
            },
        }
        res = ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
        return _inject_banner(res, repo_name)

    @app.tool(
        title="Graph Query",
        output_schema=_tool_output_schema(GRAPH_OUTPUT_SCHEMA),
        meta=_tool_meta("retrieval", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def graph_query(
        repo: str | None = None,
        file_path: str | None = None,
        entity_types: list[str] | None = None,
        relation_types: list[str] | None = None,
        symbol_roles: list[str] | None = None,
        confidence_threshold: float | None = None,
        relation_direction: str = "both",
        name_pattern: str | None = None,
        entity_categories: list[str] | None = None,
        response_format: str = "concise",
        limit: int = 50,
        offset: int = 0,
        max_tokens: int = 25000,
        include_unresolved: bool = False,
        include_quarantined: bool = False,
        include_metadata: bool = False,
        metadata_keys: list[str] | None = None,
        metadata_filters: list[dict[str, Any]] | None = None,
        fields: list[str] | None = None,
    ) -> ToolResult:
        """Query the code graph with optional filters. Returns paginated nodes and edges.

        USE for filtered graph traversal — by file, entity type, relation type,
        name pattern, symbol role, confidence, or direction. DO NOT USE for
        single-entity lookup (use get_entity), file-level analysis (use
        get_file_graph), or pure name search (use search_entities). Call
        graph_overview first on unfamiliar codebases. Returns paginated
        graph.nodes + graph.edges plus meta with totals and applied_filters.

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            file_path: Filter to entities in a specific file (forward slashes).
            entity_types: Filter to specific entity types (e.g. ['FUNCTION', 'CLASS']).
            entity_categories: Filter by entity category (expands to member types).
                Valid categories: 'code', 'external', 'infrastructure', 'markup', 'structural'.
                Case-insensitive. Combines with entity_types using OR semantics.
                Example: entity_categories=['code'] filters to all 18+ code symbol types.
            relation_types: Filter to specific relation types (e.g. ['CALLS', 'IMPORTS']).
            symbol_roles: Filter relationships by symbol role (e.g. ['WriteAccess', 'Import']).
                Valid roles: Definition, Import, WriteAccess, ReadAccess, Generated, Declaration, Dynamic, Heuristic.
                A relationship is included if ANY of the specified roles match (OR semantics).
            confidence_threshold: Filter relationships by confidence score (0.0 to 1.0).
                Only relationships with confidence >= threshold are returned.
                Confidence tiers: 1.0 (directly extracted), 0.95 (exact match),
                0.90 (stdlib method), 0.85 (import map), 0.75 (parent chain),
                0.70 (scope qualified), 0.65 (receiver type), 0.0 (unresolved).
            relation_direction: Filter relationships by direction relative to the entity.
                'outgoing': entity is the source (source_id matches).
                'incoming': entity is the target (target_id matches).
                'both' (default): no direction filtering.
            name_pattern: Regex pattern to match entity names.
            response_format: 'concise' (default, ~50 tokens/entity), 'detailed' (~150 tokens/entity).
            limit: Maximum entities to return. Default: 50.
            offset: Pagination offset. Default: 0.
            max_tokens: Maximum tokens for content field. Default: 25000.
            include_unresolved: If True, include `unresolved:` reference stubs in node results.
                Default False: stubs are quarantined so node lists show resolved entities only.
            include_quarantined: If True, include plugin-flagged entities
                (metadata bsg.noise / bsg.quarantined) in node results. Default False.
            include_metadata: If True, include persisted entity metadata (bsg.* keys, etc.)
                in each node's `metadata` field. Default False (metadata: {}).
            metadata_keys: Optional subset of metadata keys to include (used with
                include_metadata=True). Keys are sorted in the output.
            metadata_filters: Optional list of {key, op, value} predicates over
                persisted entity metadata (agent_views.metadata_json). ops:
                eq | neq | exists | missing | in | not_in | contains |
                contains_any | contains_all. Filters are ANDed and applied
                before pagination.
            fields: Optional projection of node fields (e.g. ["id","name","file",
                "metadata.bsg.category"]). Only requested node fields are emitted.
                Allowed fields: id, type, name, file, start_line, end_line,
                signature, is_exported, fqn, parent_id, start_byte, end_byte,
                metadata, metadata_truncated, or metadata.<key>.
        """
        try:
            metadata_keys = validate_metadata_keys(metadata_keys)
            metadata_filters = validate_metadata_filters(
                metadata_filters, max_filters=limits_obj.max_filter_list
            )
            projection, eff_include_metadata, eff_metadata_keys = _resolve_field_projection(
                fields, include_metadata, metadata_keys
            )
        except (ValueError, MetadataFilterError) as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Check metadata_keys/metadata_filters/fields format; allowed ops: eq, neq, exists, missing, in, not_in, contains, contains_any, contains_all; allowed fields: id, type, name, file, start_line, end_line, signature, is_exported, fqn, parent_id, start_byte, end_byte, metadata, metadata_truncated or metadata.<key>.")
        role_mask, validation_err = _validate_rel_filters(symbol_roles, confidence_threshold, relation_direction)
        if validation_err is not None:
            return validation_err
        merged_types, cat_err = _expand_entity_categories(entity_categories, entity_types)
        if cat_err is not None:
            return cat_err
        # T09/T15: normalize to uppercase — stored relation_type values are
        # uppercase enum names, so lowercase queries (e.g. ["calls"]) must
        # match. The normalized list is also what applied_filters reports.
        if relation_types:
            relation_types = [rt.upper() for rt in relation_types]
        try:
            repo_name, reader, resolved_via = _resolve_repo(repo, default_root)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = _artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error

        column_err = _check_rel_filter_columns(reader, role_mask, confidence_threshold)
        if column_err is not None:
            return column_err

        agent_table = reader.read_table("agent_views")
        if agent_table.num_rows == 0:
            return err("No entities found in artifact.",
                         error_type=EXTERNAL_ERROR, hint="Run 'batho build' to populate the artifact with entities.")

        table = agent_table

        if file_path:
            norm_fp = _canonicalize_untrusted_path(str(file_path))
            fid = reader.file_id_for_path(norm_fp)
            if fid is None:
                return err(f"File not indexed: {norm_fp}",
                             error_type=CLIENT_ERROR, hint="Use graph_overview to see all indexed files, or graph_query without file_path to search across all files.")
            table = table.filter(pc.equal(table.column("file_id"), fid))

        if merged_types:
            masks = [pc.equal(table.column("entity_type"), et) for et in merged_types]
            combined = masks[0]
            for m in masks[1:]:
                combined = pc.or_(combined, m)
            table = table.filter(combined)

        if name_pattern:
            if len(name_pattern) > 200:
                return err("name_pattern too long (max 200 chars).",
                             error_type=CLIENT_ERROR, hint="Use a shorter regex pattern.")
            try:
                table = table.filter(pc.match_substring_regex(table.column("name"), name_pattern))
            except Exception:
                table = table.filter(pc.match_substring(table.column("name"), name_pattern))

        # T2-quarantine: exclude `unresolved:` reference stubs from node results
        # by default; edges referencing them are unaffected (they carry rel
        # metadata) and include_unresolved=true restores full behavior.
        # Applied after the selective filters above (conjunctive, so identical
        # semantics) so the mask only scans the already-narrowed table.
        unresolved_suppressed = 0
        if not include_unresolved:
            stub_mask = pc.starts_with(table.column("entity_id"), "unresolved:")
            unresolved_suppressed = pc.sum(pc.cast(stub_mask, pa.int64())).as_py() or 0
            if unresolved_suppressed:
                table = table.filter(pc.invert(stub_mask))

        # T3-quarantine: plugin-flagged entities (metadata bsg.noise /
        # bsg.quarantined) are hidden by default; include_quarantined=true
        # restores them. Same conjunctive placement rationale as above.
        quarantined_suppressed = 0
        if not include_quarantined:
            quarantined_ids = _quarantined_entity_ids(table)
            quarantined_suppressed = len(quarantined_ids)
            if quarantined_ids:
                table = table.filter(
                    pc.invert(
                        pc.is_in(
                            table.column("entity_id"),
                            value_set=pa.array(list(quarantined_ids)),
                        )
                    )
                )

        if metadata_filters:
            table = _filter_table_by_metadata(table, metadata_filters)

        # G6: symbol_roles are edge roles; restrict nodes to entities that
        # participate in at least one relationship matching the role mask so
        # a role filter never returns an unrelated full node population.
        if role_mask is not None and table.num_rows > 0:
            _role_rels = reader.read_table("rels_views")
            if _role_rels.num_rows > 0 and "roles" in _role_rels.schema.names:
                participating: set[str] = set()
                for _s, _t, _r in zip(
                    _role_rels.column("source_id").to_pylist(),
                    _role_rels.column("target_id").to_pylist(),
                    _role_rels.column("roles").to_pylist(),
                ):
                    if (_r or 0) & role_mask:
                        if _s:
                            participating.add(_s)
                        if _t:
                            participating.add(_t)
                if participating:
                    table = table.filter(
                        pc.is_in(
                            table.column("entity_id"),
                            value_set=pa.array(list(participating), type=pa.large_utf8()),
                        )
                    )
                else:
                    table = table.slice(0, 0)

        total_nodes = table.num_rows
        rows = table.slice(offset, limit).to_pylist()

        rels_table = reader.read_table("rels_views")
        rels_rows: list[dict] = []
        # Note: unlike trace_path which filters the full rels_table via Arrow compute,
        # graph_query loads rels per-file via get_file_artifacts_by_id (already scoped
        # to the current page's file IDs), so Python-side filtering is safe here.
        # However, for 'incoming' and 'both' directions, edges from other files
        # (where the source entity is in a different file) won't be in the per-file
        # slice. We supplement with an Arrow compute filter on the full rels_table
        # to catch cross-file incoming edges.
        if rels_table.num_rows > 0 and rows:
            entity_ids = {r.get("entity_id", "") for r in rows}
            file_ids = {r.get("file_id", -1) for r in rows}
            for fid in file_ids:
                fid_artifacts = reader.get_file_artifacts_by_id(fid)
                fid_rels = fid_artifacts.get("rels_view", []) if fid_artifacts else []
                if fid_rels:
                    rels_rows.extend(fid_rels)

            # For incoming/both, supplement with cross-file edges where the
            # target_id is in entity_ids but the edge's source file is not
            # in the current page's file_ids set.
            if relation_direction in ("incoming", "both") and entity_ids:
                eid_array = pa.array(list(entity_ids), type=pa.large_utf8())
                target_mask = pc.is_in(rels_table.column("target_id"), eid_array)
                cross_file_rels = rels_table.filter(target_mask).to_pylist()
                # Deduplicate by (source_id, target_id, relation_type) against
                # per-file rels already loaded
                existing_keys = {
                    (r.get("source_id", ""), r.get("target_id", ""), r.get("relation_type", ""))
                    for r in rels_rows
                }
                for r in cross_file_rels:
                    key = (r.get("source_id", ""), r.get("target_id", ""), r.get("relation_type", ""))
                    if key not in existing_keys:
                        rels_rows.append(r)
                        existing_keys.add(key)

                # T20: stub-based cross-file incoming edges. Cross-file refs are
                # stored as `unresolved:...::fqn` stubs under the *referencing*
                # file, so they never match a real target_id above. Resolve each
                # stub target to its defining file and match against the filter.
                if file_path:
                    resolver = get_resolver(reader)
                    stub_mask = pc.starts_with(rels_table.column("target_id"), "unresolved:")
                    for r in rels_table.filter(stub_mask).to_pylist():
                        if resolver.file_id_for(r.get("target_id", "")) != fid:
                            continue
                        key = (r.get("source_id", ""), r.get("target_id", ""), r.get("relation_type", ""))
                        if key not in existing_keys:
                            rels_rows.append(r)
                            existing_keys.add(key)

            # T15: legacy artifacts store deprecated inverse types (CALLED_BY,
            # IMPORTED_BY, ...). Re-classify to forward types with swapped
            # endpoints BEFORE type/direction filtering so legacy and fresh
            # artifacts behave identically.
            rels_rows = normalize_legacy_rel_rows(rels_rows)

            # T20-display: rewrite stub endpoints to their resolved
            # definitions so edges read as real entities (matching trace_path
            # semantics). The raw stub id is preserved in metadata.stub_id.
            display_resolver = get_resolver(reader)
            display_cache: dict[str, str] = {}
            for r in rels_rows:
                tid = r.get("target_id", "")
                if is_unresolved(tid):
                    new_tid = redirect_endpoint(display_resolver, tid, display_cache)
                    if new_tid != tid:
                        r["target_id"] = new_tid
                        try:
                            dmeta = json.loads(r.get("metadata_json") or "{}")
                        except (ValueError, TypeError):
                            dmeta = {}
                        dmeta["stub_id"] = tid
                        r["metadata_json"] = json.dumps(dmeta)

            if relation_types:
                rels_rows = [r for r in rels_rows if r.get("relation_type") in relation_types]

            if role_mask is not None:
                rels_rows = [r for r in rels_rows if (r.get("roles") or 0) & role_mask != 0]

            if confidence_threshold is not None:
                rels_rows = [
                    r for r in rels_rows
                    if (r.get("confidence") if r.get("confidence") is not None else 1.0) >= confidence_threshold
                ]

            if relation_direction == "outgoing":
                rels_rows = [r for r in rels_rows if r.get("source_id") in entity_ids]
            elif relation_direction == "incoming":
                # T20: stub targets resolve to files, not entity_ids — keep
                # edges whose resolved target file matches the filter file.
                if file_path:
                    stub_resolver = get_resolver(reader)
                    rels_rows = [
                        r for r in rels_rows
                        if r.get("target_id") in entity_ids
                        or stub_resolver.file_id_for(r.get("target_id", "")) == fid
                    ]
                else:
                    rels_rows = [r for r in rels_rows if r.get("target_id") in entity_ids]
            else:
                rels_rows = [r for r in rels_rows if r.get("source_id") in entity_ids or r.get("target_id") in entity_ids]

            seen_rels: set[tuple[str, str, str]] = set()
            deduped: list[dict] = []
            for r in rels_rows:
                key = (r.get("source_id", ""), r.get("target_id", ""), r.get("relation_type", ""))
                if key not in seen_rels:
                    seen_rels.add(key)
                    deduped.append(r)
            rels_rows = deduped

        file_paths = _file_paths_map(reader)
        gen = _manifest_gen(reader)

        applied_filters: dict = {}
        if symbol_roles:
            applied_filters["symbol_roles"] = symbol_roles
        if confidence_threshold is not None:
            applied_filters["confidence_threshold"] = confidence_threshold
        if relation_types:
            applied_filters["relation_types"] = relation_types
        if merged_types:
            # b8c0d2e4 fix: report the merged (category-expanded) type set —
            # this is what was actually applied to the query.
            applied_filters["entity_types"] = merged_types
        if entity_categories:
            applied_filters["entity_categories"] = entity_categories
        if relation_direction != "both":
            applied_filters["relation_direction"] = relation_direction
        if file_path:
            applied_filters["file_path"] = file_path
        if name_pattern:
            applied_filters["name_pattern"] = name_pattern
        if include_unresolved:
            applied_filters["include_unresolved"] = True
        if include_quarantined:
            applied_filters["include_quarantined"] = True
        if metadata_filters:
            applied_filters["metadata_filters"] = metadata_filters

        markdown, structured = build_dual_output(
            rows, rels_rows, file_paths,
            response_format=response_format, max_tokens=max_tokens,
            offset=offset, limit=limit,
            total_nodes=total_nodes, total_edges=rels_table.num_rows,
            artifact_generation=gen,
            applied_filters=applied_filters or None,
            resolver=get_resolver(reader),
            include_metadata=eff_include_metadata,
            metadata_keys=eff_metadata_keys,
            max_metadata_value_chars=limits_obj.max_metadata_value_chars,
            projection=projection,
        )
        structured.setdefault("meta", {})["resolved_via"] = resolved_via
        structured["meta"]["pagination"] = _pagination_block(
            limit=limit,
            offset=offset,
            total=total_nodes,
            returned=len(structured.get("graph", {}).get("nodes", [])),
        )
        # Report quarantine suppression the way search_entities does — nothing
        # in the output otherwise states how many nodes were hidden.
        if unresolved_suppressed or quarantined_suppressed:
            suppressed_meta = structured.setdefault("meta", {})
            footer: list[str] = []
            if unresolved_suppressed:
                suppressed_meta["unresolved_suppressed"] = unresolved_suppressed
                footer.append(
                    f"- … {unresolved_suppressed} unresolved reference(s) suppressed "
                    f"(include_unresolved=true to show)"
                )
            if quarantined_suppressed:
                suppressed_meta["quarantined_suppressed"] = quarantined_suppressed
                footer.append(
                    f"- … {quarantined_suppressed} quarantined entitie(s) suppressed "
                    f"(include_quarantined=true to show)"
                )
            markdown += "\n" + "\n".join(footer)
        res = ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
        return _inject_banner(res, repo_name, file_path=file_path)

    @app.tool(
        title="Get Entity",
        output_schema=_tool_output_schema(GRAPH_OUTPUT_SCHEMA),
        meta=_tool_meta("retrieval", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def get_entity(
        entity_id: str,
        repo: str | None = None,
        include_source: bool = False,
        response_format: str = "detailed",
        include_metadata: bool = False,
        metadata_keys: list[str] | None = None,
        max_source_chars: int = 4000,
        fields: list[str] | None = None,
    ) -> ToolResult:
        """Get detailed information about a single entity, including relationships and optionally source code.

        USE instead of opening a file to inspect one symbol — after
        search_entities or graph_query has named the entity. Returns outgoing
        and incoming relationships (CALLS, IMPORTS, USES, etc.) with
        graph.nodes + graph.edges structure. DO NOT USE to search by name (use
        search_entities) or for multi-hop path tracing (use trace_path).

        Args:
            entity_id: Entity ID or display name from search_entities or graph_query results.
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            include_source: If True, includes source code from storage_views. Default: False.
            response_format: 'detailed' (default), 'concise'.
            include_metadata: If True, include persisted entity metadata (bsg.* keys, etc.)
                in the node's `metadata` field. Default False (metadata: {}).
            metadata_keys: Optional subset of metadata keys to include (with include_metadata=True).
            max_source_chars: Maximum characters of source content to return when
                include_source=True (default 4000; capped at 100000).
            fields: Optional projection of node fields (e.g. ["id","name","file",
                "metadata.bsg.category"]). Only requested node fields are emitted.
                Allowed fields: id, type, name, file, start_line, end_line,
                signature, is_exported, fqn, parent_id, start_byte, end_byte,
                metadata, metadata_truncated, source, or metadata.<key>.
        """
        try:
            metadata_keys = validate_metadata_keys(metadata_keys)
            projection, eff_include_metadata, eff_metadata_keys = _resolve_field_projection(
                fields, include_metadata, metadata_keys
            )
        except (ValueError, MetadataFilterError) as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="metadata_keys must be a list of strings; fields must be valid node fields or metadata.<key>.")
        if isinstance(max_source_chars, bool) or not isinstance(max_source_chars, int) or max_source_chars < 0:
            return err("max_source_chars must be a non-negative integer.",
                        error_type=CLIENT_ERROR,
                        hint=f"Use e.g. max_source_chars=4000 (max {limits_obj.max_source_chars}).")
        max_source_chars = min(max_source_chars, limits_obj.max_source_chars)
        try:
            repo_name, reader, resolved_via = _resolve_repo(repo, default_root)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = _artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error

        agent_table = reader.read_table("agent_views")
        if agent_table.num_rows == 0:
            return err("No entities found.",
                         error_type=EXTERNAL_ERROR, hint="Run 'batho build' to populate the artifact with entities.")

        mask = pc.equal(agent_table.column("entity_id"), entity_id)
        matched = agent_table.filter(mask)
        if matched.num_rows == 0:
            resolved = _resolve_entity_id(entity_id, reader)
            if isinstance(resolved, list):
                if len(resolved) == 0:
                    return err(f"Entity not found: {entity_id}",
                                 error_type=CLIENT_ERROR, hint="Use search_entities to find the correct entity_id.")
                else:
                    candidates = "\n".join(
                        f"  - {c['name']} [{c['type']}] {c['file']} — `{c['entity_id']}`"
                        for c in resolved
                    )
                    return err(
                        f"Multiple entities named '{entity_id}' found. Use one of these entity_ids:\n{candidates}",
                        error_type=CLIENT_ERROR,
                        hint="Pass the exact entity_id from the list above.",
                    )
            else:
                entity_id = resolved
                mask = pc.equal(agent_table.column("entity_id"), entity_id)
                matched = agent_table.filter(mask)
                if matched.num_rows == 0:
                    return err(f"Entity not found: {entity_id}",
                                 error_type=CLIENT_ERROR, hint="Use search_entities to find the correct entity_id.")

        entity_row = matched.to_pylist()[0]
        file_paths = _file_paths_map(reader)

        rels_table = reader.read_table("rels_views")
        rels_rows: list[dict] = []
        stub_refs_merged = 0
        if rels_table.num_rows > 0:
            src_mask = pc.equal(rels_table.column("source_id"), entity_id)
            tgt_mask = pc.equal(rels_table.column("target_id"), entity_id)
            # P0/T5: edges whose target is a stub that build-time resolution
            # pointed at this entity are merged in (rewritten to it), so
            # "who uses X" reflects reference sites recorded before the
            # rewrite landed in rels_views.
            resolver = get_resolver(reader)
            stub_refs = resolver.stub_refs_for(entity_id)
            combined = pc.or_(src_mask, tgt_mask)
            if stub_refs:
                combined = pc.or_(
                    combined,
                    pc.is_in(rels_table.column("target_id"), value_set=pa.array(stub_refs)),
                )
            # T15: re-classify legacy inverse types (swaps endpoints, so match
            # on both source and target before normalization).
            rels_rows = normalize_legacy_rel_rows(rels_table.filter(combined).to_pylist())
            if stub_refs:
                stub_set = set(stub_refs)
                for row in rels_rows:
                    if row.get("target_id") in stub_set:
                        row["target_id"] = entity_id
                        try:
                            meta = json.loads(row.get("metadata_json") or "{}")
                        except (ValueError, TypeError):
                            meta = {}
                        meta["via_stub"] = True
                        row["metadata_json"] = json.dumps(meta)
                        stub_refs_merged += 1

        storage_rows = None
        if include_source:
            storage_table = reader.read_table("storage_views")
            if storage_table.num_rows > 0:
                smask = pc.equal(storage_table.column("entity_id"), entity_id)
                storage_rows = storage_table.filter(smask).to_pylist()

        gen = _manifest_gen(reader)
        markdown, structured = build_dual_output(
            [entity_row], rels_rows, file_paths,
            storage_rows=storage_rows,
            response_format=response_format, max_tokens=25000,
            offset=0, limit=1,
            total_nodes=1, total_edges=len(rels_rows),
            artifact_generation=gen,
            resolver=get_resolver(reader),
            include_metadata=eff_include_metadata,
            metadata_keys=eff_metadata_keys,
            max_metadata_value_chars=limits_obj.max_metadata_value_chars,
            include_source=include_source,
            max_source_chars=max_source_chars,
            projection=projection,
        )
        structured.setdefault("meta", {})["resolved_via"] = resolved_via
        if stub_refs_merged:
            structured.setdefault("meta", {})["stub_refs_merged"] = stub_refs_merged
        res = ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
        entity_fp = file_paths.get(entity_row.get("file_id", -1))
        return _inject_banner(res, repo_name, file_path=entity_fp)

    @app.tool(
        title="Trace Path",
        output_schema=_tool_output_schema(TRACE_PATH_OUTPUT_SCHEMA),
        meta=_tool_meta("retrieval", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    async def trace_path(
        source_entity_id: str,
        target_entity_id: str,
        repo: str | None = None,
        max_depth: int = 5,
        relation_types: list[str] | None = None,
        symbol_roles: list[str] | None = None,
        confidence_threshold: float | None = None,
        relation_direction: str = "outgoing",
        response_format: str = "concise",
        include_metadata: bool = False,
        metadata_keys: list[str] | None = None,
        fields: list[str] | None = None,
        ctx: Context | None = None,
    ) -> ToolResult:
        """Find the shortest dependency path between two entities in the code graph using BFS.

        USE for multi-hop 'how does A reach B' or 'what is the call chain from
        A to B' — BFS over the pre-built graph with relation types at each hop.
        DO NOT USE grep to trace call chains, and do NOT use this for
        single-hop caller lookup (use get_entity) or name search (use
        search_entities first to resolve entity_ids). Returns the ordered path
        with depth and per-hop relation types.

        Traversal is default-deny: only whitelisted structural edge kinds are
        expanded (CALLS > INHERITS/IMPLEMENTS > IMPORTS > READS/WRITES >
        CONTAINS > other structural relations). Non-structural kinds —
        RATIONALE_FOR or any future annotation/inferred relation —
        are never traversed, even if they would shorten the path, and an
        explicit relation_types filter can only narrow the whitelist. Among
        equal-length paths, the one whose earliest hops use higher-priority
        edge kinds is returned; remaining ties resolve deterministically by
        entity_id ordering. meta.edge_priority reports the preference order,
        the edge kinds used, and any non-structural kinds excluded.

        Args:
            source_entity_id: Entity ID or display name of the starting point.
            target_entity_id: Entity ID or display name of the destination.
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            max_depth: Maximum BFS depth. Default: 5. Maximum: 20.
            relation_types: Filter to specific relation types (e.g. ['CALLS']).
            symbol_roles: Filter relationships by symbol role (e.g. ['Import']).
                Valid roles: Definition, Import, WriteAccess, ReadAccess, Generated, Declaration, Dynamic, Heuristic.
                Only edges matching ANY specified role are traversed (OR semantics).
            confidence_threshold: Only traverse edges with confidence >= threshold (0.0 to 1.0).
                Confidence tiers: 1.0 (directly extracted), 0.95 (exact match),
                0.90 (stdlib method), 0.85 (import map), 0.75 (parent chain),
                0.70 (scope qualified), 0.65 (receiver type), 0.0 (unresolved).
            relation_direction: Direction of edges to traverse during BFS.
                'outgoing' (default): follow edges where entity is the source (source→target).
                'incoming': follow edges where entity is the target (reverse BFS, target→source).
                'both': follow edges in either direction.
            response_format: 'concise' (default), 'detailed'.
            include_metadata: If True, include persisted entity metadata on path nodes. Default False.
            metadata_keys: Optional subset of metadata keys to include (with include_metadata=True).
            fields: Optional projection of path-node fields (e.g. ["id","name",
                "metadata.bsg.category"]); structural entity_id/relation_type/direction
                are always retained.
        """
        try:
            metadata_keys = validate_metadata_keys(metadata_keys)
            projection, eff_include_metadata, eff_metadata_keys = _resolve_field_projection(
                fields, include_metadata, metadata_keys
            )
        except (ValueError, MetadataFilterError) as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="metadata_keys must be a list of strings; fields must be valid node fields or metadata.<key>.")
        role_mask, validation_err = _validate_rel_filters(symbol_roles, confidence_threshold, relation_direction)
        if validation_err is not None:
            return validation_err
        try:
            repo_name, reader, resolved_via = _resolve_repo(repo, default_root)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = _artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error

        column_err = _check_rel_filter_columns(reader, role_mask, confidence_threshold)
        if column_err is not None:
            return column_err

        # T09/T15: normalize to uppercase to match stored relation_type values.
        non_traversable_types: list[str] = []
        if relation_types:
            relation_types = [rt.upper() for rt in relation_types]
            # T15: accept legacy inverse names by translating them to their
            # forward equivalents before the traversability check.
            relation_types = [
                inv.name if (inv := INVERSE_TO_FORWARD.get(rt)) else rt
                for rt in relation_types
            ]
            # T6 default-deny: an explicit filter can only narrow the
            # structural whitelist, never widen it — non-structural relations
            # (RATIONALE_FOR, future types) are not traversable.
            non_traversable_types = sorted(
                {rt for rt in relation_types if rt not in TRACE_TRAVERSABLE_RELATIONS}
            )
            relation_types = [
                rt for rt in relation_types if rt in TRACE_TRAVERSABLE_RELATIONS
            ]
            if not relation_types:
                return err(
                    f"None of the requested relation_types are traversable structural edges: "
                    f"{non_traversable_types}. trace_path only expands structural relations; "
                    "use graph_query(relation_types=...) for annotation/inferred edges.",
                    error_type=CLIENT_ERROR,
                    hint="Drop the non-structural types, or query them via graph_query.",
                )

        max_depth = min(max(max_depth, 1), 20)

        agent_table = reader.read_table("agent_views")
        for _field, _val in [("source", source_entity_id), ("target", target_entity_id)]:
            _mask = pc.equal(agent_table.column("entity_id"), _val)
            if agent_table.filter(_mask).num_rows > 0:
                continue
            resolved = _resolve_entity_id(_val, reader)
            if isinstance(resolved, list):
                if len(resolved) == 0:
                    return err(f"Entity not found: {_val}",
                                 error_type=CLIENT_ERROR, hint="Use search_entities to find the correct entity_id.")
                else:
                    candidates = "\n".join(
                        f"  - {c['name']} [{c['type']}] {c['file']} — `{c['entity_id']}`"
                        for c in resolved
                    )
                    return err(
                        f"Multiple entities named '{_val}' found. Use one of these entity_ids:\n{candidates}",
                        error_type=CLIENT_ERROR,
                        hint="Pass the exact entity_id from the list above.",
                    )
            else:
                if _field == "source":
                    source_entity_id = resolved
                else:
                    target_entity_id = resolved

        rels_table = reader.read_table("rels_views")
        if rels_table.num_rows == 0:
            return err("No relationships found in artifact.",
                         error_type=EXTERNAL_ERROR, hint="Run 'batho build' to populate the artifact with relationships.")

        # Apply filters via Arrow compute before materializing to Python,
        # avoiding full-table to_pylist() on large repos (ADR: prefer Arrow compute).
        filtered_table = rels_table

        if relation_types:
            # T15: also match legacy inverse type names so pre-T15 artifacts
            # respond to forward-type filters (e.g. CALLS matches CALLED_BY).
            forward_to_inverse = {f.name: legacy for legacy, f in INVERSE_TO_FORWARD.items()}
            match_names: list[str] = []
            for rt in relation_types:
                match_names.append(rt)
                legacy_name = forward_to_inverse.get(rt)
                if legacy_name:
                    match_names.append(legacy_name)
            masks = [pc.equal(filtered_table.column("relation_type"), rt) for rt in match_names]
            combined = masks[0]
            for m in masks[1:]:
                combined = pc.or_(combined, m)
            filtered_table = filtered_table.filter(combined)

        if role_mask is not None:
            roles_col = filtered_table.column("roles")
            filled = pc.fill_null(roles_col, 0)
            bit_mask = pc.bit_wise_and(filled, pa.scalar(role_mask, type=pa.int32()))
            filtered_table = filtered_table.filter(pc.not_equal(bit_mask, 0))

        if confidence_threshold is not None:
            conf_col = filtered_table.column("confidence")
            filled = pc.fill_null(conf_col, 1.0)
            filtered_table = filtered_table.filter(pc.greater_equal(filled, pa.scalar(confidence_threshold, type=pa.float32())))

        # T6 default-deny traversal: keep only whitelisted structural edge
        # kinds. Non-structural kinds present in the filtered set are counted
        # and reported in meta.edge_priority.excluded_edge_kinds.
        # MCP-01: DEPRECATED_RELATIONSHIP_TYPES stay in the mask so legacy
        # inverse rows (CALLED_BY, IMPORTED_BY, ...) survive to the T15
        # normalization below instead of being dropped pre-normalization.
        # Excluded-kind counting runs on normalized rows so a straggler
        # legacy name would still report under its forward equivalent.
        trav_mask = pc.is_in(
            filtered_table.column("relation_type"),
            value_set=pa.array(sorted(
                TRACE_TRAVERSABLE_RELATIONS | DEPRECATED_RELATIONSHIP_TYPES
            )),
        )
        excluded_kinds: dict[str, int] = {}
        excluded_table = filtered_table.filter(pc.invert(trav_mask))
        if excluded_table.num_rows:
            excluded_rows = normalize_legacy_rel_rows(
                excluded_table.to_pylist()
            )
            for row in excluded_rows:
                rt = row.get("relation_type") or ""
                excluded_kinds[rt] = excluded_kinds.get(rt, 0) + 1
        filtered_table = filtered_table.filter(trav_mask)

        all_rels = filtered_table.to_pylist()

        # T15: re-classify legacy inverse types (forward type + swapped
        # endpoints) so BFS direction semantics match fresh artifacts.
        all_rels = normalize_legacy_rel_rows(all_rels)

        # T20: rewire stub endpoints to their resolved definitions so BFS can
        # hop across files. A stub target like `unresolved:...::pkg.mod.symbol`
        # becomes the defining entity in pkg/module, turning cross-file refs
        # into traversable edges. Shared implementation with the display-side
        # tools (entity_resolution.redirect_endpoint).
        resolver = get_resolver(reader)
        redirect_cache: dict[str, str] = {}

        def _redirect(eid: str) -> str:
            return redirect_endpoint(resolver, eid, redirect_cache)

        # Normalize endpoint args through the same stub rewiring used for edge
        # endpoints: a caller may pass an `unresolved:` stub id (stub entities
        # persist as reference-site records), which must land on its resolved
        # definition for the BFS comparison below to match rewired hops.
        source_entity_id = _redirect(source_entity_id)
        target_entity_id = _redirect(target_entity_id)

        adjacency: dict[str, list[tuple[str, str, str]]] = {}
        # For 'both' direction, we need to track whether each hop is forward
        # (source→target) or reverse (target→source) for accurate rendering.
        # Each adjacency entry is (next_id, relation_type, direction) where
        # direction is "forward" or "reverse".
        for rel in all_rels:
            sid = _redirect(rel.get("source_id", ""))
            tid = _redirect(rel.get("target_id", ""))
            rt = rel.get("relation_type", "")
            if sid == tid:
                continue
            if relation_direction == "outgoing":
                adjacency.setdefault(sid, []).append((tid, rt, "forward"))
            elif relation_direction == "incoming":
                adjacency.setdefault(tid, []).append((sid, rt, "reverse"))
            else:
                adjacency.setdefault(sid, []).append((tid, rt, "forward"))
                adjacency.setdefault(tid, []).append((sid, rt, "reverse"))

        # T6: deterministic equal-length tie-break — neighbors are enqueued in
        # edge-priority order (CALLS > INHERITS/IMPLEMENTS > IMPORTS >
        # READS/WRITES > CONTAINS > other structural), then entity_id, so BFS
        # prefers semantic edges over structural detours and identical inputs
        # yield identical paths.
        for edges in adjacency.values():
            edges.sort(key=lambda e: (TRACE_EDGE_PRIORITY.get(e[1], 99), e[0]))

        if source_entity_id not in adjacency and source_entity_id != target_entity_id:
            _dir_label = {"outgoing": "outgoing", "incoming": "incoming", "both": "connected"}
            return err(
                f"Source entity not found or has no {_dir_label.get(relation_direction, 'outgoing')} edges: {source_entity_id}",
                error_type=CLIENT_ERROR,
                hint="Use search_entities to find the correct entity_id, or check if the entity exists via get_entity.",
            )

        from collections import deque
        # Each path entry is (entity_id, relation_type, direction) where
        # direction is "forward", "reverse", or "" for the starting node.
        queue: deque[list[tuple[str, str, str]]] = deque()
        visited: set[str] = {source_entity_id}
        queue.append([(source_entity_id, "", "")])

        path: list[tuple[str, str, str]] | None = None
        current_depth = 0
        while queue:
            current = queue.popleft()
            current_id = current[-1][0]
            current_depth = len(current) - 1
            if ctx and current_depth > 0 and current_depth % 5 == 0:
                await ctx.report_progress(current_depth, max_depth)
            if current_id == target_entity_id:
                path = current
                break
            if len(current) - 1 >= max_depth:
                continue
            for next_id, rt, direction in adjacency.get(current_id, []):
                if next_id not in visited:
                    visited.add(next_id)
                    queue.append(current + [(next_id, rt, direction)])

        if path is None:
            return err(f"No path found from {source_entity_id} to {target_entity_id} within depth {max_depth}.",
                         error_type=CLIENT_ERROR, retryable=True, hint="Try increasing max_depth, or verify both entity_ids using search_entities.")

        name_by_id: dict[str, str] = {}
        row_by_id: dict[str, dict] = {}
        if agent_table.num_rows > 0:
            for row in agent_table.to_pylist():
                rid = row.get("entity_id", "")
                name_by_id[rid] = row.get("name", "")
                row_by_id[rid] = row

        # Render path with per-hop direction indicators.
        # 'forward' (→) = source→target edge, 'reverse' (←) = target→source edge.
        lines: list[str] = ["## Path Trace"]
        for i, (eid, rt, direction) in enumerate(path):
            name = name_by_id.get(eid, eid)
            if i == 0:
                lines.append(f"  {name}")
            elif direction == "reverse":
                lines.append(f"  ← [{rt}] {name}")
            else:
                lines.append(f"  → [{rt}] {name}")
            if eff_include_metadata:
                meta_line = metadata_line_for_row(
                    row_by_id.get(eid, {}),
                    include_metadata=True,
                    metadata_keys=eff_metadata_keys,
                    max_metadata_value_chars=limits_obj.max_metadata_value_chars,
                )
                if meta_line:
                    lines.append(f"    {meta_line}")
        lines.append(f"\nDepth: {len(path) - 1} hops")

        trace_applied_filters: dict = {}
        if relation_types:
            trace_applied_filters["relation_types"] = relation_types
        if symbol_roles:
            trace_applied_filters["symbol_roles"] = symbol_roles
        if confidence_threshold is not None:
            trace_applied_filters["confidence_threshold"] = confidence_threshold
        if relation_direction != "outgoing":
            trace_applied_filters["relation_direction"] = relation_direction

        edge_priority_meta: dict[str, Any] = {
            "preference": sorted(
                TRACE_EDGE_PRIORITY, key=lambda k: (TRACE_EDGE_PRIORITY[k], k)
            ),
            "path_edge_kinds": [rt for _, rt, _ in path[1:]],
        }
        if excluded_kinds:
            edge_priority_meta["excluded_edge_kinds"] = excluded_kinds
        if non_traversable_types:
            edge_priority_meta["non_traversable_requested"] = non_traversable_types

        path_entries: list[dict[str, Any]] = []
        for i, (eid, rt, direction) in enumerate(path):
            entry: dict[str, Any] = {
                "entity_id": eid,
                "relation_type": rt,
                "name": name_by_id.get(eid, eid),
            }
            if i > 0 and direction:
                entry["direction"] = direction
            if eff_include_metadata:
                meta, truncated = project_metadata(
                    row_by_id.get(eid, {}).get("metadata_json"),
                    include_metadata=True,
                    metadata_keys=eff_metadata_keys,
                    max_metadata_value_chars=limits_obj.max_metadata_value_chars,
                )
                entry["metadata"] = meta
                if truncated:
                    entry["metadata_truncated"] = truncated
            path_entries.append(_project_path_entry(entry, projection))
        structured = {
            "path": path_entries,
            "depth": len(path) - 1,
            "meta": {
                "artifact_generation": _manifest_gen(reader),
                "edge_priority": edge_priority_meta,
                **({"applied_filters": trace_applied_filters} if trace_applied_filters else {}),
                "resolved_via": resolved_via,
            },
        }
        res = ToolResult(content=[TextContent(type="text", text="\n".join(lines))], structured_content=structured)
        return _inject_banner(res, repo_name)

    @app.tool(
        title="Get File Graph",
        output_schema=_tool_output_schema(FILE_GRAPH_OUTPUT_SCHEMA),
        meta=_tool_meta("retrieval", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def get_file_graph(
        file_path: str,
        repo: str | None = None,
        include_cross_file_refs: bool = True,
        response_format: str = "concise",
        max_tokens: int = 25000,
        include_metadata: bool = False,
        metadata_keys: list[str] | None = None,
        fields: list[str] | None = None,
    ) -> ToolResult:
        """Get all entities and relationships within a single file.

        USE instead of reading the whole file when you need its structure —
        all entities and relationships in one call, optionally with cross-file
        reference stubs. DO NOT USE read/grep for file structure, and do NOT
        use graph_query for single-file analysis (this is faster and more
        complete). Returns graph.nodes + graph.edges scoped to the file.

        Args:
            file_path: Path to the file (relative to repo root, forward slashes).
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            include_cross_file_refs: If True (default), includes stub entities from cross-file references.
            response_format: 'concise' (default), 'detailed'.
            max_tokens: Maximum tokens for content field. Default: 25000.
            include_metadata: If True, include persisted entity metadata (bsg.* keys, etc.)
                in node `metadata` fields. Default False (metadata: {}).
            metadata_keys: Optional subset of metadata keys to include (with include_metadata=True).
            fields: Optional projection of node fields (e.g. ["id","name","file",
                "metadata.bsg.category"]). Only requested node fields are emitted.
        """
        try:
            metadata_keys = validate_metadata_keys(metadata_keys)
            projection, eff_include_metadata, eff_metadata_keys = _resolve_field_projection(
                fields, include_metadata, metadata_keys
            )
        except (ValueError, MetadataFilterError) as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="metadata_keys must be a list of strings; fields must be valid node fields or metadata.<key>.")
        try:
            repo_name, reader, resolved_via = _resolve_repo(repo, default_root)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = _artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error

        norm_fp = _canonicalize_untrusted_path(str(file_path))
        fid = reader.file_id_for_path(norm_fp)
        if fid is None:
            return err(f"File not indexed: {norm_fp}",
                         error_type=CLIENT_ERROR, hint="Use graph_overview to see all indexed files.")

        file_artifacts = reader.get_file_artifacts_by_id(fid, include_storage=True)
        agent_rows = file_artifacts.get("agent_view", []) if file_artifacts else []
        rels_rows = file_artifacts.get("rels_view", []) if file_artifacts else []
        storage_rows = file_artifacts.get("storage_view", []) if file_artifacts else []
        # T15: re-classify legacy inverse types so output matches fresh artifacts.
        rels_rows = normalize_legacy_rel_rows(rels_rows)

        # T20-display: rewrite stub endpoints to their resolved definitions
        # for display (raw stub id preserved in metadata.stub_id), matching
        # trace_path / graph_query semantics.
        if rels_rows:
            fg_resolver = get_resolver(reader)
            fg_cache: dict[str, str] = {}
            for r in rels_rows:
                tid = r.get("target_id", "")
                if is_unresolved(tid):
                    new_tid = redirect_endpoint(fg_resolver, tid, fg_cache)
                    if new_tid != tid:
                        r["target_id"] = new_tid
                        try:
                            dmeta = json.loads(r.get("metadata_json") or "{}")
                        except (ValueError, TypeError):
                            dmeta = {}
                        dmeta["stub_id"] = tid
                        r["metadata_json"] = json.dumps(dmeta)

        if include_cross_file_refs and rels_rows:
            agent_table = reader.read_table("agent_views")
            if agent_table.num_rows > 0:
                known_ids = {r.get("entity_id", "") for r in agent_rows}
                cross_ids = set()
                for rel in rels_rows:
                    sid = rel.get("source_id", "")
                    tid = rel.get("target_id", "")
                    if sid and sid not in known_ids:
                        cross_ids.add(sid)
                    if tid and tid not in known_ids:
                        cross_ids.add(tid)
                if cross_ids:
                    mask = pc.is_in(agent_table.column("entity_id"), value_set=pa.array(list(cross_ids)))
                    matched = agent_table.filter(mask)
                    if matched.num_rows > 0:
                        agent_rows.extend(matched.to_pylist())

        file_paths = _file_paths_map(reader)
        gen = _manifest_gen(reader)

        # T21: file-level connectivity (both directions) via endpoint resolution.
        resolver = get_resolver(reader)
        outgoing_agg: dict[str, dict[str, int]] = {}
        incoming_agg: dict[str, dict[str, int]] = {}
        for rel, sf, tf in resolver.cross_file_edges():
            rt = rel.get("relation_type", "")
            if sf == fid:
                outgoing_agg.setdefault(resolver.path_for_file(tf) or f"file:{tf}", {}).setdefault(rt, 0)
                outgoing_agg[resolver.path_for_file(tf) or f"file:{tf}"][rt] += 1
            elif tf == fid:
                incoming_agg.setdefault(resolver.path_for_file(sf) or f"file:{sf}", {}).setdefault(rt, 0)
                incoming_agg[resolver.path_for_file(sf) or f"file:{sf}"][rt] += 1
        file_dependencies = {
            "outgoing": [
                {"file": fp, "relations": rels} for fp, rels in sorted(outgoing_agg.items())
            ],
            "incoming": [
                {"file": fp, "relations": rels} for fp, rels in sorted(incoming_agg.items())
            ],
        }

        markdown, structured = build_dual_output(
            agent_rows, rels_rows, file_paths,
            storage_rows=storage_rows if response_format == "detailed" else None,
            response_format=response_format, max_tokens=max_tokens,
            offset=0, limit=len(agent_rows),
            total_nodes=len(agent_rows), total_edges=len(rels_rows),
            artifact_generation=gen,
            resolver=resolver,
            include_metadata=eff_include_metadata,
            metadata_keys=eff_metadata_keys,
            max_metadata_value_chars=limits_obj.max_metadata_value_chars,
            projection=projection,
        )
        structured.setdefault("meta", {})["resolved_via"] = resolved_via
        structured["file_dependencies"] = file_dependencies
        res = ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
        return _inject_banner(res, repo_name, file_path=norm_fp)

    @app.tool(
        title="File Connectivity",
        output_schema=_tool_output_schema(FILE_CONNECTIVITY_OUTPUT_SCHEMA),
        meta=_tool_meta("retrieval", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def file_connectivity(
        file_path: str,
        repo: str | None = None,
        direction: str = "both",
        include_external: bool = False,
        min_confidence: float | None = None,
        response_format: str = "concise",
        max_tokens: int = 25000,
    ) -> ToolResult:
        """Get file-level connectivity: which files this file depends on and which files depend on it.

        USE instead of reading imports — cross-file references are resolved to
        their defining files and aggregated per file with relation-type counts
        and confidence. Ideal for dependency-graph UIs and impact analysis
        ("who breaks if I change this file?"). DO NOT USE for entity-level
        callers (use get_entity) or intra-file structure (use get_file_graph).
        Returns depends_on / depended_on_by cell lists with direction-aware
        `via` symbol names, plus external stdlib/unresolved stats.

        Args:
            file_path: Path to the file (relative to repo root, forward slashes).
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            direction: 'outgoing' (files this file depends on), 'incoming'
                (files that depend on it), or 'both' (default).
            include_external: If True, includes stdlib/external references. Default: False.
            min_confidence: Only include edges with confidence >= this value (0.0-1.0).
            response_format: 'concise' (default), 'detailed'.
            max_tokens: Maximum tokens for content field. Default: 25000.
        """
        _role_mask, validation_err = _validate_rel_filters(None, min_confidence, direction)
        if validation_err is not None:
            return validation_err
        try:
            repo_name, reader, resolved_via = _resolve_repo(repo, default_root)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = _artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error

        norm_fp = _canonicalize_untrusted_path(str(file_path))
        fid = reader.file_id_for_path(norm_fp)
        if fid is None:
            return err(f"File not indexed: {norm_fp}",
                         error_type=CLIENT_ERROR, hint="Use graph_overview to see all indexed files.")

        resolver = get_resolver(reader)
        gen = _manifest_gen(reader)

        outgoing_rows = [(rel, sf, tf) for rel, sf, tf in resolver.cross_file_edges() if sf == fid]
        incoming_rows = [(rel, sf, tf) for rel, sf, tf in resolver.cross_file_edges() if tf == fid]
        if direction == "outgoing":
            incoming_rows = []
        elif direction == "incoming":
            outgoing_rows = []

        def _aggregate(rows: list[tuple[dict, int, int]]) -> list[dict]:
            buckets: dict[str, dict[str, dict]] = {}
            for rel, sf, tf in rows:
                conf = rel.get("confidence")
                if min_confidence is not None and (conf if conf is not None else 1.0) < min_confidence:
                    continue
                other_fid = tf if sf == fid else sf
                other_fp = resolver.path_for_file(other_fid) or f"file:{other_fid}"
                rt = rel.get("relation_type", "")
                cell = buckets.setdefault(other_fp, {}).setdefault(
                    rt, {"count": 0, "max_confidence": 0.0, "via": []},
                )
                cell["count"] += 1
                cell["max_confidence"] = max(cell["max_confidence"], conf if conf is not None else 1.0)
                # Direction-aware via naming: outgoing rows name the referenced
                # (remote) symbol; incoming rows name the referencing (caller)
                # symbol — "other.py depends on us via their_caller".
                via_eid = rel.get("target_id", "") if sf == fid else rel.get("source_id", "")
                via_name = resolver.name_for(via_eid)
                if via_name and via_name not in cell["via"]:
                    cell["via"].append(via_name)
            return [
                {
                    "file": fp,
                    "relations": {
                        rt: {
                            "count": cell["count"],
                            "max_confidence": round(cell["max_confidence"], 3),
                            "via": cell["via"],
                        }
                        for rt, cell in sorted(rels.items())
                    },
                }
                for fp, rels in sorted(buckets.items())
            ]

        depends_on = _aggregate(outgoing_rows)
        depended_on_by = _aggregate(incoming_rows)

        external: dict = {"stdlib": [], "packages": [], "unresolved_count": 0}
        file_rels = reader.get_file_artifacts_by_id(fid).get("rels_view", [])
        for rel in file_rels:
            if rel.get("relation_type") == "CONTAINS":
                continue
            tgt = resolver.resolve(rel.get("target_id", ""))
            if tgt.kind == KIND_EXTERNAL_STDLIB:
                # Parse the stdlib root via the resolver's stub_fqn (single
                # choke point for stub-ID parsing) so dot-normalized Rust
                # scoped refs (unresolved:scope::std.io.Write) report "std"
                # instead of the bare last segment. Resolved stdlib ids
                # (batho stdlib <lang> <ns> <mod>) yield the module name.
                root = external_ref_root(rel["target_id"])
                if root:
                    external["stdlib"].append(root)
            elif tgt.kind == KIND_EXTERNAL_PACKAGE:
                root = external_ref_root(rel["target_id"])
                if root:
                    external["packages"].append(root)
            elif tgt.kind == KIND_EXTERNAL_UNRESOLVED:
                external["unresolved_count"] += 1
        external["stdlib"] = sorted(set(external["stdlib"]))
        external["packages"] = sorted(set(external["packages"]))

        stats = {
            "outgoing_files": len(depends_on),
            "incoming_files": len(depended_on_by),
            "unresolved_stubs": external["unresolved_count"],
            "artifact_generation": gen,
        }

        markdown = format_file_connectivity(
            norm_fp, depends_on, depended_on_by,
            external=external if include_external else None,
            stats=stats,
        )
        truncated_md, was_truncated = truncate_to_budget(markdown, max_tokens)
        if was_truncated:
            truncated_md += f"\n\n---\nTruncated to fit {max_tokens} token budget."

        structured = {
            "file": norm_fp,
            "depends_on": depends_on,
            "depended_on_by": depended_on_by,
            "external": external,
            "stats": stats,
            "meta": build_meta(
                total_nodes=stats["outgoing_files"] + stats["incoming_files"],
                total_edges=stats["outgoing_files"] + stats["incoming_files"],
                returned_nodes=len(depends_on) + len(depended_on_by),
                returned_edges=len(depends_on) + len(depended_on_by),
                offset=0, limit=len(depends_on) + len(depended_on_by),
                truncated=was_truncated, generation=gen,
                tokens_used=estimate_tokens(truncated_md), token_budget=max_tokens,
            ),
        }
        structured["meta"]["resolved_via"] = resolved_via
        res = ToolResult(content=[TextContent(type="text", text=truncated_md)], structured_content=structured)
        return _inject_banner(res, repo_name, file_path=norm_fp)

    @app.tool(
        title="Search Entities",
        output_schema=_tool_output_schema(SEARCH_ENTITIES_OUTPUT_SCHEMA),
        meta=_tool_meta("retrieval", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def search_entities(
        query: str,
        repo: str | None = None,
        entity_types: list[str] | None = None,
        entity_categories: list[str] | None = None,
        symbol_roles: list[str] | None = None,
        limit: int = 25,
        response_format: str = "concise",
        include_unresolved: bool = False,
        include_quarantined: bool = False,
        include_metadata: bool = False,
        metadata_keys: list[str] | None = None,
        metadata_filters: list[dict[str, Any]] | None = None,
        fields: list[str] | None = None,
    ) -> ToolResult:
        """Search for entities by name using substring regex match.

        USE instead of grep when searching a symbol by name — faster and
        returns structured results with entity_ids (in backticks) ready for
        get_entity or trace_path. DO NOT USE for exact-string search in file
        bodies (that is grep's job), and do NOT use graph_query for name
        search (this is optimized for name matching). Returns matching
        entities with type and file:line locations.

        Results are ranked by a deterministic scorer (search_ranking.py):
        exact > prefix > substring (+100/60/30); regex-only hits (queries
        containing regex metacharacters that matched via Arrow RE2) score as
        substring (+30) — a defensive +10 floor exists for callers bypassing
        Arrow matching but is unreachable through this tool; kind boost
        CLASS/METHOD/FUNCTION/INTERFACE +40, MODULE +30,
        COMMENT_BLOCK −40, EXTERNAL_SYMBOL −25; exported +15; query appearing
        in fqn or a file-path segment +20; query using a separator native to
        the hit's language +5. Ties break by start_line, file, entity_id —
        identical queries always return identical order. Ranking reorders
        only; recall is unchanged.

        Args:
            query: Substring or regex pattern to match entity names.
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            entity_types: Filter to specific types (e.g. ['FUNCTION', 'CLASS']).
            entity_categories: Filter by entity category (expands to member types).
                Valid categories: 'code', 'external', 'infrastructure', 'markup', 'structural'.
                Case-insensitive. Combines with entity_types using OR semantics.
                Example: entity_categories=['code'] filters to all code symbol types.
            symbol_roles: Filter to entities that participate in relationships with
                the specified symbol roles (e.g. ['WriteAccess']).
                Valid roles: Definition, Import, WriteAccess, ReadAccess, Generated, Declaration, Dynamic, Heuristic.
            limit: Maximum results. Default: 25.
            response_format: 'concise' (default), 'detailed'.
            include_unresolved: If True, also return unresolved reference stubs
                (`unresolved:` entities — failed cross-file resolutions). Default False:
                stubs are quarantined so real definitions rank first.
            include_quarantined: If True, also return plugin-flagged entities
                (metadata bsg.noise / bsg.quarantined). Default False:
                flagged entities are suppressed so real code ranks first.
            include_metadata: If True, include persisted entity metadata (bsg.* keys, etc.)
                in each result's `metadata` field. Default False (no metadata key).
            metadata_keys: Optional subset of metadata keys to include (with include_metadata=True).
            metadata_filters: Optional list of {key, op, value} predicates over
                persisted entity metadata (agent_views.metadata_json). ops:
                eq | neq | exists | missing | in | not_in | contains |
                contains_any | contains_all. Filters are ANDed and applied
                before ranking/limit and total_matches.
            fields: Optional projection of result node fields (e.g. ["id","name",
                "metadata.bsg.category"]). Only requested node fields are emitted
                (score remains alongside the projected node).
        """
        try:
            metadata_keys = validate_metadata_keys(metadata_keys)
            metadata_filters = validate_metadata_filters(
                metadata_filters, max_filters=limits_obj.max_filter_list
            )
            projection, eff_include_metadata, eff_metadata_keys = _resolve_field_projection(
                fields, include_metadata, metadata_keys
            )
        except (ValueError, MetadataFilterError) as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Check metadata_keys/metadata_filters/fields format; allowed ops: eq, neq, exists, missing, in, not_in, contains, contains_any, contains_all; allowed fields: id, type, name, file, start_line, end_line, signature, is_exported, fqn, parent_id, start_byte, end_byte, metadata, metadata_truncated or metadata.<key>.")
        role_mask, validation_err = _validate_rel_filters(symbol_roles, None, "both")
        if validation_err is not None:
            return validation_err
        merged_types, cat_err = _expand_entity_categories(entity_categories, entity_types)
        if cat_err is not None:
            return cat_err
        try:
            repo_name, reader, resolved_via = _resolve_repo(repo, default_root)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = _artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error

        column_err = _check_rel_filter_columns(reader, role_mask, None)
        if column_err is not None:
            return column_err

        agent_table = reader.read_table("agent_views")
        if agent_table.num_rows == 0:
            return err("No entities found in artifact.",
                         error_type=EXTERNAL_ERROR, hint="Run 'batho build' to populate the artifact with entities.")

        if len(query) > 200:
            return err("query too long (max 200 chars).",
                         error_type=CLIENT_ERROR, hint="Use a shorter search query.")
        try:
            mask = pc.match_substring_regex(agent_table.column("name"), query)
        except Exception:
            mask = pc.match_substring(agent_table.column("name"), query)
        table = agent_table.filter(mask)

        # Type/role filters run BEFORE the quarantine masks so the suppressed
        # counts equal what include_*=true would actually return under the
        # caller's filters — counting pre-filter rows would overreport
        # (a stub excluded by entity_types isn't "suppressed", it's filtered).
        if merged_types:
            masks = [pc.equal(table.column("entity_type"), et) for et in merged_types]
            combined = masks[0]
            for m in masks[1:]:
                combined = pc.or_(combined, m)
            table = table.filter(combined)

        if role_mask is not None:
            rels_table = reader.read_table("rels_views")
            if rels_table.num_rows > 0:
                roles_col = rels_table.column("roles")
                filled = pc.fill_null(roles_col, 0)
                bit_mask = pc.bit_wise_and(filled, pa.scalar(role_mask, type=pa.int32()))
                filtered = rels_table.filter(pc.not_equal(bit_mask, 0))
                if filtered.num_rows > 0:
                    all_ids = pa.concat_arrays([
                        filtered.column("source_id").combine_chunks(),
                        filtered.column("target_id").combine_chunks(),
                    ])
                    ids = pc.unique(all_ids)
                    if ids.length > 0:
                        table = table.filter(pc.is_in(table.column("entity_id"), value_set=ids))
                    else:
                        table = table.slice(0, 0)
                else:
                    table = table.slice(0, 0)

        # T2-quarantine: hide `unresolved:` reference stubs by default so real
        # definitions rank first. Suppressed count is reported in meta for
        # transparency (ghost data still exists in storage — recall is kept).
        unresolved_suppressed = 0
        if not include_unresolved:
            stub_mask = pc.starts_with(table.column("entity_id"), "unresolved:")
            # Aggregate instead of filter().num_rows — no table materialized
            # just to count (pc.sum of an empty mask is null -> 0).
            unresolved_suppressed = pc.sum(pc.cast(stub_mask, pa.int64())).as_py() or 0
            if unresolved_suppressed:
                table = table.filter(pc.invert(stub_mask))

        # T3-quarantine: plugin-flagged entities (metadata bsg.noise /
        # bsg.quarantined) suppressed by default, reported for transparency.
        quarantined_suppressed = 0
        if not include_quarantined:
            quarantined_ids = _quarantined_entity_ids(table)
            quarantined_suppressed = len(quarantined_ids)
            if quarantined_ids:
                table = table.filter(
                    pc.invert(
                        pc.is_in(
                            table.column("entity_id"),
                            value_set=pa.array(list(quarantined_ids)),
                        )
                    )
                )

        if metadata_filters:
            table = _filter_table_by_metadata(table, metadata_filters)

        total = table.num_rows

        file_paths = _file_paths_map(reader)
        gen = _manifest_gen(reader)

        # T8: deterministic kind-aware ranking — reorders only, recall
        # unchanged. Full match set is scored before the limit slice so
        # pagination keeps score order.
        ranked = rank_hits(table.to_pylist(), query, file_paths)
        rows = [r for r, _ in ranked[:limit]]
        score_by_id = {r.get("entity_id", ""): s for r, s in ranked[:limit]}

        lines: list[str] = [f"## Search Results ({total} matches, showing {len(rows)})"]
        for row in rows:
            name = row.get("name", "")
            etype = row.get("entity_type", "")
            eid = row.get("entity_id", "")
            fp = file_paths.get(row.get("file_id", -1), "")
            lr = ""
            sl = row.get("start_line")
            el = row.get("end_line")
            if sl:
                lr = f"L{sl}" if not el or el == sl else f"L{sl}-{el}"
            lines.append(f"- {name} [{etype}] {fp}:{lr} — `{eid}`")
            if eff_include_metadata:
                meta_line = metadata_line_for_row(
                    row,
                    include_metadata=True,
                    metadata_keys=eff_metadata_keys,
                    max_metadata_value_chars=limits_obj.max_metadata_value_chars,
                )
                if meta_line:
                    lines.append(f"  {meta_line}")
        if unresolved_suppressed:
            lines.append(
                f"- … {unresolved_suppressed} unresolved reference(s) suppressed "
                f"(include_unresolved=true to show)"
            )
        if quarantined_suppressed:
            lines.append(
                f"- … {quarantined_suppressed} quarantined entitie(s) suppressed "
                f"(include_quarantined=true to show)"
            )

        # T04/T07: report the filters actually applied, mirroring graph_query
        # (which nests applied_filters under meta via build_dual_output).
        applied_filters: dict = {}
        if symbol_roles:
            applied_filters["symbol_roles"] = symbol_roles
        if merged_types:
            applied_filters["entity_types"] = merged_types
        if entity_categories:
            applied_filters["entity_categories"] = entity_categories
        if include_unresolved:
            applied_filters["include_unresolved"] = True
        if include_quarantined:
            applied_filters["include_quarantined"] = True
        if metadata_filters:
            applied_filters["metadata_filters"] = metadata_filters

        structured = {
            "results": [
                {
                    **project_node(
                        build_node_dict_simple(
                            r, file_paths,
                            include_metadata=eff_include_metadata,
                            metadata_keys=eff_metadata_keys,
                            max_metadata_value_chars=limits_obj.max_metadata_value_chars,
                        ),
                        projection,
                    ),
                    "score": score_by_id.get(r.get("entity_id", ""), 0),
                }
                for r in rows
            ],
            "meta": {
                "total_matches": total,
                "returned": len(rows),
                "artifact_generation": gen,
                "pagination": _pagination_block(
                    limit=limit, offset=0, total=total, returned=len(rows)
                ),
            },
        }
        if unresolved_suppressed:
            structured["meta"]["unresolved_suppressed"] = unresolved_suppressed
        if quarantined_suppressed:
            structured["meta"]["quarantined_suppressed"] = quarantined_suppressed
        if applied_filters:
            structured["meta"]["applied_filters"] = applied_filters
        res = ToolResult(content=[TextContent(type="text", text="\n".join(lines))], structured_content=structured)
        return _inject_banner(res, repo_name)

    # -------------------------------------------------------------------
    # Refinement-loop tools (SPEC: docs-local/tasks/task-11, task-12)
    # -------------------------------------------------------------------

    @app.tool(
        title="Get Communities",
        output_schema=_tool_output_schema(GET_COMMUNITIES_OUTPUT_SCHEMA),
        meta=_tool_meta("refinement", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def get_communities(
        repo: str | None = None,
        detail: str = "summary",
        community_ids: list[int] | None = None,
        include_absorbed: bool = False,
        max_tokens: int = 25000,
    ) -> ToolResult:
        """Get the community bundle for a repo: summary rows, evidence cards, merge/split candidates, or full member lists.

        USE in refinement Phase 5: detail="summary" for the partition overview
        + bundle hash + config echo; detail="cards" for the per-community
        evidence cards (with member_digest anchors) that labelling and merge
        adjudication read; detail="candidates" for the grey-band/oversized/
        tiny worklist; detail="members" (with community_ids) for the exact
        member entity ids that split partitions must cover. DO NOT USE for
        single-entity lookup (use get_entity) or refinement-loop state (use
        refine_report). Returns typed sections; member lists and card sets
        are token-capped with an explicit truncated flag.

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            detail: Which view: 'summary' (default), 'cards', 'candidates', or 'members'.
            community_ids: Optional community-id filter (cards/members). REQUIRED for detail='members'.
            include_absorbed: Include communities absorbed by merges (default False — live rows only).
            max_tokens: Maximum tokens for the content field. Default: 25000.
        """
        allowed_details = ("summary", "cards", "candidates", "members")
        if detail not in allowed_details:
            return err(
                f"Unknown detail '{detail}'.",
                error_type=CLIENT_ERROR,
                hint=f"Allowed details: {list(allowed_details)}.",
            )
        try:
            repo_name, reader, resolved_via = _resolve_repo(repo, default_root)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = _artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error
        entry = registry.get(repo_name) if registry else None
        if entry:
            artifact_err = _check_artifact_for_repo(entry)
            if artifact_err:
                return err(artifact_err, error_type=EXTERNAL_ERROR, hint="Run 'batho build' first to create the artifact.")
        root = Path(entry.path).resolve() if entry else Path(repo_name)

        table = reader.read_table("communities")
        if table.num_rows == 0:
            return err("No communities found in the artifact.",
                         error_type=EXTERNAL_ERROR, hint="Run 'batho build --root <path>' first — communities are detected at build time.")
        rows = table.to_pylist()
        if not include_absorbed:
            rows = [r for r in rows if r.get("absorbed_into") is None]
        rows.sort(key=lambda r: (-int(r.get("entity_count") or 0), int(r.get("community_id") or 0)))
        by_id = {int(r["community_id"]): r for r in rows}

        if community_ids:
            unknown = [cid for cid in community_ids if int(cid) not in by_id]
            if unknown:
                return err(
                    f"Unknown community ids: {unknown}.",
                    error_type=CLIENT_ERROR,
                    hint=f"Valid ids are 0..{max(by_id)} (live rows; pass include_absorbed=true for absorbed ones).",
                )

        from batho.modules.graph.community_decisions import compute_member_digest

        def _parent_label(r: dict[str, Any]) -> str | None:
            pid = r.get("parent_id")
            if pid is None:
                return None
            parent = by_id.get(int(pid)) or {}
            return parent.get("llm_label") or parent.get("heuristic_label")

        def _dominant_dirs(r: dict[str, Any], top: int = 3) -> list[str]:
            counts: dict[str, int] = {}
            for fp in r.get("file_paths") or []:
                d = str(fp).replace("\\", "/").rsplit("/", 1)[0]
                # Repo-relative: strip the checkout prefix when present.
                if d.startswith(str(root)):
                    d = d[len(str(root)):] or "/"
                counts[d] = counts.get(d, 0) + 1
            return [d for d, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:top]]

        def _bundle_file(name: str) -> list[dict[str, Any]] | None:
            path = review_dir(root) / name
            if not path.is_file():
                return None
            out = []
            try:
                for line in path.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line:
                        out.append(json.loads(line))
            except (OSError, ValueError):
                return None
            return out or None

        meta_block = {
            "repo": repo_name,
            "resolved_via": resolved_via,
            "total_live": len(rows),
            "detail": detail,
        }

        def _tok_guard(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
            budget = max(1000, max_tokens)
            kept: list[dict[str, Any]] = []
            used = 0
            for item in items:
                cost = estimate_tokens(json.dumps(item, default=str))
                if kept and used + cost > budget:
                    return kept, True
                kept.append(item)
                used += cost
            return kept, False

        if detail == "summary":
            bundle_cards = _bundle_file("communities.jsonl")
            digest_by_id = {int(c["community_id"]): c.get("member_digest") for c in bundle_cards} if bundle_cards else {}
            summary_rows = []
            for r in rows:
                cid = int(r["community_id"])
                digest = digest_by_id.get(cid)
                if digest is None:
                    digest = compute_member_digest(r.get("member_entity_ids") or [])
                summary_rows.append({
                    "community_id": cid,
                    "label": r.get("llm_label") or r.get("heuristic_label") or r.get("name"),
                    "level": r.get("level"),
                    "parent": _parent_label(r),
                    "entity_count": int(r.get("entity_count") or 0),
                    "file_count": int(r.get("file_count") or 0),
                    "dominant_dirs": _dominant_dirs(r),
                    "member_digest": digest,
                })
            candidate_files = _bundle_file("candidates.jsonl")
            candidate_counts: dict[str, int] = {}
            for c in candidate_files or []:
                kind = str(c.get("kind", "?"))
                candidate_counts[kind] = candidate_counts.get(kind, 0) + 1
            config_echo = {}
            try:
                from batho.core.config.loader import get_config_with_root
                cd = (get_config_with_root(root).get("community_detection") or {})
                if hasattr(cd, "model_dump"):
                    cd = cd.model_dump()
                config_echo = {
                    "algorithm": cd.get("algorithm"),
                    "seed": cd.get("seed"),
                    "max_cluster_size": cd.get("max_cluster_size"),
                    "min_community_entities": cd.get("min_community_entities"),
                    "domain_grouping": cd.get("domain_grouping"),
                }
            except Exception:
                config_echo = {}
            runs = reader.get_all_runs()
            bundle_hash = None
            if runs:
                cr_row = reader.get_run_artifacts(runs[-1].get("run_uuid") or "") or {}
                try:
                    cr_raw = cr_row.get("community_review_json")
                    cr = json.loads(cr_raw) if cr_raw else None
                except (ValueError, TypeError):
                    cr = None
                bundle_hash = (cr or {}).get("bundle_hash")
            if not bundle_hash:
                # Watcher/apply runs may not carry the community payload —
                # fall back to the review bundle's stats.json (regenerated at
                # every lifecycle command).
                stats_path = review_dir(root) / "stats.json"
                if stats_path.is_file():
                    try:
                        stats = json.loads(stats_path.read_text(encoding="utf-8"))
                        bundle_hash = stats.get("bundle_hash")
                    except (OSError, ValueError):
                        bundle_hash = None
            structured = {
                "communities": summary_rows,
                "total": len(summary_rows),
                "bundle_hash": bundle_hash,
                "config": config_echo,
                "candidate_counts": candidate_counts,
                "candidates_available": candidate_files is not None,
                "meta": {
                    **meta_block,
                    "section": "summary",
                    "pagination": _pagination_block(
                        limit=len(summary_rows),
                        offset=0,
                        total=len(summary_rows),
                        returned=len(summary_rows),
                    ),
                },
            }
            lines = [f"## Communities — {repo_name}", ""]
            for r in summary_rows[:12]:
                lines.append(f"- #{r['community_id']} {r['label']} — {r['entity_count']} entities / {r['file_count']} files (L{r['level']})")
            if len(summary_rows) > 12:
                lines.append(f"- … {len(summary_rows) - 12} more (structured payload carries all)")
            lines.append(f"- bundle: `{bundle_hash or '—'}` · candidates: {candidate_counts or 'none'}")
            res = ToolResult(content=[TextContent(type="text", text="\n".join(lines))], structured_content=structured)
            return _inject_banner(res, repo_name)

        if detail == "cards":
            bundle_cards = _bundle_file("communities.jsonl")
            if bundle_cards is not None:
                wanted = set(int(c) for c in community_ids) if community_ids else None
                selected = [c for c in bundle_cards if wanted is None or int(c.get("community_id", -1)) in wanted]
            else:
                selected = []
                for r in rows:
                    cid = int(r["community_id"])
                    if community_ids and cid not in set(community_ids):
                        continue
                    selected.append({
                        "community_id": cid,
                        "heuristic_label": r.get("heuristic_label"),
                        "level": r.get("level"),
                        "parent_label": _parent_label(r),
                        "entity_count": int(r.get("entity_count") or 0),
                        "file_count": int(r.get("file_count") or 0),
                        "dominant_dirs": _dominant_dirs(r, top=6),
                        "file_names": [str(fp).rsplit("/", 1)[-1] for fp in (r.get("file_paths") or [])[:10]],
                        "top_entities": [{"name": n, "type": None} for n in (r.get("top_entities") or [])[:12]],
                        "edge_profile": None,
                        "member_digest": compute_member_digest(r.get("member_entity_ids") or []),
                        "derived": True,
                    })
            matched_total = len(selected)
            selected, truncated = _tok_guard(selected)
            structured = {
                "cards": selected,
                "total": matched_total,
                "truncated": truncated,
                "meta": {
                    **meta_block,
                    "section": "cards",
                    "pagination": _pagination_block(
                        limit=len(selected) if truncated else matched_total,
                        offset=0,
                        total=matched_total,
                        returned=len(selected),
                    ),
                },
            }
            res = ToolResult(content=[TextContent(type="text", text=f"## Community cards — {len(selected)} (truncated: {truncated})")], structured_content=structured)
            return _inject_banner(res, repo_name)

        if detail == "candidates":
            candidate_files = _bundle_file("candidates.jsonl")
            candidate_count = len(candidate_files or [])
            structured = {
                "candidates": candidate_files or [],
                "total": candidate_count,
                "candidates_available": candidate_files is not None,
                "meta": {
                    **meta_block,
                    "section": "candidates",
                    "pagination": _pagination_block(
                        limit=candidate_count,
                        offset=0,
                        total=candidate_count,
                        returned=candidate_count,
                    ),
                },
            }
            note = "" if candidate_files is not None else "\n\nReview bundle not found — run a lifecycle command (build/patch/apply) to regenerate."
            res = ToolResult(
                content=[TextContent(type="text", text=f"## Community candidates — {len(candidate_files or [])}{note}")],
                structured_content=structured,
            )
            return _inject_banner(res, repo_name)

        # detail == "members"
        if not community_ids:
            return err("detail='members' requires community_ids.",
                         error_type=CLIENT_ERROR,
                         hint="Pass the community ids to partition (never request all members at once).")
        member_rows = []
        truncated = False
        budget = max(1000, max_tokens)
        used = 0
        requested_ids = sorted(set(int(c) for c in community_ids))
        for cid in requested_ids:
            ids = list(by_id[cid].get("member_entity_ids") or [])
            item = {"community_id": cid, "member_count": len(ids), "member_ids": ids}
            cost = estimate_tokens(json.dumps(item, default=str))
            if member_rows and used + cost > budget:
                truncated = True
                break
            member_rows.append(item)
            used += cost
        member_total = len(requested_ids)
        structured = {
            "members": member_rows,
            "total": member_total,
            "truncated": truncated,
            "meta": {
                **meta_block,
                "section": "members",
                "pagination": _pagination_block(
                    limit=len(member_rows) if truncated else member_total,
                    offset=0,
                    total=member_total,
                    returned=len(member_rows),
                ),
            },
        }
        hint = "Narrow community_ids to fit the token budget." if truncated else None
        res = ToolResult(content=[TextContent(type="text", text=f"## Community members — {len(member_rows)} communities (truncated: {truncated})")], structured_content=structured)
        if hint:
            if isinstance(res.structured_content, dict):
                res.structured_content.setdefault("meta", {})["hint"] = hint
        return _inject_banner(res, repo_name)

    @app.tool(
        title="Profile Entities",
        output_schema=_tool_output_schema(PROFILE_ENTITIES_OUTPUT_SCHEMA),
        meta=_tool_meta("refinement", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def profile_entities(
        repo: str | None = None,
        entity_types: list[str] | None = None,
        file_patterns: list[str] | None = None,
        name_globs: list[str] | None = None,
        metadata_filters: list[dict[str, Any]] | None = None,
        group_by: str | list[str] = "name",
        top_n: int = 30,
        include_quarantined: bool = False,
        preset: str | None = None,
        samples: int = 0,
        sample_metadata_keys: list[str] | None = None,
    ) -> ToolResult:
        """Analyze entity populations with engine-owned filter semantics: counts grouped by name, name suffix, directory, type, or metadata key — or a decision preset that returns the standard tables in one call.

        USE a preset first for refinement profiling: stub_disposition (the
        unresolved-stub decision tables: pending by name/dir/state +
        first-party collision check), domain_coverage (missing bsg.domain by
        top dir/parent dir/type — sized for file-pattern rules),
        noise_paths (unquarantined noise-path entities by dir/type, patterns
        built from the engine's own noise definition), category_coverage
        (missing bsg.category by dir/type). USE raw parameters for ad-hoc
        profiling: entity_types=["EXTERNAL_SYMBOL"] + metadata_filters=
        [{key: "stub_resolution_state", op: "eq", value: "pending"}] grouped
        by name_last_segment, coverage masses (metadata_filters=[{key:
        "bsg.category", op: "missing"}] grouped by dir), collision checks
        (name_globs + group_by name). group_by accepts a LIST of up to 6
        keys — one shared walk, one section per key. Quarantined entities
        are excluded by default (include_quarantined to opt in). DO NOT USE
        for raw row access, single-entity lookup (get_entity), or graph
        traversal (graph_query); DO NOT combine preset with raw filter
        parameters. Returns {total_matched, groups: [{value, count}]} for a
        single group_by, or {sections: [{group_by, total_matched, groups}]}
        for presets and multi-group_by — sorted deterministically, capped
        by top_n. Note: metadata keys that are not persisted extraction keys
        match at query time but may not survive apply-time re-derivation —
        prefer bsg.* and stub_resolution_state.

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            entity_types: Filter to entity types (e.g. ["EXTERNAL_SYMBOL"]).
            file_patterns: Glob filters on the repo-relative file path (e.g. "batho/install/**").
            name_globs: Glob filters on the entity name, case-insensitive, with ** directory-style variants (e.g. "*.mkdir").
            metadata_filters: List of {key, op, value} predicates over entity metadata. op: eq | neq | exists | missing | in | not_in | contains | contains_any | contains_all. eq is fail-closed on a missing key; missing matches key absence; contains/contains_any/contains_all are list-aware (and substring for strings).
            group_by: Grouping key or list of up to 6 keys: name | name_last_segment | dir (top-level) | parent_dir | type | file | metadata:<key>.
            top_n: Maximum groups returned per section (default 30).
            include_quarantined: Include bsg.noise/bsg.quarantined entities (default excluded).
            preset: Decision preset returning the standard tables in one call: stub_disposition | domain_coverage | noise_paths | category_coverage. Mutually exclusive with the raw filter parameters.
            samples: Attach up to N deterministic sample entity rows to each returned group (0..25; default 0 = no samples). Samples are the first N entities by ascending entity_id within each group.
            sample_metadata_keys: Optional metadata keys to include in each sample row's `metadata` object (only used when samples > 0).
        """
        if isinstance(samples, bool) or not isinstance(samples, int) or samples < 0 or samples > 25:
            return err("samples must be an integer between 0 and 25.",
                        error_type=CLIENT_ERROR,
                        hint="Use samples=3 (default 0 = no samples).")
        try:
            sample_metadata_keys = validate_metadata_keys(sample_metadata_keys)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="sample_metadata_keys must be a list of strings.")
        valid_groups = ("name", "name_last_segment", "dir", "parent_dir", "type", "file")

        def _bad_group_key(k: Any) -> bool:
            return not isinstance(k, str) or (
                not k.startswith("metadata:") and k not in valid_groups
            )

        group_keys: list[str]
        if isinstance(group_by, list):
            if not group_by or len(group_by) > 6:
                return err(
                    "group_by list must contain 1-6 keys.",
                    error_type=CLIENT_ERROR,
                    hint=f"Allowed keys: {list(valid_groups)} or 'metadata:<key>'.",
                )
            bad = [k for k in group_by if _bad_group_key(k)]
            if bad:
                return err(
                    f"Unknown group_by keys: {bad}.",
                    error_type=CLIENT_ERROR,
                    hint=f"Allowed: {list(valid_groups)} or 'metadata:<key>'.",
                )
            group_keys = list(group_by)
        else:
            if _bad_group_key(group_by):
                return err(
                    f"Unknown group_by '{group_by}'.",
                    error_type=CLIENT_ERROR,
                    hint=f"Allowed: {list(valid_groups)} or 'metadata:<key>'.",
                )
            group_keys = [group_by]

        preset_specs: list[dict[str, Any]] | None = None
        if preset is not None:
            if preset not in ("stub_disposition", "domain_coverage", "noise_paths", "category_coverage"):
                return err(
                    f"Unknown preset '{preset}'.",
                    error_type=CLIENT_ERROR,
                    hint="Allowed presets: category_coverage, domain_coverage, "
                         "noise_paths, stub_disposition. Presets are mutually "
                         "exclusive with the raw filter parameters.",
                )
            if any(p is not None for p in (entity_types, file_patterns, name_globs, metadata_filters)) or group_by != "name":
                return err(
                    "preset is mutually exclusive with entity_types/file_patterns/"
                    "name_globs/metadata_filters/group_by.",
                    error_type=CLIENT_ERROR,
                    hint="Pass either a preset OR raw filter parameters — not both.",
                )
        try:
            metadata_filters = validate_metadata_filters(
                metadata_filters, max_filters=limits_obj.max_filter_list
            )
        except (ValueError, MetadataFilterError) as e:
            return err(
                f"Invalid metadata filter: {e}.",
                error_type=CLIENT_ERROR,
                hint="Each filter needs {key, op, value} with op in "
                     "['contains', 'contains_all', 'contains_any', 'eq', 'exists', "
                     "'in', 'missing', 'neq', 'not_in'] (value required except for exists/missing).",
            )

        try:
            repo_name, reader, resolved_via = _resolve_repo(repo, default_root)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = _artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error
        entry = registry.get(repo_name) if registry else None
        if entry:
            artifact_err = _check_artifact_for_repo(entry)
            if artifact_err:
                return err(artifact_err, error_type=EXTERNAL_ERROR, hint="Run 'batho build' first to create the artifact.")

        table = reader.read_table("agent_views")
        if table.num_rows == 0:
            return err("No entities found in the artifact.",
                         error_type=EXTERNAL_ERROR, hint="Run 'batho build --root <path>' first.")
        total_rows = table.num_rows

        # file_id → repo-relative path (server-side join; the agent never
        # assembles this client-side).
        root_str = str(Path(entry.path).resolve()) if entry else str(Path(repo_name).resolve())
        file_by_id: dict[int, str] = {}
        for fpath, tr in reader.get_all_file_tracking().items():
            rel = fpath
            if rel.startswith(root_str):
                rel = rel[len(root_str) + 1:]
            file_by_id[int(tr.get("file_id", -1))] = rel

        def _glob_variants(pattern: str) -> list[str]:
            lowered = pattern.lower()
            if "**" in lowered:
                return [lowered, lowered.replace("**/", ""), lowered.replace("**/", "*/")]
            return [lowered]

        import fnmatch as _fnmatch
        quarantined_ids = set() if include_quarantined else _quarantined_entity_ids(table)

        # One parameterized walk + one grouping helper serve the single-call,
        # multi-group_by, and preset shapes with identical engine semantics.
        def _walk(ets, fps, nglobs, mfilters, incl_quar):
            working = table
            if ets:
                working = working.filter(pc.is_in(working.column("entity_type"),
                                                  value_set=pa.array([t.upper() for t in ets])))
            name_variant_lists = [_glob_variants(p) for p in nglobs or []]
            file_variant_lists = [_glob_variants(p) for p in fps or []]
            type_by_id: dict[str, str] = {}
            survivors_full: list[tuple[str, str, int, str | None, dict[str, Any]]] = []
            for r in working.to_pylist():
                if not incl_quar and r["entity_id"] in quarantined_ids:
                    continue
                name = str(r.get("name") or "")
                name_lower = name.lower()
                if name_variant_lists and not any(
                    _fnmatch.fnmatch(name_lower, v)
                    for variants in name_variant_lists
                    for v in variants
                ):
                    continue
                rel_path = file_by_id.get(int(r.get("file_id", -1)))
                rel_lower = (rel_path or "").lower()
                if file_variant_lists and not any(
                    _fnmatch.fnmatch(rel_lower, v)
                    for variants in file_variant_lists
                    for v in variants
                ):
                    continue
                type_by_id[r["entity_id"]] = str(r.get("entity_type") or "(unknown)")
                md = {}
                raw_md = r.get("metadata_json")
                if raw_md:
                    try:
                        md = json.loads(raw_md)
                    except (ValueError, TypeError):
                        md = {}
                survivors_full.append((
                    r["entity_id"], name, int(r.get("file_id", -1)), rel_path, md,
                    str(r.get("entity_type") or "(unknown)"),
                    r.get("start_line"), r.get("end_line"),
                ))
            filtered_full = [
                t for t in survivors_full
                if metadata_matches(t[4], mfilters or [])
            ]
            return filtered_full, type_by_id

        def _group_key_for(gkey: str, name: str, rel: str | None, md: dict[str, Any]) -> str:
            if gkey == "name":
                return name
            if gkey == "name_last_segment":
                return name.rsplit(".", 1)[-1] if "." in name else name
            if gkey == "dir":
                rel_norm = (rel or "").replace("\\", "/")
                return rel_norm.split("/")[0] if rel_norm else "(no file)"
            if gkey == "parent_dir":
                rel_norm = (rel or "").replace("\\", "/")
                return rel_norm.rsplit("/", 1)[0] if "/" in rel_norm else "(root)"
            if gkey == "file":
                return rel or "(no file)"
            if gkey.startswith("metadata:"):
                key = gkey.split(":", 1)[1]
                return "(missing)" if key not in md else str(md.get(key))
            return "(unknown)"

        def _counts(filtered_full, gkey, type_by_id, cap):
            groups: dict[str, int] = {}
            for t in filtered_full:
                eid, name, fid, rel, md = t[0], t[1], t[2], t[3], t[4]
                if gkey == "type":
                    key = type_by_id.get(eid, "(unknown)")
                else:
                    key = _group_key_for(gkey, name, rel, md)
                groups[key] = groups.get(key, 0) + 1
            ordered = sorted(groups.items(), key=lambda kv: (-kv[1], kv[0]))
            truncated = len(ordered) > max(1, cap)
            ordered = ordered[:max(1, cap)]
            return len(filtered_full), ordered, len(groups), truncated

        def _samples_for_groups(filtered_full, gkey, type_by_id):
            """Return {group_value: [sample rows]} (first N by entity_id asc)."""
            if samples <= 0:
                return {}
            buckets: dict[str, list[tuple]] = {}
            for t in filtered_full:
                eid, name, rel, md = t[0], t[1], t[3], t[4]
                key = type_by_id.get(eid, "(unknown)") if gkey == "type" else _group_key_for(gkey, name, rel, md)
                buckets.setdefault(key, []).append(t)
            result: dict[str, list[dict[str, Any]]] = {}
            for key, rows in buckets.items():
                rows_sorted = sorted(rows, key=lambda t: t[0])
                sample_rows: list[dict[str, Any]] = []
                for t in rows_sorted[:samples]:
                    eid, name, rel, md = t[0], t[1], t[3], t[4]
                    sample: dict[str, Any] = {
                        "entity_id": eid,
                        "name": name,
                        "entity_type": t[5],
                        "file": rel,
                        "start_line": t[6],
                        "end_line": t[7],
                    }
                    if sample_metadata_keys is not None:
                        meta, truncated = project_metadata(
                            md,
                            include_metadata=True,
                            metadata_keys=sample_metadata_keys,
                            max_metadata_value_chars=limits_obj.max_metadata_value_chars,
                        )
                        sample["metadata"] = meta
                        if truncated:
                            sample["metadata_truncated"] = truncated
                    sample_rows.append(sample)
                result[key] = sample_rows
            return result

        def _section(label, gkey, filtered_full, type_by_id, cap, filters_desc):
            total_matched, ordered, distinct, truncated = _counts(
                filtered_full, gkey, type_by_id, cap)
            sample_map = _samples_for_groups(filtered_full, gkey, type_by_id) if samples > 0 else {}
            groups_out: list[dict[str, Any]] = []
            for v, c in ordered:
                group_entry: dict[str, Any] = {"value": v, "count": c}
                if samples > 0:
                    group_entry["samples"] = sample_map.get(v, [])
                groups_out.append(group_entry)
            out: dict[str, Any] = {
                "group_by": gkey,
                "total_matched": total_matched,
                "groups": groups_out,
                "distinct_groups": distinct,
                "truncated": truncated,
            }
            if label:
                out["label"] = label
            if filters_desc is not None:
                out["filters_applied"] = filters_desc
            return out

        # ---- preset dispatch: the standard decision tables in one call ----
        if preset is not None:
            if preset == "stub_disposition":
                pending: list[dict[str, Any]] = [
                    {"key": "stub_resolution_state", "op": "eq", "value": "pending"}]
                preset_specs = [
                    {"label": "pending_by_name_last_segment", "entity_types": ["EXTERNAL_SYMBOL"],
                     "metadata_filters": pending, "group_by": "name_last_segment", "top_n": 30},
                    {"label": "pending_by_dir", "entity_types": ["EXTERNAL_SYMBOL"],
                     "metadata_filters": pending, "group_by": "dir", "top_n": 15},
                    {"label": "pending_by_resolution_state", "entity_types": ["EXTERNAL_SYMBOL"],
                     "group_by": "metadata:stub_resolution_state", "top_n": 10},
                    {"label": "first_party_collision_check", "entity_types": ["EXTERNAL_SYMBOL"],
                     "metadata_filters": pending, "name_globs": ["batho.*", "self.*", "db.*"],
                     "group_by": "name", "top_n": 30},
                ]
            elif preset == "domain_coverage":
                missing_domain: list[dict[str, Any]] = [{"key": "bsg.domain", "op": "missing"}]
                preset_specs = [
                    {"label": "missing_domain_by_top_dir", "metadata_filters": missing_domain,
                     "group_by": "dir", "top_n": 30},
                    {"label": "missing_domain_by_parent_dir", "metadata_filters": missing_domain,
                     "group_by": "parent_dir", "top_n": 30},
                    {"label": "missing_domain_by_type", "metadata_filters": missing_domain,
                     "group_by": "type", "top_n": 15},
                ]
            elif preset == "category_coverage":
                missing_cat: list[dict[str, Any]] = [{"key": "bsg.category", "op": "missing"}]
                preset_specs = [
                    {"label": "missing_category_by_dir", "metadata_filters": missing_cat,
                     "group_by": "dir", "top_n": 30},
                    {"label": "missing_category_by_type", "metadata_filters": missing_cat,
                     "group_by": "type", "top_n": 15},
                ]
            else:  # noise_paths — patterns built from the engine's own definition
                try:
                    from batho.modules.enrich.gap_report import _noise_sets
                    markers, suffixes = _noise_sets()
                except Exception:
                    markers, suffixes = (), ()
                noise_pats = [f"*{m}*" if m.endswith("/") else f"*{m}" for m in markers]
                noise_pats += [f"*{s}" for s in suffixes]
                preset_specs = [
                    {"label": "noise_unquarantined_by_dir", "file_patterns": noise_pats,
                     "group_by": "dir", "top_n": 15},
                    {"label": "noise_unquarantined_by_type", "file_patterns": noise_pats,
                     "group_by": "type", "top_n": 10},
                ]
            sections = []
            for spec in preset_specs:
                filt, tids = _walk(
                    spec.get("entity_types"), spec.get("file_patterns"),
                    spec.get("name_globs"), spec.get("metadata_filters"),
                    bool(spec.get("include_quarantined", include_quarantined)))
                sections.append(_section(
                    spec["label"], spec["group_by"], filt, tids,
                    int(spec.get("top_n", top_n)),
                    {k: spec.get(k) for k in
                     ("entity_types", "file_patterns", "name_globs", "metadata_filters")}))
            structured = {
                "sections": sections,
                "total_rows": total_rows,
                "meta": {
                    "repo": repo_name,
                    "resolved_via": resolved_via,
                    "preset": preset,
                    **({"samples_requested": samples} if samples > 0 else {}),
                },
            }
            sec_lines = []
            for s in sections:
                top = "\n".join(f"  - {g['value']}: {g['count']}" for g in s["groups"][:10])
                # Task: caps must be VISIBLE in text — a silent top-10 reads
                # as a broken formatter (the 3rd-run "omitting rows" report).
                cap_note = (
                    f", showing top {len(s['groups'])} of {s['distinct_groups']} distinct"
                    f" — TRUNCATED (raise top_n or narrow filters)"
                    if s["truncated"] else ""
                )
                sec_lines.append(
                    f"### {s['label']} (matched {s['total_matched']}{cap_note})\n{top}")
            res = ToolResult(
                content=[TextContent(type="text", text=(
                    f"## Profile preset '{preset}' — {len(sections)} sections "
                    f"of {total_rows} rows\n\n" + "\n\n".join(sec_lines)))],
                structured_content=structured,
            )
            return _inject_banner(res, repo_name)

        # ---- multi-group_by: one shared walk, one section per key ----------
        if len(group_keys) > 1:
            filtered_full, type_by_id = _walk(
                entity_types, file_patterns, name_globs, metadata_filters, include_quarantined)
            sections = [
                _section(None, k, filtered_full, type_by_id, top_n, None)
                for k in group_keys
            ]
            structured = {
                "sections": sections,
                "total_rows": total_rows,
                "meta": {
                    "repo": repo_name,
                    "resolved_via": resolved_via,
                    "group_by": group_keys,
                    "filters_applied": {
                        "entity_types": entity_types,
                        "file_patterns": file_patterns,
                        "name_globs": name_globs,
                        "metadata_filters": metadata_filters,
                        "include_quarantined": include_quarantined,
                    },
                    **({"samples_requested": samples} if samples > 0 else {}),
                },
            }
            sec_lines = [
                f"### group_by={s['group_by']} (matched {s['total_matched']})\n"
                + "\n".join(f"  - {g['value']}: {g['count']}" for g in s["groups"][:10])
                for s in sections
            ]
            res = ToolResult(
                content=[TextContent(type="text", text=(
                    f"## Profile — {len(group_keys)} sections of {total_rows} rows\n\n"
                    + "\n\n".join(sec_lines)))],
                structured_content=structured,
            )
            return _inject_banner(res, repo_name)

        # ---- single group_by: original shape, unchanged ---------------------
        filtered_full, type_by_id = _walk(
            entity_types, file_patterns, name_globs, metadata_filters, include_quarantined)
        total_matched, ordered, distinct_groups, truncated = _counts(
            filtered_full, group_keys[0], type_by_id, top_n)

        single_groups: list[dict[str, Any]] = []
        single_sample_map = (
            _samples_for_groups(filtered_full, group_keys[0], type_by_id)
            if samples > 0 else {}
        )
        for v, c in ordered:
            group_entry: dict[str, Any] = {"value": v, "count": c}
            if samples > 0:
                group_entry["samples"] = single_sample_map.get(v, [])
            single_groups.append(group_entry)
        structured = {
            "total_matched": total_matched,
            "total_rows": total_rows,
            "groups": single_groups,
            "distinct_groups": distinct_groups,
            "truncated": truncated,
            "meta": {
                "repo": repo_name,
                "resolved_via": resolved_via,
                "group_by": group_keys[0],
                "filters_applied": {
                    "entity_types": entity_types,
                    "file_patterns": file_patterns,
                    "name_globs": name_globs,
                    "metadata_filters": metadata_filters,
                    "include_quarantined": include_quarantined,
                },
                **({"samples_requested": samples} if samples > 0 else {}),
            },
        }
        # Text shows what top_n asked for (capped at 30 text lines for
        # context hygiene) — a hardcoded top-15 made higher top_n values
        # look like a broken cap (the 3rd-run report).
        text_cap = min(len(ordered), max(1, top_n), 30)
        top_lines = "\n".join(f"- {v}: {c}" for v, c in ordered[:text_cap])
        cap_note = ""
        if truncated or len(ordered) > text_cap:
            cap_note = (
                f" — showing top {text_cap} of {distinct_groups} distinct in text"
                f" (full top {len(ordered)} in structured_content.groups)"
                f" — TRUNCATED (raise top_n or narrow filters)"
            )
        res = ToolResult(
            content=[TextContent(type="text",
                                 text=f"## Profile — {total_matched} matched of {total_rows} rows (group_by={group_keys[0]}){cap_note}\n\n{top_lines}")],
            structured_content=structured,
        )
        return _inject_banner(res, repo_name)

    @app.tool(
        title="Refine Report",
        output_schema=_tool_output_schema(REFINE_REPORT_OUTPUT_SCHEMA),
        meta=_tool_meta("refinement", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def refine_report(repo: str | None = None, section: str = "summary") -> ToolResult:
        """Get the refinement-loop state for a repo: score, gaps, rule fitness, journal.

        USE FIRST in a refinement session (Phase 0) with section="summary" to
        check budget/stall/state before proposing anything; section="gaps" for
        the full gap populations behind .batho/review/review.md's samples
        (complete top_targets, not the top-15 truncation); section="fitness"
        for per-rule verdicts and plugin states; section="journal" for attempt
        history and budget arithmetic; section="all" for everything.
        DO NOT USE for artifact/watcher health (use batho_status) or community structure (use get_communities). Returns structured sections mirroring
        .batho/review/review.md plus the loop state (journal head, budget, stall streak,
        plugin-dir hashes, best-so-far attempt).

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            section: Which section to return: 'summary' (default), 'gaps', 'fitness', 'journal', or 'all'.
        """
        allowed_sections = ("summary", "gaps", "fitness", "journal", "all")
        if section not in allowed_sections:
            return err(
                f"Unknown section '{section}'.",
                error_type=CLIENT_ERROR,
                hint=f"Allowed sections: {list(allowed_sections)}.",
            )
        try:
            repo_name, reader, resolved_via = _resolve_repo(repo, default_root)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = _artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error
        entry = registry.get(repo_name) if registry else None
        if entry:
            artifact_err = _check_artifact_for_repo(entry)
            if artifact_err:
                return err(artifact_err, error_type=EXTERNAL_ERROR, hint="Run 'batho build' first to create the artifact.")
        root = str(Path(entry.path).resolve()) if entry else repo_name

        runs = reader.get_all_runs()
        if not runs:
            return err("No runs found.",
                         error_type=EXTERNAL_ERROR, hint="Run 'batho build --root <path>' first to create the artifact.")
        latest_run_uuid = runs[-1].get("run_uuid")

        def _load_json(raw: str | None) -> dict[str, Any] | None:
            if not raw:
                return None
            try:
                return json.loads(raw)
            except (ValueError, TypeError):
                return None

        # The newest run may predate enrich artifacts (communities-apply /
        # watcher runs write partial rows) — report from the latest run that
        # CARRIES them, and surface the difference in meta.
        row: dict[str, Any] = {}
        reported_run_uuid = latest_run_uuid
        for run in reversed(runs):
            candidate = reader.get_run_artifacts(run.get("run_uuid") or "") or {}
            if candidate.get("enrich_profile_json"):
                row = candidate
                reported_run_uuid = run.get("run_uuid")
                break
        profile = _load_json(row.get("enrich_profile_json"))
        enrich_score = _load_json(row.get("enrich_score_json"))
        community_review = _load_json(row.get("community_review_json"))
        enrich_artifacts_available = profile is not None

        from batho.core.config.loader import get_config_with_root
        refinement_cfg = get_config_with_root(Path(root)).get("refinement_loop") or {}
        if hasattr(refinement_cfg, "model_dump"):
            refinement_cfg = refinement_cfg.model_dump()
        refinement_cfg = dict(refinement_cfg)

        eval_record = None
        try:
            from batho.modules.enrich.scoring import build_val_bpb
            eval_record = build_val_bpb(profile, enrich_score, community_review, refinement_cfg)
        except Exception:
            eval_record = None

        from batho.modules.agent_layer import APPLY_PUBLISHED_OP, ATTEMPT_OP
        from batho.modules.agent_layer.journal import read_journal
        journal_entries = read_journal(Path(root))
        attempts = [e for e in journal_entries if e.get("op") == ATTEMPT_OP]
        published_events = [e for e in journal_entries if e.get("op") == APPLY_PUBLISHED_OP]

        budget_min = float(refinement_cfg.get("budget_minutes", 45.0))
        recovery_reserve = float(refinement_cfg.get("recovery_budget_pct", 10.0)) / 100.0
        usable_min = budget_min * (1.0 - recovery_reserve)
        used_min = sum(
            float((e.get("payload", {}).get("cost") or {}).get("elapsed_min") or 0.0)
            for e in attempts
        )
        budget_block = {
            "spent_min": round(used_min, 2),
            "budget_min": budget_min,
            "usable_min": round(usable_min, 2),
            "remaining_min": round(max(0.0, usable_min - used_min), 2),
        }

        stall_streak = 0
        for e in reversed(attempts):
            status = (e.get("payload", {}).get("decision") or {}).get("status")
            if status in ("rejected", "crashed"):
                stall_streak += 1
            else:
                break
        drift_k = int((refinement_cfg.get("stall") or {}).get("drift_k", 3))

        from batho.orchestrator.refine_loop import _scan_plugin_hashes
        plugin_hashes = _scan_plugin_hashes(Path(root))

        best = None
        scored = [
            e for e in attempts
            if isinstance((e.get("payload", {}).get("eval") or {}).get("val_bpb"), (int, float))
        ]
        accepted = [
            e for e in scored
            if (e["payload"].get("decision") or {}).get("status") == "accepted"
        ]
        if accepted:
            best_entry = min(accepted, key=lambda e: e["payload"]["eval"]["val_bpb"])
            best = {
                "attempt_id": best_entry["payload"].get("attempt_id", ""),
                "val_bpb": best_entry["payload"]["eval"]["val_bpb"],
            }

        bundle_hash = (community_review or {}).get("bundle_hash")
        meta_block = {
            "repo": repo_name,
            "artifact_generation": _manifest_gen(reader),
            "latest_run_uuid": latest_run_uuid,
            "reported_run_uuid": reported_run_uuid,
            "enrich_artifacts_available": enrich_artifacts_available,
            "resolved_via": resolved_via,
            "bundle_hash": bundle_hash,
        }

        def _attempt_row(e: dict[str, Any]) -> dict[str, Any]:
            payload = e.get("payload", {})
            decision = payload.get("decision") or {}
            eval_payload = payload.get("eval") or {}
            eval_before = payload.get("eval_before") or {}
            return {
                "attempt_id": payload.get("attempt_id", ""),
                "iteration": payload.get("iteration"),
                "declared_target": payload.get("declared_target", ""),
                "status": decision.get("status", ""),
                "reason": decision.get("reason", ""),
                "val_bpb_before": eval_before.get("val_bpb"),
                "val_bpb_after": eval_payload.get("val_bpb"),
                "elapsed_min": (payload.get("cost") or {}).get("elapsed_min"),
            }

        journal_section = {
            "journal_head": len(attempts),
            "attempts_tail": [_attempt_row(e) for e in attempts[-10:]],
            "published_count": len(published_events),
            "published_tail": [
                {
                    "applied_at": e.get("applied_at"),
                    "published_files": (e.get("payload") or {}).get("published_files") or [],
                }
                for e in published_events[-5:]
            ],
            "budget": budget_block,
            "stall_streak": stall_streak,
            "stall_threshold": drift_k,
            "best": best,
        }

        gaps_list = list((profile or {}).get("gaps") or [])
        # A1 authoring needs the noise-path DEFINITION (markers/suffixes the
        # engine classifies with) — without it the agent cannot write correct
        # file_patterns for the quarantine rule. Attach it from the same
        # source the gap report uses (the noise-paths pack via the host).
        if any(g.get("gap") == "noise_path_entities_not_quarantined" for g in gaps_list):
            try:
                from batho.modules.enrich.gap_report import _noise_sets
                markers, suffixes = _noise_sets()
                for g in gaps_list:
                    if g.get("gap") == "noise_path_entities_not_quarantined":
                        g["noise_path_definition"] = {
                            "markers": sorted(markers),
                            "suffixes": sorted(suffixes),
                            "note": "a path is a noise path when it contains any marker or ends with any suffix",
                        }
            except Exception:
                pass  # definition is best-effort; the gap counts stay authoritative

        # Feasibility math (task 18): the MAXIMUM achievable pressure delta
        # per gap if its entire suggested population were fixed, compared
        # against the evaluator's min_delta. Upper bound by design — a gap
        # that fails even this bound can never pass a trial, so it goes to
        # the residual registry at PLAN time instead of burning an
        # author→trial→discard cycle (the local-cymbal A1 trap).
        total_entities = int(((profile or {}).get("totals") or {}).get("entities") or 0)
        min_delta = 0.005
        try:
            min_delta = float(refinement_cfg.get("min_delta") or 0.005)
        except (TypeError, ValueError):
            pass
        # gap kind → (axis, fraction of the pressure the fix moves)
        _FEASIBILITY_AXES = {
            "noise_path_entities_not_quarantined": ("noise", 1.0),
            "generated_or_vendor_files_marked_source": ("miscat", 1.0),
            "low_category_coverage": ("taxonomy", 0.5),
            "domain_taxonomy_missing": ("taxonomy", 0.5),
        }
        for g in gaps_list:
            kind = g.get("gap")
            count = int(g.get("count") or 0)
            if kind == "unresolved_stub_density":
                g["feasible"] = False
                g["feasibility_note"] = (
                    "diagnostic axis (stub) — trial-ineligible; publish via "
                    "refine_apply with evidence and record the residual"
                )
                continue
            axis, frac = _FEASIBILITY_AXES.get(kind, (None, None))
            if axis is None or total_entities <= 0:
                continue
            max_delta = round(frac * count / total_entities, 6)
            g["target_axis"] = axis
            g["max_delta"] = max_delta
            g["min_delta"] = min_delta
            g["feasible"] = max_delta >= min_delta
            g["feasibility_note"] = (
                f"fixing all {count} entities moves {axis} pressure by at most "
                f"{max_delta} ({'≥' if g['feasible'] else '<'} min_delta {min_delta}) — "
                + ("a good candidate can pass" if g["feasible"]
                   else "even the upper bound cannot pass: record as residual, never author")
            )
        gaps_section = {
            "gaps": gaps_list,
            "count": len(gaps_list),
            "total_entities": total_entities,
            "min_delta": min_delta,
        }

        rules = list((enrich_score or {}).get("rules") or [])
        rules_sorted = sorted(rules, key=lambda r: (str(r.get("plugin", "")), str(r.get("rule", ""))))
        plugin_states: dict[str, str] = {}
        try:
            from batho_plugin.rule_engine import _plugin_file_state
            for p in plugin_files(root):
                plugin_states[p.name] = _plugin_file_state(p)
        except Exception as exc:
            LOGGER.warning("refine_report_plugin_states_unavailable", error_type=type(exc).__name__)
            plugin_states = {}
        fitness_section = {
            "score_available": enrich_score is not None,
            "insufficient_history": bool((enrich_score or {}).get("insufficient_history")),
            "runs_analyzed": (enrich_score or {}).get("runs_analyzed"),
            "rules": rules_sorted,
            "plugin_states": plugin_states,
        }

        summary_section = {
            "val_bpb": (eval_record or {}).get("val_bpb"),
            "components": (eval_record or {}).get("components") or {},
            "components_active": (eval_record or {}).get("components_active") or [],
            "integrity_violations": ((eval_record or {}).get("integrity") or {}).get("violations") or [],
            "gaps_firing": [
                {"gap": g.get("gap"), "count": g.get("count"), "ratio": g.get("ratio")}
                for g in gaps_list
            ],
            "budget": budget_block,
            "stall_streak": stall_streak,
            "stall_threshold": drift_k,
            "journal_head": len(attempts),
            "plugin_hashes": plugin_hashes,
            "bundle_hash": bundle_hash,
            "best": best,
        }

        sections: dict[str, dict[str, Any]] = {
            "summary": summary_section,
            "gaps": gaps_section,
            "fitness": fitness_section,
            "journal": journal_section,
        }
        payload_sections = sections if section == "all" else {section: sections[section]}

        lines = [f"## Refinement Report — {repo_name}", ""]
        if section in ("summary", "all"):
            lines.append(f"- val_bpb: {summary_section['val_bpb']} (best: {best['val_bpb'] if best else '—'})")
            lines.append(f"- gaps firing: {', '.join(g['gap'] for g in summary_section['gaps_firing']) or 'none'}")
            lines.append(f"- budget: {budget_block['spent_min']}/{budget_block['usable_min']} usable min · stall streak: {stall_streak}/{drift_k}")
            lines.append(f"- journal head: {len(attempts)} attempts · bundle: `{bundle_hash or '—'}`")
            if published_events:
                latest = published_events[-1]
                pub_files = (latest.get("payload") or {}).get("published_files") or []
                lines.append(
                    f"- published: {len(published_events)} apply_published event(s) "
                    f"(excluded from trial candidate detection); latest: "
                    f"{', '.join(pub_files) or '—'}"
                )
        if section in ("gaps", "all"):
            # Task: the gap TEXT must carry the PLAN-time decision picture —
            # feasibility, axis, top targets, samples — not a bare count.
            # The 3rd-run agent burned schema spelunking + review.md reads
            # recovering what this rendering now says.
            for g in gaps_list:
                parts = [f"- gap `{g.get('gap')}`: {g.get('count')}"]
                if g.get("ratio") is not None:
                    parts.append(f"({g.get('ratio')})")
                if g.get("target_axis"):
                    parts.append(f"axis {g['target_axis']}")
                if "feasible" in g:
                    parts.append(f"feasible: {str(g['feasible']).lower()}")
                    if g.get("max_delta") is not None:
                        parts.append(
                            f"max_delta {g['max_delta']} vs min_delta {g.get('min_delta')}")
                lines.append(" ".join(parts))
                note = g.get("feasibility_note")
                if note:
                    lines.append(f"  → {note}")
                tt = g.get("top_targets") or {}
                if tt:
                    top5 = ", ".join(f"{k} {v}" for k, v in list(tt.items())[:5])
                    lines.append(f"  top targets: {top5}")
                samples = g.get("samples") or []
                if samples:
                    lines.append(f"  samples: {len(samples)} (ids in structured_content)")
        if section in ("fitness", "all"):
            bad = [r for r in rules_sorted if r.get("verdict") in ("regenerate", "disable", "stale")]
            lines.append(f"- rules scored: {len(rules_sorted)} · to revisit: {len(bad)} · insufficient history: {fitness_section['insufficient_history']}")
        if section in ("journal", "all"):
            for row_ in journal_section["attempts_tail"][-5:]:
                lines.append(f"- {row_['attempt_id']} iter={row_['iteration']} {row_['status']} target={row_['declared_target'] or '—'} ({row_['reason']})")
            if journal_section["published_count"]:
                lines.append(
                    f"- published: {journal_section['published_count']} apply_published "
                    f"event(s) (excluded from trial candidate detection); latest: "
                    f"{', '.join(journal_section['published_tail'][-1]['published_files']) or '—'}"
                )
        lines.append("")
        structured = {
            "sections": payload_sections,
            "meta": {**meta_block, "section": section},
        }
        res = ToolResult(content=[TextContent(type="text", text="\n".join(lines))], structured_content=structured)
        return _inject_banner(res, repo_name)

    @app.tool(
        title="Get Delta",
        output_schema=_tool_output_schema(GET_DELTA_OUTPUT_SCHEMA),
        meta=_tool_meta("retrieval", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def get_delta(
        repo: str | None = None,
        run_id: str | None = None,
        change_kind: str | None = None,
        file_path: str | None = None,
        limit: int = 100,
        offset: int = 0,
        response_format: str = "concise",
    ) -> ToolResult:
        """Get incremental changes from the latest patch run (or a specific run).

        USE instead of git diff for structural change review — after
        'batho patch', this returns node-level added/removed/modified/renamed
        changes with delta stats. DO NOT USE before any patch run exists (run
        'batho patch' first), and do NOT re-scan the entire codebase — this
        returns node-level changes only. The graph is already updated via
        MVCC — no server restart needed.
        Returns changes list, delta_stats, and run_info.

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            run_id: Specific patch run ID. If None, uses the latest completed run.
            change_kind: Filter to 'added', 'removed', 'modified', or 'renamed'. None = all.
            file_path: Filter to changes in a specific file.
            limit: Maximum changes to return. Default: 100.
            offset: Pagination offset. Default: 0.
            response_format: 'concise' (default), 'detailed'.
        """
        try:
            repo_name, reader, resolved_via = _resolve_repo(repo, default_root)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = _artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error

        changes, delta_stats, run_info = read_delta(
            reader, run_id=run_id, change_kind=change_kind,
            file_path=file_path, limit=limit, offset=offset,
        )

        if not run_info and not changes:
            return err("No patch runs found.",
                         error_type=EXTERNAL_ERROR, hint="Run 'batho patch --root <path>' first to create incremental changes.")

        markdown = format_delta_markdown(changes, delta_stats, run_info, response_format)
        structured = build_delta_structured(changes, delta_stats, run_info)
        structured.setdefault("meta", {})["resolved_via"] = resolved_via
        _delta_total = delta_stats.get("_total_changes", len(changes))
        _delta_offset = delta_stats.get("_offset", offset)
        _delta_limit = delta_stats.get("_limit", limit)
        structured["meta"]["pagination"] = _pagination_block(
            limit=_delta_limit if isinstance(_delta_limit, int) else limit,
            offset=_delta_offset if isinstance(_delta_offset, int) else offset,
            total=_delta_total if isinstance(_delta_total, int) else len(changes),
            returned=len(changes),
        )
        res = ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
        return _inject_banner(res, repo_name, file_path=file_path)

    @app.tool(
        title="Refine Trial",
        output_schema=_tool_output_schema(REFINE_TRIAL_OUTPUT_SCHEMA),
        meta=_tool_meta("refinement", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=True, idempotentHint=False),
    )
    def refine_trial(
        repo: str | None = None,
        mode: str = "shadow",
        budget_minutes: float | None = None,
    ) -> ToolResult:
        """Run one supervised refinement trial: evaluate the pending plugin candidate on an isolated generation (shadow by default; the live artifact is never touched).

        USE as the loop's evaluator — one trial per proposal: write the
        candidate plugin YAML into .batho/agent/plugins/, then call this and
        read the typed outcome (accepted / rejected / no_proposal / stalled /
        budget_exhausted / crashed). The supervisor owns evaluation,
        publication, budgets, and the ledger. May take several minutes
        (baseline eval + scratch apply + score). mode="apply" publishes
        accepted candidates immediately but requires
        refinement_loop.unattended_enabled in the repo's batho.yaml.
        DO NOT USE for publication without evaluation (use refine_apply) or for loop state (use refine_report). Returns the typed outcome with
        val_bpb before/after, declared target, deltas, and any RB-1 flipped
        files (rejected candidates leave the ruleset automatically).

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            mode: 'shadow' (default — evaluate only) or 'apply' (publish accepted candidates; config-gated).
            budget_minutes: Wall-clock budget override for this trial's gate (default: refinement_loop.budget_minutes=45, cumulative over the journal).
        """
        try:
            repo_name, reader, resolved_via = _resolve_repo(repo, default_root)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = _artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error
        entry = registry.get(repo_name) if registry else None
        if entry:
            artifact_err = _check_artifact_for_repo(entry)
            if artifact_err:
                return err(artifact_err, error_type=EXTERNAL_ERROR, hint="Run 'batho build' first to create the artifact.")
        root = Path(entry.path).resolve() if entry else Path(repo_name).resolve()

        from batho.orchestrator.refine_loop import (
            RefineLoopOptions,
            run_refine_trial,
        )

        states_before: dict[str, str] = {}
        from batho_plugin.rule_engine import _plugin_file_state
        for p in plugin_files(root):
            states_before[p.name] = _plugin_file_state(p)

        result = run_refine_trial(
            RefineLoopOptions(
                root=root,
                mode=mode or None,
                budget_minutes=budget_minutes,
                keep_scratch=False,
            )
        )
        if not result.success:
            return err(
                result.message or f"refine_trial failed (outcome={result.outcome or 'refused'}).",
                error_type=CLIENT_ERROR,
                hint="Check refinement_loop config (mode/unattended_enabled/budget_minutes); shadow mode is the safe default.",
            )

        states_after: dict[str, str] = {}
        for p in plugin_files(root):
            states_after[p.name] = _plugin_file_state(p)
        flipped_files = sorted(
            name for name, state in states_after.items()
            if state == "discarded" and states_before.get(name) != "discarded"
        )

        details = result.details or {}
        structured = {
            "outcome": result.outcome,
            "attempt_id": result.attempt_id,
            "val_bpb_before": result.val_bpb_before,
            "val_bpb_after": result.val_bpb_after,
            "reason": result.reason,
            "declared_target": details.get("declared_target", ""),
            "deltas": details.get("deltas") or {},
            "gaps_firing": details.get("gaps_firing") or [],
            "mode": details.get("mode", mode),
            "flipped_files": flipped_files,
            "meta": {"repo": repo_name, "resolved_via": resolved_via},
        }
        lines = [
            f"## Refine Trial — {result.outcome}",
            f"- {result.message}",
        ]
        if result.val_bpb_before is not None:
            if result.val_bpb_after is not None:
                delta = round(float(result.val_bpb_after) - float(result.val_bpb_before), 4)
                lines.append(
                    f"- val_bpb: {result.val_bpb_before} → {result.val_bpb_after} (Δ {delta:+.4f})")
            else:
                lines.append(f"- val_bpb: {result.val_bpb_before} → (baseline anchored)")
        lines.append(f"- declared target: {details.get('declared_target') or '—'}"
                     + (f" (Δ {(details.get('deltas') or {})[details['declared_target']]})"
                        if details.get("declared_target")
                        and details.get("declared_target") in (details.get("deltas") or {})
                        else ""))
        if flipped_files:
            lines.append(f"- RB-1 flipped to discarded: {flipped_files}")
        res = ToolResult(content=[TextContent(type="text", text="\n".join(lines))], structured_content=structured)
        return _inject_banner(res, repo_name)

    @app.tool(
        title="Refine Apply",
        output_schema=_tool_output_schema(REFINE_APPLY_OUTPUT_SCHEMA),
        meta=_tool_meta("refinement", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=True, idempotentHint=True),
    )
    def refine_apply(
        repo: str | None = None,
        dry_run: bool = False,
        skip_plugins: bool = False,
        skip_communities: bool = False,
        selectivity: float | None = None,
        decisions_path: str | None = None,
        source: str = "mcp",
        model: str = "",
    ) -> ToolResult:
        """Run the refinement publication pipeline: auto-validate the plugin folder, then apply plugin metadata and community decisions (either or both, whichever exist).

        USE as the loop's publication step after a trial outcome you want to
        land — it is the "next lifecycle apply" the shadow mode defers to.
        Stage 0 auto-validates every plugin file (schema + fixture gate;
        any schema/fixture-gate error aborts the apply fail-closed with the
        per-file report; warnings pass through). Stage 1 applies the full
        effective plugin ruleset (publishes accepted-shadow candidates,
        lands apply-only populations, strips rejected files' stamps per
        RB-1, replays the journal). Stage 2 applies
        .batho/agent/decisions/decisions.json when it exists (labels,
        merges, splits — idempotent; replayed entries report
        already_applied). Run refine_trial first; refine_apply publishes
        what the ruleset currently says. dry_run=True validates and
        previews everything with no writes — the safe first call.
        DO NOT USE for evaluation (use refine_trial) or loop state (use
        refine_report). Returns the per-stage report and the refreshed
        bundle hash.

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            dry_run: Validate and preview all stages with no writes.
            skip_plugins: Skip the plugin-metadata stage.
            skip_communities: Skip the community-decisions stage.
            selectivity: Fixture-gate selectivity cap override for Stage 0 (default 10; pass e.g. 30 for intentionally-broad rules).
            decisions_path: Explicit decisions file path (default: .batho/agent/decisions/decisions.json).
            source: Harness tag for label_source (e.g. devin, claude-code).
            model: Model tag for label_model (free form).
        """
        try:
            repo_name, reader, resolved_via = _resolve_repo(repo, default_root)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = _artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error
        entry = registry.get(repo_name) if registry else None
        if entry:
            artifact_err = _check_artifact_for_repo(entry)
            if artifact_err:
                return err(artifact_err, error_type=EXTERNAL_ERROR, hint="Run 'batho build' first to create the artifact.")
        root = Path(entry.path).resolve() if entry else Path(repo_name).resolve()
        confined_decisions_path: Path | None = None
        if decisions_path:
            try:
                confined_decisions_path = _confine_decisions_path(root, decisions_path)
            except PathSecurityError:
                return err(
                    "decisions_path must be inside .batho/agent/decisions/",
                    error_type=CLIENT_ERROR,
                    retryable=False,
                    hint="Pass a path under <repo>/.batho/agent/decisions/ (for example, decisions.json) or omit decisions_path to use the default.",
                )

        validation_report: dict[str, Any] = {
            "validated_files": 0, "passed": True, "errors": [], "warnings": [],
        }
        plugins_report: dict[str, Any] = {"applied": False}
        communities_report: dict[str, Any] = {"applied": False}

        # ---- Stage 0: auto-validation (fail-closed) -----------------------
        if not skip_plugins:
            from batho.cli.plugins import (
                _default_plugins_dir,
                _plugin_files_in_dir,
            )
            from batho.modules.enrich.plugin_validation import (
                validate_plugin_paths,
                validate_result_ok,
            )
            plugin_dir = _default_plugins_dir(root)
            targets = _plugin_files_in_dir(plugin_dir) if plugin_dir.is_dir() else []
            results: list[dict[str, Any]] = validate_plugin_paths(
                targets,
                root,
                selectivity_pct=float(selectivity) if selectivity else 10.0,
                sample_size=2000,
            )
            all_ok = all(validate_result_ok(r) for r in results)
            file_errors = []
            for r in results:
                if validate_result_ok(r):
                    continue
                errs = [str(e) for e in (r.get("errors") or [])]
                # Fixture-gate failures live in gate.rules[].verdict/reasons,
                # not in errors — without this the failure text names the
                # file with zero bullets (the 3rd-run report).
                gate = r.get("gate") or {}
                for gr in (gate.get("rules") or []):
                    if gr.get("verdict") == "error":
                        reasons = "; ".join(gr.get("reasons") or []) or "failed"
                        errs.append(f"fixture gate — {gr.get('rule')}: {reasons}")
                if not errs:
                    errs.append("validation failed (no detail reported — see structured_content.validation)")
                file_errors.append({"file": r.get("plugin_file", ""), "errors": errs})
            file_warnings = [
                {"file": r.get("plugin_file", ""), "warnings": r.get("warnings") or []}
                for r in results if r.get("warnings")
            ]
            # Fixture-gate warn verdicts (e.g. zero sampled hits) surface as
            # warnings — they never abort the apply.
            for r in results:
                gate = r.get("gate") or {}
                gate_warns = [
                    f"{gr.get('rule')}: {('; '.join(gr.get('reasons') or [])) or 'zero sampled hits'}"
                    for gr in (gate.get("rules") or []) if gr.get("verdict") == "warn"
                ]
                if gate_warns:
                    file_warnings.append({"file": r.get("plugin_file", ""), "warnings": gate_warns})
            validation_report = {
                "validated_files": len(results),
                "passed": all_ok,
                "errors": file_errors,
                "warnings": file_warnings,
            }
            def _render_validation_failure(file_errors: list[dict[str, Any]]) -> str:
                """Task 17: the failure TEXT names every file and error — the
                per-file report already lives in structured_content.validation;
                agents read text first (the 2nd-run CLI-fallback lesson)."""
                lines = [f"Error: plugin validation failed — apply aborted "
                         f"({len(file_errors)} file(s) with errors).", ""]
                budget = 36  # text lines for the report body
                for fe in sorted(file_errors, key=lambda x: str(x.get("file", ""))):
                    fname = Path(str(fe.get("file", ""))).name or "(unknown file)"
                    errs = [str(e) for e in (fe.get("errors") or [])]
                    lines.append(f"{fname}:")
                    shown, rest = errs[:max(0, budget)], errs[max(0, budget):]
                    for e in shown:
                        lines.append(f"  - {e}")
                    budget -= len(shown)
                    if rest:
                        lines.append(f"  (+{len(rest)} more errors — see structured_content.validation)")
                    if budget <= 0:
                        lines.append("(further files truncated — see structured_content.validation)")
                        break
                    lines.append("")
                lines.append("Hint: fix the named files; refine_apply(dry_run=True) "
                             "re-checks without writing.")
                return "\n".join(lines)

            if not all_ok:
                structured = {
                    "validation": validation_report,
                    "plugins": plugins_report,
                    "communities": communities_report,
                    "dry_run": dry_run,
                    "meta": {"repo": repo_name, "resolved_via": resolved_via, "aborted": "validation_failed"},
                }
                return ToolResult(
                    content=[TextContent(type="text", text=_render_validation_failure(file_errors))],
                    structured_content=structured,
                    is_error=True,
                )

        # ---- Stage 1: plugins apply ---------------------------------------
        if not skip_plugins:
            from batho.orchestrator.plugins_apply import (
                PluginsApplyOptions,
                run_plugins_apply,
            )
            apply_result = run_plugins_apply(
                PluginsApplyOptions(root=root, dry_run=dry_run)
            )
            plugins_report = {
                "applied": apply_result.success and not dry_run,
                "dry_run": dry_run,
                "success": apply_result.success,
                "run_uuid": apply_result.run_uuid,
                "entities_updated": apply_result.entities_updated,
                "rules_applied": apply_result.rules_applied,
                "files_rewritten": apply_result.files_rewritten,
                "errors": apply_result.errors,
                "warnings": apply_result.warnings,
            }
            if not apply_result.success:
                structured = {
                    "validation": validation_report,
                    "plugins": plugins_report,
                    "communities": communities_report,
                    "dry_run": dry_run,
                    "meta": {"repo": repo_name, "resolved_via": resolved_via, "aborted": "plugins_apply_failed"},
                }
                return ToolResult(
                    content=[TextContent(type="text", text=(
                        f"Error: plugins apply failed — {apply_result.message}"
                        + (f" | errors: {apply_result.errors}" if apply_result.errors else "")
                    ))],
                    structured_content=structured,
                    is_error=True,
                )
            if not dry_run:
                # Task 20 (RB-1 guard): journal the publication so the trial's
                # candidate detection treats these files as already-published —
                # a later trial can never bundle or flip them. The payload
                # carries the FULL plugin-dir scan (the baseline is a
                # whole-dict replacement: latest wins).
                try:
                    from batho.modules.agent_layer import APPLY_PUBLISHED_OP
                    from batho.modules.agent_layer.journal import append_journal_entries
                    from batho.orchestrator.refine_loop import _scan_plugin_hashes
                    published_hashes = _scan_plugin_hashes(root)
                    append_journal_entries(root, [{
                        "op": APPLY_PUBLISHED_OP,
                        "payload": {
                            "plugin_hashes": published_hashes,
                            "published_files": sorted(published_hashes),
                        },
                        "source_file": f"refine_apply ({source})",
                        "member_digest": None,
                        "member_ids": [],
                    }])
                    plugins_report["journaled"] = "apply_published"
                except Exception as exc:
                    # Journal-after-durable-write posture (PB-4): a failed
                    # append is a warning — the publication itself succeeded.
                    plugins_report["journaled"] = f"failed: {exc}"

                # Task 26: answer "what is LEFT?" from the apply response —
                # the post-apply population + per-rule hits — so the agent
                # plans the next wave without re-profiling (run 1 re-issued
                # one stub-population query 17x). Semantics match the gap
                # report: domain/category coverage counts ALL entities;
                # stubs and noise exclude quarantined.
                try:
                    av = reader.read_table("agent_views")
                    quarantined_ids = _quarantined_entity_ids(av)
                    root_str = str(root)
                    file_by_id: dict[int, str] = {}
                    for fpath, tr in reader.get_all_file_tracking().items():
                        rel = fpath
                        if rel.startswith(root_str):
                            rel = rel[len(root_str) + 1:]
                        file_by_id[int(tr.get("file_id", -1))] = rel
                    try:
                        from batho.modules.enrich.gap_report import _noise_sets
                        noise_markers, noise_suffixes = _noise_sets()
                    except Exception:
                        noise_markers, noise_suffixes = (), ()

                    def _is_noise_rel(rel: str | None) -> bool:
                        r = (rel or "").replace("\\", "/")
                        if any(m in r for m in noise_markers):
                            return True
                        return any(r.endswith(s) for s in noise_suffixes)

                    pop = {"total_entities": av.num_rows}
                    domain_tagged = category_tagged = 0
                    pending = first_party = noise_unq = 0
                    fp_prefixes = ("batho.", "self.", "db.", "..models.")
                    for r in av.to_pylist():
                        raw_md = r.get("metadata_json")
                        meta: dict[str, Any] = {}
                        if raw_md:
                            try:
                                meta = json.loads(raw_md)
                            except (ValueError, TypeError):
                                meta = {}
                        if meta.get("bsg.domain"):
                            domain_tagged += 1
                        if meta.get("bsg.category"):
                            category_tagged += 1
                        if r["entity_id"] in quarantined_ids:
                            continue
                        if (str(r.get("entity_type") or "").upper() == "EXTERNAL_SYMBOL"
                                and meta.get("stub_resolution_state") == "pending"):
                            pending += 1
                            nm = str(r.get("name") or "")
                            if any(nm.startswith(p) for p in fp_prefixes):
                                first_party += 1
                        if _is_noise_rel(file_by_id.get(int(r.get("file_id", -1)))):
                            noise_unq += 1
                    pop.update({
                        "pending_stubs": pending,
                        "pending_stubs_first_party_looking": first_party,
                        "missing_domain": pop["total_entities"] - domain_tagged,
                        "missing_category": pop["total_entities"] - category_tagged,
                        "unquarantined_noise": noise_unq,
                    })
                    plugins_report["population_after"] = pop
                    hits = dict(apply_result.rule_hits or {})
                    ordered_hits = sorted(hits.items(), key=lambda kv: (-kv[1], kv[0]))
                    plugins_report["rule_hits"] = [
                        {"rule_id": k, "hits": v} for k, v in ordered_hits[:50]]
                    if len(ordered_hits) > 50:
                        plugins_report["rule_hits_truncated"] = True
                except Exception as exc:
                    plugins_report["population_after_error"] = str(exc)

        # ---- Stage 2: communities apply (only when decisions exist) -------
        if not skip_communities:
            from batho.cli.communities import run_communities_apply
            from batho.modules.agent_layer import decisions_dir
            from batho.modules.agent_layer.decision_fragments import collect_fragments
            dp = (
                confined_decisions_path
                if confined_decisions_path is not None
                else decisions_dir(root) / "decisions.json"
            )
            # Task 25: fragments alone are apply-worthy (fragment-only applies).
            if dp.exists() or collect_fragments(root):
                ca = run_communities_apply(
                    root,
                    decisions_path=dp,
                    dry_run=dry_run,
                    source=source,
                    model=model,
                )
                status = ca.get("status")
                communities_report = {
                    "applied": status == "applied" and not dry_run,
                    "dry_run": dry_run,
                    "status": status,
                    "decisions_path": str(dp),
                }
                if status == "rejected":
                    communities_report["errors"] = ca.get("errors") or []
                elif status in ("noop", "dry_run", "applied"):
                    stats = ca.get("stats") or {}
                    communities_report.update({
                        "applied_entries": stats.get("applied", 0),
                        "already_applied": stats.get("already_applied", 0),
                        "skipped": stats.get("skipped", 0),
                        "fragments_merged": ca.get("fragments_merged", 0),
                        "fragment_counts": ca.get("fragment_counts") or {},
                        "stale": [
                            {"kind": o.get("kind"), "index": o.get("index"),
                             "reason": o.get("reason", "")}
                            for o in (stats.get("entry_outcomes") or [])
                            if o.get("outcome") == "stale"
                        ],
                        "errors": [],
                    })
                    if status == "dry_run":
                        communities_report["changed_rows"] = ca.get("changed_rows")
                elif status == "invalid_decisions":
                    communities_report["errors"] = [ca.get("error", "")]
            else:
                communities_report = {
                    "applied": False,
                    "skipped": True,
                    "reason": "no decisions file",
                    "decisions_path": str(dp),
                }

        # ---- Result --------------------------------------------------------
        runs = reader.get_all_runs()
        bundle_hash = None
        if runs:
            cr_row = reader.get_run_artifacts(runs[-1].get("run_uuid") or "") or {}
            try:
                cr_raw = cr_row.get("community_review_json")
                cr = json.loads(cr_raw) if cr_raw else None
            except (ValueError, TypeError):
                cr = None
            bundle_hash = (cr or {}).get("bundle_hash")

        communities_failed = (
            not skip_communities
            and not dry_run
            and communities_report.get("status") not in (None, "applied", "noop")
        )
        structured = {
            "validation": validation_report,
            "plugins": plugins_report,
            "communities": communities_report,
            "bundle_hash": bundle_hash,
            "dry_run": dry_run,
            "meta": {"repo": repo_name, "resolved_via": resolved_via},
        }
        stage_lines = []
        if not skip_plugins:
            stage_lines.append(f"- plugins: applied={plugins_report.get('applied')} (entities_updated={plugins_report.get('entities_updated')}, rules={plugins_report.get('rules_applied')})")
        if not skip_communities:
            stage_lines.append(f"- communities: status={communities_report.get('status', 'skipped')} (applied_entries={communities_report.get('applied_entries', 0)}, skipped={communities_report.get('skipped', 0)})")
        lines = [f"## Refine Apply{' (dry-run)' if dry_run else ''} — {repo_name}"] + stage_lines
        res = ToolResult(content=[TextContent(type="text", text="\n".join(lines))], structured_content=structured)
        if communities_failed:
            res = ToolResult(
                content=[TextContent(type="text", text="\n".join(lines) + f"\n\nError: communities stage reported '{communities_report.get('status')}' — see structured payload.")],
                structured_content=structured,
                is_error=True,
            )
        return _inject_banner(res, repo_name)

    @app.tool(
        title="Read Artifact Table",
        output_schema=_tool_output_schema(READ_ARTIFACT_TABLE_OUTPUT_SCHEMA),
        meta=_tool_meta("refinement", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def read_artifact_table(
        repo: str | None = None,
        table: str = "agent_views",
        describe: bool = False,
        columns: list[str] | None = None,
        where: dict[str, Any] | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> ToolResult:
        """Get raw rows from an artifact table with projection, one predicate, and hard caps — the Level-2 escape hatch behind the bespoke tools.

        USE only when the bespoke tools cannot express the need (refine_report
        for loop state, get_communities for community bundles,
        profile_entities for aggregations — those return the engine's
        computed truth; this returns raw rows). Call with describe=true
        FIRST to learn the schema — never guess column names. DO NOT USE for
        aggregations (the tool never groups — that is profile_entities), for
        single-entity lookup (get_entity), or for graph traversal
        (graph_query). Returns {rows, total_unfiltered, truncated,
        columns_returned}; row cap 1000; metadata_json is parsed only when
        explicitly requested via columns; describe=true returns
        {tables: [{table, columns, row_count}]} instead of rows.

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            table: Allowlisted logical table: agent_views | file_tracking | communities | rels_views | runs | run_artifacts | storage_views | workspace_manifests — or "all" with describe=true.
            describe: Return the schema (column names + Arrow types + row counts) instead of rows; ignores columns/where/limit/offset.
            columns: Column projection (unknown columns are rejected with the available list). metadata_json is parsed to a dict only when requested here.
            where: Single predicate {column, op, value}; op: eq | neq | lt | gt | starts_with | is_null | not_null. No conjunctive queries — need one? ask for a bespoke tool.
            limit: Row cap, clamped to 1000 (default 200).
            offset: Row offset after the predicate, before the cap.
        """
        allowlist = (
            "agent_views", "file_tracking", "communities", "rels_views",
            "runs", "run_artifacts", "storage_views", "workspace_manifests",
        )
        if table not in allowlist and not (describe and table == "all"):
            return err(
                f"Table '{table}' is not allowlisted.",
                error_type=CLIENT_ERROR,
                hint=f"Allowed tables: {list(allowlist)} (or 'all' with describe=true).",
            )
        ops_allowed = {"eq", "neq", "lt", "gt", "starts_with", "is_null", "not_null"}
        if where is not None:
            if not isinstance(where, dict) or "column" not in where or where.get("op") not in ops_allowed:
                return err(
                    f"Invalid where predicate: {where!r}.",
                    error_type=CLIENT_ERROR,
                    hint=f"Needs {{column, op, value}} with op in {sorted(ops_allowed)} "
                         "(value not required for is_null/not_null).",
                )
        try:
            repo_name, reader, resolved_via = _resolve_repo(repo, default_root)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = _artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error
        entry = registry.get(repo_name) if registry else None
        if entry:
            artifact_err = _check_artifact_for_repo(entry)
            if artifact_err:
                return err(artifact_err, error_type=EXTERNAL_ERROR, hint="Run 'batho build' first to create the artifact.")

        import pyarrow.compute as pc

        # ---- describe mode: schema discovery, never guess columns ---------
        if describe:
            describe_tables = list(allowlist) if table == "all" else [table]
            sections: list[dict[str, Any]] = []
            for t in describe_tables:
                try:
                    t_src = reader.read_table(t)
                except Exception:
                    sections.append({"table": t, "error": "table unavailable in this artifact"})
                    continue
                cols = [
                    {"name": name, "type": str(t_src.schema.field(name).type)}
                    for name in t_src.schema.names
                ]
                section: dict[str, Any] = {
                    "table": t,
                    "columns": cols,
                    "row_count": t_src.num_rows,
                }
                if t == "run_artifacts":
                    section["payload_guarded"] = True
                    section["note"] = (
                        "multi-MB *_json payload columns are excluded from the "
                        "default view — project them explicitly via columns"
                    )
                sections.append(section)
            structured = {
                "tables": sections,
                "meta": {
                    "repo": repo_name,
                    "resolved_via": resolved_via,
                    "describe": True,
                    "pagination": _pagination_block(
                        limit=len(sections),
                        offset=0,
                        total=len(sections),
                        returned=len(sections),
                    ),
                },
            }
            lines = []
            for s in sections:
                if "error" in s:
                    lines.append(f"- {s['table']}: {s['error']}")
                    continue
                names = ", ".join(c["name"] for c in s["columns"])
                guard = " (payload-guarded)" if s.get("payload_guarded") else ""
                lines.append(f"- {s['table']} ({s['row_count']} rows){guard}: {names}")
            res = ToolResult(
                content=[TextContent(type="text", text=(
                    f"## Artifact schema — {repo_name}\n\n" + "\n".join(lines)
                ))],
                structured_content=structured,
            )
            return _inject_banner(res, repo_name)

        src = reader.read_table(table)
        if src.num_rows == 0:
            empty_limit = max(1, min(int(limit), 1000))
            empty_offset = max(0, int(offset))
            structured = {
                "rows": [], "total_unfiltered": 0, "truncated": False,
                "columns_returned": [],
                "meta": {
                    "repo": repo_name,
                    "resolved_via": resolved_via,
                    "table": table,
                    "offset": empty_offset,
                    "limit": empty_limit,
                    "pagination": _pagination_block(
                        limit=empty_limit,
                        offset=empty_offset,
                        total=0,
                        returned=0,
                    ),
                },
            }
            res = ToolResult(content=[TextContent(type="text", text=f"## {table} — empty")], structured_content=structured)
            return _inject_banner(res, repo_name)

        schema_names = list(src.schema.names)
        if columns:
            unknown = [c for c in columns if c not in schema_names]
            if unknown:
                return err(
                    f"Unknown columns: {unknown}.",
                    error_type=CLIENT_ERROR,
                    hint=f"Available columns in {table}: {schema_names}",
                )

        filtered = src
        if where:
            col = where["column"]
            if col not in schema_names:
                return err(
                    f"Unknown where column '{col}'.",
                    error_type=CLIENT_ERROR,
                    hint=f"Available columns in {table}: {schema_names}",
                )
            op, value = where["op"], where.get("value")
            col_arr = filtered.column(col)
            # Type-aware predicate teaching (run-3: `absorbed_into neq ""`
            # crashed with a raw pyarrow kernel error — int32 vs string).
            # A mismatch must be a teaching error, never a kernel traceback.
            if op not in ("is_null", "not_null") and value is not None:
                import pyarrow as pa
                col_type = src.schema.field(col).type
                type_name = str(col_type)
                is_str = pa.types.is_string(col_type) or pa.types.is_large_string(col_type)
                is_num = pa.types.is_integer(col_type) or pa.types.is_floating(col_type)
                mismatches: list[str] = []
                if is_str and not isinstance(value, str):
                    mismatches.append(
                        f"column '{col}' is {type_name} — pass a string operand "
                        f"(or use is_null/not_null)")
                elif is_num and isinstance(value, str):
                    mismatches.append(
                        f"column '{col}' is {type_name} — pass a number, not a string "
                        f"(or use is_null/not_null for absence checks)")
                elif pa.types.is_boolean(col_type) and not isinstance(value, bool):
                    mismatches.append(
                        f"column '{col}' is boolean — pass true/false")
                if op == "starts_with" and not is_str:
                    mismatches.append(
                        f"starts_with requires a string column; '{col}' is {type_name}")
                if mismatches:
                    return err(
                        f"Type mismatch in where predicate: {mismatches[0]}",
                        error_type=CLIENT_ERROR,
                        hint=f"Call with describe=true to see column types; "
                             f"available columns in {table}: {schema_names}",
                    )
            if op == "eq":
                filtered = filtered.filter(pc.equal(col_arr, value))
            elif op == "neq":
                filtered = filtered.filter(pc.not_equal(col_arr, value))
            elif op == "lt":
                filtered = filtered.filter(pc.less(col_arr, value))
            elif op == "gt":
                filtered = filtered.filter(pc.greater(col_arr, value))
            elif op == "starts_with":
                filtered = filtered.filter(pc.starts_with(col_arr, str(value)))
            elif op == "is_null":
                filtered = filtered.filter(pc.is_null(col_arr))
            elif op == "not_null":
                filtered = filtered.filter(pc.not_null(col_arr))

        total_unfiltered = filtered.num_rows
        limit_clamped = max(1, min(int(limit), 1000))
        offset_clamped = max(0, int(offset))
        window = filtered.slice(offset_clamped, limit_clamped)

        # Projection. run_artifacts payload columns are opt-in only — the
        # default view is metadata (run_uuid, created_at), never the blobs.
        heavy = {"run_artifacts"} and table == "run_artifacts"
        payload_cols = {c for c in schema_names if c.endswith("_json") and c != "metadata_json"}
        if columns:
            proj = columns
        elif heavy:
            proj = [c for c in schema_names if c not in payload_cols]
        else:
            proj = schema_names

        rows = window.select(proj).to_pylist()
        if "metadata_json" in proj:
            parsed = []
            for r in rows:
                raw = r.get("metadata_json")
                if isinstance(raw, str):
                    try:
                        r["metadata_json"] = json.loads(raw)
                    except (ValueError, TypeError):
                        pass
                parsed.append(r)
            rows = parsed

        pagination = _pagination_block(
            limit=limit_clamped,
            offset=offset_clamped,
            total=total_unfiltered,
            returned=len(rows),
        )
        truncated = pagination["truncated"]
        structured = {
            "rows": rows,
            "total_unfiltered": total_unfiltered,
            "truncated": truncated,
            "columns_returned": proj,
            "meta": {
                "repo": repo_name,
                "resolved_via": resolved_via,
                "table": table,
                "offset": offset_clamped,
                "limit": limit_clamped,
                "pagination": pagination,
            },
        }
        # Task: rows must be VISIBLE in text — a header-only text payload
        # made the L2 escape hatch blind (the 3rd-run "omitting rows" report:
        # the agent saw "30 rows" and zero rows). Render the first 20 rows
        # compactly; the full set stays in structured_content.
        def _fmt_cell(v: Any) -> str:
            s = v if isinstance(v, str) else json.dumps(v, default=str)
            return s if len(s) <= 80 else s[:77] + "..."

        text_rows = [
            " | ".join(f"{k}={_fmt_cell(v)}" for k, v in r.items())
            for r in rows[:20]
        ]
        body = "\n".join(text_rows) if text_rows else "(no rows)"
        tail = ""
        if len(rows) > 20:
            tail = f"\n(+{len(rows) - 20} more rows in structured_content.rows)"
        elif truncated:
            tail = "\n(more rows available — raise limit or paginate via offset)"
        res = ToolResult(
            content=[TextContent(type="text", text=(
                f"## {table} — {len(rows)} rows "
                f"(of {total_unfiltered} after filter; truncated: {truncated})\n\n"
                f"{body}{tail}"
            ))],
            structured_content=structured,
        )
        return _inject_banner(res, repo_name)

    # -------------------------------------------------------------------
    # Phase 1 New Tools
    # -------------------------------------------------------------------

    @app.tool(
        title="Batho Status",
        output_schema=_tool_output_schema(BATHO_STATUS_OUTPUT_SCHEMA),
        meta=_tool_meta("diagnostics", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def batho_status(repo: str | None = None) -> ToolResult:
        """Show artifact and watcher status for one or all repos.

        USE FIRST in any session to verify the artifact exists and is fresh
        (staleness banner, sync state, run count) before running graph queries.
        DO NOT USE for code structure questions (use graph tools) or to change
        state (it is read-only). Returns per-repo artifact presence, run count,
        latest run, watcher state, and pending files.

        Args:
            repo: Name of the registered repo. If None, shows status for all repos.
        """
        entries: list[RepoEntry] = []
        if repo:
            e = registry.get(repo) if registry else None
            if not e and default_root:
                e = RepoEntry(name="default", path=default_root)
            if not e:
                return err(f"Repo '{repo}' not found.", error_type=CLIENT_ERROR, hint="Call list_repos to see registered repos.")
            entries = [e]
        elif registry:
            entries = registry.list_all()
        elif default_root:
            entries = [RepoEntry(name="default", path=default_root)]

        if not entries:
            return err("No repos registered or root specified.", error_type=CLIENT_ERROR, hint="Call add_repo to register a repository.")

        watcher_status = watcher.status() if watcher else {}
        resolved_default, resolved_via = (registry.resolve_default() if registry else (None, "none"))
        sticky_default = registry.default_name() if registry else None
        results = []
        lines = ["## Batho System Status", ""]

        primary_entry = None
        if repo:
            primary_entry = entries[0]
        elif resolved_default is not None:
            primary_entry = next(
                (e for e in entries if e.name == resolved_default.name), None
            )
        if primary_entry is None:
            primary_entry = next(
                (e for e in entries if RepoRegistry.has_artifact(e)), entries[0]
            )
        health_reader: BathoBundleReader | None = None

        for entry in entries:
            is_primary = entry is primary_entry
            has_art = RepoRegistry.has_artifact(entry)
            run_count = 0
            latest_run_uuid = None
            unindexed_count = 0
            dangling_edges = None
            if has_art:
                try:
                    r = _pool.get_by_repo(entry.name) if registry and registry.get(entry.name) else _pool.get_by_root(entry.path)
                    if is_primary:
                        health_reader = r
                    runs = r.get_all_runs()
                    run_count = len(runs)
                    if runs:
                        latest_run_uuid = runs[-1].get("run_uuid")
                    # Coverage + resolution-quality surface: unindexed files
                    # (oversize/binary skips) and the dangling-edge ratio.
                    tracking = r.get_all_file_tracking()
                    unindexed_count = sum(
                        1 for tr in tracking.values()
                        if not tr.get("is_indexed", False)
                    )
                    rels = r.read_table("rels_views")
                    if rels.num_rows > 0:
                        dangling = pc.sum(pc.cast(
                            pc.starts_with(rels.column("target_id"), "unresolved:"),
                            pa.int64(),
                        )).as_py() or 0
                        dangling_edges = {
                            "count": dangling,
                            "pct": round(100 * dangling / rels.num_rows, 1),
                        }
                except Exception:
                    pass

            ws = watcher_status.get(entry.name, {})
            is_watching = ws.get("watching", entry.watch)
            sync_state = ws.get("sync_state", entry.sync_state)
            pending_files = ws.get("pending_files", [])
            watch_mode = ws.get("mode", getattr(entry, "watch_mode", "auto"))
            oldest_age = ws.get("oldest_pending_age_s", 0)
            last_flush_reason = ws.get("last_flush_reason")
            vcs_op_hold = ws.get("vcs_op_hold", False)
            last_synced = entry.last_synced

            status_icon = "✓" if sync_state == "idle" else ("⏳" if sync_state in ("pending", "patching") else "❌")
            is_default = resolved_default is not None and entry.name == resolved_default.name
            default_tag = " — ← default" if is_default else ""
            lines.append(f"### {entry.name} ({status_icon} {sync_state}){default_tag}")
            lines.append(f"- Path: `{entry.path}`")
            lines.append(f"- Artifact: {'✓ present' if has_art else '✗ missing'} ({run_count} runs, latest: `{latest_run_uuid or 'N/A'}`)")
            if unindexed_count:
                lines.append(f"- Unindexed files: {unindexed_count}")
            if dangling_edges is not None:
                lines.append(f"- Dangling edges: {dangling_edges['count']} ({dangling_edges['pct']}%)")
            lines.append(f"- Watcher: {'✓ active' if is_watching else '✗ inactive'} (mode: {watch_mode}, debounce: {entry.debounce_ms}ms)")
            if pending_files:
                age_str = f", oldest {oldest_age}s ago" if oldest_age else ""
                lines.append(f"- Pending files ({len(pending_files)}{age_str}): {', '.join(pending_files[:5])}{'...' if len(pending_files) > 5 else ''}")
            if vcs_op_hold:
                lines.append("- Git operation in progress — re-index deferred")
            if last_flush_reason:
                lines.append(f"- Last flush: {last_flush_reason}")
            if last_synced:
                lines.append(f"- Last synced: {last_synced}")
            lines.append("")

            results.append({
                "repo": entry.name,
                "path": entry.path,
                "has_artifact": has_art,
                "default": is_default,
                "run_count": run_count,
                "latest_run_uuid": latest_run_uuid,
                "unindexed_files": unindexed_count,
                "dangling_edges": dangling_edges,
                "watching": is_watching,
                "watch_mode": watch_mode,
                "sync_state": sync_state,
                "pending_sync_files": pending_files,
                "oldest_pending_age_s": oldest_age,
                "last_flush_reason": last_flush_reason,
                "vcs_op_hold": vcs_op_hold,
                "last_synced": last_synced,
                "debounce_ms": entry.debounce_ms,
            })

        if health_reader is None and primary_entry is not None and RepoRegistry.has_artifact(primary_entry):
            try:
                health_reader = (
                    _pool.get_by_repo(primary_entry.name)
                    if registry and registry.get(primary_entry.name)
                    else _pool.get_by_root(primary_entry.path)
                )
            except Exception:
                health_reader = None

        health_root = primary_entry.path if primary_entry is not None else None
        identity = status_artifact_identity(health_reader)
        coverage = status_metadata_coverage(health_reader, root=health_root)
        reconciliation = status_reconcile_counts(health_reader)
        from batho import __version__ as batho_version
        server_block = status_server_status(
            batho_version,
            status_server_state.get("tool_count", 0),
            status_server_state.get("transport", "stdio"),
        )
        structured = {
            "repos": results,
            "total": len(results),
            "sticky_default": sticky_default,
            "resolved_via": resolved_via,
            "artifact_schema_version": identity["artifact_schema_version"],
            "generation": identity["generation"],
            "active_tables": status_active_tables(health_reader),
            "count_reconciliation": reconciliation,
            "metadata_coverage": coverage,
            "refinement": status_refinement_status(health_root),
            "server": server_block,
        }
        return ToolResult(content=[TextContent(type="text", text="\n".join(lines).strip())], structured_content=structured)

    @app.tool(
        title="Batho List Runs",
        output_schema=_tool_output_schema(BATHO_LIST_RUNS_OUTPUT_SCHEMA),
        meta=_tool_meta("diagnostics", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def batho_list_runs(
        repo: str | None = None,
        limit: int = 20,
    ) -> ToolResult:
        """List patch/build run IDs for a repo.

        USE to discover run history before get_delta / batho_history (pick a
        run_id) or to confirm a patch advanced the artifact generation.
        DO NOT USE for change contents (use get_delta) or artifact freshness
        (use batho_status). Returns run UUIDs, types, timestamps, and git
        commits.

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            limit: Maximum runs to return. Default: 20.
        """
        try:
            repo_name, reader, resolved_via = _resolve_repo(repo, default_root)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = _artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error

        runs = reader.get_all_runs()
        if not runs:
            return err("No runs found in artifact.", error_type=EXTERNAL_ERROR, hint="Run 'batho build' first.")

        recent_runs = runs[-limit:][::-1]
        lines = [f"## Run History for `{repo_name}` ({len(runs)} total runs)", ""]
        structured_runs = []
        for r in recent_runs:
            ruid = r.get("run_uuid", "")
            # No run_type column in RUNS_SCHEMA — derive from the run_uuid
            # prefix (patch_*, build_*, plugins_apply_*).
            if ruid.startswith("plugins_apply_"):
                rtype = "plugins_apply"
            else:
                rtype = ruid.split("_", 1)[0] if "_" in ruid else "unknown"
            started = r.get("started_at", "")
            commit = r.get("git_commit", "")
            lines.append(f"- `{ruid}` [{rtype}] {started} (commit: {commit or 'N/A'})")
            structured_runs.append({
                "run_uuid": ruid,
                "run_type": rtype,
                "started_at": started,
                "completed_at": r.get("completed_at"),
                "git_commit": commit,
            })

        structured = {
            "repo": repo_name,
            "runs": structured_runs,
            "total_runs": len(runs),
            "resolved_via": resolved_via,
            "meta": {
                "pagination": _pagination_block(
                    limit=limit,
                    offset=0,
                    total=len(runs),
                    returned=len(structured_runs),
                ),
            },
        }
        return ToolResult(content=[TextContent(type="text", text="\n".join(lines))], structured_content=structured)

    # -------------------------------------------------------------------
    # Phase 2 New Tools (Command-as-Tools)
    # -------------------------------------------------------------------


    @app.tool(
        title="Batho Build",
        output_schema=_tool_output_schema(BATHO_BUILD_OUTPUT_SCHEMA),
        meta=_tool_meta("admin", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=True, destructiveHint=True),
    )
    async def batho_build(
        repo: str | None = None,
        full: bool = False,
        max_workers: int | None = None,
        max_file_size_kb: int | None = None,
        graph_backend: str | None = None,
    ) -> ToolResult:
        """Run a full index build for a repository.

        USE when no .batho artifact exists or a full rebuild was requested —
        creates the complete code graph in .batho/artifact/. DO NOT USE for
        routine file changes (use batho_patch for incremental updates) or when
        the artifact just needs refreshing. Prefer the CLI (`batho build`) for
        interactive sessions; this Tier-3 tool is disabled by default. Returns
        run_id, entity/relationship/file counts, and duration.

        Args:
            repo: Name of the registered repo or root path. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            full: Force a complete rebuild even if an artifact already exists.
            max_workers: Maximum worker threads for indexing.
            max_file_size_kb: Skip files larger than this size in KB.
            graph_backend: Graph engine backend ('networkx').
        """
        try:
            root_path, repo_name, _resolved_via = _resolve_lifecycle_target(repo, default_root, registry)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Specify a repo parameter or start server with --root.")

        from batho.orchestrator.build import run_build, BuildOptions

        try:
            options = BuildOptions(
                root=Path(root_path),
                force_full=full,
                max_workers=max_workers,
                max_file_size_kb=max_file_size_kb,
                graph_backend=graph_backend,
            )
            # run_build already acquires InterProcessLock internally on
            # <root>/.batho/batho.lock, so no outer lock is needed here.
            res = await asyncio.to_thread(run_build, options)
            _pool.invalidate(repo_name, root_path=root_path)
            res_dict = _as_dict(res)

            if not res_dict.get("success", False):
                msgs = res_dict.get("warnings") or ["Build failed"]
                return err(f"Build failed: {'; '.join(msgs)}", error_type=EXTERNAL_ERROR)

            if "already_built" in res_dict.get("warnings", []):
                msg = f"Repository at `{root_path}` already has an artifact. Use `full=True` to force rebuild or `batho_patch` for incremental updates."
                return ToolResult(content=[TextContent(type="text", text=msg)], structured_content=res_dict)

            entity_count = res_dict.get("entity_count", 0)
            rel_count = res_dict.get("relationship_count", 0)
            run_id = res_dict.get("run_id", "")
            file_count = res_dict.get("file_count", 0)

            markdown = f"## Build Completed Successfully\n\n- Repo: `{repo_name}` (`{root_path}`)\n- Run ID: `{run_id}`\n- Entities: {entity_count}\n- Relationships: {rel_count}\n- Files indexed: {file_count}"
            structured = {
                "success": True,
                "repo": repo_name,
                "run_id": run_id,
                "entity_count": entity_count,
                "relationship_count": rel_count,
                "file_count": file_count,
                "duration_ms": res_dict.get("duration_ms", 0),
            }
            return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
        except Exception as exc:
            LOGGER.error("batho_build_failed", repo=repo_name, error=str(exc))
            return err(f"Build failed: {exc}", error_type=EXTERNAL_ERROR, hint="Check permissions and repository integrity.")

    @app.tool(
        title="Batho Patch",
        output_schema=_tool_output_schema(BATHO_PATCH_OUTPUT_SCHEMA),
        meta=_tool_meta("admin", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=True, destructiveHint=True, idempotentHint=True),
    )
    async def batho_patch(
        repo: str | None = None,
        max_file_size_kb: int | None = None,
        graph_backend: str | None = None,
    ) -> ToolResult:
        """Run an incremental patch on an existing artifact.

        USE after editing files to update the code graph — content hashing
        detects changed files and updates only those. DO NOT USE on unbuilt
        repositories (run batho_build first) or as a substitute for a full
        rebuild when the artifact is corrupt (use batho_fix / batho_build
        full=True). Prefer the CLI (`batho patch`) when Tier-3 tools are
        disabled. Returns changed-file counts and the new run_id; follow up
        with get_delta to review what changed.

        Note: If the watcher engine is running (default), it auto-patches on file
        changes. Only call this manually if the watcher is off (--no-watch) or
        to force a refresh. May block briefly if the watcher is mid-patch.

        Args:
            repo: Name of the registered repo or root path. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            max_file_size_kb: Skip files larger than this size in KB.
            graph_backend: Graph engine backend.
        """
        try:
            root_path, repo_name, _resolved_via = _resolve_lifecycle_target(repo, default_root, registry)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Specify a repo parameter or start server with --root.")

        artifact_dir = resolve_bundle_dir(root_path)
        if not artifact_dir.exists():
            return err(f"No artifact found at {artifact_dir}.", error_type=EXTERNAL_ERROR, hint="Run batho_build first to create the initial artifact.")

        LOGGER.info(
            "mcp_tool_invocation",
            tool="batho_patch",
            repo=repo_name,
            principal="mcp-client",
            timestamp=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        )

        from batho.orchestrator.patch import run_patch, PatchOptions

        try:
            options = PatchOptions(
                root=Path(root_path),
                max_file_size_kb=max_file_size_kb,
                graph_backend=graph_backend,
            )
            # run_patch already acquires InterProcessLock internally on
            # <root>/.batho/batho.lock, so no outer lock is needed here.
            res = await asyncio.to_thread(run_patch, options)
            _pool.invalidate(repo_name, root_path=root_path)
            res_dict = _as_dict(res)

            if not res_dict.get("success", False):
                msgs = res_dict.get("warnings") or ["Patch failed"]
                return err(f"Patch failed: {'; '.join(msgs)}", error_type=EXTERNAL_ERROR)

            changes_applied = res_dict.get("changes_applied", 0)
            run_id = res_dict.get("run_id", "")

            if changes_applied == 0:
                markdown = f"## Patch Check\n\nNo changes detected in `{repo_name}`."
            else:
                added = res_dict.get("added", 0)
                modified = res_dict.get("modified", 0)
                deleted = res_dict.get("deleted", 0)
                markdown = f"## Patch Applied Successfully\n\n- Repo: `{repo_name}`\n- Run ID: `{run_id}`\n- Files changed: {changes_applied} (Added: {added}, Modified: {modified}, Deleted: {deleted})\n- Nodes: +{res_dict.get('nodes_added', 0)}, -{res_dict.get('nodes_removed', 0)}, ~{res_dict.get('nodes_modified', 0)}"

            structured = {
                "success": True,
                "repo": repo_name,
                "run_id": run_id,
                "changes_applied": changes_applied,
                "added": res_dict.get("added", 0),
                "modified": res_dict.get("modified", 0),
                "deleted": res_dict.get("deleted", 0),
                "nodes_added": res_dict.get("nodes_added", 0),
                "nodes_removed": res_dict.get("nodes_removed", 0),
                "nodes_modified": res_dict.get("nodes_modified", 0),
                "nodes_renamed": res_dict.get("nodes_renamed", 0),
                "duration_ms": res_dict.get("duration_ms", 0),
            }
            return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
        except Exception as exc:
            LOGGER.error("batho_patch_failed", repo=repo_name, error=str(exc))
            return err(f"Patch failed: {exc}", error_type=EXTERNAL_ERROR, hint="Run batho_build if artifact is corrupted.")

    VALID_EXPORT_VIEWS = {"storage", "agent", "overview", "files", "symbols", "dependencies", "delta", "rel"}

    @app.tool(
        title="Batho Export",
        output_schema=_tool_output_schema(BATHO_EXPORT_OUTPUT_SCHEMA),
        meta=_tool_meta("admin", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=True, destructiveHint=True),
    )
    async def batho_export(
        repo: str | None = None,
        view: str = "storage",
        output: str | None = None,
        index_id: str | None = None,
        filter_pattern: str | None = None,
        category: str = "all",
        token_budget: int | None = None,
        json_mode: bool = True,
        include_relationships: bool = False,
    ) -> ToolResult:
        """Export a JSON view or Pack artifact from the code graph.

        USE for bulk export of graph data (storage/agent/overview/files/
        symbols/dependencies/delta/rel views) to JSON or a transport ZIP pack.
        DO NOT USE for single entity lookup (use get_entity or graph_query) or
        routine querying — this is a bulk/admin operation, disabled by default.
        Returns the output path and (for small JSON views) inline content.

        Args:
            repo: Name of the registered repo or root path.
            view: View type to export ('storage', 'agent', 'overview', 'files', 'symbols', 'dependencies', 'delta', 'rel'). Default: 'storage'.
            output: Path to write the output JSON or ZIP file.
            index_id: Specific index ID.
            filter_pattern: Glob pattern to filter exported files/nodes.
            category: Node category filter.
            token_budget: Maximum tokens for inline export content.
            json_mode: If True (default), export JSON view. If False, export ZIP pack.
            include_relationships: Include relationships in JSON export.
        """
        if view.lower() not in VALID_EXPORT_VIEWS:
            return err(f"Invalid view '{view}'. Must be one of {sorted(VALID_EXPORT_VIEWS)}.", error_type=CLIENT_ERROR)

        try:
            root_path, repo_name, _resolved_via = _resolve_lifecycle_target(repo, default_root, registry)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Specify a repo parameter or start server with --root.")

        from batho.orchestrator.export import run_export, ExportOptions

        try:
            out_path = sanitize_path(output, base_dir=root_path, allow_absolute=False) if output else None
        except PathSecurityError as exc:
            return err(f"Output path rejected: {exc}", error_type=CLIENT_ERROR,
                        hint="Output must be a relative path under the repo root.")
        try:
            options = ExportOptions(
                root=Path(root_path),
                view=view,
                output=out_path,
                filter_pattern=filter_pattern,
                category=category,
                index_id=index_id,
                token_budget=token_budget,
                include_relationships=include_relationships,
                pack=not json_mode,
            )
            res = await asyncio.to_thread(run_export, options)
            res_dict = _as_dict(res)

            if not res_dict.get("success", False):
                errs = res_dict.get("errors", ["Unknown export error"])
                return err(f"Export failed: {'; '.join(errs)}", error_type=EXTERNAL_ERROR)

            out_file = res_dict.get("output_path")
            target_file = str(out_file) if out_file else (str(out_path) if out_path else None)
            if json_mode and target_file and Path(target_file).exists():
                try:
                    target_path = Path(target_file)
                    file_size = target_path.stat().st_size
                    MAX_EXPORT_READ_BYTES = 1_000_000
                    if file_size > MAX_EXPORT_READ_BYTES:
                        toks = file_size // 4
                        if token_budget and toks > token_budget:
                            markdown = f"## Export Completed\n\nOutput saved to file `{target_file}` ({toks} tokens exceeds budget of {token_budget})."
                        else:
                            markdown = f"## Export Completed\n\nOutput saved to file `{target_file}` ({file_size} bytes). File is too large to return in the message ({MAX_EXPORT_READ_BYTES} byte cap)."
                        structured = {"success": True, "output_path": target_file, "file_size": file_size, "tokens": toks}
                        return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
                    content_text = target_path.read_text(encoding="utf-8")
                    toks = estimate_tokens(content_text)
                    if token_budget and toks > token_budget:
                        markdown = f"## Export Completed\n\nOutput saved to file `{target_file}` ({toks} tokens exceeds budget of {token_budget})."
                        structured = {"success": True, "output_path": target_file, "tokens": toks}
                    else:
                        markdown = f"## Export Result\n\n```json\n{content_text[:5000]}\n```" + ("\n...(content truncated for display)..." if len(content_text) > 5000 else "")
                        structured = {"success": True, "output_path": target_file, "data": res_dict}
                    return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
                except Exception:
                    pass

            markdown = f"## Export Completed\n\nArtifact saved to `{target_file or 'configured path'}`."
            structured = {"success": True, "output_path": target_file, "result": res_dict}
            return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
        except Exception as exc:
            LOGGER.error("batho_export_failed", repo=repo_name, error=str(exc))
            return err(f"Export failed: {exc}", error_type=EXTERNAL_ERROR, hint="Check logs for details and retry.")

    @app.tool(
        title="Batho History",
        output_schema=_tool_output_schema(BATHO_HISTORY_OUTPUT_SCHEMA),
        meta=_tool_meta("diagnostics", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def batho_history(
        repo: str | None = None,
        run_id: str | None = None,
        entity_id: str | None = None,
        file_path: str | None = None,
        since: str | None = None,
    ) -> ToolResult:
        """Query node-level change history across runs, entities, or files.

        USE instead of git history for structural history — per-run change lists,
        single-entity history across runs, or per-file change history. Must
        provide exactly ONE of run_id, entity_id, or file_path. DO NOT USE for
        the latest patch delta (use get_delta) or line-level diffs (use git).
        Returns the matching change records with entity names and change kinds.

        Args:
            repo: Name of the registered repo.
            run_id: Fetch all file and node changes in a specific run.
            entity_id: Fetch historical changes for a single entity across runs.
            file_path: Fetch node changes for a specific file across runs.
            since: Run ID threshold when querying entity history (only with entity_id).
        """
        targets = [t for t in (run_id, entity_id, file_path) if t is not None]
        if len(targets) != 1:
            return err("Must specify exactly ONE of run_id, entity_id, or file_path.", error_type=CLIENT_ERROR, hint="Provide exactly one target parameter.")
        if since and not entity_id:
            return err("Parameter 'since' can only be used with 'entity_id'.", error_type=CLIENT_ERROR, hint="Remove 'since' or use it with 'entity_id'.")

        try:
            repo_name, reader, resolved_via = _resolve_repo(repo, default_root)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = _artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error

        if run_id:
            run_meta = reader.get_run(run_id)
            if not run_meta:
                return err(f"Run '{run_id}' not found.", error_type=CLIENT_ERROR)
            changes = _changelog_with_paths(reader, reader.get_file_changelog_raw(since_run_uuid=run_id))
            lines = [f"## Diff for Run `{run_id}`", ""]
            if not changes:
                lines.append("No node changes recorded for this run (node changelog is populated by patch runs; build/plugins_apply runs may have no per-node changelog — use batho_list_runs/batho_status).")
            else:
                by_kind = defaultdict(list)
                for c in changes:
                    by_kind[c.get("change_kind", "unknown")].append(c)
                for kind in ("added", "removed", "modified", "renamed"):
                    items = by_kind[kind]
                    if items:
                        lines.append(f"### {kind.capitalize()} ({len(items)})")
                        for item in sorted(items, key=lambda x: (x.get("file_path", ""), x.get("entity_name", ""))):
                            lines.append(f"- [{item.get('entity_type')}] **{item.get('entity_name')}** in `{item.get('file_path')}` (`{item.get('entity_id')}`)")
            structured = {"run_id": run_id, "changes": changes}

        elif entity_id:
            since_completed_at = None
            if since:
                srun = reader.get_run(since)
                if not srun:
                    return err(f"Run '{since}' not found.", error_type=CLIENT_ERROR)
                since_completed_at = srun.get("completed_at")
            history = _changelog_with_paths(
                reader,
                reader.get_file_node_history(
                    entity_id,
                    since_completed_at=since_completed_at,
                    since_run_uuid=since,
                ),
            )[:50]
            lines = [f"## History for Entity `{entity_id}`", ""]
            if not history:
                lines.append("No history found for entity (node history is recorded by patch runs; use batho_list_runs/batho_status to inspect build/plugins_apply runs).")
            else:
                for entry in history:
                    lines.append(f"- `{entry.get('base_run_uuid')}` → `{entry.get('run_uuid')}` [{entry.get('change_kind')}]")
            structured = {"entity_id": entity_id, "history": history}

        else:  # file_path
            norm_fp = _canonicalize_untrusted_path(str(file_path))
            results = _changelog_with_paths(reader, reader.get_file_changelog_raw(rel_path=norm_fp))
            lines = [f"## Node Changes for File `{norm_fp}`", ""]
            if not results:
                lines.append("No node changes found for this file (node changelog is recorded by patch runs; use batho_list_runs/batho_status for other run types).")
            else:
                for item in results:
                    lines.append(f"- [{item.get('change_kind')}] **{item.get('entity_name')}** [{item.get('entity_type')}] (`{item.get('base_run_uuid')}` → `{item.get('run_uuid')}`)")
            structured = {"file_path": norm_fp, "changes": results}

        history_items = structured.get("changes")
        if history_items is None:
            history_items = structured.get("history", [])
        history_total = len(history_items)
        structured["meta"] = {
            "resolved_via": resolved_via,
            "pagination": _pagination_block(
                limit=history_total,
                offset=0,
                total=history_total,
                returned=history_total,
            ),
        }
        return ToolResult(content=[TextContent(type="text", text="\n".join(lines))], structured_content=structured)

    @app.tool(
        title="Batho GC",
        output_schema=_tool_output_schema(BATHO_GC_OUTPUT_SCHEMA),
        meta=_tool_meta("admin", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=True),
    )
    async def batho_gc(
        repo: str | None = None,
        subcommand: str = "status",
        run_uuid: str | None = None,
        older_than: int | None = None,
    ) -> ToolResult:
        """Run garbage collection and maintenance on an artifact database.

        USE to prune old runs, vacuum storage, or remove orphan blobs
        (subcommands: status, run, runs, vacuum, orphans). DO NOT USE during
        active indexing operations, and do NOT use for routine queries — this
        is a destructive admin operation, disabled by default. Returns the GC
        subcommand result with a human-readable message.

        Args:
            repo: Name of the registered repo or root path.
            subcommand: GC action ('status', 'run', 'runs', 'vacuum', 'orphans'). Default: 'status'.
            run_uuid: Specific run UUID to prune (required if subcommand='run').
            older_than: Prune runs older than N days (required if subcommand='runs').
        """
        valid_subs = {"status", "run", "runs", "vacuum", "orphans"}
        if subcommand not in valid_subs:
            return err(f"Invalid subcommand '{subcommand}'. Must be one of {sorted(valid_subs)}.", error_type=CLIENT_ERROR)

        if subcommand == "run" and not run_uuid:
            return err("subcommand='run' requires run_uuid parameter.", error_type=CLIENT_ERROR)
        if subcommand == "runs" and older_than is None:
            return err("subcommand='runs' requires older_than parameter.", error_type=CLIENT_ERROR)

        try:
            root_path, repo_name, _resolved_via = _resolve_lifecycle_target(repo, default_root, registry)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Specify a repo parameter or start server with --root.")

        from batho.orchestrator.gc import run_gc, GCOptions

        try:
            options = GCOptions(
                root=Path(root_path),
                command=subcommand,
                run_uuid=run_uuid,
                older_than=older_than,
            )
            res = await asyncio.to_thread(_with_repo_lock, root_path, lambda: run_gc(options))
            _pool.invalidate(repo_name, root_path=root_path)
            res_dict = _as_dict(res)

            msg = res_dict.get("message", f"GC {subcommand} completed successfully.")
            markdown = f"## Garbage Collection: `{subcommand}`\n\n{msg}"
            structured = {"success": res_dict.get("success", True), "subcommand": subcommand, "result": res_dict}
            return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
        except Exception as exc:
            LOGGER.error("batho_gc_failed", repo=repo_name, error=str(exc))
            return err(f"GC failed: {exc}", error_type=EXTERNAL_ERROR, hint="Check logs for details and retry.")

    @app.tool(
        title="Batho Fix",
        output_schema=_tool_output_schema(BATHO_FIX_OUTPUT_SCHEMA),
        meta=_tool_meta("admin", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=True),
    )
    async def batho_fix(
        repo: str | None = None,
        deep: bool = False,
        dry_run: bool = False,
        target: str = "all",
        phase: int | None = None,
        parallel: bool = False,
    ) -> ToolResult:
        """Run integrity verification and repair on an artifact database.

        USE when the artifact is corrupt or fails to load — verifies bundle,
        state, blobs, and graph integrity, optionally repairing issues. Start
        with dry_run=True to inspect before modifying. DO NOT USE as a routine
        health check (use batho_status) or with dry_run=False before issues
        have been verified. Returns a markdown report plus issue/repair counts.

        Args:
            repo: Name of the registered repo.
            deep: Perform deep table-level structural checks.
            dry_run: Inspect issues without modifying the database.
            target: Target checks ('all', 'bundle', 'state', 'blobs', 'graph'). Default: 'all'.
            phase: Repair phase filter (1-4).
            parallel: Run checks in parallel threads.
        """
        valid_targets = {"all", "bundle", "state", "blobs", "graph"}
        if target not in valid_targets:
            return err(
                f"Invalid target '{target}'. Must be one of {sorted(valid_targets)}.",
                error_type=CLIENT_ERROR,
            )

        try:
            root_path, repo_name, _resolved_via = _resolve_lifecycle_target(repo, default_root, registry)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Specify a repo parameter or start server with --root.")

        artifact_dir = resolve_bundle_dir(root_path)
        if not artifact_dir.exists():
            return err(f"No artifact bundle found at {artifact_dir}.", error_type=EXTERNAL_ERROR)

        LOGGER.info(
            "mcp_tool_invocation",
            tool="batho_fix",
            repo=repo_name,
            principal="mcp-client",
            timestamp=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        )

        from batho.modules.integrity.engine import FixEngine
        from batho.modules.integrity.report import ReportGenerator

        def _run_fix_inner():
            engine = FixEngine(
                root=Path(root_path),
                deep_mode=deep,
                dry_run=dry_run,
                target=target,
                phase=phase,
                parallel=parallel,
                verbose=False,
            )
            result = engine.run()
            rep_gen = ReportGenerator(format="markdown")
            markdown_report = rep_gen.generate(result)
            return result, markdown_report

        def _run_fix_locked():
            return _with_repo_lock(root_path, _run_fix_inner)

        try:
            result, markdown_report = await asyncio.to_thread(_run_fix_locked)
            _pool.invalidate(repo_name, root_path=root_path)

            summary = getattr(result, "summary", None)
            repairs = getattr(result, "repairs", []) or []
            structured = {
                "success": True,
                "repo": repo_name,
                "issues_found": getattr(summary, "total_findings", 0) if summary else 0,
                "repaired": getattr(summary, "repairs_successful", 0) if summary else 0,
                "repairs_attempted": getattr(summary, "repairs_attempted", 0) if summary else 0,
                "checks_passed": getattr(summary, "checks_passed", 0) if summary else 0,
                "checks_failed": getattr(summary, "checks_failed", 0) if summary else 0,
                "checks_fixed": getattr(summary, "checks_fixed", 0) if summary else 0,
                "checks_skipped": getattr(summary, "checks_skipped", 0) if summary else 0,
                "repairs_count": len(repairs),
                "dry_run": dry_run,
            }
            return ToolResult(content=[TextContent(type="text", text=markdown_report)], structured_content=structured)
        except Exception as exc:
            LOGGER.error("batho_fix_failed", repo=repo_name, error=str(exc))
            return err(f"Fix failed: {exc}", error_type=EXTERNAL_ERROR, hint="Check logs for details and retry.")

    @app.tool(
        title="Batho Load",
        output_schema=_tool_output_schema(BATHO_LOAD_OUTPUT_SCHEMA),
        meta=_tool_meta("admin", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=True),
    )
    async def batho_load(
        artifact_path: str,
        repo: str | None = None,
        force: bool = False,
    ) -> ToolResult:
        """Unpack an artifact into .batho/artifact/ from a transport ZIP or unpacked artifact directory.

        USE to install a pre-built artifact received from another machine or
        CI (a Pack ZIP from batho_export json_mode=False), or to restore an
        unpacked artifact directory (for example `.batho` or `.batho/artifact`)
        produced by a build/copy. DO NOT USE on corrupted archives, and do NOT
        use when the artifact can be rebuilt locally (batho_build is cheaper).
        Returns the installed generation and table count.

        Args:
            artifact_path: Relative path (under the repo root) to the input ZIP
                transport file OR an unpacked artifact directory containing
                meta.json (e.g. `.batho` or `.batho/artifact`).
            repo: Name of the registered repo to install into.
            force: Overwrite existing artifact without prompting.
        """
        try:
            root_path, repo_name, _resolved_via = _resolve_lifecycle_target(repo, default_root, registry)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Specify a repo parameter or start server with --root.")

        try:
            zip_file = sanitize_path(artifact_path, base_dir=root_path, allow_absolute=False)
        except PathSecurityError as exc:
            return err(f"Artifact path rejected: {exc}", error_type=CLIENT_ERROR,
                        hint="artifact_path must be a relative path under the repo root.")
        if not zip_file.exists():
            return err(f"Artifact path not found: {artifact_path}", error_type=CLIENT_ERROR,
                        hint="Pass a repo-root-relative ZIP transport file or an unpacked artifact directory (e.g. .batho or .batho/artifact).")

        from batho.orchestrator.load import run_load, LoadOptions

        try:
            options = LoadOptions(
                root=Path(root_path),
                artifact_path=zip_file,
                force=force,
            )
            res = await asyncio.to_thread(_with_repo_lock, root_path, lambda: run_load(options))
            _pool.invalidate(repo_name, root_path=root_path)
            res_dict = _as_dict(res)

            if not res_dict.get("success", False):
                errs = res_dict.get("errors") or [res_dict.get("message") or "Load failed"]
                return err(f"Load failed: {'; '.join(errs)}", error_type=EXTERNAL_ERROR)

            gen = res_dict.get("generation", 0)
            tables_loaded = res_dict.get("tables_loaded", 0)

            source_label = "unpacked artifact directory" if zip_file.is_dir() else "ZIP transport file"
            markdown = f"## Artifact Loaded Successfully\n\n- Target repo: `{repo_name}`\n- Source: `{artifact_path}` ({source_label})\n- Generation: {gen}\n- Tables unpacked: {tables_loaded}"

            structured = {
                "success": True,
                "repo": repo_name,
                "generation": gen,
                "tables_loaded": tables_loaded,
            }
            return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
        except Exception as exc:
            LOGGER.error("batho_load_failed", repo=repo_name, error=str(exc))
            return err(f"Load failed: {exc}", error_type=EXTERNAL_ERROR)

    if session_service_obj is not None:
        from batho.mcp.session_tools import register_session_tools

        register_session_tools(
            app,
            session_service_obj,
            registry=registry,
            default_root=default_root,
            config=sessions_cfg_obj,
            bindings=session_bindings,
        )

    # -------------------------------------------------------------------
    # Post-registration: remove disabled tools from the app so they
    # disappear from tools/list. This is done AFTER all decorators have
    # run (which register the tools) rather than conditionally wrapping
    # each function definition, to avoid re-indenting 19 multi-line bodies.
    # -------------------------------------------------------------------
    def _remove_tool(tool_name: str) -> None:
        try:
            app.local_provider.remove_tool(tool_name)
            LOGGER.info("mcp_tool_disabled", tool=tool_name)
        except Exception:
            # Tool may not exist if it was never registered; safe to skip.
            pass

    if effective_profile == "default":
        for tool_name in _tools_to_remove():
            _remove_tool(tool_name)
    else:
        for tool_name in sorted(_app_tool_names() - set(allowed_names)):
            _remove_tool(tool_name)

        from batho.mcp.merged import MergedToolContext, register_merged_tools

        merged_ctx = MergedToolContext(
            registry=registry,
            default_root=default_root,
            session_service=session_service_obj,
            session_bindings=session_bindings,
            config=sessions_cfg_obj,
            limits=limits_obj,
            profile=effective_profile,
            allowed_names=allowed_names,
            app=app,
            _tool_names_getter=_app_tool_names,
        )
        register_merged_tools(app, merged_ctx)
        for tool_name in sorted(_app_tool_names() - set(allowed_names)):
            _remove_tool(tool_name)

    try:
        status_server_state["tool_count"] = sum(
            1 for component in app.local_provider._components.values()
            if isinstance(component, Tool)
        )
    except Exception:
        if effective_profile == "default":
            status_server_state["tool_count"] = len(
                _ALL_TOOL_NAMES - _tools_to_remove()
            )
        else:
            status_server_state["tool_count"] = len(
                _app_tool_names() & set(allowed_names)
            )

    if session_service_obj is not None:
        app.add_middleware(
            _SessionMiddleware(
                session_service_obj,
                registry=registry,
                default_root=default_root,
                bindings=session_bindings,
            )
        )
    app.add_middleware(_SecurityLimitsMiddleware(limits_obj))
    return SessionSurface(
        service=session_service_obj,
        config=sessions_cfg_obj,
        bindings=session_bindings,
        registry=registry,
        default_root=default_root,
    )


def build_node_dict_simple(
    row: dict,
    file_paths: dict[int, str],
    *,
    include_metadata: bool = False,
    metadata_keys: list[str] | None = None,
    max_metadata_value_chars: int = DEFAULT_MAX_METADATA_VALUE_CHARS,
) -> dict:

    node = {
        "id": row.get("entity_id", ""),
        "name": row.get("name", ""),
        "type": row.get("entity_type", ""),
        "file": file_paths.get(row.get("file_id", -1), ""),
        "start_line": row.get("start_line"),
        "end_line": row.get("end_line"),
    }
    if include_metadata:
        meta, truncated = project_metadata(
            row.get("metadata_json"),
            include_metadata=True,
            metadata_keys=metadata_keys,
            max_metadata_value_chars=max_metadata_value_chars,
        )
        node["metadata"] = meta
        if truncated:
            node["metadata_truncated"] = truncated
    return node
