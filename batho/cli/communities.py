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

    from batho.cli._utils import add_dry_run_flag, add_json_flag, create_base_parser

    p_list = sub.add_parser(
        "list",
        parents=[create_base_parser()],
        help="List communities with hierarchy + labels",
    )
    p_list.add_argument(
        "--tree",
        action="store_true",
        help="Render the parent/level hierarchy as an indented tree.",
    )
    p_list.add_argument(
        "--top",
        type=int,
        default=30,
        help="Max rows (default 30).",
    )
    add_json_flag(p_list)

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
        "decisions",
        nargs="?",
        default=None,
        help="Path to decisions.json (default: .batho/agent/decisions/decisions.json).",
    )
    add_dry_run_flag(p_apply, help="Validate and preview the diff; no writes.")
    p_apply.add_argument(
        "--source",
        default="cli",
        help="Harness tag for label_source (e.g. claude-code, cursor, devin).",
    )
    p_apply.add_argument(
        "--model",
        default="",
        help="Model tag for label_model (free form).",
    )
    add_json_flag(p_apply)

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
    print(
        f"error: unknown communities command {args.communities_command!r}",
        file=sys.stderr,
    )
    return 2


def _cmd_list(args: argparse.Namespace, root) -> int:
    """List communities — optional indented hierarchy view."""
    from batho.mcp.community_summaries import load_communities
    from batho.modules.storage.arrow_bundle.bundle import BathoBundle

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
        print(
            json.dumps(
                {"rows": rows, "hidden_absorbed": len(absorbed)},
                indent=2,
                default=str,
            )
        )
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
            print(
                f"({orphans} live rows unreachable from any root — parent "
                "chain passes through a hidden or dangling row)"
            )
        roots.sort(
            key=lambda r: (-(r.get("entity_count") or 0), r.get("community_id", 0))
        )
        printed = [0]

        def _emit(r, indent):
            if printed[0] >= args.top:
                return
            print(
                f"{'  ' * indent}#{r.get('community_id')} {_disp(r)} "
                f"({r.get('entity_count', 0)} entities, level {r.get('level') or 0})"
            )
            printed[0] += 1
            for c in sorted(
                children.get(r.get("community_id"), []),
                key=lambda x: (-(x.get("entity_count") or 0), x.get("community_id", 0)),
            ):
                _emit(c, indent + 1)

        for r in roots:
            _emit(r, 0)
        return 0

    rows_sorted = sorted(
        rows, key=lambda r: (-(r.get("entity_count") or 0), r.get("community_id", 0))
    )
    for r in rows_sorted[: args.top]:
        pid = r.get("parent_id")
        src = r.get("label_source") or "-"
        print(
            f"#{r.get('community_id'):<4} L{r.get('level') or 0} {_disp(r):<36} "
            f"{r.get('entity_count', 0):>5} entities  parent={pid if pid is not None else '-':<4} src={src}"
        )
    return 0


def _cmd_apply(args: argparse.Namespace, root) -> int:
    """Level-2 T2.3: deterministic applier — the ONLY writer of refinements."""
    from pathlib import Path

    from batho.orchestrator.communities_apply import (
        CommunitiesApplyOptions,
        run_communities_apply,
    )

    result = run_communities_apply(
        CommunitiesApplyOptions(
            root=Path(root),
            decisions_path=args.decisions,
            dry_run=args.dry_run,
            source=args.source,
            model=args.model,
        )
    )
    status = result.status

    if status == "locked":
        print(f"error: {result.error}", file=sys.stderr)
        return 1
    if status == "no_decisions_file":
        print(
            f"error: decisions file not found: {result.decisions_path}", file=sys.stderr
        )
        return 2
    if status == "invalid_decisions":
        print(f"error: {result.error}", file=sys.stderr)
        return 2
    if status == "no_communities":
        print(
            "no communities.ipc — run `batho build` (with communities enabled) first."
        )
        return 0
    if status == "rejected":
        if args.json_output:
            print(json.dumps({"applied": 0, "errors": result.errors}))
        else:
            print(f"REJECTED — {len(result.errors)} error(s):")
            for e in result.errors:
                print(f"  - {e}")
        return 1

    stats = result.stats or {}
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
                    f"already applied — no-op " f"({stats['skipped']} entries skipped)."
                )
            _print_outcome_summary(stats)
        return 0

    if status == "dry_run":
        if args.json_output:
            print(
                json.dumps(
                    {**stats, "dry_run": True, "changed_rows": result.changed_rows}
                )
            )
        else:
            print(
                f"dry-run OK — would apply {stats['applied']} entries "
                f"({result.changed_rows} rows changed, {stats['skipped']} skipped). No writes."
            )
        return 0

    # status == "applied"
    if result.review_refresh_failed:
        print(
            "note: review bundle/report refresh failed — run `batho build` "
            "or `batho patch` to regenerate (bundle is stale until then).",
            file=sys.stderr,
        )
    if args.json_output:
        print(json.dumps({**stats, "writes": 1, "rows": result.rows}))
    else:
        print(
            f"applied {stats['applied']} entries ({stats['skipped']} skipped) "
            f"→ {result.rows} community rows written."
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
