"""tests/integration/mcp/test_mcp_session_lifecycle_status_views_order_events_stats_and_read_only.py — behaviour-split from tests/integration/mcp/test_mcp_session_lifecycle.py."""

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
from tests.integration.mcp.test_mcp_session_lifecycle import _make_env
from tests.integration.mcp.test_mcp_session_lifecycle import _parse_ts
from tests.integration.mcp.test_mcp_session_lifecycle import _snap_after
from tests.integration.mcp.test_mcp_session_lifecycle import built_repo

BASE = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)

PRINCIPAL = local_principal()

OTHER_PRINCIPAL = "local:fedcba9876543210"





@pytest.mark.asyncio
async def test_status_views_order_events_stats_and_read_only(
    tmp_path: Path, built_repo: Path
):
    clock: list[datetime] = [BASE]
    app, service, _registry, _clock = _make_env(tmp_path, built_repo, clock_box=clock)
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
    assert (
        bad_view.is_error and bad_view.structured_content["error_type"] == CLIENT_ERROR
    )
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
        "ctx-value" not in str(e["payload"]) and "ctx-value" not in str(e["event"])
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
    prev = await app.call_tool("batho_session_status", {"session_id": second_id})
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

        status = await app.call_tool("batho_session_status", {"session_id": sid})
        assert status.is_error
        assert status.structured_content["message"] == "session not found"
        listed = await app.call_tool("batho_session_status", {"view": "all"})
        assert not listed.is_error
        assert listed.structured_content["sessions"] == []
    finally:
        reset_session_context(token)
    assert service.snapshot(PRINCIPAL, sid).state == "active"
