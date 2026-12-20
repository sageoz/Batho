"""batho/mcp/tools_impl/query_tools.py — legacy registration for graph_query"""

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
    canonicalize_input_path,
    check_rel_filter_columns,
    collect_relations,
    expand_entity_categories,
    file_paths_map,
    filter_table_by_metadata,
    manifest_gen,
    normalize_relation_type_names,
    pagination_block,
    quarantined_entity_ids,
    resolve_field_projection,
    tool_meta,
    tool_output_schema,
    validate_limit_offset,
    validate_positive_int,
    validate_rel_filters,
    validate_response_format,
)
from batho.mcp.entity_resolution import get_resolver
from batho.mcp.errors import (
    CLIENT_ERROR,
    EXTERNAL_ERROR,
    err,
)
from batho.mcp.graph_builder import build_dual_output
from batho.mcp.metadata import (
    MetadataFilterError,
    validate_metadata_filters,
    validate_metadata_keys,
)
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.schemas import GRAPH_OUTPUT_SCHEMA
from batho.utils.path_sanitizer import PathSecurityError

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.query_tools")


def register_query_tools(app: FastMCP, rt: ToolRuntime) -> None:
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
        title="Graph Query",
        output_schema=tool_output_schema(GRAPH_OUTPUT_SCHEMA),
        meta=tool_meta("retrieval", True),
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
        limit, offset, page_err = validate_limit_offset(limit, offset)
        if page_err is not None:
            return page_err
        tokens_err = validate_positive_int("max_tokens", max_tokens)
        if tokens_err is not None:
            return tokens_err
        fmt_err = validate_response_format(response_format)
        if fmt_err is not None:
            return fmt_err
        name_pattern_status = "ok"
        if name_pattern:
            name_pattern_status, name_pattern_err = assess_regex_pattern(name_pattern)
            if name_pattern_status == "invalid":
                return err(
                    f"Invalid name_pattern regex: {name_pattern_err}.",
                    error_type=CLIENT_ERROR,
                    hint="Pass a valid regex or use search_entities for substring search.",
                )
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
        role_mask, validation_err = validate_rel_filters(symbol_roles, confidence_threshold, relation_direction)
        if validation_err is not None:
            return validation_err
        merged_types, cat_err = expand_entity_categories(entity_categories, entity_types)
        if cat_err is not None:
            return cat_err
        # T09/T15: normalize to uppercase — stored relation_type values are
        # uppercase enum names, so lowercase queries (e.g. ["calls"]) must
        # match. The normalized list is also what applied_filters reports.
        if relation_types:
            relation_types = normalize_relation_type_names(relation_types)
        try:
            repo_name, reader, resolved_via = app_context.resolve_repo(repo)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error

        column_err = check_rel_filter_columns(reader, role_mask, confidence_threshold)
        if column_err is not None:
            return column_err

        agent_table = reader.read_table("agent_views")
        if agent_table.num_rows == 0:
            return err("No entities found in artifact.",
                         error_type=EXTERNAL_ERROR, hint="Run 'batho build' to populate the artifact with entities.")

        table = agent_table

        if file_path:
            try:
                norm_fp = canonicalize_input_path(str(file_path))
            except PathSecurityError as exc:
                return err(
                    f"Invalid file_path: {exc}",
                    error_type=CLIENT_ERROR,
                    hint="Pass a repo-relative forward-slash path (e.g. 'src/main.py').",
                )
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
            if name_pattern_status == "unsafe":
                LOGGER.warning(
                    "graph_query_regex_fallback_literal",
                    reason="unsafe_regex_pattern",
                )
            try:
                if name_pattern_status == "unsafe":
                    name_mask = pc.match_substring(table.column("name"), name_pattern)
                else:
                    name_mask = pc.match_substring_regex(
                        table.column("name"), name_pattern
                    )
            except (pa.ArrowInvalid, pa.ArrowNotImplementedError) as exc:
                return err(
                    f"Invalid name_pattern regex: {exc}",
                    error_type=CLIENT_ERROR,
                    hint="Pass a valid regex or use search_entities for substring search.",
                )
            table = table.filter(name_mask)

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

        # G6: symbol_roles are edge roles; restrict nodes to entities that
        # participate in at least one relationship matching the role mask so
        # a role filter never returns an unrelated full node population.
        if role_mask is not None and table.num_rows > 0:
            _role_rels = reader.read_table("rels_views")
            if _role_rels.num_rows > 0 and "roles" in _role_rels.schema.names:
                roles_col = _role_rels.column("roles")
                filled = pc.fill_null(roles_col, 0)
                bit_mask = pc.bit_wise_and(
                    filled, pa.scalar(role_mask, type=pa.int32())
                )
                filtered_rels = _role_rels.filter(pc.not_equal(bit_mask, 0))
                if filtered_rels.num_rows > 0:
                    all_ids = pa.concat_arrays([
                        filtered_rels.column("source_id").combine_chunks(),
                        filtered_rels.column("target_id").combine_chunks(),
                    ])
                    valid_nonempty = pc.and_(
                        pc.is_valid(all_ids), pc.not_equal(all_ids, "")
                    )
                    ids = pc.unique(all_ids.filter(valid_nonempty))
                    if len(ids) > 0:
                        table = table.filter(
                            pc.is_in(table.column("entity_id"), value_set=ids)
                        )
                    else:
                        table = table.slice(0, 0)
                else:
                    table = table.slice(0, 0)

        total_nodes = table.num_rows
        rows = table.slice(offset, limit).to_pylist()

        rels_table = reader.read_table("rels_views")
        rels_rows = collect_relations(
            reader,
            rows,
            fid=fid if file_path else None,
            file_path=file_path,
            role_mask=role_mask,
            confidence_threshold=confidence_threshold,
            relation_types=relation_types,
            relation_direction=relation_direction,
        )

        file_paths = file_paths_map(reader)
        gen = manifest_gen(reader)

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
            if name_pattern_status == "unsafe":
                applied_filters["regex_fallback"] = "literal"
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
        structured["meta"]["pagination"] = pagination_block(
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
