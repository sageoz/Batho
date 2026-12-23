"""tests/integration/orchestrator/test_orchestrator_plugins_apply_apply_community_change_warning_names_replay.py — behaviour-split from tests/integration/orchestrator/test_orchestrator_plugins_apply.py."""

from __future__ import annotations

import json

from pathlib import Path

import pytest

from batho.modules.storage.arrow_bundle.bundle import BathoBundle
from tests.integration.orchestrator.test_orchestrator_plugins_apply import _latest_agent_ents
from tests.integration.orchestrator.test_orchestrator_plugins_apply import _latest_rels
from tests.integration.orchestrator.test_orchestrator_plugins_apply import _seed_artifact
from tests.integration.orchestrator.test_orchestrator_plugins_apply import _seed_two_entities
from tests.integration.orchestrator.test_orchestrator_plugins_apply import _write_edge_hint_plugin
from tests.integration.orchestrator.test_orchestrator_plugins_apply import _write_plugin
from tests.integration.orchestrator.test_orchestrator_plugins_apply import _write_plugin_body








def test_apply_community_change_warning_names_replay(tmp_path):
    """f692985c6c7b (warnings half): the community-change warnings must say
    journal replay runs automatically — manual re-application is only for
    fuzzy/conflict/dead outcomes — never that refinements 'must be
    re-applied' wholesale."""
    from batho.core.config.loader import reload_config
    from batho.orchestrator.plugins_apply import (
        PluginsApplyOptions,
        run_plugins_apply,
    )

    _seed_artifact(tmp_path)
    _write_plugin(tmp_path)
    reload_config()
    first = run_plugins_apply(PluginsApplyOptions(root=tmp_path))
    assert first.success, first.message

    # A no-match rule set strips the quarantine stamp → community inputs
    # change → the apply-time warning fires.
    (tmp_path / ".batho" / "plugins" / "quarantine.yaml").unlink()
    _write_plugin_body(
        tmp_path,
        """  - rule_id: no-match
    name: no-match
    description: matches nothing
    severity: info
    priority: 10
    enabled: true
    matchers:
      name_patterns: ["zz-no-match"]
    actions:
      metadata:
        bsg.never: true
""",
    )
    reload_config()
    second = run_plugins_apply(PluginsApplyOptions(root=tmp_path))
    assert second.success, second.message
    rebuilt = [w for w in second.warnings if "communities.ipc was rebuilt" in w]
    assert rebuilt, f"apply-time community warning missing: {second.warnings}"
    assert "replayed automatically" in rebuilt[0]
    assert not any("must be re-applied" in w for w in second.warnings)

    # Flip back to the quarantining rule set — the dry-run warning fires.
    (tmp_path / ".batho" / "plugins" / "p.yaml").unlink()
    _write_plugin(tmp_path)
    reload_config()
    dry = run_plugins_apply(PluginsApplyOptions(root=tmp_path, dry_run=True))
    assert dry.success, dry.message
    would = [w for w in dry.warnings if "would be rebuilt" in w]
    assert would, f"dry-run community warning missing: {dry.warnings}"
    assert "replayed automatically" in would[0]
    assert not any("would need re-application" in w for w in dry.warnings)
    reload_config()
