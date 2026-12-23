"""batho/mcp/merged/repos.py — merged registry management tool."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations

from batho.mcp._support import result_meta, tool_meta, tool_output_schema
from batho.mcp.errors import CLIENT_ERROR, err
from batho.mcp.registry import RepoRegistry
from batho.utils.logging import get_logger

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from batho.mcp.merged import MergedToolContext

LOGGER = get_logger(__name__, component="mcp.merged.repos")

TOOL_NAMES: tuple[str, ...] = ("batho_repos",)

VALID_ACTIONS: frozenset[str] = frozenset({"list", "add", "remove", "set_default"})

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": sorted(VALID_ACTIONS)},
        "repos": {"type": "array", "items": {"type": "object"}},
        "total": {"type": "integer"},
        "sticky_default": {"type": ["string", "null"]},
        "removed": {"type": "boolean"},
        "meta": {"type": "object"},
    },
    "required": ["action", "repos", "total", "meta"],
    "additionalProperties": True,
}


def _repo_dict(entry: Any) -> dict[str, Any]:
    return {
        "name": entry.name,
        "path": entry.path,
        "has_artifact": bool(RepoRegistry.has_artifact(entry)),
        "entity_count": int(getattr(entry, "entity_count", 0) or 0),
        "watch": bool(getattr(entry, "watch", False)),
        "default": False,
    }


def register(app: FastMCP, ctx: MergedToolContext) -> None:
    if "batho_repos" not in ctx.allowed_names:
        return

    registry = ctx.registry

    @app.tool(
        title="Batho Repos",
        output_schema=tool_output_schema(SCHEMA),
        meta=tool_meta("registry", False),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=True,
            openWorldHint=False,
            idempotentHint=True,
        ),
    )
    def batho_repos(
        action: str = "list",
        name: str | None = None,
        path: str | None = None,
        watch: bool = False,
        debounce_ms: int = 2000,
        max_file_size_kb: int | None = None,
        watch_mode: str = "auto",
        max_staleness_ms: int | None = None,
        flush_threshold: int | None = None,
    ) -> ToolResult:
        """Manage the MCP repo registry: list, add, remove, or set default."""
        if action not in VALID_ACTIONS:
            return err(
                f"Unknown action '{action}'.",
                error_type=CLIENT_ERROR,
                hint=f"Allowed actions: {sorted(VALID_ACTIONS)}.",
            )
        if registry is None:
            return err("No registry configured.", error_type=CLIENT_ERROR)

        try:
            if action == "list":
                entries = registry.list_all()
                default_name = registry.default_name()
                repos = []
                for entry in entries:
                    item = _repo_dict(entry)
                    item["default"] = entry.name == default_name
                    repos.append(item)
                structured = {
                    "action": "list",
                    "repos": repos,
                    "total": len(repos),
                    "sticky_default": default_name,
                }
                structured["meta"] = result_meta(structured)
                return ToolResult(
                    content=[
                        TextContent(
                            type="text",
                            text=f"## Repos ({len(repos)})\n\n"
                            + "\n".join(
                                f"- **{item['name']}** — {item['path']}"
                                for item in repos
                            ),
                        )
                    ],
                    structured_content=structured,
                )

            if not name:
                return err(
                    f"action='{action}' requires a repo name.",
                    error_type=CLIENT_ERROR,
                )

            if action == "add":
                if not path:
                    return err(
                        "action='add' requires a path.",
                        error_type=CLIENT_ERROR,
                    )
                entry = registry.add(
                    name,
                    path,
                    watch=watch,
                    debounce_ms=debounce_ms,
                    max_file_size_kb=max_file_size_kb,
                    watch_mode=watch_mode,
                    max_staleness_ms=max_staleness_ms,
                    flush_threshold=flush_threshold,
                )
                repos = [_repo_dict(entry)]
                structured = {
                    "action": "add",
                    "repos": repos,
                    "total": len(registry.list_all()),
                    "sticky_default": registry.default_name(),
                }
            elif action == "remove":
                removed = registry.remove(name)
                structured = {
                    "action": "remove",
                    "repos": [_repo_dict(e) for e in registry.list_all()],
                    "total": len(registry.list_all()),
                    "sticky_default": registry.default_name(),
                    "removed": removed,
                }
            else:
                entry = registry.set_default(name)
                if entry is None:
                    return err(
                        f"Repo '{name}' not found.",
                        error_type=CLIENT_ERROR,
                    )
                structured = {
                    "action": "set_default",
                    "repos": [_repo_dict(e) for e in registry.list_all()],
                    "total": len(registry.list_all()),
                    "sticky_default": registry.default_name(),
                }
        except Exception as exc:
            LOGGER.warning("batho_repos_failed", action=action, error=str(exc))
            return err(f"Registry action failed: {exc}", error_type=CLIENT_ERROR)

        structured["meta"] = result_meta(structured)
        return ToolResult(
            content=[TextContent(type="text", text=f"## Repos — {action}")],
            structured_content=structured,
        )
