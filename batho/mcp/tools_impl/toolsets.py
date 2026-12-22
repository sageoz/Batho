"""batho/mcp/tools_impl/toolsets.py — toolset grouping and disabled-tool resolution"""

from __future__ import annotations

from typing import Any

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.toolsets")


TOOLSETS: dict[str, set[str]] = {
    "retrieval": {
        "graph_overview",
        "graph_query",
        "get_entity",
        "trace_path",
        "get_file_graph",
        "file_connectivity",
        "search_entities",
        "get_delta",
    },
    "diagnostics": {"batho_status", "batho_list_runs", "batho_history"},
    "registry": {"list_repos", "add_repo", "remove_repo", "set_default_repo"},
    "refinement": {
        # The batho-refine loop surface (docs-local/tasks/task-16): hosts
        # with tool-count limits can enable just this group.
        "refine_report",
        "get_communities",
        "profile_entities",
        "refine_trial",
        "refine_apply",
        "read_artifact_table",
    },
    "admin": {
        "batho_build",
        "batho_patch",
        "batho_export",
        "batho_gc",
        "batho_fix",
        "batho_load",
    },
    "session": {"batho_session", "batho_session_status"},
}


DEFAULT_DISABLED_TOOLS: set[str] = {
    "batho_build",
    "batho_export",
    "batho_load",
    "batho_gc",
}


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
                toolset=ts_name,
                value=ts_val,
            )
    return resolved
