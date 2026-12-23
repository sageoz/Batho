"""Tests for the harness-only MCP profile surface."""

from __future__ import annotations

import argparse
import asyncio
import json

import pytest

from batho.mcp.profiles import (
    MERGED_TOOL_NAMES,
    PROFILE_NAMES,
    PROFILE_TOOLS,
    profiles_for_tool,
    resolve_profile,
)
from batho.mcp.server import create_app

_HARNESS_SET = set(PROFILE_TOOLS["harness"])
_REMOVED_LEGACY = {
    "refine_report",
    "profile_entities",
    "get_communities",
    "trace_path",
    "graph_overview",
    "graph_query",
    "get_entity",
    "get_file_graph",
    "file_connectivity",
    "search_entities",
    "get_delta",
    "list_repos",
    "add_repo",
    "remove_repo",
    "set_default_repo",
    "refine_trial",
    "refine_apply",
    "read_artifact_table",
    "batho_build",
    "batho_patch",
    "batho_fix",
    "batho_export",
    "batho_gc",
    "batho_load",
}


def _patch_config(monkeypatch: pytest.MonkeyPatch, cfg: dict) -> None:
    import batho.core.config as config_mod

    monkeypatch.setattr(config_mod, "get_config_with_root", lambda *a, **k: cfg)


def _names(app) -> set[str]:
    return {tool.name for tool in asyncio.run(app.list_tools())}


def _cli_args(tmp_path, **overrides) -> argparse.Namespace:
    base = {
        "root": str(tmp_path),
        "no_watch": True,
        "enable_tool": [],
        "profile": None,
        "list_tools": False,
        "json": False,
        "session_store": None,
        "no_session_auto_resume": False,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def test_profile_names_are_harness_only():
    assert tuple(PROFILE_NAMES) == ("harness",)
    assert set(PROFILE_TOOLS) == {"harness"}
    assert len(MERGED_TOOL_NAMES) == 15
    assert len(_HARNESS_SET) == 22
    assert "batho_path" in _HARNESS_SET
    assert "batho_repos" in _HARNESS_SET
    assert "batho_maintenance" in _HARNESS_SET
    assert "batho_refine_trial" in _HARNESS_SET
    assert "batho_refine_apply" in _HARNESS_SET
    assert "batho_table" in _HARNESS_SET


def test_harness_has_no_removed_legacy_names():
    assert not (_HARNESS_SET & _REMOVED_LEGACY)


def test_profiles_for_tool_harness_only():
    assert profiles_for_tool("batho_overview") == ("harness",)
    assert profiles_for_tool("batho_path") == ("harness",)
    assert profiles_for_tool("batho_repos") == ("harness",)
    assert profiles_for_tool("graph_overview") == ()


def test_resolve_profile_defaults_to_harness():
    assert resolve_profile() == "harness"
    assert resolve_profile(None, config_profile="harness") == "harness"
    with pytest.raises(ValueError):
        resolve_profile("bogus")


def test_mcp_config_profile_is_harness():
    from batho.core.config.models import McpConfig

    assert McpConfig().profile == "harness"
    assert McpConfig(profile="harness").profile == "harness"
    with pytest.raises(ValueError):
        McpConfig(profile="default")


def test_create_app_registers_only_harness_surface(tmp_path, monkeypatch):
    _patch_config(monkeypatch, {})
    names = _names(create_app(root=str(tmp_path)))
    assert names == _HARNESS_SET
    assert len(names) == 22
    assert not (names & _REMOVED_LEGACY)


def test_harness_sessions_disabled(tmp_path, monkeypatch):
    _patch_config(monkeypatch, {"mcp": {"sessions": {"enabled": False}}})
    names = _names(create_app(root=str(tmp_path)))
    assert names == _HARNESS_SET - {"batho_session", "batho_session_status"}
    assert len(names) == 20


def test_cli_list_tools_harness_only(tmp_path, monkeypatch, capsys):
    import batho.cli.mcp as cli_mcp
    import batho.install as install_mod
    import batho.mcp.server as server_mod

    _patch_config(monkeypatch, {})
    called: list[str] = []
    monkeypatch.setattr(server_mod, "run_server", lambda **k: called.append("run"))
    monkeypatch.setattr(install_mod, "auto_sync_if_needed", lambda **k: called.append("sync"))

    rc = cli_mcp.cmd_mcp(_cli_args(tmp_path, list_tools=True))
    lines = capsys.readouterr().out.strip().splitlines()
    assert rc == 0
    assert lines == sorted(_HARNESS_SET)
    assert called == []


def test_cli_list_tools_json_deterministic(tmp_path, monkeypatch, capsys):
    import batho.cli.mcp as cli_mcp
    import batho.install as install_mod
    import batho.mcp.server as server_mod

    _patch_config(monkeypatch, {})
    monkeypatch.setattr(server_mod, "run_server", lambda **k: None)
    monkeypatch.setattr(install_mod, "auto_sync_if_needed", lambda **k: None)

    args = _cli_args(tmp_path, profile="harness", list_tools=True, json=True)
    assert cli_mcp.cmd_mcp(args) == 0
    first = capsys.readouterr().out
    assert cli_mcp.cmd_mcp(args) == 0
    second = capsys.readouterr().out
    assert first == second
    descriptors = json.loads(first)
    names = [item["name"] for item in descriptors]
    assert names == sorted(_HARNESS_SET)
    for item in descriptors:
        assert item["profiles"] == ["harness"]
        assert item["name"] not in _REMOVED_LEGACY


def test_cli_unknown_profile_errors(tmp_path, monkeypatch, capsys):
    import batho.cli.mcp as cli_mcp
    import batho.install as install_mod
    import batho.mcp.server as server_mod

    _patch_config(monkeypatch, {"mcp": {"profile": "bogus"}})
    called: list[str] = []
    monkeypatch.setattr(server_mod, "run_server", lambda **k: called.append("run"))
    monkeypatch.setattr(install_mod, "auto_sync_if_needed", lambda **k: called.append("sync"))
    rc = cli_mcp.cmd_mcp(_cli_args(tmp_path, list_tools=True))
    captured = capsys.readouterr()
    assert rc == 2
    assert "bogus" in captured.err
    assert "harness" in captured.err
    assert called == []
