"""batho/mcp/tools_impl/middleware.py — session + security-limits middleware"""

from __future__ import annotations

import dataclasses
import time
from pathlib import Path
from typing import Any

from fastmcp.exceptions import (
    NotFoundError,
    ToolError,
    ValidationError,
)
from fastmcp.server.middleware import Middleware
from fastmcp.tools import ToolResult

from batho.core.config.models import McpLimitsConfig
from batho.mcp.errors import (
    SERVER_ERROR,
    err,
)
from batho.mcp.registry import RepoRegistry
from batho.mcp.sessions import (
    SessionBindingStore,
    SessionError,
    SessionStoreError,
    compute_args_hash,
    get_session_context,
    normalize_connection_context,
    reset_session_context,
    set_session_context,
)
from batho.mcp.tools_impl.response_cap import (
    _enforce_response_cap,
    _normalize_tool_error,
    _validate_list_arg_caps,
)
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.middleware")


_SESSION_TOOL_NAMES: frozenset[str] = frozenset(
    {"batho_session", "batho_session_status"}
)


_STDIO_TRANSPORTS: frozenset[str] = frozenset({"stdio", "local"})


@dataclasses.dataclass(frozen=True)
class SessionSurface:
    """Session wiring returned by ``register_tools`` for resource registration."""

    service: Any = None
    config: Any = None
    bindings: SessionBindingStore | None = None
    registry: RepoRegistry | None = None
    default_root: str | None = None
    app_context: Any = None
    tool_names: frozenset[str] = frozenset()


def _tool_result_is_error(result: Any) -> bool:
    if result is None:
        return False
    if bool(getattr(result, "is_error", False)):
        return True
    structured = getattr(result, "structured_content", None)
    return isinstance(structured, dict) and structured.get("error") is True


def _tool_result_meta(result: Any) -> dict[str, Any] | None:
    structured = getattr(result, "structured_content", None)
    if not isinstance(structured, dict):
        return None
    meta = structured.get("meta")
    return meta if isinstance(meta, dict) else None


class _SessionMiddleware(Middleware):
    """Per-call session boundary: request context, binding, stats, events (SR-2)."""

    def __init__(
        self,
        service: Any,
        *,
        registry: RepoRegistry | None = None,
        default_root: str | None = None,
        bindings: SessionBindingStore | None = None,
    ) -> None:
        self._service = service
        self._registry = registry
        self._default_root = default_root
        self._store = bindings if bindings is not None else SessionBindingStore()
        self._warned_failure = False
        self._record_failure_logged = False

    def _workspace_root(self) -> str | None:
        root = getattr(self._service, "root", None)
        if root is not None:
            return str(root)
        if self._default_root:
            return str(Path(self._default_root).expanduser().resolve())
        return None

    def _warn_once(self, event: str, **fields: Any) -> None:
        if self._warned_failure:
            return
        self._warned_failure = True
        LOGGER.warning(event, **fields)

    def _binding_get(self, key: tuple[str, str]) -> str | None:
        return self._store.get(key)

    def _binding_set(self, key: tuple[str, str], session_id: str) -> None:
        self._store.set(key, session_id)

    def _binding_remove(self, key: tuple[str, str]) -> None:
        self._store.remove(key)

    def _mark_initialized(self, key: tuple[str, str]) -> None:
        self._store.mark_initialized(key)

    def _is_initialized(self, key: tuple[str, str]) -> bool:
        return self._store.is_initialized(key)

    def _normalize_context(self, base: dict[str, Any]) -> dict[str, Any]:
        normalized = normalize_connection_context(base)
        for key in (
            "_batho_session_tool_runtime",
            "bound_session_id",
            "active_repo",
            "active_repo_has_artifact",
        ):
            normalized.pop(key, None)
        return normalized

    def _auto_resume_allowed(self, ctx: dict[str, Any]) -> bool:
        try:
            if not bool(self._service.config.auto_resume):
                return False
        except Exception as exc:
            LOGGER.debug(
                "session_auto_resume_config_unavailable",
                error_type=type(exc).__name__,
            )
            return False
        transport = str(ctx.get("transport") or "stdio").lower()
        if transport not in _STDIO_TRANSPORTS:
            return False
        principal = str(ctx.get("principal_id") or "")
        return principal.startswith("local:")

    def _populate_context(self, ctx: dict[str, Any], snapshot: Any) -> None:
        ctx["bound_session_id"] = snapshot.session_id
        repo = snapshot.active_repo if snapshot.state == "active" else None
        if isinstance(repo, str) and repo.strip():
            has_artifact = False
            if self._registry is not None:
                try:
                    entry = self._registry.get(repo)
                    has_artifact = bool(
                        entry is not None and RepoRegistry.has_artifact(entry)
                    )
                except Exception as exc:
                    LOGGER.debug(
                        "session_active_repo_artifact_check_failed",
                        repo=repo,
                        error_type=type(exc).__name__,
                    )
                    has_artifact = False
            ctx["active_repo"] = repo
            ctx["active_repo_has_artifact"] = has_artifact
        else:
            ctx.pop("active_repo", None)
            ctx.pop("active_repo_has_artifact", None)

    def _ensure_binding(self, ctx: dict[str, Any], raw_bound: Any) -> tuple[Any, str]:
        service = self._service
        principal = ctx["principal_id"]
        key = (principal, ctx["connection_id"])
        existing = self._binding_get(key)
        if not existing and isinstance(raw_bound, str) and raw_bound:
            existing = raw_bound
        if existing:
            try:
                snapshot = service.snapshot(principal, existing)
            except SessionStoreError:
                raise
            except SessionError:
                snapshot = None
            if snapshot is not None and snapshot.state == "active":
                self._binding_set(key, snapshot.session_id)
                self._mark_initialized(key)
                return snapshot, snapshot.session_id
            self._binding_remove(key)
        if not self._is_initialized(key):
            self._mark_initialized(key)
            if self._auto_resume_allowed(ctx):
                candidate = service.candidate_resume_session(
                    principal, self._workspace_root()
                )
                if candidate is not None:
                    resumed = service.record_auto_resumed(
                        principal, candidate.session_id
                    )
                    self._binding_set(key, resumed.snapshot.session_id)
                    return resumed.snapshot, resumed.snapshot.session_id
        created = service.start(
            principal,
            workspace_root=self._workspace_root(),
            explicit=False,
            label=None,
            active_repo=None,
        )
        self._binding_set(key, created.snapshot.session_id)
        return created.snapshot, created.snapshot.session_id

    def _record_call(
        self,
        tool_name: str,
        arguments: Any,
        ctx: dict[str, Any],
        bound_id: str | None,
        duration_ms: int,
        is_error: bool,
        result_meta: dict[str, Any] | None,
    ) -> None:
        try:
            if not bound_id or not bool(getattr(self._service, "available", False)):
                return
            self._service.record_tool_call(
                ctx["principal_id"],
                bound_id,
                tool_name,
                duration_ms=duration_ms,
                is_error=is_error,
                args_hash=compute_args_hash(arguments),
                result_meta=result_meta,
            )
        except Exception as exc:
            if not self._record_failure_logged:
                self._record_failure_logged = True
                LOGGER.warning(
                    "session_record_failed",
                    tool=tool_name,
                    error_type=getattr(exc, "error_type", type(exc).__name__),
                )

    def _sync_session_tool_binding(self, ctx: dict[str, Any], result: Any) -> None:
        key = (ctx["principal_id"], ctx["connection_id"])
        structured = getattr(result, "structured_content", None)
        if not isinstance(structured, dict) or structured.get("ok") is not True:
            return
        action = structured.get("action")
        session = structured.get("session")
        if not isinstance(session, dict):
            return
        session_id = session.get("session_id")
        state = session.get("state")
        if not isinstance(session_id, str) or not session_id:
            return
        if action in ("start", "resume"):
            if action == "resume" or state == "active":
                self._binding_set(key, session_id)
                self._mark_initialized(key)
        elif action == "end":
            if self._binding_get(key) == session_id:
                self._binding_remove(key)

    @staticmethod
    def _elapsed_ms(started: float) -> int:
        return max(0, int(round((time.perf_counter() - started) * 1000)))

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        message = getattr(context, "message", None)
        tool_name = getattr(message, "name", None) or "<unknown>"
        arguments = getattr(message, "arguments", None) or {}
        is_session_tool = tool_name in _SESSION_TOOL_NAMES
        raw = get_session_context()
        base = dict(raw) if isinstance(raw, dict) else {}
        raw_bound = base.get("bound_session_id")
        ctx = self._normalize_context(base)
        token = set_session_context(ctx)
        started = time.perf_counter()
        bound_id: str | None = None
        try:
            healthy = bool(getattr(self._service, "available", False))
            if not healthy:
                if bool(getattr(self._service, "enabled", True)):
                    self._warn_once(
                        "session_store_unavailable",
                        tool=tool_name,
                    )
            elif is_session_tool:
                existing = self._binding_get(
                    (ctx["principal_id"], ctx["connection_id"])
                )
                if not existing and isinstance(raw_bound, str) and raw_bound:
                    existing = raw_bound
                if existing:
                    ctx["bound_session_id"] = existing
                    bound_id = existing
                    set_session_context(ctx)
            else:
                try:
                    snapshot, bound_id = self._ensure_binding(ctx, raw_bound)
                    self._populate_context(ctx, snapshot)
                    set_session_context(ctx)
                except Exception as exc:
                    bound_id = None
                    LOGGER.debug(
                        "session_binding_failed",
                        tool=tool_name,
                        error_type=getattr(exc, "error_type", type(exc).__name__),
                    )
                    self._warn_once(
                        "session_binding_failed",
                        tool=tool_name,
                        error_type=getattr(exc, "error_type", type(exc).__name__),
                    )
            try:
                result = await call_next(context)
            except BaseException:
                duration = self._elapsed_ms(started)
                if not is_session_tool:
                    self._record_call(
                        tool_name, arguments, ctx, bound_id, duration, True, None
                    )
                raise
            duration = self._elapsed_ms(started)
            if is_session_tool:
                self._sync_session_tool_binding(ctx, result)
            else:
                self._record_call(
                    tool_name,
                    arguments,
                    ctx,
                    bound_id,
                    duration,
                    _tool_result_is_error(result),
                    _tool_result_meta(result),
                )
            return result
        finally:
            reset_session_context(token)


class _SecurityLimitsMiddleware(Middleware):
    """Central tool-call boundary: arg caps, clean errors, response byte cap."""

    def __init__(self, limits: McpLimitsConfig) -> None:
        self._limits = limits

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        message = getattr(context, "message", None)
        tool_name = getattr(message, "name", None) or "<unknown>"
        arguments = getattr(message, "arguments", None) or {}
        cap_err = _validate_list_arg_caps(arguments, self._limits.max_filter_list)
        if cap_err is not None:
            return cap_err
        try:
            result = await call_next(context)
        except (ValidationError, NotFoundError):
            # Protocol-level validation / unknown-tool errors are owned by
            # FastMCP (existing clients and tests expect them to propagate).
            raise
        except ToolError as exc:
            LOGGER.error(
                "mcp_tool_exception", tool=tool_name, error=str(exc), exc_info=True
            )
            return err(
                f"Tool '{tool_name}' failed with an internal error.",
                error_type=SERVER_ERROR,
                retryable=False,
                hint="Check the Batho server logs for details; retry only if the failure was transient.",
            )
        except Exception as exc:
            LOGGER.error(
                "mcp_tool_exception", tool=tool_name, error=str(exc), exc_info=True
            )
            return err(
                f"Tool '{tool_name}' failed with an internal error.",
                error_type=SERVER_ERROR,
                retryable=False,
                hint="Check the Batho server logs for details; retry only if the failure was transient.",
            )
        if not isinstance(result, ToolResult):
            return result
        if result.is_error:
            raw_text = "\n".join(
                getattr(block, "text", "") for block in (result.content or [])
            )
            normalized = _normalize_tool_error(result, tool_name)
            if "Traceback (most recent call last)" in raw_text or 'File "' in raw_text:
                LOGGER.warning("mcp_error_content_sanitized", tool=tool_name)
            result = normalized
        return _enforce_response_cap(
            result, self._limits.max_response_bytes, tool_name, arguments
        )
