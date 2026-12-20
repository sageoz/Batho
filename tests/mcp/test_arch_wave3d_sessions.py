"""Wave 3D session controls regression tests (ARCH-MCP-018/020..026)."""

from __future__ import annotations

import os
import sqlite3
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from batho.core.config.models import McpSessionsConfig
from batho.mcp import session_tools as session_tools_module
from batho.mcp import sessions as sessions_module
from batho.mcp.errors import EXTERNAL_ERROR
from batho.mcp.sessions import (
    SCHEMA_VERSION,
    SessionBindingStore,
    SessionLimitError,
    SessionService,
    SessionStore,
    SessionStoreError,
    local_principal,
    set_session_context,
    reset_session_context,
)

BASE = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
PRINCIPAL = local_principal()


def _service(
    tmp_path: Path,
    *,
    clock: list[datetime] | None = None,
    store_path: str | Path | None = None,
    **config_kwargs: Any,
) -> SessionService:
    db_path = store_path or (tmp_path / "mcp-sessions.db")
    cfg_kwargs: dict[str, Any] = {"store_path": str(db_path)}
    cfg_kwargs.update(config_kwargs)
    clock_box = clock if clock is not None else [BASE]
    return SessionService(
        config=McpSessionsConfig(**cfg_kwargs),
        root=tmp_path,
        clock=lambda: clock_box[0],
    )


def _query(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def test_arch_mcp_018_session_bindings_table_removed_and_v1_migrates(tmp_path: Path):
    db_path = tmp_path / "fresh.db"
    store = SessionStore(db_path, config=McpSessionsConfig())
    assert store.available is True
    assert SCHEMA_VERSION == 2
    assert store.schema_version == 2
    assert _query(db_path, "PRAGMA user_version")[0][0] == 2
    tables = {
        row[0]
        for row in _query(db_path, "SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert "session_bindings" not in tables

    legacy_path = tmp_path / "legacy-v1.db"
    conn = sqlite3.connect(str(legacy_path))
    try:
        conn.executescript(
            """
            CREATE TABLE sessions (
              session_id TEXT PRIMARY KEY,
              principal_id TEXT NOT NULL
            );
            CREATE TABLE session_bindings (
              principal_id TEXT NOT NULL,
              transport TEXT NOT NULL,
              transport_session_id TEXT NOT NULL,
              session_id TEXT NOT NULL,
              bound_at TEXT NOT NULL,
              PRIMARY KEY (principal_id, transport, transport_session_id)
            );
            INSERT INTO sessions (session_id, principal_id)
              VALUES ('ses_legacy', 'local:test');
            PRAGMA user_version = 1;
            """
        )
    finally:
        conn.close()

    migrated = SessionStore(legacy_path, config=McpSessionsConfig())
    assert migrated.available is True
    assert migrated.schema_version == 2
    assert _query(legacy_path, "PRAGMA user_version")[0][0] == 2
    migrated_tables = {
        row[0]
        for row in _query(
            legacy_path, "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    assert "session_bindings" not in migrated_tables
    assert "sessions" in migrated_tables
    assert _query(legacy_path, "SELECT COUNT(*) FROM sessions")[0][0] == 1


def test_arch_mcp_020_track_stats_false_keeps_session_alive_and_slides_ttl(
    tmp_path: Path,
):
    clock = [BASE]
    service = _service(
        tmp_path,
        clock=clock,
        track_stats=False,
        idle_ttl_seconds=60,
        max_ttl_seconds=3600,
    )
    started = service.start(PRINCIPAL, label="keepalive")
    sid = started.snapshot.session_id
    assert started.snapshot.expires_at == "2026-12-18T12:01:00.000000Z"

    clock[0] = BASE + timedelta(seconds=40)
    first = service.record_tool_call(PRINCIPAL, sid, "graph_overview")
    assert first.expires_at == "2026-12-18T12:01:40.000000Z"
    assert first.last_seen_at == "2026-12-18T12:00:40.000000Z"
    assert first.stats.tool_calls == 0
    assert first.revision == started.snapshot.revision + 1

    clock[0] = BASE + timedelta(seconds=70)
    second = service.record_tool_call(PRINCIPAL, sid, "batho_status")
    assert second.state == "active"
    assert second.expires_at == "2026-12-18T12:02:10.000000Z"

    db_path = tmp_path / "mcp-sessions.db"
    assert _query(db_path, "SELECT COUNT(*) FROM session_tool_stats")[0][0] == 0
    events = [
        row[0]
        for row in _query(
            db_path,
            "SELECT event FROM session_events WHERE session_id = ? ORDER BY event_id",
            (sid,),
        )
    ]
    assert "tool_called" not in events


def test_arch_mcp_021_quota_counts_active_only_and_keeps_retained_history(
    tmp_path: Path,
):
    clock = [BASE]
    service = _service(
        tmp_path,
        clock=clock,
        max_active_sessions=2,
        retention_days=30,
    )
    first = service.start(PRINCIPAL, label="one").snapshot.session_id
    second = service.start(PRINCIPAL, label="two").snapshot.session_id
    with pytest.raises(SessionLimitError):
        service.start(PRINCIPAL, label="three")

    service.end(PRINCIPAL, first, reason="done")
    clock[0] = BASE + timedelta(seconds=5)
    third = service.start(PRINCIPAL, label="three").snapshot.session_id

    listed = {s.session_id: s for s in service.list_sessions(PRINCIPAL)}
    assert set(listed) == {first, second, third}
    assert listed[first].state == "closed"
    assert listed[second].state == "active"
    assert listed[third].state == "active"

    with pytest.raises(SessionLimitError):
        service.start(PRINCIPAL, label="four")
    # Refusal must not delete retained closed history either.
    assert {s.session_id for s in service.list_sessions(PRINCIPAL)} == {
        first,
        second,
        third,
    }

    # Retention sweep is the only path that removes closed sessions.
    clock[0] = BASE + timedelta(days=31)
    swept = service.sweep(clock[0])
    assert first in swept.pruned_session_ids


def test_arch_mcp_022_existing_dir_mode_preserved_created_dirs_private(tmp_path: Path):
    if os.name != "posix":
        pytest.skip("posix permissions test")
    existing = tmp_path / "shared"
    existing.mkdir()
    os.chmod(existing, 0o755)
    db_path = existing / "mcp-sessions.db"

    SessionStore(db_path, config=McpSessionsConfig())
    assert stat.S_IMODE(existing.stat().st_mode) == 0o755
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600

    nested_db = existing / "nested" / "private" / "nested-sessions.db"
    SessionStore(nested_db, config=McpSessionsConfig())
    assert stat.S_IMODE(existing.stat().st_mode) == 0o755
    assert stat.S_IMODE(nested_db.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(nested_db.parent.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(nested_db.stat().st_mode) == 0o600


def test_arch_mcp_023_store_read_write_wrap_unexpected_exceptions(tmp_path: Path):
    store = SessionStore(
        tmp_path / "mcp-sessions.db", config=McpSessionsConfig()
    )

    def boom(_conn: sqlite3.Connection) -> Any:
        raise RuntimeError("unexpected tx failure")

    with pytest.raises(SessionStoreError) as read_exc:
        store.read(boom)
    assert read_exc.value.error_type == EXTERNAL_ERROR
    assert "unexpected tx failure" in read_exc.value.message
    assert read_exc.value.hint

    with pytest.raises(SessionStoreError) as write_exc:
        store.write(boom)
    assert write_exc.value.error_type == EXTERNAL_ERROR
    assert "unexpected tx failure" in write_exc.value.message
    assert write_exc.value.hint


def test_arch_mcp_024_retryable_matches_store_error_classification(tmp_path: Path):
    busy = SessionStoreError(
        "session store write failed: database is locked",
        hint="Session store busy; retry shortly. Existing tools continue to work.",
    )
    result = session_tools_module._session_error_result(busy)
    assert result.is_error is True
    assert result.structured_content["error_type"] == EXTERNAL_ERROR
    assert result.structured_content["retryable"] is True

    validation = sessions_module.SessionValidationError("bad input")
    validation_result = session_tools_module._session_error_result(validation)
    assert validation_result.structured_content["retryable"] is False


def test_arch_mcp_025_timestamp_parser_and_state_model_deduplicated():
    assert not hasattr(sessions_module, "SessionState")
    assert hasattr(sessions_module, "parse_ts_epoch")
    assert session_tools_module.parse_ts_epoch is sessions_module.parse_ts_epoch
    sample = "2026-12-18T12:00:00.123456Z"
    assert sessions_module.parse_ts_epoch(sample) == BASE.timestamp() + 0.123456
    assert session_tools_module.parse_ts_epoch(sample) == sessions_module.parse_ts_epoch(
        sample
    )


def test_arch_mcp_026_resource_payload_handles_duck_service_without_root():
    class DuckService:
        config = McpSessionsConfig(store_path="/tmp/duck-sessions.db")
        enabled = True
        available = True
        schema_version = 2
        store_path = Path("/tmp/duck-sessions.db")

        def store_status(self) -> dict[str, Any]:
            return {"disabled_reason": None, "schema_version": 2}

        def latest_active_session(self, principal_id: str, workspace_root: Any = None):
            return None

    token = set_session_context(
        {
            "principal_id": PRINCIPAL,
            "transport": "stdio",
            "transport_session_id": "t0",
        }
    )
    try:
        payload = session_tools_module.build_session_resource_payload(
            DuckService(),
            bindings=SessionBindingStore(),
        )
    finally:
        reset_session_context(token)
    assert payload["ok"] is False
    assert payload["status"] == "no_current_session"


def test_arch_mcp_026_resource_auto_resume_is_read_only(tmp_path: Path):
    service = _service(tmp_path, auto_resume=True)
    started = service.start(PRINCIPAL, label="resume-me")
    sid = started.snapshot.session_id
    bindings = SessionBindingStore()
    token = set_session_context(
        {
            "principal_id": PRINCIPAL,
            "transport": "stdio",
            "transport_session_id": "t1",
        }
    )
    try:
        first = session_tools_module.build_session_resource_payload(
            service, bindings=bindings
        )
        second = session_tools_module.build_session_resource_payload(
            service, bindings=bindings
        )
    finally:
        reset_session_context(token)
    assert first["ok"] is True
    assert first["session"]["session_id"] == sid
    assert second["session"]["session_id"] == sid
    assert bindings.get((PRINCIPAL, "stdio:t1")) is None
    assert bindings.is_initialized((PRINCIPAL, "stdio:t1")) is False
