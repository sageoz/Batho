"""batho/mcp/tools_impl/delta_tools.py — legacy registration for get_delta"""

from __future__ import annotations

from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import (
    TextContent,
    ToolAnnotations,
)

from batho.mcp._support import (
    artifact_error_for_resolution,
    pagination_block,
    tool_meta,
    tool_output_schema,
    validate_limit_offset,
    validate_response_format,
)
from batho.mcp.delta_reader import (
    build_delta_structured,
    format_delta_markdown,
    read_delta_page,
)
from batho.mcp.errors import (
    CLIENT_ERROR,
    EXTERNAL_ERROR,
    err,
)
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.schemas import GET_DELTA_OUTPUT_SCHEMA

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.delta_tools")


def register_delta_tools(app: FastMCP, rt: ToolRuntime) -> None:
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
        title="Get Delta",
        output_schema=tool_output_schema(GET_DELTA_OUTPUT_SCHEMA),
        meta=tool_meta("retrieval", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def get_delta(
        repo: str | None = None,
        run_id: str | None = None,
        change_kind: str | None = None,
        file_path: str | None = None,
        limit: int = 100,
        offset: int = 0,
        response_format: str = "concise",
    ) -> ToolResult:
        """Get incremental changes from the latest patch run (or a specific run).

        USE instead of git diff for structural change review — after
        'batho patch', this returns node-level added/removed/modified/renamed
        changes with delta stats. DO NOT USE before any patch run exists (run
        'batho patch' first), and do NOT re-scan the entire codebase — this
        returns node-level changes only. The graph is already updated via
        MVCC — no server restart needed.
        Returns changes list, delta_stats, and run_info.

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            run_id: Specific patch run ID. If None, uses the latest completed run.
            change_kind: Filter to 'added', 'removed', 'modified', or 'renamed'. None = all.
            file_path: Filter to changes in a specific file.
            limit: Maximum changes to return. Default: 100.
            offset: Pagination offset. Default: 0.
            response_format: 'concise' (default), 'detailed'.
        """
        limit, offset, page_err = validate_limit_offset(limit, offset)
        if page_err is not None:
            return page_err
        fmt_err = validate_response_format(response_format)
        if fmt_err is not None:
            return fmt_err
        try:
            repo_name, reader, resolved_via = app_context.resolve_repo(repo)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error

        page = read_delta_page(
            reader, run_id=run_id, change_kind=change_kind,
            file_path=file_path, limit=limit, offset=offset,
        )
        changes, delta_stats, run_info = page.changes, page.delta_stats, page.run_info

        if not run_info and not changes:
            return err("No patch runs found.",
                         error_type=EXTERNAL_ERROR, hint="Run 'batho patch --root <path>' first to create incremental changes.")

        markdown = format_delta_markdown(changes, delta_stats, run_info, response_format)
        structured = build_delta_structured(changes, delta_stats, run_info)
        structured.setdefault("meta", {})["resolved_via"] = resolved_via
        structured["meta"]["pagination"] = page.pagination or pagination_block(
            limit=limit, offset=offset, total=len(changes), returned=len(changes)
        )
        res = ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
        return _inject_banner(res, repo_name, file_path=file_path)
