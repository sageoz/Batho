"""batho/mcp/tools_impl/refine_report_tools.py — legacy registration for refine_report"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import (
    TextContent,
    ToolAnnotations,
)

from batho.mcp._support import (
    artifact_error_for_resolution,
    check_artifact_for_repo,
    manifest_gen,
    tool_meta,
    tool_output_schema,
)
from batho.mcp.errors import (
    CLIENT_ERROR,
    EXTERNAL_ERROR,
    err,
)
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.schemas_admin import REFINE_REPORT_OUTPUT_SCHEMA
from batho.modules.storage.arrow_bundle.paths import plugin_files

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.refine_report_tools")


def register_refine_report_tools(app: FastMCP, rt: ToolRuntime) -> None:
    """Register legacy tools owned by this module."""
    registry = rt.registry
    default_root = rt.default_root
    watcher = rt.watcher
    limits_obj = rt.limits
    app_context = rt.app_context
    reader_pool = rt.reader_pool
    status_server_state = rt.status_server_state
    _inject_banner = rt.inject_banner

    @app.tool(
        title="Refine Report",
        output_schema=tool_output_schema(REFINE_REPORT_OUTPUT_SCHEMA),
        meta=tool_meta("refinement", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def refine_report(repo: str | None = None, section: str = "summary") -> ToolResult:
        """Get the refinement-loop state for a repo: score, gaps, rule fitness, journal.

        USE FIRST in a refinement session (Phase 0) with section="summary" to
        check budget/stall/state before proposing anything; section="gaps" for
        the full gap populations behind .batho/review/review.md's samples
        (complete top_targets, not the top-15 truncation); section="fitness"
        for per-rule verdicts and plugin states; section="journal" for attempt
        history and budget arithmetic; section="all" for everything.
        DO NOT USE for artifact/watcher health (use batho_status) or community structure (use get_communities). Returns structured sections mirroring
        .batho/review/review.md plus the loop state (journal head, budget, stall streak,
        plugin-dir hashes, best-so-far attempt).

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            section: Which section to return: 'summary' (default), 'gaps', 'fitness', 'journal', or 'all'.
        """
        allowed_sections = ("summary", "gaps", "fitness", "journal", "all")
        if section not in allowed_sections:
            return err(
                f"Unknown section '{section}'.",
                error_type=CLIENT_ERROR,
                hint=f"Allowed sections: {list(allowed_sections)}.",
            )
        try:
            repo_name, reader, resolved_via = app_context.resolve_repo(repo)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error
        entry = registry.get(repo_name) if registry else None
        if entry:
            artifact_err = check_artifact_for_repo(entry)
            if artifact_err:
                return err(artifact_err, error_type=EXTERNAL_ERROR, hint="Run 'batho build' first to create the artifact.")
        root = str(Path(entry.path).resolve()) if entry else repo_name

        runs = reader.get_all_runs()
        if not runs:
            return err("No runs found.",
                         error_type=EXTERNAL_ERROR, hint="Run 'batho build --root <path>' first to create the artifact.")
        latest_run_uuid = runs[-1].get("run_uuid")

        def _load_json(raw: str | None) -> dict[str, Any] | None:
            if not raw:
                return None
            try:
                return json.loads(raw)
            except (ValueError, TypeError) as exc:
                LOGGER.debug(
                    "refine_report_json_invalid",
                    error_type=type(exc).__name__,
                )
                return None

        # The newest run may predate enrich artifacts (communities-apply /
        # watcher runs write partial rows) — report from the latest run that
        # CARRIES them, and surface the difference in meta.
        row: dict[str, Any] = {}
        reported_run_uuid = latest_run_uuid
        for run in reversed(runs):
            candidate = reader.get_run_artifacts(run.get("run_uuid") or "") or {}
            if candidate.get("enrich_profile_json"):
                row = candidate
                reported_run_uuid = run.get("run_uuid")
                break
        profile = _load_json(row.get("enrich_profile_json"))
        enrich_score = _load_json(row.get("enrich_score_json"))
        community_review = _load_json(row.get("community_review_json"))
        enrich_artifacts_available = profile is not None

        from batho.core.config.loader import get_config_with_root
        refinement_cfg = get_config_with_root(Path(root)).get("refinement_loop") or {}
        if hasattr(refinement_cfg, "model_dump"):
            refinement_cfg = refinement_cfg.model_dump()
        refinement_cfg = dict(refinement_cfg)

        eval_record = None
        try:
            from batho.modules.enrich.scoring import build_val_bpb
            eval_record = build_val_bpb(profile, enrich_score, community_review, refinement_cfg)
        except Exception as exc:
            LOGGER.warning(
                "refine_report_eval_record_failed",
                error_type=type(exc).__name__,
            )
            eval_record = None

        from batho.modules.agent_layer import APPLY_PUBLISHED_OP, ATTEMPT_OP
        from batho.modules.agent_layer.journal import read_journal
        journal_entries = read_journal(Path(root))
        attempts = [e for e in journal_entries if e.get("op") == ATTEMPT_OP]
        published_events = [e for e in journal_entries if e.get("op") == APPLY_PUBLISHED_OP]

        budget_min = float(refinement_cfg.get("budget_minutes", 45.0))
        recovery_reserve = float(refinement_cfg.get("recovery_budget_pct", 10.0)) / 100.0
        usable_min = budget_min * (1.0 - recovery_reserve)
        used_min = sum(
            float((e.get("payload", {}).get("cost") or {}).get("elapsed_min") or 0.0)
            for e in attempts
        )
        budget_block = {
            "spent_min": round(used_min, 2),
            "budget_min": budget_min,
            "usable_min": round(usable_min, 2),
            "remaining_min": round(max(0.0, usable_min - used_min), 2),
        }

        stall_streak = 0
        for e in reversed(attempts):
            status = (e.get("payload", {}).get("decision") or {}).get("status")
            if status in ("rejected", "crashed"):
                stall_streak += 1
            else:
                break
        drift_k = int((refinement_cfg.get("stall") or {}).get("drift_k", 3))

        from batho.orchestrator.refine_loop import scan_plugin_hashes
        plugin_hashes = scan_plugin_hashes(Path(root))

        best = None
        scored = [
            e for e in attempts
            if isinstance((e.get("payload", {}).get("eval") or {}).get("val_bpb"), (int, float))
        ]
        accepted = [
            e for e in scored
            if (e["payload"].get("decision") or {}).get("status") == "accepted"
        ]
        if accepted:
            best_entry = min(accepted, key=lambda e: e["payload"]["eval"]["val_bpb"])
            best = {
                "attempt_id": best_entry["payload"].get("attempt_id", ""),
                "val_bpb": best_entry["payload"]["eval"]["val_bpb"],
            }

        bundle_hash = (community_review or {}).get("bundle_hash")
        meta_block = {
            "repo": repo_name,
            "artifact_generation": manifest_gen(reader),
            "latest_run_uuid": latest_run_uuid,
            "reported_run_uuid": reported_run_uuid,
            "enrich_artifacts_available": enrich_artifacts_available,
            "resolved_via": resolved_via,
            "bundle_hash": bundle_hash,
        }

        def _attempt_row(e: dict[str, Any]) -> dict[str, Any]:
            payload = e.get("payload", {})
            decision = payload.get("decision") or {}
            eval_payload = payload.get("eval") or {}
            eval_before = payload.get("eval_before") or {}
            return {
                "attempt_id": payload.get("attempt_id", ""),
                "iteration": payload.get("iteration"),
                "declared_target": payload.get("declared_target", ""),
                "status": decision.get("status", ""),
                "reason": decision.get("reason", ""),
                "val_bpb_before": eval_before.get("val_bpb"),
                "val_bpb_after": eval_payload.get("val_bpb"),
                "elapsed_min": (payload.get("cost") or {}).get("elapsed_min"),
            }

        journal_section = {
            "journal_head": len(attempts),
            "attempts_tail": [_attempt_row(e) for e in attempts[-10:]],
            "published_count": len(published_events),
            "published_tail": [
                {
                    "applied_at": e.get("applied_at"),
                    "published_files": (e.get("payload") or {}).get("published_files") or [],
                }
                for e in published_events[-5:]
            ],
            "budget": budget_block,
            "stall_streak": stall_streak,
            "stall_threshold": drift_k,
            "best": best,
        }

        gaps_list = list((profile or {}).get("gaps") or [])
        # A1 authoring needs the noise-path DEFINITION (markers/suffixes the
        # engine classifies with) — without it the agent cannot write correct
        # file_patterns for the quarantine rule. Attach it from the same
        # source the gap report uses (the noise-paths pack via the host).
        if any(g.get("gap") == "noise_path_entities_not_quarantined" for g in gaps_list):
            try:
                from batho.modules.enrich.gap_report import noise_sets
                markers, suffixes = noise_sets()
                for g in gaps_list:
                    if g.get("gap") == "noise_path_entities_not_quarantined":
                        g["noise_path_definition"] = {
                            "markers": sorted(markers),
                            "suffixes": sorted(suffixes),
                            "note": "a path is a noise path when it contains any marker or ends with any suffix",
                        }
            except Exception as exc:
                LOGGER.debug(
                    "refine_report_noise_definition_unavailable",
                    error_type=type(exc).__name__,
                )

        # Feasibility math (task 18): the MAXIMUM achievable pressure delta
        # per gap if its entire suggested population were fixed, compared
        # against the evaluator's min_delta. Upper bound by design — a gap
        # that fails even this bound can never pass a trial, so it goes to
        # the residual registry at PLAN time instead of burning an
        # author→trial→discard cycle (the local-cymbal A1 trap).
        total_entities = int(((profile or {}).get("totals") or {}).get("entities") or 0)
        min_delta = 0.005
        try:
            min_delta = float(refinement_cfg.get("min_delta") or 0.005)
        except (TypeError, ValueError) as exc:
            LOGGER.debug(
                "refine_report_min_delta_invalid",
                error_type=type(exc).__name__,
            )
        # gap kind → (axis, fraction of the pressure the fix moves)
        _FEASIBILITY_AXES = {
            "noise_path_entities_not_quarantined": ("noise", 1.0),
            "generated_or_vendor_files_marked_source": ("miscat", 1.0),
            "low_category_coverage": ("taxonomy", 0.5),
            "domain_taxonomy_missing": ("taxonomy", 0.5),
        }
        for g in gaps_list:
            kind = g.get("gap")
            count = int(g.get("count") or 0)
            if kind == "unresolved_stub_density":
                g["feasible"] = False
                g["feasibility_note"] = (
                    "diagnostic axis (stub) — trial-ineligible; publish via "
                    "refine_apply with evidence and record the residual"
                )
                continue
            axis, frac = _FEASIBILITY_AXES.get(kind, (None, None))
            if axis is None or total_entities <= 0:
                continue
            max_delta = round(frac * count / total_entities, 6)
            g["target_axis"] = axis
            g["max_delta"] = max_delta
            g["min_delta"] = min_delta
            g["feasible"] = max_delta >= min_delta
            g["feasibility_note"] = (
                f"fixing all {count} entities moves {axis} pressure by at most "
                f"{max_delta} ({'≥' if g['feasible'] else '<'} min_delta {min_delta}) — "
                + ("a good candidate can pass" if g["feasible"]
                   else "even the upper bound cannot pass: record as residual, never author")
            )
        gaps_section = {
            "gaps": gaps_list,
            "count": len(gaps_list),
            "total_entities": total_entities,
            "min_delta": min_delta,
        }

        rules = list((enrich_score or {}).get("rules") or [])
        rules_sorted = sorted(rules, key=lambda r: (str(r.get("plugin", "")), str(r.get("rule", ""))))
        plugin_states: dict[str, str] = {}
        try:
            from batho.orchestrator.plugin_service import plugin_file_state
            for p in plugin_files(root):
                plugin_states[p.name] = plugin_file_state(p)
        except Exception as exc:
            LOGGER.warning("refine_report_plugin_states_unavailable", error_type=type(exc).__name__)
            plugin_states = {}
        fitness_section = {
            "score_available": enrich_score is not None,
            "insufficient_history": bool((enrich_score or {}).get("insufficient_history")),
            "runs_analyzed": (enrich_score or {}).get("runs_analyzed"),
            "rules": rules_sorted,
            "plugin_states": plugin_states,
        }

        summary_section = {
            "val_bpb": (eval_record or {}).get("val_bpb"),
            "components": (eval_record or {}).get("components") or {},
            "components_active": (eval_record or {}).get("components_active") or [],
            "integrity_violations": ((eval_record or {}).get("integrity") or {}).get("violations") or [],
            "gaps_firing": [
                {"gap": g.get("gap"), "count": g.get("count"), "ratio": g.get("ratio")}
                for g in gaps_list
            ],
            "budget": budget_block,
            "stall_streak": stall_streak,
            "stall_threshold": drift_k,
            "journal_head": len(attempts),
            "plugin_hashes": plugin_hashes,
            "bundle_hash": bundle_hash,
            "best": best,
        }

        sections: dict[str, dict[str, Any]] = {
            "summary": summary_section,
            "gaps": gaps_section,
            "fitness": fitness_section,
            "journal": journal_section,
        }
        payload_sections = sections if section == "all" else {section: sections[section]}

        lines = [f"## Refinement Report — {repo_name}", ""]
        if section in ("summary", "all"):
            lines.append(f"- val_bpb: {summary_section['val_bpb']} (best: {best['val_bpb'] if best else '—'})")
            lines.append(f"- gaps firing: {', '.join(g['gap'] for g in summary_section['gaps_firing']) or 'none'}")
            lines.append(f"- budget: {budget_block['spent_min']}/{budget_block['usable_min']} usable min · stall streak: {stall_streak}/{drift_k}")
            lines.append(f"- journal head: {len(attempts)} attempts · bundle: `{bundle_hash or '—'}`")
            if published_events:
                latest = published_events[-1]
                pub_files = (latest.get("payload") or {}).get("published_files") or []
                lines.append(
                    f"- published: {len(published_events)} apply_published event(s) "
                    f"(excluded from trial candidate detection); latest: "
                    f"{', '.join(pub_files) or '—'}"
                )
        if section in ("gaps", "all"):
            # Task: the gap TEXT must carry the PLAN-time decision picture —
            # feasibility, axis, top targets, samples — not a bare count.
            # The 3rd-run agent burned schema spelunking + review.md reads
            # recovering what this rendering now says.
            for g in gaps_list:
                parts = [f"- gap `{g.get('gap')}`: {g.get('count')}"]
                if g.get("ratio") is not None:
                    parts.append(f"({g.get('ratio')})")
                if g.get("target_axis"):
                    parts.append(f"axis {g['target_axis']}")
                if "feasible" in g:
                    parts.append(f"feasible: {str(g['feasible']).lower()}")
                    if g.get("max_delta") is not None:
                        parts.append(
                            f"max_delta {g['max_delta']} vs min_delta {g.get('min_delta')}")
                lines.append(" ".join(parts))
                note = g.get("feasibility_note")
                if note:
                    lines.append(f"  → {note}")
                tt = g.get("top_targets") or {}
                if tt:
                    top5 = ", ".join(f"{k} {v}" for k, v in list(tt.items())[:5])
                    lines.append(f"  top targets: {top5}")
                samples = g.get("samples") or []
                if samples:
                    lines.append(f"  samples: {len(samples)} (ids in structured_content)")
        if section in ("fitness", "all"):
            bad = [r for r in rules_sorted if r.get("verdict") in ("regenerate", "disable", "stale")]
            lines.append(f"- rules scored: {len(rules_sorted)} · to revisit: {len(bad)} · insufficient history: {fitness_section['insufficient_history']}")
        if section in ("journal", "all"):
            for row_ in journal_section["attempts_tail"][-5:]:
                lines.append(f"- {row_['attempt_id']} iter={row_['iteration']} {row_['status']} target={row_['declared_target'] or '—'} ({row_['reason']})")
            if journal_section["published_count"]:
                lines.append(
                    f"- published: {journal_section['published_count']} apply_published "
                    f"event(s) (excluded from trial candidate detection); latest: "
                    f"{', '.join(journal_section['published_tail'][-1]['published_files']) or '—'}"
                )
        lines.append("")
        structured = {
            "sections": payload_sections,
            "meta": {**meta_block, "section": section},
        }
        res = ToolResult(content=[TextContent(type="text", text="\n".join(lines))], structured_content=structured)
        return _inject_banner(res, repo_name)
