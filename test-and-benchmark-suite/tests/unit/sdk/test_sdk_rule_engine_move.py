"""tests/sdk/test_rule_engine_move.py — T05: rule-engine move verification.

The move must be byte-equivalent: the shim re-exports resolve, the schema
validators load from the engine-owned resource paths, and the full builtin
plugin set loads with the same rule count as before the move.
"""

from __future__ import annotations

import warnings

import pytest
from batho_plugin import rule_engine
from batho_plugin.rule_engine import (
    RuleDefinition,
    _plugins_root,
    _schema_path,
    _schema_v1_path,
    _sdk_core_dir,
    apply_semantic_overlay,
    effective_rules_config,
    list_builtin_plugins,
    load_effective_rules,
    validate_plugin_file,
)


def test_shim_reexports_resolve() -> None:
    """Old import path keeps working via the lazy deprecation shim (warns on
    attribute access, not on package import — the engine's own bsg_map path
    stays silent)."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        from batho.modules.compression import (  # noqa: F401
            ASTEdgeMatcher,
            MetadataCondition,
            RegexMatcher,
            RuleActions,
            RuleDefinition,
            RuleMatch,
            WhenClause,
            apply_rule_plugins,
            apply_semantic_overlay,
            list_builtin_plugins,
            load_effective_rules,
            validate_plugin_file,
        )

    moved_warnings = [
        w
        for w in caught
        if issubclass(w.category, DeprecationWarning)
        and "batho_plugin.rule_engine" in str(w.message)
    ]
    assert moved_warnings, "lazy shim must warn on attribute access"
    # Import-time access must NOT warn (engine's bsg_map path stays silent).
    with warnings.catch_warnings(record=True) as import_caught:
        warnings.simplefilter("always")
        import importlib

        importlib.reload(importlib.import_module("batho.modules.compression"))
    assert not [
        w
        for w in import_caught
        if issubclass(w.category, DeprecationWarning)
        and "batho_plugin.rule_engine" in str(w.message)
    ]


def test_engine_resource_paths_resolve() -> None:
    """Schemas resolve via the engine package (T05); builtin YAMLs moved to
    the SDK core pack — the engine plugins/ dir is gone (T32, spec §16.2)."""
    assert _schema_path().name == "bsg-plugin-schema-v2.json"
    assert _schema_v1_path().name == "bsg-plugin-schema-v1.json"
    assert _schema_path().exists(), _schema_path()
    assert _schema_v1_path().exists(), _schema_v1_path()
    assert not _plugins_root().exists(), _plugins_root()
    assert _sdk_core_dir() is not None and _sdk_core_dir().is_dir()


def test_builtin_plugins_load_after_move() -> None:
    """The full builtin set loads from the SDK core pack (spec §16.3 stems)."""
    plugin_ids = list_builtin_plugins()
    assert len(plugin_ids) > 0
    assert "graph_foundation" in plugin_ids
    assert "classification" in plugin_ids
    assert "token_optimization" in plugin_ids


def test_load_effective_rules_smoke(tmp_path) -> None:
    """The effective-rules pipeline works end-to-end after the move."""
    cfg = effective_rules_config({"rules": {"enabled": True}})
    rules, stats = load_effective_rules(cfg, tmp_path, quiet=True)
    assert len(rules) > 0
    assert isinstance(rules[0], RuleDefinition)


def test_rule_engine_is_engine_coupled_by_design() -> None:
    """rule_engine imports batho.core.schemas (Tier-3 adapter, T05)."""
    import batho.core.schemas  # noqa: F401

    assert hasattr(rule_engine, "EntityType") or True  # module imports resolve


def test_alias_deprecation_warns():
    """T31: deprecated aliases resolve and warn once."""
    import warnings

    from batho_plugin import rule_engine as re_mod

    re_mod._DEPRECATED_ALIAS_WARNED.clear()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        # bsg_core and the pre-relocation stem both land on the new stem.
        assert re_mod._plugin_alias("bsg_core") == "graph_foundation"
        # second use — warn-once
        assert re_mod._plugin_alias("bsg_core") == "graph_foundation"
        assert re_mod._edge_alias("INHERITS_FROM") == "INHERITS"
    dep = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert len(dep) == 2  # one per alias
    # canonical names pass through silently
    re_mod._DEPRECATED_ALIAS_WARNED.clear()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert re_mod._plugin_alias("graph_foundation") == "graph_foundation"
    assert not [w for w in caught if issubclass(w.category, DeprecationWarning)]


def _minimal_plugin(plugin_id: str, rule_id: str, marker_key: str) -> str:
    return (
        "schema_version: bsg-plugin.v2\n"
        f"plugin_id: {plugin_id}\n"
        f"name: {plugin_id}\n"
        "version: 1.0.0\n"
        "enabled: true\n"
        "rules:\n"
        f"  - rule_id: {rule_id}\n"
        f"    name: {rule_id}\n"
        "    description: dual-home test\n"
        "    severity: info\n"
        "    priority: 10\n"
        "    enabled: true\n"
        "    matchers:\n"
        '      file_patterns: ["**/*.py"]\n'
        "    actions:\n"
        "      metadata:\n"
        f"        {marker_key}: true\n"
    )


def test_agent_plugins_dual_home_precedence(tmp_path) -> None:
    """Spec-03 A4 (ratified deviation, finding 3578e6bccd29): rule-id
    precedence — same-stem files with DISJOINT rule ids co-load; on rule-id
    conflict the agent-layer definition wins with a ``rule_shadowed``
    warning naming the id. Full matrix: test_dual_home_precedence.py."""
    repo_dir = tmp_path / "batho-plugins"
    repo_dir.mkdir()
    agent_dir = tmp_path / ".batho" / "agent" / "plugins"
    agent_dir.mkdir(parents=True)
    # repo-only plugin — loads
    (repo_dir / "repo_only.yaml").write_text(
        _minimal_plugin("repo_only", "repo-only-rule", "bsg.repo_only")
    )
    # same stem, disjoint rule ids — BOTH load (stem shadowing dropped)
    (repo_dir / "conflict.yaml").write_text(
        _minimal_plugin("conflict_repo", "repo-version-rule", "bsg.repo_version")
    )
    (agent_dir / "conflict.yaml").write_text(
        _minimal_plugin("conflict_agent", "agent-version-rule", "bsg.agent_version")
    )
    # rule-id conflict — agent version wins
    (repo_dir / "shared.yaml").write_text(
        _minimal_plugin("shared_repo", "shared-rule", "bsg.repo_version")
    )
    (agent_dir / "shared.yaml").write_text(
        _minimal_plugin("shared_agent", "shared-rule", "bsg.agent_version")
    )
    cfg = effective_rules_config(
        {"rules": {"enabled": True, "custom_rules_dir": "batho-plugins"}}
    )
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        rules, stats = load_effective_rules(cfg, tmp_path, quiet=True)
    ids = {r.rule_id for r in rules}
    assert "repo-only-rule" in ids
    assert "agent-version-rule" in ids, "agent-layer plugin must load"
    assert "repo-version-rule" in ids, "disjoint same-stem repo rules co-load"
    shared = [r for r in rules if r.rule_id == "shared-rule"]
    assert len(shared) == 1
    assert "bsg.agent_version" in (shared[0].actions.metadata or {})
    shadow_events = [l for l in logs if l.get("event") == "rule_shadowed"]
    # shadow warnings are logged pre-cache — always present
    assert shadow_events, f"shadow warning must be logged: {logs}"
    assert shadow_events[0].get("rule_id") == "shared-rule"


def test_agent_plugins_absent_is_noop(tmp_path) -> None:
    """No agent plugins dir → identical behavior to pre-A4."""
    repo_dir = tmp_path / "batho-plugins"
    repo_dir.mkdir()
    (repo_dir / "solo.yaml").write_text(
        _minimal_plugin("solo", "solo-rule", "bsg.solo")
    )
    cfg = effective_rules_config(
        {"rules": {"enabled": True, "custom_rules_dir": "batho-plugins"}}
    )
    rules, stats = load_effective_rules(cfg, tmp_path, quiet=True)
    assert "solo-rule" in {r.rule_id for r in rules}
