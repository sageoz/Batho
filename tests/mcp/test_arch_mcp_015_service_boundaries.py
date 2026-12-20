"""ARCH-MCP-015: MCP consumes public services and never imports the CLI layer."""

from __future__ import annotations

import ast
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_MCP = _REPO / "batho" / "mcp"
_PRIVATE_NAMES = frozenset({
    "_default_plugins_dir",
    "_plugin_files_in_dir",
    "_scan_plugin_hashes",
    "_plugin_file_state",
    "_noise_sets",
    "_is_noise_path",
})


def test_arch_mcp_015_no_cli_imports():
    offenders: list[str] = []
    for path in sorted(_MCP.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.module == "batho.cli" or node.module.startswith("batho.cli."):
                    offenders.append(f"{path.name}:{node.lineno}: {node.module}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "batho.cli" or alias.name.startswith("batho.cli."):
                        offenders.append(f"{path.name}:{node.lineno}: {alias.name}")
    assert not offenders, offenders


def test_arch_mcp_015_no_private_service_helper_imports():
    offenders: list[str] = []
    for path in sorted(_MCP.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name in _PRIVATE_NAMES:
                        offenders.append(
                            f"{path.name}:{node.lineno}: "
                            f"{node.module}.{alias.name}"
                        )
    assert not offenders, offenders
