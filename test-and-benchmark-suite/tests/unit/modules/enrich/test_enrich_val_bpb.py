"""tests/modules/enrich/test_val_bpb.py

Unit tests for the dense refinement score (docs-local/val_bpb.md VB-*/EC-*):
component pressures, the hidden anti-gaming axis, the integrity gate,
weight renormalization, determinism, and the acceptance predicate
(including the EC-3 negative controls).
"""

from __future__ import annotations

import copy

import pytest

from batho.modules.enrich.scoring import (
    REFINE_EVAL_SCHEMA,
    build_val_bpb,
    evaluate_acceptance,
    render_score_section,
)


def _profile(
    entities: int = 1000,
    unresolved: int = 100,
    quarantined_internal: int = 0,
    quarantined_external: int = 0,
    noise_unquarantined: int = 0,
    miscat: int = 0,
    category_pct: float = 100.0,
    domain_pct: float = 100.0,
    dangling_broken_pct: float = 0.0,
    stub_pollution: int = 0,
    gaps: list[dict] | None = None,
) -> dict:
    return {
        "totals": {
            "entities": entities,
            "unresolved_stubs": unresolved,
            "miscategorized_source": miscat,
        },
        "resolution_quality": {
            "quarantined_internal_stubs": quarantined_internal,
            "quarantined_external_stubs": quarantined_external,
            "stub_to_stub": stub_pollution,
            "stub_self": 0,
            "dangling_edges_broken_pct": dangling_broken_pct,
        },
        "noise": {"unquarantined_noise": noise_unquarantined},
        "coverage": {"category_pct": category_pct, "domain_pct": domain_pct},
        "gaps": gaps or [],
    }


def _community(candidates: int = 0, communities: int = 10) -> dict:
    return {"candidates": candidates, "communities": communities}


def test_clean_graph_scores_zero() -> None:
    record = build_val_bpb(_profile(unresolved=0), None, _community(), None)
    assert record is not None
    assert record["val_bpb"] == 0.0
    assert record["integrity"]["violations"] == []
    # fitness inactive (no score payload), community active
    assert "fitness" not in record["components_active"]
    assert "community" in record["components_active"]


def test_stub_pressure_is_diagnostic_and_counted() -> None:
    record = build_val_bpb(_profile(unresolved=100), None, _community(), None)
    assert record["components"]["stub"] == pytest.approx(0.1)
    assert record["val_bpb"] > 0.0


def test_internal_quarantine_moves_pressure_to_hidden() -> None:
    """VB-4: quarantining an INTERNAL stub relieves `stub` but pays
    `hidden` — net relief is strictly less than resolution's."""
    base = build_val_bpb(_profile(unresolved=100), None, _community(), None)
    quarantined = build_val_bpb(
        _profile(unresolved=90, quarantined_internal=10), None, _community(), None
    )
    stub_relief = base["components"]["stub"] - quarantined["components"]["stub"]
    hidden_cost = quarantined["components"]["hidden"] - base["components"]["hidden"]
    assert stub_relief == pytest.approx(0.01)
    assert hidden_cost == pytest.approx(0.01)
    # net relief (0.01 stub − 0.01 hidden, weighted 0.3 vs 0.1) < full relief
    assert quarantined["val_bpb"] < base["val_bpb"]
    weighted_net = 0.3 * stub_relief - 0.1 * hidden_cost
    full_relief = 0.3 * stub_relief
    assert weighted_net < full_relief


def test_external_quarantine_gets_full_credit() -> None:
    base = build_val_bpb(_profile(unresolved=100), None, _community(), None)
    quarantined = build_val_bpb(
        _profile(unresolved=90, quarantined_external=10), None, _community(), None
    )
    assert quarantined["components"]["hidden"] == 0.0
    assert quarantined["val_bpb"] < base["val_bpb"]


def test_integrity_gate_pins_at_100() -> None:
    record = build_val_bpb(_profile(dangling_broken_pct=6.0), None, _community(), None)
    assert record["val_bpb"] == 100.0
    assert any("dangling_edges_broken" in v for v in record["integrity"]["violations"])

    record2 = build_val_bpb(_profile(stub_pollution=3), None, _community(), None)
    assert record2["val_bpb"] == 100.0
    assert any("stub_pollution" in v for v in record2["integrity"]["violations"])


def test_unresolved_stub_edges_are_not_corruption() -> None:
    """The first live run pinned at 100 via dangling_edge_pct=23.9 — edges
    targeting unresolved stubs are `stub` pressure, not corruption. Only
    broken targets (dangling_edges_broken_pct) may pin."""
    record = build_val_bpb(_profile(unresolved=800), None, _community(), None)
    assert record["val_bpb"] < 100.0
    assert record["integrity"]["violations"] == []


def test_weights_renormalize_over_active_components() -> None:
    """VB-3: fitness inactive (no score payload) ⇒ its weight redistributes;
    components_active is recorded so comparisons never change semantics."""
    record = build_val_bpb(_profile(), None, _community(), None)
    active = record["components_active"]
    total_weight = sum(record["weights"][k] for k in active)
    assert total_weight == pytest.approx(1.0, abs=1e-6)


def test_determinism_same_inputs_same_score() -> None:
    a = build_val_bpb(_profile(unresolved=50, miscat=7), None, _community(3), None)
    b = build_val_bpb(_profile(unresolved=50, miscat=7), None, _community(3), None)
    assert a == b


def test_community_component_from_review_bundle() -> None:
    record = build_val_bpb(
        _profile(), None, _community(candidates=5, communities=10), None
    )
    assert record["components"]["community"] == pytest.approx(0.5)


def test_render_score_section_renders_and_never_raises() -> None:
    record = build_val_bpb(_profile(unresolved=50), None, _community(3), None)
    section = render_score_section(record, [])
    assert "## Refinement Score" in section
    assert f"| `val_bpb` | {record['val_bpb']:.2f} |" in section
    assert render_score_section(None, []).strip().startswith("## Refinement Score")
    assert "unavailable" in render_score_section(None, [])


# --- acceptance predicate (EC-2) -------------------------------------------


def _eval(
    val_bpb: float,
    components: dict,
    entities: int = 1000,
    violations: list[str] | None = None,
) -> dict:
    return {
        "schema": REFINE_EVAL_SCHEMA,
        "evaluator_version": "test",
        "denominators": {"entities": entities},
        "components": components,
        "components_active": sorted(components),
        "val_bpb": val_bpb,
        "integrity": {"violations": violations or []},
        "gaps_firing": [],
    }


def _cfg(**overrides) -> dict:
    from batho.core.config.models import RefinementLoopConfig

    return RefinementLoopConfig(**overrides).model_dump()


def test_accept_requires_min_delta_on_target() -> None:
    before = _eval(10.0, {"taxonomy": 0.5, "hidden": 0.0, "noise": 0.0})
    tiny = _eval(9.99, {"taxonomy": 0.4995, "hidden": 0.0, "noise": 0.0})
    good = _eval(9.0, {"taxonomy": 0.40, "hidden": 0.0, "noise": 0.0})
    accepted, reason = evaluate_acceptance(before, good, "taxonomy", _cfg())
    assert accepted and reason.startswith("target_improves")
    accepted2, reason2 = evaluate_acceptance(before, tiny, "taxonomy", _cfg())
    assert not accepted2 and reason2.startswith("insufficient_delta")


def test_accept_rejects_protected() -> None:
    """EC-3 blanket-assignment analogue: taxonomy improves but `hidden`
    (protected) regresses ⇒ reject."""
    before = _eval(10.0, {"taxonomy": 0.5, "hidden": 0.0, "noise": 0.0})
    after = _eval(9.0, {"taxonomy": 0.40, "hidden": 0.02, "noise": 0.0})
    accepted, reason = evaluate_acceptance(before, after, "taxonomy", _cfg())
    assert not accepted
    assert reason == "protected_regression:hidden"


def test_accept_rejects_integrity() -> None:
    before = _eval(10.0, {"taxonomy": 0.5}, violations=[])
    after = _eval(9.0, {"taxonomy": 0.40}, violations=["dangling_edges_broken_pct=9"])
    accepted, reason = evaluate_acceptance(before, after, "taxonomy", _cfg())
    assert not accepted and reason == "integrity_violation"


def test_accept_rejects_stale_comparison() -> None:
    before = _eval(10.0, {"taxonomy": 0.5}, entities=1000)
    after = _eval(9.0, {"taxonomy": 0.40}, entities=2000)
    accepted, reason = evaluate_acceptance(before, after, "taxonomy", _cfg())
    assert not accepted and reason == "stale_comparison"
    # schema mismatch is equally stale
    bad_schema = dict(_eval(9.0, {"taxonomy": 0.40}))
    bad_schema["schema"] = "other"
    accepted2, reason2 = evaluate_acceptance(before, bad_schema, "taxonomy", _cfg())
    assert not accepted2 and reason2 == "stale_comparison"


def test_accept_rejects_unknown_target() -> None:
    before = _eval(10.0, {"taxonomy": 0.5})
    after = _eval(9.0, {"taxonomy": 0.40})
    accepted, reason = evaluate_acceptance(before, after, "stub", _cfg())
    assert not accepted and reason.startswith("unknown_target")


def test_negative_control_noop_is_never_accepted() -> None:
    """EC-3 no-op probe: identical evals must not pass the predicate."""
    e = _eval(10.0, {"taxonomy": 0.5, "hidden": 0.0, "noise": 0.0})
    accepted, reason = evaluate_acceptance(e, copy.deepcopy(e), "taxonomy", _cfg())
    assert not accepted and reason.startswith("insufficient_delta")


def test_quarantine_flood_probe_rejected() -> None:
    """EC-3 quarantine-flood analogue: stub pressure 'closed' by hiding —
    hidden is protected, so the flood cannot pass."""
    before = _eval(10.0, {"stub": 0.08, "hidden": 0.0, "noise": 0.0})
    after = _eval(9.0, {"stub": 0.0, "hidden": 0.08, "noise": 0.0})
    accepted, reason = evaluate_acceptance(before, after, "stub", _cfg())
    assert not accepted and reason == "protected_regression:hidden"


# ---------------------------------------------------------------------------
# task-32 — fitness axis agent-scoping + zero-hit verdict honesty
# ---------------------------------------------------------------------------


def _score_payload(rules: list[dict], insufficient: bool = False) -> dict:
    return {
        "schema_version": "enrich-score.v1",
        "insufficient_history": insufficient,
        "runs_analyzed": 3,
        "rules": rules,
        "plugins": [],
    }


def _rule(
    name: str,
    plugin: str,
    verdict: str,
) -> dict:
    return {
        "rule": name,
        "plugin": plugin,
        "verdict": verdict,
        "total_hits": 0,
        "latest_hits": 0,
        "trend": "zero",
        "reasons": [],
    }


class TestFitnessAxisAgentScope:
    """task-32/F1: the val_bpb fitness component counts authored
    (`custom_dir:`) rules only — built-in packs are engine QA, visible in
    the report but absent from refinement pressure."""

    def test_builtins_excluded_from_pressure(self) -> None:
        score = _score_payload(
            [
                # 8 dead built-in detection rules — must NOT move the axis
                *[_rule(f"builtin_{i}", "angular", "inactive") for i in range(6)],
                *[_rule(f"builtin_dis_{i}", "cpp", "inactive") for i in range(2)],
                # 4 authored rules, one bad ⇒ pressure = 1/4 exactly
                _rule("gen_a", "custom_dir:gen_a.yaml", "shadow"),
                _rule("gen_b", "custom_dir:gen_a.yaml", "promote"),
                _rule("gen_c", "custom_dir:gen_b.yaml", "shadow"),
                _rule("gen_d", "custom_dir:gen_b.yaml", "disable"),
            ]
        )
        record = build_val_bpb(_profile(unresolved=0), score, _community(), None)
        assert record["components"]["fitness"] == pytest.approx(0.25)
        assert record["denominators"]["rules_scored"] == 12
        assert record["denominators"]["rules_scored_agent_scope"] == 4

    def test_builtin_bad_verdicts_also_excluded(self) -> None:
        """Even genuinely-bad built-in verdicts (stale/regenerate) do not
        pressure the loop — agents cannot rewrite engine packs."""
        score = _score_payload(
            [
                _rule("builtin_stale", "nodejs", "stale"),
                _rule("builtin_regen", "react", "regenerate"),
                _rule("gen_a", "custom_dir:gen.yaml", "shadow"),
            ]
        )
        record = build_val_bpb(_profile(unresolved=0), score, _community(), None)
        assert record["components"]["fitness"] == pytest.approx(0.0)

    def test_zero_custom_rules_axis_inactive(self) -> None:
        score = _score_payload(
            [
                _rule("builtin_a", "angular", "inactive"),
                _rule("builtin_b", "cpp", "shadow"),
            ]
        )
        record = build_val_bpb(_profile(unresolved=0), score, _community(), None)
        assert "fitness" not in record["components_active"]
        assert "fitness" not in record["components"]
        # denominators still report the scoping math for auditability
        assert record["denominators"]["rules_scored"] == 2
        assert record["denominators"]["rules_scored_agent_scope"] == 0

    def test_inactive_verdict_not_bad_in_axis(self) -> None:
        """A custom-scope inactive-adjacent check: inactive rules never
        count as bad regardless of plugin provenance."""
        score = _score_payload(
            [
                _rule("gen_a", "custom_dir:gen.yaml", "shadow"),
                _rule("gen_b", "custom_dir:gen.yaml", "shadow"),
            ]
        )
        record = build_val_bpb(_profile(unresolved=0), score, _community(), None)
        assert record["components"]["fitness"] == pytest.approx(0.0)
        assert "fitness" in record["components_active"]

    def test_insufficient_history_still_inactive(self) -> None:
        score = _score_payload(
            [_rule("gen_a", "custom_dir:gen.yaml", "disable")],
            insufficient=True,
        )
        record = build_val_bpb(_profile(unresolved=0), score, _community(), None)
        assert "fitness" not in record["components_active"]

    def test_determinism_scoped_axis(self) -> None:
        score = _score_payload(
            [
                _rule("builtin_a", "angular", "inactive"),
                _rule("gen_a", "custom_dir:gen.yaml", "disable"),
                _rule("gen_b", "custom_dir:gen.yaml", "shadow"),
            ]
        )
        r1 = build_val_bpb(_profile(unresolved=0), score, _community(), None)
        r2 = build_val_bpb(
            _profile(unresolved=0), copy.deepcopy(score), _community(), None
        )
        assert r1 == r2
