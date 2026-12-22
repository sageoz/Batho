"""Batho MCP tools facade — delegates to cohesive tools_impl registration modules.

The legacy tool surface (27 tools) and its registration pipeline live in
``batho.mcp.tools_impl``. This module preserves the historical import
surface for callers, tests, and the CLI without hosting tool bodies.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from batho.mcp._support import (
    EDGE_OUTPUT_SCHEMA,
    NODE_OUTPUT_SCHEMA,
    PAGINATION_SCHEMA,
    TRACE_EDGE_PRIORITY,
    TRACE_TRAVERSABLE_RELATIONS,
    McpAppContext,
    artifact_error_for_resolution,
    bind_app_context,
    canonicalize_input_path,
    check_artifact_for_repo,
    check_rel_filter_columns,
    coerce_limits,
    collect_relations,
    expand_entity_categories,
    file_paths_map,
    filter_table_by_metadata,
)
from batho.mcp._support import framework as mcp_framework
from batho.mcp._support import (
    invalidate_reader_pool,
    manifest_gen,
    mark_schema,
    normalize_relation_type_names,
    pagination_block,
    quarantined_entity_ids,
    resolve_field_projection,
    resolve_lifecycle_target,
    tool_meta,
    tool_output_schema,
    validate_rel_filters,
)
from batho.mcp.errors import (
    CLIENT_ERROR,
    EXTERNAL_ERROR,
    SERVER_ERROR,
    err,
    sanitize_error_text,
    sanitize_error_value,
)
from batho.mcp.metadata import (
    DEFAULT_MAX_METADATA_VALUE_CHARS,
    MetadataFilterError,
    NodeProjection,
    metadata_line_for_row,
    metadata_matches,
    project_metadata,
    project_node,
    validate_metadata_filters,
    validate_metadata_keys,
)
from batho.mcp.status import active_tables as status_active_tables
from batho.mcp.status import artifact_identity as status_artifact_identity
from batho.mcp.status import metadata_coverage as status_metadata_coverage
from batho.mcp.status import reconcile_counts as status_reconcile_counts
from batho.mcp.status import refinement_status as status_refinement_status
from batho.mcp.status import server_status as status_server_status
from batho.mcp.tools_impl.common import (
    _as_dict,
    _changelog_with_paths,
    _confine_decisions_path,
    _project_path_entry,
    _repo_lock_path,
    _resolve_entity_id,
    _with_repo_lock,
    build_node_dict_simple,
)
from batho.mcp.tools_impl.middleware import (
    _SESSION_TOOL_NAMES,
    _STDIO_TRANSPORTS,
    SessionSurface,
    _SecurityLimitsMiddleware,
    _SessionMiddleware,
    _tool_result_is_error,
    _tool_result_meta,
)
from batho.mcp.tools_impl.registration import register_tools as _register_tools_impl
from batho.mcp.tools_impl.response_cap import (
    _FRAC_SCALE,
    _LIST_CAP_PARAMS,
    _RESPONSE_ARRAY_PRIORITY,
    _TRUNCATION_MARKER,
    _collect_response_arrays,
    _content_bytes,
    _enforce_response_cap,
    _json_bytes,
    _json_default,
    _normalize_tool_error,
    _response_too_large_error,
    _truncate_markdown_to_cap,
    _validate_list_arg_caps,
)
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.schemas import (
    _FILE_CONNECTIVITY_CELL_SCHEMA,
    _FILE_DEPENDENCIES_SCHEMA,
    _META_OUTPUT_SCHEMA,
    ADD_REPO_OUTPUT_SCHEMA,
    FILE_CONNECTIVITY_OUTPUT_SCHEMA,
    FILE_GRAPH_OUTPUT_SCHEMA,
    GET_DELTA_OUTPUT_SCHEMA,
    GRAPH_OUTPUT_SCHEMA,
    LIST_REPOS_OUTPUT_SCHEMA,
    OVERVIEW_OUTPUT_SCHEMA,
    REMOVE_REPO_OUTPUT_SCHEMA,
    SEARCH_ENTITIES_OUTPUT_SCHEMA,
    SET_DEFAULT_REPO_OUTPUT_SCHEMA,
    TRACE_PATH_OUTPUT_SCHEMA,
)
from batho.mcp.tools_impl.schemas_admin import (
    _COMMUNITY_META_SCHEMA,
    _COMMUNITY_SUMMARY_ROW_SCHEMA,
    _HISTORY_META_SCHEMA,
    _PROFILE_GROUP_SCHEMA,
    _PROFILE_SECTION_SCHEMA,
    _REFINE_META_SCHEMA,
    BATHO_BUILD_OUTPUT_SCHEMA,
    BATHO_EXPORT_OUTPUT_SCHEMA,
    BATHO_FIX_OUTPUT_SCHEMA,
    BATHO_GC_OUTPUT_SCHEMA,
    BATHO_HISTORY_OUTPUT_SCHEMA,
    BATHO_LIST_RUNS_OUTPUT_SCHEMA,
    BATHO_LOAD_OUTPUT_SCHEMA,
    BATHO_PATCH_OUTPUT_SCHEMA,
    BATHO_STATUS_OUTPUT_SCHEMA,
    GET_COMMUNITIES_OUTPUT_SCHEMA,
    PROFILE_ENTITIES_OUTPUT_SCHEMA,
    READ_ARTIFACT_TABLE_OUTPUT_SCHEMA,
    REFINE_APPLY_OUTPUT_SCHEMA,
    REFINE_REPORT_OUTPUT_SCHEMA,
    REFINE_TRIAL_OUTPUT_SCHEMA,
)
from batho.mcp.tools_impl.toolsets import (
    DEFAULT_DISABLED_TOOLS,
    TOOLSETS,
    resolve_disabled_tools,
)
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools")


def register_tools(
    app: FastMCP,
    default_root: str | None = None,
    registry: Any = None,
    watcher: Any = None,
    disabled_tools: set[str] | None = None,
    enabled_tools: set[str] | None = None,
    limits: Any = None,
    sessions_config: Any = None,
    session_service: Any = None,
    profile: str | None = None,
) -> SessionSurface:
    """Register all Batho MCP tools on the FastMCP app (facade)."""
    return _register_tools_impl(
        app,
        default_root=default_root,
        registry=registry,
        watcher=watcher,
        disabled_tools=disabled_tools,
        enabled_tools=enabled_tools,
        limits=limits,
        sessions_config=sessions_config,
        session_service=session_service,
        profile=profile,
    )
