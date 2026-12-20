"""batho/mcp/tools_impl/history_tools.py — legacy registration for batho_history"""

from __future__ import annotations

from collections import defaultdict

from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import (
    TextContent,
    ToolAnnotations,
)

from batho.mcp._support import (
    artifact_error_for_resolution,
    canonicalize_input_path,
    pagination_block,
    tool_meta,
    tool_output_schema,
    validate_limit_offset,
)
from batho.mcp.errors import (
    CLIENT_ERROR,
    err,
)
from batho.mcp.tools_impl.common import _changelog_with_paths
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.schemas_admin import BATHO_HISTORY_OUTPUT_SCHEMA
from batho.utils.path_sanitizer import PathSecurityError

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.history_tools")


def register_history_tools(app: FastMCP, rt: ToolRuntime) -> None:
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
        title="Batho History",
        output_schema=tool_output_schema(BATHO_HISTORY_OUTPUT_SCHEMA),
        meta=tool_meta("diagnostics", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def batho_history(
        repo: str | None = None,
        run_id: str | None = None,
        entity_id: str | None = None,
        file_path: str | None = None,
        since: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> ToolResult:
        """Query node-level change history across runs, entities, or files.

        USE instead of git history for structural history — per-run change lists,
        single-entity history across runs, or per-file change history. Must
        provide exactly ONE of run_id, entity_id, or file_path. DO NOT USE for
        the latest patch delta (use get_delta) or line-level diffs (use git).
        Returns the matching change records with entity names and change kinds.

        Args:
            repo: Name of the registered repo.
            run_id: Fetch all file and node changes in a specific run.
            entity_id: Fetch historical changes for a single entity across runs.
            file_path: Fetch node changes for a specific file across runs.
            since: Run ID threshold when querying entity history (only with entity_id).
            limit: Maximum rows to return per page (1..500). Default: 50.
            offset: Zero-based pagination offset. Default: 0.
        """
        limit, offset, page_err = validate_limit_offset(limit, offset)
        if page_err is not None:
            return page_err
        targets = [t for t in (run_id, entity_id, file_path) if t is not None]
        if len(targets) != 1:
            return err("Must specify exactly ONE of run_id, entity_id, or file_path.", error_type=CLIENT_ERROR, hint="Provide exactly one target parameter.")
        if since and not entity_id:
            return err("Parameter 'since' can only be used with 'entity_id'.", error_type=CLIENT_ERROR, hint="Remove 'since' or use it with 'entity_id'.")

        try:
            repo_name, reader, resolved_via = app_context.resolve_repo(repo)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error

        if run_id:
            run_meta = reader.get_run(run_id)
            if not run_meta:
                return err(f"Run '{run_id}' not found.", error_type=CLIENT_ERROR)
            all_changes = _changelog_with_paths(reader, reader.get_file_changelog_raw(since_run_uuid=run_id))
            total = len(all_changes)
            changes = all_changes[offset:offset + limit]
            lines = [f"## Diff for Run `{run_id}`", ""]
            if not changes:
                lines.append("No node changes recorded for this run (node changelog is populated by patch runs; build/plugins_apply runs may have no per-node changelog — use batho_list_runs/batho_status).")
            else:
                by_kind = defaultdict(list)
                for c in changes:
                    by_kind[c.get("change_kind", "unknown")].append(c)
                for kind in ("added", "removed", "modified", "renamed"):
                    items = by_kind[kind]
                    if items:
                        lines.append(f"### {kind.capitalize()} ({len(items)})")
                        for item in sorted(items, key=lambda x: (x.get("file_path", ""), x.get("entity_name", ""))):
                            lines.append(f"- [{item.get('entity_type')}] **{item.get('entity_name')}** in `{item.get('file_path')}` (`{item.get('entity_id')}`)")
            structured = {"run_id": run_id, "changes": changes}

        elif entity_id:
            since_completed_at = None
            if since:
                srun = reader.get_run(since)
                if not srun:
                    return err(f"Run '{since}' not found.", error_type=CLIENT_ERROR)
                since_completed_at = srun.get("completed_at")
            all_history = _changelog_with_paths(
                reader,
                reader.get_file_node_history(
                    entity_id,
                    since_completed_at=since_completed_at,
                    since_run_uuid=since,
                ),
            )
            total = len(all_history)
            history = all_history[offset:offset + limit]
            lines = [f"## History for Entity `{entity_id}`", ""]
            if not history:
                lines.append("No history found for entity (node history is recorded by patch runs; use batho_list_runs/batho_status to inspect build/plugins_apply runs).")
            else:
                for entry in history:
                    lines.append(f"- `{entry.get('base_run_uuid')}` → `{entry.get('run_uuid')}` [{entry.get('change_kind')}]")
            structured = {"entity_id": entity_id, "history": history}

        else:  # file_path
            try:
                norm_fp = canonicalize_input_path(str(file_path))
            except PathSecurityError as exc:
                return err(
                    f"Invalid file_path: {exc}",
                    error_type=CLIENT_ERROR,
                    hint="Pass a repo-relative forward-slash path (e.g. 'src/main.py').",
                )
            all_results = _changelog_with_paths(reader, reader.get_file_changelog_raw(rel_path=norm_fp))
            total = len(all_results)
            results = all_results[offset:offset + limit]
            lines = [f"## Node Changes for File `{norm_fp}`", ""]
            if not results:
                lines.append("No node changes found for this file (node changelog is recorded by patch runs; use batho_list_runs/batho_status for other run types).")
            else:
                for item in results:
                    lines.append(f"- [{item.get('change_kind')}] **{item.get('entity_name')}** [{item.get('entity_type')}] (`{item.get('base_run_uuid')}` → `{item.get('run_uuid')}`)")
            structured = {"file_path": norm_fp, "changes": results}

        history_items = structured.get("changes")
        if history_items is None:
            history_items = structured.get("history", [])
        structured["meta"] = {
            "resolved_via": resolved_via,
            "pagination": pagination_block(
                limit=limit,
                offset=offset,
                total=total,
                returned=len(history_items),
            ),
        }
        return ToolResult(content=[TextContent(type="text", text="\n".join(lines))], structured_content=structured)
