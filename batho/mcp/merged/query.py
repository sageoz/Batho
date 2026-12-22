"""batho/mcp/merged/query.py — MT-2 unified ranked/filterable ``batho_query`` tool."""

from __future__ import annotations

from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations

from batho.mcp._support import (
    EDGE_OUTPUT_SCHEMA,
    PAGINATION_SCHEMA,
    artifact_preflight_error,
    assess_regex_pattern,
    canonicalize_input_path,
    check_rel_filter_columns,
    coerce_limits,
    collect_relations,
    expand_entity_categories,
    file_paths_map,
    filter_table_by_metadata,
    manifest_gen,
    mark_schema,
    normalize_relation_type_names,
    pagination_block,
    quarantined_entity_ids,
    resolve_repo_for_ctx,
    result_meta,
    tool_meta,
    tool_output_schema,
    validate_rel_filters,
)
from batho.mcp.entity_resolution import get_resolver
from batho.mcp.errors import CLIENT_ERROR, EXTERNAL_ERROR, err
from batho.mcp.graph_builder import build_dual_output
from batho.mcp.metadata import (
    MetadataFilterError,
    effective_metadata_options,
    parse_fields,
    validate_metadata_filters,
    validate_metadata_keys,
)
from batho.mcp.search_ranking import rank_hits
from batho.utils.logging import get_logger
from batho.utils.path_sanitizer import PathSecurityError

TOOL_NAMES: tuple[str, ...] = ("batho_query",)
LOGGER = get_logger(__name__, component="mcp.merged.query")

MAX_QUERY_CHARS = 200
MAX_NAME_PATTERN_CHARS = 200
MAX_QUERY_LIMIT = 500
VALID_RESPONSE_FORMATS: frozenset[str] = frozenset({"concise", "detailed"})

_QUERY_NODE_OUTPUT_SCHEMA: dict[str, Any] = {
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
    },
    "additionalProperties": True,
}

BATHO_QUERY_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "graph": {
                "type": "object",
                "properties": {
                    "nodes": {
                        "type": "array",
                        "items": _QUERY_NODE_OUTPUT_SCHEMA,
                    },
                    "edges": {
                        "type": "array",
                        "items": EDGE_OUTPUT_SCHEMA,
                    },
                },
                "required": ["nodes", "edges"],
                "additionalProperties": True,
            },
            "meta": {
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
                    "repo": {"type": "string"},
                    "resolved_via": {"type": "string"},
                    "unresolved_suppressed": {"type": "integer"},
                    "quarantined_suppressed": {"type": "integer"},
                    "pagination": PAGINATION_SCHEMA,
                    "staleness_banner": {"type": "string"},
                    "response_truncated": {"type": "boolean"},
                },
                "required": ["artifact_generation", "pagination"],
                "additionalProperties": True,
            },
        },
        "required": ["graph", "meta"],
        "additionalProperties": True,
    }
)
SCHEMA = BATHO_QUERY_OUTPUT_SCHEMA


def _row_sort_key(row: dict[str, Any], file_paths: dict[int, str]) -> tuple[Any, ...]:
    file_path = file_paths.get(row.get("file_id", -1), "")
    start_line = row.get("start_line")
    return (
        file_path,
        start_line is None,
        start_line if start_line is not None else 0,
        str(row.get("entity_id") or ""),
    )


def _register_batho_query(app: FastMCP, ctx: Any) -> None:
    registry = getattr(ctx, "registry", None)
    default_root = getattr(ctx, "default_root", None)
    limits = coerce_limits(getattr(ctx, "limits", None))

    @app.tool(
        title="Batho Query",
        output_schema=tool_output_schema(BATHO_QUERY_OUTPUT_SCHEMA),
        meta=tool_meta("retrieval", True),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            openWorldHint=False,
            idempotentHint=True,
        ),
    )
    def batho_query(
        repo: str | None = None,
        query: str | None = None,
        entity_types: list[str] | None = None,
        entity_categories: list[str] | None = None,
        relation_types: list[str] | None = None,
        symbol_roles: list[str] | None = None,
        confidence_threshold: float | None = None,
        relation_direction: str = "both",
        name_pattern: str | None = None,
        file_path: str | None = None,
        metadata_filters: list[dict[str, Any]] | None = None,
        include_unresolved: bool = False,
        include_quarantined: bool = False,
        include_metadata: bool = False,
        metadata_keys: list[str] | None = None,
        fields: list[str] | None = None,
        include_relations: bool = True,
        limit: int = 50,
        offset: int = 0,
        response_format: str = "concise",
        max_tokens: int = 25000,
    ) -> ToolResult:
        """Unified ranked and filtered code-graph query tool.

        USE for any code-graph search or filtered traversal: ranked name search
        (``query``), entity/type/category/role relation filters, metadata
        filters, deterministic edges, field/metadata projection, and pagination.
        DO NOT USE for single-entity dossiers (use ``batho_entity``), file
        dossiers (use ``batho_file``), or raw table access (use
        ``batho_table``). Returns dual-output markdown content plus
        structured graph nodes/edges and meta (pagination, applied_filters,
        artifact_generation).

        Args:
            repo: Registered repo name. None resolves via the artifact-aware ladder.
            query: Optional name substring or regex query; ranked via search_ranking.
            entity_types: Entity types to include (case-insensitive, OR within list).
            entity_categories: Entity categories to expand via ENTITY_CATEGORIES (OR within list, combined with entity_types using OR semantics).
            relation_types: Relationship types to include on returned edges (case-insensitive, OR within list).
            symbol_roles: Symbol roles filtering both edges and participating entities (OR within list).
            confidence_threshold: Minimum edge confidence in [0.0, 1.0].
            relation_direction: Edge direction relative to returned nodes: 'both', 'outgoing', or 'incoming'.
            name_pattern: Regex pattern matching entity names.
            file_path: Restrict to a repo-relative file path.
            metadata_filters: Metadata predicate list [{key, op, value}] ANDed together.
            include_unresolved: Include unresolved reference stub entities. Default False.
            include_quarantined: Include plugin-quarantined entities. Default False.
            include_metadata: Include persisted node metadata. Default False.
            metadata_keys: Optional subset of metadata keys to expose.
            fields: Optional node field projection (allowed node fields or metadata.<key>).
            include_relations: Include edges in the result. Default True.
            limit: Maximum nodes returned per page (1..500). Default 50.
            offset: Zero-based pagination offset. Default 0.
            response_format: 'concise' (default) or 'detailed' markdown content.
            max_tokens: Token budget for markdown content. Default 25000.
        """
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not (1 <= limit <= MAX_QUERY_LIMIT)
        ):
            return err(
                f"limit must be an integer between 1 and {MAX_QUERY_LIMIT} (got {limit}).",
                error_type=CLIENT_ERROR,
                retryable=False,
                hint=f"Use limit <= {MAX_QUERY_LIMIT} and paginate with offset.",
            )
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            return err(
                f"offset must be a non-negative integer (got {offset}).",
                error_type=CLIENT_ERROR,
                retryable=False,
                hint="Use offset=0 for the first page and advance by returned node count.",
            )
        if (
            isinstance(max_tokens, bool)
            or not isinstance(max_tokens, int)
            or max_tokens < 1
        ):
            return err(
                f"max_tokens must be a positive integer (got {max_tokens}).",
                error_type=CLIENT_ERROR,
                retryable=False,
                hint="Use e.g. max_tokens=25000.",
            )
        if response_format not in VALID_RESPONSE_FORMATS:
            return err(
                f"Invalid response_format '{response_format}'. Valid values: {sorted(VALID_RESPONSE_FORMATS)}.",
                error_type=CLIENT_ERROR,
                retryable=False,
                hint="Use response_format='concise' or response_format='detailed'.",
            )
        if query is not None and len(query) > MAX_QUERY_CHARS:
            return err(
                f"query too long (max {MAX_QUERY_CHARS} chars).",
                error_type=CLIENT_ERROR,
                retryable=False,
                hint="Use a shorter search query.",
            )
        if name_pattern and len(name_pattern) > MAX_NAME_PATTERN_CHARS:
            return err(
                f"name_pattern too long (max {MAX_NAME_PATTERN_CHARS} chars).",
                error_type=CLIENT_ERROR,
                retryable=False,
                hint="Use a shorter regex pattern.",
            )
        regex_fallback_literal = False
        query_regex_status = "ok"
        if query:
            query_regex_status, query_regex_err = assess_regex_pattern(query)
            if query_regex_status == "invalid":
                return err(
                    f"Invalid query regex: {query_regex_err}.",
                    error_type=CLIENT_ERROR,
                    retryable=False,
                    hint="Pass a valid regex or a plain substring.",
                )
            if query_regex_status == "unsafe":
                regex_fallback_literal = True
        name_regex_status = "ok"
        if name_pattern:
            name_regex_status, name_regex_err = assess_regex_pattern(name_pattern)
            if name_regex_status == "invalid":
                return err(
                    f"Invalid name_pattern regex: {name_regex_err}.",
                    error_type=CLIENT_ERROR,
                    retryable=False,
                    hint="Pass a valid regex or a plain substring.",
                )
            if name_regex_status == "unsafe":
                regex_fallback_literal = True

        try:
            metadata_keys = validate_metadata_keys(metadata_keys)
            metadata_filters = validate_metadata_filters(
                metadata_filters, max_filters=limits.max_filter_list
            )
            projection = parse_fields(fields)
            eff_include_metadata, eff_metadata_keys = effective_metadata_options(
                projection, include_metadata, metadata_keys
            )
        except (ValueError, MetadataFilterError) as exc:
            return err(
                str(exc),
                error_type=CLIENT_ERROR,
                retryable=False,
                hint=(
                    "Check metadata_keys/metadata_filters/fields format; allowed ops: "
                    "eq, neq, exists, missing, in, not_in, contains, contains_any, "
                    "contains_all; allowed fields: id, type, name, file, start_line, "
                    "end_line, signature, is_exported, fqn, parent_id, start_byte, "
                    "end_byte, metadata, metadata_truncated or metadata.<key>."
                ),
            )

        role_mask, validation_err = validate_rel_filters(
            symbol_roles, confidence_threshold, relation_direction
        )
        if validation_err is not None:
            return validation_err
        merged_types, category_err = expand_entity_categories(
            entity_categories, entity_types
        )
        if category_err is not None:
            return category_err

        normalized_relation_types: list[str] | None = None
        if relation_types:
            normalized_relation_types = normalize_relation_type_names(relation_types)

        try:
            repo_name, reader, resolved_via = resolve_repo_for_ctx(repo, ctx)
        except ValueError as exc:
            return err(
                str(exc),
                error_type=CLIENT_ERROR,
                retryable=False,
                hint="Call batho_repos(action='list') to see available repos.",
            )

        entry = registry.get(repo_name) if registry else None
        artifact_err = artifact_preflight_error(repo_name, entry)
        if artifact_err is not None:
            return artifact_err

        column_err = check_rel_filter_columns(reader, role_mask, confidence_threshold)
        if column_err is not None:
            return column_err

        agent_table = reader.read_table("agent_views")
        if agent_table.num_rows == 0:
            return err(
                "No entities found in artifact.",
                error_type=EXTERNAL_ERROR,
                retryable=False,
                hint="Run 'batho build' to populate the artifact with entities.",
            )

        table = agent_table
        fid: int | None = None
        norm_file_path: str | None = None
        if file_path:
            try:
                norm_file_path = canonicalize_input_path(str(file_path))
            except PathSecurityError as exc:
                return err(
                    f"Invalid file_path: {exc}",
                    error_type=CLIENT_ERROR,
                    retryable=False,
                    hint="Pass a repo-relative forward-slash path (e.g. 'src/main.py').",
                )
            fid = reader.file_id_for_path(norm_file_path)
            if fid is None:
                return err(
                    f"File not indexed: {norm_file_path}",
                    error_type=CLIENT_ERROR,
                    retryable=False,
                    hint="Use batho_query without file_path or batho_file to inspect indexed files.",
                )
            table = table.filter(pc.equal(table.column("file_id"), fid))

        if merged_types:
            masks = [pc.equal(table.column("entity_type"), et) for et in merged_types]
            combined = masks[0]
            for mask in masks[1:]:
                combined = pc.or_(combined, mask)
            table = table.filter(combined)

        if name_pattern:
            try:
                if name_regex_status == "unsafe":
                    name_mask = pc.match_substring(table.column("name"), name_pattern)
                else:
                    name_mask = pc.match_substring_regex(
                        table.column("name"), name_pattern
                    )
            except (pa.ArrowInvalid, pa.ArrowNotImplementedError) as exc:
                return err(
                    f"Invalid name_pattern regex: {exc}",
                    error_type=CLIENT_ERROR,
                    retryable=False,
                    hint="Pass a valid regex or a plain substring.",
                )
            table = table.filter(name_mask)

        if query:
            if query_regex_status == "unsafe":
                LOGGER.warning(
                    "batho_query_regex_fallback_literal",
                    reason="unsafe_regex_pattern",
                )
            try:
                if query_regex_status == "unsafe":
                    query_mask = pc.match_substring(table.column("name"), query)
                else:
                    query_mask = pc.match_substring_regex(table.column("name"), query)
            except (pa.ArrowInvalid, pa.ArrowNotImplementedError) as exc:
                return err(
                    f"Invalid query regex: {exc}",
                    error_type=CLIENT_ERROR,
                    retryable=False,
                    hint="Pass a valid regex or a plain substring.",
                )
            table = table.filter(query_mask)

        if role_mask is not None:
            rels_for_roles = reader.read_table("rels_views")
            if rels_for_roles.num_rows == 0:
                table = table.slice(0, 0)
            else:
                roles_col = rels_for_roles.column("roles")
                filled = pc.fill_null(roles_col, 0)
                bit_mask = pc.bit_wise_and(
                    filled, pa.scalar(role_mask, type=pa.int32())
                )
                filtered_rels = rels_for_roles.filter(pc.not_equal(bit_mask, 0))
                if filtered_rels.num_rows == 0:
                    table = table.slice(0, 0)
                else:
                    all_ids = pa.concat_arrays(
                        [
                            filtered_rels.column("source_id").combine_chunks(),
                            filtered_rels.column("target_id").combine_chunks(),
                        ]
                    )
                    ids = pc.unique(all_ids)
                    if len(ids) > 0:
                        table = table.filter(
                            pc.is_in(table.column("entity_id"), value_set=ids)
                        )
                    else:
                        table = table.slice(0, 0)

        unresolved_suppressed = 0
        if not include_unresolved:
            stub_mask = pc.starts_with(table.column("entity_id"), "unresolved:")
            unresolved_suppressed = pc.sum(pc.cast(stub_mask, pa.int64())).as_py() or 0
            if unresolved_suppressed:
                table = table.filter(pc.invert(stub_mask))

        quarantined_suppressed = 0
        if not include_quarantined:
            quarantined_ids = quarantined_entity_ids(table)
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
            table = filter_table_by_metadata(table, metadata_filters)

        total_nodes = table.num_rows
        file_paths = file_paths_map(reader)
        gen = manifest_gen(reader)

        if query:
            ranked = rank_hits(table.to_pylist(), query, file_paths)
            rows = [row for row, _score in ranked[offset : offset + limit]]
        else:
            ordered_rows = table.to_pylist()
            ordered_rows.sort(key=lambda row: _row_sort_key(row, file_paths))
            rows = ordered_rows[offset : offset + limit]

        rels_rows: list[dict[str, Any]] = []
        if include_relations:
            rels_rows = collect_relations(
                reader,
                rows,
                fid=fid if norm_file_path is not None else None,
                file_path=file_path,
                role_mask=role_mask,
                confidence_threshold=confidence_threshold,
                relation_types=normalized_relation_types,
                relation_direction=relation_direction,
            )

        applied_filters: dict[str, Any] = {}
        if regex_fallback_literal:
            applied_filters["regex_fallback"] = "literal"
        if query:
            applied_filters["query"] = query
        if symbol_roles:
            applied_filters["symbol_roles"] = symbol_roles
        if confidence_threshold is not None:
            applied_filters["confidence_threshold"] = confidence_threshold
        if normalized_relation_types:
            applied_filters["relation_types"] = normalized_relation_types
        if merged_types:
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
            rows,
            rels_rows,
            file_paths,
            response_format=response_format,
            max_tokens=max_tokens,
            offset=offset,
            limit=limit,
            total_nodes=total_nodes,
            total_edges=len(rels_rows),
            artifact_generation=gen,
            applied_filters=applied_filters or None,
            resolver=get_resolver(reader),
            include_metadata=eff_include_metadata,
            metadata_keys=eff_metadata_keys,
            max_metadata_value_chars=limits.max_metadata_value_chars,
            projection=projection,
            tool_name="batho_query",
        )

        structured_nodes = structured.get("graph", {}).get("nodes", [])

        meta = structured.setdefault("meta", {})
        meta["repo"] = repo_name
        meta["resolved_via"] = resolved_via
        meta["pagination"] = pagination_block(
            limit=limit,
            offset=offset,
            total=total_nodes,
            returned=len(structured_nodes),
        )

        if unresolved_suppressed or quarantined_suppressed:
            footer: list[str] = []
            if unresolved_suppressed:
                meta["unresolved_suppressed"] = unresolved_suppressed
                footer.append(
                    f"- … {unresolved_suppressed} unresolved reference(s) suppressed "
                    "(include_unresolved=true to show)"
                )
            if quarantined_suppressed:
                meta["quarantined_suppressed"] = quarantined_suppressed
                footer.append(
                    f"- … {quarantined_suppressed} quarantined entitie(s) suppressed "
                    "(include_quarantined=true to show)"
                )
            markdown += "\n" + "\n".join(footer)

        return ToolResult(
            content=[TextContent(type="text", text=markdown)],
            structured_content=structured,
            meta=result_meta(structured),
        )


def register(app: FastMCP, ctx: Any) -> None:
    """Register the merged ``batho_query`` tool when allowed by the profile."""
    if "batho_query" in ctx.allowed_names:
        _register_batho_query(app, ctx)
