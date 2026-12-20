"""batho communities — community inspection + agent-driven refinement.

`communities list` renders the hierarchy with labels; `communities apply`
is the only writer of refinements — validated labels/merges/splits from a
`decisions.json` file authored by an agent against the exported review
bundle (`.batho/review/`). All reads are deterministic; no machine-driven
LLM pass exists — the agent IS the labeler.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

import structlog

LOGGER = structlog.get_logger("cli.communities")


def register_communities_parser(subparsers: argparse._SubParsersAction) -> None:
    """Register `batho communities` and its subcommands."""
    cmd = subparsers.add_parser(
        "communities",
        help="Community commands (list, apply)",
        description="Post-build community operations on the existing artifact.",
    )
    sub = cmd.add_subparsers(
        dest="communities_command", required=True, metavar="command"
    )

    from batho.cli._utils import create_base_parser

    p_list = sub.add_parser(
        "list",
        parents=[create_base_parser()],
        help="List communities with hierarchy + labels",
    )
    p_list.add_argument(
        "--tree", action="store_true",
        help="Render the parent/level hierarchy as an indented tree.",
    )
    p_list.add_argument(
        "--top", type=int, default=30, help="Max rows (default 30).",
    )
    p_list.add_argument("--json", action="store_true", dest="json_output")

    p_apply = sub.add_parser(
        "apply",
        parents=[create_base_parser()],
        help="Apply agent decisions (the ONLY writer of community refinements)",
        description=(
            "Level-2: validate decisions.json "
            "(schema batho.community_decisions.v2 — v1 accepted legacy), "
            "then apply labels/merges/splits full-atomically. Idempotent: "
            "re-applying an already-applied file is a no-op. Stale decisions "
            "(bundle hash mismatch) are rejected."
        ),
    )
    p_apply.add_argument(
        "decisions", nargs="?", default=None,
        help="Path to decisions.json (default: .batho/agent/decisions/decisions.json).",
    )
    p_apply.add_argument(
        "--dry-run", action="store_true",
        help="Validate and preview the diff; no writes.",
    )
    p_apply.add_argument(
        "--source", default="cli",
        help="Harness tag for label_source (e.g. claude-code, cursor, devin).",
    )
    p_apply.add_argument(
        "--model", default="",
        help="Model tag for label_model (free form).",
    )
    p_apply.add_argument("--json", action="store_true", dest="json_output")

    cmd.set_defaults(func=cmd_communities)


def cmd_communities(args: argparse.Namespace) -> int:
    from pathlib import Path

    from batho.core.config.loader import set_active_root

    root = Path(args.root).resolve()
    set_active_root(root)
    if args.communities_command == "list":
        return _cmd_list(args, root)
    if args.communities_command == "apply":
        return _cmd_apply(args, root)
    print(f"error: unknown communities command {args.communities_command!r}", file=sys.stderr)
    return 2


def _cmd_list(args: argparse.Namespace, root) -> int:
    """List communities — optional indented hierarchy view."""
    from batho.modules.storage.arrow_bundle.bundle import BathoBundle
    from batho.mcp.community_summaries import load_communities

    db = BathoBundle(root)
    rows = load_communities(db.artifact_dir)
    if not rows:
        print("no communities.ipc — run `batho build` first.")
        return 0

    # Absorbed rows are tombstones (members live in their absorber's
    # subtree) — rendering them as live children double-counts.
    absorbed = [r for r in rows if r.get("absorbed_into") is not None]
    rows = [r for r in rows if r.get("absorbed_into") is None]
    if absorbed and not args.json_output:
        print(f"({len(absorbed)} absorbed rows hidden — see absorbed_into)")

    def _disp(r):
        return r.get("llm_label") or r.get("heuristic_label") or r.get("name") or "?"

    if args.json_output:
        # Stable summary-object shape: hidden_absorbed is the machine-
        # readable count of tombstones excluded from rows (0 when none),
        # so consumers can distinguish "no absorbed rows" from "absorbed
        # rows hidden" (finding 1b3c54093451).
        print(json.dumps(
            {"rows": rows, "hidden_absorbed": len(absorbed)},
            indent=2, default=str,
        ))
        return 0

    if args.tree:
        children: dict = {}
        roots = []
        for r in rows:
            pid = r.get("parent_id")
            if pid is None:
                roots.append(r)
            else:
                children.setdefault(pid, []).append(r)
        # Live rows whose parent chain never reaches a root (parent hidden
        # as an absorbed tombstone, dangling, or cyclic) are invisible to
        # the walk below — count them so the hidden-rows note cannot
        # understate what disappeared (finding b3967949fa4b).
        reachable: set = set()
        stack = [r.get("community_id") for r in roots]
        while stack:
            cid = stack.pop()
            if cid in reachable:
                continue
            reachable.add(cid)
            stack.extend(c.get("community_id") for c in children.get(cid, []))
        orphans = sum(1 for r in rows if r.get("community_id") not in reachable)
        if orphans:
            print(f"({orphans} live rows unreachable from any root — parent "
                  "chain passes through a hidden or dangling row)")
        roots.sort(key=lambda r: (-(r.get("entity_count") or 0), r.get("community_id", 0)))
        printed = [0]

        def _emit(r, indent):
            if printed[0] >= args.top:
                return
            print(f"{'  ' * indent}#{r.get('community_id')} {_disp(r)} "
                  f"({r.get('entity_count', 0)} entities, level {r.get('level') or 0})")
            printed[0] += 1
            for c in sorted(children.get(r.get("community_id"), []),
                            key=lambda x: (-(x.get("entity_count") or 0), x.get("community_id", 0))):
                _emit(c, indent + 1)

        for r in roots:
            _emit(r, 0)
        return 0

    rows_sorted = sorted(rows, key=lambda r: (-(r.get("entity_count") or 0), r.get("community_id", 0)))
    for r in rows_sorted[: args.top]:
        pid = r.get("parent_id")
        src = r.get("label_source") or "-"
        print(f"#{r.get('community_id'):<4} L{r.get('level') or 0} {_disp(r):<36} "
              f"{r.get('entity_count', 0):>5} entities  parent={pid if pid is not None else '-':<4} src={src}")
    return 0


def _load_rows_and_graph(root):
    """Shared read-only loader for apply — rows + graph (no storage blobs).

    The review bundle builder lives in
    `batho.modules.enrich.community_review` and regenerates
    `.batho/review/` automatically at build/patch.
    """
    from batho.modules.storage.arrow_bundle.bundle import BathoBundle
    from batho.mcp.community_summaries import load_communities
    from batho.orchestrator.plugins_apply import _load_graph_from_artifact

    db = BathoBundle(root)
    rows = load_communities(db.artifact_dir)
    if not rows:
        return None, None, None
    run_uuid = db.get_latest_run_id()
    internal = db.get_run_internal_id(run_uuid) if run_uuid else None
    graph = None
    if internal is not None:
        # Read-only consumer: cards/labels never need raw_content blobs.
        graph, _views, _tracking, _eid_map = _load_graph_from_artifact(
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


def run_communities_apply(
    root,
    decisions_path=None,
    dry_run: bool = False,
    source: str | None = "cli",
    model: str | None = "",
) -> dict:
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
    from batho.modules.storage.arrow_bundle.writer import write_simple_ipc

    # Spec-03 §9: `.batho/agent/{decisions,plugins}/` exists after any
    # apply — best-effort, never fails the run (mirrors the orchestrators).
    from batho.orchestrator.build import _ensure_agent_layout_best_effort

    _ensure_agent_layout_best_effort(root)

    if decisions_path:
        dp = Path(decisions_path).resolve()
    else:
        # Spec-03 B5: the agent layer is the canonical home — an apply with
        # no path reads the artifact-scoped decisions file.
        from batho.modules.agent_layer import decisions_dir

        dp = decisions_dir(root) / "decisions.json"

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

    final_path = db.artifact_dir / "communities.ipc"
    tmp = db.artifact_dir / "communities.apply.tmp.ipc"
    write_simple_ipc(new_rows, COMMUNITIES_SCHEMA, tmp)
    tmp.replace(final_path)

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


def _cmd_apply(args: argparse.Namespace, root) -> int:
    """Level-2 T2.3: deterministic applier — the ONLY writer of refinements."""
    result = run_communities_apply(
        root,
        decisions_path=args.decisions,
        dry_run=args.dry_run,
        source=args.source,
        model=args.model,
    )
    status = result["status"]

    if status == "no_decisions_file":
        print(f"error: decisions file not found: {result['decisions_path']}", file=sys.stderr)
        return 2
    if status == "invalid_decisions":
        print(f"error: {result['error']}", file=sys.stderr)
        return 2
    if status == "no_communities":
        print("no communities.ipc — run `batho build` (with communities enabled) first.")
        return 0
    if status == "rejected":
        if args.json_output:
            print(json.dumps({"applied": 0, "errors": result["errors"]}))
        else:
            print(f"REJECTED — {len(result['errors'])} error(s):")
            for e in result["errors"]:
                print(f"  - {e}")
        return 1

    stats = result.get("stats") or {}
    if status == "noop":
        if args.json_output:
            print(json.dumps({**stats, "writes": 0}))
        else:
            stale = stats.get("stale_skipped") or 0
            if stale:
                # All-stale noop is NOT idempotency — say so (5a086934881e).
                already = stats.get("already_applied") or 0
                print(
                    f"nothing applied — {stale} stale, {already} already "
                    f"applied ({stats['skipped']} entries skipped)."
                )
            else:
                print(
                    f"already applied — no-op "
                    f"({stats['skipped']} entries skipped)."
                )
            _print_outcome_summary(stats)
        return 0

    if status == "dry_run":
        if args.json_output:
            print(json.dumps({**stats, "dry_run": True, "changed_rows": result["changed_rows"]}))
        else:
            print(
                f"dry-run OK — would apply {stats['applied']} entries "
                f"({result['changed_rows']} rows changed, {stats['skipped']} skipped). No writes."
            )
        return 0

    # status == "applied"
    if result.get("review_refresh_failed"):
        print(
            "note: review bundle/report refresh failed — run `batho build` "
            "or `batho patch` to regenerate (bundle is stale until then).",
            file=sys.stderr,
        )
    if args.json_output:
        print(json.dumps({**stats, "writes": 1, "rows": result["rows"]}))
    else:
        print(
            f"applied {stats['applied']} entries ({stats['skipped']} skipped) "
            f"→ {result['rows']} community rows written."
        )
        _print_outcome_summary(stats)
    return 0


def _print_outcome_summary(stats: dict) -> None:
    """Spec-03 B5: per-entry outcome visibility — the user must see partial
    validity (stale entries skipped, not silently dropped)."""
    outcomes = stats.get("entry_outcomes") or []
    if not outcomes:
        return
    stale = [o for o in outcomes if o.get("outcome") == "stale"]
    already = [o for o in outcomes if o.get("outcome") == "already_applied"]
    if already:
        print(f"  {len(already)} entr(ies) already applied (no-op).")
    for o in stale:
        print(
            f"  STALE: {o.get('kind')} #{o.get('index')} skipped "
            f"({o.get('reason', 'unknown')}) — re-read .batho/review/ to re-author."
        )
