"""ST-4 session lifecycle tests for batho_session / batho_session_status."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from batho import __version__
from batho.core.config.models import McpSessionsConfig
from batho.mcp.errors import CLIENT_ERROR
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.mcp.sessions import (
    SessionService,
    is_valid_session_id,
    local_principal,
    set_session_context,
)
from batho.orchestrator.build import BuildOptions, run_build

BASE = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
PRINCIPAL = local_principal()
OTHER_PRINCIPAL = "local:fedcba9876543210"


@pytest.fixture(scope="module")
def built_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("session_lifecycle") / "sample_repo"
    root.mkdir()
    (root / "main.py").write_text(
        "from utils import helper\n\n\ndef main():\n    return helper()\n",
        encoding="utf-8",
    )
    (root / "utils.py").write_text(
        "def helper():\n    return 1\n", encoding="utf-8"
    )
    result = run_build(BuildOptions(root=root, force_full=True, max_workers=1))
    assert result.success, f"Fixture build failed: {result.warnings}"
    return root


def _make_env(
    tmp_path: Path,
    repo: Path | None = None,
    *,
    repos: dict[str, Path] | None = None,
    config_kwargs: dict[str, Any] | None = None,
    clock_box: list[datetime] | None = None,
    with_repos: bool = True,
) -> tuple[Any, SessionService, RepoRegistry, list[datetime]]:
    clock = clock_box if clock_box is not None else [BASE]
    db_path = tmp_path / "mcp-sessions.db"
    cfg_kwargs: dict[str, Any] = {"store_path": str(db_path)}
    if config_kwargs:
        cfg_kwargs.update(config_kwargs)
    config = McpSessionsConfig(**cfg_kwargs)
    registry_path = tmp_path / "mcp-repos.json"
    registry = RepoRegistry(config_path=registry_path)
    if with_repos:
        entries = repos if repos is not None else {"sample": repo}
        for name, path in (entries or {}).items():
            registry.add(name, str(path))
    service = SessionService(config=config, root=tmp_path, clock=lambda: clock[0])
    app = create_app(
        root=str(tmp_path),
        registry_path=registry_path,
        disabled_tools=set(),
        session_service=service,
    )
    return app, service, registry, clock


def _parse_ts(value: str) -> datetime:
    text = value.replace("Z", "+00:00")
    return datetime.fromisoformat(text)


def _snap_after(service: SessionService, sid: str, **kwargs: Any):
    return service.snapshot(PRINCIPAL, sid, **kwargs)


@pytest.mark.asyncio
async def test_start_resume_set_repo_end_transitions(tmp_path: Path, built_repo: Path):
    app, service, _registry, _clock = _make_env(tmp_path, built_repo)
    started = await app.call_tool(
        "batho_session",
        {
            "action": "start",
            "label": "demo session",
            "repo": "sample",
            "context": {"phase": "build", "depth": {"n": 2}},
            "ttl_seconds": 3600,
        },
    )
    assert not started.is_error, started.content[0].text
    sc = started.structured_content
    assert sc["ok"] is True
    assert sc["action"] == "start"
    assert sc["idempotent_replay"] is False
    assert sc["already_closed"] is False
    assert sc["meta"] == {
        "server_version": __version__,
        "session_store": "active",
        "schema_version": 2,
    }
    session = sc["session"]
    sid = session["session_id"]
    assert is_valid_session_id(sid)
    assert session["state"] == "active"
    assert session["explicit"] is True
    assert session["label"] == "demo session"
    assert session["workspace_root"] == str(tmp_path.resolve())
    assert session["active_repo"] == "sample"
    assert session["active_repo_has_artifact"] is True
    assert session["active_repo_warning"] is None
    assert session["resolved_via"] == "session"
    assert isinstance(session["artifact_generation"], int)
    assert session["context"] == {"phase": "build", "depth": {"n": 2}}
    assert session["client_info"] is None
    assert session["closed_at"] is None
    assert session["close_reason"] is None
    assert session["revision"] == 1
    assert session["stats"] == {
        "tool_calls": 0,
        "by_tool": {},
        "errors": 0,
        "first_tool_at": None,
        "last_tool_at": None,
    }
    assert _parse_ts(session["expires_at"]) - _parse_ts(session["created_at"]) == timedelta(
        seconds=3600
    )
    assert "Session started" in started.content[0].text
    assert sid in started.content[0].text

    status = await app.call_tool(
        "batho_session_status", {"include_events": 10, "include_stats": True}
    )
    assert not status.is_error
    st = status.structured_content
    assert st["ok"] is True and st["view"] == "current"
    assert st["session"]["session_id"] == sid
    assert [e["event"] for e in st["session"]["events"]] == ["created", "repo_bound"]
    assert st["session"]["events"][1]["payload"] == {"repo": "sample"}
    eff = st["effective_resolution"]
    assert eff["repo"] == "sample"
    assert eff["resolved_via"] == "session"
    assert eff["artifact_generation"] == session["artifact_generation"]
    assert [e["via"] for e in eff["ladder_entries"]] == [
        "sticky",
        "sole_artifact",
        "most_recent",
        "root_fallback",
    ]
    server = st["server"]
    assert server["sticky_default"] is None
    assert server["sessions_enabled"] is True
    assert server["store_schema_version"] == 2
    assert server["transport"] == "stdio"
    assert server["config"]["idle_ttl_seconds"] == 86_400
    assert server["config"]["max_active_sessions"] == 200
    assert server["config"]["store_path"] == str(tmp_path / "mcp-sessions.db")

    # set_repo changes active repo and records event; unchanged repeat is idempotent.
    switched = await app.call_tool(
        "batho_session", {"action": "set_repo", "repo": "sample"}
    )
    assert not switched.is_error
    # same value -> no revision bump, no new event
    assert switched.structured_content["session"]["revision"] == 1
    events_after = _snap_after(service, sid, include_events=10).events
    assert [e.event for e in events_after] == ["created", "repo_bound"]

    cleared = await app.call_tool(
        "batho_session", {"action": "set_repo", "repo": None}
    )
    assert not cleared.is_error
    cleared_sc = cleared.structured_content
    assert cleared_sc["session"]["active_repo"] is None
    assert cleared_sc["session"]["resolved_via"] in {"sole_artifact", "most_recent"}
    assert cleared_sc["session"]["revision"] == 2
    events_after = _snap_after(service, sid, include_events=10).events
    assert events_after[-1].event == "repo_cleared"

    rebind = await app.call_tool(
        "batho_session", {"action": "set_repo", "repo": "sample"}
    )
    assert not rebind.is_error
    assert rebind.structured_content["session"]["active_repo"] == "sample"
    assert rebind.structured_content["session"]["resolved_via"] == "session"

    ended = await app.call_tool(
        "batho_session", {"action": "end", "reason": "work complete"}
    )
    assert not ended.is_error
    end_sc = ended.structured_content
    assert end_sc["action"] == "end"
    assert end_sc["already_closed"] is False
    assert end_sc["session"]["state"] == "closed"
    assert end_sc["session"]["closed_at"] is not None
    assert end_sc["session"]["close_reason"] == "work complete"
    assert end_sc["session"]["revision"] == 4
    assert "Session ended" in ended.content[0].text
    assert "work complete" in ended.content[0].text

    already = await app.call_tool(
        "batho_session", {"action": "end", "session_id": sid}
    )
    assert not already.is_error
    assert already.structured_content["already_closed"] is True
    assert already.structured_content["session"]["revision"] == 4
    assert "already closed" in already.content[0].text

    status_closed = await app.call_tool(
        "batho_session_status", {"session_id": sid, "include_events": 20}
    )
    assert not status_closed.is_error
    assert status_closed.structured_content["session"]["state"] == "closed"
    assert status_closed.structured_content["session"]["events"][-1]["event"] == "closed"
    assert (
        status_closed.structured_content["effective_resolution"]["resolved_via"]
        != "session"
    )

    for action, args in (
        ("resume", {"action": "resume", "session_id": sid}),
        ("set_repo", {"action": "set_repo", "session_id": sid, "repo": "sample"}),
    ):
        res = await app.call_tool("batho_session", args)
        assert res.is_error, action
        err = res.structured_content
        assert err["error_type"] == CLIENT_ERROR
        assert "closed" in err["message"]
        assert err["details"] == {"state": "closed"}
        assert 'action="start"' in err["hint"]


@pytest.mark.asyncio
async def test_idempotency_replay_and_closed_replay(tmp_path: Path, built_repo: Path):
    app, service, _registry, _clock = _make_env(tmp_path, built_repo)

    first = await app.call_tool(
        "batho_session",
        {
            "action": "start",
            "label": "first",
            "repo": "sample",
            "idempotency_key": "idem-1",
        },
    )
    assert not first.is_error
    sid = first.structured_content["session"]["session_id"]
    assert first.structured_content["idempotent_replay"] is False

    replay = await app.call_tool(
        "batho_session",
        {
            "action": "start",
            "label": "second",
            "idempotency_key": "idem-1",
        },
    )
    assert not replay.is_error
    replay_sc = replay.structured_content
    assert replay_sc["idempotent_replay"] is True
    assert replay_sc["session"]["session_id"] == sid
    assert replay_sc["session"]["label"] == "first"
    assert replay_sc["session"]["revision"] == 1
    assert "already exists" in replay.content[0].text
    assert len(service.list_sessions(PRINCIPAL)) == 1

    # The replay stayed bound to the current connection.
    status = await app.call_tool("batho_session_status", {})
    assert status.structured_content["session"]["session_id"] == sid

    await app.call_tool("batho_session", {"action": "end", "session_id": sid})
    closed_replay = await app.call_tool(
        "batho_session", {"action": "start", "idempotency_key": "idem-1"}
    )
    assert not closed_replay.is_error
    assert closed_replay.structured_content["idempotent_replay"] is True
    assert closed_replay.structured_content["session"]["session_id"] == sid
    assert closed_replay.structured_content["session"]["state"] == "closed"
    assert len(service.list_sessions(PRINCIPAL)) == 1

    # Closed replay must not bind a closed session to the connection.
    unbound = await app.call_tool("batho_session_status", {})
    assert unbound.is_error
    assert "no current session is bound" in unbound.structured_content["message"]


@pytest.mark.asyncio
async def test_start_validation_bounds_and_unknown_repo(
    tmp_path: Path, built_repo: Path
):
    missing_dir = tmp_path / "missing_repo"
    missing_dir.mkdir()
    app, service, _registry, _clock = _make_env(
        tmp_path,
        repos={"sample": built_repo, "unbuilt": missing_dir},
    )

    unknown = await app.call_tool(
        "batho_session", {"action": "start", "repo": "ghost"}
    )
    assert unknown.is_error
    sc = unknown.structured_content
    assert sc["error_type"] == CLIENT_ERROR
    assert "not found in registry" in sc["message"]
    assert "list_repos" in sc["hint"]
    assert "sample" in sc["hint"] and "unbuilt" in sc["hint"]
    assert service.list_sessions(PRINCIPAL) == []

    # No-artifact registry entries are allowed with a warning.
    unbuilt = await app.call_tool(
        "batho_session", {"action": "start", "repo": "unbuilt"}
    )
    assert not unbuilt.is_error
    s_unbuilt = unbuilt.structured_content["session"]
    assert s_unbuilt["active_repo"] == "unbuilt"
    assert s_unbuilt["active_repo_has_artifact"] is False
    assert s_unbuilt["active_repo_warning"] == (
        "the active repo has no artifact; zero-argument calls fall through the ladder"
    )
    assert s_unbuilt["resolved_via"] != "session"
    assert "warning" in unbuilt.content[0].text.lower()

    bad_label = await app.call_tool(
        "batho_session", {"action": "start", "label": "x" * 121}
    )
    assert bad_label.is_error
    assert bad_label.structured_content["error_type"] == CLIENT_ERROR
    assert "120" in bad_label.structured_content["message"]

    bad_chars = await app.call_tool(
        "batho_session", {"action": "start", "label": "bad\nlabel"}
    )
    assert bad_chars.is_error
    assert "printable" in bad_chars.structured_content["message"]

    big_context = await app.call_tool(
        "batho_session",
        {"action": "start", "context": {"blob": "x" * 9_000}},
    )
    assert big_context.is_error
    assert "8192" in big_context.structured_content["message"]

    deep: dict[str, Any] = {"leaf": 1}
    for _ in range(6):
        deep = {"n": deep}
    deep_context = await app.call_tool(
        "batho_session", {"action": "start", "context": deep}
    )
    assert deep_context.is_error
    assert "nesting" in deep_context.structured_content["message"]

    list_context = await app.call_tool(
        "batho_session", {"action": "start", "context": {"bad": [1, 2]}}
    )
    assert list_context.is_error
    assert list_context.structured_content["error_type"] == CLIENT_ERROR

    long_key = await app.call_tool(
        "batho_session",
        {"action": "start", "idempotency_key": "k" * 129},
    )
    assert long_key.is_error
    assert "128" in long_key.structured_content["message"]
    empty_key = await app.call_tool(
        "batho_session", {"action": "start", "idempotency_key": ""}
    )
    assert empty_key.is_error
    assert empty_key.structured_content["error_type"] == CLIENT_ERROR

    # TTL clamps: minimum 60s, maximum max_ttl_seconds (604800s).
    low_ttl = await app.call_tool(
        "batho_session", {"action": "start", "ttl_seconds": 1}
    )
    assert not low_ttl.is_error
    low_s = low_ttl.structured_content["session"]
    assert _parse_ts(low_s["expires_at"]) - _parse_ts(low_s["created_at"]) == timedelta(
        seconds=60
    )
    high_ttl = await app.call_tool(
        "batho_session", {"action": "start", "ttl_seconds": 10**9}
    )
    assert not high_ttl.is_error
    high_s = high_ttl.structured_content["session"]
    assert _parse_ts(high_s["expires_at"]) - _parse_ts(
        high_s["created_at"]
    ) == timedelta(seconds=604_800)

    long_reason = await app.call_tool(
        "batho_session",
        {
            "action": "end",
            "session_id": high_s["session_id"],
            "reason": "r" * 201,
        },
    )
    assert long_reason.is_error
    assert long_reason.structured_content["error_type"] == CLIENT_ERROR

    bad_action = await app.call_tool("batho_session", {"action": "bogus"})
    assert bad_action.is_error
    assert bad_action.structured_content["error_type"] == CLIENT_ERROR
    assert "Unknown action" in bad_action.structured_content["message"]

    resume_missing = await app.call_tool("batho_session", {"action": "resume"})
    assert resume_missing.is_error
    assert "required" in resume_missing.structured_content["message"]

    wrong_combo = await app.call_tool(
        "batho_session", {"action": "resume", "session_id": "ses_" + "0" * 32, "label": "x"}
    )
    assert wrong_combo.is_error
    assert "only valid for action='start'" in wrong_combo.structured_content["message"]

    start_with_id = await app.call_tool(
        "batho_session", {"action": "start", "session_id": "ses_" + "0" * 32}
    )
    assert start_with_id.is_error
    assert "not valid for action='start'" in start_with_id.structured_content["message"]

    ttl_end = await app.call_tool(
        "batho_session", {"action": "end", "ttl_seconds": 60}
    )
    assert ttl_end.is_error
    assert ttl_end.structured_content["error_type"] == CLIENT_ERROR

    reason_start = await app.call_tool(
        "batho_session", {"action": "start", "reason": "nope"}
    )
    assert reason_start.is_error
    assert reason_start.structured_content["error_type"] == CLIENT_ERROR


@pytest.mark.asyncio
async def test_max_active_pruning_and_refusal(tmp_path: Path, built_repo: Path):
    app, service, _registry, _clock = _make_env(
        tmp_path,
        built_repo,
        config_kwargs={"max_active_sessions": 2},
    )
    a = await app.call_tool("batho_session", {"action": "start", "label": "a"})
    b = await app.call_tool("batho_session", {"action": "start", "label": "b"})
    assert not a.is_error and not b.is_error
    a_id = a.structured_content["session"]["session_id"]
    b_id = b.structured_content["session"]["session_id"]

    refused = await app.call_tool("batho_session", {"action": "start", "label": "c"})
    assert refused.is_error
    sc = refused.structured_content
    assert sc["error_type"] == CLIENT_ERROR
    assert "maximum active sessions" in sc["message"]
    assert 'action="end"' in sc["hint"]
    assert {s.session_id for s in service.list_sessions(PRINCIPAL)} == {a_id, b_id}

    # Ending a session frees an active slot; retained closed history stays.
    await app.call_tool("batho_session", {"action": "end", "session_id": a_id})
    c = await app.call_tool("batho_session", {"action": "start", "label": "c"})
    assert not c.is_error
    c_id = c.structured_content["session"]["session_id"]
    remaining = {s.session_id for s in service.list_sessions(PRINCIPAL)}
    assert a_id in remaining
    assert remaining == {a_id, b_id, c_id}
    by_id = {s.session_id: s for s in service.list_sessions(PRINCIPAL)}
    assert by_id[a_id].state == "closed"
    assert by_id[b_id].state == "active"
    assert by_id[c_id].state == "active"

    # Active quota is still enforced while retained closed history remains.
    refused_again = await app.call_tool(
        "batho_session", {"action": "start", "label": "d"}
    )
    assert refused_again.is_error
    assert "maximum active sessions" in refused_again.structured_content["message"]
    assert {s.session_id for s in service.list_sessions(PRINCIPAL)} == {
        a_id,
        b_id,
        c_id,
    }


@pytest.mark.asyncio
async def test_unknown_and_foreign_indistinguishable(tmp_path: Path, built_repo: Path):
    app, service, _registry, _clock = _make_env(tmp_path, built_repo)
    local_started = await app.call_tool("batho_session", {"action": "start"})
    assert not local_started.is_error

    foreign = service.start(OTHER_PRINCIPAL, label="foreign")
    foreign_id = foreign.snapshot.session_id
    missing_id = "ses_" + "0" * 32
    invalid_id = "not-a-session-id"

    calls = [
        ("batho_session", {"action": "resume"}),
        ("batho_session", {"action": "set_repo", "repo": "sample"}),
        ("batho_session", {"action": "end"}),
        ("batho_session_status", {}),
    ]
    for tool_name, base_args in calls:
        foreign_args = dict(base_args)
        foreign_args["session_id"] = foreign_id
        missing_args = dict(base_args)
        missing_args["session_id"] = missing_id
        invalid_args = dict(base_args)
        invalid_args["session_id"] = invalid_id
        res_foreign = await app.call_tool(tool_name, foreign_args)
        res_missing = await app.call_tool(tool_name, missing_args)
        res_invalid = await app.call_tool(tool_name, invalid_args)
        for res in (res_foreign, res_missing, res_invalid):
            assert res.is_error
        assert res_foreign.structured_content == res_missing.structured_content
        assert res_foreign.structured_content == res_invalid.structured_content
        assert res_foreign.structured_content["error_type"] == CLIENT_ERROR
        assert res_foreign.structured_content["message"] == "session not found"
        assert "details" not in res_foreign.structured_content

    # The foreign session is untouched by all of those attempts.
    foreign_snap = service.snapshot(OTHER_PRINCIPAL, foreign_id)
    assert foreign_snap.state == "active"
    assert foreign_snap.active_repo is None

    # Local current session remained bound and intact.
    status = await app.call_tool("batho_session_status", {})
    assert not status.is_error
    assert status.structured_content["session"]["state"] == "active"


@pytest.mark.asyncio
async def test_status_views_order_events_stats_and_read_only(
    tmp_path: Path, built_repo: Path
):
    clock: list[datetime] = [BASE]
    app, service, _registry, _clock = _make_env(
        tmp_path, built_repo, clock_box=clock
    )
    a = await app.call_tool(
        "batho_session", {"action": "start", "label": "a", "repo": "sample"}
    )
    a_id = a.structured_content["session"]["session_id"]
    clock[0] = BASE + timedelta(seconds=10)
    b = await app.call_tool("batho_session", {"action": "start", "label": "b"})
    b_id = b.structured_content["session"]["session_id"]
    clock[0] = BASE + timedelta(seconds=20)
    c = await app.call_tool(
        "batho_session",
        {"action": "start", "label": "c", "context": {"secret": "ctx-value"}},
    )
    c_id = c.structured_content["session"]["session_id"]

    all_view = await app.call_tool("batho_session_status", {"view": "all"})
    assert not all_view.is_error
    av = all_view.structured_content
    assert av["ok"] is True and av["view"] == "all"
    assert [s["session_id"] for s in av["sessions"]] == [c_id, b_id, a_id]
    assert av["total"] == 3
    for summary in av["sessions"]:
        assert set(summary) == {
            "session_id",
            "label",
            "state",
            "explicit",
            "active_repo",
            "created_at",
            "last_seen_at",
            "expires_at",
            "tool_call_count",
        }
    assert av["server"]["sessions_enabled"] is True
    repeat = await app.call_tool("batho_session_status", {"view": "all"})
    assert repeat.structured_content == av

    # Invalid view and event bounds are client errors.
    bad_view = await app.call_tool("batho_session_status", {"view": "bogus"})
    assert bad_view.is_error and bad_view.structured_content["error_type"] == CLIENT_ERROR
    for bad_events in (-1, 101):
        res = await app.call_tool(
            "batho_session_status", {"include_events": bad_events}
        )
        assert res.is_error
        assert res.structured_content["error_type"] == CLIENT_ERROR
        assert "0 and 100" in res.structured_content["message"]

    # Stats populate sorted by tool and respect include_stats.
    service.record_tool_call(
        PRINCIPAL, c_id, "graph_overview", duration_ms=12, now=clock[0]
    )
    service.record_tool_call(
        PRINCIPAL,
        c_id,
        "batho_status",
        duration_ms=30,
        is_error=True,
        now=clock[0] + timedelta(seconds=1),
    )
    stats_on = await app.call_tool(
        "batho_session_status", {"session_id": c_id, "include_stats": True}
    )
    assert not stats_on.is_error
    stats = stats_on.structured_content["session"]["stats"]
    assert stats["tool_calls"] == 2
    assert "tool_call_count" not in stats_on.structured_content["session"]
    assert list(stats["by_tool"]) == ["batho_status", "graph_overview"]
    assert stats["by_tool"]["graph_overview"]["count"] == 1
    assert stats["by_tool"]["batho_status"]["error_count"] == 1
    assert stats["errors"] == 1
    assert stats["first_tool_at"] is not None
    assert stats["last_tool_at"] is not None

    stats_off = await app.call_tool(
        "batho_session_status", {"session_id": c_id, "include_stats": False}
    )
    assert not stats_off.is_error
    off_stats = stats_off.structured_content["session"]["stats"]
    assert off_stats["tool_calls"] == 2
    assert off_stats["by_tool"] == {}

    ctx_off = await app.call_tool(
        "batho_session_status",
        {"session_id": c_id, "include_context": False, "include_events": 2},
    )
    assert not ctx_off.is_error
    assert ctx_off.structured_content["session"]["context"] == {}
    events = ctx_off.structured_content["session"]["events"]
    assert len(events) == 2
    assert all(
        "ctx-value" not in str(e["payload"])
        and "ctx-value" not in str(e["event"])
        for e in events
    )
    assert ctx_off.structured_content["effective_resolution"]["repo"] == "sample"
    assert (
        ctx_off.structured_content["effective_resolution"]["resolved_via"]
        == "sole_artifact"
    )

    # status is strictly read-only: revision/last_seen/events don't change.
    before = service.snapshot(PRINCIPAL, c_id, include_events=50)
    for args in (
        {"session_id": c_id, "include_events": 50},
        {"view": "all"},
        {},
    ):
        await app.call_tool("batho_session_status", args)
    after = service.snapshot(PRINCIPAL, c_id, include_events=50)
    assert after.revision == before.revision
    assert after.last_seen_at == before.last_seen_at
    assert after.updated_at == before.updated_at
    assert len(after.events) == len(before.events)


@pytest.mark.asyncio
async def test_resume_rebinds_connection_and_detaches_previous(
    tmp_path: Path, built_repo: Path
):
    app, service, _registry, _clock = _make_env(tmp_path, built_repo)
    first = await app.call_tool("batho_session", {"action": "start", "label": "one"})
    first_id = first.structured_content["session"]["session_id"]
    second = await app.call_tool("batho_session", {"action": "start", "label": "two"})
    second_id = second.structured_content["session"]["session_id"]

    current = await app.call_tool("batho_session_status", {})
    assert current.structured_content["session"]["session_id"] == second_id

    resumed = await app.call_tool(
        "batho_session", {"action": "resume", "session_id": first_id}
    )
    assert not resumed.is_error
    assert resumed.structured_content["action"] == "resume"
    assert resumed.structured_content["session"]["session_id"] == first_id
    assert resumed.structured_content["session"]["state"] == "active"
    assert resumed.structured_content["session"]["revision"] == 2
    assert "Session resumed" in resumed.content[0].text

    current = await app.call_tool("batho_session_status", {})
    assert current.structured_content["session"]["session_id"] == first_id
    # The previous session remains active but detached from the connection.
    prev = await app.call_tool(
        "batho_session_status", {"session_id": second_id}
    )
    assert prev.structured_content["session"]["state"] == "active"

    # set_repo without session_id targets the rebound current session only.
    set_repo = await app.call_tool(
        "batho_session", {"action": "set_repo", "repo": "sample"}
    )
    assert not set_repo.is_error
    assert set_repo.structured_content["session"]["session_id"] == first_id
    assert service.snapshot(PRINCIPAL, second_id).active_repo is None

    await app.call_tool("batho_session", {"action": "end"})
    no_bound = await app.call_tool("batho_session_status", {})
    assert no_bound.is_error
    assert "no current session is bound" in no_bound.structured_content["message"]
    set_no_bound = await app.call_tool(
        "batho_session", {"action": "set_repo", "repo": "sample"}
    )
    assert set_no_bound.is_error
    assert set_no_bound.structured_content["error_type"] == CLIENT_ERROR
    assert 'action="start"' in set_no_bound.structured_content["hint"]

    # Resume the still-active second session and rebind.
    resumed2 = await app.call_tool(
        "batho_session", {"action": "resume", "session_id": second_id}
    )
    assert not resumed2.is_error
    current = await app.call_tool("batho_session_status", {})
    assert current.structured_content["session"]["session_id"] == second_id

    # A fresh app has no bound session and no sessions for this principal.
    fresh_tmp = tmp_path / "fresh"
    fresh_tmp.mkdir()
    fresh_app, _fresh_service, _reg, _clock = _make_env(
        fresh_tmp, built_repo, with_repos=False
    )
    fresh_status = await fresh_app.call_tool("batho_session_status", {})
    assert fresh_status.is_error
    assert fresh_status.structured_content["error_type"] == CLIENT_ERROR
    assert "no current session is bound" in fresh_status.structured_content["message"]
    assert 'action="start"' in fresh_status.structured_content["hint"]
    fresh_all = await fresh_app.call_tool("batho_session_status", {"view": "all"})
    assert not fresh_all.is_error
    assert fresh_all.structured_content["sessions"] == []
    assert fresh_all.structured_content["total"] == 0
    assert fresh_all.structured_content["server"]["sticky_default"] is None


@pytest.mark.asyncio
async def test_foreign_context_principal_cannot_see_local_session(
    tmp_path: Path, built_repo: Path
):
    app, service, _registry, _clock = _make_env(tmp_path, built_repo)
    started = await app.call_tool("batho_session", {"action": "start"})
    sid = started.structured_content["session"]["session_id"]

    token = set_session_context({"principal_id": OTHER_PRINCIPAL})
    try:
        from batho.mcp.sessions import reset_session_context

        status = await app.call_tool(
            "batho_session_status", {"session_id": sid}
        )
        assert status.is_error
        assert status.structured_content["message"] == "session not found"
        listed = await app.call_tool("batho_session_status", {"view": "all"})
        assert not listed.is_error
        assert listed.structured_content["sessions"] == []
    finally:
        reset_session_context(token)
    assert service.snapshot(PRINCIPAL, sid).state == "active"
