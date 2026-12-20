"""batho/mcp/tools_impl/lifecycle_tools.py — legacy registration for batho_build, batho_patch, batho_export"""

from __future__ import annotations

import asyncio
import datetime
from pathlib import Path

from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import (
    TextContent,
    ToolAnnotations,
)

from batho.mcp._support import (
    resolve_lifecycle_target,
    tool_meta,
    tool_output_schema,
)
from batho.mcp.errors import (
    CLIENT_ERROR,
    EXTERNAL_ERROR,
    err,
)
from batho.mcp.graph_builder import estimate_tokens
from batho.mcp.tools_impl.common import _as_dict
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.schemas_admin import (
    BATHO_BUILD_OUTPUT_SCHEMA,
    BATHO_EXPORT_OUTPUT_SCHEMA,
    BATHO_PATCH_OUTPUT_SCHEMA,
)
from batho.modules.storage.arrow_bundle.paths import resolve_bundle_dir
from batho.utils.path_sanitizer import (
    PathSecurityError,
    sanitize_path,
)

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.lifecycle_tools")


VALID_EXPORT_VIEWS: frozenset[str] = frozenset(
    {
        "storage",
        "agent",
        "overview",
        "files",
        "symbols",
        "dependencies",
        "delta",
        "rel",
        "attempts",
    }
)


def register_lifecycle_tools(app: FastMCP, rt: ToolRuntime) -> None:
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
        title="Batho Build",
        output_schema=tool_output_schema(BATHO_BUILD_OUTPUT_SCHEMA),
        meta=tool_meta("admin", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=True, destructiveHint=True),
    )
    async def batho_build(
        repo: str | None = None,
        full: bool = False,
        max_workers: int | None = None,
        max_file_size_kb: int | None = None,
        graph_backend: str | None = None,
    ) -> ToolResult:
        """Run a full index build for a repository.

        USE when no .batho artifact exists or a full rebuild was requested —
        creates the complete code graph in .batho/artifact/. DO NOT USE for
        routine file changes (use batho_patch for incremental updates) or when
        the artifact just needs refreshing. Prefer the CLI (`batho build`) for
        interactive sessions; this Tier-3 tool is disabled by default. Returns
        run_id, entity/relationship/file counts, and duration.

        Args:
            repo: Name of the registered repo or root path. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            full: Force a complete rebuild even if an artifact already exists.
            max_workers: Maximum worker threads for indexing.
            max_file_size_kb: Skip files larger than this size in KB.
            graph_backend: Graph engine backend ('networkx').
        """
        try:
            root_path, repo_name, _resolved_via = resolve_lifecycle_target(repo, default_root, registry)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Specify a repo parameter or start server with --root.")

        from batho.orchestrator.build import run_build, BuildOptions

        try:
            options = BuildOptions(
                root=Path(root_path),
                force_full=full,
                max_workers=max_workers,
                max_file_size_kb=max_file_size_kb,
                graph_backend=graph_backend,
            )
            # run_build already acquires InterProcessLock internally on
            # <root>/.batho/batho.lock, so no outer lock is needed here.
            res = await asyncio.to_thread(run_build, options)
            reader_pool.invalidate(repo_name, root_path=root_path)
            res_dict = _as_dict(res)

            if not res_dict.get("success", False):
                msgs = res_dict.get("warnings") or ["Build failed"]
                return err(f"Build failed: {'; '.join(msgs)}", error_type=EXTERNAL_ERROR)

            if "already_built" in res_dict.get("warnings", []):
                msg = f"Repository at `{root_path}` already has an artifact. Use `full=True` to force rebuild or `batho_patch` for incremental updates."
                return ToolResult(content=[TextContent(type="text", text=msg)], structured_content=res_dict)

            entity_count = res_dict.get("entity_count", 0)
            rel_count = res_dict.get("relationship_count", 0)
            run_id = res_dict.get("run_id", "")
            file_count = res_dict.get("file_count", 0)

            markdown = f"## Build Completed Successfully\n\n- Repo: `{repo_name}` (`{root_path}`)\n- Run ID: `{run_id}`\n- Entities: {entity_count}\n- Relationships: {rel_count}\n- Files indexed: {file_count}"
            structured = {
                "success": True,
                "repo": repo_name,
                "run_id": run_id,
                "entity_count": entity_count,
                "relationship_count": rel_count,
                "file_count": file_count,
                "duration_ms": res_dict.get("duration_ms", 0),
            }
            return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
        except Exception as exc:
            LOGGER.error("batho_build_failed", repo=repo_name, error=str(exc))
            return err(f"Build failed: {exc}", error_type=EXTERNAL_ERROR, hint="Check permissions and repository integrity.")

    @app.tool(
        title="Batho Patch",
        output_schema=tool_output_schema(BATHO_PATCH_OUTPUT_SCHEMA),
        meta=tool_meta("admin", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=True, destructiveHint=True, idempotentHint=True),
    )
    async def batho_patch(
        repo: str | None = None,
        max_file_size_kb: int | None = None,
        graph_backend: str | None = None,
    ) -> ToolResult:
        """Run an incremental patch on an existing artifact.

        USE after editing files to update the code graph — content hashing
        detects changed files and updates only those. DO NOT USE on unbuilt
        repositories (run batho_build first) or as a substitute for a full
        rebuild when the artifact is corrupt (use batho_fix / batho_build
        full=True). Prefer the CLI (`batho patch`) when Tier-3 tools are
        disabled. Returns changed-file counts and the new run_id; follow up
        with get_delta to review what changed.

        Note: If the watcher engine is running (default), it auto-patches on file
        changes. Only call this manually if the watcher is off (--no-watch) or
        to force a refresh. May block briefly if the watcher is mid-patch.

        Args:
            repo: Name of the registered repo or root path. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            max_file_size_kb: Skip files larger than this size in KB.
            graph_backend: Graph engine backend.
        """
        try:
            root_path, repo_name, _resolved_via = resolve_lifecycle_target(repo, default_root, registry)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Specify a repo parameter or start server with --root.")

        artifact_dir = resolve_bundle_dir(root_path)
        if not artifact_dir.exists():
            return err(f"No artifact found at {artifact_dir}.", error_type=EXTERNAL_ERROR, hint="Run batho_build first to create the initial artifact.")

        LOGGER.info(
            "mcp_tool_invocation",
            tool="batho_patch",
            repo=repo_name,
            principal="mcp-client",
            timestamp=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        )

        from batho.orchestrator.patch import run_patch, PatchOptions

        try:
            options = PatchOptions(
                root=Path(root_path),
                max_file_size_kb=max_file_size_kb,
                graph_backend=graph_backend,
            )
            # run_patch already acquires InterProcessLock internally on
            # <root>/.batho/batho.lock, so no outer lock is needed here.
            res = await asyncio.to_thread(run_patch, options)
            reader_pool.invalidate(repo_name, root_path=root_path)
            res_dict = _as_dict(res)

            if not res_dict.get("success", False):
                msgs = res_dict.get("warnings") or ["Patch failed"]
                return err(f"Patch failed: {'; '.join(msgs)}", error_type=EXTERNAL_ERROR)

            changes_applied = res_dict.get("changes_applied", 0)
            run_id = res_dict.get("run_id", "")

            if changes_applied == 0:
                markdown = f"## Patch Check\n\nNo changes detected in `{repo_name}`."
            else:
                added = res_dict.get("added", 0)
                modified = res_dict.get("modified", 0)
                deleted = res_dict.get("deleted", 0)
                markdown = f"## Patch Applied Successfully\n\n- Repo: `{repo_name}`\n- Run ID: `{run_id}`\n- Files changed: {changes_applied} (Added: {added}, Modified: {modified}, Deleted: {deleted})\n- Nodes: +{res_dict.get('nodes_added', 0)}, -{res_dict.get('nodes_removed', 0)}, ~{res_dict.get('nodes_modified', 0)}"

            structured = {
                "success": True,
                "repo": repo_name,
                "run_id": run_id,
                "changes_applied": changes_applied,
                "added": res_dict.get("added", 0),
                "modified": res_dict.get("modified", 0),
                "deleted": res_dict.get("deleted", 0),
                "nodes_added": res_dict.get("nodes_added", 0),
                "nodes_removed": res_dict.get("nodes_removed", 0),
                "nodes_modified": res_dict.get("nodes_modified", 0),
                "nodes_renamed": res_dict.get("nodes_renamed", 0),
                "duration_ms": res_dict.get("duration_ms", 0),
            }
            return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
        except Exception as exc:
            LOGGER.error("batho_patch_failed", repo=repo_name, error=str(exc))
            return err(f"Patch failed: {exc}", error_type=EXTERNAL_ERROR, hint="Run batho_build if artifact is corrupted.")

    @app.tool(
        title="Batho Export",
        output_schema=tool_output_schema(BATHO_EXPORT_OUTPUT_SCHEMA),
        meta=tool_meta("admin", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=True, destructiveHint=True),
    )
    async def batho_export(
        repo: str | None = None,
        view: str = "storage",
        output: str | None = None,
        baseline_path: str | None = None,
        index_id: str | None = None,
        filter_pattern: str | None = None,
        category: str = "all",
        token_budget: int | None = None,
        json_mode: bool = True,
        include_relationships: bool = False,
    ) -> ToolResult:
        """Export a JSON view or Pack artifact from the code graph.

        USE for bulk export of graph data (storage/agent/overview/files/
        symbols/dependencies/delta/rel views) to JSON or a transport ZIP pack.
        DO NOT USE for single entity lookup (use get_entity or graph_query) or
        routine querying — this is a bulk/admin operation, disabled by default.
        Returns the output path and (for small JSON views) inline content.

        Args:
            repo: Name of the registered repo or root path.
            view: View type to export ('storage', 'agent', 'overview', 'files', 'symbols', 'dependencies', 'delta', 'rel', 'attempts'). Default: 'storage'.
            output: Path to write the output JSON or ZIP file.
            baseline_path: Repo-relative path to a previously exported storage view JSON; required for view='delta'.
            index_id: Specific index ID.
            filter_pattern: Glob pattern to filter exported files/nodes.
            category: Node category filter.
            token_budget: Maximum tokens for inline export content.
            json_mode: If True (default), export JSON view. If False, export ZIP pack.
            include_relationships: Include relationships in JSON export.
        """
        if view.lower() not in VALID_EXPORT_VIEWS:
            return err(f"Invalid view '{view}'. Must be one of {sorted(VALID_EXPORT_VIEWS)}.", error_type=CLIENT_ERROR)

        try:
            root_path, repo_name, _resolved_via = resolve_lifecycle_target(repo, default_root, registry)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Specify a repo parameter or start server with --root.")

        from batho.orchestrator.export import run_export, ExportOptions

        try:
            out_path = sanitize_path(output, base_dir=root_path, allow_absolute=False) if output else None
        except PathSecurityError as exc:
            return err(f"Output path rejected: {exc}", error_type=CLIENT_ERROR,
                        hint="Output must be a relative path under the repo root.")
        baseline_out = None
        if baseline_path:
            try:
                baseline_out = sanitize_path(baseline_path, base_dir=root_path, allow_absolute=False)
            except PathSecurityError as exc:
                return err(
                    f"Baseline path rejected: {exc}",
                    error_type=CLIENT_ERROR,
                    hint="baseline_path must be a relative path under the repo root.",
                )
        if view.lower() == "delta":
            if baseline_out is None:
                return err(
                    "Delta export requires baseline_path (path to a previously exported storage view JSON).",
                    error_type=CLIENT_ERROR,
                    hint="Export a baseline first: batho_export(view='storage', output='baseline.json'), then pass baseline_path='baseline.json'.",
                )
            if not baseline_out.is_file():
                return err(
                    f"Baseline file not found: {baseline_path}",
                    error_type=CLIENT_ERROR,
                    hint="Export a baseline storage view first and pass its repo-relative path as baseline_path.",
                )
        try:
            options = ExportOptions(
                root=Path(root_path),
                view=view,
                output=out_path,
                baseline_path=baseline_out,
                filter_pattern=filter_pattern,
                category=category,
                index_id=index_id,
                token_budget=token_budget,
                include_relationships=include_relationships,
                pack=not json_mode,
            )
            res = await asyncio.to_thread(run_export, options)
            res_dict = _as_dict(res)

            if not res_dict.get("success", False):
                errs = res_dict.get("errors", ["Unknown export error"])
                return err(f"Export failed: {'; '.join(errs)}", error_type=EXTERNAL_ERROR)

            out_file = res_dict.get("output_path")
            target_file = str(out_file) if out_file else (str(out_path) if out_path else None)
            if json_mode and target_file and Path(target_file).exists():
                try:
                    target_path = Path(target_file)
                    file_size = target_path.stat().st_size
                    MAX_EXPORT_READ_BYTES = 1_000_000
                    if file_size > MAX_EXPORT_READ_BYTES:
                        toks = file_size // 4
                        if token_budget and toks > token_budget:
                            markdown = f"## Export Completed\n\nOutput saved to file `{target_file}` ({toks} tokens exceeds budget of {token_budget})."
                        else:
                            markdown = f"## Export Completed\n\nOutput saved to file `{target_file}` ({file_size} bytes). File is too large to return in the message ({MAX_EXPORT_READ_BYTES} byte cap)."
                        structured = {"success": True, "output_path": target_file, "file_size": file_size, "tokens": toks}
                        return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
                    content_text = target_path.read_text(encoding="utf-8")
                    toks = estimate_tokens(content_text)
                    if token_budget and toks > token_budget:
                        markdown = f"## Export Completed\n\nOutput saved to file `{target_file}` ({toks} tokens exceeds budget of {token_budget})."
                        structured = {"success": True, "output_path": target_file, "tokens": toks}
                    else:
                        markdown = f"## Export Result\n\n```json\n{content_text[:5000]}\n```" + ("\n...(content truncated for display)..." if len(content_text) > 5000 else "")
                        structured = {"success": True, "output_path": target_file, "data": res_dict}
                    return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
                except Exception as exc:
                    LOGGER.warning(
                        "batho_export_inline_read_failed",
                        output=target_file,
                        error_type=type(exc).__name__,
                    )

            markdown = f"## Export Completed\n\nArtifact saved to `{target_file or 'configured path'}`."
            structured = {"success": True, "output_path": target_file, "result": res_dict}
            return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
        except Exception as exc:
            LOGGER.error("batho_export_failed", repo=repo_name, error=str(exc))
            return err(f"Export failed: {exc}", error_type=EXTERNAL_ERROR, hint="Check logs for details and retry.")
