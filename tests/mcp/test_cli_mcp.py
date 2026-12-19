"""CLI surface tests for `batho mcp` session flags (SR-6 / task-51)."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

import pytest


def _parser():
    import batho_cli

    return batho_cli._build_parser()


def _capture(monkeypatch: pytest.MonkeyPatch, cfg: dict) -> list[dict]:
    import batho.cli.mcp as cli_mcp
    import batho.core.config as config_mod
    import batho.install as install_mod
    import batho.mcp.server as server_mod

    monkeypatch.setattr(config_mod, "get_config_with_root", lambda *a, **k: cfg)
    monkeypatch.setattr(install_mod, "auto_sync_if_needed", lambda **k: False)
    ran: list[dict] = []
    monkeypatch.setattr(server_mod, "run_server", lambda **k: ran.append(k))
    return ran


def test_parser_defaults_include_session_flags():
    parser = _parser()
    args = parser.parse_args(["mcp"])
    assert args.command == "mcp"
    assert args.root is None
    assert args.no_watch is False
    assert args.enable_tool == []
    assert args.session_store is None
    assert args.no_session_auto_resume is False
    assert args.func.__name__ == "cmd_mcp"


def test_parser_accepts_session_flags():
    parser = _parser()
    args = parser.parse_args(
        [
            "mcp",
            "--root",
            "/tmp/repo",
            "--no-watch",
            "--enable-tool",
            "batho_build",
            "--session-store",
            "/tmp/sessions.db",
            "--no-session-auto-resume",
        ]
    )
    assert args.root == "/tmp/repo"
    assert args.no_watch is True
    assert args.enable_tool == ["batho_build"]
    assert args.session_store == "/tmp/sessions.db"
    assert args.no_session_auto_resume is True


def test_cmd_mcp_defaults_no_sessions_override(tmp_path, monkeypatch):
    import batho.cli.mcp as cli_mcp

    ran = _capture(monkeypatch, {})
    args = argparse.Namespace(root=str(tmp_path), no_watch=True, enable_tool=[])
    assert cli_mcp.cmd_mcp(args) == 0
    assert len(ran) == 1
    assert ran[0]["root"] == str(tmp_path.resolve())
    assert ran[0]["watch"] is False
    assert ran[0]["sessions_config"] is None


def test_cmd_mcp_config_session_defaults_preserved(tmp_path, monkeypatch):
    import batho.cli.mcp as cli_mcp

    ran = _capture(
        monkeypatch,
        {
            "mcp": {
                "sessions": {
                    "enabled": True,
                    "store_path": str(tmp_path / "from-config.db"),
                    "auto_resume": False,
                    "max_active_sessions": 7,
                }
            }
        },
    )
    args = argparse.Namespace(
        root=str(tmp_path),
        no_watch=True,
        enable_tool=[],
        session_store=None,
        no_session_auto_resume=False,
    )
    assert cli_mcp.cmd_mcp(args) == 0
    cfg = ran[0]["sessions_config"]
    assert cfg is not None
    assert cfg.store_path == str(tmp_path / "from-config.db")
    assert cfg.auto_resume is False
    assert cfg.max_active_sessions == 7


def test_cmd_mcp_cli_overrides_config(tmp_path, monkeypatch):
    import batho.cli.mcp as cli_mcp
    from batho.core.config.models import McpSessionsConfig

    store = tmp_path / "override.db"
    ran = _capture(
        monkeypatch,
        {
            "mcp": {
                "sessions": {
                    "enabled": True,
                    "store_path": str(tmp_path / "old.db"),
                    "auto_resume": True,
                    "idle_ttl_seconds": 123,
                }
            }
        },
    )
    args = argparse.Namespace(
        root=str(tmp_path),
        no_watch=True,
        enable_tool=[],
        session_store=str(store),
        no_session_auto_resume=True,
    )
    assert cli_mcp.cmd_mcp(args) == 0
    cfg = ran[0]["sessions_config"]
    assert isinstance(cfg, McpSessionsConfig)
    assert cfg.store_path == str(store)
    assert cfg.auto_resume is False
    assert cfg.idle_ttl_seconds == 123

    # Ensure the parsed config flows into the service created by create_app.
    from batho.mcp.server import create_app

    app = create_app(
        root=str(tmp_path), disabled_tools=set(), sessions_config=cfg
    )

    async def _server_config():
        res = await app.call_tool("batho_session_status", {"view": "all"})
        assert not res.is_error
        return res.structured_content["server"]

    server = asyncio.run(_server_config())
    assert server["config"]["store_path"] == str(store)
    assert server["config"]["auto_resume"] is False
    assert server["sessions_enabled"] is True


def test_cmd_mcp_relative_store_inside_agent_dir(tmp_path, monkeypatch):
    import batho.cli.mcp as cli_mcp

    ran = _capture(monkeypatch, {})
    args = argparse.Namespace(
        root=str(tmp_path),
        no_watch=True,
        enable_tool=[],
        session_store=".batho/agent/sessions.db",
        no_session_auto_resume=False,
    )
    assert cli_mcp.cmd_mcp(args) == 0
    assert ran[0]["sessions_config"].store_path == ".batho/agent/sessions.db"


@pytest.mark.parametrize(
    "bad_path",
    ["../escape.db", ".batho/sessions.db", ".batho/agent", ""],
)
def test_cmd_mcp_rejects_invalid_store_path(tmp_path, monkeypatch, capsys, bad_path):
    import batho.cli.mcp as cli_mcp

    ran = _capture(monkeypatch, {})
    args = argparse.Namespace(
        root=str(tmp_path),
        no_watch=True,
        enable_tool=[],
        session_store=bad_path,
        no_session_auto_resume=False,
    )
    assert cli_mcp.cmd_mcp(args) == 2
    assert ran == []
    captured = capsys.readouterr()
    assert "error:" in captured.err
    assert "--session-store" in captured.err


def test_cmd_mcp_rejects_symlink_escape(tmp_path, monkeypatch, capsys):
    import batho.cli.mcp as cli_mcp

    agent_dir = tmp_path / ".batho" / "agent"
    agent_dir.mkdir(parents=True)
    outside = tmp_path / "outside.db"
    (agent_dir / "link.db").symlink_to(outside)
    ran = _capture(monkeypatch, {})
    args = argparse.Namespace(
        root=str(tmp_path),
        no_watch=True,
        enable_tool=[],
        session_store=".batho/agent/link.db",
        no_session_auto_resume=False,
    )
    assert cli_mcp.cmd_mcp(args) == 2
    assert ran == []
    assert "must resolve inside .batho/agent/" in capsys.readouterr().err


def test_cmd_mcp_existing_flags_unchanged_with_session_flags(tmp_path, monkeypatch):
    import batho.cli.mcp as cli_mcp

    ran = _capture(
        monkeypatch,
        {"mcp": {"tools": {"disabled": ["batho_build", "batho_gc"]}}},
    )
    args = argparse.Namespace(
        root=str(tmp_path),
        no_watch=True,
        enable_tool=["batho_build"],
        session_store=None,
        no_session_auto_resume=False,
    )
    assert cli_mcp.cmd_mcp(args) == 0
    assert ran[0]["disabled_tools"] == {"batho_gc"}
    assert ran[0]["watch"] is False


def test_run_server_forwards_sessions_config_and_service(tmp_path, monkeypatch):
    import batho.mcp.server as server_mod

    captured: list[dict] = []

    class _FakeApp:
        def run(self, **kwargs):
            captured.append({"run": kwargs})

    def _fake_create_app(**kwargs):
        captured.append(kwargs)
        return _FakeApp()

    monkeypatch.setattr(server_mod, "create_app", _fake_create_app)
    sessions_cfg = object()
    service = object()
    server_mod.run_server(
        root=str(tmp_path),
        watch=False,
        sessions_config=sessions_cfg,
        session_service=service,
    )
    create_kwargs = captured[0]
    assert create_kwargs["sessions_config"] is sessions_cfg
    assert create_kwargs["session_service"] is service
    assert captured[1]["run"] == {"transport": "stdio"}
