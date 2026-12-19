"""tests/mcp/test_session_store.py — ST-3 store/service tests for task-48."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from batho.core.config.loader import get_config_with_root
from batho.core.config.models import Config, McpConfig, McpLimitsConfig, McpSessionsConfig
from batho.mcp.sessions import (
    MAX_LIST_SESSIONS,
    SCHEMA_VERSION,
    SessionConfigError,
    SessionLimitError,
    SessionNotFoundError,
    SessionResult,
    SessionService,
    SessionSnapshot,
    SessionStore,
    SessionStoreError,
    SessionTerminalError,
    SessionValidationError,
    clamp_ttl_seconds,
    compute_args_hash,
    derive_principal,
    generate_session_id,
    get_session_context,
    is_valid_session_id,
    local_principal,
    reset_session_context,
    resolve_store_path,
    sanitize_label,
    set_session_context,
    token_principal,
    validate_context,
    validate_idempotency_key,
    validate_session_id,
)

BASE = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
PRINCIPAL = "local:0123456789abcdef"
OTHER_PRINCIPAL = "local:fedcba9876543210"


def _make_service(
    tmp_path: Path,
    *,
    clock: list[datetime] | None = None,
    **config_kwargs,
) -> SessionService:
    db_path = tmp_path / "mcp-sessions.db"
    cfg_kwargs = {"store_path": str(db_path)}
    cfg_kwargs.update(config_kwargs)
    config = McpSessionsConfig(**cfg_kwargs)
    clock_box = clock if clock is not None else [BASE]
    service = SessionService(
        config=config,
        root=tmp_path,
        clock=lambda: clock_box[0],
    )
    service._clock_box = clock_box  # type: ignore[attr-defined]
    return service


def _query(db_path: Path, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def test_schema_creation_migration_double_open_and_pragmas(tmp_path: Path):
    db_path = tmp_path / "nested" / "store" / "mcp-sessions.db"
    store = SessionStore(db_path, config=McpSessionsConfig())

    assert store.available is True
    assert store.schema_version == SCHEMA_VERSION == 1
    rows = _query(db_path, "PRAGMA user_version")
    assert rows[0][0] == 1
    tables = {
        row[0]
        for row in _query(
            db_path, "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    assert {
        "sessions",
        "session_tool_stats",
        "session_events",
        "session_bindings",
    } <= tables
    indexes = {
        row[0]
        for row in _query(
            db_path, "SELECT name FROM sqlite_master WHERE type = 'index'"
        )
    }
    assert {
        "idx_sessions_idem",
        "idx_sessions_principal_state",
        "idx_sessions_ws",
        "idx_session_events_sid_ts",
    } <= indexes
    assert _query(db_path, "PRAGMA journal_mode")[0][0].lower() == "wal"
    with store.connect() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1

    service = SessionService(store, clock=lambda: BASE)
    created = service.start(PRINCIPAL, label="first")
    sid = created.snapshot.session_id

    reopened = SessionStore(db_path, config=McpSessionsConfig())
    assert reopened.available is True
    assert reopened.schema_version == 1
    assert _query(db_path, "PRAGMA user_version")[0][0] == 1
    service2 = SessionService(reopened, clock=lambda: BASE)
    snap = service2.snapshot(PRINCIPAL, sid)
    assert snap.session_id == sid
    assert snap.label == "first"


def test_busy_timeout_from_config(tmp_path: Path):
    db_path = tmp_path / "mcp-sessions.db"
    store = SessionStore(db_path, config=McpSessionsConfig(busy_timeout_ms=2345))
    with store.connect() as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 2345


def test_unsupported_future_schema_degrades_without_crash(tmp_path: Path):
    db_path = tmp_path / "mcp-sessions.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA user_version = 99")
    conn.close()

    store = SessionStore(db_path, config=McpSessionsConfig())
    assert store.available is False
    assert store.schema_version == 99
    assert "99" in (store.disabled_reason or "")
    assert _query(db_path, "PRAGMA user_version")[0][0] == 99

    service = SessionService(store, clock=lambda: BASE)
    assert service.available is False
    with pytest.raises(SessionStoreError) as exc:
        service.start(PRINCIPAL)
    assert exc.value.error_type == "external_error"


def test_store_permissions_best_effort(tmp_path: Path):
    if os.name != "posix":
        pytest.skip("posix permissions test")
    db_path = tmp_path / "private" / "dir" / "mcp-sessions.db"
    SessionStore(db_path, config=McpSessionsConfig())

    assert stat.S_IMODE(db_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600


def test_corrupt_db_quarantined_and_fresh_created(tmp_path: Path):
    db_path = tmp_path / "mcp-sessions.db"
    db_path.write_bytes(b"this is definitely not a sqlite database" * 64)

    store = SessionStore(db_path, config=McpSessionsConfig())
    assert store.available is True
    assert store.schema_version == 1
    assert _query(db_path, "PRAGMA user_version")[0][0] == 1
    quarantined = list(tmp_path.glob("mcp-sessions.db.corrupt-*"))
    assert len(quarantined) == 1
    assert quarantined[0].read_bytes().startswith(b"this is definitely not")

    service = SessionService(store, clock=lambda: BASE)
    result = service.start(PRINCIPAL)
    assert result.snapshot.state == "active"


def test_store_unavailable_path_degrades_to_external_error(tmp_path: Path):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("file", encoding="utf-8")
    store = SessionStore(blocker / "mcp-sessions.db", config=McpSessionsConfig())
    assert store.available is False
    assert store.disabled_reason
    service = SessionService(store, clock=lambda: BASE)
    with pytest.raises(SessionStoreError) as exc:
        service.start(PRINCIPAL)
    assert exc.value.error_type == "external_error"


def test_disabled_sessions_service_is_unavailable(tmp_path: Path):
    db_path = tmp_path / "mcp-sessions.db"
    service = SessionService(
        config=McpSessionsConfig(enabled=False, store_path=str(db_path)),
        root=tmp_path,
        clock=lambda: BASE,
    )
    assert service.enabled is False
    assert service.available is False
    assert service.store_status()["disabled_reason"] == "sessions_disabled"
    assert not db_path.exists()
    with pytest.raises(SessionStoreError):
        service.start(PRINCIPAL)


def test_concurrent_threads_record_without_lost_counters(tmp_path: Path):
    service = _make_service(tmp_path)
    started = service.start(PRINCIPAL)
    sid = started.snapshot.session_id
    threads_count = 5
    calls_per_thread = 8
    barrier = threading.Barrier(threads_count)
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        try:
            barrier.wait(timeout=10)
            tool = "alpha" if index % 2 == 0 else "zeta"
            for i in range(calls_per_thread):
                service.record_tool_call(
                    PRINCIPAL,
                    sid,
                    tool,
                    duration_ms=5,
                    is_error=(i == 0 and index == 0),
                    args_hash=f"hash-{index}-{i}",
                )
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(idx,)) for idx in range(threads_count)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    snap = service.snapshot(PRINCIPAL, sid, include_events=100)
    total = threads_count * calls_per_thread
    assert snap.tool_call_count == total
    assert snap.stats.tool_calls == total
    assert snap.stats.errors == 1
    assert list(snap.stats.by_tool) == ["alpha", "zeta"]
    assert sum(s.count for s in snap.stats.by_tool.values()) == total
    assert sum(s.total_duration_ms for s in snap.stats.by_tool.values()) == total * 5
    assert len(snap.events) == 1 + total


def test_concurrent_subprocess_record_without_lost_counters(tmp_path: Path):
    service = _make_service(tmp_path)
    started = service.start(PRINCIPAL, workspace_root=tmp_path)
    sid = started.snapshot.session_id
    db_path = tmp_path / "mcp-sessions.db"
    repo_root = Path(__file__).resolve().parents[2]
    code = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[4])\n"
        "from batho.mcp.sessions import SessionService, SessionStore\n"
        "store = SessionStore(sys.argv[1])\n"
        "svc = SessionService(store)\n"
        "svc.record_tool_call(sys.argv[2], sys.argv[3], 'sub_tool', duration_ms=11)\n"
        "print('ok')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, str(db_path), PRINCIPAL, sid, str(repo_root)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"

    service.record_tool_call(PRINCIPAL, sid, "main_tool", duration_ms=3)
    snap = service.snapshot(PRINCIPAL, sid)
    assert snap.tool_call_count == 2
    assert set(snap.stats.by_tool) == {"main_tool", "sub_tool"}


def test_expired_flip_retention_event_prune_and_cascade(tmp_path: Path):
    clock = [BASE]
    service = _make_service(
        tmp_path,
        clock=clock,
        idle_ttl_seconds=100,
        max_ttl_seconds=1000,
        retention_days=10,
        event_retention_days=1,
    )
    db_path = tmp_path / "mcp-sessions.db"
    started = service.start(PRINCIPAL)
    sid = started.snapshot.session_id
    service.record_tool_call(PRINCIPAL, sid, "tool", duration_ms=1)
    service.end(PRINCIPAL, sid)
    with service.store.connect() as conn:
        conn.execute(
            "INSERT INTO session_bindings "
            "(principal_id, transport, transport_session_id, session_id, bound_at) "
            "VALUES (?, 'http', 'conn-1', ?, ?)",
            (PRINCIPAL, sid, "2026-12-18T12:00:00.000000Z"),
        )
    assert _query(db_path, "SELECT COUNT(*) FROM session_tool_stats")[0][0] == 1
    assert _query(db_path, "SELECT COUNT(*) FROM session_events")[0][0] >= 2

    clock[0] = BASE + timedelta(days=11)
    swept = service.sweep(clock[0])
    assert swept.pruned_sessions == 1
    assert sid in swept.pruned_session_ids
    assert _query(db_path, "SELECT COUNT(*) FROM sessions")[0][0] == 0
    assert _query(db_path, "SELECT COUNT(*) FROM session_tool_stats")[0][0] == 0
    assert _query(db_path, "SELECT COUNT(*) FROM session_events")[0][0] == 0
    assert _query(db_path, "SELECT COUNT(*) FROM session_bindings")[0][0] == 0

    clock[0] = BASE
    second = service.start(PRINCIPAL)
    sid2 = second.snapshot.session_id
    service.record_tool_call(PRINCIPAL, sid2, "tool", duration_ms=1)
    clock[0] = BASE + timedelta(days=2)
    swept2 = service.sweep(clock[0])
    assert swept2.expired == 1
    assert sid2 in swept2.expired_ids
    assert swept2.pruned_sessions == 0
    rows = _query(db_path, "SELECT state FROM sessions WHERE session_id = ?", (sid2,))
    assert rows[0]["state"] == "expired"
    remaining_events = _query(
        db_path, "SELECT event FROM session_events ORDER BY event_id"
    )
    assert [row["event"] for row in remaining_events] == ["expired"]
    assert _query(db_path, "SELECT COUNT(*) FROM sessions")[0][0] == 1


def test_expired_session_flips_on_operation_and_is_terminal(tmp_path: Path):
    clock = [BASE]
    service = _make_service(
        tmp_path,
        clock=clock,
        idle_ttl_seconds=100,
        max_ttl_seconds=1000,
    )
    db_path = tmp_path / "mcp-sessions.db"
    sid = service.start(PRINCIPAL, ttl_seconds=60).snapshot.session_id
    clock[0] = BASE + timedelta(seconds=61)

    snap = service.snapshot(PRINCIPAL, sid)
    assert snap.state == "expired"
    with pytest.raises(SessionTerminalError) as exc:
        service.resume(PRINCIPAL, sid)
    assert exc.value.state == "expired"
    assert exc.value.error_type == "client_error"
    rows = _query(db_path, "SELECT state, closed_at, close_reason FROM sessions WHERE session_id = ?", (sid,))
    assert rows[0]["state"] == "expired"
    assert rows[0]["closed_at"] is not None
    assert rows[0]["close_reason"] == "expired"
    assert _query(
        db_path,
        "SELECT COUNT(*) FROM session_events WHERE session_id = ? AND event = 'expired'",
        (sid,),
    )[0][0] == 1
    with pytest.raises(SessionTerminalError):
        service.end(PRINCIPAL, sid)
    with pytest.raises(SessionTerminalError):
        service.set_repo(PRINCIPAL, sid, "batho")


def test_lifecycle_start_resume_set_repo_end(tmp_path: Path):
    clock = [BASE]
    service = _make_service(tmp_path, clock=clock)
    started = service.start(
        PRINCIPAL,
        workspace_root=tmp_path,
        label="  refine-3  ",
        active_repo="batho",
        context={"goal": "fix", "nested": {"depth": 2}},
        client_info={"name": "agent", "version": "1.0"},
    )
    assert started.idempotent_replay is False
    assert started.already_closed is False
    snap = started.snapshot
    sid = snap.session_id
    assert is_valid_session_id(sid)
    assert snap.state == "active"
    assert snap.explicit is True
    assert snap.label == "refine-3"
    assert snap.workspace_root == str(tmp_path.resolve())
    assert snap.active_repo == "batho"
    assert snap.active_repo_pinned_at == snap.created_at
    assert snap.context == {"goal": "fix", "nested": {"depth": 2}}
    assert snap.client_info == {"name": "agent", "version": "1.0"}
    assert snap.revision == 1
    assert snap.stats.tool_calls == 0
    assert snap.stats.by_tool == {}

    events = service.snapshot(PRINCIPAL, sid, include_events=10).events
    assert [e.event for e in events] == ["created", "repo_bound"]
    assert events[0].payload == {"implicit": False}
    assert events[1].payload == {"repo": "batho"}

    clock[0] = BASE + timedelta(seconds=5)
    resumed = service.resume(PRINCIPAL, sid, ttl_seconds=120)
    assert resumed.idempotent_replay is False
    assert resumed.snapshot.revision == 2
    assert resumed.snapshot.last_seen_at > snap.last_seen_at

    clock[0] = BASE + timedelta(seconds=10)
    same_repo = service.set_repo(PRINCIPAL, sid, "batho")
    assert same_repo.snapshot.revision == resumed.snapshot.revision
    assert same_repo.snapshot.active_repo == "batho"

    changed = service.set_repo(PRINCIPAL, sid, "other-repo")
    assert changed.snapshot.revision == resumed.snapshot.revision + 1
    assert changed.snapshot.active_repo == "other-repo"

    cleared = service.set_repo(PRINCIPAL, sid, None)
    assert cleared.snapshot.active_repo is None
    assert cleared.snapshot.active_repo_pinned_at is None
    assert cleared.snapshot.revision == changed.snapshot.revision + 1

    event_names = [e.event for e in service.snapshot(PRINCIPAL, sid, include_events=20).events]
    assert event_names == [
        "created",
        "repo_bound",
        "resumed",
        "repo_bound",
        "repo_cleared",
    ]

    closed = service.end(PRINCIPAL, sid, reason="done")
    assert closed.already_closed is False
    assert closed.snapshot.state == "closed"
    assert closed.snapshot.close_reason == "done"
    assert closed.snapshot.closed_at is not None
    assert closed.snapshot.revision == cleared.snapshot.revision + 1

    clock[0] = BASE + timedelta(seconds=20)
    again = service.end(PRINCIPAL, sid)
    assert again.already_closed is True
    assert again.snapshot.state == "closed"
    assert again.snapshot.revision == closed.snapshot.revision
    assert again.snapshot.closed_at == closed.snapshot.closed_at

    with pytest.raises(SessionTerminalError) as exc:
        service.resume(PRINCIPAL, sid)
    assert exc.value.state == "closed"
    with pytest.raises(SessionTerminalError):
        service.set_repo(PRINCIPAL, sid, "x")
    with pytest.raises(SessionTerminalError):
        service.resume(PRINCIPAL, sid)


def test_idempotency_key_replay_and_validation(tmp_path: Path):
    clock = [BASE]
    service = _make_service(tmp_path, clock=clock)
    first = service.start(PRINCIPAL, label="one", idempotency_key="key-1")
    clock[0] = BASE + timedelta(seconds=5)
    replay = service.start(
        PRINCIPAL,
        label="two",
        context={"different": True},
        idempotency_key="key-1",
    )
    assert replay.idempotent_replay is True
    assert replay.snapshot.session_id == first.snapshot.session_id
    assert replay.snapshot.label == "one"
    assert replay.snapshot.context == {}
    assert replay.snapshot.revision == first.snapshot.revision

    other_principal = service.start(OTHER_PRINCIPAL, idempotency_key="key-1")
    assert other_principal.idempotent_replay is False
    assert other_principal.snapshot.session_id != first.snapshot.session_id

    ended = service.end(PRINCIPAL, first.snapshot.session_id)
    assert ended.already_closed is False
    replay_closed = service.start(PRINCIPAL, idempotency_key="key-1")
    assert replay_closed.idempotent_replay is True
    assert replay_closed.snapshot.session_id == first.snapshot.session_id
    assert replay_closed.snapshot.state == "closed"

    fresh = service.start(PRINCIPAL, label="fresh")
    assert fresh.snapshot.session_id != first.snapshot.session_id

    with pytest.raises(SessionValidationError):
        service.start(PRINCIPAL, idempotency_key="x" * 129)
    with pytest.raises(SessionValidationError):
        validate_idempotency_key("")
    assert validate_idempotency_key("k" * 128) == "k" * 128


def test_bounds_validation_label_context_ttl_reason(tmp_path: Path):
    service = _make_service(tmp_path)

    with pytest.raises(SessionValidationError):
        service.start(PRINCIPAL, label="x" * 121)
    with pytest.raises(SessionValidationError):
        service.start(PRINCIPAL, label="bad\nlabel")
    assert sanitize_label("  ok  ") == "ok"
    assert sanitize_label("   ") is None

    with pytest.raises(SessionValidationError):
        service.start(PRINCIPAL, context=["not", "object"])
    with pytest.raises(SessionValidationError):
        service.start(PRINCIPAL, context={"a": {"b": {"c": {"d": {"e": 1}}}}})
    with pytest.raises(SessionValidationError):
        service.start(PRINCIPAL, context={"k" * 65: 1})
    with pytest.raises(SessionValidationError):
        service.start(PRINCIPAL, context={"a": [1, 2]})
    with pytest.raises(SessionValidationError):
        service.start(PRINCIPAL, context={"a": "x" * 9000})
    with pytest.raises(SessionValidationError):
        service.start(PRINCIPAL, context={1: "non-string-key"})  # type: ignore[dict-item]
    with pytest.raises(SessionValidationError):
        validate_context({"a": float("nan")})
    assert validate_context({"a": {"b": {"c": {"d": 1}}}}) == {
        "a": {"b": {"c": {"d": 1}}}
    }

    short = service.start(PRINCIPAL, ttl_seconds=1)
    expires_short = datetime.fromisoformat(short.snapshot.expires_at.replace("Z", "+00:00"))
    assert expires_short == BASE + timedelta(seconds=60)
    long = service.start(PRINCIPAL, ttl_seconds=999_999_999)
    expires_long = datetime.fromisoformat(long.snapshot.expires_at.replace("Z", "+00:00"))
    assert expires_long == BASE + timedelta(seconds=service.config.max_ttl_seconds)
    assert clamp_ttl_seconds(None, 100) is None
    assert clamp_ttl_seconds(10, 100) == 60
    assert clamp_ttl_seconds(500, 100) == 100
    with pytest.raises(SessionValidationError):
        service.start(PRINCIPAL, ttl_seconds="60")  # type: ignore[arg-type]
    with pytest.raises(SessionValidationError):
        service.start(PRINCIPAL, ttl_seconds=True)  # type: ignore[arg-type]

    started = service.start(PRINCIPAL)
    with pytest.raises(SessionValidationError):
        service.end(PRINCIPAL, started.snapshot.session_id, reason="r" * 201)


def test_max_active_sessions_prune_and_refuse(tmp_path: Path):
    clock = [BASE]
    service = _make_service(
        tmp_path,
        clock=clock,
        max_active_sessions=2,
        idle_ttl_seconds=100,
        max_ttl_seconds=1000,
    )
    first = service.start(PRINCIPAL, label="one").snapshot.session_id
    second = service.start(PRINCIPAL, label="two").snapshot.session_id
    with pytest.raises(SessionLimitError) as exc:
        service.start(PRINCIPAL, label="three")
    assert exc.value.error_type == "client_error"
    assert "end" in (exc.value.hint or "")

    service.end(PRINCIPAL, first)
    third = service.start(PRINCIPAL, label="three").snapshot.session_id
    assert third not in {first, second}
    remaining_ids = {s.session_id for s in service.list_sessions(PRINCIPAL)}
    assert first not in remaining_ids
    assert second in remaining_ids
    assert third in remaining_ids

    clock[0] = BASE + timedelta(seconds=101)
    fourth = service.start(PRINCIPAL, label="four").snapshot.session_id
    remaining_ids = {s.session_id for s in service.list_sessions(PRINCIPAL)}
    assert fourth in remaining_ids
    assert len(remaining_ids) <= 2


def test_foreign_and_missing_sessions_indistinguishable(tmp_path: Path):
    service = _make_service(tmp_path)
    started = service.start(PRINCIPAL)
    sid = started.snapshot.session_id
    with pytest.raises(SessionNotFoundError) as missing:
        service.snapshot(PRINCIPAL, "ses_" + "0" * 32)
    with pytest.raises(SessionNotFoundError) as foreign:
        service.snapshot(OTHER_PRINCIPAL, sid)
    assert str(missing.value) == str(foreign.value) == "session not found"

    for call in (
        lambda: service.resume(OTHER_PRINCIPAL, sid),
        lambda: service.set_repo(OTHER_PRINCIPAL, sid, "repo"),
        lambda: service.end(OTHER_PRINCIPAL, sid),
        lambda: service.snapshot(PRINCIPAL, "not-a-session"),
        lambda: service.resume(PRINCIPAL, "SELECT * FROM sessions"),
        lambda: service.record_tool_call(OTHER_PRINCIPAL, sid, "tool"),
    ):
        with pytest.raises(SessionNotFoundError) as exc_info:
            call()
        assert str(exc_info.value) == "session not found"

    with pytest.raises(SessionValidationError):
        service.set_repo(PRINCIPAL, None, "repo")


def test_list_sessions_ordering_cap_and_by_tool_determinism(tmp_path: Path):
    clock = [BASE]
    service = _make_service(tmp_path, clock=clock, max_active_sessions=300)
    first = service.start(PRINCIPAL, label="first").snapshot.session_id
    clock[0] = BASE + timedelta(seconds=10)
    second = service.start(PRINCIPAL, label="second").snapshot.session_id
    clock[0] = BASE + timedelta(seconds=20)
    third = service.start(PRINCIPAL, label="third").snapshot.session_id

    listed = [s.session_id for s in service.list_sessions(PRINCIPAL)]
    assert listed == [third, second, first]
    assert [s.session_id for s in service.list_sessions(PRINCIPAL, limit=2)] == [
        third,
        second,
    ]

    service.record_tool_call(PRINCIPAL, third, "zeta", duration_ms=2)
    service.record_tool_call(PRINCIPAL, third, "alpha", duration_ms=3)
    snap = service.snapshot(PRINCIPAL, third)
    assert list(snap.stats.by_tool) == ["alpha", "zeta"]
    assert snap.stats.tool_calls == 2

    clock[0] = BASE + timedelta(seconds=30)
    for i in range(101):
        service.start(PRINCIPAL, label=f"bulk-{i}")
    all_list = service.list_sessions(PRINCIPAL, limit=500)
    assert len(all_list) == MAX_LIST_SESSIONS == 100

    clock[0] = BASE + timedelta(seconds=40)
    same_time_a = service.start(PRINCIPAL, label="tie-a").snapshot
    same_time_b = service.start(PRINCIPAL, label="tie-b").snapshot
    tie_ids = [s.session_id for s in service.list_sessions(PRINCIPAL, limit=100)]
    expected_newer = sorted([same_time_a.session_id, same_time_b.session_id])
    assert tie_ids[:2] == expected_newer


def test_record_tool_call_stats_events_redaction_and_throttle(tmp_path: Path):
    clock = [BASE]
    service = _make_service(
        tmp_path,
        clock=clock,
        idle_ttl_seconds=100,
        max_ttl_seconds=250,
    )
    db_path = tmp_path / "mcp-sessions.db"
    started = service.start(
        PRINCIPAL,
        label="label-secret-value",
        context={"ctx_secret": "context-secret-value"},
        client_info={"name": "agent", "client_secret": "client-secret-value"},
    )
    sid = started.snapshot.session_id
    args = {"secret": "tool-args-secret-value", "nested": {"token": "tok-raw-secret"}}

    clock[0] = BASE + timedelta(seconds=5)
    snap = service.record_tool_call(
        PRINCIPAL,
        sid,
        "search_entities",
        duration_ms=12,
        is_error=False,
        args=args,
        result_meta={
            "artifact_generation": 58,
            "resolved_via": "session",
            "content": "result-content-secret-value",
        },
    )
    assert snap.stats.tool_calls == 1
    assert snap.stats.by_tool["search_entities"].count == 1
    assert snap.stats.by_tool["search_entities"].total_duration_ms == 12
    assert snap.observed_artifact_generation == 58
    assert snap.observed_resolved_via == "session"
    assert snap.last_seen_at == started.snapshot.last_seen_at
    assert snap.expires_at == started.snapshot.expires_at

    event_rows = _query(
        db_path,
        "SELECT event, payload_json FROM session_events WHERE session_id = ? ORDER BY event_id",
        (sid,),
    )
    tool_event = [row for row in event_rows if row["event"] == "tool_called"][-1]
    payload = json.loads(tool_event["payload_json"])
    assert set(payload) == {"tool", "duration_ms", "is_error", "args_hash"}
    assert payload["args_hash"] == compute_args_hash(args)
    joined_events = "\n".join(row["payload_json"] for row in event_rows)
    for secret in (
        "label-secret-value",
        "context-secret-value",
        "tool-args-secret-value",
        "tok-raw-secret",
        "result-content-secret-value",
    ):
        assert secret not in joined_events
    stats_rows = _query(db_path, "SELECT * FROM session_tool_stats WHERE session_id = ?", (sid,))
    assert len(stats_rows) == 1
    assert "secret" not in json.dumps(dict(stats_rows[0]))

    clock[0] = BASE + timedelta(seconds=40)
    gone = service.end(PRINCIPAL, sid)
    assert gone.snapshot.state == "closed"
    events = service.snapshot(PRINCIPAL, sid, include_events=100).events
    for event in events:
        assert "tool-args-secret-value" not in json.dumps(event.payload)

    clock[0] = BASE
    second = service.start(PRINCIPAL, ttl_seconds=100).snapshot
    clock[0] = BASE + timedelta(seconds=31)
    slid = service.record_tool_call(PRINCIPAL, second.session_id, "tool", duration_ms=1)
    assert slid.last_seen_at > second.last_seen_at
    expected_expires = min(
        BASE + timedelta(seconds=31 + 100),
        BASE + timedelta(seconds=int(service.config.max_ttl_seconds)),
    )
    assert datetime.fromisoformat(slid.expires_at.replace("Z", "+00:00")) == expected_expires
    assert slid.revision > second.revision


def test_record_tool_call_track_stats_false_and_errors(tmp_path: Path):
    clock = [BASE]
    service = _make_service(tmp_path, clock=clock, track_stats=False)
    sid = service.start(PRINCIPAL).snapshot.session_id
    snap = service.record_tool_call(PRINCIPAL, sid, "tool", duration_ms=4)
    assert snap.tool_call_count == 0
    assert snap.stats.tool_calls == 0
    events = service.snapshot(PRINCIPAL, sid, include_events=10).events
    assert [e.event for e in events] == ["created"]

    clock[0] = BASE + timedelta(seconds=100_000)
    with pytest.raises(SessionTerminalError):
        service.record_tool_call(PRINCIPAL, sid, "tool")
    clock[0] = BASE
    service2 = _make_service(tmp_path / "s2", clock=clock)
    sid2 = service2.start(PRINCIPAL).snapshot.session_id
    assert service2.record_tool_call(
        PRINCIPAL, sid2, "t", duration_ms=1, is_error=True, args_hash="h" * 100
    ).stats.errors == 1
    event = [
        e
        for e in service2.snapshot(PRINCIPAL, sid2, include_events=10).events
        if e.event == "tool_called"
    ][0]
    assert len(event.payload["args_hash"]) == 16


def test_candidate_resume_and_auto_resumed(tmp_path: Path):
    clock = [BASE]
    service = _make_service(tmp_path, clock=clock)
    ws_a = tmp_path / "a"
    ws_b = tmp_path / "b"
    ws_a.mkdir()
    ws_b.mkdir()

    implicit = service.start(
        PRINCIPAL, workspace_root=ws_a, explicit=False
    ).snapshot
    explicit = service.start(
        PRINCIPAL, workspace_root=ws_a, explicit=True
    ).snapshot
    other_ws = service.start(
        PRINCIPAL, workspace_root=ws_b, explicit=True
    ).snapshot
    other_principal = service.start(OTHER_PRINCIPAL, workspace_root=ws_a).snapshot

    candidate = service.candidate_resume_session(PRINCIPAL, ws_a)
    assert candidate is not None
    assert candidate.session_id == explicit.session_id
    assert candidate.session_id not in {implicit.session_id, other_ws.session_id, other_principal.session_id}

    candidate_ws_b = service.candidate_resume_session(PRINCIPAL, ws_b)
    assert candidate_ws_b is not None
    assert candidate_ws_b.session_id == other_ws.session_id

    resumed = service.record_auto_resumed(PRINCIPAL, explicit.session_id)
    assert resumed.snapshot.session_id == explicit.session_id
    events = [
        e.event
        for e in service.snapshot(
            PRINCIPAL, explicit.session_id, include_events=20
        ).events
    ]
    assert "auto_resumed" in events

    closed_service = _make_service(
        tmp_path / "noauto",
        clock=clock,
        auto_resume=False,
    )
    assert closed_service.candidate_resume_session(PRINCIPAL, ws_a) is None

    clock[0] = BASE + timedelta(seconds=service.config.idle_ttl_seconds + 1)
    assert service.candidate_resume_session(PRINCIPAL, ws_a) is None


def test_principal_derivation_and_session_id_validation():
    expected_local = "local:" + hashlib.sha256(b"1234").hexdigest()[:16]
    assert local_principal(1234) == expected_local
    assert derive_principal("stdio", uid=1234) == expected_local
    assert derive_principal("local", uid="1234") == expected_local

    token = "super-secret-bearer-token"
    tok = token_principal(token)
    assert tok == "tok:" + hashlib.sha256(token.encode()).hexdigest()[:24]
    assert token not in tok
    assert derive_principal("http", token=token) == tok
    subject = derive_principal("http", subject="user@example.com")
    assert subject.startswith("sub:")
    assert "user@example.com" not in subject
    with pytest.raises(SessionValidationError):
        derive_principal("http")
    with pytest.raises(SessionValidationError):
        token_principal("")

    sid = generate_session_id()
    assert is_valid_session_id(sid)
    assert validate_session_id(sid) == sid
    assert sid != generate_session_id()
    for bad in (
        "ses_" + "a" * 31,
        "ses_" + "A" * 32,
        "ses_" + "g" * 32,
        "ck_" + "a" * 32,
        None,
        123,
        "",
    ):
        assert is_valid_session_id(bad) is False
    with pytest.raises(SessionValidationError):
        validate_session_id("bad")


def test_store_path_confinement_and_resolution(tmp_path: Path):
    home_default = resolve_store_path(None)
    assert home_default == Path.home() / ".batho" / "mcp-sessions.db"
    assert resolve_store_path("   ") == home_default

    root = tmp_path / "repo"
    root.mkdir()
    inside = resolve_store_path(".batho/agent/sessions.db", root=root)
    assert inside == (root / ".batho" / "agent" / "sessions.db").resolve()

    absolute_outside = tmp_path / "custom-outside.db"
    assert resolve_store_path(str(absolute_outside), root=root) == absolute_outside

    for bad in (
        "../escape.db",
        ".batho/agent/../../escape.db",
        ".batho/other/sessions.db",
        ".batho/agent",
        "outside.db",
    ):
        with pytest.raises(SessionConfigError):
            resolve_store_path(bad, root=root)
    with pytest.raises(SessionConfigError):
        resolve_store_path("relative.db")

    link = root / ".batho" / "agent" / "link.db"
    link.parent.mkdir(parents=True, exist_ok=True)
    outside_link_target = tmp_path / "outside-target.db"
    try:
        link.symlink_to(outside_link_target)
    except OSError:
        pass
    else:
        with pytest.raises(SessionConfigError):
            resolve_store_path(".batho/agent/link.db", root=root)

    with pytest.raises(SessionConfigError):
        SessionStore("../escape.db", root=root)


def test_config_defaults_bounds_and_env_overrides(tmp_path: Path, monkeypatch):
    cfg = Config()
    sessions = cfg.mcp.sessions
    assert isinstance(sessions, McpSessionsConfig)
    assert sessions.model_dump() == {
        "enabled": True,
        "store_path": None,
        "idle_ttl_seconds": 86_400,
        "max_ttl_seconds": 604_800,
        "retention_days": 30,
        "event_retention_days": 30,
        "max_active_sessions": 200,
        "max_context_bytes": 8_192,
        "max_label_chars": 120,
        "auto_resume": True,
        "track_stats": True,
        "busy_timeout_ms": 5_000,
    }
    assert McpConfig().limits == McpLimitsConfig()
    assert McpConfig().tools.disabled is None
    assert McpConfig().limits.max_response_bytes == 1_048_576
    assert McpSessionsConfig(store_path="   ").store_path is None

    for field in (
        "idle_ttl_seconds",
        "max_ttl_seconds",
        "retention_days",
        "event_retention_days",
        "max_active_sessions",
        "max_context_bytes",
        "max_label_chars",
        "busy_timeout_ms",
    ):
        with pytest.raises(ValidationError):
            McpSessionsConfig(**{field: 0})
    with pytest.raises(ValidationError):
        McpSessionsConfig(idle_ttl_seconds="not-an-int")  # type: ignore[arg-type]

    monkeypatch.setenv("BATHO_MCP_SESSIONS_ENABLED", "false")
    monkeypatch.setenv("BATHO_MCP_SESSIONS_STORE", "/tmp/custom-sessions.db")
    monkeypatch.setenv("BATHO_MCP_SESSIONS_AUTO_RESUME", "false")
    loaded = get_config_with_root(tmp_path)
    assert loaded["mcp"]["sessions"]["enabled"] is False
    assert loaded["mcp"]["sessions"]["store_path"] == "/tmp/custom-sessions.db"
    assert loaded["mcp"]["sessions"]["auto_resume"] is False
    assert loaded["mcp"]["limits"]["max_response_bytes"] == 1_048_576


def test_session_context_helpers():
    assert get_session_context() is None
    token = set_session_context(
        {
            "principal_id": PRINCIPAL,
            "transport": "stdio",
            "transport_session_id": None,
            "connection_id": "c1",
            "bound_session_id": "ses_" + "a" * 32,
        }
    )
    try:
        ctx = get_session_context()
        assert ctx is not None
        assert ctx["principal_id"] == PRINCIPAL
        assert ctx["bound_session_id"] == "ses_" + "a" * 32
    finally:
        reset_session_context(token)
    assert get_session_context() is None


def test_session_module_does_not_register_mcp_tools():
    repo_root = Path(__file__).resolve().parents[2]
    code = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import batho.mcp.sessions\n"
        "assert 'fastmcp' not in sys.modules\n"
        "print('ok')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, str(repo_root)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"
