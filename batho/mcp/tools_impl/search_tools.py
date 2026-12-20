"""batho/mcp/tools_impl/search_tools.py — legacy registration for search_entities"""

from __future__ import annotations

from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import (
    TextContent,
    ToolAnnotations,
)

from batho.mcp._support import (
    artifact_error_for_resolution,
    assess_regex_pattern,
    check_rel_filter_columns,
    expand_entity_categories,
    file_paths_map,
    filter_table_by_metadata,
    manifest_gen,
    pagination_block,
    quarantined_entity_ids,
    resolve_field_projection,
    tool_meta,
    tool_output_schema,
    validate_limit_offset,
    validate_rel_filters,
    validate_response_format,
)
from batho.mcp.errors import (
    CLIENT_ERROR,
    EXTERNAL_ERROR,
    err,
)
from batho.mcp.metadata import (
    MetadataFilterError,
    metadata_line_for_row,
    project_node,
    validate_metadata_filters,
    validate_metadata_keys,
)
from batho.mcp.search_ranking import rank_hits
from batho.mcp.tools_impl.common import build_node_dict_simple
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.schemas import SEARCH_ENTITIES_OUTPUT_SCHEMA

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.search_tools")


def register_search_tools(app: FastMCP, rt: ToolRuntime) -> None:
    """Register legacy tools owned by this module."""
    registry = rt.registry
    default_root = rt.default_root
    watcher = rt.watcher
    limits_obj = rt.limits
    app_context = rt.app_context
    reader_pool = rt.reader_pool
    status_server_state = rt.status_server_state
    _inject_banner = rt.inject_banner

    @app.tool(
        title="Search Entities",
        output_schema=tool_output_schema(SEARCH_ENTITIES_OUTPUT_SCHEMA),
        meta=tool_meta("retrieval", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def search_entities(
        query: str,
        repo: str | None = None,
        entity_types: list[str] | None = None,
        entity_categories: list[str] | None = None,
        symbol_roles: list[str] | None = None,
        limit: int = 25,
        offset: int = 0,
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
            offset: Pagination offset. Default: 0.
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
        limit, offset, page_err = validate_limit_offset(limit, offset)
        if page_err is not None:
            return page_err
        fmt_err = validate_response_format(response_format)
        if fmt_err is not None:
            return fmt_err
        try:
            metadata_keys = validate_metadata_keys(metadata_keys)
            metadata_filters = validate_metadata_filters(
                metadata_filters, max_filters=limits_obj.max_filter_list
            )
            projection, eff_include_metadata, eff_metadata_keys = resolve_field_projection(
                fields, include_metadata, metadata_keys
            )
        except (ValueError, MetadataFilterError) as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Check metadata_keys/metadata_filters/fields format; allowed ops: eq, neq, exists, missing, in, not_in, contains, contains_any, contains_all; allowed fields: id, type, name, file, start_line, end_line, signature, is_exported, fqn, parent_id, start_byte, end_byte, metadata, metadata_truncated or metadata.<key>.")
        role_mask, validation_err = validate_rel_filters(symbol_roles, None, "both")
        if validation_err is not None:
            return validation_err
        merged_types, cat_err = expand_entity_categories(entity_categories, entity_types)
        if cat_err is not None:
            return cat_err
        try:
            repo_name, reader, resolved_via = app_context.resolve_repo(repo)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error

        column_err = check_rel_filter_columns(reader, role_mask, None)
        if column_err is not None:
            return column_err

        agent_table = reader.read_table("agent_views")
        if agent_table.num_rows == 0:
            return err("No entities found in artifact.",
                         error_type=EXTERNAL_ERROR, hint="Run 'batho build' to populate the artifact with entities.")

        if len(query) > 200:
            return err("query too long (max 200 chars).",
                         error_type=CLIENT_ERROR, hint="Use a shorter search query.")
        query_regex_status, query_regex_err = assess_regex_pattern(query)
        if query_regex_status == "invalid":
            return err(
                f"Invalid query regex: {query_regex_err}.",
                error_type=CLIENT_ERROR,
                hint="Pass a valid regex or a plain substring.",
            )
        if query_regex_status == "unsafe":
            LOGGER.warning(
                "search_entities_regex_fallback_literal",
                reason="unsafe_regex_pattern",
            )
        try:
            if query_regex_status == "unsafe":
                mask = pc.match_substring(agent_table.column("name"), query)
            else:
                mask = pc.match_substring_regex(agent_table.column("name"), query)
        except (pa.ArrowInvalid, pa.ArrowNotImplementedError) as exc:
            return err(
                f"Invalid query regex: {exc}",
                error_type=CLIENT_ERROR,
                hint="Pass a valid regex or a plain substring.",
            )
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

        total = table.num_rows

        file_paths = file_paths_map(reader)
        gen = manifest_gen(reader)

        # T8: deterministic kind-aware ranking — reorders only, recall
        # unchanged. Full match set is scored before the limit slice so
        # pagination keeps score order.
        ranked = rank_hits(table.to_pylist(), query, file_paths)
        page_ranked = ranked[offset:offset + limit]
        rows = [r for r, _ in page_ranked]
        score_by_id = {r.get("entity_id", ""): s for r, s in page_ranked}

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
            if response_format == "detailed":
                detail_bits: list[str] = []
                if row.get("signature"):
                    detail_bits.append(f"signature={row.get('signature')}")
                if row.get("fqn"):
                    detail_bits.append(f"fqn={row.get('fqn')}")
                if row.get("is_exported"):
                    detail_bits.append("exported=true")
                if detail_bits:
                    lines.append(f"  ({', '.join(detail_bits)})")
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
        if query_regex_status == "unsafe":
            applied_filters["regex_fallback"] = "literal"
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
                "pagination": pagination_block(
                    limit=limit, offset=offset, total=total, returned=len(rows)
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
