"""ARCH-SDK-016 regression: register_rule applies the same boundary
validation as register_data/register_hook.
"""

from __future__ import annotations

import pytest

from batho_plugin import PluginHost, PluginLoadError


def test_arch_sdk_016_register_rule_filters_empty_rule_ids() -> None:
    host = PluginHost()
    host.register_rule("rules-pack", "1.0", ("", " rule-a ", "   ", "rule-b"))
    reg = host.rule_registrations()[0]
    assert reg.version == "1.0"
    assert reg.rule_ids == ("rule-a", "rule-b")


def test_arch_sdk_016_register_rule_rejects_bad_identity() -> None:
    host = PluginHost()
    for plugin_id, version in (
        ("", "1.0"),
        (None, "1.0"),
        ("p", None),
        ("p", ""),
        ("p", "   "),
        ("p", 2),
    ):
        with pytest.raises(PluginLoadError):
            host.register_rule(plugin_id, version, ("r",))  # type: ignore[arg-type]


def test_arch_sdk_016_register_rule_rejects_bad_rule_ids() -> None:
    host = PluginHost()
    for rule_ids in ("r1", b"r1", None, ("r1", 5), {"r1": 1}):
        with pytest.raises(PluginLoadError):
            host.register_rule("p", "1.0", rule_ids)  # type: ignore[arg-type]
    host.register_rule("ok", "1.0", ())
    assert host.rule_registrations()[0].rule_ids == ()


def test_arch_sdk_016_register_rule_rejects_bad_requires_and_source_hash() -> None:
    host = PluginHost()
    with pytest.raises(PluginLoadError):
        host.register_rule("p", "1.0", ("r",), requires=("",))
    with pytest.raises(PluginLoadError):
        host.register_rule("p2", "1.0", ("r",), requires=(5,))  # type: ignore[arg-type]
    with pytest.raises(PluginLoadError):
        host.register_rule("p3", "1.0", ("r",), source_hash=5)  # type: ignore[arg-type]


def test_arch_sdk_016_register_rule_accepts_valid_source_hash() -> None:
    host = PluginHost()
    host.register_rule(
        "valid", "1.0", ("r1",), plugin_class="core",
        requires=("batho_plugin.core",), source_hash="ab" * 32,
    )
    reg = host.rule_registrations()[0]
    assert reg.plugin_class == "core"
    assert reg.requires == ("batho_plugin.core",)
    assert reg.source_hash == "ab" * 32
