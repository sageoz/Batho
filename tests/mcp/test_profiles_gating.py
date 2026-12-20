"""Tests for MCP tool profiles, merged-tool scaffold, and CLI scaffolding (task-58)."""

from __future__ import annotations

import argparse
import asyncio
import json

import pytest

from batho.mcp.profiles import (
    ALL_TOOL_NAMES,
    LEGACY_TOOL_NAMES,
    MERGED_TOOL_NAMES,
    MUTATING_TOOL_NAMES,
    PROFILE_NAMES,
    PROFILE_TOOLS,
    READ_ONLY_TOOL_NAMES,
    SESSION_TOOL_NAMES,
    profiles_for_tool,
    resolve_profile,
    tools_for_profile,
)
from batho.mcp.server import create_app

_LEGACY_SET = set(LEGACY_TOOL_NAMES)
_SESSION_SET = set(SESSION_TOOL_NAMES)
_MERGED_SET = set(MERGED_TOOL_NAMES)
_DEFAULT_SET = _LEGACY_SET | _SESSION_SET
_ALL_SET = _DEFAULT_SET | _MERGED_SET
_DEFAULT_DISABLED = {
    "batho_build",
    "batho_export",
    "batho_gc",
    "batho_load",
}
_DEFAULT_EXPOSED_SET = _DEFAULT_SET - _DEFAULT_DISABLED
_HARNESS_CORE_SET = {
    "list_repos",
    "batho_status",
    "read_artifact_table",
    "batho_session",
    "batho_session_status",
}
_HARNESS_SET = _MERGED_SET | _HARNESS_CORE_SET
_HARNESS_APPLY_SET = _HARNESS_SET | {"refine_trial", "refine_apply"}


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


# ---------------------------------------------------------------------------
# Constants / profile sets
# ---------------------------------------------------------------------------


def test_profile_constants_match_final_inventory():
    assert len(LEGACY_TOOL_NAMES) == 27
    assert len(SESSION_TOOL_NAMES) == 2
    assert len(MERGED_TOOL_NAMES) == 13
    assert len(ALL_TOOL_NAMES) == 42
    assert len(set(ALL_TOOL_NAMES)) == 42
    assert _SESSION_SET == {"batho_session", "batho_session_status"}
    assert _MERGED_SET == {
        "batho_overview",
        "batho_query",
        "batho_entity",
        "batho_file",
        "batho_impact",
        "batho_context",
        "batho_metadata",
        "batho_changes",
        "batho_communities",
        "batho_refine_plan",
        "batho_verify",
        "batho_capabilities",
        "batho_refine_validate",
    }
    origin_groups = [_LEGACY_SET, _SESSION_SET, _MERGED_SET]
    assert sum(len(group) for group in origin_groups) == 42
    for idx, group in enumerate(origin_groups):
        for other in origin_groups[idx + 1 :]:
            assert not (group & other)
    assert set(ALL_TOOL_NAMES) == set().union(*origin_groups)


def test_profile_tool_sets_match_matrix():
    assert tuple(PROFILE_NAMES) == ("default", "harness", "harness-apply", "all")
    assert set(PROFILE_TOOLS) == set(PROFILE_NAMES)
    assert len(PROFILE_TOOLS["default"]) == 29
    assert len(PROFILE_TOOLS["harness"]) == 18
    assert len(PROFILE_TOOLS["harness-apply"]) == 20
    assert len(PROFILE_TOOLS["all"]) == 42
    assert PROFILE_TOOLS["default"] == _DEFAULT_SET
    assert PROFILE_TOOLS["harness"] == _HARNESS_SET
    assert PROFILE_TOOLS["harness-apply"] == _HARNESS_APPLY_SET
    assert PROFILE_TOOLS["all"] == _ALL_SET
    assert PROFILE_TOOLS["all"] == set(ALL_TOOL_NAMES)
    assert not (_MERGED_SET & PROFILE_TOOLS["default"])
    for name in MERGED_TOOL_NAMES:
        assert name in PROFILE_TOOLS["harness"]
        assert name in PROFILE_TOOLS["harness-apply"]
        assert name in PROFILE_TOOLS["all"]
        assert name not in PROFILE_TOOLS["default"]
    for name in LEGACY_TOOL_NAMES:
        assert name in PROFILE_TOOLS["default"]
        assert name in PROFILE_TOOLS["all"]
    assert MUTATING_TOOL_NAMES <= set(ALL_TOOL_NAMES)
    assert READ_ONLY_TOOL_NAMES | MUTATING_TOOL_NAMES == set(ALL_TOOL_NAMES)
    assert not (READ_ONLY_TOOL_NAMES & MUTATING_TOOL_NAMES)
    assert tools_for_profile("harness") == PROFILE_TOOLS["harness"]
    assert profiles_for_tool("graph_overview") == ("default", "all")
    assert profiles_for_tool("refine_trial") == ("default", "harness-apply", "all")
    assert profiles_for_tool("batho_overview") == ("harness", "harness-apply", "all")
    assert profiles_for_tool("batho_session") == (
        "default",
        "harness",
        "harness-apply",
        "all",
    )


# ---------------------------------------------------------------------------
# Resolution helpers and config model
# ---------------------------------------------------------------------------


def test_resolve_profile_precedence_and_unknown_error():
    assert resolve_profile() == "default"
    assert resolve_profile(None, config_profile="harness") == "harness"
    assert resolve_profile(None, cli_profile="all", config_profile="harness") == "all"
    assert (
        resolve_profile("harness-apply", cli_profile="all", config_profile="harness")
        == "harness-apply"
    )
    with pytest.raises(ValueError) as exc:
        resolve_profile("bogus")
    message = str(exc.value)
    assert "bogus" in message
    for name in PROFILE_NAMES:
        assert name in message


def test_mcp_config_profile_default_and_validation():
    from pydantic import ValidationError

    from batho.core.config.models import McpConfig

    assert McpConfig().profile == "default"
    assert McpConfig(profile="harness").profile == "harness"
    with pytest.raises(ValidationError):
        McpConfig(profile="bogus")


def test_create_app_profile_precedence_and_unknown(tmp_path, monkeypatch):
    _patch_config(monkeypatch, {"mcp": {"profile": "harness"}})
    config_names = _names(create_app(root=str(tmp_path)))
    assert config_names == _HARNESS_SET
    assert len(config_names) == 18
    names = _names(create_app(root=str(tmp_path), profile="all"))
    assert names == _ALL_SET
    assert len(names) == 42
    with pytest.raises(ValueError) as exc:
        _patch_config(monkeypatch, {"mcp": {"profile": "bogus"}})
        create_app(root=str(tmp_path))
    assert "bogus" in str(exc.value)
    assert "harness-apply" in str(exc.value)


# ---------------------------------------------------------------------------
# Default profile behavior
# ---------------------------------------------------------------------------


def test_default_profile_preserves_29_and_25(tmp_path, monkeypatch):
    _patch_config(monkeypatch, {})
    all_tools = _names(create_app(root=str(tmp_path), profile="default", disabled_tools=set()))
    assert len(all_tools) == 29
    assert all_tools == _DEFAULT_SET
    assert not (all_tools & _MERGED_SET)

    unprofiled = _names(create_app(root=str(tmp_path), disabled_tools=set()))
    assert unprofiled == all_tools

    exposed = _names(create_app(root=str(tmp_path), profile="default"))
    assert len(exposed) == 25
    assert exposed == _DEFAULT_EXPOSED_SET


def test_default_profile_sessions_disabled_27_and_23(tmp_path, monkeypatch):
    _patch_config(monkeypatch, {"mcp": {"sessions": {"enabled": False}}})
    all_legacy = _names(
        create_app(root=str(tmp_path), profile="default", disabled_tools=set())
    )
    assert len(all_legacy) == 27
    assert all_legacy == _LEGACY_SET
    exposed = _names(create_app(root=str(tmp_path), profile="default"))
    assert len(exposed) == 23
    assert exposed == _LEGACY_SET - _DEFAULT_DISABLED


def test_default_profile_never_invokes_merged_discovery(tmp_path, monkeypatch):
    import batho.mcp.merged as merged_pkg

    def _fail():
        raise AssertionError("merged discovery must not run for default profile")

    monkeypatch.setattr(merged_pkg, "_discover_merged_modules", _fail)
    _patch_config(monkeypatch, {})
    assert len(_names(create_app(root=str(tmp_path), profile="default"))) == 25


# ---------------------------------------------------------------------------
# Non-default profiles (final matrix)
# ---------------------------------------------------------------------------


def test_harness_profiles_match_final_matrix(tmp_path, monkeypatch):
    _patch_config(monkeypatch, {})
    harness = _names(create_app(root=str(tmp_path), profile="harness"))
    assert harness == _HARNESS_SET
    assert len(harness) == 18
    harness_apply = _names(create_app(root=str(tmp_path), profile="harness-apply"))
    assert harness_apply == _HARNESS_APPLY_SET
    assert len(harness_apply) == 20
    all_tools = _names(create_app(root=str(tmp_path), profile="all"))
    assert all_tools == _ALL_SET
    assert len(all_tools) == 42
    assert {"batho_build", "batho_export", "batho_gc", "batho_load"} <= all_tools
    assert _MERGED_SET <= harness < harness_apply < all_tools
    default_tools = _names(create_app(root=str(tmp_path), profile="default"))
    assert len(default_tools) == 25
    assert not (default_tools & _MERGED_SET)


@pytest.mark.parametrize(
    "profile, expected_count, expected_set",
    [
        ("harness", 16, _HARNESS_SET - _SESSION_SET),
        ("harness-apply", 18, _HARNESS_APPLY_SET - _SESSION_SET),
        ("all", 40, _ALL_SET - _SESSION_SET),
    ],
)
def test_non_default_sessions_disabled(
    tmp_path, monkeypatch, profile, expected_count, expected_set
):
    _patch_config(monkeypatch, {"mcp": {"sessions": {"enabled": False}}})
    names = _names(create_app(root=str(tmp_path), profile=profile))
    assert len(names) == expected_count
    assert names == expected_set
    assert "batho_session" not in names
    assert "batho_session_status" not in names
    assert _MERGED_SET <= names


def test_non_default_enabled_only_narrows(tmp_path, monkeypatch):
    _patch_config(
        monkeypatch,
        {
            "mcp": {
                "profile": "harness",
                "tools": {
                    "enabled": ["batho_status", "graph_overview", "batho_build"]
                },
            }
        },
    )
    assert _names(create_app(root=str(tmp_path))) == {"batho_status"}

    _patch_config(
        monkeypatch,
        {"mcp": {"tools": {"enabled": ["batho_build", "graph_overview"]}}},
    )
    assert _names(create_app(root=str(tmp_path), profile="all")) == {
        "batho_build",
        "graph_overview",
    }

    _patch_config(monkeypatch, {})
    assert (
        _names(
            create_app(
                root=str(tmp_path),
                profile="harness",
                enabled_tools={"graph_overview"},
            )
        )
        == set()
    )


def test_non_default_disabled_narrows_within_profile(tmp_path, monkeypatch):
    _patch_config(
        monkeypatch,
        {"mcp": {"profile": "harness", "tools": {"disabled": ["batho_status"]}}},
    )
    expected = _HARNESS_SET - {"batho_status"}
    assert _names(create_app(root=str(tmp_path))) == expected
    assert (
        _names(
            create_app(
                root=str(tmp_path),
                profile="harness",
                disabled_tools={"batho_status"},
            )
        )
        == expected
    )


def test_non_default_ignores_toolsets(tmp_path, monkeypatch):
    _patch_config(
        monkeypatch,
        {
            "mcp": {
                "toolsets": {
                    "admin": False,
                    "diagnostics": False,
                    "session": False,
                }
            }
        },
    )
    harness = _names(create_app(root=str(tmp_path), profile="harness"))
    assert "batho_status" in harness
    assert "batho_session" in harness
    all_tools = _names(create_app(root=str(tmp_path), profile="all"))
    assert {"batho_build", "batho_status", "batho_session"} <= all_tools


@pytest.mark.parametrize(
    "profile, expected_count",
    [("default", 25), ("harness", 18), ("harness-apply", 20), ("all", 42)],
)
def test_batho_status_reports_effective_tool_count(
    tmp_path, monkeypatch, profile, expected_count
):
    _patch_config(monkeypatch, {})
    app = create_app(root=str(tmp_path), profile=profile)
    result = asyncio.run(app.call_tool("batho_status", {"repo": "default"}))
    assert not result.is_error
    assert result.structured_content["server"]["tool_count"] == expected_count


# ---------------------------------------------------------------------------
# Merged scaffold contract
# ---------------------------------------------------------------------------


def test_merged_context_and_registration_dispatch(monkeypatch):
    import batho.mcp.merged as merged_pkg

    calls: list[tuple[str, list[str]]] = []

    def good_register(app, ctx):
        calls.append(("good", sorted(ctx.allowed_names)))

    def bad_register(app, ctx):
        calls.append(("bad", sorted(ctx.allowed_names)))
        raise RuntimeError("boom")

    def skipped_register(app, ctx):
        calls.append(("skipped", sorted(ctx.allowed_names)))

    def _discover():
        return [
            (
                "batho.mcp.merged.good",
                object(),
                ("batho_overview", "batho_query"),
                good_register,
            ),
            (
                "batho.mcp.merged.bad",
                object(),
                ("batho_entity",),
                bad_register,
            ),
            (
                "batho.mcp.merged.skipped",
                object(),
                ("batho_metadata",),
                skipped_register,
            ),
        ]

    monkeypatch.setattr(merged_pkg, "_discover_merged_modules", _discover)
    allowed = frozenset({"batho_overview", "batho_entity"})
    ctx = merged_pkg.MergedToolContext(
        profile="harness",
        allowed_names=allowed,
        app=object(),
        _tool_names_getter=lambda: {"batho_overview", "batho_status"},
    )
    registered = merged_pkg.register_merged_tools(object(), ctx)
    assert registered == ("batho_overview",)
    assert calls == [
        ("good", sorted(allowed)),
        ("bad", sorted(allowed)),
    ]
    assert ctx.effective_tool_names() == ("batho_overview", "batho_status")
    assert ctx.tool_names == ("batho_overview", "batho_status")
    assert ctx.is_allowed("batho_overview")
    assert not ctx.is_allowed("batho_query")

    empty_ctx = merged_pkg.MergedToolContext(profile="harness")
    assert merged_pkg.register_merged_tools(object(), empty_ctx) == ()
    assert empty_ctx.effective_tool_names() == ()


# ---------------------------------------------------------------------------
# CLI: --profile, --list-tools [--json]
# ---------------------------------------------------------------------------


def _capture_run_server(monkeypatch: pytest.MonkeyPatch, cfg: dict) -> list[dict]:
    import batho.cli.mcp as cli_mcp
    import batho.install as install_mod
    import batho.mcp.server as server_mod

    _patch_config(monkeypatch, cfg)
    monkeypatch.setattr(install_mod, "auto_sync_if_needed", lambda **k: False)
    ran: list[dict] = []
    monkeypatch.setattr(server_mod, "run_server", lambda **k: ran.append(k))
    return ran


def test_parser_profile_and_list_tools_flags():
    import batho_cli

    parser = batho_cli._build_parser()
    defaults = parser.parse_args(["mcp"])
    assert defaults.profile is None
    assert defaults.list_tools is False
    assert defaults.json is False
    parsed = parser.parse_args(
        ["mcp", "--profile", "harness", "--list-tools", "--json"]
    )
    assert parsed.profile == "harness"
    assert parsed.list_tools is True
    assert parsed.json is True
    with pytest.raises(SystemExit):
        parser.parse_args(["mcp", "--profile", "bogus"])


def test_cli_profile_precedence(tmp_path, monkeypatch):
    import batho.cli.mcp as cli_mcp

    ran = _capture_run_server(monkeypatch, {"mcp": {"profile": "harness"}})
    assert cli_mcp.cmd_mcp(_cli_args(tmp_path)) == 0
    assert ran[-1]["profile"] == "harness"

    ran = _capture_run_server(monkeypatch, {"mcp": {"profile": "harness"}})
    assert cli_mcp.cmd_mcp(_cli_args(tmp_path, profile="all")) == 0
    assert ran[-1]["profile"] == "all"

    ran = _capture_run_server(monkeypatch, {})
    assert cli_mcp.cmd_mcp(_cli_args(tmp_path)) == 0
    assert ran[-1]["profile"] == "default"


def test_cli_unknown_profile_returns_error(tmp_path, monkeypatch, capsys):
    import batho.cli.mcp as cli_mcp

    ran = _capture_run_server(monkeypatch, {"mcp": {"profile": "bogus"}})
    assert cli_mcp.cmd_mcp(_cli_args(tmp_path)) == 2
    assert ran == []
    err = capsys.readouterr().err
    assert "bogus" in err
    assert "default, harness, harness-apply, all" in err


def test_cli_non_default_ignores_toolsets_and_default_disabled(tmp_path, monkeypatch):
    import batho.cli.mcp as cli_mcp

    ran = _capture_run_server(
        monkeypatch, {"mcp": {"toolsets": {"admin": False}}}
    )
    assert cli_mcp.cmd_mcp(_cli_args(tmp_path, profile="all")) == 0
    assert ran[-1]["profile"] == "all"
    assert ran[-1]["disabled_tools"] == set()
    assert ran[-1]["enabled_tools"] is None

    ran = _capture_run_server(
        monkeypatch,
        {
            "mcp": {
                "profile": "harness",
                "tools": {"enabled": ["batho_status"]},
            }
        },
    )
    assert cli_mcp.cmd_mcp(_cli_args(tmp_path)) == 0
    assert ran[-1]["profile"] == "harness"
    assert ran[-1]["enabled_tools"] == {"batho_status"}
    assert ran[-1]["disabled_tools"] == set()

    ran = _capture_run_server(
        monkeypatch,
        {
            "mcp": {
                "profile": "harness",
                "tools": {"disabled": ["batho_status", "list_repos"]},
            }
        },
    )
    assert (
        cli_mcp.cmd_mcp(
            _cli_args(tmp_path, enable_tool=["batho_status"])
        )
        == 0
    )
    assert ran[-1]["disabled_tools"] == {"list_repos"}


def test_list_tools_plain_respects_profile_and_sessions(
    tmp_path, monkeypatch, capsys
):
    import batho.cli.mcp as cli_mcp
    import batho.install as install_mod
    import batho.mcp.server as server_mod

    _patch_config(monkeypatch, {})
    called: list[str] = []
    monkeypatch.setattr(
        server_mod, "run_server", lambda **k: called.append("run_server")
    )
    monkeypatch.setattr(
        install_mod, "auto_sync_if_needed", lambda **k: called.append("sync")
    )

    for profile, expected in (
        ("harness", _HARNESS_SET),
        ("harness-apply", _HARNESS_APPLY_SET),
        ("all", _ALL_SET),
    ):
        rc = cli_mcp.cmd_mcp(_cli_args(tmp_path, profile=profile, list_tools=True))
        out = capsys.readouterr().out
        assert rc == 0
        assert called == []
        lines = out.strip().splitlines()
        assert lines == sorted(expected), profile
        assert lines == sorted(lines)
        assert len(lines) == len(expected)

    rc = cli_mcp.cmd_mcp(_cli_args(tmp_path, profile="default", list_tools=True))
    default_names = capsys.readouterr().out.strip().splitlines()
    assert rc == 0
    assert len(default_names) == 25
    assert default_names == sorted(_DEFAULT_EXPOSED_SET)
    assert "batho_build" not in default_names
    assert not (set(default_names) & _MERGED_SET)

    rc = cli_mcp.cmd_mcp(
        _cli_args(
            tmp_path,
            profile="default",
            list_tools=True,
            enable_tool=["batho_build"],
        )
    )
    enabled_default = capsys.readouterr().out.strip().splitlines()
    assert "batho_build" in enabled_default
    assert len(enabled_default) == 26

    _patch_config(monkeypatch, {"mcp": {"sessions": {"enabled": False}}})
    for profile, expected in (
        ("harness", _HARNESS_SET - _SESSION_SET),
        ("harness-apply", _HARNESS_APPLY_SET - _SESSION_SET),
        ("all", _ALL_SET - _SESSION_SET),
    ):
        rc = cli_mcp.cmd_mcp(_cli_args(tmp_path, profile=profile, list_tools=True))
        disabled_session_names = capsys.readouterr().out.strip().splitlines()
        assert rc == 0
        assert disabled_session_names == sorted(expected), profile
        assert "batho_session" not in disabled_session_names
        assert "batho_session_status" not in disabled_session_names


def test_list_tools_json_deterministic_descriptors(
    tmp_path, monkeypatch, capsys
):
    import batho.cli.mcp as cli_mcp
    import batho.install as install_mod
    import batho.mcp.server as server_mod

    _patch_config(monkeypatch, {})
    called: list[str] = []
    monkeypatch.setattr(
        server_mod, "run_server", lambda **k: called.append("run_server")
    )
    monkeypatch.setattr(
        install_mod, "auto_sync_if_needed", lambda **k: called.append("sync")
    )

    args = _cli_args(tmp_path, profile="harness", list_tools=True, json=True)
    assert cli_mcp.cmd_mcp(args) == 0
    first = capsys.readouterr().out
    assert cli_mcp.cmd_mcp(args) == 0
    second = capsys.readouterr().out
    assert first == second
    assert called == []

    descriptors = json.loads(first)
    assert isinstance(descriptors, list)
    names = [item["name"] for item in descriptors]
    assert names == sorted(names)
    assert names == sorted(_HARNESS_SET)
    for item in descriptors:
        assert {
            "name",
            "title",
            "description",
            "inputSchema",
            "outputSchema",
            "annotations",
            "profiles",
        } <= set(item)
        assert isinstance(item["inputSchema"], dict)
        assert isinstance(item["outputSchema"], dict)
        assert isinstance(item["profiles"], list)
    by_name = {item["name"]: item for item in descriptors}
    assert by_name["batho_status"]["profiles"] == [
        "default",
        "harness",
        "harness-apply",
        "all",
    ]
    assert by_name["batho_session"]["profiles"] == [
        "default",
        "harness",
        "harness-apply",
        "all",
    ]
    assert by_name["batho_overview"]["profiles"] == [
        "harness",
        "harness-apply",
        "all",
    ]

    for profile, expected in (
        ("default", _DEFAULT_EXPOSED_SET),
        ("harness", _HARNESS_SET),
        ("harness-apply", _HARNESS_APPLY_SET),
        ("all", _ALL_SET),
    ):
        profile_args = _cli_args(tmp_path, profile=profile, list_tools=True, json=True)
        assert cli_mcp.cmd_mcp(profile_args) == 0
        first_profile_out = capsys.readouterr().out
        assert cli_mcp.cmd_mcp(profile_args) == 0
        second_profile_out = capsys.readouterr().out
        assert first_profile_out == second_profile_out, profile
        profile_descriptors = json.loads(first_profile_out)
        profile_names = [item["name"] for item in profile_descriptors]
        assert profile_names == sorted(expected), profile
        assert profile_names == sorted(profile_names)
        if profile == "default":
            assert not (set(profile_names) & _MERGED_SET)
        else:
            assert _MERGED_SET <= set(profile_names)

    assert cli_mcp.cmd_mcp(
        _cli_args(tmp_path, profile="default", list_tools=True, json=True)
    ) == 0
    default_descriptors = {
        item["name"]: item for item in json.loads(capsys.readouterr().out)
    }
    assert default_descriptors["refine_trial"]["profiles"] == [
        "default",
        "harness-apply",
        "all",
    ]
    assert default_descriptors["graph_overview"]["profiles"] == ["default", "all"]


def test_list_tools_unknown_profile_errors_without_server(
    tmp_path, monkeypatch, capsys
):
    import batho.cli.mcp as cli_mcp
    import batho.install as install_mod
    import batho.mcp.server as server_mod

    _patch_config(monkeypatch, {"mcp": {"profile": "bogus"}})
    called: list[str] = []
    monkeypatch.setattr(
        server_mod, "run_server", lambda **k: called.append("run_server")
    )
    monkeypatch.setattr(
        install_mod, "auto_sync_if_needed", lambda **k: called.append("sync")
    )
    rc = cli_mcp.cmd_mcp(_cli_args(tmp_path, list_tools=True))
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    assert "bogus" in captured.err
    assert "harness-apply" in captured.err
    assert called == []
