"""batho/mcp/tools_impl/registry_tools.py — legacy registration for list_repos, add_repo, remove_repo, set_default_repo"""

from __future__ import annotations

from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import (
    TextContent,
    ToolAnnotations,
)

from batho.mcp._support import (
    tool_meta,
    tool_output_schema,
)
from batho.mcp.errors import (
    CLIENT_ERROR,
    EXTERNAL_ERROR,
    err,
)
from batho.mcp.registry import RepoRegistry
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.schemas import (
    ADD_REPO_OUTPUT_SCHEMA,
    LIST_REPOS_OUTPUT_SCHEMA,
    REMOVE_REPO_OUTPUT_SCHEMA,
    SET_DEFAULT_REPO_OUTPUT_SCHEMA,
)
from batho.modules.storage.arrow_bundle.paths import resolve_bundle_dir
from batho.utils.path_sanitizer import (
    PathSecurityError,
    sanitize_path,
)

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.registry_tools")


def register_registry_tools(app: FastMCP, rt: ToolRuntime) -> None:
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
        title="List Repos",
        output_schema=tool_output_schema(LIST_REPOS_OUTPUT_SCHEMA),
        meta=tool_meta("registry", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def list_repos() -> ToolResult:
        """List all registered repositories in the Batho MCP registry.

        USE when starting a session, switching context, or checking which repos
        have artifacts ready. DO NOT USE for querying code structure (use
        graph_overview / get_entity) and do NOT call repeatedly — call once.
        Returns repo names, paths, entity counts, artifact status, watch state.
        """
        if not registry:
            return err("No registry configured. Start server with a registry or use --root.",
                         error_type=CLIENT_ERROR, hint="Start the server with 'batho mcp --root /path/to/repo' or register repos via add_repo.")
        entries = registry.list_all()
        if not entries:
            return err("No repos registered.",
                         error_type=CLIENT_ERROR, hint="Call add_repo(name, path) to register a repo. The repo must have a .batho artifact (run 'batho build' first).")
        resolved_default, resolved_via = registry.resolve_default()
        sticky_default = registry.default_name()
        lines = ["## Registered Repos", ""]
        structured_repos = []
        for entry in entries:
            has_art = RepoRegistry.has_artifact(entry)
            status = "✓ ready" if has_art else "✗ no artifact"
            entity_count = 0
            if has_art:
                try:
                    r = reader_pool.get_by_repo(entry.name)
                    agent_table = r.read_table("agent_views")
                    entity_count = agent_table.num_rows
                except Exception as exc:
                    LOGGER.debug(
                        "list_repos_entity_count_failed",
                        repo=entry.name,
                        error_type=type(exc).__name__,
                    )
            is_default = resolved_default is not None and entry.name == resolved_default.name
            marker = " — ← default" if is_default else ""
            lines.append(f"- **{entry.name}** — {entry.path} ({status}, {entity_count} entities, watch: {entry.watch}){marker}")
            structured_repos.append({
                "name": entry.name,
                "path": entry.path,
                "has_artifact": has_art,
                "entity_count": entity_count,
                "watch": entry.watch,
                "sync_state": entry.sync_state,
                "default": is_default,
            })
        structured = {
            "repos": structured_repos,
            "total": len(structured_repos),
            "sticky_default": sticky_default,
            "resolved_via": resolved_via,
        }
        return ToolResult(content=[TextContent(type="text", text="\n".join(lines))], structured_content=structured)

    @app.tool(
        title="Add Repo",
        output_schema=tool_output_schema(ADD_REPO_OUTPUT_SCHEMA),
        meta=tool_meta("registry", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=True),
    )
    def add_repo(
        name: str,
        path: str,
        watch: bool = False,
        debounce_ms: int = 2000,
        max_file_size_kb: int | None = None,
        watch_mode: str = "auto",
        max_staleness_ms: int | None = None,
        flush_threshold: int | None = None,
    ) -> ToolResult:
        """Register a repository in the Batho MCP registry.

        USE when adding a new repo to the MCP server at runtime (the repo must
        have a .batho artifact — run 'batho build' first). DO NOT USE for
        querying (use list_repos / graph tools) or to re-register an existing
        repo without checking list_repos first. Returns the registered entry
        with entity count and watch state.

        Args:
            name: Unique name for the repo (e.g. 'myapp', 'frontend').
            path: Absolute filesystem path to the repo root.
            watch: If True, watcher engine will auto-patch this repo on file changes.
            debounce_ms: Debounce delay before auto-patch (100-60000 ms). Default: 2000.
            max_file_size_kb: Skip files larger than this during auto-patch.
            watch_mode: 'auto' adds a git-sentinel trigger layer in git repos
                (falls back to file events), 'fs' watches file events only,
                'off' tracks pending state but never auto-patches. Default: auto.
            max_staleness_ms: Hard bound — pending changes flush within this
                window even under continuous edits (5000-600000). None = inherit
                batho.yaml watch.max_staleness_ms (default 60000).
            flush_threshold: Flush immediately when this many files are pending
                (10-100000). None = inherit batho.yaml watch.flush_threshold
                (default 300).
        """
        if not registry:
            return err("No registry configured. Cannot add repos.",
                         error_type=CLIENT_ERROR, hint="Start the server with 'batho mcp --root /path/to/repo' instead.")
        # Canonicalize the untrusted path (rejects percent-encoded traversal,
        # Unicode homoglyphs, URI schemes, null bytes) before resolving. The
        # path is operator-supplied and expected to be absolute, so
        # allow_absolute=True is permitted here.
        try:
            resolved = str(sanitize_path(path, allow_absolute=True))
        except PathSecurityError as exc:
            return err(f"Invalid repo path: {exc}",
                         error_type=CLIENT_ERROR, hint="Provide a valid absolute filesystem path to the repo root.")
        artifact_dir = resolve_bundle_dir(resolved)
        if watch and not artifact_dir.exists():
            return err(f"Cannot watch repo without an artifact at {artifact_dir}.",
                         error_type=CLIENT_ERROR, hint=f"Run 'batho build --root {resolved}' first to create the artifact.")
        if not artifact_dir.exists():
            return err(f"No Batho artifact found at {artifact_dir}.",
                         error_type=EXTERNAL_ERROR, hint=f"Run 'batho build --root {resolved}' first to create the artifact.")
        entry = registry.add(name=name, path=resolved, watch=watch, debounce_ms=debounce_ms, max_file_size_kb=max_file_size_kb, watch_mode=watch_mode, max_staleness_ms=max_staleness_ms, flush_threshold=flush_threshold)
        reader_pool.invalidate(name)

        if watcher and watch:
            watcher.watch(entry)

        try:
            reader = reader_pool.get_by_repo(name)
            agent_table = reader.read_table("agent_views")
            entity_count = agent_table.num_rows
        except Exception as exc:
            LOGGER.debug(
                "add_repo_entity_count_failed",
                repo=name,
                error_type=type(exc).__name__,
            )
            entity_count = 0
        watch_str = "✓ enabled" if watch else "✗ disabled"
        sticky_default = registry.default_name()
        markdown = f"## Repo Registered\n\n- **{name}** — {resolved}\n- Entities: {entity_count}\n- Artifact: ✓ ready\n- Watch: {watch_str} (mode: {entry.watch_mode})\n- Sticky default: {sticky_default or 'none'} (unchanged)"
        structured = {
            "name": name,
            "path": resolved,
            "watch": watch,
            "watch_mode": entry.watch_mode,
            "debounce_ms": entry.debounce_ms,
            "max_staleness_ms": entry.max_staleness_ms,
            "flush_threshold": entry.flush_threshold,
            "max_file_size_kb": max_file_size_kb,
            "entity_count": entity_count,
            "has_artifact": True,
            "sticky_default": sticky_default,
        }
        return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)

    @app.tool(
        title="Remove Repo",
        output_schema=tool_output_schema(REMOVE_REPO_OUTPUT_SCHEMA),
        meta=tool_meta("registry", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=True),
    )
    def remove_repo(name: str) -> ToolResult:
        """Remove a repository from the Batho MCP registry.

        USE when a repo is no longer needed (does NOT delete the .batho
        artifact on disk). DO NOT USE to query repos (use list_repos) or to
        delete artifacts (use batho_gc). Returns the removed repo name.

        Args:
            name: Name of the repo to remove.
        """
        if not registry:
            return err("No registry configured.",
                         error_type=CLIENT_ERROR, hint="Start the server with 'batho mcp --root /path/to/repo' instead.")
        # Registry removal comes FIRST: watch() re-checks registry.get() under
        # the engine lock before installing, so removing here makes a racing
        # watch() bail instead of installing a zombie. unwatch() then tears
        # down any watch that did get registered.
        removed = registry.remove(name)
        if not removed:
            return err(f"Repo '{name}' not found in registry.",
                         error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        if watcher:
            watcher.unwatch(name)
        reader_pool.invalidate(name)
        sticky_default = registry.default_name()
        markdown = f"## Repo Removed\n\n- **{name}** — removed from registry\n- Sticky default: {sticky_default or 'none'}"
        structured = {"name": name, "removed": True, "sticky_default": sticky_default}
        return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)

    @app.tool(
        title="Set Default Repo",
        output_schema=tool_output_schema(SET_DEFAULT_REPO_OUTPUT_SCHEMA),
        meta=tool_meta("registry", False),
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def set_default_repo(name: str) -> ToolResult:
        """Register the sticky default repo used when a tool call omits `repo`.

        USE when multiple registered repos have artifacts and zero-arg tool
        calls should target a specific one (Graphify's set_workspace pattern).
        DO NOT USE for querying (use list_repos / batho_status to inspect the
        current default). The pin persists in the registry document (v4) and
        survives server restarts; it is a preference, not an override — if the
        pinned repo's artifact disappears, resolution falls through the
        artifact-aware ladder (sticky → sole artifact repo → most recently
        built). Pinning a repo without an artifact is allowed (intent to
        build later) but the ladder will skip it until one exists. Returns
        the pinned repo, the current sticky default, and the ladder
        resolution (resolved_via + resolved repo).

        Args:
            name: Name of a registered repo (see list_repos).
        """
        if not registry:
            return err("No registry configured.",
                         error_type=CLIENT_ERROR, hint="Start the server with 'batho mcp --root /path/to/repo' instead.")
        entry = registry.set_default(name)
        if entry is None:
            available = [e.name for e in registry.list_all()]
            return err(f"Repo '{name}' not found in registry.",
                         error_type=CLIENT_ERROR,
                         hint=f"Available repos: {available}. Call list_repos first.")
        has_art = RepoRegistry.has_artifact(entry)
        resolved, via = registry.resolve_default()
        warn = "" if has_art else "\n- ⚠️ No artifact yet — the ladder will skip this default until one exists."
        markdown = (
            f"## Default Repo Set\n\n"
            f"- **{name}** — pinned as sticky default{warn}\n"
            f"- Resolves now via: {via} → {resolved.name if resolved else 'none'}"
        )
        structured = {
            "name": name,
            "sticky_default": registry.default_name(),
            "has_artifact": has_art,
            "resolved_via": via,
            "resolved_repo": resolved.name if resolved else None,
        }
        return ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
