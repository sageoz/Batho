"""Application service for `batho communities apply` — the sole community mutation writer."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from batho.utils.file_io import InterProcessLock
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="orchestrator.communities_apply")


@dataclass
class CommunitiesApplyOptions:
    root: Path
    decisions_path: Path | str | None = None
    dry_run: bool = False
    source: str | None = "cli"
    model: str | None = ""


@dataclass
class CommunitiesApplyResult:
    status: str
    decisions_path: str = ""
    error: str = ""
    errors: list[str] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    rows: int = 0
    changed_rows: int = 0
    fragments_merged: int = 0
    fragment_counts: dict[str, int] | None = None
    fragment_conflicts: list[dict[str, Any]] | None = None
    review_refresh_failed: bool = False


def _result_from_mapping(data: dict[str, Any]) -> CommunitiesApplyResult:
    return CommunitiesApplyResult(
        status=str(data.get("status", "")),
        decisions_path=str(data.get("decisions_path", "")),
        error=str(data.get("error", "")),
        errors=list(data.get("errors") or []),
        stats=dict(data.get("stats") or {}),
        rows=int(data.get("rows", 0) or 0),
        changed_rows=int(data.get("changed_rows", 0) or 0),
        fragments_merged=int(data.get("fragments_merged", 0) or 0),
        fragment_counts=data.get("fragment_counts"),
        fragment_conflicts=data.get("fragment_conflicts"),
        review_refresh_failed=bool(data.get("review_refresh_failed", False)),
    )


def _resolve_decisions_path(root: Path, decisions_path: Path | str | None) -> Path:
    if decisions_path:
        return Path(decisions_path).resolve()
    from batho.modules.agent_layer import decisions_dir

    return decisions_dir(root) / "decisions.json"


def run_communities_apply(options: CommunitiesApplyOptions) -> CommunitiesApplyResult:
    """Validate and apply community decisions under the repository mutation lock."""
    from batho.orchestrator.shared import ensure_agent_layout_best_effort
    from batho.modules.storage.arrow_bundle.paths import batho_lock_path

    root = Path(options.root).resolve()
    ensure_agent_layout_best_effort(root)
    dp = _resolve_decisions_path(root, options.decisions_path)
    if options.dry_run:
        return _result_from_mapping(_apply_communities_locked(options, root, dp))

    lock_path = batho_lock_path(root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock = InterProcessLock(lock_path)
    try:
        lock.__enter__()
    except RuntimeError as exc:
        LOGGER.warning("communities_apply_lock_contended", error=str(exc))
        return CommunitiesApplyResult(
            status="locked",
            decisions_path=str(dp),
            error=str(exc),
        )
    try:
        return _result_from_mapping(_apply_communities_locked(options, root, dp))
    finally:
        lock.__exit__(None, None, None)


def _load_rows_and_graph(root):
    """Shared read-only loader for apply — rows + graph (no storage blobs).

    The review bundle builder lives in
    `batho.modules.enrich.community_review` and regenerates
    `.batho/review/` automatically at build/patch.
    """
    from batho.modules.storage.arrow_bundle.bundle import BathoBundle
    from batho.mcp.community_summaries import load_communities
    from batho.orchestrator.shared import load_graph_from_artifact

    db = BathoBundle(root)
    rows = load_communities(db.artifact_dir)
    if not rows:
        return None, None, None
    run_uuid = db.get_latest_run_id()
    internal = db.get_run_internal_id(run_uuid) if run_uuid else None
    graph = None
    if internal is not None:
        # Read-only consumer: cards/labels never need raw_content blobs.
        graph, _views, _tracking, _eid_map = load_graph_from_artifact(
            db, internal, root, include_storage=False
        )
    return db, rows, graph


def _community_cfg(root) -> dict:
    from batho.core.config.loader import get_config_for_root

    cfg = get_config_for_root(root)
    community_cfg = (cfg.get("community_detection") or {})
    if hasattr(community_cfg, "model_dump"):
        community_cfg = community_cfg.model_dump()
    return community_cfg or {}


def _apply_communities_locked(
    options: CommunitiesApplyOptions,
    root: Path,
    dp: Path,
) -> dict[str, Any]:
    """Core communities applier (SPEC: docs-local/tasks/task-14 F2 Stage 2).

    Validates + applies `.batho/agent/decisions/decisions.json` (or the given
    path) full-atomically: journal-after-durable-write, bundle regeneration,
    score refresh. Returns a typed result; the CLI wrapper renders it.

    task-25 F2: fragment documents under
    `.batho/agent/decisions/fragments/*.json` are merged with the canonical
    document (canonical entries first, then fragments in sorted-filename
    order) and validated as one. Duplicate entry identity across sources
    aborts the apply fail-closed (no last-wins) with an error naming every
    declaring source; per-entry outcomes carry `source` (the originating
    file) and a successful live apply archives the consumed fragments under
    `fragments/applied/<ts>/`. With no fragments present the behavior is
    byte-identical to the pre-task-25 applier.

    status: no_decisions_file | invalid_decisions | no_communities |
    rejected | noop | dry_run | applied.
    """
    from pathlib import Path

    from batho.modules.graph.community_decisions import (
        CommunityDecisions,
        apply_decisions,
        compute_bundle_hash,
    )
    from batho.modules.storage.arrow_bundle.schemas import COMMUNITIES_SCHEMA

    dry_run = options.dry_run
    source = options.source
    model = options.model

    # task-25 F2: fragments merge into the canonical document before
    # validation — collect first so a fragment-only apply (no canonical
    # file) still proceeds.
    from batho.modules.agent_layer.decision_fragments import (
        FragmentError,
        archive_fragments,
        collect_fragments,
        merge_decisions,
    )

    fragments = collect_fragments(root)
    fragments_merged = len(fragments)

    if not fragments and not dp.exists():
        return {
            "status": "no_decisions_file",
            "decisions_path": str(dp),
            "fragments_merged": 0,
        }

    canonical_doc: dict[str, Any] | None = None
    if dp.exists():
        try:
            canonical_doc = json.loads(dp.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            return {
                "status": "invalid_decisions",
                "error": f"invalid JSON in {dp}: {exc}",
                "fragments_merged": fragments_merged,
            }
        except (OSError, ValueError) as exc:
            # Read/decode failure — today's broad catch, preserved so the
            # no-fragment path stays byte-identical (schema errors from
            # model_validate are handled separately below).
            return {
                "status": "invalid_decisions",
                "error": f"invalid decisions schema: {exc}",
                "fragments_merged": fragments_merged,
            }

    fragment_counts: dict[str, int] | None = None
    entry_sources: dict[tuple[str, int], str] | None = None
    if not fragments:
        # Backward compat (task-25): no fragments ⇒ today's exact path.
        try:
            decisions = CommunityDecisions.model_validate(canonical_doc)
        except Exception as exc:
            return {
                "status": "invalid_decisions",
                "error": f"invalid decisions schema: {exc}",
                "fragments_merged": 0,
            }
    else:
        if canonical_doc is not None and not isinstance(canonical_doc, dict):
            return {
                "status": "invalid_decisions",
                "error": (
                    f"invalid decisions schema in {dp}: "
                    "document must be a JSON object"
                ),
                "fragments_merged": fragments_merged,
            }
        fragment_docs: list[tuple[str, dict[str, Any]]] = []
        for fp in fragments:
            try:
                fdoc = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                return {
                    "status": "invalid_decisions",
                    "error": f"invalid JSON in fragments/{fp.name}: {exc}",
                    "fragments_merged": fragments_merged,
                }
            fragment_docs.append((f"fragments/{fp.name}", fdoc))
        try:
            merged_doc, entry_sources, conflicts = merge_decisions(
                canonical_doc, fragment_docs
            )
        except FragmentError as exc:
            return {
                "status": "invalid_decisions",
                "error": str(exc),
                "fragments_merged": fragments_merged,
            }
        fragment_counts = _fragment_counts(fragment_docs, entry_sources)
        if conflicts:
            # task-25 F2.4: fail-closed — duplicate entry identity aborts
            # the apply (dry-run included); the error names every source
            # that declared the identity. No last-wins merge.
            return {
                "status": "rejected",
                "errors": [
                    f"duplicate decision entry {c['identity']} declared in: "
                    f"{', '.join(c['sources'])}"
                    for c in conflicts
                ],
                "fragments_merged": fragments_merged,
                "fragment_counts": fragment_counts,
            }
        try:
            decisions = CommunityDecisions.model_validate(merged_doc)
        except Exception as exc:
            return {
                "status": "invalid_decisions",
                "error": f"invalid decisions schema: {exc}",
                "fragments_merged": fragments_merged,
            }

    db, rows, graph = _load_rows_and_graph(root)
    if rows is None:
        return {"status": "no_communities", "fragments_merged": fragments_merged}

    community_cfg = _community_cfg(root)
    max_card_tokens = int(community_cfg.get("max_card_tokens", 200))
    expected_hash = compute_bundle_hash(rows, graph, max_card_tokens)

    new_rows, errors, stats = apply_decisions(
        decisions,
        rows,
        graph,
        expected_hash,
        min_community_entities=int(
            community_cfg.get("min_community_entities", 3)
        ),
        source=source,
        model=model,
        max_card_tokens=max_card_tokens,
        # dry-run validates without committing — the journal (which models
        # committed refinement state) must not record uncommitted decisions.
        journal_root=None if dry_run else root,
        source_file=dp.name,
        run_uuid=None,
    )

    if entry_sources:
        # task-25 F2.5: per-entry outcomes name the originating file so
        # replay debugging shows where each entry came from.
        for outcome in stats.get("entry_outcomes") or []:
            src = entry_sources.get((outcome.get("kind"), outcome.get("index")))
            if src is not None:
                outcome["source"] = src

    if errors:
        return {
            "status": "rejected",
            "errors": errors,
            "fragments_merged": fragments_merged,
        }

    if stats.get("noop"):
        if fragments and not dry_run:
            _archive_applied_fragments(root)
        return {
            "status": "noop",
            "stats": stats,
            "fragments_merged": fragments_merged,
        }

    if dry_run:
        old_by_id = {r.get("community_id"): r for r in rows}
        new_by_id = {r.get("community_id"): r for r in new_rows}
        changed = len(set(old_by_id) ^ set(new_by_id)) + sum(
            1
            for cid in set(old_by_id) & set(new_by_id)
            if old_by_id[cid] != new_by_id[cid]
        )
        result: dict[str, Any] = {
            "status": "dry_run",
            "stats": stats,
            "changed_rows": changed,
            "fragments_merged": fragments_merged,
        }
        if fragment_counts is not None:
            # task-25 F3: per-fragment entry counts. Conflicts are always
            # empty here — duplicate identities abort before validation.
            result["fragment_counts"] = fragment_counts
            result["fragment_conflicts"] = []
        return result

    db.commit_simple_table(
        "communities",
        new_rows,
        COMMUNITIES_SCHEMA,
        db.get_latest_run_id(),
    )

    # Journal-after-durable-write: append only AFTER the artifact commit —
    # journaling decisions whose write/rename then failed would invert the
    # "journal written only on successful apply" contract. An append failure
    # here is a logged warning, never a run failure: the artifact is already
    # committed and replay catches up on the next successful apply.
    journal_records = stats.pop("journal_records", None) or []
    if journal_records:
        try:
            from batho.modules.agent_layer.journal import append_journal_entries

            stats["journaled"] = append_journal_entries(root, journal_records)
        except Exception as exc:
            LOGGER.warning("journal_append_failed", error=str(exc))
            stats["journaled"] = 0
    LOGGER.info(
        "communities_decisions_applied",
        applied=stats["applied"],
        skipped=stats["skipped"],
        rows=len(new_rows),
        source=f"agent:{source}",
    )

    if fragments:
        # task-25 F2.6: the consumed fragments are archived (never deleted)
        # so a re-apply is idempotent and the fragment dir stays clean for
        # the next batch. Best-effort: the apply itself already succeeded.
        _archive_applied_fragments(root)

    # Applying decisions changes the community rows the review bundle hashes
    # — regenerate `.batho/review/` and refresh `.batho/report/overview.md`
    # immediately instead of leaving pre-apply evidence in place until the next
    # build/patch. Best-effort: the apply itself already succeeded.
    review_refresh_failed = False
    try:
        from batho.modules.enrich import write_enrich_reports
        from batho.modules.enrich.community_review import (
            build_community_review_bundle,
        )
        from batho.modules.enrich.gap_report import community_summary_payload

        summary = build_community_review_bundle(
            root, db=db, rows=new_rows, graph=graph
        )
        latest_uuid = db.get_latest_run_id()
        latest_internal = (
            db.get_run_internal_id(latest_uuid) if latest_uuid else None
        )
        arts = (
            db.get_run_artifacts(latest_internal) if latest_internal else None
        ) or {}
        if latest_internal is not None:
            # The persisted community_review_json still carries the pre-apply
            # bundle hash/candidate counts — merge the fresh summary back so
            # the run artifact stops disagreeing with the on-disk bundle.
            # Column-merge semantics preserve every other artifact key.
            db.finalize_run_artifacts(
                latest_internal, {"community_review": summary}
            )
        profile = arts.get("enrich_profile")
        if profile:
            # Community rows are decision-derived, not graph-derived — the
            # rest of the profile is unchanged, so refresh just this key.
            profile = {
                **profile,
                "communities": community_summary_payload(new_rows),
            }
        refinement_score = None
        try:
            from batho.core.config.loader import get_config_for_root
            from batho.modules.enrich.scoring import build_val_bpb

            refinement_score = build_val_bpb(
                profile,
                arts.get("enrich_score"),
                summary,
                get_config_for_root(root).get("refinement_loop"),
            )
        except Exception as exc:
            LOGGER.warning("refinement_score_failed", error=str(exc))
        write_enrich_reports(
            root,
            profile=profile,
            score=arts.get("enrich_score"),
            community_review=summary,
            context_overview=arts.get("context_overview"),
            plugin_report=arts.get("plugin_report"),
            refinement_score=refinement_score,
        )
    except Exception as exc:
        LOGGER.warning("communities_apply_review_refresh_failed", error=str(exc))
        review_refresh_failed = True

    return {
        "status": "applied",
        "stats": stats,
        "rows": len(new_rows),
        "review_refresh_failed": review_refresh_failed,
        "fragments_merged": fragments_merged,
    }


def _fragment_counts(
    fragment_docs: list[tuple[str, dict[str, Any]]],
    entry_sources: dict[tuple[str, int], str],
) -> dict[str, int]:
    """Per-fragment entry counts as merged (task-25 F3 dry-run report).

    Keys follow the sorted fragment order; a fragment that contributed no
    entries reports 0."""
    counts = {name: 0 for name, _ in fragment_docs}
    for src in entry_sources.values():
        if src in counts:
            counts[src] += 1
    return counts


def _archive_applied_fragments(root) -> None:
    """Archive consumed fragments after a successful live apply — best-
    effort isolation: an archive failure is a logged warning, never a run
    failure (the apply itself already succeeded)."""
    try:
        from batho.modules.agent_layer.decision_fragments import archive_fragments

        archive_fragments(root)
    except Exception as exc:
        LOGGER.warning("fragments_archive_failed", error=str(exc))
