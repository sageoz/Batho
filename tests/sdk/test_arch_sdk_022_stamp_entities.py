"""ARCH-SDK-022 regression: stamp_entities uses an explicit stub-key constant,
single meta.update per entity, and honest stamp counting/reporting.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from batho_plugin import PluginContext, PluginData, PluginHost, Stage
from batho_plugin.hooks import StampLanguageHook, stamp_entities
from batho_plugin.hooks.stamp_language import _STUB_HINT_KEYS


@dataclass
class _Ent:
    metadata: dict = field(default_factory=dict)


def test_arch_sdk_022_stub_hint_keys_constant() -> None:
    assert _STUB_HINT_KEYS == frozenset({"stub_resolution_state", "reference_type"})
    assert isinstance(_STUB_HINT_KEYS, frozenset)


def test_arch_sdk_022_stamp_semantics_and_counts() -> None:
    stub_a = _Ent(metadata={"stub_resolution_state": "pending"})
    stub_b = _Ent(metadata={"reference_type": "reads"})
    normal = _Ent(metadata={})
    calls: list[_Ent] = []
    stamped = stamp_entities(
        [stub_a, stub_b, normal],
        "python",
        ecosystem="Python",
        on_stamped=calls.append,
    )
    assert stamped == 3
    assert stub_a.metadata == {
        "stub_resolution_state": "pending", "bsg.language": "Python",
    }
    assert "language" not in stub_a.metadata
    assert stub_b.metadata == {
        "reference_type": "reads", "bsg.language": "Python",
    }
    assert "language" not in stub_b.metadata
    assert normal.metadata == {"language": "python", "bsg.language": "Python"}
    assert calls == [stub_a, stub_b, normal]


def test_arch_sdk_022_stub_without_ecosystem_is_untouched() -> None:
    stub = _Ent(metadata={"stub_resolution_state": "pending"})
    calls: list[_Ent] = []
    assert stamp_entities([stub], "python", on_stamped=calls.append) == 0
    assert stub.metadata == {"stub_resolution_state": "pending"}
    assert calls == []


def test_arch_sdk_022_no_language_is_noop() -> None:
    ent = _Ent(metadata={})
    calls: list[_Ent] = []
    assert stamp_entities([ent], None, ecosystem="Python", on_stamped=calls.append) == 0
    assert ent.metadata == {}
    assert calls == []


def test_arch_sdk_022_hook_detail_reports_stamped_keys() -> None:
    class _EcoPack:
        plugin_id = "eco"
        version = "1.0"

        def compile(self) -> PluginData:
            return PluginData(
                maps={"language_ecosystem": {"python": "Python"}},
            )

    host = PluginHost()
    host.register_data(_EcoPack())
    host.register_hook(StampLanguageHook())
    ents = [
        _Ent(metadata={}),
        _Ent(metadata={"stub_resolution_state": "pending"}),
    ]
    ctx = PluginContext(
        file_path="a.py", root_path=Path("."), language="python", entities=ents
    )
    results = host.dispatch(Stage.ON_POST_ENTITIES, ctx)
    assert results[0].changed is True
    assert results[0].detail["stamped"] == 2
    assert results[0].detail["stamped_keys"] == {
        "bsg.language": 2,
        "language": 1,
    }
