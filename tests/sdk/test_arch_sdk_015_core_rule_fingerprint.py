"""ARCH-SDK-015 regression: core rule packs are fingerprint-visible
symmetrically with external rule packs, including source-content changes.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

from batho_plugin import core as core_pack
from batho_plugin import load_host
from batho_plugin.fingerprint import fingerprint_from_host


def test_arch_sdk_015_core_rule_packs_registered_in_host() -> None:
    host = load_host()
    rule_regs = host.rule_registrations()
    assert len(rule_regs) == 25
    ids = {reg.plugin_id for reg in rule_regs}
    assert "bsg_graph_foundation" in ids
    assert "bsg_file_categorization" in ids
    assert "bsg_detection_cicd" in ids
    for reg in rule_regs:
        assert reg.rule_ids
        assert len(reg.source_hash) == 64
    # Deterministic across fresh hosts.
    other = load_host()
    assert fingerprint_from_host(host) == fingerprint_from_host(other)
    assert [reg.plugin_id for reg in rule_regs] == [
        reg.plugin_id for reg in other.rule_registrations()
    ]


def test_arch_sdk_015_core_rule_content_change_changes_fingerprint(
    monkeypatch,
) -> None:
    base_host = load_host()
    base_fp = fingerprint_from_host(base_host)
    original = core_pack.load_rule_pack_plugins

    def _mutated(pack_dir: Path):
        plugins = original(pack_dir)
        first = plugins[0]
        changed = dataclasses.replace(
            first, source_hash="0" * 64, rule_ids=first.rule_ids + ("new-rule",)
        )
        return [changed, *plugins[1:]]

    monkeypatch.setattr(core_pack, "load_rule_pack_plugins", _mutated)
    mutated_host = load_host()
    assert fingerprint_from_host(mutated_host) != base_fp


def test_arch_sdk_015_rule_ids_change_changes_fingerprint() -> None:
    host_a = load_host()
    fp_a = fingerprint_from_host(host_a)
    host_b = load_host()
    reg = host_b._rules[
        next(iter(host_b._rules))
    ]
    host_b._rules[reg.plugin_id] = dataclasses.replace(
        reg, rule_ids=reg.rule_ids + ("fingerprint-probe",)
    )
    assert fingerprint_from_host(host_b) != fp_a
