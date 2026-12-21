"""ARCH-ENRICH-007: dead enrich helpers/import aliases are removed."""

from __future__ import annotations

import ast
from pathlib import Path

from batho.modules.agent_layer import decision_fragments
from batho.modules.enrich import plugin_validation, report


def test_arch_enrich_007_dead_aliases_removed() -> None:
    assert not hasattr(plugin_validation, "validate_plugin_files")
    assert "validate_plugin_files" not in plugin_validation.__all__
    assert hasattr(plugin_validation, "validate_plugin_paths")

    assert not hasattr(decision_fragments, "community_digest_map")


def test_arch_enrich_007_report_does_not_import_fmt() -> None:
    source = Path(report.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                assert alias.name != "_fmt"
    assert not hasattr(report, "_fmt")
