"""ST-5 session-aware repo resolution tests (SR-1 / task-50)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from batho.core.config.models import McpSessionsConfig
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.mcp.sessions import (
    SessionService,
    get_active_session_repo,
    get_session_context,
    local_principal,
    reset_session_context,
    set_session_context,
)
from batho.mcp._support import resolve_repo_target as _resolve_repo_target, resolve_root_path as _resolve_root_path
from batho.orchestrator.build import BuildOptions, run_build

BASE = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
PRINCIPAL = local_principal()


@pytest.fixture(scope="module")
def repos(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    base = tmp_path_factory.mktemp("session_resolution")
    alpha = base / "alpha_repo"
    alpha.mkdir()
    (alpha / "main.py").write_text(
        "def alpha():\n    return 1\n", encoding="utf-8"
    )
    result = run_build(BuildOptions(root=alpha, force_full=True, max_workers=1))
    assert result.success, result.warnings

    beta = base / "beta_repo"
    beta.mkdir()
    (beta / "main.py").write_text(
        "from extra import beta_helper\n\n\ndef beta():\n    return beta_helper()\n",
        encoding="utf-8",
    )
    (beta / "extra.py").write_text(
        "def beta_helper():\n    return 2\n", encoding="utf-8"
    )
    result = run_build(BuildOptions(root=beta, force_full=True, max_workers=1))
    assert result.success, result.warnings

    unbuilt = base / "unbuilt_repo"
    unbuilt.mkdir()
    (unbuilt / "main.py").write_text("def nope():\n    return 0\n", encoding="utf-8")
    return {"alpha": alpha, "beta": beta, "unbuilt": unbuilt}


def _make_env(
    tmp_path: Path,
    repos: dict[str, Path],
    *,
    server_root: Path | None = None,
    root_override: Path | None = None,
    sticky: str | None = None,
    auto_resume: bool = True,
    with_service_root: bool = True,
) -> tuple[Any, SessionService, RepoRegistry, dict[str, str]]:
    registry_path = tmp_path / "mcp-repos.json"
    registry = RepoRegistry(config_path=registry_path)
    for name, path in repos.items():
        registry.add(name, str(path))
    if sticky is not None:
        registry.set_default(sticky)
    if server_root is None:
        server_root = tmp_path / "server_root"
        server_root.mkdir()
    config = McpSessionsConfig(
        store_path=str(tmp_path / "sessions.db"),
        auto_resume=auto_resume,
    )
    service = SessionService(
        config=config,
        root=server_root if with_service_root else None,
        clock=lambda: BASE,
    )
    app = create_app(
        root=str(server_root) if root_override is None else str(root_override),
        registry_path=registry_path,
        registry=registry,
        disabled_tools=set(),
        session_service=service,
    )
    return app, service, registry, {"root": str(server_root), "registry_path": str(registry_path)}


async def _start_session(app: Any, repo: str | None) -> str:
    res = await app.call_tool(
        "batho_session", {"action": "start", "label": "resolve", "repo": repo}
    )
    assert not res.is_error, res.content[0].text
    return res.structured_content["session"]["session_id"]


@pytest.mark.asyncio
async def test_precedence_explicit_over_session(tmp_path: Path, repos: dict[str, Path]):
    app, _service, _registry, _paths = _make_env(
        tmp_path, {"alpha": repos["alpha"], "beta": repos["beta"]}
    )
    sid = await _start_session(app, "beta")
    assert sid

    explicit = await app.call_tool("graph_overview", {"repo": "alpha"})
    assert not explicit.is_error
    assert explicit.structured_content["meta"]["resolved_via"] == "explicit"
    stats = explicit.structured_content["overview"]["stats"]
    assert stats["total_files"] == 2

    zero_arg = await app.call_tool("graph_overview", {})
    assert not zero_arg.is_error
    assert zero_arg.structured_content["meta"]["resolved_via"] == "session"
    assert zero_arg.structured_content["overview"]["stats"]["total_files"] == 3


@pytest.mark.asyncio
async def test_session_beats_sticky_and_resolves_bound_repo(
    tmp_path: Path, repos: dict[str, Path]
):
    app, _service, registry, _paths = _make_env(
        tmp_path,
        {"alpha": repos["alpha"], "beta": repos["beta"]},
        sticky="alpha",
    )
    await _start_session(app, "beta")
    res = await app.call_tool("graph_overview", {})
    assert not res.is_error
    sc = res.structured_content
    assert sc["meta"]["resolved_via"] == "session"
    assert sc["overview"]["stats"]["total_files"] == 3

    status = await app.call_tool("batho_session_status", {})
    assert status.structured_content["effective_resolution"]["repo"] == "beta"
    assert status.structured_content["effective_resolution"]["resolved_via"] == "session"

    # _resolve_root_path shares the same session resolution.
    token = set_session_context(
        {"principal_id": PRINCIPAL, "active_repo": "beta", "active_repo_has_artifact": True}
    )
    try:
        assert _resolve_repo_target(None, registry, None) == ("beta", "session")
        assert _resolve_root_path(None, None, registry) == str(
            repos["beta"].resolve()
        )
    finally:
        reset_session_context(token)


@pytest.mark.asyncio
async def test_ladder_labels_without_active_session(
    tmp_path: Path, repos: dict[str, Path]
):
    app, _service, registry, _paths = _make_env(
        tmp_path,
        {"alpha": repos["alpha"], "beta": repos["beta"]},
        sticky="alpha",
    )
    sticky = await app.call_tool("graph_overview", {})
    assert not sticky.is_error
    assert sticky.structured_content["meta"]["resolved_via"] == "sticky"
    assert sticky.structured_content["overview"]["stats"]["total_files"] == 2

    registry.save(registry.load(), default=None)
    registry.update_status(
        "beta", "ready", last_built_at="2026-12-18T11:00:00+00:00"
    )
    registry.update_status(
        "alpha", "ready", last_built_at="2026-12-01T11:00:00+00:00"
    )
    recent = await app.call_tool("graph_overview", {})
    assert recent.structured_content["meta"]["resolved_via"] == "most_recent"
    assert recent.structured_content["overview"]["stats"]["total_files"] == 3

    assert registry.remove("beta") is True
    sole = await app.call_tool("graph_overview", {})
    assert sole.structured_content["meta"]["resolved_via"] == "sole_artifact"
    assert sole.structured_content["overview"]["stats"]["total_files"] == 2


@pytest.mark.asyncio
async def test_root_fallback_and_error_ladder(tmp_path: Path, repos: dict[str, Path]):
    fallback_root = tmp_path / "fallback_root"
    fallback_root.mkdir()
    app_fb, _svc_fb, _reg_fb, _p = _make_env(
        tmp_path / "fb",
        {"unbuilt": repos["unbuilt"]},
        server_root=fallback_root,
        root_override=repos["alpha"],
    )
    fb = await app_fb.call_tool("graph_overview", {})
    assert not fb.is_error, fb.content[0].text
    assert fb.structured_content["meta"]["resolved_via"] == "root_fallback"

    # Empty/no-artifact registry with no default root -> teaching error.
    err_dir = tmp_path / "err"
    err_dir.mkdir()
    reg_path = err_dir / "repos.json"
    reg = RepoRegistry(config_path=reg_path)
    reg.add("unbuilt", str(repos["unbuilt"]))
    config = McpSessionsConfig(store_path=str(err_dir / "sessions.db"))
    service = SessionService(config=config, root=None, clock=lambda: BASE)
    app_err = create_app(
        root=None,
        registry_path=reg_path,
        registry=reg,
        disabled_tools=set(),
        session_service=service,
    )
    err = await app_err.call_tool("graph_overview", {})
    assert err.is_error
    assert err.structured_content["error_type"] == "client_error"
    assert "no registered repo has a Batho artifact" in err.structured_content["message"]


@pytest.mark.asyncio
async def test_session_repo_without_artifact_falls_through(
    tmp_path: Path, repos: dict[str, Path]
):
    app, _service, registry, _paths = _make_env(
        tmp_path,
        {"alpha": repos["alpha"], "unbuilt": repos["unbuilt"]},
        sticky="alpha",
    )
    started = await app.call_tool(
        "batho_session", {"action": "start", "repo": "unbuilt"}
    )
    assert not started.is_error
    session = started.structured_content["session"]
    assert session["active_repo"] == "unbuilt"
    assert session["active_repo_has_artifact"] is False
    assert session["active_repo_warning"]

    res = await app.call_tool("graph_overview", {})
    assert not res.is_error
    assert res.structured_content["meta"]["resolved_via"] == "sticky"
    assert res.structured_content["overview"]["stats"]["total_files"] == 2

    # Session repo that becomes unregistered also falls through.
    await app.call_tool("batho_session", {"action": "set_repo", "repo": "alpha"})
    assert registry.remove("alpha") is True
    registry.add("unbuilt", str(repos["unbuilt"]))
    res2 = await app.call_tool("graph_overview", {})
    assert res2.is_error  # no artifact repo left; never silently resolves session


@pytest.mark.asyncio
async def test_cleared_repo_restores_ladder(tmp_path: Path, repos: dict[str, Path]):
    app, _service, _registry, _paths = _make_env(
        tmp_path,
        {"alpha": repos["alpha"], "beta": repos["beta"]},
        sticky="alpha",
    )
    await _start_session(app, "beta")
    session_res = await app.call_tool("graph_overview", {})
    assert session_res.structured_content["meta"]["resolved_via"] == "session"
    assert session_res.structured_content["overview"]["stats"]["total_files"] == 3

    cleared = await app.call_tool(
        "batho_session", {"action": "set_repo", "repo": None}
    )
    assert not cleared.is_error
    assert cleared.structured_content["session"]["active_repo"] is None

    ladder_res = await app.call_tool("graph_overview", {})
    assert not ladder_res.is_error
    assert ladder_res.structured_content["meta"]["resolved_via"] == "sticky"
    assert ladder_res.structured_content["overview"]["stats"]["total_files"] == 2


@pytest.mark.asyncio
async def test_no_session_and_disabled_subsystem_match_baseline(
    tmp_path: Path, repos: dict[str, Path]
):
    app_enabled, _service, _registry, _paths = _make_env(
        tmp_path / "enabled",
        {"alpha": repos["alpha"], "beta": repos["beta"]},
        sticky="alpha",
    )
    enabled_overview = await app_enabled.call_tool("graph_overview", {})
    enabled_query = await app_enabled.call_tool("graph_query", {"limit": 3})
    assert enabled_overview.structured_content["meta"]["resolved_via"] == "sticky"
    assert enabled_query.structured_content["meta"]["resolved_via"] == "sticky"

    disabled_dir = tmp_path / "disabled"
    disabled_dir.mkdir()
    reg_path = disabled_dir / "repos.json"
    registry = RepoRegistry(config_path=reg_path)
    registry.add("alpha", str(repos["alpha"]))
    registry.add("beta", str(repos["beta"]))
    registry.set_default("alpha")
    server_root = disabled_dir / "root"
    server_root.mkdir()
    app_disabled = create_app(
        root=str(server_root),
        registry_path=reg_path,
        registry=registry,
        disabled_tools=set(),
        sessions_config={
            "enabled": False,
            "store_path": str(disabled_dir / "sessions.db"),
        },
    )
    disabled_overview = await app_disabled.call_tool("graph_overview", {})
    disabled_query = await app_disabled.call_tool("graph_query", {"limit": 3})
    assert enabled_overview.structured_content == disabled_overview.structured_content
    assert enabled_query.structured_content == disabled_query.structured_content
    assert not (disabled_dir / "sessions.db").exists()


def test_get_active_session_repo_read_only(tmp_path: Path, repos: dict[str, Path]):
    assert get_active_session_repo() is None
    token = set_session_context(
        {"principal_id": PRINCIPAL, "active_repo": "alpha", "active_repo_has_artifact": True}
    )
    try:
        assert get_active_session_repo() == ("alpha", True)
        assert get_session_context() is not None
    finally:
        reset_session_context(token)
    assert get_active_session_repo() is None

    registry_path = tmp_path / "repos.json"
    reg = RepoRegistry(config_path=registry_path)
    reg.add("alpha", str(repos["alpha"]))
    reg.add("beta", str(repos["beta"]))
    config = McpSessionsConfig(store_path=str(tmp_path / "sessions.db"))
    service = SessionService(config=config, root=tmp_path, clock=lambda: BASE)
    assert service.list_sessions(PRINCIPAL) == []
    token = set_session_context(
        {"principal_id": PRINCIPAL, "bound_session_id": None, "active_repo": None}
    )
    try:
        assert get_active_session_repo() is None
    finally:
        reset_session_context(token)
    assert service.list_sessions(PRINCIPAL) == []
