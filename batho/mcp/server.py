"""Batho MCP Server — FastMCP entry point.

Starts a stdio-based MCP server that reads pre-built .batho Arrow IPC
artifacts and serves code-graph intelligence to AI agents.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

from batho import __version__ as BATHO_MCP_VERSION
from batho.mcp.instructions import INSTRUCTIONS
from batho.mcp.profiles import resolve_profile
from batho.mcp.tools import register_tools
from batho.mcp.prompts import register_prompts
from batho.mcp.resources import register_resources
from batho.mcp.registry import RepoRegistry
from batho.modules.storage.arrow_bundle.paths import resolve_bundle_dir
from batho.mcp.watcher import BathoWatcherEngine

import structlog

LOGGER = structlog.get_logger(__name__)


def create_app(
    root: str | None = None,
    registry_path: Path | None = None,
    watcher: BathoWatcherEngine | None = None,
    registry: RepoRegistry | None = None,
    disabled_tools: set[str] | None = None,
    enabled_tools: set[str] | None = None,
    limits: Any = None,
    sessions_config: Any = None,
    session_service: Any = None,
    profile: str | None = None,
) -> FastMCP:
    """Create and configure the FastMCP application with all Batho tools.

    Args:
        root: Repository root containing .batho artifact. If None,
              tools will require repo parameter in each call.
        registry_path: Path to mcp-repos.json. If None, uses default
                       (~/.batho/mcp-repos.json). Ignored when ``registry``
                       is supplied.
        watcher: Optional BathoWatcherEngine instance for file watching.
        registry: Optional pre-constructed RepoRegistry instance. When
                  supplied, this exact instance is reused (avoiding a
                  second instance with an independent lock that races on
                  the same JSON file). When None, a new registry is built
                  from ``registry_path``.
        disabled_tools: blocklist of MCP tool names NOT to register. When
                        None, loaded from batho.yaml ``mcp.tools.disabled``
                        (secure-by-default: batho_build, batho_export,
                        batho_load, batho_gc).
        enabled_tools: optional allowlist. If set, ONLY these tools are
                       registered. When None, loaded from batho.yaml
                       ``mcp.tools.enabled`` (default: no allowlist).
        limits: optional McpLimitsConfig or dict overriding mcp.limits.
        sessions_config: optional McpSessionsConfig or dict overriding
                         mcp.sessions. When None, loaded from config.
        session_service: optional pre-constructed SessionService. When
                         provided, sessions_config is ignored for creation.
        profile: optional MCP tool profile (``default``, ``harness``,
                 ``harness-apply``, ``all``). When None, resolved from
                 batho.yaml ``mcp.profile`` (fallback ``default``).
    """
    if registry is None:
        registry = RepoRegistry(config_path=registry_path)
    try:
        registry.migrate()
    except Exception as exc:
        LOGGER.warning("registry_migration_failed", error=str(exc))
    entries = registry.list_all()

    if entries:
        LOGGER.info("batho_mcp_multi_repo", repos=[e.name for e in entries])
    elif root:
        LOGGER.info("batho_mcp_single_repo", root=root)
    else:
        LOGGER.warning("batho_mcp_no_repos")

    # Resolve tool filter, limits, and sessions config from config when not
    # explicitly provided. Disabled/enabled both None means "load from
    # batho.yaml / env vars / defaults"; sessions/limits are also loaded when
    # a caller overrides only tool gating so mcp.sessions.enabled=false and
    # mcp.limits still apply.
    cfg_mcp: dict[str, Any] | None = None
    need_cfg = (
        (disabled_tools is None and enabled_tools is None)
        or limits is None
        or sessions_config is None
        or profile is None
    )
    if need_cfg:
        from batho.core.config import get_config_with_root
        cfg_root = Path(root).resolve() if root else Path.cwd().resolve()
        cfg = get_config_with_root(cfg_root)
        cfg_mcp = cfg.get("mcp", {}) or {}

    config_profile = cfg_mcp.get("profile") if isinstance(cfg_mcp, dict) else None
    effective_profile = resolve_profile(profile, config_profile=config_profile)

    if disabled_tools is None and enabled_tools is None:
        from batho.mcp.tools import resolve_disabled_tools

        mcp_cfg = cfg_mcp or {}
        if not mcp_cfg.get("enabled", True):
            # Whole MCP surface disabled — register nothing
            enabled_tools = set()
        else:
            tools_cfg = mcp_cfg.get("tools", {})
            enabled = tools_cfg.get("enabled")
            if enabled is not None:
                enabled_tools = set(enabled)
            if effective_profile == "default":
                # Toolsets (mcp.toolsets): named groups that resolve to a
                # disabled set. Only applied when explicit tools.disabled /
                # tools.enabled were not set. Default behavior unchanged:
                # admin build/export/load/gc stay disabled unless a toolset
                # explicitly enables them.
                disabled_tools = resolve_disabled_tools(mcp_cfg)
            else:
                # Non-default profiles ignore mcp.toolsets and never apply
                # DEFAULT_DISABLED_TOOLS automatically.
                disabled = tools_cfg.get("disabled")
                disabled_tools = set(disabled) if disabled is not None else None

    if limits is None and isinstance(cfg_mcp, dict):
        raw_limits = cfg_mcp.get("limits")
        if isinstance(raw_limits, dict):
            from batho.core.config.models import McpLimitsConfig
            limits = McpLimitsConfig(**raw_limits)

    if sessions_config is None and isinstance(cfg_mcp, dict):
        raw_sessions = cfg_mcp.get("sessions")
        if isinstance(raw_sessions, dict):
            from batho.core.config.models import McpSessionsConfig
            sessions_config = McpSessionsConfig(**raw_sessions)

    app = FastMCP(
        name="batho",
        instructions=INSTRUCTIONS,
        version=BATHO_MCP_VERSION,
    )
    registered = register_tools(
        app,
        default_root=root,
        registry=registry,
        watcher=watcher,
        disabled_tools=disabled_tools,
        enabled_tools=enabled_tools,
        limits=limits,
        sessions_config=sessions_config,
        session_service=session_service,
        profile=effective_profile,
    )
    register_prompts(app, enabled_tools=getattr(registered, "tool_names", None))
    surface_service = getattr(registered, "service", None) or session_service
    surface_config = getattr(registered, "config", None) or sessions_config
    surface_bindings = getattr(registered, "bindings", None)
    register_resources(
        app,
        registry=registry if entries else None,
        session_service=surface_service,
        session_bindings=surface_bindings,
        sessions_config=surface_config,
        default_root=root,
        app_context=getattr(registered, "app_context", None),
    )
    return app


def run_server(
    root: str | None = None,
    registry_path: Path | None = None,
    watch: bool = True,
    disabled_tools: set[str] | None = None,
    enabled_tools: set[str] | None = None,
    sessions_config: Any = None,
    session_service: Any = None,
    profile: str | None = None,
) -> None:
    """Start the MCP server on stdio transport.

    Args:
        root: Repository root containing .batho artifact. If None,
              defaults to current working directory.
        registry_path: Path to mcp-repos.json. If None, uses default
                       (~/.batho/mcp-repos.json).
        watch: If True, starts the BathoWatcherEngine for watched repos.
        disabled_tools: blocklist of tool names NOT to register. When None,
                        loaded from batho.yaml (secure-by-default).
        enabled_tools: optional allowlist. If set, ONLY these tools register.
        sessions_config: optional McpSessionsConfig or dict overriding
                         mcp.sessions (used by the CLI flags).
        session_service: optional pre-constructed SessionService.
        profile: optional MCP tool profile name forwarded to create_app.
    """
    import os

    if root is None:
        root = os.getcwd()
    root = str(Path(root).resolve())

    artifact_dir = resolve_bundle_dir(root)
    if not artifact_dir.exists():
        LOGGER.warning("batho_mcp_no_artifact", root=root, artifact_dir=str(artifact_dir))
    else:
        LOGGER.info("batho_mcp_starting", root=root, artifact_dir=str(artifact_dir))

    registry = RepoRegistry(config_path=registry_path)
    watcher = BathoWatcherEngine(registry) if watch else None
    if watcher:
        watcher.start()
        for entry in registry.list_all():
            if entry.watch:
                threading.Thread(
                    target=watcher.catch_up,
                    args=(entry.name,),
                    daemon=True,
                    name=f"batho-catchup-{entry.name}",
                ).start()

    app = create_app(
        root=root,
        registry_path=registry_path,
        watcher=watcher,
        registry=registry,
        disabled_tools=disabled_tools,
        enabled_tools=enabled_tools,
        sessions_config=sessions_config,
        session_service=session_service,
        profile=profile,
    )
    try:
        app.run(transport="stdio")
    except KeyboardInterrupt:
        LOGGER.info("batho_mcp_stopped")
        sys.exit(0)
    finally:
        if watcher:
            watcher.stop()


if __name__ == "__main__":
    run_server()

