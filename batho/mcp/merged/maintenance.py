"""batho/mcp/merged/maintenance.py — merged admin lifecycle tool."""

from __future__ import annotations

import subprocess
import sys
from typing import TYPE_CHECKING, Any

from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations

from batho.mcp._support import resolve_lifecycle_target, result_meta, tool_meta, tool_output_schema
from batho.mcp.errors import CLIENT_ERROR, EXTERNAL_ERROR, err
from batho.utils.logging import get_logger

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from batho.mcp.merged import MergedToolContext

LOGGER = get_logger(__name__, component="mcp.merged.maintenance")

TOOL_NAMES: tuple[str, ...] = ("batho_maintenance",)

VALID_ACTIONS: frozenset[str] = frozenset(
    {"build", "patch", "fix", "export", "gc", "load"}
)

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": sorted(VALID_ACTIONS)},
        "success": {"type": "boolean"},
        "exit_code": {"type": "integer"},
        "stdout": {"type": "string"},
        "stderr": {"type": "string"},
        "meta": {"type": "object"},
    },
    "required": ["action", "success", "exit_code", "meta"],
    "additionalProperties": True,
}


def register(app: FastMCP, ctx: MergedToolContext) -> None:
    if "batho_maintenance" not in ctx.allowed_names:
        return

    registry = ctx.registry
    default_root = ctx.default_root

    @app.tool(
        title="Batho Maintenance",
        output_schema=tool_output_schema(SCHEMA),
        meta=tool_meta("admin", False),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=True,
            openWorldHint=True,
            idempotentHint=False,
        ),
    )
    def batho_maintenance(
        action: str,
        repo: str | None = None,
        dry_run: bool = False,
        full: bool = False,
        max_workers: int | None = None,
        max_file_size_kb: int | None = None,
        graph_backend: str | None = None,
        view: str = "storage",
        output: str | None = None,
        index_id: str | None = None,
        filter_pattern: str | None = None,
        category: str | None = None,
        token_budget: int | None = None,
        json_mode: bool = False,
        include_relationships: bool = False,
        subcommand: str = "status",
        run_uuid: str | None = None,
        older_than: str | None = None,
        deep: bool = False,
        target: str | None = None,
        phase: str | None = None,
        parallel: bool = False,
        artifact_path: str | None = None,
        force: bool = False,
    ) -> ToolResult:
        """Run an explicit admin lifecycle action: build, patch, fix, export, gc, or load."""
        if action not in VALID_ACTIONS:
            return err(
                f"Unknown action '{action}'.",
                error_type=CLIENT_ERROR,
                hint=f"Allowed actions: {sorted(VALID_ACTIONS)}.",
            )
        try:
            root_path, repo_name, _resolved_via = resolve_lifecycle_target(
                repo, default_root, registry
            )
        except ValueError as exc:
            return err(str(exc), error_type=CLIENT_ERROR)

        cmd: list[str] = [sys.executable, "-m", "batho_cli", action]
        if action == "gc":
            cmd.append(subcommand)
        if action == "load":
            if not artifact_path:
                return err(
                    "action='load' requires artifact_path.",
                    error_type=CLIENT_ERROR,
                )
            cmd.append(artifact_path)
        cmd += ["--root", root_path]
        if action == "build":
            if full:
                cmd.append("--full")
            if max_workers is not None:
                cmd += ["--max-workers", str(max_workers)]
            if max_file_size_kb is not None:
                cmd += ["--max-file-size-kb", str(max_file_size_kb)]
            if graph_backend:
                cmd += ["--graph-backend", graph_backend]
        elif action == "patch":
            if max_file_size_kb is not None:
                cmd += ["--max-file-size-kb", str(max_file_size_kb)]
        elif action == "fix":
            if deep:
                cmd.append("--deep")
            if dry_run:
                cmd.append("--dry-run")
            if target:
                cmd += ["--target", target]
            if phase:
                cmd += ["--phase", phase]
            if parallel:
                cmd.append("--parallel")
        elif action == "export":
            cmd += ["--view", view]
            if output:
                cmd += ["--output", output]
            if index_id:
                cmd += ["--index-id", index_id]
            if filter_pattern:
                cmd += ["--filter", filter_pattern]
            if category:
                cmd += ["--category", category]
            if token_budget is not None:
                cmd += ["--token-budget", str(token_budget)]
            if json_mode:
                cmd.append("--json")
            if include_relationships:
                cmd.append("--rel")
        elif action == "gc":
            if subcommand == "run" and run_uuid:
                cmd.append(run_uuid)
            if subcommand == "runs" and older_than:
                cmd += ["--older-than", str(older_than)]
        elif action == "load":
            if force:
                cmd.append("--force")

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        except Exception as exc:
            LOGGER.error("batho_maintenance_failed", action=action, error=str(exc))
            return err(f"Maintenance action failed: {exc}", error_type=EXTERNAL_ERROR)

        structured = {
            "action": action,
            "repo": repo_name,
            "success": proc.returncode == 0,
            "exit_code": proc.returncode,
            "stdout": proc.stdout[-20000:],
            "stderr": proc.stderr[-20000:],
        }
        structured["meta"] = result_meta(structured)
        return ToolResult(
            content=[
                TextContent(
                    type="text",
                    text=proc.stdout[-4000:] or proc.stderr[-4000:],
                )
            ],
            structured_content=structured,
        )
