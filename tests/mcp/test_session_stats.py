"""ST-7 per-call session stats/events tests (SR-2 / task-50)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from batho.core.config.models import McpSessionsConfig
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.mcp.sessions import (
    SessionService,
    compute_args_hash,
    local_principal,
)
from batho.orchestrator.build import BuildOptions, run_build

BASE = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
PRINCIPAL = local_principal()


@pytest.fixture(scope="module")
def built_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("session_stats") / "sample_repo"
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


def _make_env(
    tmp_path: Path,
    repo: Path,
    *,
    store_path: Path | None = None,
    config_kwargs: dict[str, Any] | None = None,
) -> tuple[Any, SessionService, Path]:
    store = store_path or (tmp_path / "sessions.db")
    registry_path = tmp_path / "mcp-repos.json"
    registry = RepoRegistry(config_path=registry_path)
    registry.add("sample", str(repo))
    cfg_kwargs: dict[str, Any] = {"store_path": str(store)}
    if config_kwargs:
        cfg_kwargs.update(config_kwargs)
    service = SessionService(
        config=McpSessionsConfig(**cfg_kwargs),
        root=tmp_path,
        clock=lambda: BASE,
    )
    app = create_app(
        root=str(tmp_path),
        registry_path=registry_path,
        registry=registry,
        disabled_tools=set(),
        session_service=service,
    )
    return app, service, store


def _rows(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _dump_db_text(db_path: Path) -> str:
    conn = sqlite3.connect(str(db_path))
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        ]
        chunks = []
        for table in tables:
            for row in conn.execute(f"SELECT * FROM {table}").fetchall():
                chunks.append(json.dumps(list(row), default=str))
        return "\n".join(chunks)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_stats_events_and_status_read_only(
    tmp_path: Path, built_repo: Path
):
    app, service, db_path = _make_env(tmp_path, built_repo)
    started = await app.call_tool(
        "batho_session", {"action": "start", "label": "stats", "repo": "sample"}
    )
    assert not started.is_error
    sid = started.structured_content["session"]["session_id"]

    ok = await app.call_tool("graph_overview", {})
    assert not ok.is_error
    assert ok.structured_content["meta"]["resolved_via"] == "session"
    err = await app.call_tool("graph_overview", {"repo": "ghost"})
    assert err.is_error
    listed = await app.call_tool("list_repos", {})
    assert not listed.is_error

    stats_rows = _rows(
        db_path,
        "SELECT tool_name, count, error_count, total_duration_ms, last_called_at "
        "FROM session_tool_stats WHERE session_id = ? ORDER BY tool_name",
        (sid,),
    )
    by_tool = {row["tool_name"]: row for row in stats_rows}
    assert set(by_tool) == {"graph_overview", "list_repos"}
    assert by_tool["graph_overview"]["count"] == 2
    assert by_tool["graph_overview"]["error_count"] == 1
    assert by_tool["graph_overview"]["total_duration_ms"] >= 0
    assert by_tool["graph_overview"]["last_called_at"] is not None
    assert by_tool["list_repos"]["count"] == 1
    assert by_tool["list_repos"]["error_count"] == 0

    event_rows = _rows(
        db_path,
        "SELECT event, payload_json FROM session_events WHERE session_id = ? ORDER BY event_id",
        (sid,),
    )
    names = [row["event"] for row in event_rows]
    assert names[:2] == ["created", "repo_bound"]
    assert names.count("tool_called") == 3
    tool_payloads = [
        json.loads(row["payload_json"])
        for row in event_rows
        if row["event"] == "tool_called"
    ]
    for payload in tool_payloads:
        assert set(payload) == {"tool", "duration_ms", "is_error", "args_hash"}
        assert isinstance(payload["args_hash"], str)
        assert len(payload["args_hash"]) == 16
        assert all(ch in "0123456789abcdef" for ch in payload["args_hash"])
    hashes = {(p["tool"], p["args_hash"]) for p in tool_payloads}
    assert ("graph_overview", compute_args_hash({})) in hashes
    assert ("graph_overview", compute_args_hash({"repo": "ghost"})) in hashes
    assert ("list_repos", compute_args_hash({})) in hashes
    assert sum(1 for p in tool_payloads if p["is_error"]) == 1

    status = await app.call_tool(
        "batho_session_status",
        {"session_id": sid, "include_stats": True, "include_events": 100},
    )
    assert not status.is_error
    sc = status.structured_content
    stats = sc["session"]["stats"]
    assert stats["tool_calls"] == 3
    assert stats["errors"] == 1
    assert stats["by_tool"]["graph_overview"]["count"] == 2
    assert stats["by_tool"]["graph_overview"]["error_count"] == 1
    assert stats["by_tool"]["list_repos"]["count"] == 1
    assert "batho_session" not in stats["by_tool"]
    assert "batho_session_status" not in stats["by_tool"]
    assert stats["first_tool_at"] is not None
    assert stats["last_tool_at"] is not None
    assert sc["session"]["resolved_via"] == "session"
    snap_obs = service.snapshot(PRINCIPAL, sid, include_stats=True)
    assert snap_obs.observed_resolved_via == "session"
    assert isinstance(snap_obs.observed_artifact_generation, int)

    # Status reads are strictly read-only: no revision/mtime changes.
    before = service.snapshot(PRINCIPAL, sid, include_events=100, include_stats=True)
    db_stat_before = db_path.stat().st_mtime_ns
    for args in (
        {"session_id": sid, "include_events": 100, "include_stats": True},
        {"view": "all"},
        {},
    ):
        res = await app.call_tool("batho_session_status", args)
        assert not res.is_error
    after = service.snapshot(PRINCIPAL, sid, include_events=100, include_stats=True)
    assert after.revision == before.revision
    assert after.last_seen_at == before.last_seen_at
    assert after.updated_at == before.updated_at
    assert after.events == before.events
    assert after.stats == before.stats
    assert db_path.stat().st_mtime_ns == db_stat_before


@pytest.mark.asyncio
async def test_args_hash_only_no_secrets_or_results_in_store(
    tmp_path: Path, built_repo: Path
):
    app, _service, db_path = _make_env(tmp_path, built_repo)
    started = await app.call_tool(
        "batho_session", {"action": "start", "label": "redaction"}
    )
    sid = started.structured_content["session"]["session_id"]

    secret_args = {"query": "SECRET-SEARCH-TOKEN-xyz"}
    res = await app.call_tool("search_entities", secret_args)
    assert not res.is_error
    overview = await app.call_tool("graph_overview", {})
    result_text = overview.content[0].text
    run_id = overview.structured_content["overview"]["stats"]["run_id"]

    assert secret_args["query"] not in _dump_db_text(db_path)
    assert run_id not in _dump_db_text(db_path)
    assert result_text[:40] not in _dump_db_text(db_path)

    event_rows = _rows(
        db_path,
        "SELECT payload_json FROM session_events WHERE session_id = ? AND event = 'tool_called'",
        (sid,),
    )
    payloads = [json.loads(row["payload_json"]) for row in event_rows]
    search_payload = next(p for p in payloads if p["tool"] == "search_entities")
    assert search_payload["args_hash"] == compute_args_hash(secret_args)
    assert "SECRET-SEARCH-TOKEN-xyz" not in json.dumps(payloads)

    # Only the hash was persisted — never the raw argument value.
    raw_payloads = "\n".join(str(row["payload_json"]) for row in event_rows)
    assert "SECRET-SEARCH-TOKEN-xyz" not in raw_payloads
    assert "query" not in raw_payloads


@pytest.mark.asyncio
async def test_recording_failure_does_not_change_tool_result(
    tmp_path: Path, built_repo: Path, monkeypatch: pytest.MonkeyPatch
):
    app, service, db_path = _make_env(tmp_path, built_repo)
    started = await app.call_tool(
        "batho_session", {"action": "start", "label": "failure"}
    )
    sid = started.structured_content["session"]["session_id"]
    baseline = await app.call_tool("graph_overview", {})
    assert not baseline.is_error

    calls = {"n": 0}
    original = service.record_tool_call

    def boom(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        raise RuntimeError("recording exploded")

    monkeypatch.setattr(service, "record_tool_call", boom)
    again = await app.call_tool("graph_overview", {})
    assert calls["n"] == 1
    assert not again.is_error
    assert again.structured_content == baseline.structured_content
    assert again.content[0].text == baseline.content[0].text
    row = _rows(
        db_path,
        "SELECT count FROM session_tool_stats WHERE session_id = ? AND tool_name = 'graph_overview'",
        (sid,),
    )
    assert row[0]["count"] == 1
    monkeypatch.setattr(service, "record_tool_call", original)


@pytest.mark.asyncio
async def test_tool_exception_recorded_as_error_and_result_unchanged(
    tmp_path: Path, built_repo: Path, monkeypatch: pytest.MonkeyPatch
):
    app, service, db_path = _make_env(tmp_path, built_repo)
    started = await app.call_tool(
        "batho_session", {"action": "start", "label": "errors", "repo": "sample"}
    )
    sid = started.structured_content["session"]["session_id"]

    from batho.mcp._support import McpAppContext

    def explode(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("SECRET-INTERNAL-EXCEPTION")

    monkeypatch.setattr(McpAppContext, "resolve_repo", explode)
    res = await app.call_tool("graph_overview", {})
    assert res.is_error
    assert res.structured_content["error_type"] == "server_error"
    assert "SECRET-INTERNAL-EXCEPTION" not in _dump_db_text(db_path)

    snap = service.snapshot(
        PRINCIPAL, sid, include_stats=True, include_events=50
    )
    assert snap.stats.errors == 1
    assert snap.stats.by_tool["graph_overview"].error_count == 1
    assert "SECRET-INTERNAL-EXCEPTION" not in json.dumps(
        [e.payload for e in snap.events], default=str
    )


@pytest.mark.asyncio
async def test_store_unavailable_middleware_noops(tmp_path: Path, built_repo: Path):
    bad_store = tmp_path / "not_a_file"
    bad_store.mkdir()
    app, service, _store = _make_env(
        tmp_path, built_repo, store_path=bad_store
    )
    assert service.available is False

    overview = await app.call_tool("graph_overview", {})
    assert not overview.is_error
    assert overview.structured_content["meta"]["resolved_via"] == "sole_artifact"
    again = await app.call_tool("graph_overview", {})
    assert not again.is_error
    assert again.structured_content["meta"]["resolved_via"] == "sole_artifact"

    status = await app.call_tool("batho_session_status", {})
    assert status.is_error
    assert status.structured_content["error_type"] != ""
