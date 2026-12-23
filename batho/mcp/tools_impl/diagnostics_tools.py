"""batho/mcp/tools_impl/diagnostics_tools.py — registration for batho_status"""

from __future__ import annotations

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
    pagination_block,
    tool_meta,
    tool_output_schema,
    validate_limit_offset,
)
from batho.mcp.errors import (
    CLIENT_ERROR,
    EXTERNAL_ERROR,
    err,
)
from batho.mcp.registry import (
    RepoEntry,
    RepoRegistry,
)
from batho.mcp.status import active_tables as status_active_tables
from batho.mcp.status import artifact_identity as status_artifact_identity
from batho.mcp.status import metadata_coverage as status_metadata_coverage
from batho.mcp.status import reconcile_counts as status_reconcile_counts
from batho.mcp.status import refinement_status as status_refinement_status
from batho.mcp.status import server_status as status_server_status
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.schemas_admin import (
    BATHO_LIST_RUNS_OUTPUT_SCHEMA,
    BATHO_STATUS_OUTPUT_SCHEMA,
)
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.diagnostics_tools")


def register_diagnostics_tools(app: FastMCP, rt: ToolRuntime) -> None:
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
        title="Batho Status",
        output_schema=tool_output_schema(BATHO_STATUS_OUTPUT_SCHEMA),
        meta=tool_meta("diagnostics", True),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            openWorldHint=False,
            destructiveHint=False,
            idempotentHint=True,
        ),
    )
    def batho_status(repo: str | None = None) -> ToolResult:
        """Show artifact and watcher status for one or all repos.

        USE FIRST in any session to verify the artifact exists and is fresh
        (staleness banner, sync state, run count) before running graph queries.
        DO NOT USE for code structure questions (use graph tools) or to change
        state (it is read-only). Returns per-repo artifact presence, run count,
        latest run, watcher state, and pending files.

        Args:
            repo: Name of the registered repo. If None, shows status for all repos.
        """
        entries: list[RepoEntry] = []
        if repo:
            e = registry.get(repo) if registry else None
            if not e and default_root:
                e = RepoEntry(name="default", path=default_root)
            if not e:
                return err(
                    f"Repo '{repo}' not found.",
                    error_type=CLIENT_ERROR,
                    hint="Call batho_repos(action='list') to see registered repos.",
                )
            entries = [e]
        elif registry:
            entries = registry.list_all()
        elif default_root:
            entries = [RepoEntry(name="default", path=default_root)]

        if not entries:
            return err(
                "No repos registered or root specified.",
                error_type=CLIENT_ERROR,
                hint="Call batho_repos(action='add') to register a repository.",
            )

        watcher_status = watcher.status() if watcher else {}
        resolved_default, resolved_via = (
            registry.resolve_default() if registry else (None, "none")
        )
        sticky_default = registry.default_name() if registry else None
        results = []
        lines = ["## Batho System Status", ""]

        primary_entry = None
        if repo:
            primary_entry = entries[0]
        elif resolved_default is not None:
            primary_entry = next(
                (e for e in entries if e.name == resolved_default.name), None
            )
        if primary_entry is None:
            primary_entry = next(
                (e for e in entries if RepoRegistry.has_artifact(e)), entries[0]
            )
        health_reader: BathoBundleReader | None = None

        for entry in entries:
            is_primary = entry is primary_entry
            has_art = RepoRegistry.has_artifact(entry)
            run_count = 0
            latest_run_uuid = None
            unindexed_count = 0
            dangling_edges = None
            if has_art:
                try:
                    r = (
                        reader_pool.get_by_repo(entry.name)
                        if registry and registry.get(entry.name)
                        else reader_pool.get_by_root(entry.path)
                    )
                    if is_primary:
                        health_reader = r
                    runs = r.get_all_runs()
                    run_count = len(runs)
                    if runs:
                        latest_run_uuid = runs[-1].get("run_uuid")
                    # Coverage + resolution-quality surface: unindexed files
                    # (oversize/binary skips) and the dangling-edge ratio.
                    tracking = r.get_all_file_tracking()
                    unindexed_count = sum(
                        1 for tr in tracking.values() if not tr.get("is_indexed", False)
                    )
                    rels = r.read_table("rels_views")
                    if rels.num_rows > 0:
                        dangling = (
                            pc.sum(
                                pc.cast(
                                    pc.starts_with(
                                        rels.column("target_id"), "unresolved:"
                                    ),
                                    pa.int64(),
                                )
                            ).as_py()
                            or 0
                        )
                        dangling_edges = {
                            "count": dangling,
                            "pct": round(100 * dangling / rels.num_rows, 1),
                        }
                except Exception as exc:
                    LOGGER.warning(
                        "status_repo_stats_failed",
                        repo=entry.name,
                        error_type=type(exc).__name__,
                    )

            ws = watcher_status.get(entry.name, {})
            is_watching = ws.get("watching", entry.watch)
            sync_state = ws.get("sync_state", entry.sync_state)
            pending_files = ws.get("pending_files", [])
            watch_mode = ws.get("mode", entry.watch_mode)
            oldest_age = ws.get("oldest_pending_age_s", 0)
            last_flush_reason = ws.get("last_flush_reason")
            vcs_op_hold = ws.get("vcs_op_hold", False)
            last_synced = entry.last_synced

            status_icon = (
                "✓"
                if sync_state == "idle"
                else ("⏳" if sync_state in ("pending", "patching") else "❌")
            )
            is_default = (
                resolved_default is not None and entry.name == resolved_default.name
            )
            default_tag = " — ← default" if is_default else ""
            lines.append(f"### {entry.name} ({status_icon} {sync_state}){default_tag}")
            lines.append(f"- Path: `{entry.path}`")
            lines.append(
                f"- Artifact: {'✓ present' if has_art else '✗ missing'} ({run_count} runs, latest: `{latest_run_uuid or 'N/A'}`)"
            )
            if unindexed_count:
                lines.append(f"- Unindexed files: {unindexed_count}")
            if dangling_edges is not None:
                lines.append(
                    f"- Dangling edges: {dangling_edges['count']} ({dangling_edges['pct']}%)"
                )
            lines.append(
                f"- Watcher: {'✓ active' if is_watching else '✗ inactive'} (mode: {watch_mode}, debounce: {entry.debounce_ms}ms)"
            )
            if pending_files:
                age_str = f", oldest {oldest_age}s ago" if oldest_age else ""
                lines.append(
                    f"- Pending files ({len(pending_files)}{age_str}): {', '.join(pending_files[:5])}{'...' if len(pending_files) > 5 else ''}"
                )
            if vcs_op_hold:
                lines.append("- Git operation in progress — re-index deferred")
            if last_flush_reason:
                lines.append(f"- Last flush: {last_flush_reason}")
            if last_synced:
                lines.append(f"- Last synced: {last_synced}")
            lines.append("")

            results.append(
                {
                    "repo": entry.name,
                    "path": entry.path,
                    "has_artifact": has_art,
                    "default": is_default,
                    "run_count": run_count,
                    "latest_run_uuid": latest_run_uuid,
                    "unindexed_files": unindexed_count,
                    "dangling_edges": dangling_edges,
                    "watching": is_watching,
                    "watch_mode": watch_mode,
                    "sync_state": sync_state,
                    "pending_sync_files": pending_files,
                    "oldest_pending_age_s": oldest_age,
                    "last_flush_reason": last_flush_reason,
                    "vcs_op_hold": vcs_op_hold,
                    "last_synced": last_synced,
                    "debounce_ms": entry.debounce_ms,
                }
            )

        if (
            health_reader is None
            and primary_entry is not None
            and RepoRegistry.has_artifact(primary_entry)
        ):
            try:
                health_reader = (
                    reader_pool.get_by_repo(primary_entry.name)
                    if registry and registry.get(primary_entry.name)
                    else reader_pool.get_by_root(primary_entry.path)
                )
            except Exception as exc:
                LOGGER.warning(
                    "status_health_reader_failed",
                    repo=primary_entry.name,
                    error_type=type(exc).__name__,
                )
                health_reader = None

        health_root = primary_entry.path if primary_entry is not None else None
        identity = status_artifact_identity(health_reader)
        coverage = status_metadata_coverage(health_reader, root=health_root)
        reconciliation = status_reconcile_counts(health_reader)
        from batho import __version__ as batho_version

        server_block = status_server_status(
            batho_version,
            status_server_state.get("tool_count", 0),
            status_server_state.get("transport", "stdio"),
        )
        structured = {
            "repos": results,
            "total": len(results),
            "sticky_default": sticky_default,
            "resolved_via": resolved_via,
            "artifact_schema_version": identity["artifact_schema_version"],
            "generation": identity["generation"],
            "active_tables": status_active_tables(health_reader),
            "count_reconciliation": reconciliation,
            "metadata_coverage": coverage,
            "refinement": status_refinement_status(health_root),
            "server": server_block,
        }
        return ToolResult(
            content=[TextContent(type="text", text="\n".join(lines).strip())],
            structured_content=structured,
        )

    @app.tool(
        title="Batho List Runs",
        output_schema=tool_output_schema(BATHO_LIST_RUNS_OUTPUT_SCHEMA),
        meta=tool_meta("diagnostics", True),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            openWorldHint=False,
            destructiveHint=False,
            idempotentHint=True,
        ),
    )
    def batho_list_runs(
        repo: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> ToolResult:
        """List patch/build run IDs for a repo.

        USE to discover run history before get_delta / batho_history (pick a
        run_id) or to confirm a patch advanced the artifact generation.
        DO NOT USE for change contents (use get_delta) or artifact freshness
        (use batho_status). Returns run UUIDs, types, timestamps, and git
        commits.

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            limit: Maximum runs to return. Default: 20.
            offset: Zero-based pagination offset. Default: 0.
        """
        limit, offset, page_err = validate_limit_offset(limit, offset)
        if page_err is not None:
            return page_err
        try:
            repo_name, reader, resolved_via = app_context.resolve_repo(repo)
        except ValueError as e:
            return err(
                str(e),
                error_type=CLIENT_ERROR,
                hint="Call batho_repos(action='list') to see available repos.",
            )
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error

        runs = reader.get_all_runs()
        if not runs:
            return err(
                "No runs found in artifact.",
                error_type=EXTERNAL_ERROR,
                hint="Run 'batho build' first.",
            )

        ordered_runs = list(reversed(runs))
        recent_runs = ordered_runs[offset : offset + limit]
        lines = [f"## Run History for `{repo_name}` ({len(runs)} total runs)", ""]
        structured_runs = []
        for r in recent_runs:
            ruid = r.get("run_uuid", "")
            # No run_type column in RUNS_SCHEMA — derive from the run_uuid
            # prefix (patch_*, build_*, plugins_apply_*).
            if ruid.startswith("plugins_apply_"):
                rtype = "plugins_apply"
            else:
                rtype = ruid.split("_", 1)[0] if "_" in ruid else "unknown"
            started = r.get("started_at", "")
            commit = r.get("git_commit", "")
            lines.append(f"- `{ruid}` [{rtype}] {started} (commit: {commit or 'N/A'})")
            structured_runs.append(
                {
                    "run_uuid": ruid,
                    "run_type": rtype,
                    "started_at": started,
                    "completed_at": r.get("completed_at"),
                    "git_commit": commit,
                }
            )

        structured = {
            "repo": repo_name,
            "runs": structured_runs,
            "total_runs": len(runs),
            "resolved_via": resolved_via,
            "meta": {
                "pagination": pagination_block(
                    limit=limit,
                    offset=offset,
                    total=len(runs),
                    returned=len(structured_runs),
                ),
            },
        }
        return ToolResult(
            content=[TextContent(type="text", text="\n".join(lines))],
            structured_content=structured,
        )
