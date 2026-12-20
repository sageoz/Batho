"""batho/mcp/session_tools.py — MCP session control and status tools (SG-1/SG-2).

Exposes ``batho_session`` (start/resume/set_repo/end lifecycle mutations) and
``batho_session_status`` (strictly read-only snapshot/list view) over the
Task-48 ``SessionService``. Registration is additive: existing 27 tools keep
their descriptors and behavior; ``mcp.sessions.enabled=false`` skips
registration entirely. This module owns only the tool surface plus a minimal
per-app connection-binding helper (task-50 adds the per-request middleware).
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations

from batho import __version__ as BATHO_VERSION
from batho.core.config.models import McpSessionsConfig
from batho.mcp.errors import CLIENT_ERROR, EXTERNAL_ERROR, err
from batho.mcp.sessions import (
    MAX_EVENTS_RETURNED,
    MAX_LIST_SESSIONS,
    SessionBindingStore,
    SessionError,
    SessionService,
    SessionSnapshot,
    SessionStoreError,
    get_session_context,
    normalize_connection_context,
    set_session_context,
)
from batho.mcp.registry import RepoRegistry
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp_session_tools")

SCHEMA_MARKER_KEY = "x-batho-schema-version"
SCHEMA_MARKER_VERSION = 1
MCP_TOOLSET = "session"
TRANSPORT = "stdio"

VALID_ACTIONS: tuple[str, ...] = ("start", "resume", "set_repo", "end")
VALID_VIEWS: tuple[str, ...] = ("current", "all")
NO_ARTIFACT_WARNING = (
    "the active repo has no artifact; zero-argument calls fall through the ladder"
)
UNREGISTERED_WARNING = (
    "the active repo is not registered; zero-argument calls fall through the ladder"
)

_SESSION_ERROR_TYPES = frozenset({CLIENT_ERROR, EXTERNAL_ERROR})


def _mark_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Stamp the Batho schema version marker recursively on a JSON Schema."""
    schema[SCHEMA_MARKER_KEY] = SCHEMA_MARKER_VERSION
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for sub in properties.values():
            if isinstance(sub, dict):
                _mark_schema(sub)
    items = schema.get("items")
    if isinstance(items, dict):
        _mark_schema(items)
    additional = schema.get("additionalProperties")
    if isinstance(additional, dict):
        _mark_schema(additional)
    for keyword in ("anyOf", "oneOf", "allOf"):
        branches = schema.get(keyword)
        if isinstance(branches, list):
            for sub in branches:
                if isinstance(sub, dict):
                    _mark_schema(sub)
    defs = schema.get("$defs")
    if isinstance(defs, dict):
        for sub in defs.values():
            if isinstance(sub, dict):
                _mark_schema(sub)
    return schema


_ERROR_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "error": {"const": True},
        "error_type": {"type": "string"},
        "message": {"type": "string"},
        "retryable": {"type": "boolean"},
        "hint": {"type": "string"},
        "details": {"type": "object"},
    },
    "required": ["error", "error_type", "message", "retryable"],
    "additionalProperties": True,
}


def _tool_output_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Mark a success output schema and allow the standard error envelope.

    MCP hosts validate structuredContent against outputSchema even for
    isError results. Error ToolResults carry ``{error, error_type, message,
    retryable, hint?, details?}``, so every tool output schema must accept
    either the success shape or the shared error envelope (anyOf).
    """
    success = _mark_schema(schema)
    error = _mark_schema({
        "type": "object",
        "properties": dict(_ERROR_OUTPUT_SCHEMA["properties"]),
        "required": list(_ERROR_OUTPUT_SCHEMA["required"]),
        "additionalProperties": True,
    })
    return {
        "type": "object",
        SCHEMA_MARKER_KEY: SCHEMA_MARKER_VERSION,
        "anyOf": [success, error],
    }


def _session_stats_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "tool_calls": {"type": "integer"},
            "by_tool": {
                "type": "object",
                "additionalProperties": {
                    "type": "object",
                    "properties": {
                        "count": {"type": "integer"},
                        "error_count": {"type": "integer"},
                        "total_duration_ms": {"type": "integer"},
                        "last_called_at": {"type": ["string", "null"]},
                    },
                    "required": [
                        "count",
                        "error_count",
                        "total_duration_ms",
                        "last_called_at",
                    ],
                    "additionalProperties": True,
                },
            },
            "errors": {"type": "integer"},
            "first_tool_at": {"type": ["string", "null"]},
            "last_tool_at": {"type": ["string", "null"]},
        },
        "required": [
            "tool_calls",
            "by_tool",
            "errors",
            "first_tool_at",
            "last_tool_at",
        ],
        "additionalProperties": True,
    }


def _session_event_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "event_id": {"type": "integer"},
            "session_id": {"type": "string"},
            "ts": {"type": "string"},
            "event": {"type": "string"},
            "payload": {"type": "object"},
        },
        "required": ["event_id", "session_id", "ts", "event", "payload"],
        "additionalProperties": True,
    }


def _session_snapshot_schema(*, include_events: bool = False) -> dict[str, Any]:
    properties: dict[str, Any] = {
        "session_id": {"type": "string"},
        "state": {"type": "string", "enum": ["active", "closed", "expired"]},
        "explicit": {"type": "boolean"},
        "label": {"type": ["string", "null"]},
        "workspace_root": {"type": ["string", "null"]},
        "active_repo": {"type": ["string", "null"]},
        "active_repo_has_artifact": {"type": "boolean"},
        "active_repo_warning": {"type": ["string", "null"]},
        "resolved_via": {"type": ["string", "null"]},
        "artifact_generation": {"type": ["integer", "null"]},
        "context": {"type": "object"},
        "client_info": {"type": ["object", "null"]},
        "created_at": {"type": "string"},
        "updated_at": {"type": "string"},
        "last_seen_at": {"type": "string"},
        "expires_at": {"type": "string"},
        "closed_at": {"type": ["string", "null"]},
        "close_reason": {"type": ["string", "null"]},
        "revision": {"type": "integer"},
        "stats": _session_stats_schema(),
    }
    if include_events:
        properties["events"] = {
            "type": "array",
            "items": _session_event_schema(),
        }
    return {
        "type": "object",
        "properties": properties,
        "required": [
            "session_id",
            "state",
            "explicit",
            "label",
            "workspace_root",
            "active_repo",
            "active_repo_has_artifact",
            "active_repo_warning",
            "resolved_via",
            "artifact_generation",
            "context",
            "client_info",
            "created_at",
            "updated_at",
            "last_seen_at",
            "expires_at",
            "closed_at",
            "revision",
            "stats",
        ],
        "additionalProperties": True,
    }


SESSION_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema(
    {
        "type": "object",
        "properties": {
            "ok": {"type": "boolean"},
            "action": {"type": "string", "enum": list(VALID_ACTIONS)},
            "idempotent_replay": {"type": "boolean"},
            "already_closed": {"type": "boolean"},
            "session": _session_snapshot_schema(include_events=False),
            "meta": {
                "type": "object",
                "properties": {
                    "server_version": {"type": "string"},
                    "session_store": {"type": "string"},
                    "schema_version": {"type": ["integer", "null"]},
                },
                "required": ["server_version", "session_store", "schema_version"],
                "additionalProperties": True,
            },
        },
        "required": [
            "ok",
            "action",
            "idempotent_replay",
            "already_closed",
            "session",
            "meta",
        ],
        "additionalProperties": True,
    }
)


SESSION_STATUS_OUTPUT_SCHEMA: dict[str, Any] = _mark_schema(
    {
        "type": "object",
        "properties": {
            "ok": {"type": "boolean"},
            "view": {"type": "string", "enum": list(VALID_VIEWS)},
            "session": _session_snapshot_schema(include_events=True),
            "effective_resolution": {
                "type": "object",
                "properties": {
                    "repo": {"type": ["string", "null"]},
                    "resolved_via": {"type": ["string", "null"]},
                    "artifact_generation": {"type": ["integer", "null"]},
                    "ladder_entries": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "via": {"type": "string"},
                                "repo": {"type": ["string", "null"]},
                                "has_artifact": {"type": "boolean"},
                                "selected": {"type": "boolean"},
                            },
                            "required": ["via", "repo", "has_artifact", "selected"],
                            "additionalProperties": True,
                        },
                    },
                },
                "required": [
                    "repo",
                    "resolved_via",
                    "artifact_generation",
                    "ladder_entries",
                ],
                "additionalProperties": True,
            },
            "sessions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string"},
                        "label": {"type": ["string", "null"]},
                        "state": {
                            "type": "string",
                            "enum": ["active", "closed", "expired"],
                        },
                        "explicit": {"type": "boolean"},
                        "active_repo": {"type": ["string", "null"]},
                        "created_at": {"type": "string"},
                        "last_seen_at": {"type": "string"},
                        "expires_at": {"type": "string"},
                        "tool_call_count": {"type": "integer"},
                    },
                    "required": [
                        "session_id",
                        "label",
                        "state",
                        "explicit",
                        "active_repo",
                        "created_at",
                        "last_seen_at",
                        "expires_at",
                        "tool_call_count",
                    ],
                    "additionalProperties": True,
                },
            },
            "total": {"type": "integer"},
            "server": {
                "type": "object",
                "properties": {
                    "sticky_default": {"type": ["string", "null"]},
                    "sessions_enabled": {"type": "boolean"},
                    "config": {"type": "object"},
                    "store_schema_version": {"type": ["integer", "null"]},
                    "transport": {"type": "string"},
                },
                "required": [
                    "sticky_default",
                    "sessions_enabled",
                    "config",
                    "store_schema_version",
                    "transport",
                ],
                "additionalProperties": True,
            },
        },
        "required": ["ok", "view", "server"],
        "additionalProperties": True,
    }
)


def _tool_meta(read_only: bool) -> dict[str, Any]:
    return {
        "batho.toolset": MCP_TOOLSET,
        "batho.read_only": bool(read_only),
        "batho.output_schema": True,
    }


def _session_error_result(exc: SessionError) -> ToolResult:
    error_type = (
        exc.error_type
        if exc.error_type in _SESSION_ERROR_TYPES
        else (EXTERNAL_ERROR if isinstance(exc, SessionStoreError) else CLIENT_ERROR)
    )
    return err(
        exc.message,
        error_type=error_type,
        retryable=False,
        hint=exc.hint,
        details=exc.details or None,
    )


def _parse_ts_epoch(value: str | None) -> float:
    if not value:
        return 0.0
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except (ValueError, TypeError):
        return 0.0


def _repo_artifact_info(
    registry: RepoRegistry | None, repo_name: str | None
) -> tuple[bool, str | None]:
    if repo_name is None:
        return False, None
    entry = registry.get(repo_name) if registry is not None else None
    if entry is None:
        return False, UNREGISTERED_WARNING
    if not RepoRegistry.has_artifact(entry):
        return False, NO_ARTIFACT_WARNING
    return True, None


def _generation_for_artifact_dir(artifact_dir: Path) -> int | None:
    try:
        if not artifact_dir.exists():
            return None
        from batho.modules.storage.arrow_bundle.reader import BathoBundleReader

        manifest = BathoBundleReader(artifact_dir).get_manifest()
        if not isinstance(manifest, dict):
            return None
        value = manifest.get("generation")
        if isinstance(value, bool):
            return None
        return int(value) if value is not None else None
    except Exception as exc:
        LOGGER.debug("session_artifact_generation_unavailable", error=str(exc))
        return None


def _generation_for_entry(entry: Any) -> int | None:
    try:
        return _generation_for_artifact_dir(Path(entry.artifact_dir))
    except Exception as exc:
        LOGGER.debug("session_artifact_generation_unavailable", error=str(exc))
        return None


def _ladder_entries(
    registry: RepoRegistry | None,
    default_root: str | None,
    selected_via: str,
) -> list[dict[str, Any]]:
    sticky_name: str | None = None
    sticky_has = False
    with_artifact: list[Any] = []
    if registry is not None:
        sticky_name = registry.default_name()
        if sticky_name:
            sticky_entry = registry.get(sticky_name)
            sticky_has = bool(
                sticky_entry is not None and RepoRegistry.has_artifact(sticky_entry)
            )
        with_artifact = [
            entry for entry in registry.list_all() if RepoRegistry.has_artifact(entry)
        ]
    sole_name = with_artifact[0].name if len(with_artifact) == 1 else None
    most_recent_name: str | None = None
    if with_artifact:
        most_recent_name = min(
            with_artifact,
            key=lambda e: (
                -_parse_ts_epoch(e.last_built_at),
                -_parse_ts_epoch(e.last_synced),
                e.name,
            ),
        ).name
    root_path: str | None = None
    root_has = False
    if default_root:
        try:
            from batho.modules.storage.arrow_bundle.paths import resolve_bundle_dir

            root_path = str(Path(default_root).expanduser().resolve())
            root_has = resolve_bundle_dir(root_path).exists()
        except OSError:
            root_path = None
            root_has = False
    entries = [
        ("sticky", sticky_name, sticky_has),
        ("sole_artifact", sole_name, sole_name is not None),
        ("most_recent", most_recent_name, most_recent_name is not None),
        ("root_fallback", root_path, root_has),
    ]
    return [
        {
            "via": via,
            "repo": repo,
            "has_artifact": bool(has_artifact),
            "selected": via == selected_via,
        }
        for via, repo, has_artifact in entries
    ]


def _effective_resolution(
    registry: RepoRegistry | None,
    default_root: str | None,
    snapshot: SessionSnapshot | None = None,
) -> dict[str, Any]:
    if snapshot is not None and snapshot.state == "active" and snapshot.active_repo:
        entry = registry.get(snapshot.active_repo) if registry is not None else None
        if entry is not None and RepoRegistry.has_artifact(entry):
            return {
                "repo": snapshot.active_repo,
                "resolved_via": "session",
                "artifact_generation": _generation_for_entry(entry),
                "ladder_entries": _ladder_entries(registry, default_root, "session"),
            }
    resolved_entry = None
    via = "none"
    if registry is not None:
        resolved_entry, via = registry.resolve_default()
    if resolved_entry is not None:
        repo_name: str | None = resolved_entry.name
        generation = _generation_for_entry(resolved_entry)
        effective_via = via
    elif default_root:
        try:
            repo_name = str(Path(default_root).expanduser().resolve())
        except OSError:
            repo_name = None
        effective_via = "root_fallback"
        if repo_name:
            from batho.modules.storage.arrow_bundle.paths import resolve_bundle_dir

            generation = _generation_for_artifact_dir(resolve_bundle_dir(repo_name))
        else:
            generation = None
    else:
        repo_name = None
        effective_via = "none"
        generation = None
    return {
        "repo": repo_name,
        "resolved_via": effective_via,
        "artifact_generation": generation,
        "ladder_entries": _ladder_entries(registry, default_root, effective_via),
    }


def _serialize_session(
    snapshot: SessionSnapshot,
    *,
    registry: RepoRegistry | None,
    default_root: str | None,
    include_events: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    effective = _effective_resolution(registry, default_root, snapshot)
    has_artifact, warning = _repo_artifact_info(registry, snapshot.active_repo)
    generation = effective.get("artifact_generation")
    if generation is None:
        generation = snapshot.observed_artifact_generation
    stats = snapshot.stats
    by_tool: dict[str, Any] = {}
    for tool_name in sorted(stats.by_tool):
        stat = stats.by_tool[tool_name]
        by_tool[tool_name] = {
            "count": int(stat.count),
            "error_count": int(stat.error_count),
            "total_duration_ms": int(stat.total_duration_ms),
            "last_called_at": stat.last_called_at,
        }
    data: dict[str, Any] = {
        "session_id": snapshot.session_id,
        "state": snapshot.state,
        "explicit": bool(snapshot.explicit),
        "label": snapshot.label,
        "workspace_root": snapshot.workspace_root,
        "active_repo": snapshot.active_repo,
        "active_repo_has_artifact": bool(has_artifact),
        "active_repo_warning": warning,
        "resolved_via": effective.get("resolved_via"),
        "artifact_generation": generation,
        "context": snapshot.context,
        "client_info": snapshot.client_info,
        "created_at": snapshot.created_at,
        "updated_at": snapshot.updated_at,
        "last_seen_at": snapshot.last_seen_at,
        "expires_at": snapshot.expires_at,
        "closed_at": snapshot.closed_at,
        "close_reason": snapshot.close_reason,
        "revision": int(snapshot.revision),
        "stats": {
            "tool_calls": int(stats.tool_calls),
            "by_tool": by_tool,
            "errors": int(stats.errors),
            "first_tool_at": stats.first_tool_at,
            "last_tool_at": stats.last_tool_at,
        },
    }
    if include_events:
        data["events"] = [
            {
                "event_id": int(event.event_id),
                "session_id": event.session_id,
                "ts": event.ts,
                "event": event.event,
                "payload": event.payload,
            }
            for event in snapshot.events
        ]
    return data, effective


def _meta_block(service: SessionService) -> dict[str, Any]:
    if service.available:
        store_state = "active"
    elif not service.enabled:
        store_state = "disabled"
    else:
        store_state = "unavailable"
    return {
        "server_version": BATHO_VERSION,
        "session_store": store_state,
        "schema_version": service.schema_version,
    }


def _server_block(
    service: SessionService | None,
    registry: RepoRegistry | None,
    *,
    config: McpSessionsConfig | None = None,
) -> dict[str, Any]:
    if config is None:
        cfg: McpSessionsConfig = (
            service.config if service is not None else McpSessionsConfig()
        )
    else:
        cfg = config
    config_block = {
        "enabled": bool(cfg.enabled),
        "store_path": cfg.store_path,
        "idle_ttl_seconds": int(cfg.idle_ttl_seconds),
        "max_ttl_seconds": int(cfg.max_ttl_seconds),
        "retention_days": int(cfg.retention_days),
        "event_retention_days": int(cfg.event_retention_days),
        "max_active_sessions": int(cfg.max_active_sessions),
        "max_context_bytes": int(cfg.max_context_bytes),
        "max_label_chars": int(cfg.max_label_chars),
        "auto_resume": bool(cfg.auto_resume),
        "track_stats": bool(cfg.track_stats),
        "busy_timeout_ms": int(cfg.busy_timeout_ms),
    }
    return {
        "sticky_default": registry.default_name() if registry is not None else None,
        "sessions_enabled": (
            bool(service.enabled) if service is not None else bool(cfg.enabled)
        ),
        "config": config_block,
        "store_schema_version": (
            service.schema_version if service is not None else None
        ),
        "transport": TRANSPORT,
    }


def _resource_auto_resume_allowed(
    ctx: dict[str, Any], config: McpSessionsConfig
) -> bool:
    if not bool(config.auto_resume):
        return False
    transport = str(ctx.get("transport") or TRANSPORT).lower()
    if transport not in ("stdio", "local"):
        return False
    principal = str(ctx.get("principal_id") or "")
    return principal.startswith("local:")


def build_session_resource_payload(
    service: SessionService | None,
    *,
    registry: RepoRegistry | None = None,
    default_root: str | None = None,
    sessions_config: McpSessionsConfig | None = None,
    bindings: SessionBindingStore | None = None,
) -> dict[str, Any]:
    """Build the read-only ``batho://session`` JSON payload.

    Mirrors ``batho_session_status(view="current", include_stats=False)`` for
    normal sessions. Disabled/unavailable/no-current states return structured
    status JSON instead of raising.
    """
    cfg = sessions_config
    if cfg is None and service is not None:
        cfg = service.config
    if cfg is None:
        cfg = McpSessionsConfig()
    server = _server_block(service, registry, config=cfg)

    if not cfg.enabled or (service is not None and not service.enabled):
        return {
            "ok": False,
            "status": "disabled",
            "available": False,
            "message": "sessions are disabled",
            "hint": "Set mcp.sessions.enabled=true to enable sessions.",
            "server": server,
        }
    if service is None or not service.available:
        disabled_reason = None
        if service is not None:
            status = service.store_status()
            disabled_reason = status.get("disabled_reason")
        return {
            "ok": False,
            "status": "unavailable",
            "available": False,
            "disabled_reason": disabled_reason or "session_store_unavailable",
            "message": "session store unavailable",
            "hint": "Session subsystem is degraded; existing tools continue to work.",
            "server": server,
        }

    ctx = normalize_connection_context(get_session_context())
    principal = ctx["principal_id"]
    key = (principal, ctx["connection_id"])
    bound = ctx.get("bound_session_id")
    if not isinstance(bound, str) or not bound:
        bound = bindings.get(key) if bindings is not None else None
    if (
        not bound
        and bindings is not None
        and not bindings.is_initialized(key)
        and _resource_auto_resume_allowed(ctx, cfg)
    ):
        workspace: Path | None
        if service.root is not None:
            workspace = Path(service.root)
        elif default_root:
            workspace = Path(default_root).expanduser().resolve()
        else:
            workspace = None
        try:
            candidate = service.latest_active_session(principal, workspace)
        except SessionError:
            candidate = None
        if candidate is not None:
            bound = candidate.session_id
    if not bound:
        return {
            "ok": False,
            "status": "no_current_session",
            "available": True,
            "message": "no current session is bound",
            "hint": 'Call batho_session action="start" or pass session_id.',
            "server": server,
        }
    try:
        snapshot = service.status(
            principal,
            bound,
            include_stats=False,
            include_events=0,
            include_context=True,
        )
    except SessionError as exc:
        resolved_status = (
            "no_current_session"
            if exc.message in {"no current session is bound", "session not found"}
            else "error"
        )
        payload: dict[str, Any] = {
            "ok": False,
            "status": resolved_status,
            "available": True,
            "error_type": exc.error_type,
            "message": exc.message,
            "server": server,
        }
        if exc.hint:
            payload["hint"] = exc.hint
        return payload
    serialized, effective = _serialize_session(
        snapshot,
        registry=registry,
        default_root=default_root,
        include_events=True,
    )
    return {
        "ok": True,
        "view": "current",
        "session": serialized,
        "effective_resolution": effective,
        "server": server,
    }


def _unknown_repo_error(
    registry: RepoRegistry | None, repo: str
) -> ToolResult:
    available = (
        sorted(entry.name for entry in registry.list_all())
        if registry is not None
        else []
    )
    return err(
        f"Repo '{repo}' not found in registry.",
        error_type=CLIENT_ERROR,
        hint=f"Available repos: {available}. Call list_repos first.",
    )


class _SessionToolRuntime:
    """Per-app session service plus shared connection binding lookup."""

    def __init__(
        self,
        service: SessionService,
        registry: RepoRegistry | None,
        default_root: str | None,
        *,
        bindings: SessionBindingStore | None = None,
    ) -> None:
        self.service = service
        self.registry = registry
        self.default_root = default_root
        self.bindings = bindings if bindings is not None else SessionBindingStore()
        self._runtime_id = f"runtime-{id(self):x}"

    def call_context(self) -> tuple[dict[str, Any], tuple[str, str]]:
        raw = get_session_context()
        normalized = normalize_connection_context(raw)
        principal = normalized["principal_id"]
        transport = normalized["transport"]
        transport_session_id = normalized["transport_session_id"]
        connection_id = normalized["connection_id"]
        key = (principal, connection_id)
        stored = self.bindings.get(key)
        bound = normalized.get("bound_session_id")
        marker = normalized.get("_batho_session_tool_runtime")
        if marker is not None and marker != self._runtime_id:
            bound = None
        if not isinstance(bound, str) or not bound:
            bound = stored
        normalized["_batho_session_tool_runtime"] = self._runtime_id
        if isinstance(bound, str) and bound:
            normalized["bound_session_id"] = bound
        else:
            normalized.pop("bound_session_id", None)
        set_session_context(normalized)
        return normalized, key

    def bind(self, ctx: dict[str, Any], key: tuple[str, str], session_id: str) -> None:
        self.bindings.set(key, session_id)
        updated = dict(ctx)
        updated["bound_session_id"] = session_id
        updated["_batho_session_tool_runtime"] = self._runtime_id
        set_session_context(updated)

    def unbind_session(self, session_id: str) -> None:
        self.bindings.remove_session(session_id)
        raw = get_session_context()
        if isinstance(raw, dict) and raw.get("bound_session_id") == session_id:
            updated = dict(raw)
            updated.pop("bound_session_id", None)
            updated.pop("_batho_session_tool_runtime", None)
            set_session_context(updated)


def register_session_tools(
    app: FastMCP,
    session_service: SessionService,
    *,
    registry: RepoRegistry | None = None,
    default_root: str | None = None,
    config: McpSessionsConfig | None = None,
    bindings: SessionBindingStore | None = None,
) -> None:
    """Register ``batho_session`` and ``batho_session_status`` on the app."""
    runtime = _SessionToolRuntime(
        session_service, registry, default_root, bindings=bindings
    )
    service = session_service

    @app.tool(
        title="Batho Session",
        output_schema=_tool_output_schema(SESSION_OUTPUT_SCHEMA),
        meta=_tool_meta(False),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            openWorldHint=False,
            idempotentHint=False,
        ),
    )
    def batho_session(
        action: str,
        session_id: str | None = None,
        label: str | None = None,
        repo: str | None = None,
        context: dict[str, Any] | None = None,
        ttl_seconds: int | None = None,
        idempotency_key: str | None = None,
        reason: str | None = None,
    ) -> ToolResult:
        """Run session lifecycle actions (start, resume, set_repo, end) for a persistent Batho MCP session.

        USE to keep a working repo, label, bounded context, and stats across
        calls and restarts; call action="start" before long workflows,
        action="resume" with a session_id to rebind an existing session,
        action="set_repo" to focus a registered repo for zero-argument calls
        (global set_default_repo stays unchanged), and action="end" when done.
        DO NOT USE for querying code structure (use graph tools), for a
        persistent machine-wide repo preference (use set_default_repo), or for
        read-only inspection (use batho_session_status). Returns a structured
        session snapshot with active-repo resolution, warnings, stats, and
        metadata.

        Args:
            action: Lifecycle verb: 'start', 'resume', 'set_repo', or 'end'.
            session_id: Required for 'resume'; optional target session for
                'set_repo' and 'end' (defaults to the current bound session).
            label: Optional human-readable label for 'start' (<=120 printable chars).
            repo: For 'start', optional initial active repo; for 'set_repo', a
                registered repo name or null to clear.
            context: Optional bounded JSON object context for 'start' (<=8 KiB, nesting <=4).
            ttl_seconds: Optional requested TTL in seconds for 'start'/'resume' (clamped).
            idempotency_key: Optional idempotency key for 'start' (<=128 chars).
            reason: Optional audit reason for 'end' (<=200 chars).
        """
        if action not in VALID_ACTIONS:
            return err(
                f"Unknown action '{action}'. Valid actions: {list(VALID_ACTIONS)}.",
                error_type=CLIENT_ERROR,
                hint="Use action='start', 'resume', 'set_repo', or 'end'.",
            )
        if action != "start":
            if label is not None:
                return err(
                    "label is only valid for action='start'.",
                    error_type=CLIENT_ERROR,
                    hint="Start a new session to set a label.",
                )
            if context is not None:
                return err(
                    "context is only valid for action='start'.",
                    error_type=CLIENT_ERROR,
                    hint="Start a new session to set bounded context.",
                )
            if idempotency_key is not None:
                return err(
                    "idempotency_key is only valid for action='start'.",
                    error_type=CLIENT_ERROR,
                    hint="Pass idempotency_key only with action='start'.",
                )
        if action == "start" and session_id is not None:
            return err(
                "session_id is not valid for action='start'.",
                error_type=CLIENT_ERROR,
                hint='Call action="start" without session_id, or use action="resume".',
            )
        if action == "resume" and session_id is None:
            return err(
                "session_id is required for action='resume'.",
                error_type=CLIENT_ERROR,
                hint='Pass the session_id returned by action="start".',
            )
        if action not in ("start", "set_repo") and repo is not None:
            return err(
                f"repo is only valid for action='start' or action='set_repo' (not '{action}').",
                error_type=CLIENT_ERROR,
                hint="Use action='start' or action='set_repo' to change the session repo.",
            )
        if action not in ("start", "resume") and ttl_seconds is not None:
            return err(
                f"ttl_seconds is only valid for action='start' or action='resume' (not '{action}').",
                error_type=CLIENT_ERROR,
                hint="Pass ttl_seconds only with action='start' or action='resume'.",
            )
        if action != "end" and reason is not None:
            return err(
                "reason is only valid for action='end'.",
                error_type=CLIENT_ERROR,
                hint="Pass reason only with action='end'.",
            )

        ctx, key = runtime.call_context()
        principal = ctx["principal_id"]

        if action == "start":
            if repo is not None:
                if runtime.registry is None or runtime.registry.get(repo) is None:
                    return _unknown_repo_error(runtime.registry, repo)
            client_info = ctx.get("client_info")
            if not isinstance(client_info, dict):
                client_info = None
            try:
                result = service.start(
                    principal,
                    label=label,
                    repo=repo,
                    context=context,
                    ttl_seconds=ttl_seconds,
                    idempotency_key=idempotency_key,
                    client_info=client_info,
                )
            except SessionError as exc:
                return _session_error_result(exc)
            snapshot = result.snapshot
            if snapshot.state == "active":
                runtime.bind(ctx, key, snapshot.session_id)
            serialized, _effective = _serialize_session(
                snapshot,
                registry=runtime.registry,
                default_root=runtime.default_root,
            )
            if result.idempotent_replay:
                heading = f"Session already exists — {snapshot.session_id}"
            else:
                heading = f"Session started — {snapshot.session_id}"
            if snapshot.active_repo:
                heading += f" (repo: {snapshot.active_repo})"
            lines = [heading]
            if snapshot.label:
                lines.append(f"- label: {snapshot.label}")
            if snapshot.active_repo:
                artifact_note = (
                    "artifact ready"
                    if serialized["active_repo_has_artifact"]
                    else "no artifact"
                )
                lines.append(f"- repo status: {artifact_note}")
            if serialized["active_repo_warning"]:
                lines.append(f"- warning: {serialized['active_repo_warning']}")
            lines.append(f"- state: {snapshot.state}")
            payload = {
                "ok": True,
                "action": action,
                "idempotent_replay": bool(result.idempotent_replay),
                "already_closed": bool(result.already_closed),
                "session": serialized,
                "meta": _meta_block(service),
            }
            return ToolResult(
                content=[TextContent(type="text", text="\n".join(lines))],
                structured_content=payload,
            )

        if action == "resume":
            try:
                result = service.resume(
                    principal,
                    session_id,
                    ttl_seconds=ttl_seconds,
                )
            except SessionError as exc:
                return _session_error_result(exc)
            snapshot = result.snapshot
            runtime.bind(ctx, key, snapshot.session_id)
            serialized, _effective = _serialize_session(
                snapshot,
                registry=runtime.registry,
                default_root=runtime.default_root,
            )
            heading = f"Session resumed — {snapshot.session_id}"
            if snapshot.active_repo:
                heading += f" (repo: {snapshot.active_repo})"
            lines = [heading]
            if snapshot.label:
                lines.append(f"- label: {snapshot.label}")
            lines.append(f"- state: {snapshot.state}")
            payload = {
                "ok": True,
                "action": action,
                "idempotent_replay": bool(result.idempotent_replay),
                "already_closed": bool(result.already_closed),
                "session": serialized,
                "meta": _meta_block(service),
            }
            return ToolResult(
                content=[TextContent(type="text", text="\n".join(lines))],
                structured_content=payload,
            )

        if action == "set_repo":
            if repo is not None:
                if runtime.registry is None or runtime.registry.get(repo) is None:
                    return _unknown_repo_error(runtime.registry, repo)
            try:
                result = service.set_repo(
                    principal, session_id=session_id, repo=repo
                )
            except SessionError as exc:
                return _session_error_result(exc)
            snapshot = result.snapshot
            serialized, _effective = _serialize_session(
                snapshot,
                registry=runtime.registry,
                default_root=runtime.default_root,
            )
            if snapshot.active_repo is not None:
                lines = [
                    f"Session repo set — {snapshot.session_id} (repo: {snapshot.active_repo})",
                    f"- resolved_via: {serialized['resolved_via']}",
                ]
            else:
                lines = [
                    f"Session repo cleared — {snapshot.session_id}",
                    f"- resolved_via: {serialized['resolved_via']}",
                ]
            if serialized["active_repo_warning"]:
                lines.append(f"- warning: {serialized['active_repo_warning']}")
            payload = {
                "ok": True,
                "action": action,
                "idempotent_replay": bool(result.idempotent_replay),
                "already_closed": bool(result.already_closed),
                "session": serialized,
                "meta": _meta_block(service),
            }
            return ToolResult(
                content=[TextContent(type="text", text="\n".join(lines))],
                structured_content=payload,
            )

        # action == "end"
        try:
            result = service.end(
                principal, session_id=session_id, reason=reason
            )
        except SessionError as exc:
            return _session_error_result(exc)
        snapshot = result.snapshot
        runtime.unbind_session(snapshot.session_id)
        serialized, _effective = _serialize_session(
            snapshot,
            registry=runtime.registry,
            default_root=runtime.default_root,
        )
        if result.already_closed:
            heading = f"Session already closed — {snapshot.session_id}"
        else:
            heading = f"Session ended — {snapshot.session_id}"
        lines = [heading]
        if snapshot.close_reason:
            lines.append(f"- reason: {snapshot.close_reason}")
        lines.append(f"- state: {snapshot.state}")
        payload = {
            "ok": True,
            "action": action,
            "idempotent_replay": bool(result.idempotent_replay),
            "already_closed": bool(result.already_closed),
            "session": serialized,
            "meta": _meta_block(service),
        }
        return ToolResult(
            content=[TextContent(type="text", text="\n".join(lines))],
            structured_content=payload,
        )

    @app.tool(
        title="Batho Session Status",
        output_schema=_tool_output_schema(SESSION_STATUS_OUTPUT_SCHEMA),
        meta=_tool_meta(True),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            openWorldHint=False,
            idempotentHint=True,
        ),
    )
    def batho_session_status(
        session_id: str | None = None,
        view: str = "current",
        include_stats: bool = True,
        include_events: int = 0,
        include_context: bool = True,
    ) -> ToolResult:
        """Show the current session or list the caller's sessions with resolution context.

        USE first in long workflows and after restarts to inspect session
        state, active repo, effective zero-argument resolution, stats, and
        recent events without mutating session state. DO NOT USE to
        start/resume/end sessions or change the active repo (use
        batho_session), and do NOT USE for code structure questions (use graph
        tools). Returns a structured session snapshot with effective_resolution
        and server blocks, or sorted summaries for view='all'.

        Args:
            session_id: Optional session id (defaults to the current bound session).
            view: 'current' (default) for one snapshot, or 'all' for owned session summaries.
            include_stats: Include per-tool stats when true (default True).
            include_events: Number of recent events to include (0..100; default 0).
            include_context: Include bounded context when true (default True).
        """
        if view not in VALID_VIEWS:
            return err(
                f"Unknown view '{view}'. Valid views: {list(VALID_VIEWS)}.",
                error_type=CLIENT_ERROR,
                hint="Use view='current' for one session or view='all' for summaries.",
            )
        if (
            isinstance(include_events, bool)
            or not isinstance(include_events, int)
            or include_events < 0
            or include_events > MAX_EVENTS_RETURNED
        ):
            return err(
                f"include_events must be an integer between 0 and {MAX_EVENTS_RETURNED}.",
                error_type=CLIENT_ERROR,
                hint=f"Pass include_events=0..{MAX_EVENTS_RETURNED}.",
            )
        if not isinstance(include_stats, bool):
            return err(
                "include_stats must be a boolean.",
                error_type=CLIENT_ERROR,
            )
        if not isinstance(include_context, bool):
            return err(
                "include_context must be a boolean.",
                error_type=CLIENT_ERROR,
            )

        ctx, _key = runtime.call_context()
        principal = ctx["principal_id"]
        server = _server_block(service, runtime.registry)

        if view == "all":
            try:
                summaries = service.list_sessions(
                    principal, limit=MAX_LIST_SESSIONS
                )
            except SessionError as exc:
                return _session_error_result(exc)
            sessions = [
                {
                    "session_id": item.session_id,
                    "label": item.label,
                    "state": item.state,
                    "explicit": bool(item.explicit),
                    "active_repo": item.active_repo,
                    "created_at": item.created_at,
                    "last_seen_at": item.last_seen_at,
                    "expires_at": item.expires_at,
                    "tool_call_count": int(item.tool_call_count),
                }
                for item in summaries
            ]
            payload = {
                "ok": True,
                "view": view,
                "sessions": sessions,
                "total": len(sessions),
                "server": server,
            }
            lines = [f"## Sessions ({len(sessions)})", ""]
            if not sessions:
                lines.append("(no sessions)")
            for item in sessions:
                repo_note = item["active_repo"] or "none"
                label_note = f" [{item['label']}]" if item["label"] else ""
                lines.append(
                    f"- {item['session_id']} — state={item['state']} "
                    f"repo={repo_note} calls={item['tool_call_count']}{label_note}"
                )
            return ToolResult(
                content=[TextContent(type="text", text="\n".join(lines))],
                structured_content=payload,
            )

        try:
            snapshot = service.status(
                principal,
                session_id,
                include_stats=include_stats,
                include_events=include_events,
                include_context=include_context,
            )
        except SessionError as exc:
            return _session_error_result(exc)
        serialized, effective = _serialize_session(
            snapshot,
            registry=runtime.registry,
            default_root=runtime.default_root,
            include_events=True,
        )
        payload = {
            "ok": True,
            "view": view,
            "session": serialized,
            "effective_resolution": effective,
            "server": server,
        }
        lines = [
            f"## Session {snapshot.session_id}",
            "",
            f"- state: {snapshot.state}",
            f"- active_repo: {snapshot.active_repo or 'none'}",
            f"- resolved_via: {effective.get('resolved_via')}",
            f"- resolved_repo: {effective.get('repo') or 'none'}",
            f"- revision: {snapshot.revision}",
        ]
        if serialized["active_repo_warning"]:
            lines.append(f"- warning: {serialized['active_repo_warning']}")
        return ToolResult(
            content=[TextContent(type="text", text="\n".join(lines))],
            structured_content=payload,
        )
