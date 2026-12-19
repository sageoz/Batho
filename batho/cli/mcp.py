"""CLI subcommand: batho mcp

Thin argparse wrapper that starts the Batho MCP server.
"""

from __future__ import annotations

import argparse


def register_mcp_parser(subparsers: argparse._SubParsersAction) -> None:
    """Register the `mcp` subcommand on the given subparsers action."""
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


def cmd_mcp(args: argparse.Namespace) -> int:
    """Execute the mcp command — starts the MCP server."""
    import os
    from pathlib import Path

    from batho.core.config import get_config_with_root
    from batho.mcp.server import run_server

    root = args.root or os.getcwd()
    root_resolved = str(Path(root).resolve())

    # Compute the effective disabled set: resolve config (tools.disabled or
    # toolsets), then remove any tools the user explicitly enabled via
    # --enable-tool. None → the server resolves its secure default itself.
    cfg = get_config_with_root(Path(root_resolved))
    mcp_cfg = cfg.get("mcp", {})
    from batho.mcp.tools import DEFAULT_DISABLED_TOOLS, resolve_disabled_tools
    disabled = resolve_disabled_tools(mcp_cfg)
    if disabled is None and args.enable_tool:
        disabled = set(DEFAULT_DISABLED_TOOLS)
    if disabled is not None:
        disabled -= set(args.enable_tool)

    session_store = getattr(args, "session_store", None)
    no_session_auto_resume = bool(
        getattr(args, "no_session_auto_resume", False)
    )
    raw_sessions = mcp_cfg.get("sessions") if isinstance(mcp_cfg, dict) else None
    sessions_payload = (
        dict(raw_sessions) if isinstance(raw_sessions, dict) else {}
    )
    if session_store is not None:
        import sys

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
        sessions_config=sessions_config,
    )
    return 0
