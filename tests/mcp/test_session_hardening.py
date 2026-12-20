"""Session hardening tests: retention, corruption reset, busy retries, failure degradation, redaction."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from batho.core.config.models import McpSessionsConfig
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.mcp.sessions import (
    SessionLimitError,
    SessionService,
    SessionStore,
    SessionStoreError,
    SessionValidationError,
    compute_args_hash,
    local_principal,
)
from batho.orchestrator.build import BuildOptions, run_build

BASE = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
PRINCIPAL = local_principal()


@pytest.fixture(scope="module")
def built_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("session_hardening") / "sample_repo"
    root.mkdir()
    (root / "main.py").write_text(
        "from utils import helper\n\n\ndef main():\n    return helper()\n",
        encoding="utf-8",
    )
    (root / "utils.py").write_text(
        "def helper():\n    return 1\n", encoding="utf-8"
    )
    result = run_build(BuildOptions(root=root, force_full=True, max_workers=1))
    assert result.success, result.warnings
    return root


def _make_service(
    tmp_path: Path,
    *,
    clock_box: list[datetime] | None = None,
    **config_kwargs: Any,
) -> SessionService:
    kwargs: dict[str, Any] = {"store_path": str(tmp_path / "sessions.db")}
    kwargs.update(config_kwargs)
    box = clock_box or [BASE]
    return SessionService(
        config=McpSessionsConfig(**kwargs),
        root=tmp_path,
        clock=lambda: box[0],
    )


def _query(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _db_text(db_path: Path) -> str:
    conn = sqlite3.connect(str(db_path))
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        ]
        chunks: list[str] = []
        for table in tables:
            for row in conn.execute(f"SELECT * FROM {table}").fetchall():
                chunks.append(json.dumps(list(row), default=str))
        return "\n".join(chunks)
    finally:
        conn.close()


def test_retention_prunes_closed_sessions_and_events(tmp_path: Path):
    box = [BASE]
    service = _make_service(
        tmp_path,
        clock_box=box,
        retention_days=5,
        event_retention_days=30,
    )
    old = service.start(PRINCIPAL, label="old")
    old_id = old.snapshot.session_id
    service.end(PRINCIPAL, old_id)
    db_path = tmp_path / "sessions.db"
    assert _query(
        db_path, "SELECT 1 FROM sessions WHERE session_id = ?", (old_id,)
    )
    assert _query(
        db_path, "SELECT 1 FROM session_events WHERE session_id = ?", (old_id,)
    )

    box[0] = BASE + timedelta(days=6)
    new = service.start(PRINCIPAL, label="new")
    new_id = new.snapshot.session_id

    assert {s.session_id for s in service.list_sessions(PRINCIPAL)} == {new_id}
    assert _query(
        db_path, "SELECT 1 FROM sessions WHERE session_id = ?", (old_id,)
    ) == []
    assert _query(
        db_path, "SELECT 1 FROM session_events WHERE session_id = ?", (old_id,)
    ) == []


def test_event_retention_prunes_active_session_events_only(tmp_path: Path):
    box = [BASE]
    service = _make_service(
        tmp_path,
        clock_box=box,
        idle_ttl_seconds=100 * 86400,
        retention_days=30,
        event_retention_days=1,
    )
    started = service.start(PRINCIPAL, label="active")
    sid = started.snapshot.session_id
    service.record_tool_call(
        PRINCIPAL, sid, "graph_overview", duration_ms=3, args={"q": "x"}
    )
    db_path = tmp_path / "sessions.db"
    assert (
        _query(
            db_path,
            "SELECT COUNT(*) AS c FROM session_events WHERE session_id = ?",
            (sid,),
        )[0]["c"]
        >= 2
    )

    box[0] = BASE + timedelta(days=2)
    service.start(PRINCIPAL, label="trigger-maintenance")

    snap = service.snapshot(PRINCIPAL, sid, include_events=50, include_stats=True)
    assert snap.state == "active"
    assert tuple(snap.events) == ()
    assert (
        _query(
            db_path,
            "SELECT COUNT(*) AS c FROM session_events WHERE session_id = ?",
            (sid,),
        )[0]["c"]
        == 0
    )


def test_sweep_reports_pruned_counts(tmp_path: Path):
    box = [BASE]
    service = _make_service(
        tmp_path, clock_box=box, retention_days=2, event_retention_days=2
    )
    closed = service.start(PRINCIPAL, label="closed").snapshot.session_id
    service.end(PRINCIPAL, closed)
    box[0] = BASE + timedelta(days=5)
    result = service.sweep()
    assert result.pruned_sessions >= 1
    assert closed in result.pruned_session_ids
    assert result.pruned_events >= 1


def test_corruption_quarantine_resets_store(tmp_path: Path):
    store_path = tmp_path / "sessions.db"
    store_path.write_bytes(b"this is not a sqlite database")

    cfg = McpSessionsConfig(store_path=str(store_path))
    service = SessionService(config=cfg, root=tmp_path)
    assert service.available
    assert service.schema_version is not None

    quarantined = sorted(p.name for p in tmp_path.glob("sessions.db.corrupt-*"))
    assert len(quarantined) == 1
    assert store_path.exists()
    started = service.start(PRINCIPAL, label="after-reset")
    assert started.snapshot.session_id

    # Corrupt again: a fresh DB is reset and quarantine names do not collide.
    store_path.write_bytes(b"corrupted a second time")
    service2 = SessionService(config=cfg, root=tmp_path)
    assert service2.available
    quarantined2 = sorted(p.name for p in tmp_path.glob("sessions.db.corrupt-*"))
    assert len(quarantined2) == 2
    assert service2.start(PRINCIPAL, label="after-second-reset").snapshot.session_id


def test_quarantine_moves_wal_and_shm_sidecars(tmp_path: Path):
    service = _make_service(tmp_path)
    store_path = tmp_path / "sessions.db"
    wal = Path(f"{store_path}-wal")
    shm = Path(f"{store_path}-shm")
    wal.write_bytes(b"wal")
    shm.write_bytes(b"shm")
    service.store._quarantine_corrupt()
    matched = sorted(p.name for p in tmp_path.glob("sessions.db.corrupt-*"))
    assert any(name.endswith("-wal") for name in matched)
    assert any(name.endswith("-shm") for name in matched)
    assert any(
        not name.endswith("-wal") and not name.endswith("-shm")
        for name in matched
    )


def test_busy_lock_returns_external_error_with_retry_hint(tmp_path: Path, monkeypatch):
    import batho.mcp.sessions as sessions_mod

    monkeypatch.setattr(sessions_mod, "WRITE_RETRY_ATTEMPTS", 2)
    service = _make_service(tmp_path, busy_timeout_ms=25)
    db_path = tmp_path / "sessions.db"

    blocker = sqlite3.connect(str(db_path))
    try:
        blocker.execute("BEGIN IMMEDIATE")
        with pytest.raises(SessionStoreError) as excinfo:
            service.start(PRINCIPAL, label="blocked")
        exc = excinfo.value
        assert exc.error_type == "external_error"
        assert "session store write failed" in exc.message
        assert exc.hint is not None
        assert "busy" in exc.hint.lower()
        assert "retry" in exc.hint.lower()
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()

    # The store recovers once the writer releases the lock.
    assert service.start(PRINCIPAL, label="after-unlock").snapshot.session_id


def test_write_retry_attempts_are_bounded(tmp_path: Path, monkeypatch):
    import batho.mcp.sessions as sessions_mod

    service = _make_service(tmp_path)
    monkeypatch.setattr(sessions_mod, "WRITE_RETRY_ATTEMPTS", 3)
    attempts = {"n": 0}

    def locked_connect(self):
        attempts["n"] += 1
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(SessionStore, "connect", locked_connect)
    with pytest.raises(SessionStoreError) as excinfo:
        service.start(PRINCIPAL, label="busy")
    assert attempts["n"] == 3
    assert "busy" in (excinfo.value.hint or "").lower()

    monkeypatch.setattr(sessions_mod, "WRITE_RETRY_ATTEMPTS", 3)
    attempts["n"] = 0

    def broken_connect(self):
        attempts["n"] += 1
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(SessionStore, "connect", broken_connect)
    with pytest.raises(SessionStoreError) as excinfo2:
        service.start(PRINCIPAL, label="broken")
    assert attempts["n"] == 1
    assert "unavailable" in (excinfo2.value.hint or "").lower()


def test_concurrent_writers_are_serialized(tmp_path: Path):
    service = _make_service(tmp_path, busy_timeout_ms=5000)
    sid = service.start(PRINCIPAL, label="concurrent").snapshot.session_id

    def writer(worker: int) -> int:
        for iteration in range(2):
            service.record_tool_call(
                PRINCIPAL,
                sid,
                f"tool_{worker}_{iteration}",
                duration_ms=1,
                args={"worker": worker, "iteration": iteration},
            )
        return worker

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(writer, range(4)))

    snap = service.snapshot(PRINCIPAL, sid, include_stats=True)
    assert snap.stats.tool_calls == 8
    assert sum(s.count for s in snap.stats.by_tool.values()) == 8


def test_max_active_refusal_message(tmp_path: Path):
    service = _make_service(tmp_path, max_active_sessions=1)
    first = service.start(PRINCIPAL, label="first").snapshot.session_id
    with pytest.raises(SessionLimitError) as excinfo:
        service.start(PRINCIPAL, label="second")
    exc = excinfo.value
    assert "maximum active sessions" in exc.message
    assert 'action="end"' in (exc.hint or "")
    service.end(PRINCIPAL, first)
    assert service.start(PRINCIPAL, label="third").snapshot.session_id


@pytest.mark.asyncio
async def test_unavailable_store_degrades_without_breaking_tools(
    tmp_path: Path, built_repo: Path
):
    blocker = tmp_path / "not_a_directory"
    blocker.write_text("x", encoding="utf-8")
    store_path = blocker / "sessions.db"
    config = McpSessionsConfig(enabled=True, store_path=str(store_path))
    service = SessionService(config=config, root=tmp_path)
    assert service.available is False
    assert service.store_status()["disabled_reason"]

    registry_path = tmp_path / "mcp-repos.json"
    registry = RepoRegistry(config_path=registry_path)
    app = create_app(
        root=str(built_repo),
        registry_path=registry_path,
        registry=registry,
        disabled_tools=set(),
        session_service=service,
    )

    overview = await app.call_tool("graph_overview", {})
    assert not overview.is_error
    assert overview.structured_content["meta"]["resolved_via"] in {
        "sole_artifact",
        "root_fallback",
    }

    start = await app.call_tool("batho_session", {"action": "start"})
    assert start.is_error
    assert start.structured_content["error_type"] == "external_error"
    assert start.structured_content.get("hint")

    status = await app.call_tool("batho_session_status", {"view": "all"})
    assert status.is_error
    assert status.structured_content["error_type"] == "external_error"

    again = await app.call_tool("graph_overview", {})
    assert not again.is_error
    assert again.structured_content["meta"]["resolved_via"] in {
        "sole_artifact",
        "root_fallback",
    }


def test_event_payload_redaction_is_centralized(tmp_path: Path):
    service = _make_service(tmp_path)
    sid = service.start(PRINCIPAL, label="redact").snapshot.session_id

    def inject(conn: sqlite3.Connection) -> None:
        service._insert_event(
            conn,
            sid,
            "2026-12-18T12:00:01+00:00",
            "tool_called",
            {
                "tool": "search_entities",
                "duration_ms": 2,
                "is_error": False,
                "args_hash": "abc123",
                "query": "SECRET-QUERY",
                "args": {"query": "SECRET-ARGS"},
                "result": "SECRET-RESULT",
            },
        )
        service._insert_event(
            conn,
            sid,
            "2026-12-18T12:00:02+00:00",
            "created",
            {"implicit": True, "label": "SECRET-LABEL"},
        )

    service.store.write(inject)

    with pytest.raises(SessionValidationError):
        service.store.write(
            lambda conn: service._insert_event(
                conn, sid, "2026-12-18T12:00:03+00:00", "bogus", {}
            )
        )

    snap = service.snapshot(PRINCIPAL, sid, include_events=50)
    payloads = {e.event: e.payload for e in snap.events if e.ts >= "2026-12-18T12:00:01"}
    assert payloads["tool_called"] == {
        "args_hash": "abc123",
        "duration_ms": 2,
        "is_error": False,
        "tool": "search_entities",
    }
    assert payloads["created"] == {"implicit": True}
    dumped = json.dumps([e.payload for e in snap.events], default=str)
    assert "SECRET" not in dumped

    secret_args = {"query": "SECRET-HARDENING-TOKEN"}
    service.record_tool_call(
        PRINCIPAL, sid, "search_entities", duration_ms=1, args=secret_args
    )
    db_path = tmp_path / "sessions.db"
    assert "SECRET-HARDENING-TOKEN" not in _db_text(db_path)
    event_rows = _query(
        db_path,
        "SELECT payload_json FROM session_events WHERE session_id = ? "
        "AND event = 'tool_called' ORDER BY event_id DESC LIMIT 1",
        (sid,),
    )
    payload = json.loads(event_rows[0]["payload_json"])
    assert payload["args_hash"] == compute_args_hash(secret_args)
    assert set(payload) == {"tool", "duration_ms", "is_error", "args_hash"}


def test_docs_config_and_instructions_truth():
    root = Path(__file__).resolve().parents[2]
    readme = (root / "README.md").read_text(encoding="utf-8")
    yaml_example = (root / "batho.yaml.example").read_text(encoding="utf-8")
    config_doc = (root / "docs-local" / "config.md").read_text(encoding="utf-8")
    models = (root / "batho" / "core" / "config" / "models.py").read_text(
        encoding="utf-8"
    )
    from batho.mcp.instructions import INSTRUCTIONS

    for text in (readme, yaml_example, config_doc, models, INSTRUCTIONS):
        assert "20 tools" not in text

    assert "29 default-profile tools" in readme
    assert "25 exposed by default" in readme
    assert "batho://session" in readme
    assert "27 tools / 23" in readme
    assert "Default profile: 29 registered tools" in INSTRUCTIONS
    assert "25 exposed" in INSTRUCTIONS
    assert "batho://session" in INSTRUCTIONS

    fields = (
        "enabled",
        "store_path",
        "idle_ttl_seconds",
        "max_ttl_seconds",
        "retention_days",
        "event_retention_days",
        "max_active_sessions",
        "max_context_bytes",
        "max_label_chars",
        "auto_resume",
        "track_stats",
        "busy_timeout_ms",
    )
    for field in fields:
        assert field in yaml_example
        assert field in config_doc
    for env_name in (
        "BATHO_MCP_SESSIONS_ENABLED",
        "BATHO_MCP_SESSIONS_STORE",
        "BATHO_MCP_SESSIONS_AUTO_RESUME",
    ):
        assert env_name in config_doc
        assert env_name in yaml_example
    assert "--session-store" in config_doc
    assert "--no-session-auto-resume" in config_doc
    assert "mcp.sessions" in config_doc
