"""ARCH-SDK-017 regression: the select filter validates path types fail-closed
and never aborts host construction with an unhandled AttributeError.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

from batho_plugin import PluginHost


def _register_probe_module(monkeypatch, name: str, plugins: list[object]) -> str:
    module = types.ModuleType(name)
    module.get_plugins = lambda: plugins  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, name, module)
    return name


class _RulePlugin:
    plugin_id = "other"
    version = "1.0"
    rule_ids = ("r1",)
    plugin_class = "standard"

    def __init__(self, path) -> None:
        self.path = path


def test_arch_sdk_017_pathlike_path_select_does_not_crash(monkeypatch) -> None:
    module_name = _register_probe_module(
        monkeypatch,
        "batho_plugin._probe_pathlike",
        [_RulePlugin(Path("probe_pack.yaml"))],
    )
    host = PluginHost()
    errors = host._load_pack(module_name, select=["probe_pack"])
    assert errors == []
    assert host.plugin_ids == ("other",)


def test_arch_sdk_017_invalid_path_type_fails_closed_typed(monkeypatch) -> None:
    module_name = _register_probe_module(
        monkeypatch,
        "batho_plugin._probe_bad_path",
        [
            _RulePlugin(object()),
            _RulePlugin("good_pack.yaml"),
        ],
    )
    host = PluginHost()
    errors = host._load_pack(module_name, select=["good_pack"])
    assert len(errors) == 1
    assert "plugin path must be str or PathLike" in errors[0]
    assert "object" in errors[0]
    # Per-plugin isolation: the valid sibling still registers.
    assert host.plugin_ids == ("other",)


def test_arch_sdk_017_none_path_is_skipped_without_error(monkeypatch) -> None:
    module_name = _register_probe_module(
        monkeypatch,
        "batho_plugin._probe_none_path",
        [_RulePlugin(None)],
    )
    host = PluginHost()
    assert host._load_pack(module_name, select=["anything"]) == []
    assert host.plugin_ids == ()
