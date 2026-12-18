"""tests/sdk/test_fixture_gate_zero_hits.py — sparse-rule verdict semantics.

Finding 927628d09aa6: strided sampling + zero-hits→fail false-failed sparse
valid rules whose few targets cluster off-stride (the repo's own
``noise_fixtures.yaml``). Zero hits in the sample is now a WARNING naming
the sparse-target false-negative mode and the ``--entities-sample``
escalation path — genuinely-hitting rules are unaffected.
"""

from __future__ import annotations

from pathlib import Path

from batho.core.schemas import Entity, EntityType
from batho.modules.enrich.fixture_gate import fixture_gate
from batho.modules.graph.builder.codegraph import InMemoryGraph

_ZERO_HIT_PLUGIN = """schema_version: bsg-plugin.v2
plugin_id: sparse_candidate
name: sparse_candidate
version: 1.0.0
enabled: true
rules:
  - rule_id: sparse-rule
    name: sparse-rule
    description: targets that cluster off the sample stride
    severity: info
    priority: 10
    enabled: true
    matchers:
      file_patterns: ["**/clustered_target_*.py"]
    actions:
      metadata:
        bsg.test.sparse: true
"""

_HITTING_PLUGIN = """schema_version: bsg-plugin.v2
plugin_id: hitting_candidate
name: hitting_candidate
version: 1.0.0
enabled: true
rules:
  - rule_id: hitting-rule
    name: hitting-rule
    description: matches everything in the sample
    severity: info
    priority: 10
    enabled: true
    matchers:
      file_patterns: ["**/m0.py"]
    actions:
      metadata:
        bsg.test.hitting: true
"""


def _sample_graph() -> InMemoryGraph:
    # 20 entities; the hitting rule matches exactly one (5% < 10% cap).
    entities = {
        f"ent|FUNCTION|pkg/m{i}.py|||||f{i}": Entity(
            type=EntityType.FUNCTION,
            name=f"f{i}",
            file=f"pkg/m{i}.py",
            start_line=1,
            end_line=2,
        )
        for i in range(20)
    }
    return InMemoryGraph(entities=entities, relationships=[])


def _gate(tmp_path: Path, body: str, selectivity: float = 10.0) -> dict:
    plugin = tmp_path / "candidate.yaml"
    plugin.write_text(body, encoding="utf-8")
    return fixture_gate(
        plugin,
        tmp_path,
        sample_graph=_sample_graph(),
        builtin_rules=[],
        selectivity_pct=selectivity,
    )


def test_zero_hits_is_warning_not_failure(tmp_path: Path) -> None:
    result = _gate(tmp_path, _ZERO_HIT_PLUGIN)
    assert result["passed"] is True, "sparse zero-hit rule must not hard-fail"
    (verdict,) = result["rules"]
    assert verdict["rule"] == "sparse-rule"
    assert verdict["verdict"] == "warn"
    assert verdict["hits"] == 0
    reason_text = " ".join(verdict["reasons"])
    assert "sparse-target" in reason_text
    assert "--entities-sample" in reason_text


def test_genuinely_hitting_rule_unaffected(tmp_path: Path) -> None:
    result = _gate(tmp_path, _HITTING_PLUGIN)
    assert result["passed"] is True
    (verdict,) = result["rules"]
    assert verdict["verdict"] == "pass"
    assert verdict["hits"] > 0
    assert verdict["delta_nonempty"] is True
