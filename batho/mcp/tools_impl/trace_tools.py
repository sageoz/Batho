"""batho/mcp/tools_impl/trace_tools.py — registration for batho_path"""

from __future__ import annotations

from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
from fastmcp import (
    Context,
    FastMCP,
)
from fastmcp.tools import ToolResult
from mcp.types import (
    TextContent,
    ToolAnnotations,
)

from batho.mcp._support import (
    TRACE_EDGE_PRIORITY,
    TRACE_TRAVERSABLE_RELATIONS,
    artifact_error_for_resolution,
    check_rel_filter_columns,
    manifest_gen,
    normalize_relation_type_names,
    resolve_field_projection,
    tool_meta,
    tool_output_schema,
    validate_rel_filters,
    validate_response_format,
)
from batho.mcp.entity_resolution import (
    get_resolver,
    redirect_endpoint,
)
from batho.mcp.errors import (
    CLIENT_ERROR,
    EXTERNAL_ERROR,
    err,
)
from batho.mcp.metadata import (
    MetadataFilterError,
    metadata_line_for_row,
    project_metadata,
    validate_metadata_keys,
)
from batho.mcp.tools_impl.common import (
    _project_path_entry,
    _resolve_entity_id,
)
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.schemas import TRACE_PATH_OUTPUT_SCHEMA
from batho.mcp.traversal import get_traversal_index
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.trace_tools")


def register_trace_tools(app: FastMCP, rt: ToolRuntime) -> None:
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
        title="Batho Path",
        output_schema=tool_output_schema(TRACE_PATH_OUTPUT_SCHEMA),
        meta=tool_meta("retrieval", True),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            openWorldHint=False,
            destructiveHint=False,
            idempotentHint=True,
        ),
    )
    async def batho_path(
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
        single-hop caller lookup (use batho_entity) or name search (use
        batho_query first to resolve entity_ids). Returns the ordered path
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
            projection, eff_include_metadata, eff_metadata_keys = (
                resolve_field_projection(fields, include_metadata, metadata_keys)
            )
        except (ValueError, MetadataFilterError) as e:
            return err(
                str(e),
                error_type=CLIENT_ERROR,
                hint="metadata_keys must be a list of strings; fields must be valid node fields or metadata.<key>.",
            )
        role_mask, validation_err = validate_rel_filters(
            symbol_roles, confidence_threshold, relation_direction
        )
        if validation_err is not None:
            return validation_err
        fmt_err = validate_response_format(response_format)
        if fmt_err is not None:
            return fmt_err
        if (
            isinstance(max_depth, bool)
            or not isinstance(max_depth, int)
            or not (1 <= max_depth <= 20)
        ):
            return err(
                f"max_depth must be an integer between 1 and 20 (got {max_depth}).",
                error_type=CLIENT_ERROR,
                hint="Use max_depth between 1 and 20 (default 5).",
            )
        try:
            repo_name, reader, resolved_via = app_context.resolve_repo(repo)
        except ValueError as e:
            return err(
                str(e),
                error_type=CLIENT_ERROR,
                hint="Call batho_repos(action='list') to see available repos.",
            )
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error

        column_err = check_rel_filter_columns(reader, role_mask, confidence_threshold)
        if column_err is not None:
            return column_err

        # T09/T15: normalize to uppercase to match stored relation_type values.
        non_traversable_types: list[str] = []
        if relation_types:
            relation_types = normalize_relation_type_names(relation_types)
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
                    f"{non_traversable_types}. batho_path only expands structural relations; "
                    "use batho_query(relation_types=...) for annotation/inferred edges.",
                    error_type=CLIENT_ERROR,
                    hint="Drop the non-structural types, or query them via batho_query.",
                )

        agent_table = reader.read_table("agent_views")
        for _field, _val in [
            ("source", source_entity_id),
            ("target", target_entity_id),
        ]:
            _mask = pc.equal(agent_table.column("entity_id"), _val)
            if agent_table.filter(_mask).num_rows > 0:
                continue
            resolved = _resolve_entity_id(_val, reader)
            if isinstance(resolved, list):
                if len(resolved) == 0:
                    return err(
                        f"Entity not found: {_val}",
                        error_type=CLIENT_ERROR,
                        hint="Use batho_query to find the correct entity_id.",
                    )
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
            return err(
                "No relationships found in artifact.",
                error_type=EXTERNAL_ERROR,
                hint="Run 'batho build' to populate the artifact with relationships.",
            )

        # Cached per-generation normalized edge projection + memoized adjacency:
        # avoids re-materializing and re-normalizing the whole rels table on
        # every trace call (ARCH-MCP-005).
        resolver = get_resolver(reader)
        redirect_cache: dict[str, str] = {}
        source_entity_id = redirect_endpoint(resolver, source_entity_id, redirect_cache)
        target_entity_id = redirect_endpoint(resolver, target_entity_id, redirect_cache)

        traversal_index = get_traversal_index(reader)
        adjacency, excluded_kinds = traversal_index.adjacency(
            relation_types=relation_types or None,
            role_mask=role_mask,
            confidence_threshold=confidence_threshold,
            direction=relation_direction,
        )

        if source_entity_id not in adjacency and source_entity_id != target_entity_id:
            _dir_label = {
                "outgoing": "outgoing",
                "incoming": "incoming",
                "both": "connected",
            }
            return err(
                f"Source entity not found or has no {_dir_label.get(relation_direction, 'outgoing')} edges: {source_entity_id}",
                error_type=CLIENT_ERROR,
                hint="Use batho_query to find the correct entity_id, or check if the entity exists via batho_entity.",
            )

        from collections import deque

        # Parent pointers avoid copying the full path per queued node while
        # preserving the exact FIFO + sorted-neighbor traversal order.
        queue: deque[tuple[str, int]] = deque([(source_entity_id, 0)])
        visited: set[str] = {source_entity_id}
        parents: dict[str, tuple[str, str, str]] = {}
        found = False
        while queue:
            current_id, current_depth = queue.popleft()
            if ctx and current_depth > 0 and current_depth % 5 == 0:
                await ctx.report_progress(current_depth, max_depth)
            if current_id == target_entity_id:
                found = True
                break
            if current_depth >= max_depth:
                continue
            for next_id, rt, direction in adjacency.get(current_id, []):
                if next_id not in visited:
                    visited.add(next_id)
                    parents[next_id] = (current_id, rt, direction)
                    queue.append((next_id, current_depth + 1))

        path: list[tuple[str, str, str]] | None = None
        if found:
            path = []
            node = target_entity_id
            while node != source_entity_id:
                prev, rt, direction = parents[node]
                path.append((node, rt, direction))
                node = prev
            path.append((source_entity_id, "", ""))
            path.reverse()

        if path is None:
            return err(
                f"No path found from {source_entity_id} to {target_entity_id} within depth {max_depth}.",
                error_type=CLIENT_ERROR,
                retryable=True,
                hint="Try increasing max_depth, or verify both entity_ids using batho_query.",
            )

        name_by_id: dict[str, str] = {}
        row_by_id: dict[str, dict] = {}
        if agent_table.num_rows > 0:
            path_ids = [eid for eid, _rt, _direction in path]
            if path_ids:
                id_col = agent_table.column("entity_id")
                selected = agent_table.filter(
                    pc.is_in(id_col, value_set=pa.array(path_ids, type=id_col.type))
                )
                for row in selected.to_pylist():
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
            if response_format == "detailed":
                row = row_by_id.get(eid) or {}
                detail_bits = [f"type={row.get('entity_type', '')}"]
                if row.get("signature"):
                    detail_bits.append(f"signature={row.get('signature')}")
                if row.get("fqn"):
                    detail_bits.append(f"fqn={row.get('fqn')}")
                lines.append(f"    ({', '.join(detail_bits)})")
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
                "artifact_generation": manifest_gen(reader),
                "edge_priority": edge_priority_meta,
                **(
                    {"applied_filters": trace_applied_filters}
                    if trace_applied_filters
                    else {}
                ),
                "resolved_via": resolved_via,
            },
        }
        res = ToolResult(
            content=[TextContent(type="text", text="\n".join(lines))],
            structured_content=structured,
        )
        return _inject_banner(res, repo_name)
