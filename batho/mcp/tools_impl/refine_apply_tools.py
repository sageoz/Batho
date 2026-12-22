"""batho/mcp/tools_impl/refine_apply_tools.py — registration for batho_refine_trial/batho_refine_apply"""

from __future__ import annotations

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
    tool_meta,
    tool_output_schema,
)
from batho.mcp.errors import (
    CLIENT_ERROR,
    EXTERNAL_ERROR,
    err,
)
from batho.mcp.tools_impl.common import _confine_decisions_path
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.schemas_admin import (
    REFINE_APPLY_OUTPUT_SCHEMA,
    REFINE_TRIAL_OUTPUT_SCHEMA,
)
from batho.modules.storage.arrow_bundle.paths import plugin_files
from batho.utils.logging import get_logger
from batho.utils.path_sanitizer import PathSecurityError

LOGGER = get_logger(__name__, component="mcp.tools.refine_apply_tools")


def register_refine_apply_tools(app: FastMCP, rt: ToolRuntime) -> None:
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
        title="Refine Trial",
        output_schema=tool_output_schema(REFINE_TRIAL_OUTPUT_SCHEMA),
        meta=tool_meta("refinement", False),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            openWorldHint=False,
            destructiveHint=True,
            idempotentHint=False,
        ),
    )
    def batho_refine_trial(
        repo: str | None = None,
        mode: str = "shadow",
        budget_minutes: float | None = None,
    ) -> ToolResult:
        """Run one supervised refinement trial: evaluate the pending plugin candidate on an isolated generation (shadow by default; the live artifact is never touched).

        USE as the loop's evaluator — one trial per proposal: write the
        candidate plugin YAML into .batho/agent/plugins/, then call this and
        read the typed outcome (accepted / rejected / no_proposal / stalled /
        budget_exhausted / crashed). The supervisor owns evaluation,
        publication, budgets, and the ledger. May take several minutes
        (baseline eval + scratch apply + score). mode="apply" publishes
        accepted candidates immediately but requires
        refinement_loop.unattended_enabled in the repo's batho.yaml.
        DO NOT USE for publication without evaluation (use batho_refine_apply) or for loop state (use batho_refine_plan). Returns the typed outcome with
        val_bpb before/after, declared target, deltas, and any RB-1 flipped
        files (rejected candidates leave the ruleset automatically).

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            mode: 'shadow' (default — evaluate only) or 'apply' (publish accepted candidates; config-gated).
            budget_minutes: Wall-clock budget override for this trial's gate (default: refinement_loop.budget_minutes=45, cumulative over the journal).
        """
        try:
            repo_name, reader, resolved_via = app_context.resolve_repo(repo)
        except ValueError as e:
            return err(
                str(e),
                error_type=CLIENT_ERROR,
                hint="Call batho_repos(action='list') to see available repos.",
            )
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error
        entry = registry.get(repo_name) if registry else None
        if entry:
            artifact_err = check_artifact_for_repo(entry)
            if artifact_err:
                return err(
                    artifact_err,
                    error_type=EXTERNAL_ERROR,
                    hint="Run 'batho build' first to create the artifact.",
                )
        root = Path(entry.path).resolve() if entry else Path(repo_name).resolve()

        from batho.orchestrator.refine_loop import (
            RefineLoopOptions,
            run_refine_trial,
        )

        states_before: dict[str, str] = {}
        from batho.orchestrator.plugin_service import plugin_file_state

        for p in plugin_files(root):
            states_before[p.name] = plugin_file_state(p)

        result = run_refine_trial(
            RefineLoopOptions(
                root=root,
                mode=mode or None,
                budget_minutes=budget_minutes,
                keep_scratch=False,
            )
        )
        if not result.success:
            return err(
                result.message
                or f"refine_trial failed (outcome={result.outcome or 'refused'}).",
                error_type=CLIENT_ERROR,
                hint="Check refinement_loop config (mode/unattended_enabled/budget_minutes); shadow mode is the safe default.",
            )

        states_after: dict[str, str] = {}
        for p in plugin_files(root):
            states_after[p.name] = plugin_file_state(p)
        flipped_files = sorted(
            name
            for name, state in states_after.items()
            if state == "discarded" and states_before.get(name) != "discarded"
        )

        details = result.details or {}
        structured = {
            "outcome": result.outcome,
            "attempt_id": result.attempt_id,
            "val_bpb_before": result.val_bpb_before,
            "val_bpb_after": result.val_bpb_after,
            "reason": result.reason,
            "declared_target": details.get("declared_target", ""),
            "deltas": details.get("deltas") or {},
            "gaps_firing": details.get("gaps_firing") or [],
            "mode": details.get("mode", mode),
            "flipped_files": flipped_files,
            "meta": {"repo": repo_name, "resolved_via": resolved_via},
        }
        lines = [
            f"## Refine Trial — {result.outcome}",
            f"- {result.message}",
        ]
        if result.val_bpb_before is not None:
            if result.val_bpb_after is not None:
                delta = round(
                    float(result.val_bpb_after) - float(result.val_bpb_before), 4
                )
                lines.append(
                    f"- val_bpb: {result.val_bpb_before} → {result.val_bpb_after} (Δ {delta:+.4f})"
                )
            else:
                lines.append(
                    f"- val_bpb: {result.val_bpb_before} → (baseline anchored)"
                )
        lines.append(
            f"- declared target: {details.get('declared_target') or '—'}"
            + (
                f" (Δ {(details.get('deltas') or {})[details['declared_target']]})"
                if details.get("declared_target")
                and details.get("declared_target") in (details.get("deltas") or {})
                else ""
            )
        )
        if flipped_files:
            lines.append(f"- RB-1 flipped to discarded: {flipped_files}")
        res = ToolResult(
            content=[TextContent(type="text", text="\n".join(lines))],
            structured_content=structured,
        )
        return _inject_banner(res, repo_name)

    @app.tool(
        title="Refine Apply",
        output_schema=tool_output_schema(REFINE_APPLY_OUTPUT_SCHEMA),
        meta=tool_meta("refinement", False),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            openWorldHint=False,
            destructiveHint=True,
            idempotentHint=True,
        ),
    )
    def batho_refine_apply(
        repo: str | None = None,
        dry_run: bool = False,
        skip_plugins: bool = False,
        skip_communities: bool = False,
        selectivity: float | None = None,
        decisions_path: str | None = None,
        source: str = "mcp",
        model: str = "",
    ) -> ToolResult:
        """Run the refinement publication pipeline: auto-validate the plugin folder, then apply plugin metadata and community decisions (either or both, whichever exist).

        USE as the loop's publication step after a trial outcome you want to
        land — it is the "next lifecycle apply" the shadow mode defers to.
        Stage 0 auto-validates every plugin file (schema + fixture gate;
        any schema/fixture-gate error aborts the apply fail-closed with the
        per-file report; warnings pass through). Stage 1 applies the full
        effective plugin ruleset (publishes accepted-shadow candidates,
        lands apply-only populations, strips rejected files' stamps per
        RB-1, replays the journal). Stage 2 applies
        .batho/agent/decisions/decisions.json when it exists (labels,
        merges, splits — idempotent; replayed entries report
        already_applied). Run batho_refine_trial first; batho_refine_apply publishes
        what the ruleset currently says. dry_run=True validates and
        previews everything with no writes — the safe first call.
        DO NOT USE for evaluation (use batho_refine_trial) or loop state
        (use batho_refine_plan). Returns the per-stage report and the refreshed
        bundle hash.

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            dry_run: Validate and preview all stages with no writes.
            skip_plugins: Skip the plugin-metadata stage.
            skip_communities: Skip the community-decisions stage.
            selectivity: Fixture-gate selectivity cap override for Stage 0 (default 10; pass e.g. 30 for intentionally-broad rules).
            decisions_path: Explicit decisions file path (default: .batho/agent/decisions/decisions.json).
            source: Harness tag for label_source (e.g. devin, claude-code).
            model: Model tag for label_model (free form).
        """
        try:
            repo_name, reader, resolved_via = app_context.resolve_repo(repo)
        except ValueError as e:
            return err(
                str(e),
                error_type=CLIENT_ERROR,
                hint="Call batho_repos(action='list') to see available repos.",
            )
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error
        entry = registry.get(repo_name) if registry else None
        if entry:
            artifact_err = check_artifact_for_repo(entry)
            if artifact_err:
                return err(
                    artifact_err,
                    error_type=EXTERNAL_ERROR,
                    hint="Run 'batho build' first to create the artifact.",
                )
        root = Path(entry.path).resolve() if entry else Path(repo_name).resolve()
        confined_decisions_path: Path | None = None
        if decisions_path:
            try:
                confined_decisions_path = _confine_decisions_path(root, decisions_path)
            except PathSecurityError:
                return err(
                    "decisions_path must be inside .batho/agent/decisions/",
                    error_type=CLIENT_ERROR,
                    retryable=False,
                    hint="Pass a path under <repo>/.batho/agent/decisions/ (for example, decisions.json) or omit decisions_path to use the default.",
                )

        from batho.orchestrator.refine_apply import (
            RefineApplyOptions,
            run_refine_apply,
        )

        apply_result = run_refine_apply(
            RefineApplyOptions(
                root=root,
                dry_run=dry_run,
                skip_plugins=skip_plugins,
                skip_communities=skip_communities,
                selectivity=selectivity,
                decisions_path=confined_decisions_path,
                source=source,
                model=model,
                reader=reader,
            )
        )
        validation_report = apply_result.validation_report
        plugins_report = apply_result.plugins_report
        communities_report = apply_result.communities_report

        def _render_validation_failure(file_errors: list[dict[str, Any]]) -> str:
            lines = [
                f"Error: plugin validation failed — apply aborted "
                f"({len(file_errors)} file(s) with errors).",
                "",
            ]
            budget = 36
            for fe in sorted(file_errors, key=lambda x: str(x.get("file", ""))):
                fname = Path(str(fe.get("file", ""))).name or "(unknown file)"
                errs = [str(e) for e in (fe.get("errors") or [])]
                lines.append(f"{fname}:")
                shown, rest = errs[: max(0, budget)], errs[max(0, budget) :]
                for e in shown:
                    lines.append(f"  - {e}")
                budget -= len(shown)
                if rest:
                    lines.append(
                        f"  (+{len(rest)} more errors — see structured_content.validation)"
                    )
                if budget <= 0:
                    lines.append(
                        "(further files truncated — see structured_content.validation)"
                    )
                    break
                lines.append("")
            lines.append(
                "Hint: fix the named files; batho_refine_apply(dry_run=True) "
                "re-checks without writing."
            )
            return "\n".join(lines)

        if apply_result.aborted == "locked":
            structured = {
                "validation": validation_report,
                "plugins": plugins_report,
                "communities": communities_report,
                "dry_run": dry_run,
                "meta": {
                    "repo": repo_name,
                    "resolved_via": resolved_via,
                    "aborted": "locked",
                },
            }
            return ToolResult(
                content=[
                    TextContent(
                        type="text",
                        text=f"Error: {apply_result.error or 'repository is locked'}",
                    )
                ],
                structured_content=structured,
                is_error=True,
            )
        if apply_result.aborted == "validation_failed":
            file_errors = validation_report.get("errors") or []
            structured = {
                "validation": validation_report,
                "plugins": plugins_report,
                "communities": communities_report,
                "dry_run": dry_run,
                "meta": {
                    "repo": repo_name,
                    "resolved_via": resolved_via,
                    "aborted": "validation_failed",
                },
            }
            return ToolResult(
                content=[
                    TextContent(
                        type="text", text=_render_validation_failure(file_errors)
                    )
                ],
                structured_content=structured,
                is_error=True,
            )
        if apply_result.aborted == "plugins_apply_failed":
            structured = {
                "validation": validation_report,
                "plugins": plugins_report,
                "communities": communities_report,
                "dry_run": dry_run,
                "meta": {
                    "repo": repo_name,
                    "resolved_via": resolved_via,
                    "aborted": "plugins_apply_failed",
                },
            }
            return ToolResult(
                content=[
                    TextContent(
                        type="text",
                        text=(
                            f"Error: plugins apply failed — {apply_result.error or ''}"
                            + (
                                f" | errors: {plugins_report.get('errors')}"
                                if plugins_report.get("errors")
                                else ""
                            )
                        ),
                    )
                ],
                structured_content=structured,
                is_error=True,
            )

        # ---- Result --------------------------------------------------------
        bundle_hash = apply_result.bundle_hash
        communities_failed = apply_result.communities_failed
        structured = {
            "validation": validation_report,
            "plugins": plugins_report,
            "communities": communities_report,
            "bundle_hash": bundle_hash,
            "dry_run": dry_run,
            "meta": {"repo": repo_name, "resolved_via": resolved_via},
        }
        stage_lines = []
        if not skip_plugins:
            stage_lines.append(
                f"- plugins: applied={plugins_report.get('applied')} (entities_updated={plugins_report.get('entities_updated')}, rules={plugins_report.get('rules_applied')})"
            )
        if not skip_communities:
            stage_lines.append(
                f"- communities: status={communities_report.get('status', 'skipped')} (applied_entries={communities_report.get('applied_entries', 0)}, skipped={communities_report.get('skipped', 0)})"
            )
        lines = [
            f"## Refine Apply{' (dry-run)' if dry_run else ''} — {repo_name}"
        ] + stage_lines
        res = ToolResult(
            content=[TextContent(type="text", text="\n".join(lines))],
            structured_content=structured,
        )
        if communities_failed:
            res = ToolResult(
                content=[
                    TextContent(
                        type="text",
                        text="\n".join(lines)
                        + f"\n\nError: communities stage reported '{communities_report.get('status')}' — see structured payload.",
                    )
                ],
                structured_content=structured,
                is_error=True,
            )
        return _inject_banner(res, repo_name)
