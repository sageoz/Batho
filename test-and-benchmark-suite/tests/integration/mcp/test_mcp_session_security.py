"""ST-9 session security tests: ownership isolation, ids, store confinement, redaction."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from batho.core.config.models import McpSessionsConfig
from batho.mcp.errors import CLIENT_ERROR
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.mcp.sessions import (
    SessionConfigError,
    SessionService,
    local_principal,
    reset_session_context,
    resolve_store_path,
    set_session_context,
)
from batho.orchestrator.build import BuildOptions, run_build

BASE = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
PRINCIPAL = local_principal()
OTHER_PRINCIPAL = "local:fedcba9876543210"


@pytest.fixture(scope="module")
def built_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("session_security") / "sample_repo"
    root.mkdir()
    (root / "main.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    result = run_build(BuildOptions(root=root, force_full=True, max_workers=1))
    assert result.success, f"Fixture build failed: {result.warnings}"
    return root


def _make_env(
    tmp_path: Path,
    repo: Path,
    *,
    config_kwargs: dict[str, Any] | None = None,
) -> tuple[Any, SessionService, Path]:
    db_path = tmp_path / "mcp-sessions.db"
    cfg_kwargs: dict[str, Any] = {"store_path": str(db_path)}
    if config_kwargs:
        cfg_kwargs.update(config_kwargs)
    config = McpSessionsConfig(**cfg_kwargs)
    registry_path = tmp_path / "mcp-repos.json"
    RepoRegistry(config_path=registry_path).add("sample", str(repo))
    service = SessionService(config=config, root=tmp_path, clock=lambda: BASE)
    app = create_app(
        root=str(tmp_path),
        registry_path=registry_path,
        disabled_tools=set(),
        session_service=service,
    )
    return app, service, db_path


def _query(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_foreign_principal_cannot_read_resume_end_or_set_repo(
    tmp_path: Path, built_repo: Path
):
    app, service, _db = _make_env(tmp_path, built_repo)
    local = await app.call_tool(
        "batho_session", {"action": "start", "label": "local-only"}
    )
    assert not local.is_error
    local_id = local.structured_content["session"]["session_id"]
    foreign = service.start(OTHER_PRINCIPAL, label="foreign-only")
    foreign_id = foreign.snapshot.session_id

    # Foreign principal attempts every mutating and read path against local_id.
    token = set_session_context({"principal_id": OTHER_PRINCIPAL})
    try:
        for tool_name, args in (
            ("batho_session_status", {"session_id": local_id}),
            ("batho_session", {"action": "resume", "session_id": local_id}),
            (
                "batho_session",
                {"action": "set_repo", "session_id": local_id, "repo": "sample"},
            ),
            ("batho_session", {"action": "end", "session_id": local_id}),
        ):
            res = await app.call_tool(tool_name, args)
            assert res.is_error, (tool_name, args)
            assert res.structured_content["error_type"] == CLIENT_ERROR
            assert res.structured_content["message"] == "session not found"
        listed = await app.call_tool("batho_session_status", {"view": "all"})
        assert not listed.is_error
        listed_ids = [s["session_id"] for s in listed.structured_content["sessions"]]
        assert listed_ids == [foreign_id]
        assert local_id not in listed_ids
    finally:
        reset_session_context(token)

    # Local principal sees only its own session and cannot target the foreign one.
    local_all = await app.call_tool("batho_session_status", {"view": "all"})
    assert [s["session_id"] for s in local_all.structured_content["sessions"]] == [
        local_id
    ]
    for tool_name, args in (
        ("batho_session_status", {"session_id": foreign_id}),
        ("batho_session", {"action": "resume", "session_id": foreign_id}),
        (
            "batho_session",
            {"action": "set_repo", "session_id": foreign_id, "repo": "sample"},
        ),
        ("batho_session", {"action": "end", "session_id": foreign_id}),
    ):
        res = await app.call_tool(tool_name, args)
        assert res.is_error
        assert res.structured_content["message"] == "session not found"

    local_snap = service.snapshot(PRINCIPAL, local_id)
    assert local_snap.state == "active"
    assert local_snap.active_repo is None
    foreign_snap = service.snapshot(OTHER_PRINCIPAL, foreign_id)
    assert foreign_snap.state == "active"
    assert foreign_snap.active_repo is None


@pytest.mark.asyncio
async def test_session_id_format_validation(tmp_path: Path, built_repo: Path):
    app, service, _db = _make_env(tmp_path, built_repo)
    started = await app.call_tool("batho_session", {"action": "start"})
    sid = started.structured_content["session"]["session_id"]

    invalid_ids = [
        "",
        "ses_",
        "ses_xyz",
        "ses_" + "g" * 32,
        "ses_" + "A" * 32,
        "not-a-session-id",
        "x" * 512,
        "ses_00000000000000000000000000000000' OR '1'='1",
    ]
    for invalid in invalid_ids:
        for tool_name, base_args in (
            ("batho_session_status", {}),
            ("batho_session", {"action": "resume"}),
            ("batho_session", {"action": "set_repo", "repo": "sample"}),
            ("batho_session", {"action": "end"}),
        ):
            args = dict(base_args)
            args["session_id"] = invalid
            res = await app.call_tool(tool_name, args)
            assert res.is_error, (invalid, tool_name, base_args)
            sc = res.structured_content
            assert sc["error_type"] == CLIENT_ERROR
            assert sc["message"] == "session not found"
            assert "details" not in sc

    # The valid local session is untouched and no malformed rows were inserted.
    assert service.snapshot(PRINCIPAL, sid).state == "active"
    rows = _query(_db, "SELECT session_id FROM sessions")
    assert [row["session_id"] for row in rows] == [sid]


def test_store_path_confinement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "repo"
    root.mkdir()

    with pytest.raises(SessionConfigError):
        resolve_store_path("../escape.db", root=root)
    with pytest.raises(SessionConfigError):
        resolve_store_path("nested/../../escape.db", root=root)

    # Relative paths stay confined under the server root.
    inside = resolve_store_path(".batho/agent/sessions.db", root=root)
    assert str(inside).startswith(str(root.resolve()))

    # Absolute paths remain allowed (explicit operator choice).
    absolute = tmp_path / "explicit" / "sessions.db"
    assert resolve_store_path(str(absolute), root=root) == absolute.resolve()

    # Symlink escape inside root is rejected.
    link = root / ".batho" / "agent" / "link.db"
    link.parent.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside.db"
    try:
        link.symlink_to(outside)
    except OSError:
        pass
    else:
        # Remove the broken/existing target path state if symlink creation
        # succeeded but the target is absent — resolve must still refuse.
        with pytest.raises(SessionConfigError):
            resolve_store_path(".batho/agent/link.db", root=root)

    # create_app wires the same confinement check through McpSessionsConfig.
    with pytest.raises(SessionConfigError):
        create_app(
            root=str(root),
            disabled_tools=set(),
            sessions_config={"store_path": "../escape.db"},
        )


@pytest.mark.asyncio
async def test_no_secrets_in_session_events(tmp_path: Path, built_repo: Path):
    app, service, db_path = _make_env(tmp_path, built_repo)
    secret_label = "label-SECRET-TOKEN-abc"
    secret_ctx = "ctx-SECRET-VALUE-xyz"
    secret_reason = "reason-SECRET-DETAIL-123"
    started = await app.call_tool(
        "batho_session",
        {
            "action": "start",
            "label": secret_label,
            "repo": "sample",
            "context": {"api_key": secret_ctx},
        },
    )
    assert not started.is_error
    sid = started.structured_content["session"]["session_id"]
    await app.call_tool(
        "batho_session",
        {"action": "set_repo", "session_id": sid, "repo": None},
    )
    await app.call_tool(
        "batho_session",
        {"action": "end", "session_id": sid, "reason": secret_reason},
    )
    status = await app.call_tool(
        "batho_session_status",
        {"session_id": sid, "include_events": 100},
    )
    assert not status.is_error
    events = status.structured_content["session"]["events"]
    assert [e["event"] for e in events] == [
        "created",
        "repo_bound",
        "repo_cleared",
        "closed",
    ]
    serialized_events = json.dumps(events, sort_keys=True)
    for secret in (secret_label, secret_ctx, secret_reason):
        assert secret not in serialized_events

    # Persisted event payloads are redacted (only structural keys).
    rows = _query(db_path, "SELECT payload_json FROM session_events")
    payload_blob = "\n".join(str(row["payload_json"]) for row in rows)
    for secret in (secret_label, secret_ctx, secret_reason):
        assert secret not in payload_blob
    assert "repo_cleared" in " ".join(e["event"] for e in events)
    for event in events:
        assert set(event["payload"]) <= {"implicit", "repo"}

    # The session row still holds the audit state where expected.
    snap = service.snapshot(PRINCIPAL, sid, include_context=True)
    assert snap.label == secret_label
    assert snap.context == {"api_key": secret_ctx}
    assert snap.close_reason == secret_reason


@pytest.mark.asyncio
async def test_sql_injection_attempts_via_label_and_session_id(
    tmp_path: Path, built_repo: Path
):
    app, service, db_path = _make_env(tmp_path, built_repo)
    injection_label = "x'; DELETE FROM sessions; --"
    started = await app.call_tool(
        "batho_session", {"action": "start", "label": injection_label}
    )
    assert not started.is_error
    session = started.structured_content["session"]
    sid = session["session_id"]
    assert session["label"] == injection_label

    second = await app.call_tool(
        "batho_session",
        {"action": "start", "label": "x' OR '1'='1"},
    )
    assert not second.is_error
    second_sid = second.structured_content["session"]["session_id"]
    assert second.structured_content["session"]["label"] == "x' OR '1'='1"

    injection_ids = [
        "' OR '1'='1",
        f"{sid}' OR '1'='1",
        "ses_' || (SELECT sql FROM sqlite_master) || '",
        "'; DROP TABLE session_events; --",
        "ses_00000000000000000000000000000000; DELETE FROM sessions;",
    ]
    for bad_id in injection_ids:
        for tool_name, base_args in (
            ("batho_session_status", {}),
            ("batho_session", {"action": "resume"}),
            ("batho_session", {"action": "set_repo", "repo": "sample"}),
            ("batho_session", {"action": "end"}),
        ):
            args = dict(base_args)
            args["session_id"] = bad_id
            res = await app.call_tool(tool_name, args)
            assert res.is_error
            assert res.structured_content["error_type"] == CLIENT_ERROR
            assert res.structured_content["message"] == "session not found"

    # All tables survived and both sessions are intact.
    tables = {
        row[0]
        for row in _query(db_path, "SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {
        "sessions",
        "session_tool_stats",
        "session_events",
    } <= tables
    assert "session_bindings" not in tables
    ids = {s.session_id for s in service.list_sessions(PRINCIPAL)}
    assert ids == {sid, second_sid}
    assert service.snapshot(PRINCIPAL, sid).label == injection_label


@pytest.mark.asyncio
async def test_context_depth_and_size_validation(tmp_path: Path, built_repo: Path):
    app, _service, _db = _make_env(tmp_path, built_repo)

    # 5 nested object levels exceeds MAX_CONTEXT_DEPTH (4).
    deep: dict[str, Any] = {"leaf": 1}
    for _ in range(4):
        deep = {"n": deep}
    # root depth 1 + 5 dict levels -> depth 6, rejected
    res = await app.call_tool("batho_session", {"action": "start", "context": deep})
    assert res.is_error
    assert res.structured_content["error_type"] == CLIENT_ERROR
    assert "nesting exceeds 4 levels" in res.structured_content["message"]

    # 4 object levels are accepted.
    ok_depth: dict[str, Any] = {"leaf": 1}
    for _ in range(3):
        ok_depth = {"n": ok_depth}
    ok = await app.call_tool("batho_session", {"action": "start", "context": ok_depth})
    assert not ok.is_error
    assert ok.structured_content["session"]["context"] == ok_depth

    # Oversized context is rejected against max_context_bytes (8192 default).
    big = await app.call_tool(
        "batho_session",
        {"action": "start", "context": {"payload": "a" * 8_200}},
    )
    assert big.is_error
    assert big.structured_content["error_type"] == CLIENT_ERROR
    assert "8192 bytes" in big.structured_content["message"]

    # Oversized keys are rejected (MAX_CONTEXT_KEY_CHARS = 64).
    long_key = await app.call_tool(
        "batho_session",
        {"action": "start", "context": {"k" * 65: "v"}},
    )
    assert long_key.is_error
    assert long_key.structured_content["error_type"] == CLIENT_ERROR
    assert "64" in long_key.structured_content["message"]

    # Non-dict context / non-scalar leaf values are rejected.
    non_scalar = await app.call_tool(
        "batho_session",
        {"action": "start", "context": {"items": [1, 2, 3]}},
    )
    assert non_scalar.is_error
    assert non_scalar.structured_content["error_type"] == CLIENT_ERROR
    assert "scalar leaves" in non_scalar.structured_content["message"]

    # Custom max_context_bytes from McpSessionsConfig is enforced.
    small_dir = tmp_path / "small"
    small_dir.mkdir()
    small_app, _small_service, _small_db = _make_env(
        small_dir, built_repo, config_kwargs={"max_context_bytes": 64}
    )
    too_big_small = await small_app.call_tool(
        "batho_session",
        {"action": "start", "context": {"payload": "a" * 100}},
    )
    assert too_big_small.is_error
    assert "64 bytes" in too_big_small.structured_content["message"]
