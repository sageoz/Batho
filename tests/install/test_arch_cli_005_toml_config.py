"""ARCH-CLI-005: TOML client config must be parsed/validated, not
regex-merged blindly."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from batho.install import mcp_config
from batho.install.mcp_config import McpConfigError


@pytest.fixture
def pinned_argv(monkeypatch):
    argv = ["/usr/local/bin/batho", "mcp"]
    monkeypatch.setattr(mcp_config, "server_argv", lambda: argv)
    return argv


def _codex_target(isolated_home: Path):
    (isolated_home / ".codex").mkdir(parents=True, exist_ok=True)
    targets = mcp_config.compute_mcp_targets(agents=["codex"])
    assert len(targets) == 1 and targets[0].fmt == "toml"
    return targets[0]


def test_arch_cli_005_corrupt_toml_is_refused(
    isolated_home: Path, empty_path: Path, pinned_argv
) -> None:
    target = _codex_target(isolated_home)
    path = target.config_path
    original = 'model = "gpt-5"\n[mcp_servers.batho\ncommand = "broken"\n'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(original, encoding="utf-8")

    with pytest.raises(McpConfigError, match="not valid TOML"):
        mcp_config._write_target(target)
    assert path.read_text(encoding="utf-8") == original

    records = mcp_config.install_mcp_config(agents=["codex"])
    assert len(records) == 1
    assert records[0].status.startswith("error(")
    assert path.read_text(encoding="utf-8") == original


def test_arch_cli_005_array_of_tables_is_refused(
    isolated_home: Path, empty_path: Path, pinned_argv
) -> None:
    target = _codex_target(isolated_home)
    path = target.config_path
    original = (
        "[[mcp_servers.batho]]\n"
        'command = "/old/batho"\n'
        'args = ["mcp"]\n'
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(original, encoding="utf-8")

    with pytest.raises(McpConfigError):
        mcp_config._write_target(target)
    assert path.read_text(encoding="utf-8") == original


def test_arch_cli_005_commented_section_is_not_confused_with_live_table(
    isolated_home: Path, empty_path: Path, pinned_argv
) -> None:
    target = _codex_target(isolated_home)
    path = target.config_path
    original = (
        "# [mcp_servers.batho] commented out in the user's file\n"
        'model = "gpt-5"\n'
        "\n"
        "[other_section]\n"
        'key = "value"\n'
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(original, encoding="utf-8")

    status = mcp_config._write_target(target)
    assert status == "installed"
    text = path.read_text(encoding="utf-8")
    parsed = tomllib.loads(text)
    assert parsed["mcp_servers"]["batho"] == {
        "command": pinned_argv[0],
        "args": list(pinned_argv[1:]),
    }
    assert parsed["other_section"]["key"] == "value"
    assert "# [mcp_servers.batho] commented out" in text


def test_arch_cli_005_existing_table_replaced_and_result_valid_toml(
    isolated_home: Path, empty_path: Path, pinned_argv
) -> None:
    target = _codex_target(isolated_home)
    path = target.config_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "[mcp_servers.batho]\n"
        'command = "/old/batho"\n'
        'args = ["mcp", "--stale"]\n'
        "\n"
        "[mcp_servers.batho_extra]\n"
        'command = "npx"\n',
        encoding="utf-8",
    )

    assert mcp_config._write_target(target) == "updated"
    parsed = tomllib.loads(path.read_text(encoding="utf-8"))
    assert parsed["mcp_servers"]["batho"] == {
        "command": pinned_argv[0],
        "args": list(pinned_argv[1:]),
    }
    assert parsed["mcp_servers"]["batho_extra"] == {"command": "npx"}
