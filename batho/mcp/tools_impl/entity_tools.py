"""batho/mcp/tools_impl/entity_tools.py — legacy registration for get_entity"""

from __future__ import annotations

import json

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
    file_paths_map,
    manifest_gen,
    resolve_field_projection,
    tool_meta,
    tool_output_schema,
    validate_response_format,
)
from batho.mcp.entity_resolution import get_resolver
from batho.mcp.errors import (
    CLIENT_ERROR,
    EXTERNAL_ERROR,
    err,
)
from batho.mcp.graph_builder import (
    build_dual_output,
    normalize_legacy_rel_rows,
)
from batho.mcp.metadata import (
    MetadataFilterError,
    validate_metadata_keys,
)
from batho.mcp.tools_impl.common import _resolve_entity_id
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.schemas import GRAPH_OUTPUT_SCHEMA

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.entity_tools")


def register_entity_tools(app: FastMCP, rt: ToolRuntime) -> None:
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
        title="Get Entity",
        output_schema=tool_output_schema(GRAPH_OUTPUT_SCHEMA),
        meta=tool_meta("retrieval", True),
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
        fmt_err = validate_response_format(
            response_format, allowed=("detailed", "concise")
        )
        if fmt_err is not None:
            return fmt_err
        try:
            metadata_keys = validate_metadata_keys(metadata_keys)
            projection, eff_include_metadata, eff_metadata_keys = resolve_field_projection(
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
            repo_name, reader, resolved_via = app_context.resolve_repo(repo)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = artifact_error_for_resolution(repo_name, _artifact_entry)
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
        file_paths = file_paths_map(reader)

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

        gen = manifest_gen(reader)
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
