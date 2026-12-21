"""ARCH-SDK-011 regression: dead PruneStubHook.decide removed; stage contract
handlers stay present and explicitly documented as dispatch contract stubs.
"""

from __future__ import annotations

from pathlib import Path

from batho_plugin import (
    PluginContext,
    PluginHost,
    Stage,
    StageResult,
    load_host,
)
from batho_plugin.hooks import LanguageDetectHook, PruneStubHook


def test_arch_sdk_011_prune_decide_removed() -> None:
    assert not hasattr(PruneStubHook, "decide")
    hook = PruneStubHook()
    assert not hasattr(hook, "decide")


def test_arch_sdk_011_stage_contract_handlers_remain() -> None:
    prune = PruneStubHook()
    result = prune.on_pre_stub_create(
        PluginContext(file_path="a.py", root_path=Path("."))
    )
    assert isinstance(result, StageResult)
    assert result.changed is False
    assert result.detail == {"per_reference": True}
    assert PruneStubHook.stages == (Stage.ON_PRE_STUB_CREATE,)

    hook = LanguageDetectHook()
    assert LanguageDetectHook.stages == (Stage.ON_FILE_DETECTED,)
    host = PluginHost()
    host.register_hook(hook)
    ctx = PluginContext(file_path="x/y.zzz", root_path=Path("."))
    results = host.dispatch(Stage.ON_FILE_DETECTED, ctx)
    assert len(results) == 1
    assert results[0].detail["language"] is None


def test_arch_sdk_011_shipped_hook_registration_and_fingerprint_stable() -> None:
    host = load_host()
    ids = set(host.plugin_ids)
    assert "batho_plugin.hooks.prune_stub" in ids
    assert "batho_plugin.hooks.language_detect" in ids
    prune_reg = next(
        r for r in host.hook_registrations()
        if r.plugin.plugin_id == "batho_plugin.hooks.prune_stub"
    )
    assert prune_reg.plugin.stages == (Stage.ON_PRE_STUB_CREATE,)
    assert prune_reg.priority == 0
