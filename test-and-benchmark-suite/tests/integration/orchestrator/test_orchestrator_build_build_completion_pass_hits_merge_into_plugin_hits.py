"""tests/integration/orchestrator/test_orchestrator_build_build_completion_pass_hits_merge_into_plugin_hits.py — behaviour-split from tests/integration/orchestrator/test_orchestrator_build.py."""

from __future__ import annotations

import threading

from pathlib import Path

from unittest.mock import patch

import pytest

from batho.modules.storage.arrow_bundle.bundle import BathoBundle

from batho.orchestrator.build import BuildOptions, run_build

from batho.utils.file_io import InterProcessLock
from tests.integration.orchestrator.test_orchestrator_build import _community_row_count
from tests.integration.orchestrator.test_orchestrator_build import _review_stats



def test_build_completion_pass_hits_merge_into_plugin_hits(tmp_path: Path, monkeypatch):
    """cb9d4831d713: completion-pass hits aggregate into plugin_hits too —
    plugin_hits is defined as the per-rule hit sum, so a completion-only
    rule must not leave its plugin absent from plugin_hits while present in
    rule_hits. per_rule stays worker-time-only by documented contract."""
    from batho.modules.graph.builder.codegraph import CodeGraphIndexer
    from batho.modules.storage.arrow_bundle import get_bundle

    (tmp_path / "a.py").write_text("def fa():\n    return 1\n")

    real_build_graph = CodeGraphIndexer.build_graph

    def _wrapped(self, *args, **kwargs):
        graph = real_build_graph(self, *args, **kwargs)
        rules_stats = self.build_stats.setdefault("rules", {})
        rules_stats.setdefault(
            "rule_stats_payload",
            {
                "schema_version": "rule-stats.v1",
                "rules_fingerprint": "test-fingerprint",
                "rules_loaded": 1,
                "rules_loaded_names": ["quarantine-pruned-stubs"],
                "entities_updated": 0,
                "rule_hits": {},
                "plugin_hits": {},
                "rule_perf": {},
                "interception_totals": {},
                "plugin_files": {},
                "per_rule": [],
            },
        )
        # Completion-pass-only rule: keyed on stub_resolution_state, so
        # worker-time telemetry never sees its hits.
        self.rule_completion_stats = {
            "evaluated": 3,
            "hits": {"quarantine-pruned-stubs": 3},
            "plugins": {"quarantine-pruned-stubs": "custom_dir:quarantine.yaml"},
        }
        return graph

    monkeypatch.setattr(CodeGraphIndexer, "build_graph", _wrapped)
    res = run_build(BuildOptions(root=tmp_path, force_full=True, verbose=False))
    assert res.success, res.warnings

    db = get_bundle(tmp_path)
    rid = db.get_latest_run_id()
    arts = db.get_run_artifacts(db.get_run_internal_id(rid)) or {}
    rs = arts.get("rule_stats") or {}
    assert rs.get("run_kind") == "build"
    assert (rs.get("rule_hits") or {}).get("quarantine-pruned-stubs") == 3
    perf = (rs.get("rule_perf") or {}).get("quarantine-pruned-stubs") or {}
    assert perf.get("hits") == 3
    assert perf.get("plugin") == "custom_dir:quarantine.yaml"
    assert (rs.get("plugin_hits") or {}).get("custom_dir:quarantine.yaml") == 3
    # per_rule documented as worker-time-only: no row for the
    # completion-pass-only rule.
    assert not any(
        r.get("rule") == "quarantine-pruned-stubs" for r in (rs.get("per_rule") or [])
    )


def test_build_communities_cleared_when_detection_disabled(tmp_path: Path):
    """c77c8646a036 (disabled half): flipping `community_detection.enabled`
    to false after a community-bearing build must truncate communities.ipc
    to an empty table — downstream observes the true zero-community state,
    not stale rows masquerading as fresh."""
    from batho.core.config.loader import reload_config

    (tmp_path / "a.py").write_text("def fa():\n    return 1\n")
    (tmp_path / "b.py").write_text("import a\n\ndef fb():\n    return a.fa()\n")
    res = run_build(BuildOptions(root=tmp_path, force_full=True, verbose=False))
    assert res.success, res.warnings
    assert _community_row_count(tmp_path) > 0, "fixture produced no communities"
    assert _review_stats(tmp_path).get("communities", 0) > 0

    (tmp_path / "batho.yaml").write_text(
        "community_detection:\n  enabled: false\n", encoding="utf-8"
    )
    reload_config()
    res = run_build(BuildOptions(root=tmp_path, force_full=True, verbose=False))
    assert res.success, res.warnings

    assert (
        _community_row_count(tmp_path) == 0
    ), "detection-disabled rebuild left stale community rows"
    assert _review_stats(tmp_path).get("communities") == 0
    reload_config()


def test_build_detection_failure_no_stale_masquerade(tmp_path: Path, monkeypatch):
    """c77c8646a036 (failure half): a detection exception must not let the
    review bundle regenerate fresh stats over stale rows — the run degrades
    to the zero-state bundle instead."""
    import batho.modules.graph.community as community_mod

    (tmp_path / "a.py").write_text("def fa():\n    return 1\n")
    (tmp_path / "b.py").write_text("import a\n\ndef fb():\n    return a.fa()\n")
    res = run_build(BuildOptions(root=tmp_path, force_full=True, verbose=False))
    assert res.success, res.warnings
    assert _community_row_count(tmp_path) > 0, "fixture produced no communities"

    def _boom(graph, cfg):
        raise RuntimeError("simulated detection failure")

    monkeypatch.setattr(community_mod, "detect_communities", _boom)
    res = run_build(BuildOptions(root=tmp_path, force_full=True, verbose=False))
    assert res.success, res.warnings
    assert (
        _review_stats(tmp_path).get("communities") == 0
    ), "review bundle presented stale communities as fresh"


def test_no_plugins_unloads_rule_engine(monkeypatch):
    """P2 (--no-plugins semantics): the flag must disable rule loading —
    rules.custom_rules_dir and builtin packs load through
    load_effective_rules, which reads rules.* config independently in the
    parent and in every spawn worker, so the plugin-host-only flag never
    reached it (a --no-plugins build still ran 212 rules). The orchestrator
    now sets BATHO_RULES_ENABLED=false, which the config loader honors and
    spawned workers inherit."""
    import os

    from batho.orchestrator.shared import apply_no_plugins_env

    # The helper writes os.environ directly; save/restore explicitly so the
    # write cannot leak into later tests (monkeypatch.delenv on an absent
    # var registers no undo).
    saved = os.environ.pop("BATHO_RULES_ENABLED", None)
    try:
        apply_no_plugins_env(True)
        assert os.environ["BATHO_RULES_ENABLED"] == "false"

        # An explicit BATHO_RULES_ENABLED in the environment wins.
        os.environ["BATHO_RULES_ENABLED"] = "true"
        apply_no_plugins_env(True)
        assert os.environ["BATHO_RULES_ENABLED"] == "true"

        # Flag off is a no-op — the env var is not introduced.
        del os.environ["BATHO_RULES_ENABLED"]
        apply_no_plugins_env(False)
        assert "BATHO_RULES_ENABLED" not in os.environ
    finally:
        if saved is None:
            os.environ.pop("BATHO_RULES_ENABLED", None)
        else:
            os.environ["BATHO_RULES_ENABLED"] = saved
