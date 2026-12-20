"""batho/mcp/tools_impl/lifecycle_admin_tools.py — legacy registration for batho_gc, batho_fix, batho_load"""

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
from batho.mcp.tools_impl.common import (
    _as_dict,
    _with_repo_lock,
)
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.schemas_admin import (
    BATHO_FIX_OUTPUT_SCHEMA,
    BATHO_GC_OUTPUT_SCHEMA,
    BATHO_LOAD_OUTPUT_SCHEMA,
)
from batho.modules.storage.arrow_bundle.paths import resolve_bundle_dir
from batho.utils.path_sanitizer import (
    PathSecurityError,
    sanitize_path,
)

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.lifecycle_admin_tools")


def register_lifecycle_admin_tools(app: FastMCP, rt: ToolRuntime) -> None:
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
        title="Batho GC",
        output_schema=tool_output_schema(BATHO_GC_OUTPUT_SCHEMA),
        meta=tool_meta("admin", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=True),
    )
    async def batho_gc(
        repo: str | None = None,
        subcommand: str = "status",
        run_uuid: str | None = None,
        older_than: int | None = None,
    ) -> ToolResult:
        """Run garbage collection and maintenance on an artifact database.

        USE to prune old runs, vacuum storage, or remove orphan blobs
        (subcommands: status, run, runs, vacuum, orphans). DO NOT USE during
        active indexing operations, and do NOT use for routine queries — this
        is a destructive admin operation, disabled by default. Returns the GC
        subcommand result with a human-readable message.

        Args:
            repo: Name of the registered repo or root path.
            subcommand: GC action ('status', 'run', 'runs', 'vacuum', 'orphans'). Default: 'status'.
            run_uuid: Specific run UUID to prune (required if subcommand='run').
            older_than: Prune runs older than N days (required if subcommand='runs').
        """
        valid_subs = {"status", "run", "runs", "vacuum", "orphans"}
        if subcommand not in valid_subs:
            return err(f"Invalid subcommand '{subcommand}'. Must be one of {sorted(valid_subs)}.", error_type=CLIENT_ERROR)

        if subcommand == "run" and not run_uuid:
            return err("subcommand='run' requires run_uuid parameter.", error_type=CLIENT_ERROR)
        if subcommand == "runs" and older_than is None:
            return err("subcommand='runs' requires older_than parameter.", error_type=CLIENT_ERROR)

        try:
            root_path, repo_name, _resolved_via = resolve_lifecycle_target(repo, default_root, registry)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Specify a repo parameter or start server with --root.")

        from batho.orchestrator.gc import run_gc, GCOptions

        try:
            options = GCOptions(
                root=Path(root_path),
                command=subcommand,
                run_uuid=run_uuid,
                older_than=older_than,
            )
            res = await asyncio.to_thread(_with_repo_lock, root_path, lambda: run_gc(options))
            reader_pool.invalidate(repo_name, root_path=root_path)
            res_dict = _as_dict(res)

            msg = res_dict.get("message", f"GC {subcommand} completed successfully.")
            markdown = f"## Garbage Collection: `{subcommand}`\n\n{msg}"
            structured = {"success": res_dict.get("success", True), "subcommand": subcommand, "result": res_dict}
            return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
        except Exception as exc:
            LOGGER.error("batho_gc_failed", repo=repo_name, error=str(exc))
            return err(f"GC failed: {exc}", error_type=EXTERNAL_ERROR, hint="Check logs for details and retry.")

    @app.tool(
        title="Batho Fix",
        output_schema=tool_output_schema(BATHO_FIX_OUTPUT_SCHEMA),
        meta=tool_meta("admin", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=True),
    )
    async def batho_fix(
        repo: str | None = None,
        deep: bool = False,
        dry_run: bool = False,
        target: str = "all",
        phase: int | None = None,
        parallel: bool = False,
    ) -> ToolResult:
        """Run integrity verification and repair on an artifact database.

        USE when the artifact is corrupt or fails to load — verifies bundle,
        state, blobs, and graph integrity, optionally repairing issues. Start
        with dry_run=True to inspect before modifying. DO NOT USE as a routine
        health check (use batho_status) or with dry_run=False before issues
        have been verified. Returns a markdown report plus issue/repair counts.

        Args:
            repo: Name of the registered repo.
            deep: Perform deep table-level structural checks.
            dry_run: Inspect issues without modifying the database.
            target: Target checks ('all', 'bundle', 'state', 'blobs', 'graph'). Default: 'all'.
            phase: Repair phase filter (1-4).
            parallel: Run checks in parallel threads.
        """
        valid_targets = {"all", "bundle", "state", "blobs", "graph"}
        if target not in valid_targets:
            return err(
                f"Invalid target '{target}'. Must be one of {sorted(valid_targets)}.",
                error_type=CLIENT_ERROR,
            )

        try:
            root_path, repo_name, _resolved_via = resolve_lifecycle_target(repo, default_root, registry)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Specify a repo parameter or start server with --root.")

        artifact_dir = resolve_bundle_dir(root_path)
        if not artifact_dir.exists():
            return err(f"No artifact bundle found at {artifact_dir}.", error_type=EXTERNAL_ERROR)

        LOGGER.info(
            "mcp_tool_invocation",
            tool="batho_fix",
            repo=repo_name,
            principal="mcp-client",
            timestamp=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        )

        from batho.modules.integrity.engine import FixEngine
        from batho.modules.integrity.report import ReportGenerator

        def _run_fix_inner():
            engine = FixEngine(
                root=Path(root_path),
                deep_mode=deep,
                dry_run=dry_run,
                target=target,
                phase=phase,
                parallel=parallel,
                verbose=False,
            )
            result = engine.run()
            rep_gen = ReportGenerator(format="markdown")
            markdown_report = rep_gen.generate(result)
            return result, markdown_report

        def _run_fix_locked():
            return _with_repo_lock(root_path, _run_fix_inner)

        try:
            result, markdown_report = await asyncio.to_thread(_run_fix_locked)
            reader_pool.invalidate(repo_name, root_path=root_path)

            summary = getattr(result, "summary", None)
            repairs = getattr(result, "repairs", []) or []
            structured = {
                "success": True,
                "repo": repo_name,
                "issues_found": getattr(summary, "total_findings", 0) if summary else 0,
                "repaired": getattr(summary, "repairs_successful", 0) if summary else 0,
                "repairs_attempted": getattr(summary, "repairs_attempted", 0) if summary else 0,
                "checks_passed": getattr(summary, "checks_passed", 0) if summary else 0,
                "checks_failed": getattr(summary, "checks_failed", 0) if summary else 0,
                "checks_fixed": getattr(summary, "checks_fixed", 0) if summary else 0,
                "checks_skipped": getattr(summary, "checks_skipped", 0) if summary else 0,
                "repairs_count": len(repairs),
                "dry_run": dry_run,
            }
            return ToolResult(content=[TextContent(type="text", text=markdown_report)], structured_content=structured)
        except Exception as exc:
            LOGGER.error("batho_fix_failed", repo=repo_name, error=str(exc))
            return err(f"Fix failed: {exc}", error_type=EXTERNAL_ERROR, hint="Check logs for details and retry.")

    @app.tool(
        title="Batho Load",
        output_schema=tool_output_schema(BATHO_LOAD_OUTPUT_SCHEMA),
        meta=tool_meta("admin", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=True),
    )
    async def batho_load(
        artifact_path: str,
        repo: str | None = None,
        force: bool = False,
    ) -> ToolResult:
        """Unpack an artifact into .batho/artifact/ from a transport ZIP or unpacked artifact directory.

        USE to install a pre-built artifact received from another machine or
        CI (a Pack ZIP from batho_export json_mode=False), or to restore an
        unpacked artifact directory (for example `.batho` or `.batho/artifact`)
        produced by a build/copy. DO NOT USE on corrupted archives, and do NOT
        use when the artifact can be rebuilt locally (batho_build is cheaper).
        Returns the installed generation and table count.

        Args:
            artifact_path: Relative path (under the repo root) to the input ZIP
                transport file OR an unpacked artifact directory containing
                meta.json (e.g. `.batho` or `.batho/artifact`).
            repo: Name of the registered repo to install into.
            force: Overwrite existing artifact without prompting.
        """
        try:
            root_path, repo_name, _resolved_via = resolve_lifecycle_target(repo, default_root, registry)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Specify a repo parameter or start server with --root.")

        try:
            zip_file = sanitize_path(artifact_path, base_dir=root_path, allow_absolute=False)
        except PathSecurityError as exc:
            return err(f"Artifact path rejected: {exc}", error_type=CLIENT_ERROR,
                        hint="artifact_path must be a relative path under the repo root.")
        if not zip_file.exists():
            return err(f"Artifact path not found: {artifact_path}", error_type=CLIENT_ERROR,
                        hint="Pass a repo-root-relative ZIP transport file or an unpacked artifact directory (e.g. .batho or .batho/artifact).")

        from batho.orchestrator.load import run_load, LoadOptions

        try:
            options = LoadOptions(
                root=Path(root_path),
                artifact_path=zip_file,
                force=force,
            )
            res = await asyncio.to_thread(_with_repo_lock, root_path, lambda: run_load(options))
            reader_pool.invalidate(repo_name, root_path=root_path)
            res_dict = _as_dict(res)

            if not res_dict.get("success", False):
                errs = res_dict.get("errors") or [res_dict.get("message") or "Load failed"]
                return err(f"Load failed: {'; '.join(errs)}", error_type=EXTERNAL_ERROR)

            gen = res_dict.get("generation", 0)
            tables_loaded = res_dict.get("tables_loaded", 0)

            source_label = "unpacked artifact directory" if zip_file.is_dir() else "ZIP transport file"
            markdown = f"## Artifact Loaded Successfully\n\n- Target repo: `{repo_name}`\n- Source: `{artifact_path}` ({source_label})\n- Generation: {gen}\n- Tables unpacked: {tables_loaded}"

            structured = {
                "success": True,
                "repo": repo_name,
                "generation": gen,
                "tables_loaded": tables_loaded,
            }
            return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
        except Exception as exc:
            LOGGER.error("batho_load_failed", repo=repo_name, error=str(exc))
            return err(f"Load failed: {exc}", error_type=EXTERNAL_ERROR)
