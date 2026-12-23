"""tests/integration/orchestrator/test_orchestrator_plugins_apply_strip_preserves_hook_owned_and_engine_keys.py — behaviour-split from tests/integration/orchestrator/test_orchestrator_plugins_apply.py."""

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








def test_strip_preserves_hook_owned_and_engine_keys():
    """T21: _strip_rule_owned_state removes rule-owned bsg.* stamps but keeps
    the E2 hook keys (access_type, rationale_kind, marker_comment,
    line_scan_fallback — never bsg-prefixed), the hook-stamped bsg.language,
    and the bsg.index_id run nonce."""
    from batho.core.schemas import Entity, EntityType
    from batho.modules.graph.builder.codegraph import InMemoryGraph
    from batho.orchestrator.plugins_apply import _strip_rule_owned_state

    ent = Entity(
        type=EntityType.FUNCTION,
        name="f",
        file="src/a.py",
        start_line=1,
        end_line=2,
        start_byte=0,
        end_byte=5,
        signature="def f()",
        metadata={
            "access_type": "read",  # E2 hook key — survives
            "rationale_kind": "marker",  # E2 hook key — survives
            "marker_comment": "NOTE",  # E2 hook key — survives
            "line_scan_fallback": True,  # E2 hook key — survives
            "language": "python",  # engine key — survives
            "bsg.language": "Python",  # hook-stamped (T10) — survives
            "bsg.index_id": "idx-1",  # run nonce — survives
            "bsg.category": "SOURCE",  # rule-owned — stripped
            "bsg.scope_tier": "module",  # rule-owned — stripped
            "bsg.rules": ["category-source-extension"],  # stripped
        },
        id_override="src/a.py::f",
    )
    graph = InMemoryGraph(entities={ent.id: ent}, relationships=[])
    _strip_rule_owned_state(graph)
    meta = graph.entities[ent.id].metadata
    for k in (
        "access_type",
        "rationale_kind",
        "marker_comment",
        "line_scan_fallback",
        "language",
        "bsg.language",
        "bsg.index_id",
    ):
        assert k in meta, f"{k} should survive the strip"
    for k in ("bsg.category", "bsg.scope_tier", "bsg.rules"):
        assert k not in meta, f"{k} should be stripped"


def test_unchanged_apply_preserves_refined_communities(tmp_path):
    """A no-op re-apply must not rebuild over Level-2 merge/split state."""
    from batho.core.config.loader import reload_config
    from batho.modules.storage.arrow_bundle.schemas import COMMUNITIES_SCHEMA
    from batho.orchestrator.plugins_apply import (
        PluginsApplyOptions,
        run_plugins_apply,
    )

    _seed_artifact(tmp_path)
    _write_plugin(tmp_path)
    reload_config()
    first = run_plugins_apply(PluginsApplyOptions(root=tmp_path))
    assert first.success, first.message

    db = BathoBundle(tmp_path)
    refined_rows = [
        {
            "community_id": 0,
            "name": "refined",
            "entity_count": 0,
            "file_count": 0,
            "top_entities": [],
            "description": "",
            "file_paths": [],
            "member_entity_ids": [],
            "is_singleton": False,
            "absorbed_into": None,
            "heuristic_label": "refined",
            "parent_id": None,
            "level": 0,
            "llm_label": "Refined",
            "label_source": "agent:test",
            "label_input_hash": "abc123",
            "label_model": "test",
        }
    ]
    db.commit_simple_table(
        "communities", refined_rows, COMMUNITIES_SCHEMA, db.get_latest_run_id()
    )
    comm_path = db._manager.active_path("communities")
    assert comm_path is not None
    refined_bytes = comm_path.read_bytes()

    second = run_plugins_apply(PluginsApplyOptions(root=tmp_path))
    assert second.success, second.message
    assert second.entities_updated == 0
    assert comm_path.read_bytes() == refined_bytes
    assert db._manager.active_path("communities") == comm_path
    assert not any("refinements must be re-applied" in w for w in second.warnings)
    reload_config()


class TestApplyPreservesPluginsSection:
    def _seed_with_plugin_report(self, root: Path) -> None:
        """Seed artifact + base-run plugin_report (as a real build writes)."""
        db = _seed_artifact(root)
        internal = db.get_run_internal_id("r1")
        db.finalize_run_artifacts(
            internal,
            {
                "plugin_report": {
                    "fingerprint": "abc123",
                    "packs": [
                        {"id": "lang-python", "class": "data", "version": "1.0.0"},
                        {
                            "id": "batho_plugin.hooks.rationale",
                            "class": "hook",
                            "version": "2.0.0",
                        },
                    ],
                    "hook_telemetry": {
                        "plugins": {
                            "batho_plugin.hooks.rationale": {
                                "calls": 3,
                                "total_ns": 1000,
                                "changed": 1,
                                "errors": 0,
                                "avg_ns": 333,
                            },
                        },
                    },
                },
            },
        )

    def test_overview_keeps_plugins_section_after_apply(self, tmp_path):
        """Regression: pre-fix, apply rewrote overview.md without
        plugin_report → the Plugins section silently disappeared."""
        from batho.core.config.loader import reload_config
        from batho.orchestrator.plugins_apply import (
            PluginsApplyOptions,
            run_plugins_apply,
        )

        self._seed_with_plugin_report(tmp_path)
        _write_plugin(tmp_path)
        reload_config()
        result = run_plugins_apply(PluginsApplyOptions(root=tmp_path))
        assert result.success, result.message

        md = (tmp_path / ".batho" / "report" / "overview.md").read_text(
            encoding="utf-8"
        )
        assert "## Plugins" in md
        assert "`lang-python`" in md
        assert "## Plugin Hooks" in md
        reload_config()

    def test_plugin_report_propagates_to_apply_run(self, tmp_path):
        """Chained applies: the apply run's own artifacts must carry the
        plugin_report so a second apply on top of it still renders it."""
        from batho.core.config.loader import reload_config
        from batho.orchestrator.plugins_apply import (
            PluginsApplyOptions,
            run_plugins_apply,
        )

        self._seed_with_plugin_report(tmp_path)
        _write_plugin(tmp_path)
        reload_config()
        assert run_plugins_apply(PluginsApplyOptions(root=tmp_path)).success

        db = BathoBundle(tmp_path)
        rid = db.get_latest_run_id()
        arts = db.get_run_artifacts(db.get_run_internal_id(rid)) or {}
        assert (arts.get("plugin_report") or {}).get("fingerprint") == "abc123"

        # second apply — base is now the first apply's run
        assert run_plugins_apply(PluginsApplyOptions(root=tmp_path)).success
        md = (tmp_path / ".batho" / "report" / "overview.md").read_text(
            encoding="utf-8"
        )
        assert "## Plugins" in md
        reload_config()


def test_apply_creates_agent_layout(tmp_path):
    """Spec-03 §9: `.batho/agent/{decisions,plugins}/` exists after any
    `plugins apply` run."""
    from batho.core.config.loader import reload_config
    from batho.orchestrator.plugins_apply import (
        PluginsApplyOptions,
        run_plugins_apply,
    )

    _seed_artifact(tmp_path)
    _write_plugin(tmp_path)
    reload_config()
    result = run_plugins_apply(PluginsApplyOptions(root=tmp_path))
    assert result.success, result.message
    assert (tmp_path / ".batho" / "agent" / "decisions").is_dir()
    assert (tmp_path / ".batho" / "agent" / "plugins").is_dir()
    reload_config()


def test_apply_detection_disabled_clears_communities(tmp_path):
    """c77c8646a036 (disabled half, apply orchestrator): an apply run with
    `community_detection.enabled: false` truncates a pre-existing
    communities.ipc to an empty table."""
    from batho.core.config.loader import reload_config
    from batho.modules.storage.arrow_bundle.writer import read_ipc_table
    from batho.orchestrator.plugins_apply import (
        PluginsApplyOptions,
        run_plugins_apply,
    )

    _seed_artifact(tmp_path)
    _write_plugin(tmp_path)
    reload_config()
    first = run_plugins_apply(PluginsApplyOptions(root=tmp_path))
    assert first.success, first.message
    db = BathoBundle(tmp_path)
    comm_path = db._manager.active_path("communities")
    assert comm_path is not None, "first apply wrote no communities table"

    (tmp_path / "batho.yaml").write_text(
        "rules:\n  enabled: true\n  auto_load_all_plugins: false\n"
        "  builtin_plugins: []\n  custom_rules_dir: .batho/plugins\n"
        "community_detection:\n  enabled: false\n",
        encoding="utf-8",
    )
    reload_config()
    second = run_plugins_apply(PluginsApplyOptions(root=tmp_path))
    assert second.success, second.message
    cleared_path = db._manager.active_path("communities")
    assert cleared_path is not None
    assert cleared_path != comm_path
    assert (
        read_ipc_table(cleared_path).num_rows == 0
    ), "detection-disabled apply left stale community rows"
    reload_config()


def test_apply_detection_failure_retains_file_and_zeroes_review(tmp_path, monkeypatch):
    """c77c8646a036 (failure half, apply orchestrator): a refresh exception
    retains the old communities.ipc rows (label carry-forward) but the
    review bundle regenerates as zero-state — stale rows never masquerade
    as fresh stats."""
    import json as _json

    import batho.modules.graph.community as community_mod
    from batho.core.config.loader import reload_config
    from batho.modules.storage.arrow_bundle.schemas import COMMUNITIES_SCHEMA
    from batho.modules.storage.arrow_bundle.writer import read_ipc_table
    from batho.orchestrator.plugins_apply import (
        PluginsApplyOptions,
        run_plugins_apply,
    )

    _seed_artifact(tmp_path)
    _write_plugin(tmp_path)
    reload_config()
    first = run_plugins_apply(PluginsApplyOptions(root=tmp_path))
    assert first.success, first.message

    # Seed a community-bearing generation so the stale state is real.
    db = BathoBundle(tmp_path)
    stale_rows = [
        {
            "community_id": 0,
            "name": "stale",
            "entity_count": 1,
            "file_count": 1,
            "top_entities": [],
            "description": "",
            "file_paths": ["app/x.py"],
            "member_entity_ids": [f"{tmp_path}/app/x.py::foo"],
            "is_singleton": False,
            "absorbed_into": None,
            "heuristic_label": "stale",
            "parent_id": None,
            "level": 0,
            "llm_label": None,
            "label_source": None,
            "label_input_hash": None,
            "label_model": None,
        }
    ]
    db.commit_simple_table(
        "communities", stale_rows, COMMUNITIES_SCHEMA, db.get_latest_run_id()
    )
    comm_path = db._manager.active_path("communities")
    assert comm_path is not None

    # Change the rule set so the apply's community refresh actually fires
    # (strip of the old quarantine stamp changes the structure signature).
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

    def _boom(graph, cfg):
        raise RuntimeError("simulated detection failure")

    monkeypatch.setattr(community_mod, "detect_communities", _boom)
    second = run_plugins_apply(PluginsApplyOptions(root=tmp_path))
    assert second.success, second.message

    retained_path = db._manager.active_path("communities")
    assert retained_path == comm_path
    assert (
        read_ipc_table(retained_path).to_pylist() == stale_rows
    ), "detection failure must retain the old communities rows"
    stats_path = tmp_path / ".batho" / "review" / "stats.json"
    stats = _json.loads(stats_path.read_text(encoding="utf-8"))
    assert (
        stats.get("communities") == 0
    ), "review bundle presented stale communities as fresh"
    reload_config()
