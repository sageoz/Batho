"""tests/sdk/test_dual_home_precedence.py — rule-id precedence across plugin homes.

Spec-03 A4 (ratified deviation, finding 3578e6bccd29): ``batho-plugins/``
and ``.batho/agent/plugins/`` both load; on rule-id conflict the AGENT-home
definition replaces the repo-home one with a per-id ``rule_shadowed``
warning naming both paths. Stem-level shadowing is dropped — same-stem
disjoint rule sets co-load.
"""

from __future__ import annotations

from structlog.testing import capture_logs

from batho_plugin.rule_engine import (
    effective_rules_config,
    load_effective_rules,
)


def _plugin(plugin_id: str, rules: list[tuple[str, str]]) -> str:
    """Build a minimal plugin YAML; rules are (rule_id, marker_key) pairs."""
    blocks = []
    for rule_id, marker_key in rules:
        blocks.append(
            f"""  - rule_id: {rule_id}
    name: {rule_id}
    description: dual-home precedence test
    severity: info
    priority: 10
    enabled: true
    matchers:
      file_patterns: ["**/*.py"]
    actions:
      metadata:
        {marker_key}: true
"""
        )
    return (
        "schema_version: bsg-plugin.v2\n"
        f"plugin_id: {plugin_id}\n"
        f"name: {plugin_id}\n"
        "version: 1.0.0\n"
        "enabled: true\n"
        "rules:\n" + "".join(blocks)
    )


def _homes(tmp_path):
    repo_dir = tmp_path / "batho-plugins"
    repo_dir.mkdir()
    agent_dir = tmp_path / ".batho" / "agent" / "plugins"
    agent_dir.mkdir(parents=True)
    return repo_dir, agent_dir


def _load(tmp_path):
    cfg = effective_rules_config(
        {"rules": {"enabled": True, "custom_rules_dir": "batho-plugins"}}
    )
    with capture_logs() as logs:
        rules, stats = load_effective_rules(cfg, tmp_path, quiet=True)
    return rules, stats, logs


def test_same_rule_id_agent_home_wins_with_warning(tmp_path) -> None:
    """Same rule-id in both homes → agent definition applies; the
    ``rule_shadowed`` warning names the id and both paths."""
    repo_dir, agent_dir = _homes(tmp_path)
    (repo_dir / "conflict.yaml").write_text(
        _plugin("conflict_repo", [("shared-rule", "bsg.repo_version")])
    )
    (agent_dir / "conflict.yaml").write_text(
        _plugin("conflict_agent", [("shared-rule", "bsg.agent_version")])
    )

    rules, _stats, logs = _load(tmp_path)

    shared = [r for r in rules if r.rule_id == "shared-rule"]
    assert len(shared) == 1, "same rule-id must not double-load"
    markers = set((shared[0].actions.metadata or {}).keys())
    assert "bsg.agent_version" in markers, "agent-home definition must win"
    assert "bsg.repo_version" not in markers

    shadow_events = [l for l in logs if l.get("event") == "rule_shadowed"]
    assert len(shadow_events) == 1
    event = shadow_events[0]
    assert event.get("rule_id") == "shared-rule"
    assert "batho-plugins" in str(event.get("shadowed_path"))
    assert ".batho/agent/plugins" in str(event.get("shadowing_path"))


def test_same_stem_disjoint_rules_both_load(tmp_path) -> None:
    """Stem-level shadowing is dropped: a same-stem repo file's disjoint
    rules still load alongside the agent file's rules."""
    repo_dir, agent_dir = _homes(tmp_path)
    (repo_dir / "shared.yaml").write_text(
        _plugin(
            "shared_repo",
            [("repo-rule-a", "bsg.a"), ("repo-rule-b", "bsg.b")],
        )
    )
    (agent_dir / "shared.yaml").write_text(
        _plugin("shared_agent", [("agent-rule-c", "bsg.c")])
    )

    rules, _stats, logs = _load(tmp_path)

    ids = {r.rule_id for r in rules}
    assert {"repo-rule-a", "repo-rule-b", "agent-rule-c"} <= ids
    assert not [l for l in logs if l.get("event") == "rule_shadowed"]


def test_precedence_direction_pinned_regardless_of_filename_order(tmp_path) -> None:
    """Agent home wins even when its filename sorts BEFORE the repo file —
    precedence comes from load order (agent registers last), not sort."""
    repo_dir, agent_dir = _homes(tmp_path)
    (repo_dir / "zzz_repo.yaml").write_text(
        _plugin("zzz_repo", [("ordered-rule", "bsg.repo_version")])
    )
    (agent_dir / "aaa_agent.yaml").write_text(
        _plugin("aaa_agent", [("ordered-rule", "bsg.agent_version")])
    )

    rules, _stats, _logs = _load(tmp_path)

    winner = [r for r in rules if r.rule_id == "ordered-rule"]
    assert len(winner) == 1
    assert "bsg.agent_version" in (winner[0].actions.metadata or {})


def test_agent_only_and_repo_only_rules_unaffected(tmp_path) -> None:
    """No conflicts → union of both homes, no warnings."""
    repo_dir, agent_dir = _homes(tmp_path)
    (repo_dir / "repo.yaml").write_text(
        _plugin("repo_only", [("repo-only-rule", "bsg.repo")])
    )
    (agent_dir / "agent.yaml").write_text(
        _plugin("agent_only", [("agent-only-rule", "bsg.agent")])
    )

    rules, stats, logs = _load(tmp_path)

    ids = {r.rule_id for r in rules}
    assert {"repo-only-rule", "agent-only-rule"} <= ids
    assert stats["errors"] == []
    assert not [l for l in logs if l.get("event") == "rule_shadowed"]
