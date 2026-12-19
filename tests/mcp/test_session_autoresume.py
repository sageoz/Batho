"""ST-6 stdio auto-resume tests (SR-2 / task-50)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from batho.core.config.models import McpSessionsConfig
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.mcp.sessions import (
    SessionService,
    local_principal,
    reset_session_context,
    set_session_context,
)
from batho.mcp.tools import _SessionMiddleware
from batho.orchestrator.build import BuildOptions, run_build

BASE = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
PRINCIPAL = local_principal()
OTHER_PRINCIPAL = "local:fedcba9876543210"


@pytest.fixture(scope="module")
def built_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("session_autoresume") / "sample_repo"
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


def _seed_env(
    tmp_path: Path,
    repo: Path,
    *,
    workspace: Path,
    store_path: Path,
    clock: list[datetime] | None = None,
    config_kwargs: dict[str, Any] | None = None,
) -> tuple[SessionService, Path]:
    registry_path = tmp_path / "mcp-repos.json"
    registry = RepoRegistry(config_path=registry_path)
    registry.add("sample", str(repo))
    cfg_kwargs: dict[str, Any] = {"store_path": str(store_path)}
    if config_kwargs:
        cfg_kwargs.update(config_kwargs)
    box = clock if clock is not None else [BASE]
    service = SessionService(
        config=McpSessionsConfig(**cfg_kwargs),
        root=workspace,
        clock=lambda: box[0],
    )
    return service, registry_path


def _app(
    workspace: Path,
    registry_path: Path,
    service: SessionService,
) -> Any:
    return create_app(
        root=str(workspace),
        registry_path=registry_path,
        disabled_tools=set(),
        session_service=service,
    )


@pytest.mark.asyncio
async def test_auto_resume_ordering_principal_workspace_and_explicit_tie(
    tmp_path: Path, built_repo: Path
):
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    store = tmp_path / "sessions.db"
    seed, registry_path = _seed_env(
        tmp_path, built_repo, workspace=ws1, store_path=store
    )

    older = seed.start(
        PRINCIPAL,
        workspace_root=str(ws1),
        label="older",
        explicit=True,
        active_repo="sample",
        now=BASE - timedelta(minutes=30),
    ).snapshot.session_id
    implicit_tie = seed.start(
        PRINCIPAL,
        workspace_root=str(ws1),
        label="implicit",
        explicit=False,
        active_repo="sample",
        now=BASE - timedelta(minutes=5),
    ).snapshot.session_id
    explicit_tie = seed.start(
        PRINCIPAL,
        workspace_root=str(ws1),
        label="explicit",
        explicit=True,
        active_repo="sample",
        now=BASE - timedelta(minutes=5),
    ).snapshot.session_id
    other_ws = seed.start(
        PRINCIPAL,
        workspace_root=str(ws2),
        label="other-ws",
        explicit=True,
        active_repo="sample",
        now=BASE - timedelta(minutes=1),
    ).snapshot.session_id
    other_principal = seed.start(
        OTHER_PRINCIPAL,
        workspace_root=str(ws1),
        label="other-principal",
        explicit=True,
        active_repo="sample",
        now=BASE - timedelta(seconds=30),
    ).snapshot.session_id

    fresh, _ = _seed_env(
        tmp_path,
        built_repo,
        workspace=ws1,
        store_path=store,
        clock=[BASE],
    )
    candidate = fresh.candidate_resume_session(PRINCIPAL, str(ws1))
    assert candidate is not None
    assert candidate.session_id == explicit_tie
    assert candidate.session_id != implicit_tie
    assert candidate.session_id not in {other_ws, older, other_principal}

    # Deterministic session_id tie-break when last_seen/created/explicit tie.
    tie_dir = tmp_path / "tie"
    tie_dir.mkdir()
    tie_store = tie_dir / "sessions.db"
    tie_service, _ = _seed_env(
        tie_dir, built_repo, workspace=ws1, store_path=tie_store, clock=[BASE]
    )
    tie_ids = [
        tie_service.start(
            PRINCIPAL,
            workspace_root=str(ws1),
            explicit=False,
            now=BASE - timedelta(minutes=5),
        ).snapshot.session_id
        for _ in range(3)
    ]
    tie_pick = tie_service.candidate_resume_session(PRINCIPAL, str(ws1))
    assert tie_pick is not None
    assert tie_pick.session_id == min(tie_ids)

    app = _app(ws1, registry_path, fresh)
    res = await app.call_tool("graph_overview", {})
    assert not res.is_error
    assert res.structured_content["meta"]["resolved_via"] == "session"
    resumed = fresh.snapshot(PRINCIPAL, explicit_tie, include_events=50)
    assert [e.event for e in resumed.events].count("auto_resumed") == 1
    for untouched in (implicit_tie, older, other_ws, other_principal):
        principal = OTHER_PRINCIPAL if untouched == other_principal else PRINCIPAL
        events = fresh.snapshot(principal, untouched, include_events=50).events
        assert "auto_resumed" not in [e.event for e in events]


@pytest.mark.asyncio
async def test_auto_resume_disabled_records_implicit_without_restoring(
    tmp_path: Path, built_repo: Path
):
    ws = tmp_path / "ws"
    ws.mkdir()
    store = tmp_path / "sessions.db"
    seed, registry_path = _seed_env(
        tmp_path, built_repo, workspace=ws, store_path=store
    )
    explicit_id = seed.start(
        PRINCIPAL,
        workspace_root=str(ws),
        label="work",
        explicit=True,
        active_repo="sample",
        context={"phase": "build"},
        now=BASE - timedelta(minutes=10),
    ).snapshot.session_id

    fresh, _ = _seed_env(
        tmp_path,
        built_repo,
        workspace=ws,
        store_path=store,
        config_kwargs={"auto_resume": False},
    )
    app = _app(ws, registry_path, fresh)
    res = await app.call_tool("graph_overview", {})
    assert not res.is_error
    assert res.structured_content["meta"]["resolved_via"] == "sole_artifact"

    original = fresh.snapshot(PRINCIPAL, explicit_id, include_events=50, include_stats=True)
    assert original.state == "active"
    assert original.active_repo == "sample"
    assert original.context == {"phase": "build"}
    assert original.events == [] or all(
        e.event != "auto_resumed" for e in original.events
    )
    assert original.stats.tool_calls == 0

    sessions = fresh.list_sessions(PRINCIPAL)
    implicit = [s for s in sessions if s.session_id != explicit_id]
    assert len(implicit) == 1
    imp = fresh.snapshot(
        PRINCIPAL, implicit[0].session_id, include_stats=True, include_events=20
    )
    assert imp.explicit is False
    assert imp.label is None
    assert imp.active_repo is None
    assert imp.stats.tool_calls == 1
    assert [e.event for e in imp.events] == ["created", "tool_called"]
    assert imp.events[0].payload == {"implicit": True}


@pytest.mark.asyncio
async def test_non_stdio_transport_never_auto_resumes(
    tmp_path: Path, built_repo: Path
):
    ws = tmp_path / "ws"
    ws.mkdir()
    store = tmp_path / "sessions.db"
    seed, registry_path = _seed_env(
        tmp_path, built_repo, workspace=ws, store_path=store
    )
    explicit_id = seed.start(
        PRINCIPAL,
        workspace_root=str(ws),
        label="work",
        explicit=True,
        active_repo="sample",
        now=BASE - timedelta(minutes=10),
    ).snapshot.session_id

    fresh, _ = _seed_env(
        tmp_path, built_repo, workspace=ws, store_path=store
    )
    middleware = _SessionMiddleware(fresh, registry=None, default_root=str(ws))
    assert middleware._auto_resume_allowed(
        {"transport": "stdio", "principal_id": PRINCIPAL}
    )
    assert middleware._auto_resume_allowed(
        {"transport": "local", "principal_id": PRINCIPAL}
    )
    assert not middleware._auto_resume_allowed(
        {"transport": "http", "principal_id": PRINCIPAL}
    )
    assert not middleware._auto_resume_allowed(
        {"transport": "stdio", "principal_id": "tok:abc"}
    )

    app = _app(ws, registry_path, fresh)
    token = set_session_context(
        {
            "principal_id": PRINCIPAL,
            "transport": "http",
            "transport_session_id": "http-conn-1",
        }
    )
    try:
        res = await app.call_tool("graph_overview", {})
    finally:
        reset_session_context(token)
    assert not res.is_error
    assert res.structured_content["meta"]["resolved_via"] == "sole_artifact"

    original = fresh.snapshot(PRINCIPAL, explicit_id, include_events=50, include_stats=True)
    assert all(e.event != "auto_resumed" for e in original.events)
    assert original.stats.tool_calls == 0
    others = [s for s in fresh.list_sessions(PRINCIPAL) if s.session_id != explicit_id]
    assert len(others) == 1
    imp = fresh.snapshot(PRINCIPAL, others[0].session_id, include_stats=True)
    assert imp.explicit is False
    assert imp.active_repo is None
    assert imp.stats.tool_calls == 1


@pytest.mark.asyncio
async def test_expired_session_not_resumed(tmp_path: Path, built_repo: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    store = tmp_path / "sessions.db"
    seed, registry_path = _seed_env(
        tmp_path,
        built_repo,
        workspace=ws,
        store_path=store,
        config_kwargs={"idle_ttl_seconds": 60},
    )
    explicit_id = seed.start(
        PRINCIPAL,
        workspace_root=str(ws),
        label="expired",
        explicit=True,
        active_repo="sample",
        ttl_seconds=60,
        now=BASE - timedelta(minutes=10),
    ).snapshot.session_id

    fresh, _ = _seed_env(
        tmp_path,
        built_repo,
        workspace=ws,
        store_path=store,
        clock=[BASE],
        config_kwargs={"idle_ttl_seconds": 60},
    )
    assert fresh.candidate_resume_session(PRINCIPAL, str(ws)) is None
    app = _app(ws, registry_path, fresh)
    res = await app.call_tool("graph_overview", {})
    assert not res.is_error
    assert res.structured_content["meta"]["resolved_via"] == "sole_artifact"
    original = fresh.snapshot(PRINCIPAL, explicit_id, include_events=50, include_stats=True)
    assert original.state == "expired"
    assert all(e.event != "auto_resumed" for e in original.events)
    assert original.stats.tool_calls == 0
    assert len(fresh.list_sessions(PRINCIPAL)) == 2


@pytest.mark.asyncio
async def test_restart_reopen_store_auto_resumes_context_and_stats(
    tmp_path: Path, built_repo: Path
):
    ws = tmp_path / "ws"
    ws.mkdir()
    store = tmp_path / "sessions.db"
    service1, registry_path = _seed_env(
        tmp_path, built_repo, workspace=ws, store_path=store
    )
    app1 = _app(ws, registry_path, service1)
    started = await app1.call_tool(
        "batho_session",
        {
            "action": "start",
            "label": "durable",
            "repo": "sample",
            "context": {"phase": "build", "count": 2},
        },
    )
    assert not started.is_error
    sid = started.structured_content["session"]["session_id"]
    first = await app1.call_tool("graph_overview", {})
    assert first.structured_content["meta"]["resolved_via"] == "session"

    clock = [BASE]
    service2, _ = _seed_env(
        tmp_path,
        built_repo,
        workspace=ws,
        store_path=store,
        clock=clock,
    )
    app2 = _app(ws, registry_path, service2)
    second = await app2.call_tool("graph_overview", {})
    assert not second.is_error
    assert second.structured_content["meta"]["resolved_via"] == "session"

    snap = service2.snapshot(
        PRINCIPAL, sid, include_events=100, include_stats=True, include_context=True
    )
    assert snap.session_id == sid
    assert snap.state == "active"
    assert snap.active_repo == "sample"
    assert snap.context == {"phase": "build", "count": 2}
    assert snap.stats.tool_calls == 2
    assert snap.stats.by_tool["graph_overview"].count == 2
    events = [e.event for e in snap.events]
    assert events.count("auto_resumed") == 1
    assert events.count("tool_called") == 2
