"""CLI subcommand: batho mcp

Thin argparse wrapper that starts the Batho MCP server or lists effective tools.
"""

from __future__ import annotations

import argparse
from typing import Any


def register_mcp_parser(subparsers: argparse._SubParsersAction) -> None:
    """Register the `mcp` subcommand on the given subparsers action."""
    from batho.mcp.profiles import PROFILE_NAMES

    parser = subparsers.add_parser(
        "mcp",
        help="Start the Batho MCP server (stdio transport)",
        description=(
            "Start the Batho MCP server on stdio. AI agents connect via "
            "Model Context Protocol to query the code graph. Requires a "
            "pre-built .batho artifact (run `batho build` first). Use "
            "`batho install` to register the server with detected agents."
        ),
    )
    parser.add_argument(
        "--root",
        default=None,
        help="Repository root containing .batho artifact. Defaults to current working directory.",
    )
    parser.add_argument(
        "--no-watch",
        action="store_true",
        default=False,
        help="Do not start the watcher engine.",
    )
    parser.add_argument(
        "--enable-tool",
        action="append",
        default=[],
        metavar="TOOL_NAME",
        help=(
            "Enable a tool that is disabled by default (repeatable). "
            "Example: --enable-tool batho_build. "
            "Overrides the mcp.tools.disabled list from batho.yaml."
        ),
    )
    parser.add_argument(
        "--profile",
        choices=PROFILE_NAMES,
        default=None,
        metavar="{default,harness,harness-apply,all}",
        help=(
            "MCP tool profile to expose. Overrides mcp.profile from "
            "batho.yaml; defaults to 'default'."
        ),
    )
    parser.add_argument(
        "--list-tools",
        action="store_true",
        default=False,
        help=(
            "Print effective tool names for the selected profile and exit "
            "without starting the server or watcher."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help=(
            "With --list-tools, print deterministic JSON tool descriptors "
            "(name, title, description, inputSchema, outputSchema, "
            "annotations, profiles)."
        ),
    )
    parser.add_argument(
        "--session-store",
        default=None,
        metavar="PATH",
        help=(
            "Override the session store path (mcp.sessions.store_path in "
            "batho.yaml). Relative paths must resolve inside .batho/agent/ "
            "under --root; absolute paths are allowed."
        ),
    )
    parser.add_argument(
        "--no-session-auto-resume",
        action="store_true",
        default=False,
        help=(
            "Disable stdio session auto-resume for this server process "
            "(sets mcp.sessions.auto_resume=false)."
        ),
    )
    parser.set_defaults(func=cmd_mcp)


class _ListOnlySessionService:
    """Session-service stand-in for --list-tools (no session-store I/O)."""

    available = False
    enabled = True
    schema_version = None
    store_path = None

    def __init__(self, config: Any) -> None:
        self.config = config


def _mcp_cfg_section(cfg: Any) -> dict[str, Any]:
    if not isinstance(cfg, dict):
        return {}
    raw = cfg.get("mcp", {})
    return raw if isinstance(raw, dict) else {}


def _resolve_cli_profile(args: argparse.Namespace, mcp_cfg: dict[str, Any]) -> str:
    from batho.mcp.profiles import resolve_profile

    return resolve_profile(
        getattr(args, "profile", None),
        config_profile=mcp_cfg.get("profile"),
    )


def _resolve_cli_tool_filters(
    profile: str,
    mcp_cfg: dict[str, Any],
    enable_tools: list[str] | None,
) -> tuple[set[str] | None, set[str] | None]:
    from batho.mcp.tools import DEFAULT_DISABLED_TOOLS, resolve_disabled_tools

    enable_set = set(enable_tools or [])
    if profile == "default":
        disabled = resolve_disabled_tools(mcp_cfg)
        if disabled is None and enable_set:
            disabled = set(DEFAULT_DISABLED_TOOLS)
        if disabled is not None:
            disabled -= enable_set
        return disabled, None

    if not mcp_cfg.get("enabled", True):
        return set(), set()
    tools_cfg = mcp_cfg.get("tools", {})
    if not isinstance(tools_cfg, dict):
        tools_cfg = {}
    raw_disabled = tools_cfg.get("disabled")
    disabled = set(raw_disabled) if raw_disabled is not None else set()
    disabled -= enable_set
    raw_enabled = tools_cfg.get("enabled")
    enabled = set(raw_enabled) if raw_enabled is not None else None
    return disabled, enabled


def _list_tools_output(
    root_resolved: str,
    profile: str,
    disabled: set[str] | None,
    enabled: set[str] | None,
    mcp_cfg: dict[str, Any],
    json_output: bool,
) -> int:
    import asyncio
    import contextlib
    import json
    import sys

    from batho.core.config.models import McpSessionsConfig
    from batho.mcp.profiles import profiles_for_tool
    from batho.mcp.server import create_app

    raw_sessions = mcp_cfg.get("sessions")
    sessions_payload = dict(raw_sessions) if isinstance(raw_sessions, dict) else {}
    sessions_cfg = McpSessionsConfig(**sessions_payload)
    session_service = (
        _ListOnlySessionService(sessions_cfg) if sessions_cfg.enabled else None
    )
    with contextlib.redirect_stdout(sys.stderr):
        app = create_app(
            root=root_resolved,
            profile=profile,
            disabled_tools=disabled,
            enabled_tools=enabled,
            sessions_config=sessions_cfg,
            session_service=session_service,
        )
        tools = sorted(asyncio.run(app.list_tools()), key=lambda tool: tool.name)
    if not json_output:
        for tool in tools:
            print(tool.name)
        return 0

    descriptors = []
    for tool in tools:
        annotations = (
            tool.annotations.model_dump() if tool.annotations is not None else None
        )
        descriptors.append(
            {
                "name": tool.name,
                "title": tool.title,
                "description": tool.description,
                "inputSchema": tool.parameters,
                "outputSchema": tool.output_schema,
                "annotations": annotations,
                "profiles": list(profiles_for_tool(tool.name)),
            }
        )
    print(json.dumps(descriptors, sort_keys=True, indent=2, ensure_ascii=False))
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    """Execute the mcp command — starts the MCP server or lists tools."""
    import os
    import sys
    from pathlib import Path

    from batho.core.config import get_config_with_root
    from batho.mcp.profiles import UnknownProfileError

    root = args.root or os.getcwd()
    root_resolved = str(Path(root).resolve())

    cfg = get_config_with_root(Path(root_resolved))
    mcp_cfg = _mcp_cfg_section(cfg)
    try:
        effective_profile = _resolve_cli_profile(args, mcp_cfg)
    except UnknownProfileError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    enable_tools = list(getattr(args, "enable_tool", None) or [])
    disabled, enabled_tools = _resolve_cli_tool_filters(
        effective_profile, mcp_cfg, enable_tools
    )

    if getattr(args, "list_tools", False):
        return _list_tools_output(
            root_resolved,
            effective_profile,
            disabled,
            enabled_tools,
            mcp_cfg,
            bool(getattr(args, "json", False)),
        )

    from batho.mcp.server import run_server

    session_store = getattr(args, "session_store", None)
    no_session_auto_resume = bool(
        getattr(args, "no_session_auto_resume", False)
    )
    raw_sessions = mcp_cfg.get("sessions") if isinstance(mcp_cfg, dict) else None
    sessions_payload = (
        dict(raw_sessions) if isinstance(raw_sessions, dict) else {}
    )
    if session_store is not None:
        from batho.mcp.sessions import SessionConfigError, resolve_store_path

        store_text = str(session_store).strip()
        if not store_text:
            print("error: --session-store path must not be empty", file=sys.stderr)
            return 2
        try:
            resolve_store_path(store_text, root_resolved)
        except SessionConfigError as exc:
            print(f"error: invalid --session-store path: {exc}", file=sys.stderr)
            return 2
        sessions_payload["store_path"] = store_text
    if no_session_auto_resume:
        sessions_payload["auto_resume"] = False

    sessions_config = None
    if sessions_payload:
        from batho.core.config.models import McpSessionsConfig

        sessions_config = McpSessionsConfig(**sessions_payload)

    # Fail-open skill-pack sync: missing or version-drifted pack is
    # installed/refreshed before the server starts. Any failure degrades to a
    # single warning — sync must never prevent `batho mcp` from starting.
    try:
        from batho.install import auto_sync_if_needed

        auto_sync_if_needed(root_cfg=cfg, project_root=root_resolved)
    except Exception as exc:
        from batho.utils.logging import get_logger

        get_logger(__name__).warning("skill_pack_sync_failed", error=str(exc))

    run_server(
        root=root_resolved,
        watch=not args.no_watch,
        disabled_tools=disabled,
        enabled_tools=enabled_tools,
        sessions_config=sessions_config,
        profile=effective_profile,
    )
    return 0
