"""Report writer — human/agent-readable build reports.

After each build/patch the enrich payloads are rendered to markdown:

    .batho/report/overview.md  — graph digest (totals, top communities,
                                 composition, coverage, structure health,
                                 plugins)
    .batho/review/review.md    — actionables: gaps, rule fitness verdict
                                 counts, community review bundle summary

The batho-refine skill reads these files;
they also serve humans directly. Both files are rewritten every run — when
a payload is unavailable a stub is written so a stale report from an
earlier run can't masquerade as fresh. A stale `score.md` or legacy
`.batho/report/review.md` from a previous layout is deleted only after its
replacement (`.batho/review/review.md`) is durable — the old report is
never deleted before the new one exists.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from batho.utils.logging import get_logger

from batho.modules.enrich.community_review import (
    REVIEW_DIR,
    render_community_section,
)
from batho.modules.enrich.gap_report import (
    _fmt,
    render_gaps_section,
    render_overview_md,
)
from batho.modules.enrich.scoring import render_fitness_section

LOGGER = get_logger(__name__, component="enrich_report")

REPORT_DIR = ".batho/report"

_OVERVIEW_STUB = (
    "# Graph Overview\n\n_profile unavailable — the enrich gap report "
    "failed for this run; see logs for `enrich_profile_failed`._\n"
)
_REVIEW_STUB = (
    "# Build Review\n\n_no review payloads — enrich reporting failed for "
    "this run; see logs for `enrich_profile_failed` / `enrich_score_failed` "
    "/ `community_review_failed`._\n"
)


def collect_enrich_artifacts(
    db,
    run_internal_id: int,
    run_uuid: str,
    root: Path,
    rule_stats_payload: dict | None = None,
    entity_count: int | None = None,
    preloaded=None,
) -> dict:
    """Compute `enrich_profile`, `enrich_score`, and `community_review`
    payloads for a run.

    Best-effort: failures log a warning and return partial/empty artifacts —
    enrichment reporting must never fail a build. Called before
    `finalize_run_artifacts` (columns are written in the same row); the
    current run's rule_stats is injected via `rule_stats_payload` and its
    entity count via `entity_count` since the row isn't flushed yet.

    The artifact graph is loaded once (agent view only — storage blobs are
    not needed) and shared between the three payloads. Callers that already
    hold a loaded graph tuple (e.g. `plugins apply`, whose in-memory graph
    is already the post-apply view) pass `preloaded` to skip the reload.
    """
    from batho.modules.enrich.gap_report import build_gap_report
    from batho.modules.enrich.scoring import build_score_report

    if preloaded is None:
        try:
            from batho.orchestrator.plugins_apply import _load_graph_from_artifact

            preloaded = _load_graph_from_artifact(
                db, run_internal_id, root, include_storage=False
            )
        except Exception as exc:
            LOGGER.warning("enrich_graph_load_failed", error=str(exc))

    profile = None
    score = None
    try:
        profile = build_gap_report(
            db, run_internal_id, run_uuid, root, preloaded=preloaded
        )
    except Exception as exc:
        LOGGER.warning("enrich_profile_failed", error=str(exc))
    try:
        extra = (
            {"run_uuid": run_uuid, "stats": rule_stats_payload}
            if rule_stats_payload
            else None
        )
        score = build_score_report(
            db,
            root,
            extra_telemetry=extra,
            entity_count=entity_count,
            preloaded=preloaded,
        )
    except Exception as exc:
        LOGGER.warning("enrich_score_failed", error=str(exc))
    community = None
    try:
        from batho.modules.enrich.community_review import (
            build_community_review_bundle,
        )

        community = build_community_review_bundle(
            root, db=db, graph=preloaded[0] if preloaded else None
        )
    except Exception as exc:
        LOGGER.warning("community_review_failed", error=str(exc))
    refinement_score = None
    try:
        from batho.core.config.loader import get_config_cached
        from batho.modules.enrich.scoring import build_val_bpb

        refinement_score = build_val_bpb(
            profile,
            score,
            community,
            get_config_cached().get("refinement_loop"),
        )
    except Exception as exc:
        LOGGER.warning("refinement_score_failed", error=str(exc))
    return {
        "enrich_profile": profile,
        "enrich_score": score,
        "community_review": community,
        "refinement_score": refinement_score,
    }


def _plugin_sections_md(plugin_report: dict) -> str:
    """§6.5 report additions: hook-plugin stats + core-pack versions.

    ``plugin_report`` carries ``fingerprint``, ``packs`` (registered
    plugin_id/class/version rows), and ``hook_telemetry``
    (``plugin-telemetry.v1`` snapshot) — all additive, markdown-only.
    Rendered into overview.md only (review.md stays action-oriented).
    """
    lines: list[str] = []
    packs = plugin_report.get("packs") or []
    if packs:
        groups: dict[str, list[dict]] = {}
        for p in packs:
            pid = str(p.get("id") or "")
            if pid.startswith("batho_plugin.hooks."):
                groups.setdefault("core — hooks", []).append(p)
            elif pid.startswith("batho_plugin.core."):
                groups.setdefault("core — file detection", []).append(p)
            elif pid.startswith("lang-"):
                groups.setdefault("language packs", []).append(p)
            else:
                groups.setdefault("policy packs", []).append(p)
        order = [
            "core — file detection",
            "core — hooks",
            "language packs",
            "policy packs",
        ]
        lines += ["## Plugins", "", "| group | packs | version |", "|---|---|---|"]

        def _disp(pid: str) -> str:
            prefix = "batho_plugin.hooks."
            return pid[len(prefix):] if pid.startswith(prefix) else pid

        grouped = [(g, sorted(groups[g], key=lambda r: str(r.get("id") or "")))
                   for g in order if groups.get(g)]
        grouped += [
            (g, sorted(groups[g], key=lambda r: str(r.get("id") or "")))
            for g in sorted(groups) if g not in order
        ]
        for g, members in grouped:
            names = " · ".join(f"`{_disp(str(p.get('id') or ''))}`" for p in members)
            versions = sorted({str(p.get("version") or "?") for p in members})
            version = versions[0] if len(versions) == 1 else "/".join(versions)
            lines.append(
                f"| {g} ({len(members)}) | {names} | {version} |"
            )
        lines.append("")
    hooks = (plugin_report.get("hook_telemetry") or {}).get("plugins") or {}
    if hooks:
        lines += ["## Plugin Hooks", ""]
        lines += ["| hook | calls | total_ms | changed | errors | avg_ns |"]
        lines += ["|---|---|---|---|---|---|"]
        for pid, st in sorted(hooks.items()):
            total_ms = (st.get("total_ns") or 0) / 1_000_000
            lines.append(
                f"| `{pid}` | {st.get('calls', 0)} | {total_ms:.2f} "
                f"| {st.get('changed', 0)} | {st.get('errors', 0)} "
                f"| {st.get('avg_ns', 0)} |"
            )
        lines.append("")
    fp = plugin_report.get("fingerprint")
    if fp:
        classes = sorted({str(p.get("class") or "standard") for p in packs})
        cls = f", class={'/'.join(classes)}" if len(classes) == 1 else ""
        lines += [f"_{len(packs)} packs{cls} · plugin fingerprint: `{fp}`_", ""]
    return "\n".join(lines)


def render_review_md(
    profile: dict | None,
    score: dict | None,
    community_review: dict | None,
    refinement_score: dict | None = None,
    attempts: list[dict] | None = None,
) -> str:
    """review.md — actionables: gaps + rule fitness + refinement score +
    community review.

    Canonical layout: docs-local/enrich-report-overview-review/
    example-review.md. No Plugins section — plugin info lives in
    overview.md only.
    """
    from batho.modules.enrich.community_review import render_community_section
    from batho.modules.enrich.gap_report import render_gaps_section
    from batho.modules.enrich.scoring import (
        render_fitness_section,
        render_score_section,
    )

    run_uuid = (
        (profile or {}).get("run_uuid")
        or ((score or {}).get("run_uuids") or [""])[-1]
        or ""
    )
    root_str = (profile or {}).get("root", "")
    header = ["# Build Review", "", f"_run `{run_uuid}` — {root_str}_", ""]

    actionable = []
    if profile and profile.get("gaps"):
        actionable.append(f"{len(profile['gaps'])} gaps")
    if score and score.get("rules"):
        verdict_counts = Counter(
            r["verdict"] for r in score["rules"]
            if r["verdict"] in ("regenerate", "disable", "stale")
        )
        if verdict_counts:
            detail = " · ".join(
                f"{n} {v}" for v, n in sorted(verdict_counts.items())
            )
            fragment = f"{detail} rules"
            if score.get("insufficient_history"):
                fragment += " (insufficient history)"
            actionable.append(fragment)
    if community_review and community_review.get("candidates"):
        short_hash = str(community_review.get("bundle_hash") or "")[:8]
        bundle = f" (bundle `{short_hash}`)" if short_hash else ""
        actionable.append(
            f"{community_review['candidates']} community candidates{bundle}"
        )
    banner = (
        f"> **Actionables** — {' · '.join(actionable)}."
        if actionable
        else "> **Actionables** — none; graph looks clean."
    )

    sections = []
    if profile is not None:
        sections.append(render_gaps_section(profile))
    if score is not None:
        sections.append(render_fitness_section(score))
    sections.append(render_score_section(refinement_score, attempts or []))
    sections.append(render_community_section(community_review))
    return (
        "\n".join(header)
        + "\n"
        + banner
        + "\n\n---\n\n"
        + "\n\n---\n\n".join(s.strip("\n") for s in sections)
        + "\n"
    )


def write_enrich_reports(
    root: Path,
    profile: dict | None = None,
    score: dict | None = None,
    community_review: dict | None = None,
    context_overview: dict | None = None,
    plugin_report: dict | None = None,
    refinement_score: dict | None = None,
) -> dict[str, str]:
    """Render + write the markdown report pair.

    `.batho/report/overview.md` — graph digest (plugin sections appended;
    the only report-file resident of `.batho/report/`);
    `.batho/review/review.md` — actionables (gaps + rule fitness +
    refinement score + community review). A stale `score.md` or legacy
    `.batho/report/review.md` is deleted only once its replacement is
    durable on disk. Absent payloads are rendered as stubs so reports
    never lag a run behind reality; a render that raises degrades to the
    same stub with a warning — reporting must never fail a build (render
    time included).
    """
    written: dict[str, str] = {}
    report_dir = root / REPORT_DIR
    review_dir = root / REVIEW_DIR
    _plugin_md = _plugin_sections_md(plugin_report) if plugin_report else ""
    if profile is not None:
        try:
            overview_md = render_overview_md(
                profile,
                context_overview,
                score=score,
                community_review=community_review,
                plugin_md=_plugin_md,
            )
        except Exception as exc:
            LOGGER.warning(
                "enrich_report_render_failed",
                report="overview",
                error=str(exc),
            )
            overview_md = _OVERVIEW_STUB + _plugin_md
    else:
        overview_md = _OVERVIEW_STUB + _plugin_md
    has_review_payload = any(
        p is not None for p in (profile, score, community_review)
    )
    if has_review_payload:
        attempts: list[dict] = []
        try:
            from batho.modules.agent_layer.journal import read_journal

            attempts = read_journal(root)
        except Exception as exc:
            LOGGER.warning("refinement_attempts_read_failed", error=str(exc))
        try:
            review_md = render_review_md(
                profile,
                score,
                community_review,
                refinement_score=refinement_score,
                attempts=attempts,
            )
        except Exception as exc:
            LOGGER.warning(
                "enrich_report_render_failed",
                report="review",
                error=str(exc),
            )
            review_md = _REVIEW_STUB
    else:
        review_md = _REVIEW_STUB
    payloads = (
        ("overview", overview_md, report_dir),
        ("review", review_md, review_dir),
    )
    for name, content, directory in payloads:
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            LOGGER.warning(
                "enrich_report_write_failed", report=name, error=str(exc)
            )
            continue
        p = directory / f"{name}.md"
        tmp = directory / f".{name}.md.tmp"
        try:
            tmp.write_text(content, encoding="utf-8")
            tmp.replace(p)
            written[name] = str(p)
        except Exception as exc:
            LOGGER.warning(
                "enrich_report_write_failed", report=name, error=str(exc)
            )
    if "review" in written:
        for stale in (report_dir / "score.md", report_dir / "review.md"):
            try:
                stale.unlink(missing_ok=True)
            except Exception as exc:
                LOGGER.warning("enrich_report_write_failed", error=str(exc))
    elif (report_dir / "score.md").exists():
        # Never delete the old-format report before its replacement is
        # durable — review.md failed to write, so score.md stays as the
        # repo's only fitness report.
        LOGGER.warning(
            "enrich_report_score_retained",
            reason="review_report_not_written",
        )
    return written
