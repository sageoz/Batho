"""Rule fitness scorer — `enrich_score` run-artifact payload.

Reads persisted `run_artifacts.rule_stats` (rule-stats.v1) across the N most
recent runs and computes per-rule fitness: hit trend, selectivity, perf cost,
coverage, and delta-utility proxy (unique-tag coverage — rules tagging
entities nothing else tags).

Verdicts (reasons attached — the operator/agent decides):
  promote    — useful + stable: remove bsg.generated / optionally raise severity
  shadow     — keep generated state; watch another N runs
  regenerate — hits dropped to zero after hitting in earlier runs (target
               consumed — retire candidate — or matcher/repo regression),
               selectivity breach, or (authored rules only) zero hits with
               <3 observed runs: rewrite matchers
  disable    — authored rules only: zero hits over >=3 observed runs — dead
  inactive   — built-in rule with zero hits across every observed run: never
               applicable on this repo (expected for absent-ecosystem
               detection packs) — terminal-and-healthy, never bad
  stale      — rule in telemetry but its plugin file is gone

Scope note (task-32): the zero-hit ladder applies ONLY to authored
(`custom_dir:`) rules — authorial intent is evidence that a never-firing
rule is broken. Built-in packs carry no per-repo intent: a detection rule
for an absent ecosystem is correctly negative, so zero-hit-forever built-ins
are `inactive`, not dead. This also keeps the val_bpb fitness axis honest:
it is documented as "hygiene of the loop's own plugins" (val_bpb.md) and
counts `custom_dir:` rules only — dead ecosystem packs on foreign repos are
engine-QA signal for the report, not refinement pressure.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="enrich_scoring")


def _trend(hits_series: list[int]) -> str:
    """hits_series ordered oldest→newest."""
    nonzero = [h for h in hits_series if h > 0]
    if not nonzero:
        return "zero"
    if len(hits_series) >= 2:
        first, last = hits_series[0], hits_series[-1]
        if last > first * 1.25:
            return "rising"
        if last < first * 0.75:
            return "falling"
    return "stable"


def build_score_report(
    db: Any,
    root: Path,
    runs_n: int = 5,
    perf_budget_ns: int = 5_000_000,
    extra_telemetry: dict | None = None,
    entity_count: int | None = None,
    preloaded: tuple | None = None,
) -> dict | None:
    """Score rules from run_artifacts.rule_stats history.

    ``extra_telemetry`` lets a build/patch include the current run's stats
    before the row is flushed (``{"run_uuid": …, "stats": payload}``).
    ``entity_count`` is the just-built entity count — the current run's
    artifact row isn't flushed yet when this is called from build/patch, so
    callers pass it explicitly; otherwise it falls back to the latest run's
    ``context_overview`` blob.
    ``preloaded`` optionally supplies ``(graph, file_views, tracking,
    eid_to_relfile)`` so callers can share one graph load across reports.
    Returns None when no rule telemetry exists (rules disabled) — callers
    treat None as "no score column this run".
    """
    from batho.orchestrator.shared import load_graph_from_artifact

    run_rows = [r for r in (db.list_runs() or []) if r.get("status") == "completed"]
    if not run_rows and not extra_telemetry:
        return None

    recent = run_rows[-runs_n:]
    telemetry: list[dict] = []
    for r in recent:
        run_uuid = r.get("run_uuid")
        internal = db.get_run_internal_id(run_uuid)
        if internal is None:
            continue
        artifacts = db.get_run_artifacts(internal)
        rs = (artifacts or {}).get("rule_stats")
        # Patch-run rule_stats are computed over the changed-file subgraph
        # only — folding them into whole-repo trend history fabricates
        # "falling" trends and phantom regenerate/disable verdicts.
        if rs and rs.get("run_kind") != "patch":
            telemetry.append({"run_uuid": run_uuid, "stats": rs})
    if (
        extra_telemetry
        and extra_telemetry["stats"].get("run_kind") != "patch"
        and all(t["run_uuid"] != extra_telemetry["run_uuid"] for t in telemetry)
    ):
        telemetry.append(extra_telemetry)

    if not telemetry:
        return None

    # --- per-rule aggregation across runs ---
    # `rule_hits` only contains rules with >0 hits — a rule that was loaded
    # but hit nothing must still record a 0 for that run or zero-hit /
    # regressed rules are invisible (dead "regenerate"/"disable" verdicts).
    # `rules_loaded_names` (rule-stats.v1+) gives the loaded set; for legacy
    # payloads without it, previously-tracked rules are assumed still loaded.
    #
    # Identity canonicalization: legacy plugins_apply payloads wrote DISPLAY
    # NAMES into rules_loaded_names while every other field is rule_id-keyed,
    # which doubled every rule with name != rule_id into a hitting id-entry
    # plus a zero-hit name-phantom (phantom regenerate verdicts for authored
    # rules, phantom inactives for built-ins). per_rule rows carry BOTH keys
    # (`rule` = display name, `rule_id` = stable id), so a name→id map built
    # across the window heals historical telemetry instead of waiting N runs
    # for clean payloads. Rules that never hit anywhere in the window have no
    # per_rule row and stay unmapped — benign: both entries score the same
    # zero-hit verdict, and the duplication ages out of the window.
    name_to_id: dict[str, str] = {}
    for t in telemetry:
        for pr in t["stats"].get("per_rule") or []:
            rid = str(pr.get("rule_id") or "")
            rname = str(pr.get("rule") or "")
            if rid and rname and rid != rname:
                name_to_id[rname] = rid

    def _canon(key: Any) -> str:
        return name_to_id.get(str(key), str(key))

    rules: dict[str, dict] = {}
    plugin_files: dict[str, str] = {}
    for t in telemetry:
        stats = t["stats"]
        plugin_files.update(stats.get("plugin_files") or {})
        hits = stats.get("rule_hits") or {}
        perf = stats.get("rule_perf") or {}
        per_rule_meta_by_id = {
            str(pr.get("rule_id") or ""): pr
            for pr in (stats.get("per_rule") or [])
            if pr.get("rule_id")
        }
        # Legacy rows may carry only the display name (`rule`, no rule_id) —
        # keep the name-keyed map as a fallback so attribution never regresses
        # for pre-rule-stats.v1 telemetry shapes.
        per_rule_meta_by_name = {
            str(pr.get("rule") or ""): pr for pr in (stats.get("per_rule") or [])
        }
        loaded_names = stats.get("rules_loaded_names")
        if isinstance(loaded_names, list) and loaded_names:
            seen_this_run = {_canon(n) for n in loaded_names} | {_canon(k) for k in hits}
        else:
            seen_this_run = {_canon(k) for k in hits} | set(rules)
        for name in sorted(seen_this_run):
            pr_perf = perf.get(name) or {}
            rec = rules.setdefault(
                name,
                {
                    "rule": name,
                    # rule_perf carries plugin attribution for every evaluated
                    # rule — including zero-hit rules, which never appear in
                    # per_rule (hit-only rows). Fall back to it so dead rules
                    # still roll up under their plugin instead of "(unknown)".
                    "plugin": (per_rule_meta_by_id.get(name) or per_rule_meta_by_name.get(name) or {}).get("plugin", "")
                    or pr_perf.get("plugin", "")
                    or "",
                    "hits_per_run": [],
                    "avg_ns_per_run": [],
                    "runs_seen": 0,
                },
            )
            rec["hits_per_run"].append(int(hits.get(name, 0)))
            rec["runs_seen"] += 1
            if pr_perf.get("avg_ns"):
                rec["avg_ns_per_run"].append(int(pr_perf["avg_ns"]))
            meta = per_rule_meta_by_id.get(name) or per_rule_meta_by_name.get(name)
            if meta and meta.get("plugin"):
                rec["plugin"] = meta["plugin"]
            elif not rec["plugin"] and pr_perf.get("plugin"):
                rec["plugin"] = pr_perf["plugin"]

    # --- delta-utility: unique-rule coverage from entity bsg.rules ---
    unique_by_rule: dict[str, int] = {}
    total_by_rule: dict[str, int] = {}
    try:
        if preloaded is not None:
            graph = preloaded[0]
        else:
            run_uuid = run_rows[-1].get("run_uuid") if run_rows else None
            internal = db.get_run_internal_id(run_uuid) if run_uuid else None
            if internal is not None:
                graph, _v, _t, _e = load_graph_from_artifact(
                    db, internal, root, include_storage=False
                )
            else:
                graph = None
        if graph is not None:
            for ent in graph.entities.values():
                applied = (getattr(ent, "metadata", None) or {}).get("bsg.rules")
                if not isinstance(applied, list):
                    continue
                for name in applied:
                    total_by_rule[name] = total_by_rule.get(name, 0) + 1
                if len(applied) == 1:
                    only = applied[0]
                    unique_by_rule[only] = unique_by_rule.get(only, 0) + 1
    except Exception as exc:
        LOGGER.warning(
            "score_delta_utility_failed",
            error_type=type(exc).__name__,
            error=str(exc),
        )

    latest_entities = int(entity_count) if entity_count else 0
    if not latest_entities:
        try:
            if run_rows:
                ov = (
                    db.get_run_artifacts(
                        db.get_run_internal_id(run_rows[-1].get("run_uuid"))
                    )
                    or {}
                ).get("context_overview") or {}
                latest_entities = int(ov.get("total_entities") or 0)
        except Exception as exc:
            LOGGER.warning(
                "score_context_overview_failed",
                error_type=type(exc).__name__,
                error=str(exc),
            )

    # --- verdicts ---
    rule_rows = []
    for name, rec in sorted(rules.items()):
        hits_series = rec["hits_per_run"]
        total_hits = sum(hits_series)
        latest_hits = hits_series[-1] if hits_series else 0
        trend = _trend(hits_series)
        avg_ns = (
            int(sum(rec["avg_ns_per_run"]) / len(rec["avg_ns_per_run"]))
            if rec["avg_ns_per_run"]
            else 0
        )
        plugin = rec["plugin"]
        plugin_path = plugin_files.get(plugin)
        file_exists = Path(plugin_path).exists() if plugin_path else None
        unique = unique_by_rule.get(name, 0)
        total_tagged = total_by_rule.get(name, 0)
        delta_utility = round(unique / total_tagged, 3) if total_tagged else None
        coverage_pct = (
            round(100 * total_tagged / latest_entities, 2) if latest_entities else None
        )

        reasons = []
        verdict = "shadow"
        is_authored = str(plugin).startswith("custom_dir:")
        if file_exists is False:
            verdict = "stale"
            reasons.append(f"plugin file missing: {plugin_path}")
        elif total_hits == 0:
            if is_authored:
                # Authored rules carry intent: a never-firing generated rule
                # is broken (matcher typo, obsolete target) — the ENR-07
                # ladder stays for them, keyed on per-rule observed runs.
                observed_runs = int(rec["runs_seen"])
                if observed_runs < 3:
                    verdict = "regenerate"
                    reasons.append(
                        f"zero hits across {observed_runs} observed run(s) — "
                        "insufficient evidence (<3): check matchers"
                    )
                else:
                    verdict = "disable"
                    reasons.append(
                        f"zero hits across {observed_runs} observed run(s) — "
                        "authored rule never fired: dead rule"
                    )
            else:
                # Built-in packs carry no per-repo intent: zero-hit-forever
                # is a correctly-negative detection rule (absent ecosystem),
                # not a dead one — terminal-and-healthy, never bad.
                verdict = "inactive"
                reasons.append(
                    f"no hits in any of {len(hits_series)} run(s) — never "
                    "applicable on this repo (expected for absent-ecosystem "
                    "detection packs)"
                )
        elif latest_hits == 0:
            # Hit-then-zero: strong evidence either way — the target
            # population was consumed (self-consuming fix-up rule: retire
            # candidate) or the matcher/repo regressed. Both are hygiene.
            verdict = "regenerate"
            reasons.append(
                f"hits dropped to zero in latest run after {total_hits} "
                "total hit(s) — target consumed (retire candidate) or "
                "matcher/repo regression"
            )
        elif coverage_pct is not None and coverage_pct > 25:
            verdict = "regenerate"
            reasons.append(f"selectivity breach: touches {coverage_pct}% of entities")
        elif avg_ns > perf_budget_ns:
            verdict = "shadow"
            reasons.append(f"perf: avg_ns {avg_ns} over budget {perf_budget_ns}")
        elif delta_utility is not None and delta_utility > 0.5 and trend != "zero":
            verdict = "promote"
            reasons.append(
                f"unique coverage {delta_utility} (tags {unique} entities no other rule reaches)"
            )
        else:
            if trend == "falling":
                reasons.append("hit count declining across runs")
            if delta_utility is not None and delta_utility < 0.2:
                reasons.append("low unique coverage — duplicates other rules")

        if file_exists is False and verdict != "stale":
            reasons.append(f"note: plugin file missing: {plugin_path}")

        rule_rows.append(
            {
                "rule": name,
                "plugin": plugin,
                "plugin_file": plugin_path,
                "total_hits": total_hits,
                "latest_hits": latest_hits,
                "trend": trend,
                "avg_ns": avg_ns,
                "coverage_pct": coverage_pct,
                "delta_utility": delta_utility,
                "verdict": verdict,
                "reasons": reasons,
            }
        )

    # --- per-plugin rollup ---
    plugins: dict[str, dict] = {}
    for rr in rule_rows:
        p = plugins.setdefault(
            rr["plugin"] or "(unknown)",
            {
                "plugin": rr["plugin"] or "(unknown)",
                "plugin_file": rr["plugin_file"],
                "rules": 0,
                "verdicts": {
                    "promote": 0,
                    "shadow": 0,
                    "regenerate": 0,
                    "disable": 0,
                    "stale": 0,
                    "inactive": 0,
                },
                "total_hits": 0,
            },
        )
        p["rules"] += 1
        p["total_hits"] += rr["total_hits"]
        p["verdicts"][rr["verdict"]] += 1

    return {
        "schema_version": "enrich-score.v1",
        "root": str(root),
        "runs_analyzed": len(telemetry),
        "run_uuids": [t["run_uuid"] for t in telemetry],
        "insufficient_history": len(telemetry) < 2,
        "rules": rule_rows,
        "plugins": list(plugins.values()),
    }


def render_fitness_section(report: dict) -> str:
    """Rule Fitness section — per-plugin verdict counts only (review.md).

    Per-rule detail stays in the persisted `enrich_score` run artifact
    (schema `enrich-score.v1`); this section is the human/agent summary.
    """
    lines = [
        "## Rule Fitness",
        "",
        f"_runs analyzed: {report['runs_analyzed']} "
        f"({', '.join(u[:20] for u in report['run_uuids'][-3:])})_",
        "",
    ]
    if report["insufficient_history"]:
        lines += [
            "> **note**: insufficient history (<2 runs) — trends unreliable",
            "",
        ]
    lines += [
        "| plugin | rules | promote | shadow | regenerate | disable | stale "
        "| inactive | total hits |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for p in sorted(report["plugins"], key=lambda x: x["plugin"]):
        v = p["verdicts"]
        lines.append(
            f"| `{p['plugin']}` | {p['rules']} | {v['promote']} | {v['shadow']} "
            f"| {v['regenerate']} | {v['disable']} | {v['stale']} "
            f"| {v['inactive']} | {p['total_hits']} |"
        )
    lines += [
        "",
        "_verdicts: promote = keep & un-shadow · shadow = watch another N runs "
        "· regenerate = rewrite matchers · disable = dead rule · "
        "stale = plugin file missing · inactive = never applicable on this "
        "repo (built-in detection packs — healthy, not actionable)_",
        "",
        "_per-rule detail: `enrich_score` run artifact (schema `enrich-score.v1`)_",
    ]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# val_bpb — dense refinement score (docs-local/val_bpb.md, VB-*/EC-*)
# ---------------------------------------------------------------------------

REFINE_EVAL_SCHEMA = "refine-eval.v1"

_EPSILON = 1e-9


def _refinement_cfg_dict(refinement_cfg: Any) -> dict[str, Any]:
    if refinement_cfg is None:
        from batho.core.config.models import RefinementLoopConfig

        return RefinementLoopConfig().model_dump()
    if hasattr(refinement_cfg, "model_dump"):
        return refinement_cfg.model_dump()
    return dict(refinement_cfg)


def _component_pressures(
    profile: dict[str, Any],
    score: dict[str, Any] | None,
    community_review: dict[str, Any] | None,
) -> tuple[dict[str, float], dict[str, int], list[str]]:
    """Raw component pressures + denominators + active-component list.

    Components whose payload is absent or structurally uninformative are
    INACTIVE (VB-3): ``fitness`` while ``insufficient_history``, and every
    payload-derived component when its payload is None.
    """
    totals = profile.get("totals") or {}
    entities = int(totals.get("entities") or 0)
    denominators = {"entities": entities}
    components: dict[str, float] = {}
    active: list[str] = []

    def _ratio(numerator: int | float) -> float:
        return float(numerator) / entities if entities else 0.0

    # stub — diagnostic (plugins cannot resolve; reported, never targeted).
    components["stub"] = round(_ratio(totals.get("unresolved_stubs") or 0), 6)
    active.append("stub")
    # hidden — protected anti-gaming axis (quarantined-but-internal stubs).
    rq = profile.get("resolution_quality") or {}
    components["hidden"] = round(_ratio(rq.get("quarantined_internal_stubs") or 0), 6)
    active.append("hidden")
    # noise / miscat — plugin-actionable targets.
    noise = profile.get("noise") or {}
    components["noise"] = round(_ratio(noise.get("unquarantined_noise") or 0), 6)
    active.append("noise")
    components["miscat"] = round(_ratio(totals.get("miscategorized_source") or 0), 6)
    active.append("miscat")
    # taxonomy — continuous coverage pressure.
    coverage = profile.get("coverage") or {}
    category_pct = coverage.get("category_pct")
    domain_pct = coverage.get("domain_pct")
    taxonomy = 0.0
    if category_pct is not None:
        taxonomy += 0.5 * (1.0 - float(category_pct) / 100.0)
    else:
        taxonomy += 0.5
    if domain_pct is not None:
        taxonomy += 0.5 * (1.0 - float(domain_pct) / 100.0)
    else:
        taxonomy += 0.5
    components["taxonomy"] = round(taxonomy, 6)
    active.append("taxonomy")

    # fitness — inactive while history is insufficient (verdicts are noise,
    # not fixable pressure). Scoped to authored (`custom_dir:`) rules only:
    # the axis is documented as "hygiene of the loop's own plugins"
    # (val_bpb.md) — built-in packs are engine QA, not refinement workload,
    # and their zero-hit-on-absent-ecosystem verdicts are correctly negative
    # by design. A repo with no authored rules carries no fitness pressure.
    if score is not None and not score.get("insufficient_history"):
        all_rules = score.get("rules") or []
        denominators["rules_scored"] = len(all_rules)
        agent_rules = [
            r for r in all_rules if str(r.get("plugin") or "").startswith("custom_dir:")
        ]
        denominators["rules_scored_agent_scope"] = len(agent_rules)
        if agent_rules:
            bad = sum(
                1
                for r in agent_rules
                if r.get("verdict") in ("regenerate", "disable", "stale")
            )
            components["fitness"] = round(bad / len(agent_rules), 6)
            active.append("fitness")

    # community — Level-D axis (moves via merges/splits, not plugins).
    if community_review is not None:
        communities = int(community_review.get("communities") or 0)
        denominators["communities"] = communities
        candidates = int(community_review.get("candidates") or 0)
        components["community"] = round(
            candidates / communities if communities else 0.0, 6
        )
        active.append("community")

    return components, denominators, active


def _integrity_violations(
    profile: dict[str, Any],
    components: dict[str, float],
    denominators: dict[str, int],
    dangling_threshold_pct: float,
) -> list[str]:
    """Integrity gate (VB-5): any violation pins val_bpb at 100.00.

    Uses ``dangling_edges_broken`` — edges where either the source id or the
    target id does not exist in the entity set at all (both endpoint
    directions are gated). Edges referencing unresolved STUBS are unresolved
    work (the ``stub`` axis), not corruption; counting them would double-count
    the stub phenomenon and pin the score on healthy-but-unresolved graphs.
    """
    violations: list[str] = []
    rq = profile.get("resolution_quality") or {}
    broken_pct = rq.get("dangling_edges_broken_pct")
    if broken_pct is not None and float(broken_pct) > dangling_threshold_pct:
        violations.append(f"dangling_edges_broken_pct={broken_pct}")
    pollution = int(rq.get("stub_to_stub") or 0) + int(rq.get("stub_self") or 0)
    if pollution > 0:
        violations.append(f"stub_pollution={pollution}")
    entities = denominators.get("entities") or 0
    if entities and components.get("stub", 0.0) * entities > entities + _EPSILON:
        violations.append("inconsistent_inputs")
    return violations


def build_val_bpb(
    profile: dict[str, Any] | None,
    score: dict[str, Any] | None,
    community_review: dict[str, Any] | None,
    refinement_cfg: Any = None,
) -> dict[str, Any] | None:
    """Compute the dense refinement score record (``refine-eval.v1``).

    Lower is better; 0.00 = clean, 100.00 = integrity-pinned. Pure function
    of the enrich payloads + config — no timestamps, no wall-clock, sorted
    iteration throughout (VB-6 determinism). Returns None when no profile
    exists (callers render the section's unavailable note).
    """
    if profile is None:
        return None
    cfg = _refinement_cfg_dict(refinement_cfg)
    components, denominators, active = _component_pressures(
        profile, score, community_review
    )
    thresholds = cfg.get("integrity_thresholds") or {}
    violations = _integrity_violations(
        profile,
        components,
        denominators,
        float(thresholds.get("dangling_edge_pct", 5.0)),
    )

    weights_cfg = cfg.get("score_weights") or {}
    # Renormalize over ACTIVE components (VB-3): partial per-layer weight
    # maps may not sum to 1.0 after a deep merge — the invariant holds on
    # the effective value.
    raw_active = {k: float(weights_cfg.get(k, 0.0)) for k in active}
    total_weight = sum(raw_active.values())
    if total_weight > _EPSILON:
        weights = {k: v / total_weight for k, v in raw_active.items()}
    else:
        weights = {k: 1.0 / len(active) for k in active}

    if violations:
        val_bpb = 100.0
    else:
        val_bpb = round(100.0 * sum(weights[k] * components[k] for k in active), 2)

    gaps_firing = sorted(str(g.get("gap")) for g in (profile.get("gaps") or []))
    return {
        "schema": REFINE_EVAL_SCHEMA,
        "evaluator_version": _evaluator_version(),
        "denominators": denominators,
        "components": {k: round(components[k], 4) for k in sorted(components)},
        "components_active": sorted(active),
        "weights": {k: round(weights[k], 4) for k in sorted(weights)},
        "val_bpb": val_bpb,
        "integrity": {"violations": sorted(violations)},
        "gaps_firing": gaps_firing,
    }


def _evaluator_version() -> str:
    try:
        from batho import __version__

        return f"{__version__}-{REFINE_EVAL_SCHEMA}"
    except Exception:
        return REFINE_EVAL_SCHEMA


def evaluate_acceptance(
    before: dict[str, Any],
    after: dict[str, Any],
    declared_target: str,
    refinement_cfg: Any = None,
) -> tuple[bool, str]:
    """Acceptance predicate (EC-2) — the loop's only accept rule.

    accept = inputs_comparable AND safety/integrity holds AND protected
    metrics do not regress AND the declared target improves by >= min_delta.
    Returns ``(accepted, typed_reason)``; ``stale_comparison`` reasons must
    be recomputed, never published (EC-4).
    """
    cfg = _refinement_cfg_dict(refinement_cfg)
    if (
        before.get("schema") != REFINE_EVAL_SCHEMA
        or after.get("schema") != REFINE_EVAL_SCHEMA
    ):
        return False, "stale_comparison"
    if cfg.get("strict_comparability") and sorted(
        before.get("components_active") or []
    ) != sorted(after.get("components_active") or []):
        return False, "stale_comparison"
    if (before.get("denominators") or {}).get("entities") != (
        after.get("denominators") or {}
    ).get("entities"):
        return False, "stale_comparison"

    after_violations = (after.get("integrity") or {}).get("violations") or []
    before_violations = (before.get("integrity") or {}).get("violations") or []
    if len(after_violations) > len(before_violations):
        return False, "integrity_violation"

    protected = cfg.get("protected_metrics") or []
    before_components = before.get("components") or {}
    after_components = after.get("components") or {}
    for metric in sorted(protected):
        if metric == "integrity":
            continue  # handled via the violations check above
        if metric not in after_components or metric not in before_components:
            continue  # inactive on both sides — nothing to protect
        if after_components[metric] > before_components[metric] + _EPSILON:
            return False, f"protected_regression:{metric}"

    target = str(declared_target or "")
    if target not in after_components or target not in before_components:
        return False, f"unknown_target:{target}"
    delta = before_components[target] - after_components[target]
    min_delta = float(cfg.get("min_delta", 0.005))
    if delta + _EPSILON < min_delta:
        return False, f"insufficient_delta:{round(delta, 6)}"
    return True, f"target_improves:{round(delta, 6)}"


def attempts_summary(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Best-so-far + last-5 tail from journal ``attempt`` entries (PL-6)."""
    scored = [
        e
        for e in entries
        if e.get("op") == "attempt"
        and isinstance(e.get("payload"), dict)
        and isinstance((e["payload"].get("eval") or {}).get("val_bpb"), (int, float))
    ]
    accepted = [
        e
        for e in scored
        if (e["payload"].get("decision") or {}).get("status") == "accepted"
    ]
    best = None
    if accepted:
        best_entry = min(accepted, key=lambda e: e["payload"]["eval"]["val_bpb"])
        best = {
            "val_bpb": best_entry["payload"]["eval"]["val_bpb"],
            "attempt_id": best_entry["payload"].get("attempt_id", ""),
            "iteration": best_entry["payload"].get("iteration"),
        }
    tail = [
        {
            "attempt_id": e["payload"].get("attempt_id", ""),
            "iteration": e["payload"].get("iteration"),
            "val_bpb": e["payload"]["eval"]["val_bpb"],
            "status": (e["payload"].get("decision") or {}).get("status", ""),
            "target": e["payload"].get("declared_target", ""),
        }
        for e in scored[-5:]
    ]
    return {"best": best, "recorded": len(scored), "tail": tail}


def render_score_section(
    eval_record: dict[str, Any] | None,
    attempts: list[dict[str, Any]],
) -> str:
    """§Refinement Score — review.md projection (PL-6). Render failure
    upstream degrades to a stub; this renderer itself never raises on
    absent payloads."""
    lines = ["## Refinement Score", ""]
    if eval_record is None:
        lines.append("_unavailable — enrich profile failed for this run._")
        return "\n".join(lines) + "\n"
    summary = attempts_summary(attempts)
    best = summary["best"]
    delta = ""
    if best is not None:
        d = round(best["val_bpb"] - eval_record["val_bpb"], 2)
        delta = f"{d:+.2f}".replace("+", "+", 1)
    integrity = eval_record.get("integrity") or {}
    integrity_str = (
        "VIOLATION: " + ", ".join(integrity.get("violations") or [])
        if integrity.get("violations")
        else "ok"
    )
    lines += [
        "| metric | value |",
        "|---|---|",
        f"| `val_bpb` | {eval_record['val_bpb']:.2f} |",
        (
            f"| best (accepted) | {best['val_bpb']:.2f} @ attempt `{best['attempt_id']}`"
            if best
            else "| best (accepted) | — |"
        ),
        f"| Δ vs best | {delta or '—'} |",
        f"| attempts recorded | {summary['recorded']} |",
        f"| integrity | {integrity_str} |",
        "",
        "| component | pressure | weight | contribution |",
        "|---|---|---|---|",
    ]
    weights = eval_record.get("weights") or {}
    for name in eval_record.get("components_active") or []:
        pressure = (eval_record.get("components") or {}).get(name, 0.0)
        weight = weights.get(name, 0.0)
        lines.append(
            f"| {name} | {pressure:.4f} | {weight:.2f} "
            f"| {round(100 * weight * pressure, 2):.2f} |"
        )
    lines.append("")
    if summary["tail"]:
        lines += [
            "_recent attempts (last 5):_",
            "",
            "| attempt | iter | val_bpb | status | target |",
            "|---|---|---|---|---|",
        ]
        for a in summary["tail"]:
            lines.append(
                f"| `{a['attempt_id']}` | {a['iteration']} | {a['val_bpb']:.2f} "
                f"| {a['status']} | {a['target']} |"
            )
        lines.append("")
    return "\n".join(lines) + "\n"
