"""batho/mcp/tools_impl/registration.py — legacy tool registration orchestrator"""

from __future__ import annotations

from typing import (
    Any,
    TYPE_CHECKING,
)

from fastmcp import FastMCP
from fastmcp.tools import (
    Tool,
    ToolResult,
)
from mcp.types import TextContent

from batho.core.config.models import McpLimitsConfig
from batho.mcp._support import (
    McpAppContext,
    bind_app_context,
    coerce_limits,
    framework as mcp_framework,
)
from batho.mcp.profiles import (
    PROFILE_TOOLS,
    resolve_profile,
)
from batho.mcp.registry import RepoRegistry
from batho.mcp.sessions import SessionBindingStore
from batho.mcp.tools_impl.community_tools import register_community_tools
from batho.mcp.tools_impl.delta_tools import register_delta_tools
from batho.mcp.tools_impl.diagnostics_tools import register_diagnostics_tools
from batho.mcp.tools_impl.entity_tools import register_entity_tools
from batho.mcp.tools_impl.file_tools import register_file_tools
from batho.mcp.tools_impl.history_tools import register_history_tools
from batho.mcp.tools_impl.lifecycle_admin_tools import register_lifecycle_admin_tools
from batho.mcp.tools_impl.lifecycle_tools import register_lifecycle_tools
from batho.mcp.tools_impl.middleware import (
    SessionSurface,
    _SecurityLimitsMiddleware,
    _SessionMiddleware,
)
from batho.mcp.tools_impl.overview_tools import register_overview_tools
from batho.mcp.tools_impl.profile_tools import register_profile_tools
from batho.mcp.tools_impl.query_tools import register_query_tools
from batho.mcp.tools_impl.refine_apply_tools import register_refine_apply_tools
from batho.mcp.tools_impl.refine_report_tools import register_refine_report_tools
from batho.mcp.tools_impl.registry_tools import register_registry_tools
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.search_tools import register_search_tools
from batho.mcp.tools_impl.table_tools import register_table_tools
from batho.mcp.tools_impl.toolsets import DEFAULT_DISABLED_TOOLS
from batho.mcp.tools_impl.trace_tools import register_trace_tools

if TYPE_CHECKING:
    from batho.mcp.watcher import BathoWatcherEngine

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.registration")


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
    status_server_state: dict[str, Any] = {"tool_count": 0, "transport": "stdio"}
    limits_obj = coerce_limits(limits)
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

    app_context = McpAppContext(
        registry=registry,
        default_root=default_root,
        session_service=session_service_obj,
        session_bindings=session_bindings,
        sessions_config=sessions_cfg_obj,
        limits=limits_obj,
        profile=effective_profile,
    )
    reader_pool = app_context.reader_pool
    bind_app_context(app, app_context)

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
        return mcp_framework.app_tool_names(app, Tool)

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












    # -------------------------------------------------------------------
    # Refinement-loop tools (SPEC: docs-local/tasks/task-11, task-12)
    # -------------------------------------------------------------------








    # -------------------------------------------------------------------
    # Phase 1 New Tools
    # -------------------------------------------------------------------



    # -------------------------------------------------------------------
    # Phase 2 New Tools (Command-as-Tools)
    # -------------------------------------------------------------------









    rt = ToolRuntime(
        registry=registry,
        default_root=default_root,
        watcher=watcher,
        limits=limits_obj,
        app_context=app_context,
        reader_pool=reader_pool,
        status_server_state=status_server_state,
        inject_banner=_inject_banner,
    )
    register_registry_tools(app, rt)
    register_overview_tools(app, rt)
    register_query_tools(app, rt)
    register_entity_tools(app, rt)
    register_trace_tools(app, rt)
    register_file_tools(app, rt)
    register_search_tools(app, rt)
    register_community_tools(app, rt)
    register_profile_tools(app, rt)
    register_refine_report_tools(app, rt)
    register_delta_tools(app, rt)
    register_refine_apply_tools(app, rt)
    register_table_tools(app, rt)
    register_diagnostics_tools(app, rt)
    register_lifecycle_tools(app, rt)
    register_history_tools(app, rt)
    register_lifecycle_admin_tools(app, rt)

    if session_service_obj is not None:
        from batho.mcp.session_tools import register_session_tools

        register_session_tools(
            app,
            session_service_obj,
            registry=registry,
            default_root=default_root,
            config=sessions_cfg_obj,
            bindings=session_bindings,
            app_context=app_context,
        )

    # -------------------------------------------------------------------
    # Post-registration: remove disabled tools from the app so they
    # disappear from tools/list. This is done AFTER all decorators have
    # run (which register the tools) rather than conditionally wrapping
    # each function definition, to avoid re-indenting 19 multi-line bodies.
    # -------------------------------------------------------------------
    def _remove_tool(tool_name: str) -> None:
        mcp_framework.remove_app_tool(app, tool_name)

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
            app_context=app_context,
            _tool_names_getter=_app_tool_names,
        )
        register_merged_tools(app, merged_ctx)
        for tool_name in sorted(_app_tool_names() - set(allowed_names)):
            _remove_tool(tool_name)

    components = mcp_framework.try_enumerate_app_components(app)
    if components is not None:
        status_server_state["tool_count"] = sum(
            1 for component in components if isinstance(component, Tool)
        )
    elif effective_profile == "default":
        status_server_state["tool_count"] = len(
            _ALL_TOOL_NAMES - _tools_to_remove()
        )
    else:
        status_server_state["tool_count"] = len(allowed_names)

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
        app_context=app_context,
        tool_names=frozenset(_app_tool_names()),
    )
