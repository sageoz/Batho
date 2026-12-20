"""batho/mcp/sessions.py — durable MCP session store, lifecycle service, and helpers.

Implements Spec 01 SM-1/SM-2/SM-3: SQLite-backed session persistence with
WAL + migrations, bounded session context, TTL/expiry, idempotency, redacted
events/stats, and graceful degradation. Task-49/50 expose and wire this layer.
"""

from __future__ import annotations

import contextvars
import getpass
import hashlib
import json
import math
import os
import random
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Literal

from pydantic import BaseModel, ConfigDict, Field

from batho.core.config.models import McpSessionsConfig
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp_sessions")

CLIENT_ERROR = "client_error"
EXTERNAL_ERROR = "external_error"

SCHEMA_VERSION = 2
MAX_LIST_SESSIONS = 100
MAX_EVENTS_RETURNED = 100
MAX_IDEMPOTENCY_KEY_CHARS = 128
MAX_REASON_CHARS = 200
MAX_CONTEXT_DEPTH = 4
MAX_CONTEXT_KEY_CHARS = 64
MIN_TTL_SECONDS = 60
TTL_SLIDE_THROTTLE_SECONDS = 30.0
MAINTENANCE_INTERVAL_SECONDS = 3600.0
WRITE_RETRY_ATTEMPTS = 3

SESSION_ID_RE = re.compile(r"^ses_[0-9a-f]{32}$")
_TS_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
_EVENT_NAMES = frozenset(
    {
        "created",
        "resumed",
        "repo_bound",
        "repo_cleared",
        "closed",
        "expired",
        "tool_called",
        "auto_resumed",
    }
)
_SESSION_COLUMNS = (
    "session_id, principal_id, workspace_root, label, explicit, state, "
    "active_repo, active_repo_pinned_at, observed_artifact_generation, "
    "observed_resolved_via, context_json, client_info_json, created_at, "
    "updated_at, last_seen_at, expires_at, closed_at, close_reason, "
    "revision, idempotency_key, tool_call_count"
)

_EVENT_PAYLOAD_KEYS: dict[str, frozenset[str]] = {
    "created": frozenset({"implicit"}),
    "resumed": frozenset(),
    "repo_bound": frozenset({"repo"}),
    "repo_cleared": frozenset(),
    "closed": frozenset(),
    "expired": frozenset(),
    "tool_called": frozenset(
        {"tool", "duration_ms", "is_error", "args_hash"}
    ),
    "auto_resumed": frozenset(),
}

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS sessions (
      session_id TEXT PRIMARY KEY,
      principal_id TEXT NOT NULL,
      workspace_root TEXT,
      label TEXT,
      explicit INTEGER NOT NULL DEFAULT 0,
      state TEXT NOT NULL CHECK (state IN ('active','closed','expired')),
      active_repo TEXT,
      active_repo_pinned_at TEXT,
      observed_artifact_generation INTEGER,
      observed_resolved_via TEXT,
      context_json TEXT NOT NULL DEFAULT '{}',
      client_info_json TEXT,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      last_seen_at TEXT NOT NULL,
      expires_at TEXT NOT NULL,
      closed_at TEXT,
      close_reason TEXT,
      revision INTEGER NOT NULL DEFAULT 1,
      idempotency_key TEXT,
      tool_call_count INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_idem
      ON sessions(principal_id, idempotency_key)
      WHERE idempotency_key IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sessions_principal_state
      ON sessions(principal_id, state, last_seen_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sessions_ws
      ON sessions(principal_id, workspace_root, state, last_seen_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS session_tool_stats (
      session_id TEXT NOT NULL,
      tool_name TEXT NOT NULL,
      count INTEGER NOT NULL DEFAULT 0,
      error_count INTEGER NOT NULL DEFAULT 0,
      total_duration_ms INTEGER NOT NULL DEFAULT 0,
      last_called_at TEXT,
      PRIMARY KEY (session_id, tool_name),
      FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS session_events (
      event_id INTEGER PRIMARY KEY AUTOINCREMENT,
      session_id TEXT NOT NULL,
      ts TEXT NOT NULL,
      event TEXT NOT NULL,
      payload_json TEXT NOT NULL DEFAULT '{}',
      FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_session_events_sid_ts
      ON session_events(session_id, ts)
    """,
    f"PRAGMA user_version = {SCHEMA_VERSION}",
)

_MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        "DROP TABLE IF EXISTS session_bindings",
        f"PRAGMA user_version = {SCHEMA_VERSION}",
    ),
}

_session_ctx: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "batho_mcp_session_context", default=None
)


class SessionConfigError(ValueError):
    """Invalid session store configuration (e.g. escaping relative path)."""


class SessionError(Exception):
    """Base error for session operations; maps onto MCP error envelopes."""

    error_type = CLIENT_ERROR
    retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        hint: str | None = None,
        details: dict[str, Any] | None = None,
        error_type: str | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.details = details or {}
        if error_type is not None:
            self.error_type = error_type
        if retryable is not None:
            self.retryable = bool(retryable)


class SessionValidationError(SessionError):
    """Client-side argument validation error."""


class SessionNotFoundError(SessionError):
    """Missing or foreign session; indistinguishable by design."""


class SessionTerminalError(SessionError):
    """Operation attempted on a closed/expired session."""

    def __init__(self, message: str, *, state: str, hint: str | None = None) -> None:
        super().__init__(message, hint=hint, details={"state": state})
        self.state = state


class SessionLimitError(SessionError):
    """Per-principal session quota exhausted."""


class SessionStoreError(SessionError):
    """Store unavailable/unwritable; session subsystem degraded."""

    error_type = EXTERNAL_ERROR
    retryable = True


class ToolStat(BaseModel):
    model_config = ConfigDict(frozen=True)

    count: int = 0
    error_count: int = 0
    total_duration_ms: int = 0
    last_called_at: str | None = None


class SessionStats(BaseModel):
    model_config = ConfigDict(frozen=True)

    tool_calls: int = 0
    by_tool: dict[str, ToolStat] = Field(default_factory=dict)
    errors: int = 0
    first_tool_at: str | None = None
    last_tool_at: str | None = None


class SessionEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    event_id: int
    session_id: str
    ts: str
    event: str
    payload: dict[str, Any] = Field(default_factory=dict)


class SessionSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    session_id: str
    state: Literal["active", "closed", "expired"]
    explicit: bool
    label: str | None = None
    workspace_root: str | None = None
    active_repo: str | None = None
    active_repo_pinned_at: str | None = None
    observed_artifact_generation: int | None = None
    observed_resolved_via: str | None = None
    context: dict[str, Any] = Field(default_factory=dict)
    client_info: dict[str, Any] | None = None
    created_at: str
    updated_at: str
    last_seen_at: str
    expires_at: str
    closed_at: str | None = None
    close_reason: str | None = None
    revision: int = 1
    idempotency_key: str | None = None
    tool_call_count: int = 0
    stats: SessionStats = Field(default_factory=SessionStats)
    events: tuple[SessionEvent, ...] = ()


class SessionSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    session_id: str
    label: str | None = None
    state: Literal["active", "closed", "expired"]
    explicit: bool
    active_repo: str | None = None
    created_at: str
    last_seen_at: str
    expires_at: str
    tool_call_count: int = 0


class SessionResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    snapshot: SessionSnapshot
    idempotent_replay: bool = False
    already_closed: bool = False


class SweepResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    expired: int = 0
    pruned_sessions: int = 0
    pruned_events: int = 0
    expired_ids: tuple[str, ...] = ()
    pruned_session_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class _TxOutcome:
    result: SessionResult | SessionSnapshot | SweepResult | None = None
    error: SessionError | None = None
    expired_ids: tuple[str, ...] = ()
    pruned_ids: tuple[str, ...] = ()
    pruned_events: int = 0


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_ts(dt: datetime) -> str:
    return _aware(dt).strftime(_TS_FORMAT)


def _parse_ts(value: str | None) -> datetime:
    if not value:
        return datetime(1970, 1, 1, tzinfo=timezone.utc)
    text = str(value).strip()
    try:
        parsed = datetime.strptime(text, _TS_FORMAT)
        return parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        return _aware(parsed)
    except (ValueError, TypeError):
        return datetime(1970, 1, 1, tzinfo=timezone.utc)


def parse_ts_epoch(value: str | None) -> float:
    return _parse_ts(value).timestamp()


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def get_session_context() -> dict[str, Any] | None:
    """Return the request-scoped connection/session context, if any."""
    return _session_ctx.get()


def set_session_context(context: dict[str, Any] | None) -> contextvars.Token:
    """Set the request-scoped context (used by task-49/50 middleware)."""
    return _session_ctx.set(context)


def reset_session_context(token: contextvars.Token) -> None:
    _session_ctx.reset(token)


def normalize_connection_context(base: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize principal/transport/connection identity shared by session surfaces."""
    raw = dict(base) if isinstance(base, dict) else {}
    raw_transport = raw.get("transport")
    transport = (
        str(raw_transport).strip().lower()
        if isinstance(raw_transport, str) and raw_transport.strip()
        else "stdio"
    )
    principal = raw.get("principal_id")
    if not isinstance(principal, str) or not principal.strip():
        try:
            principal = derive_principal(
                transport,
                token=raw.get("token"),
                subject=raw.get("subject"),
            )
        except SessionError:
            principal = local_principal()
    transport_session_id = raw.get("transport_session_id")
    if not isinstance(transport_session_id, str) or not transport_session_id:
        transport_session_id = "stdio" if transport in {"stdio", "local"} else None
    connection_id = raw.get("connection_id")
    if not isinstance(connection_id, str) or not connection_id:
        connection_id = f"{transport}:{transport_session_id or 'default'}"
    normalized = dict(raw)
    normalized["principal_id"] = principal
    normalized["transport"] = transport
    normalized["transport_session_id"] = transport_session_id
    normalized["connection_id"] = connection_id
    return normalized


def get_active_session_repo() -> tuple[str, bool] | None:
    """Return ``(repo_name, has_artifact)`` for the bound active session, read-only.

    Resolution hook helper (SR-1): reads the request-scoped context populated by
    the session middleware. Never creates or mutates a session. When the
    middleware supplies only the binding, the session snapshot is read through
    ``session_service`` (if present in the context) without writing.
    """
    context = _session_ctx.get()
    if not isinstance(context, dict):
        return None
    repo_name = context.get("active_repo")
    if isinstance(repo_name, str) and repo_name.strip():
        has_artifact = context.get("active_repo_has_artifact")
        return repo_name.strip(), bool(has_artifact)
    service = context.get("session_service")
    bound_id = context.get("bound_session_id")
    principal_id = context.get("principal_id")
    if (
        service is None
        or not isinstance(bound_id, str)
        or not bound_id
        or not isinstance(principal_id, str)
        or not principal_id
    ):
        return None
    try:
        snapshot = service.snapshot(principal_id, bound_id)
    except Exception:
        return None
    if snapshot.state != "active" or not snapshot.active_repo:
        return None
    has_artifact = context.get("active_repo_has_artifact")
    if not isinstance(has_artifact, bool):
        has_artifact = False
        registry = context.get("registry")
        if registry is not None:
            try:
                entry = registry.get(snapshot.active_repo)
                has_artifact = bool(
                    entry is not None and registry.has_artifact(entry)
                )
            except Exception:
                has_artifact = False
    return snapshot.active_repo, has_artifact


class SessionBindingStore:
    """Thread-safe per-process connection bindings shared by middleware/tools/resources."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._bindings: dict[tuple[str, str], str] = {}
        self._initialized: set[tuple[str, str]] = set()

    def get(self, key: tuple[str, str]) -> str | None:
        with self._lock:
            return self._bindings.get(key)

    def set(self, key: tuple[str, str], session_id: str) -> None:
        with self._lock:
            self._bindings[key] = session_id

    def remove(self, key: tuple[str, str]) -> None:
        with self._lock:
            self._bindings.pop(key, None)

    def remove_session(self, session_id: str) -> None:
        with self._lock:
            for key, bound in list(self._bindings.items()):
                if bound == session_id:
                    self._bindings.pop(key, None)

    def mark_initialized(self, key: tuple[str, str]) -> None:
        with self._lock:
            self._initialized.add(key)

    def is_initialized(self, key: tuple[str, str]) -> bool:
        with self._lock:
            return key in self._initialized

    def clear(self) -> None:
        with self._lock:
            self._bindings.clear()
            self._initialized.clear()


def is_valid_session_id(value: Any) -> bool:
    return isinstance(value, str) and bool(SESSION_ID_RE.match(value))


def validate_session_id(value: Any) -> str:
    if not is_valid_session_id(value):
        raise SessionValidationError("invalid session_id format")
    return value


def generate_session_id() -> str:
    return f"ses_{secrets.token_hex(16)}"


def derive_principal(
    transport: str = "stdio",
    *,
    uid: int | str | None = None,
    token: str | None = None,
    subject: str | None = None,
) -> str:
    """Derive a privacy-preserving principal id from local identity or auth data."""
    kind = (transport or "stdio").strip().lower()
    if kind in {"stdio", "local"}:
        return local_principal(uid)
    if token:
        return token_principal(token)
    if subject:
        return f"sub:{_sha256_hex(str(subject))[:24]}"
    raise SessionValidationError(
        "non-local principal requires a token or subject",
        hint="Supply a bearer token or OAuth subject; raw tokens are never stored.",
    )


def local_principal(uid: int | str | None = None) -> str:
    if uid is None:
        try:
            uid = os.getuid()
        except (AttributeError, OSError):
            uid = getpass.getuser() or os.environ.get("USER", "unknown")
    return f"local:{_sha256_hex(str(uid))[:16]}"


def token_principal(token: str) -> str:
    if not isinstance(token, str) or not token:
        raise SessionValidationError("token must be a non-empty string")
    return f"tok:{_sha256_hex(token)[:24]}"


def sanitize_label(label: str | None, max_chars: int = 120) -> str | None:
    if label is None:
        return None
    if not isinstance(label, str):
        raise SessionValidationError("label must be a string")
    text = label.strip()
    if not text:
        return None
    if any(not ch.isprintable() for ch in text):
        raise SessionValidationError("label must contain only printable characters")
    if len(text) > max_chars:
        raise SessionValidationError(f"label exceeds {max_chars} characters")
    return text


def validate_context(context: Any, max_bytes: int = 8_192) -> dict[str, Any]:
    if context is None:
        return {}
    if not isinstance(context, dict):
        raise SessionValidationError("context must be a JSON object")

    def _walk(value: Any, depth: int) -> Any:
        if isinstance(value, dict):
            if depth > MAX_CONTEXT_DEPTH:
                raise SessionValidationError(
                    f"context nesting exceeds {MAX_CONTEXT_DEPTH} levels"
                )
            normalized: dict[str, Any] = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise SessionValidationError("context keys must be strings")
                if len(key) > MAX_CONTEXT_KEY_CHARS:
                    raise SessionValidationError(
                        f"context keys must be at most {MAX_CONTEXT_KEY_CHARS} characters"
                    )
                normalized[key] = _walk(item, depth + 1)
            return normalized
        if value is None or isinstance(value, (str, bool, int)):
            return value
        if isinstance(value, float):
            if not math.isfinite(value):
                raise SessionValidationError("context numbers must be finite")
            return value
        raise SessionValidationError(
            "context values must be nested objects or scalar leaves"
        )

    normalized = _walk(context, 1)
    try:
        encoded = _canonical_json(normalized).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise SessionValidationError(f"context is not valid JSON: {exc}") from exc
    if len(encoded) > max_bytes:
        raise SessionValidationError(f"context exceeds {max_bytes} bytes")
    return normalized


def clamp_ttl_seconds(ttl_seconds: int | None, max_ttl_seconds: int) -> int | None:
    if ttl_seconds is None:
        return None
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int):
        raise SessionValidationError("ttl_seconds must be an integer")
    upper = max(1, int(max_ttl_seconds))
    if upper < MIN_TTL_SECONDS:
        return upper
    return max(MIN_TTL_SECONDS, min(ttl_seconds, upper))


def validate_idempotency_key(key: Any) -> str | None:
    if key is None:
        return None
    if not isinstance(key, str):
        raise SessionValidationError("idempotency_key must be a string")
    if not key or len(key) > MAX_IDEMPOTENCY_KEY_CHARS:
        raise SessionValidationError(
            f"idempotency_key must be 1..{MAX_IDEMPOTENCY_KEY_CHARS} characters"
        )
    return key


def validate_reason(reason: Any) -> str | None:
    if reason is None:
        return None
    if not isinstance(reason, str):
        raise SessionValidationError("reason must be a string")
    text = reason.strip()
    if not text:
        return None
    if len(text) > MAX_REASON_CHARS:
        raise SessionValidationError(f"reason exceeds {MAX_REASON_CHARS} characters")
    if any(not ch.isprintable() for ch in text):
        raise SessionValidationError("reason must contain only printable characters")
    return text


def normalize_repo_name(repo: Any) -> str | None:
    if repo is None:
        return None
    if not isinstance(repo, str):
        raise SessionValidationError("repo must be a string or null")
    text = repo.strip()
    if not text:
        raise SessionValidationError("repo must be non-empty or null")
    if len(text) > 256 or any(not ch.isprintable() for ch in text):
        raise SessionValidationError("repo name is not valid")
    return text


def _redact_event_payload(event: str, payload: dict[str, Any]) -> dict[str, Any]:
    allowed = _EVENT_PAYLOAD_KEYS.get(event, frozenset())
    clean: dict[str, Any] = {}
    for key in sorted(allowed):
        if key not in payload:
            continue
        value = payload[key]
        if key in {"implicit", "is_error"}:
            clean[key] = bool(value)
        elif key == "duration_ms":
            if isinstance(value, bool) or not isinstance(value, int):
                clean[key] = 0
            else:
                clean[key] = max(0, int(value))
        elif key == "repo":
            if value is None:
                continue
            if isinstance(value, str):
                clean[key] = value[:256]
            else:
                clean[key] = str(value)[:256]
        elif key == "tool":
            clean[key] = str(value)[:128]
        elif key == "args_hash":
            if value is None or value == "":
                clean[key] = None
            elif isinstance(value, str):
                clean[key] = value[:64]
            else:
                clean[key] = None
    return clean


def compute_args_hash(args: Any) -> str:
    try:
        text = _canonical_json(args)
    except (TypeError, ValueError):
        text = repr(type(args))
    return _sha256_hex(text)[:16]


def resolve_store_path(
    store_path: str | Path | None, root: str | Path | None = None
) -> Path:
    """Resolve the session DB path; relative paths must stay in .batho/agent/."""
    from batho.modules.storage.arrow_bundle.paths import default_session_store_path

    if store_path is None:
        return default_session_store_path()
    raw = str(store_path).strip()
    if not raw:
        return default_session_store_path()
    expanded = Path(raw).expanduser()
    if expanded.is_absolute():
        return expanded
    if root is None:
        raise SessionConfigError(
            "relative session store_path requires a server root"
        )
    from batho.modules.agent_layer import agent_dir

    root_resolved = Path(root).expanduser().resolve()
    candidate = (root_resolved / expanded).resolve()
    agent_root = agent_dir(root_resolved).resolve()
    try:
        relative = candidate.relative_to(agent_root)
    except ValueError as exc:
        raise SessionConfigError(
            "relative session store_path must resolve inside .batho/agent/"
        ) from exc
    if not relative.parts:
        raise SessionConfigError(
            "relative session store_path must name a file inside .batho/agent/"
        )
    return candidate


def _make_private_dir(directory: Path) -> None:
    """Create missing store directories 0700 without touching existing modes."""
    missing: list[Path] = []
    cursor = directory
    while not cursor.exists():
        missing.append(cursor)
        if cursor.parent == cursor:
            break
        cursor = cursor.parent
    for item in reversed(missing):
        item.mkdir(mode=0o700, exist_ok=True)
        try:
            os.chmod(item, 0o700)
        except OSError as exc:
            LOGGER.warning(
                "session_store_dir_chmod_failed",
                directory=str(item),
                error=str(exc),
            )


def _chmod_private_file(path: Path) -> None:
    if path.exists():
        try:
            os.chmod(path, 0o600)
        except OSError as exc:
            LOGGER.warning(
                "session_store_file_chmod_failed",
                path=str(path),
                error=str(exc),
            )


def _is_busy_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _row_snapshot_fields(row: sqlite3.Row) -> dict[str, Any]:
    context: dict[str, Any] = {}
    try:
        parsed_context = json.loads(row["context_json"] or "{}")
        if isinstance(parsed_context, dict):
            context = parsed_context
    except (TypeError, ValueError):
        context = {}
    client_info: dict[str, Any] | None = None
    if row["client_info_json"]:
        try:
            parsed_info = json.loads(row["client_info_json"])
            if isinstance(parsed_info, dict):
                client_info = parsed_info
        except (TypeError, ValueError):
            client_info = None
    return {
        "session_id": row["session_id"],
        "state": row["state"],
        "explicit": bool(row["explicit"]),
        "label": row["label"],
        "workspace_root": row["workspace_root"],
        "active_repo": row["active_repo"],
        "active_repo_pinned_at": row["active_repo_pinned_at"],
        "observed_artifact_generation": row["observed_artifact_generation"],
        "observed_resolved_via": row["observed_resolved_via"],
        "context": context,
        "client_info": client_info,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "last_seen_at": row["last_seen_at"],
        "expires_at": row["expires_at"],
        "closed_at": row["closed_at"],
        "close_reason": row["close_reason"],
        "revision": int(row["revision"]),
        "idempotency_key": row["idempotency_key"],
        "tool_call_count": int(row["tool_call_count"]),
    }


class SessionStore:
    """SQLite session store with WAL, versioned migrations, and corruption recovery."""

    def __init__(
        self,
        store_path: str | Path | None = None,
        *,
        config: McpSessionsConfig | None = None,
        root: str | Path | None = None,
    ) -> None:
        self.config = config or McpSessionsConfig()
        configured_path = (
            store_path if store_path is not None else self.config.store_path
        )
        self.store_path = resolve_store_path(configured_path, root)
        self.path = self.store_path
        self.root = Path(root).expanduser().resolve() if root is not None else None
        self._available = False
        self._disabled_reason: str | None = None
        self.schema_version: int | None = None
        self._initialize()

    @property
    def available(self) -> bool:
        return self._available and self._disabled_reason is None

    @property
    def disabled_reason(self) -> str | None:
        return self._disabled_reason

    def require_available(self) -> None:
        if not self.available:
            reason = self._disabled_reason or "session store unavailable"
            raise SessionStoreError(
                f"session store unavailable: {reason}",
                hint="Sessions are degraded; existing tools continue to work.",
            )

    def _initialize(self) -> None:
        try:
            _make_private_dir(self.store_path.parent)
            if self.store_path.exists():
                if not self.store_path.is_file():
                    raise OSError("session store path is not a file")
                if not self._check_integrity():
                    self._quarantine_corrupt()
            self._configure_and_migrate()
            self._chmod_db_files()
            if self._disabled_reason is None:
                self._available = True
        except SessionConfigError:
            raise
        except (OSError, sqlite3.Error) as exc:
            self._available = False
            self._disabled_reason = str(exc)
            LOGGER.warning(
                "session_store_unavailable",
                store_path=str(self.store_path),
                error=str(exc),
            )

    def _check_integrity(self) -> bool:
        try:
            conn = sqlite3.connect(
                str(self.store_path),
                timeout=self.config.busy_timeout_ms / 1000.0,
            )
        except sqlite3.Error:
            return False
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            return bool(row and str(row[0]).lower() == "ok")
        except sqlite3.DatabaseError:
            return False
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _quarantine_corrupt(self) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = self.store_path.with_name(f"{self.store_path.name}.corrupt-{stamp}")
        counter = 1
        while target.exists():
            target = self.store_path.with_name(
                f"{self.store_path.name}.corrupt-{stamp}-{counter}"
            )
            counter += 1
        for suffix in ("", "-wal", "-shm"):
            source = Path(f"{self.store_path}{suffix}")
            if not source.exists():
                continue
            destination = Path(f"{target}{suffix}")
            try:
                source.replace(destination)
            except OSError as exc:
                LOGGER.warning(
                    "session_store_quarantine_move_failed",
                    store_path=str(source),
                    error=str(exc),
                )
                try:
                    source.unlink()
                except OSError as unlink_exc:
                    LOGGER.warning(
                        "session_store_quarantine_unlink_failed",
                        store_path=str(source),
                        error=str(unlink_exc),
                    )
        LOGGER.warning(
            "session_store_reset",
            store_path=str(self.store_path),
            quarantined_path=str(target),
        )

    def _configure_and_migrate(self) -> None:
        conn = sqlite3.connect(
            str(self.store_path),
            timeout=self.config.busy_timeout_ms / 1000.0,
            isolation_level=None,
        )
        try:
            conn.execute(f"PRAGMA busy_timeout = {int(self.config.busy_timeout_ms)}")
            conn.execute("PRAGMA foreign_keys = ON")
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                self.schema_version = version
                self._disabled_reason = (
                    f"unsupported session store schema version {version}"
                )
                LOGGER.warning(
                    "session_store_disabled",
                    reason="unsupported_schema_version",
                    schema_version=version,
                    store_path=str(self.store_path),
                )
                return
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            if version == 0:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for statement in _SCHEMA_STATEMENTS:
                        conn.execute(statement)
                    conn.execute("COMMIT")
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error as rollback_exc:
                        LOGGER.warning(
                            "session_store_rollback_failed",
                            error=str(rollback_exc),
                        )
                    raise
                version = SCHEMA_VERSION
            elif version == 1:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for statement in _MIGRATIONS[1]:
                        conn.execute(statement)
                    conn.execute("COMMIT")
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error as rollback_exc:
                        LOGGER.warning(
                            "session_store_rollback_failed",
                            error=str(rollback_exc),
                        )
                    raise
                LOGGER.info(
                    "session_store_migrated",
                    from_version=1,
                    to_version=SCHEMA_VERSION,
                    store_path=str(self.store_path),
                )
                version = SCHEMA_VERSION
            self.schema_version = version
            self._disabled_reason = None
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _chmod_db_files(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            _chmod_private_file(Path(f"{self.store_path}{suffix}"))

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        self.require_available()
        try:
            conn = sqlite3.connect(
                str(self.store_path),
                timeout=self.config.busy_timeout_ms / 1000.0,
                isolation_level=None,
            )
        except (sqlite3.Error, OSError) as exc:
            raise SessionStoreError(
                f"session store unavailable: {exc}",
                hint="Check the session store path and permissions.",
            ) from exc
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {int(self.config.busy_timeout_ms)}")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA synchronous = NORMAL")
            yield conn
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def read(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        try:
            with self.connect() as conn:
                return fn(conn)
        except SessionError:
            raise
        except (sqlite3.Error, OSError) as exc:
            LOGGER.warning(
                "session_store_read_failed",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            raise SessionStoreError(
                f"session store read failed: {exc}",
                hint="Session subsystem unavailable; existing tools continue to work.",
            ) from exc
        except Exception as exc:
            LOGGER.warning(
                "session_store_read_failed",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            raise SessionStoreError(
                f"session store read failed: {exc}",
                hint="Session subsystem unavailable; existing tools continue to work.",
            ) from exc

    def write(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        last_exc: BaseException | None = None
        for attempt in range(WRITE_RETRY_ATTEMPTS):
            try:
                with self.connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        result = fn(conn)
                        conn.execute("COMMIT")
                        return result
                    except BaseException:
                        try:
                            conn.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                        raise
            except SessionError:
                raise
            except sqlite3.OperationalError as exc:
                last_exc = exc
                if _is_busy_error(exc):
                    if attempt < WRITE_RETRY_ATTEMPTS - 1:
                        base = 0.020 if attempt == 0 else 0.050
                        time.sleep(base + random.uniform(0.0, 0.010))
                        continue
                    hint = (
                        "Session store busy; retry shortly. "
                        "Existing tools continue to work."
                    )
                else:
                    hint = (
                        "Session subsystem unavailable; existing tools continue to work."
                    )
                raise SessionStoreError(
                    f"session store write failed: {exc}",
                    hint=hint,
                ) from exc
            except (sqlite3.Error, OSError) as exc:
                LOGGER.warning(
                    "session_store_write_failed",
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
                raise SessionStoreError(
                    f"session store write failed: {exc}",
                    hint="Session subsystem unavailable; existing tools continue to work.",
                ) from exc
            except Exception as exc:
                LOGGER.warning(
                    "session_store_write_failed",
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
                raise SessionStoreError(
                    f"session store write failed: {exc}",
                    hint="Session subsystem unavailable; existing tools continue to work.",
                ) from exc
        raise SessionStoreError(
            f"session store write failed: {last_exc or 'busy'}",
            hint="Session store busy; retry shortly. Existing tools continue to work.",
        )


class SessionService:
    """Lifecycle and validation layer over SessionStore (no MCP tool wiring)."""

    def __init__(
        self,
        store: SessionStore | None = None,
        *,
        config: McpSessionsConfig | None = None,
        root: str | Path | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = (
            config
            if config is not None
            else (store.config if store is not None else McpSessionsConfig())
        )
        self.root = Path(root).expanduser().resolve() if root is not None else None
        self._workspace_root = str(self.root) if self.root is not None else None
        if store is None and self.config.enabled:
            store = SessionStore(config=self.config, root=root)
        self.store = store
        self._clock = clock or _utcnow
        self._last_maintenance_at: datetime | None = None
        self._maintenance_lock = threading.RLock()
        if self.available:
            self._run_startup_maintenance()

    @property
    def enabled(self) -> bool:
        return bool(self.config.enabled)

    @property
    def available(self) -> bool:
        return (
            self.enabled
            and self.store is not None
            and self.store.available
        )

    @property
    def schema_version(self) -> int | None:
        return self.store.schema_version if self.store is not None else None

    @property
    def store_path(self) -> Path | None:
        return self.store.store_path if self.store is not None else None

    def store_status(self) -> dict[str, Any]:
        disabled_reason: str | None = None
        if not self.enabled:
            disabled_reason = "sessions_disabled"
        elif self.store is None:
            disabled_reason = "session_store_unavailable"
        else:
            disabled_reason = self.store.disabled_reason
        return {
            "enabled": self.enabled,
            "available": self.available,
            "schema_version": self.schema_version,
            "store_path": str(self.store_path) if self.store_path is not None else None,
            "disabled_reason": disabled_reason,
        }

    def _require_store(self) -> SessionStore:
        if not self.enabled:
            raise SessionStoreError(
                "sessions are disabled",
                hint="Set mcp.sessions.enabled=true to enable sessions.",
            )
        if self.store is None:
            raise SessionStoreError(
                "session store unavailable",
                hint="Session subsystem is degraded; existing tools continue to work.",
            )
        self.store.require_available()
        return self.store

    def _now(self) -> datetime:
        return _aware(self._clock())

    def _resolve_now(self, now: datetime | None) -> datetime:
        return _aware(now) if now is not None else self._now()

    def _run_startup_maintenance(self) -> None:
        try:
            self.sweep(self._now())
        except SessionError as exc:
            LOGGER.warning(
                "session_maintenance_failed",
                error_type=exc.error_type,
                reason=exc.message,
            )

    def _maybe_maintain(self, now: datetime) -> None:
        if not self.available:
            return
        with self._maintenance_lock:
            if self._last_maintenance_at is not None:
                elapsed = (now - self._last_maintenance_at).total_seconds()
                if elapsed < MAINTENANCE_INTERVAL_SECONDS:
                    return
            try:
                self.sweep(now)
            except SessionError as exc:
                LOGGER.warning(
                    "session_maintenance_failed",
                    error_type=exc.error_type,
                    reason=exc.message,
                )

    def _log_expired(self, expired_ids: tuple[str, ...]) -> None:
        for session_id in expired_ids:
            LOGGER.info("session_expired", session_id=session_id, reason="ttl")

    def _log_pruned(
        self,
        pruned_ids: tuple[str, ...],
        pruned_events: int = 0,
    ) -> None:
        if not pruned_ids and not pruned_events:
            return
        LOGGER.info(
            "session_pruned",
            pruned_sessions=len(pruned_ids),
            pruned_events=pruned_events,
            session_ids=list(pruned_ids),
        )

    def _handle_outcome(self, outcome: _TxOutcome) -> Any:
        self._log_expired(outcome.expired_ids)
        self._log_pruned(outcome.pruned_ids, outcome.pruned_events)
        if outcome.error is not None:
            raise outcome.error
        return outcome.result

    def _insert_event(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        ts: str,
        event: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        if event not in _EVENT_NAMES:
            raise SessionValidationError(f"unknown session event: {event}")
        clean_payload = _redact_event_payload(event, payload or {})
        payload_json = _canonical_json(clean_payload)
        conn.execute(
            "INSERT INTO session_events (session_id, ts, event, payload_json) "
            "VALUES (?, ?, ?, ?)",
            (session_id, ts, event, payload_json),
        )

    def _fetch_row(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        principal_id: str,
    ) -> sqlite3.Row | None:
        return conn.execute(
            f"SELECT {_SESSION_COLUMNS} FROM sessions "
            "WHERE session_id = ? AND principal_id = ?",
            (session_id, principal_id),
        ).fetchone()

    def _fetch_row_by_id(
        self, conn: sqlite3.Connection, session_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            f"SELECT {_SESSION_COLUMNS} FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()

    def _expire_due_tx(
        self,
        conn: sqlite3.Connection,
        now_iso: str,
        *,
        principal_id: str | None = None,
        session_id: str | None = None,
    ) -> tuple[str, ...]:
        sql = "SELECT session_id FROM sessions WHERE state = 'active' AND expires_at <= ?"
        params: list[Any] = [now_iso]
        if principal_id is not None:
            sql += " AND principal_id = ?"
            params.append(principal_id)
        if session_id is not None:
            sql += " AND session_id = ?"
            params.append(session_id)
        rows = conn.execute(sql, params).fetchall()
        expired: list[str] = []
        for row in rows:
            sid = row["session_id"]
            cursor = conn.execute(
                "UPDATE sessions SET state = 'expired', updated_at = ?, "
                "closed_at = ?, close_reason = 'expired', revision = revision + 1 "
                "WHERE session_id = ? AND state = 'active'",
                (now_iso, now_iso, sid),
            )
            if cursor.rowcount == 0:
                continue
            self._insert_event(conn, sid, now_iso, "expired", {})
            expired.append(sid)
        return tuple(expired)

    def _active_session_count_tx(
        self,
        conn: sqlite3.Connection,
        principal_id: str,
    ) -> int:
        """Count only active sessions; retained closed/expired history is not quota."""
        return int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM sessions "
                "WHERE principal_id = ? AND state = 'active'",
                (principal_id,),
            ).fetchone()["c"]
        )

    def _build_stats(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        tool_calls: int,
        include_stats: bool,
    ) -> SessionStats:
        if not include_stats:
            return SessionStats(tool_calls=tool_calls)
        rows = conn.execute(
            "SELECT tool_name, count, error_count, total_duration_ms, last_called_at "
            "FROM session_tool_stats WHERE session_id = ? ORDER BY tool_name ASC",
            (session_id,),
        ).fetchall()
        by_tool: dict[str, ToolStat] = {}
        errors = 0
        first_tool_at: str | None = None
        last_tool_at: str | None = None
        for row in rows:
            stat = ToolStat(
                count=int(row["count"]),
                error_count=int(row["error_count"]),
                total_duration_ms=int(row["total_duration_ms"]),
                last_called_at=row["last_called_at"],
            )
            by_tool[row["tool_name"]] = stat
            errors += stat.error_count
            if stat.last_called_at:
                if first_tool_at is None or stat.last_called_at < first_tool_at:
                    first_tool_at = stat.last_called_at
                if last_tool_at is None or stat.last_called_at > last_tool_at:
                    last_tool_at = stat.last_called_at
        ordered = {name: by_tool[name] for name in sorted(by_tool)}
        return SessionStats(
            tool_calls=tool_calls,
            by_tool=ordered,
            errors=errors,
            first_tool_at=first_tool_at,
            last_tool_at=last_tool_at,
        )

    def _build_snapshot(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        now_iso: str,
        *,
        include_stats: bool = True,
        include_events: int = 0,
        include_context: bool = True,
    ) -> SessionSnapshot:
        fields = _row_snapshot_fields(row)
        effective_state = fields["state"]
        if fields["state"] == "active" and fields["expires_at"] <= now_iso:
            effective_state = "expired"
        stats = self._build_stats(
            conn, fields["session_id"], fields["tool_call_count"], include_stats
        )
        events: tuple[SessionEvent, ...] = ()
        if include_events and include_events > 0:
            limit = min(int(include_events), MAX_EVENTS_RETURNED)
            event_rows = conn.execute(
                "SELECT event_id, session_id, ts, event, payload_json "
                "FROM session_events WHERE session_id = ? "
                "ORDER BY event_id DESC LIMIT ?",
                (fields["session_id"], limit),
            ).fetchall()
            parsed_events: list[SessionEvent] = []
            for event_row in reversed(event_rows):
                payload: dict[str, Any] = {}
                try:
                    decoded = json.loads(event_row["payload_json"] or "{}")
                    if isinstance(decoded, dict):
                        payload = decoded
                except (TypeError, ValueError):
                    payload = {}
                parsed_events.append(
                    SessionEvent(
                        event_id=int(event_row["event_id"]),
                        session_id=event_row["session_id"],
                        ts=event_row["ts"],
                        event=event_row["event"],
                        payload=payload,
                    )
                )
            events = tuple(parsed_events)
        snapshot_fields = dict(fields)
        snapshot_fields["state"] = effective_state
        snapshot_fields["context"] = (
            fields["context"] if include_context else {}
        )
        return SessionSnapshot(
            **snapshot_fields,
            stats=stats,
            events=events,
        )

    def _current_session_id(self, session_id: str | None) -> str:
        if session_id is not None:
            return session_id
        context = get_session_context()
        if context and isinstance(context.get("bound_session_id"), str):
            return context["bound_session_id"]
        raise SessionValidationError(
            "no current session is bound",
            hint='Call batho_session action="start" or pass session_id.',
        )

    def _validate_client_info(
        self, client_info: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        if client_info is None:
            return None
        if not isinstance(client_info, dict):
            raise SessionValidationError("client_info must be a JSON object or null")
        try:
            encoded = _canonical_json(client_info).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise SessionValidationError(
                f"client_info is not valid JSON: {exc}"
            ) from exc
        if len(encoded) > int(self.config.max_context_bytes):
            raise SessionValidationError(
                f"client_info exceeds {self.config.max_context_bytes} bytes"
            )
        return client_info

    def start(
        self,
        principal_id: str,
        *,
        workspace_root: str | Path | None = None,
        label: str | None = None,
        active_repo: str | None = None,
        context: dict[str, Any] | None = None,
        ttl_seconds: int | None = None,
        idempotency_key: str | None = None,
        client_info: dict[str, Any] | None = None,
        explicit: bool = True,
        repo: str | None = None,
        now: datetime | None = None,
    ) -> SessionResult:
        """Start an active session.

        The ``max_active_sessions`` quota counts only state='active' sessions
        for the principal; retained closed/expired history is never evicted to
        make room (retention pruning belongs to the periodic sweep).
        """
        store = self._require_store()
        if not isinstance(principal_id, str) or not principal_id.strip():
            raise SessionValidationError("principal_id must be a non-empty string")
        if repo is not None:
            if active_repo is not None and active_repo != repo:
                raise SessionValidationError(
                    "active_repo and repo aliases disagree"
                )
            active_repo = repo
        clean_label = sanitize_label(label, self.config.max_label_chars)
        clean_context = validate_context(context, self.config.max_context_bytes)
        clean_repo = normalize_repo_name(active_repo)
        clean_key = validate_idempotency_key(idempotency_key)
        ttl = clamp_ttl_seconds(ttl_seconds, self.config.max_ttl_seconds)
        clean_client_info = self._validate_client_info(client_info)
        if workspace_root is not None:
            clean_ws = str(Path(workspace_root).expanduser().resolve())
        else:
            clean_ws = self._workspace_root
        now_dt = self._resolve_now(now)
        now_iso = _format_ts(now_dt)
        context_json = _canonical_json(clean_context)
        client_info_json = (
            _canonical_json(clean_client_info) if clean_client_info is not None else None
        )
        ttl_effective = (
            int(self.config.idle_ttl_seconds) if ttl is None else int(ttl)
        )
        expires_dt = min(
            now_dt + timedelta(seconds=ttl_effective),
            now_dt + timedelta(seconds=int(self.config.max_ttl_seconds)),
        )
        expires_iso = _format_ts(expires_dt)

        def tx(conn: sqlite3.Connection) -> _TxOutcome:
            if clean_key is not None:
                existing = conn.execute(
                    f"SELECT {_SESSION_COLUMNS} FROM sessions "
                    "WHERE principal_id = ? AND idempotency_key = ?",
                    (principal_id, clean_key),
                ).fetchone()
                if existing is not None:
                    snapshot = self._build_snapshot(
                        conn, existing, now_iso, include_stats=True
                    )
                    return _TxOutcome(
                        result=SessionResult(
                            snapshot=snapshot, idempotent_replay=True
                        )
                    )
            expired = self._expire_due_tx(
                conn, now_iso, principal_id=principal_id
            )
            active_count = self._active_session_count_tx(conn, principal_id)
            if active_count >= int(self.config.max_active_sessions):
                LOGGER.info(
                    "session_quota_reached",
                    principal_id=principal_id,
                    active_sessions=active_count,
                    limit=int(self.config.max_active_sessions),
                )
                return _TxOutcome(
                    error=SessionLimitError(
                        "maximum active sessions reached for this principal",
                        hint='End stale sessions with batho_session action="end" and retry.',
                    ),
                    expired_ids=expired,
                )
            session_id = generate_session_id()
            conn.execute(
                "INSERT INTO sessions ("
                "session_id, principal_id, workspace_root, label, explicit, state, "
                "active_repo, active_repo_pinned_at, observed_artifact_generation, "
                "observed_resolved_via, context_json, client_info_json, created_at, "
                "updated_at, last_seen_at, expires_at, closed_at, close_reason, "
                "revision, idempotency_key, tool_call_count"
                ") VALUES (?, ?, ?, ?, ?, 'active', ?, ?, NULL, NULL, ?, ?, ?, ?, ?, "
                "?, NULL, NULL, 1, ?, 0)",
                (
                    session_id,
                    principal_id,
                    clean_ws,
                    clean_label,
                    1 if explicit else 0,
                    clean_repo,
                    now_iso if clean_repo is not None else None,
                    context_json,
                    client_info_json,
                    now_iso,
                    now_iso,
                    now_iso,
                    expires_iso,
                    clean_key,
                ),
            )
            self._insert_event(
                conn,
                session_id,
                now_iso,
                "created",
                {"implicit": not bool(explicit)},
            )
            if clean_repo is not None:
                self._insert_event(
                    conn, session_id, now_iso, "repo_bound", {"repo": clean_repo}
                )
            row = self._fetch_row_by_id(conn, session_id)
            snapshot = self._build_snapshot(
                conn, row, now_iso, include_stats=True
            )
            return _TxOutcome(
                result=SessionResult(snapshot=snapshot, idempotent_replay=False),
                expired_ids=expired,
            )

        outcome = store.write(tx)
        result: SessionResult = self._handle_outcome(outcome)
        if not result.idempotent_replay:
            snapshot = result.snapshot
            LOGGER.info(
                "session_created",
                session_id=snapshot.session_id,
                principal_id=principal_id,
                explicit=snapshot.explicit,
                active_repo=snapshot.active_repo,
            )
            if snapshot.active_repo is not None:
                LOGGER.info(
                    "session_repo_bound",
                    session_id=snapshot.session_id,
                    repo=snapshot.active_repo,
                )
        self._maybe_maintain(now_dt)
        return result

    def resume(
        self,
        principal_id: str,
        session_id: str,
        *,
        ttl_seconds: int | None = None,
        now: datetime | None = None,
    ) -> SessionResult:
        store = self._require_store()
        if not isinstance(principal_id, str) or not principal_id.strip():
            raise SessionValidationError("principal_id must be a non-empty string")
        ttl = clamp_ttl_seconds(ttl_seconds, self.config.max_ttl_seconds)
        now_dt = self._resolve_now(now)
        now_iso = _format_ts(now_dt)

        def tx(conn: sqlite3.Connection) -> _TxOutcome:
            if not is_valid_session_id(session_id):
                return _TxOutcome(
                    error=SessionNotFoundError(
                        "session not found",
                        hint='Call batho_session action="start" to create a session.',
                    )
                )
            row = self._fetch_row(conn, session_id, principal_id)
            if row is None:
                return _TxOutcome(
                    error=SessionNotFoundError(
                        "session not found",
                        hint='Call batho_session action="start" to create a session.',
                    )
                )
            if row["state"] == "active" and row["expires_at"] <= now_iso:
                expired = self._expire_due_tx(conn, now_iso, session_id=session_id)
                return _TxOutcome(
                    error=SessionTerminalError(
                        "session is expired",
                        state="expired",
                        hint='Call batho_session action="start" to create a new session.',
                    ),
                    expired_ids=expired,
                )
            if row["state"] != "active":
                state = row["state"]
                return _TxOutcome(
                    error=SessionTerminalError(
                        f"session is {state}",
                        state=state,
                        hint='Call batho_session action="start" to create a new session.',
                    )
                )
            ttl_effective = (
                int(self.config.idle_ttl_seconds) if ttl is None else int(ttl)
            )
            created_dt = _parse_ts(row["created_at"])
            expires_dt = min(
                now_dt + timedelta(seconds=ttl_effective),
                created_dt + timedelta(seconds=int(self.config.max_ttl_seconds)),
            )
            conn.execute(
                "UPDATE sessions SET updated_at = ?, last_seen_at = ?, "
                "expires_at = ?, revision = revision + 1 "
                "WHERE session_id = ? AND state = 'active'",
                (now_iso, now_iso, _format_ts(expires_dt), session_id),
            )
            self._insert_event(conn, session_id, now_iso, "resumed", {})
            updated = self._fetch_row_by_id(conn, session_id)
            snapshot = self._build_snapshot(
                conn, updated, now_iso, include_stats=True
            )
            return _TxOutcome(result=SessionResult(snapshot=snapshot))

        outcome = store.write(tx)
        result: SessionResult = self._handle_outcome(outcome)
        LOGGER.info(
            "session_resumed",
            session_id=result.snapshot.session_id,
            principal_id=principal_id,
        )
        self._maybe_maintain(now_dt)
        return result

    def set_repo(
        self,
        principal_id: str,
        session_id: str | None = None,
        repo: str | None = None,
        *,
        now: datetime | None = None,
    ) -> SessionResult:
        store = self._require_store()
        if not isinstance(principal_id, str) or not principal_id.strip():
            raise SessionValidationError("principal_id must be a non-empty string")
        target_id = self._current_session_id(session_id)
        clean_repo = normalize_repo_name(repo)
        now_dt = self._resolve_now(now)
        now_iso = _format_ts(now_dt)

        def tx(conn: sqlite3.Connection) -> _TxOutcome:
            if not is_valid_session_id(target_id):
                return _TxOutcome(
                    error=SessionNotFoundError(
                        "session not found",
                        hint='Call batho_session action="start" to create a session.',
                    )
                )
            row = self._fetch_row(conn, target_id, principal_id)
            if row is None:
                return _TxOutcome(
                    error=SessionNotFoundError(
                        "session not found",
                        hint='Call batho_session action="start" to create a session.',
                    )
                )
            if row["state"] == "active" and row["expires_at"] <= now_iso:
                expired = self._expire_due_tx(conn, now_iso, session_id=target_id)
                return _TxOutcome(
                    error=SessionTerminalError(
                        "session is expired",
                        state="expired",
                        hint='Call batho_session action="start" to create a new session.',
                    ),
                    expired_ids=expired,
                )
            if row["state"] != "active":
                state = row["state"]
                return _TxOutcome(
                    error=SessionTerminalError(
                        f"session is {state}",
                        state=state,
                        hint='Call batho_session action="start" to create a new session.',
                    )
                )
            if row["active_repo"] == clean_repo:
                snapshot = self._build_snapshot(
                    conn, row, now_iso, include_stats=True
                )
                return _TxOutcome(result=SessionResult(snapshot=snapshot))
            created_dt = _parse_ts(row["created_at"])
            expires_dt = min(
                now_dt + timedelta(seconds=int(self.config.idle_ttl_seconds)),
                created_dt + timedelta(seconds=int(self.config.max_ttl_seconds)),
            )
            conn.execute(
                "UPDATE sessions SET active_repo = ?, active_repo_pinned_at = ?, "
                "updated_at = ?, last_seen_at = ?, expires_at = ?, "
                "revision = revision + 1 "
                "WHERE session_id = ? AND state = 'active'",
                (
                    clean_repo,
                    now_iso if clean_repo is not None else None,
                    now_iso,
                    now_iso,
                    _format_ts(expires_dt),
                    target_id,
                ),
            )
            if clean_repo is not None:
                self._insert_event(
                    conn, target_id, now_iso, "repo_bound", {"repo": clean_repo}
                )
            else:
                self._insert_event(conn, target_id, now_iso, "repo_cleared", {})
            updated = self._fetch_row_by_id(conn, target_id)
            snapshot = self._build_snapshot(
                conn, updated, now_iso, include_stats=True
            )
            return _TxOutcome(result=SessionResult(snapshot=snapshot))

        outcome = store.write(tx)
        result: SessionResult = self._handle_outcome(outcome)
        snapshot = result.snapshot
        if clean_repo is not None:
            LOGGER.info(
                "session_repo_bound",
                session_id=snapshot.session_id,
                repo=clean_repo,
            )
        else:
            LOGGER.info("session_repo_cleared", session_id=snapshot.session_id)
        self._maybe_maintain(now_dt)
        return result

    def end(
        self,
        principal_id: str,
        session_id: str | None = None,
        *,
        reason: str | None = None,
        now: datetime | None = None,
    ) -> SessionResult:
        store = self._require_store()
        if not isinstance(principal_id, str) or not principal_id.strip():
            raise SessionValidationError("principal_id must be a non-empty string")
        target_id = self._current_session_id(session_id)
        clean_reason = validate_reason(reason)
        now_dt = self._resolve_now(now)
        now_iso = _format_ts(now_dt)

        def tx(conn: sqlite3.Connection) -> _TxOutcome:
            if not is_valid_session_id(target_id):
                return _TxOutcome(
                    error=SessionNotFoundError(
                        "session not found",
                        hint='Call batho_session action="start" to create a session.',
                    )
                )
            row = self._fetch_row(conn, target_id, principal_id)
            if row is None:
                return _TxOutcome(
                    error=SessionNotFoundError(
                        "session not found",
                        hint='Call batho_session action="start" to create a session.',
                    )
                )
            if row["state"] == "closed":
                snapshot = self._build_snapshot(
                    conn, row, now_iso, include_stats=True
                )
                return _TxOutcome(
                    result=SessionResult(
                        snapshot=snapshot, already_closed=True
                    )
                )
            if row["state"] == "active" and row["expires_at"] <= now_iso:
                expired = self._expire_due_tx(conn, now_iso, session_id=target_id)
                return _TxOutcome(
                    error=SessionTerminalError(
                        "session is expired",
                        state="expired",
                        hint='Call batho_session action="start" to create a new session.',
                    ),
                    expired_ids=expired,
                )
            if row["state"] != "active":
                state = row["state"]
                return _TxOutcome(
                    error=SessionTerminalError(
                        f"session is {state}",
                        state=state,
                        hint='Call batho_session action="start" to create a new session.',
                    )
                )
            close_reason = clean_reason or "ended"
            conn.execute(
                "UPDATE sessions SET state = 'closed', closed_at = ?, "
                "close_reason = ?, updated_at = ?, last_seen_at = ?, "
                "revision = revision + 1 "
                "WHERE session_id = ? AND state = 'active'",
                (now_iso, close_reason, now_iso, now_iso, target_id),
            )
            self._insert_event(conn, target_id, now_iso, "closed", {})
            updated = self._fetch_row_by_id(conn, target_id)
            snapshot = self._build_snapshot(
                conn, updated, now_iso, include_stats=True
            )
            return _TxOutcome(
                result=SessionResult(snapshot=snapshot, already_closed=False)
            )

        outcome = store.write(tx)
        result: SessionResult = self._handle_outcome(outcome)
        if not result.already_closed:
            LOGGER.info(
                "session_closed",
                session_id=result.snapshot.session_id,
                principal_id=principal_id,
            )
            self._maybe_maintain(now_dt)
        return result

    def snapshot(
        self,
        principal_id: str,
        session_id: str,
        *,
        now: datetime | None = None,
        include_stats: bool = True,
        include_events: int = 0,
        include_context: bool = True,
    ) -> SessionSnapshot:
        store = self._require_store()
        if not isinstance(principal_id, str) or not principal_id.strip():
            raise SessionValidationError("principal_id must be a non-empty string")
        now_iso = _format_ts(self._resolve_now(now))

        def read(conn: sqlite3.Connection) -> SessionSnapshot:
            if not is_valid_session_id(session_id):
                raise SessionNotFoundError(
                    "session not found",
                    hint='Call batho_session action="start" to create a session.',
                )
            row = self._fetch_row(conn, session_id, principal_id)
            if row is None:
                raise SessionNotFoundError(
                    "session not found",
                    hint='Call batho_session action="start" to create a session.',
                )
            return self._build_snapshot(
                conn,
                row,
                now_iso,
                include_stats=include_stats,
                include_events=include_events,
                include_context=include_context,
            )

        return store.read(read)

    def status(
        self,
        principal_id: str,
        session_id: str | None = None,
        *,
        now: datetime | None = None,
        include_stats: bool = True,
        include_events: int = 0,
        include_context: bool = True,
    ) -> SessionSnapshot:
        target_id = self._current_session_id(session_id)
        return self.snapshot(
            principal_id,
            target_id,
            now=now,
            include_stats=include_stats,
            include_events=include_events,
            include_context=include_context,
        )

    def list_sessions(
        self,
        principal_id: str,
        *,
        now: datetime | None = None,
        limit: int = MAX_LIST_SESSIONS,
    ) -> list[SessionSummary]:
        store = self._require_store()
        if not isinstance(principal_id, str) or not principal_id.strip():
            raise SessionValidationError("principal_id must be a non-empty string")
        now_iso = _format_ts(self._resolve_now(now))
        cap = max(1, min(int(limit), MAX_LIST_SESSIONS))

        def read(conn: sqlite3.Connection) -> list[SessionSummary]:
            rows = conn.execute(
                f"SELECT {_SESSION_COLUMNS} FROM sessions WHERE principal_id = ?",
                (principal_id,),
            ).fetchall()
            summaries: list[tuple[float, float, str, SessionSummary]] = []
            for row in rows:
                state = row["state"]
                if state == "active" and row["expires_at"] <= now_iso:
                    state = "expired"
                summary = SessionSummary(
                    session_id=row["session_id"],
                    label=row["label"],
                    state=state,
                    explicit=bool(row["explicit"]),
                    active_repo=row["active_repo"],
                    created_at=row["created_at"],
                    last_seen_at=row["last_seen_at"],
                    expires_at=row["expires_at"],
                    tool_call_count=int(row["tool_call_count"]),
                )
                summaries.append(
                    (
                        -parse_ts_epoch(row["last_seen_at"]),
                        -parse_ts_epoch(row["created_at"]),
                        row["session_id"],
                        summary,
                    )
                )
            summaries.sort(key=lambda item: (item[0], item[1], item[2]))
            return [item[3] for item in summaries[:cap]]

        return store.read(read)

    @staticmethod
    def _normalize_workspace(workspace_root: str | Path | None) -> str | None:
        if workspace_root is None:
            return None
        return str(Path(workspace_root).expanduser().resolve())

    def _latest_active_session(
        self,
        principal_id: str,
        workspace_root: str | Path | None,
        *,
        now: datetime | None = None,
    ) -> SessionSnapshot | None:
        store = self._require_store()
        if not isinstance(principal_id, str) or not principal_id.strip():
            raise SessionValidationError("principal_id must be a non-empty string")
        clean_ws = self._normalize_workspace(workspace_root)
        now_iso = _format_ts(self._resolve_now(now))

        def read(conn: sqlite3.Connection) -> SessionSnapshot | None:
            sql = (
                f"SELECT {_SESSION_COLUMNS} FROM sessions "
                "WHERE principal_id = ? AND state = 'active' AND expires_at > ?"
            )
            params: list[Any] = [principal_id, now_iso]
            if clean_ws is None:
                sql += " AND workspace_root IS NULL"
            else:
                sql += " AND workspace_root = ?"
                params.append(clean_ws)
            rows = conn.execute(sql, params).fetchall()
            candidates: list[tuple[float, int, float, str, sqlite3.Row]] = []
            for row in rows:
                candidates.append(
                    (
                        -parse_ts_epoch(row["last_seen_at"]),
                        -int(bool(row["explicit"])),
                        -parse_ts_epoch(row["created_at"]),
                        row["session_id"],
                        row,
                    )
                )
            if not candidates:
                return None
            candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
            chosen = candidates[0][4]
            return self._build_snapshot(
                conn, chosen, now_iso, include_stats=True
            )

        return store.read(read)

    def latest_active_session(
        self,
        principal_id: str,
        workspace_root: str | Path | None = None,
        *,
        now: datetime | None = None,
    ) -> SessionSnapshot | None:
        """Read-only latest active session for a principal/workspace (no auto-resume write)."""
        return self._latest_active_session(
            principal_id, workspace_root, now=now
        )

    def candidate_resume_session(
        self,
        principal_id: str,
        workspace_root: str | Path | None,
        *,
        now: datetime | None = None,
    ) -> SessionSnapshot | None:
        store = self._require_store()
        if not isinstance(principal_id, str) or not principal_id.strip():
            raise SessionValidationError("principal_id must be a non-empty string")
        if not self.config.auto_resume:
            return None
        return self._latest_active_session(
            principal_id, workspace_root, now=now
        )

    def record_auto_resumed(
        self,
        principal_id: str,
        session_id: str,
        *,
        now: datetime | None = None,
    ) -> SessionResult:
        store = self._require_store()
        if not isinstance(principal_id, str) or not principal_id.strip():
            raise SessionValidationError("principal_id must be a non-empty string")
        now_dt = self._resolve_now(now)
        now_iso = _format_ts(now_dt)

        def tx(conn: sqlite3.Connection) -> _TxOutcome:
            if not is_valid_session_id(session_id):
                return _TxOutcome(
                    error=SessionNotFoundError("session not found")
                )
            row = self._fetch_row(conn, session_id, principal_id)
            if row is None:
                return _TxOutcome(error=SessionNotFoundError("session not found"))
            if row["state"] == "active" and row["expires_at"] <= now_iso:
                expired = self._expire_due_tx(conn, now_iso, session_id=session_id)
                return _TxOutcome(
                    error=SessionTerminalError(
                        "session is expired",
                        state="expired",
                        hint='Call batho_session action="start" to create a new session.',
                    ),
                    expired_ids=expired,
                )
            if row["state"] != "active":
                state = row["state"]
                return _TxOutcome(
                    error=SessionTerminalError(
                        f"session is {state}",
                        state=state,
                        hint='Call batho_session action="start" to create a new session.',
                    )
                )
            created_dt = _parse_ts(row["created_at"])
            expires_dt = min(
                now_dt + timedelta(seconds=int(self.config.idle_ttl_seconds)),
                created_dt + timedelta(seconds=int(self.config.max_ttl_seconds)),
            )
            conn.execute(
                "UPDATE sessions SET updated_at = ?, last_seen_at = ?, "
                "expires_at = ?, revision = revision + 1 "
                "WHERE session_id = ? AND state = 'active'",
                (now_iso, now_iso, _format_ts(expires_dt), session_id),
            )
            self._insert_event(conn, session_id, now_iso, "auto_resumed", {})
            updated = self._fetch_row_by_id(conn, session_id)
            snapshot = self._build_snapshot(
                conn, updated, now_iso, include_stats=True
            )
            return _TxOutcome(result=SessionResult(snapshot=snapshot))

        outcome = store.write(tx)
        result: SessionResult = self._handle_outcome(outcome)
        LOGGER.info(
            "session_auto_resumed",
            session_id=result.snapshot.session_id,
            principal_id=principal_id,
        )
        self._maybe_maintain(now_dt)
        return result

    def record_tool_call(
        self,
        principal_id: str,
        session_id: str,
        tool_name: str,
        *,
        duration_ms: int = 0,
        is_error: bool = False,
        args_hash: str | None = None,
        args: Any | None = None,
        artifact_generation: int | None = None,
        resolved_via: str | None = None,
        result_meta: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> SessionSnapshot:
        """Record one tool call.

        ``artifact_generation`` is the integer manifest generation; numeric
        strings are normalized to int and non-integer values are dropped with
        a warning rather than silently nulling session observation.
        """
        try:
            return self._record_tool_call_impl(
                principal_id,
                session_id,
                tool_name,
                duration_ms=duration_ms,
                is_error=is_error,
                args_hash=args_hash,
                args=args,
                artifact_generation=artifact_generation,
                resolved_via=resolved_via,
                result_meta=result_meta,
                now=now,
            )
        except SessionError as exc:
            LOGGER.warning(
                "session_record_failed",
                session_id=session_id if isinstance(session_id, str) else None,
                tool=tool_name if isinstance(tool_name, str) else None,
                error_type=exc.error_type,
                reason=exc.message,
            )
            raise

    def _record_tool_call_impl(
        self,
        principal_id: str,
        session_id: str,
        tool_name: str,
        *,
        duration_ms: int = 0,
        is_error: bool = False,
        args_hash: str | None = None,
        args: Any | None = None,
        artifact_generation: int | None = None,
        resolved_via: str | None = None,
        result_meta: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> SessionSnapshot:
        store = self._require_store()
        if not isinstance(principal_id, str) or not principal_id.strip():
            raise SessionValidationError("principal_id must be a non-empty string")
        if not isinstance(tool_name, str) or not tool_name.strip():
            raise SessionValidationError("tool_name must be a non-empty string")
        if isinstance(duration_ms, bool) or not isinstance(duration_ms, int):
            raise SessionValidationError("duration_ms must be an integer")
        clean_duration = max(0, int(duration_ms))
        if args_hash is None and args is not None:
            args_hash = compute_args_hash(args)
        clean_hash: str | None = None
        if args_hash is not None:
            text = str(args_hash)
            if len(text) > 64:
                text = _sha256_hex(text)[:16]
            clean_hash = text
        raw_generation: Any = artifact_generation
        if raw_generation is None and isinstance(result_meta, dict):
            raw_generation = result_meta.get("artifact_generation")
        if resolved_via is None and isinstance(result_meta, dict):
            candidate_via = result_meta.get("resolved_via")
            if isinstance(candidate_via, str):
                resolved_via = candidate_via
        clean_generation: int | None = None
        if raw_generation is not None and not isinstance(raw_generation, bool):
            if isinstance(raw_generation, int):
                clean_generation = raw_generation
            elif isinstance(raw_generation, str):
                text = raw_generation.strip()
                if text and (text.isdigit() or (text.startswith("-") and text[1:].isdigit())):
                    clean_generation = int(text)
        if raw_generation is not None and clean_generation is None:
            LOGGER.warning(
                "session_artifact_generation_dropped",
                tool=tool_name,
                value_type=type(raw_generation).__name__,
            )
        clean_via: str | None = None
        if resolved_via is not None:
            clean_via = str(resolved_via).strip()[:64] or None
        now_dt = self._resolve_now(now)
        now_iso = _format_ts(now_dt)

        def tx(conn: sqlite3.Connection) -> _TxOutcome:
            if not is_valid_session_id(session_id):
                return _TxOutcome(error=SessionNotFoundError("session not found"))
            row = self._fetch_row(conn, session_id, principal_id)
            if row is None:
                return _TxOutcome(error=SessionNotFoundError("session not found"))
            if row["state"] == "active" and row["expires_at"] <= now_iso:
                expired = self._expire_due_tx(conn, now_iso, session_id=session_id)
                return _TxOutcome(
                    error=SessionTerminalError(
                        "session is expired", state="expired"
                    ),
                    expired_ids=expired,
                )
            if row["state"] != "active":
                return _TxOutcome(
                    error=SessionTerminalError(
                        f"session is {row['state']}", state=row["state"]
                    )
                )
            if self.config.track_stats:
                conn.execute(
                    "INSERT INTO session_tool_stats "
                    "(session_id, tool_name, count, error_count, total_duration_ms, last_called_at) "
                    "VALUES (?, ?, 1, ?, ?, ?) "
                    "ON CONFLICT(session_id, tool_name) DO UPDATE SET "
                    "count = count + 1, "
                    "error_count = error_count + excluded.error_count, "
                    "total_duration_ms = total_duration_ms + excluded.total_duration_ms, "
                    "last_called_at = excluded.last_called_at",
                    (
                        session_id,
                        tool_name,
                        1 if is_error else 0,
                        clean_duration,
                        now_iso,
                    ),
                )
            last_seen_dt = _parse_ts(row["last_seen_at"])
            slide = (
                now_dt - last_seen_dt
            ).total_seconds() >= TTL_SLIDE_THROTTLE_SECONDS
            if slide:
                created_dt = _parse_ts(row["created_at"])
                expires_dt = min(
                    now_dt + timedelta(seconds=int(self.config.idle_ttl_seconds)),
                    created_dt + timedelta(seconds=int(self.config.max_ttl_seconds)),
                )
                new_last_seen = now_iso
                new_expires = _format_ts(expires_dt)
            else:
                new_last_seen = row["last_seen_at"]
                new_expires = row["expires_at"]
            new_generation = (
                clean_generation
                if clean_generation is not None
                else row["observed_artifact_generation"]
            )
            new_via = (
                clean_via
                if clean_via is not None
                else row["observed_resolved_via"]
            )
            observed_changed = (
                new_generation != row["observed_artifact_generation"]
                or new_via != row["observed_resolved_via"]
            )
            if self.config.track_stats:
                conn.execute(
                    "UPDATE sessions SET updated_at = ?, last_seen_at = ?, "
                    "expires_at = ?, tool_call_count = tool_call_count + 1, "
                    "revision = revision + 1, observed_artifact_generation = ?, "
                    "observed_resolved_via = ? WHERE session_id = ?",
                    (
                        now_iso,
                        new_last_seen,
                        new_expires,
                        new_generation,
                        new_via,
                        session_id,
                    ),
                )
                self._insert_event(
                    conn,
                    session_id,
                    now_iso,
                    "tool_called",
                    {
                        "tool": tool_name,
                        "duration_ms": clean_duration,
                        "is_error": bool(is_error),
                        "args_hash": clean_hash,
                    },
                )
            elif slide or observed_changed:
                conn.execute(
                    "UPDATE sessions SET updated_at = ?, last_seen_at = ?, "
                    "expires_at = ?, revision = revision + 1, "
                    "observed_artifact_generation = ?, "
                    "observed_resolved_via = ? WHERE session_id = ?",
                    (
                        now_iso,
                        new_last_seen,
                        new_expires,
                        new_generation,
                        new_via,
                        session_id,
                    ),
                )
            updated = self._fetch_row_by_id(conn, session_id)
            snapshot = self._build_snapshot(
                conn, updated, now_iso, include_stats=True
            )
            return _TxOutcome(result=snapshot)

        outcome = store.write(tx)
        snapshot: SessionSnapshot = self._handle_outcome(outcome)
        self._maybe_maintain(now_dt)
        return snapshot

    def _sweep_tx(
        self,
        conn: sqlite3.Connection,
        now_dt: datetime,
        *,
        principal_id: str | None,
    ) -> _TxOutcome:
        now_iso = _format_ts(now_dt)
        expired = self._expire_due_tx(conn, now_iso, principal_id=principal_id)
        cutoff_sessions = _format_ts(
            now_dt - timedelta(days=int(self.config.retention_days))
        )
        sql = (
            "SELECT session_id FROM sessions "
            "WHERE state IN ('closed', 'expired') "
            "AND COALESCE(closed_at, updated_at, last_seen_at) < ?"
        )
        params: list[Any] = [cutoff_sessions]
        if principal_id is not None:
            sql += " AND principal_id = ?"
            params.append(principal_id)
        session_rows = conn.execute(sql, params).fetchall()
        pruned_ids: list[str] = []
        pruned_events = 0
        for row in session_rows:
            sid = row["session_id"]
            count = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM session_events WHERE session_id = ?",
                    (sid,),
                ).fetchone()["c"]
            )
            conn.execute("DELETE FROM sessions WHERE session_id = ?", (sid,))
            pruned_ids.append(sid)
            pruned_events += count
        cutoff_events = _format_ts(
            now_dt - timedelta(days=int(self.config.event_retention_days))
        )
        cursor = conn.execute(
            "DELETE FROM session_events WHERE ts < ?", (cutoff_events,)
        )
        if cursor.rowcount and cursor.rowcount > 0:
            pruned_events += int(cursor.rowcount)
        return _TxOutcome(
            result=SweepResult(
                expired=len(expired),
                pruned_sessions=len(pruned_ids),
                pruned_events=pruned_events,
                expired_ids=expired,
                pruned_session_ids=tuple(pruned_ids),
            ),
            expired_ids=expired,
            pruned_ids=tuple(pruned_ids),
            pruned_events=pruned_events,
        )

    def sweep(
        self,
        now: datetime | None = None,
        *,
        principal_id: str | None = None,
    ) -> SweepResult:
        store = self._require_store()
        now_dt = self._resolve_now(now)
        outcome = store.write(
            lambda conn: self._sweep_tx(conn, now_dt, principal_id=principal_id)
        )
        result: SweepResult = self._handle_outcome(outcome)
        with self._maintenance_lock:
            self._last_maintenance_at = now_dt
        return result
