"""ST-8 end-to-end session flow tests (task-50)."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from batho.core.config.models import McpSessionsConfig
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.mcp.sessions import SessionService, local_principal
from batho.orchestrator.build import BuildOptions, run_build

BASE = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
PRINCIPAL = local_principal()


@pytest.fixture(scope="module")
def built_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("session_e2e") / "sample_repo"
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


def _service(workspace: Path, store: Path) -> SessionService:
    config = McpSessionsConfig(store_path=str(store))
    return SessionService(config=config, root=workspace, clock=lambda: BASE)


def _app(workspace: Path, registry_path: Path, service: SessionService) -> Any:
    return create_app(
        root=str(workspace),
        registry_path=registry_path,
        disabled_tools=set(),
        session_service=service,
    )


def _subprocess_smoke(
    workspace: Path, registry_path: Path, store: Path, repo_root: Path
) -> dict[str, Any]:
    script = (
        "import asyncio, json, sys\n"
        "from batho.mcp.server import create_app\n"
        "root, reg, db = sys.argv[1:4]\n"
        "app = create_app(root=root, registry_path=reg, disabled_tools=set(), "
        "sessions_config={'store_path': db})\n"
        "res = asyncio.run(app.call_tool('graph_overview', {}))\n"
        "sc = res.structured_content or {}\n"
        "out = {\n"
        "  'is_error': bool(res.is_error),\n"
        "  'resolved_via': (sc.get('meta') or {}).get('resolved_via'),\n"
        "  'has_content': bool(res.content),\n"
        "}\n"
        "print('E2E_RESULT:' + json.dumps(out))\n"
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(workspace),
            str(registry_path),
            str(store),
        ],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [
        line for line in proc.stdout.splitlines() if line.startswith("E2E_RESULT:")
    ]
    assert lines, proc.stdout + "\n" + proc.stderr
    return json.loads(lines[-1].split("E2E_RESULT:", 1)[1])


@pytest.mark.asyncio
async def test_e2e_session_start_resolve_restart_resume_stats_end(
    tmp_path: Path, built_repo: Path
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = tmp_path / "sessions.db"
    registry_path = tmp_path / "mcp-repos.json"
    registry = RepoRegistry(config_path=registry_path)
    registry.add("alpha", str(built_repo))
    registry.add("beta", str(built_repo))
    registry.set_default("alpha")

    service1 = _service(workspace, store)
    app1 = _app(workspace, registry_path, service1)

    started = await app1.call_tool(
        "batho_session",
        {
            "action": "start",
            "label": "e2e",
            "repo": "beta",
            "context": {"phase": "e2e"},
        },
    )
    assert not started.is_error
    session = started.structured_content["session"]
    sid = session["session_id"]
    assert session["active_repo"] == "beta"
    assert session["resolved_via"] == "session"

    first = await app1.call_tool("graph_overview", {})
    assert not first.is_error
    assert first.structured_content["meta"]["resolved_via"] == "session"

    before_restart = service1.snapshot(
        PRINCIPAL, sid, include_stats=True, include_events=100
    )
    assert before_restart.stats.tool_calls == 1
    assert before_restart.active_repo == "beta"

    # Real process restart: a fresh Python process shares only the store file.
    repo_root = Path(__file__).resolve().parents[2]
    smoke = _subprocess_smoke(workspace, registry_path, store, repo_root)
    assert smoke["is_error"] is False
    assert smoke["resolved_via"] == "session"
    assert smoke["has_content"] is True

    # Durable reopen in the parent process sees the subprocess's auto-resume.
    service2 = _service(workspace, store)
    after_restart = service2.snapshot(
        PRINCIPAL, sid, include_stats=True, include_events=100, include_context=True
    )
    assert after_restart.session_id == sid
    assert after_restart.state == "active"
    assert after_restart.active_repo == "beta"
    assert after_restart.context == {"phase": "e2e"}
    assert after_restart.stats.tool_calls >= 2
    assert after_restart.stats.by_tool["graph_overview"].count >= 2
    assert "auto_resumed" in [e.event for e in after_restart.events]

    app2 = _app(workspace, registry_path, service2)
    resumed_call = await app2.call_tool("graph_overview", {})
    assert not resumed_call.is_error
    assert resumed_call.structured_content["meta"]["resolved_via"] == "session"

    status = await app2.call_tool(
        "batho_session_status", {"include_stats": True, "include_events": 100}
    )
    assert not status.is_error
    status_sc = status.structured_content
    assert status_sc["session"]["session_id"] == sid
    assert status_sc["session"]["context"] == {"phase": "e2e"}
    assert status_sc["effective_resolution"]["repo"] == "beta"
    assert status_sc["effective_resolution"]["resolved_via"] == "session"
    assert status_sc["session"]["stats"]["tool_calls"] >= 3
    assert "tool_called" in [e["event"] for e in status_sc["session"]["events"]]

    status_no_stats = await app2.call_tool(
        "batho_session_status", {"include_stats": False}
    )
    assert not status_no_stats.is_error
    resource = await app2.read_resource("batho://session")
    resource_content = (
        resource.contents[0].content
        if hasattr(resource, "contents")
        else str(resource)
    )
    resource_payload = json.loads(resource_content)
    assert resource_payload == status_no_stats.structured_content
    assert resource_payload["session"]["session_id"] == sid
    assert resource_payload["session"]["label"] == "e2e"
    assert resource_payload["effective_resolution"]["resolved_via"] == "session"

    ended = await app2.call_tool(
        "batho_session", {"action": "end", "reason": "e2e complete"}
    )
    assert not ended.is_error
    assert ended.structured_content["session"]["session_id"] == sid
    assert ended.structured_content["session"]["state"] == "closed"

    closed_snap = service2.snapshot(
        PRINCIPAL, sid, include_stats=True, include_events=100
    )
    assert closed_snap.state == "closed"
    assert closed_snap.stats.tool_calls >= 3

    ladder = await app2.call_tool("graph_overview", {})
    assert not ladder.is_error
    assert ladder.structured_content["meta"]["resolved_via"] == "sticky"
    assert ladder.structured_content["meta"]["resolved_via"] != "session"
