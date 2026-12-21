"""ARCH-SDK-013 regression: dependency validation understands pack-level
requires (shipped hooks/packs), warns on unresolved requires, and keeps
plugin-to-plugin cycle detection.
"""

from __future__ import annotations

import logging

import pytest

from batho_plugin import (
    PluginContext,
    PluginData,
    PluginHost,
    PluginLoadError,
    Stage,
    StageResult,
    load_host,
)


def _hook(
    plugin_id: str,
    requires: tuple[str, ...],
) -> object:
    class _H:
        pass

    _H.plugin_id = plugin_id
    _H.version = "1.0"
    _H.stages = (Stage.ON_POST_ENTITIES,)
    _H.requires = requires

    def on_post_entities(self, ctx: PluginContext) -> StageResult:
        return StageResult()

    _H.on_post_entities = on_post_entities
    return _H()


def _data_plugin(plugin_id: str, requires: tuple[str, ...]) -> object:
    class _D:
        pass

    _D.plugin_id = plugin_id
    _D.version = "1.0"
    _D.requires = requires

    def compile(self) -> PluginData:
        return PluginData()

    _D.compile = compile
    return _D()


def test_arch_sdk_013_shipped_requires_satisfied_by_loaded_pack(caplog) -> None:
    with caplog.at_level(logging.WARNING, logger="batho_plugin.host"):
        host = load_host()
    host._validate_dependency_cycles()
    assert not [
        record for record in caplog.records
        if "plugin_requires_unresolved" in record.getMessage()
    ]
    for reg in host.hook_registrations():
        assert "batho_plugin.core" in reg.requires
    assert any("batho_plugin.core" in reg.requires for reg in host.data_registrations())


def test_arch_sdk_013_unresolved_requires_logs_warning(caplog) -> None:
    host = PluginHost()
    host.register_hook(_hook("needs_missing", ("nonexistent.dep",)))
    with caplog.at_level(logging.WARNING, logger="batho_plugin.host"):
        host._validate_dependency_cycles()
    warnings = [
        record.getMessage() for record in caplog.records
        if "plugin_requires_unresolved" in record.getMessage()
    ]
    assert warnings
    assert "needs_missing" in warnings[0]
    assert "nonexistent.dep" in warnings[0]


def test_arch_sdk_013_unresolved_data_requires_logs_warning(caplog) -> None:
    host = PluginHost()
    host.register_data(_data_plugin("data_needs_missing", ("missing.pack",)))
    with caplog.at_level(logging.WARNING, logger="batho_plugin.host"):
        host._validate_dependency_cycles()
    assert any(
        "plugin_requires_unresolved" in record.getMessage()
        and "missing.pack" in record.getMessage()
        for record in caplog.records
    )


def test_arch_sdk_013_plugin_cycle_still_raises() -> None:
    host = PluginHost()
    host.register_hook(_hook("a", ("b",)))
    host.register_hook(_hook("b", ("a",)))
    with pytest.raises(PluginLoadError, match="dependency cycle"):
        host._validate_dependency_cycles()


def test_arch_sdk_013_self_cycle_raises_with_chain() -> None:
    host = PluginHost()
    host.register_hook(_hook("selfloop", ("selfloop",)))
    with pytest.raises(PluginLoadError, match="selfloop"):
        host._validate_dependency_cycles()
