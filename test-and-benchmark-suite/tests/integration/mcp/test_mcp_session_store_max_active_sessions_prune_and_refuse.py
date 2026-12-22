"""tests/integration/mcp/test_mcp_session_store_max_active_sessions_prune_and_refuse.py — behaviour-split from tests/integration/mcp/test_mcp_session_store.py."""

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

from tests.support.paths import REPO_ROOT

import pytest

from pydantic import ValidationError

from batho.core.config.loader import get_config_with_root

from batho.core.config.models import (
    Config,
    McpConfig,
    McpLimitsConfig,
    McpSessionsConfig,
)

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
from tests.integration.mcp.test_mcp_session_security import _query
from tests.integration.mcp.test_mcp_session_store import _make_service

BASE = datetime.now(timezone.utc).replace(microsecond=0)

PRINCIPAL = "local:0123456789abcdef"

OTHER_PRINCIPAL = "local:fedcba9876543210"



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
    assert first in remaining_ids
    assert second in remaining_ids
    assert third in remaining_ids

    clock[0] = BASE + timedelta(seconds=101)
    fourth = service.start(PRINCIPAL, label="four").snapshot.session_id
    remaining_ids = {s.session_id for s in service.list_sessions(PRINCIPAL)}
    assert fourth in remaining_ids
    assert {first, second, third} <= remaining_ids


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
    stats_rows = _query(
        db_path, "SELECT * FROM session_tool_stats WHERE session_id = ?", (sid,)
    )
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
    assert (
        datetime.fromisoformat(slid.expires_at.replace("Z", "+00:00"))
        == expected_expires
    )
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
    assert (
        service2.record_tool_call(
            PRINCIPAL, sid2, "t", duration_ms=1, is_error=True, args_hash="h" * 100
        ).stats.errors
        == 1
    )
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

    implicit = service.start(PRINCIPAL, workspace_root=ws_a, explicit=False).snapshot
    explicit = service.start(PRINCIPAL, workspace_root=ws_a, explicit=True).snapshot
    other_ws = service.start(PRINCIPAL, workspace_root=ws_b, explicit=True).snapshot
    other_principal = service.start(OTHER_PRINCIPAL, workspace_root=ws_a).snapshot

    candidate = service.candidate_resume_session(PRINCIPAL, ws_a)
    assert candidate is not None
    assert candidate.session_id == explicit.session_id
    assert candidate.session_id not in {
        implicit.session_id,
        other_ws.session_id,
        other_principal.session_id,
    }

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
    repo_root = REPO_ROOT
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
