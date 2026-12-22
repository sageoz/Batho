"""batho/mcp/tools_impl/registration.py — legacy tool registration orchestrator"""

from __future__ import annotations

from typing import (
    TYPE_CHECKING,
    Any,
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
)
from batho.mcp._support import framework as mcp_framework
from batho.mcp.profiles import (
    PROFILE_TOOLS,
    resolve_profile,
)
from batho.mcp.registry import RepoRegistry
from batho.mcp.sessions import SessionBindingStore
from batho.mcp.tools_impl.diagnostics_tools import register_diagnostics_tools
from batho.mcp.tools_impl.middleware import (
    SessionSurface,
    _SecurityLimitsMiddleware,
    _SessionMiddleware,
)
from batho.mcp.tools_impl.refine_apply_tools import register_refine_apply_tools
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.table_tools import register_table_tools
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

    The harness surface (22 tools) is registered in two passes: core tools
    (``batho_path``, ``batho_table``, ``batho_status``, refine trial/apply)
    and session tools via decorators, then the 15 merged tools are
    auto-discovered from ``batho.mcp.merged``. After each pass, tools outside
    the effective allowlist are removed from the app's tool registry so they
    disappear from ``tools/list``. All 22 register by default —
    ``mcp.tools.disabled`` subtracts and ``mcp.tools.enabled`` allowlists.
    With ``mcp.sessions.enabled=false`` the two session tools are absent
    (20 exposed).

    Args:
        app: FastMCP application to register tools on.
        default_root: Fallback repository root when no registry entries exist.
        registry: Repo registry for multi-repo resolution.
        watcher: Optional watcher engine for staleness banners.
        disabled_tools: blocklist of tool names NOT to register. None = no
            blocklist filtering.
        enabled_tools: optional allowlist. If set, ONLY tools in this set are
            registered (disabled_tools is ignored). None = no allowlist filtering.
        limits: Optional payload/filter caps (McpLimitsConfig or dict); None
            uses the config defaults.
        sessions_config: Optional McpSessionsConfig or dict; when sessions are
            enabled and no session_service is supplied, a SessionService is
            constructed from this config (root = default_root).
        session_service: Optional pre-constructed SessionService; when its
            config has enabled=false no session tools are registered.
        profile: Optional tool profile name; ``harness`` is the only valid
            profile and the default when None.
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

    disabled_tools = set(disabled_tools or ())

    effective_allowed = set(PROFILE_TOOLS[effective_profile])
    if enabled_tools is not None:
        effective_allowed &= set(enabled_tools)
    if disabled_tools:
        effective_allowed -= set(disabled_tools)
    allowed_names = frozenset(effective_allowed)

    def _app_tool_names() -> set[str]:
        return mcp_framework.app_tool_names(app, Tool)

    def _inject_banner(
        res: ToolResult, repo_name: str, file_path: str | None = None
    ) -> ToolResult:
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
    register_trace_tools(app, rt)
    register_refine_apply_tools(app, rt)
    register_table_tools(app, rt)
    register_diagnostics_tools(app, rt)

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
