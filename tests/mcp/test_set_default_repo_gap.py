"""ST-2 gap tests: set_default_repo presence/annotations and session isolation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from batho.mcp.errors import CLIENT_ERROR
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.orchestrator.build import BuildOptions, run_build


@pytest.fixture(scope="module")
def built_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("set_default_gap") / "sample_repo"
    root.mkdir()
    (root / "main.py").write_text(
        "def main():\n    return helper()\n\n\ndef helper():\n    return 1\n",
        encoding="utf-8",
    )
    result = run_build(BuildOptions(root=root, force_full=True, max_workers=1))
    assert result.success, f"Fixture build failed: {result.warnings}"
    return root


def _make_app(
    tmp_path: Path,
    registry_path: Path,
    *,
    disabled_tools: set[str] | None = None,
) -> Any:
    return create_app(
        root=str(tmp_path),
        registry_path=registry_path,
        disabled_tools=set() if disabled_tools is None else disabled_tools,
        sessions_config={"store_path": str(tmp_path / "sessions.db")},
    )


@pytest.mark.asyncio
async def test_set_default_repo_present_registered_and_annotated(
    tmp_path: Path, built_repo: Path
):
    registry_path = tmp_path / "repos.json"
    RepoRegistry(config_path=registry_path).add("sample", str(built_repo))
    app = _make_app(tmp_path, registry_path)
    tools = {t.name: t for t in await app.list_tools()}

    assert "set_default_repo" in tools
    tool = tools["set_default_repo"]
    assert isinstance(tool.title, str) and tool.title.strip()
    assert tool.title != "set_default_repo"
    ann = tool.annotations
    assert ann is not None
    assert ann.readOnlyHint is False
    assert ann.destructiveHint is False
    assert ann.openWorldHint is False
    assert ann.idempotentHint is True


@pytest.mark.asyncio
async def test_set_default_repo_unknown_repo_error(tmp_path: Path, built_repo: Path):
    registry_path = tmp_path / "repos.json"
    RepoRegistry(config_path=registry_path).add("sample", str(built_repo))
    app = _make_app(tmp_path, registry_path)

    res = await app.call_tool("set_default_repo", {"name": "ghost"})
    assert res.is_error
    sc = res.structured_content
    assert sc["error"] is True
    assert sc["error_type"] == CLIENT_ERROR
    assert "not found in registry" in sc["message"]
    assert "list_repos" in sc["hint"]
    assert "sample" in sc["hint"]
    assert RepoRegistry(config_path=registry_path).default_name() is None


@pytest.mark.asyncio
async def test_set_default_repo_no_artifact_warning_and_persistence(tmp_path: Path):
    registry_path = tmp_path / "repos.json"
    unbuilt = tmp_path / "unbuilt_repo"
    unbuilt.mkdir()
    (unbuilt / "main.py").write_text("def x():\n    return 1\n", encoding="utf-8")
    RepoRegistry(config_path=registry_path).add("unbuilt", str(unbuilt))

    app = _make_app(tmp_path, registry_path)
    res = await app.call_tool("set_default_repo", {"name": "unbuilt"})
    assert not res.is_error
    sc = res.structured_content
    assert sc["name"] == "unbuilt"
    assert sc["sticky_default"] == "unbuilt"
    assert sc["has_artifact"] is False
    assert "No artifact" in res.content[0].text

    # Session start/repo on the no-artifact repo warns and never auto-creates
    # an artifact or changes the global sticky default.
    started = await app.call_tool(
        "batho_session", {"action": "start", "repo": "unbuilt"}
    )
    assert not started.is_error
    session = started.structured_content["session"]
    assert session["active_repo"] == "unbuilt"
    assert session["active_repo_has_artifact"] is False
    assert "no artifact" in (session["active_repo_warning"] or "")
    assert session["resolved_via"] != "session"
    assert "warning" in started.content[0].text.lower()

    # Sticky default persists in the registry across a fresh app instance.
    fresh = _make_app(tmp_path, registry_path)
    listed = await fresh.call_tool("list_repos", {})
    assert not listed.is_error
    assert listed.structured_content["sticky_default"] == "unbuilt"
    assert RepoRegistry(config_path=registry_path).default_name() == "unbuilt"


@pytest.mark.asyncio
async def test_session_set_repo_leaves_global_sticky_untouched(
    tmp_path: Path, built_repo: Path
):
    registry_path = tmp_path / "repos.json"
    registry = RepoRegistry(config_path=registry_path)
    registry.add("alpha", str(built_repo))
    registry.add("beta", str(built_repo))
    app = _make_app(tmp_path, registry_path)

    pinned = await app.call_tool("set_default_repo", {"name": "alpha"})
    assert not pinned.is_error
    assert pinned.structured_content["sticky_default"] == "alpha"
    assert pinned.structured_content["has_artifact"] is True

    started = await app.call_tool(
        "batho_session", {"action": "start", "repo": "beta"}
    )
    assert not started.is_error
    sc = started.structured_content["session"]
    assert sc["active_repo"] == "beta"
    assert sc["resolved_via"] == "session"
    assert sc["active_repo_has_artifact"] is True
    assert sc["active_repo_warning"] is None
    assert registry.default_name() == "alpha"

    status = await app.call_tool("batho_session_status", {})
    assert not status.is_error
    eff = status.structured_content["effective_resolution"]
    assert eff["repo"] == "beta"
    assert eff["resolved_via"] == "session"
    assert isinstance(eff["artifact_generation"], int)
    assert status.structured_content["server"]["sticky_default"] == "alpha"

    switched = await app.call_tool(
        "batho_session", {"action": "set_repo", "repo": "alpha"}
    )
    assert not switched.is_error
    assert switched.structured_content["session"]["active_repo"] == "alpha"
    assert registry.default_name() == "alpha"

    cleared = await app.call_tool(
        "batho_session", {"action": "set_repo", "repo": None}
    )
    assert not cleared.is_error
    assert cleared.structured_content["session"]["active_repo"] is None
    assert cleared.structured_content["session"]["resolved_via"] == "sticky"
    assert registry.default_name() == "alpha"
    listed = await app.call_tool("list_repos", {})
    assert listed.structured_content["sticky_default"] == "alpha"
