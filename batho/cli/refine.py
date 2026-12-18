"""batho refine — supervised refinement trial (val_bpb spec EX-*/WF-*).

One trial per invocation: the supervisor owns evaluation, scoring,
publication, budgets, and the ledger; the proposing agent reads the
emitted work item, writes ONE plugin YAML into `.batho/agent/plugins/`,
and re-runs `batho refine`. Loop-level state (budget, stall streak) lives
in the journal, so the skill is the loop — portable to any coding agent.
Default mode is shadow: candidates are evaluated on an isolated artifact
generation and the live artifact is never mutated; `--mode apply` requires
`refinement_loop.unattended_enabled` (CF-3).
"""

from __future__ import annotations

import argparse
import json

from batho.cli._utils import create_base_parser

# Typed outcomes and their exit codes: continue-worthy outcomes exit 0,
# terminal stops exit 0 as well (they are SUCCESSFUL loop states, not
# errors — the skill reads the outcome, not the exit code); only real
# failures (crashed / refused) exit non-zero.
_CONTINUE_OUTCOMES = frozenset(
    {"accepted", "rejected", "no_proposal", "stalled", "budget_exhausted"}
)


def register_refine_parser(subparsers: argparse._SubParsersAction) -> None:
    """Register `batho refine`."""
    parser = subparsers.add_parser(
        "refine",
        parents=[create_base_parser()],
        help=(
            "Supervised refinement trial — evaluate one candidate plugin "
            "proposal against the frozen val_bpb evaluator (shadow by default)"
        ),
        description=(
            "One supervised trial per invocation: budget gate (journal-"
            "derived) → baseline eval → candidate detection (plugin-dir "
            "hash diff vs the last attempt) → isolated-generation "
            "evaluation → acceptance predicate → decision + one journal "
            "attempt record. The calling agent is the loop: run one trial "
            "per proposal and read the typed outcome (accepted / rejected "
            "/ no_proposal / stalled / budget_exhausted / crashed)."
        ),
    )
    parser.add_argument(
        "--mode",
        choices=["shadow", "apply"],
        default=None,
        help="Trial mode (default: refinement_loop.mode, itself shadow). "
        "'apply' publishes accepted candidates and requires "
        "refinement_loop.unattended_enabled.",
    )
    parser.add_argument(
        "--budget-minutes",
        type=float,
        default=None,
        help="Wall-clock budget override for this trial's gate "
        "(default: refinement_loop.budget_minutes=45, cumulative over the "
        "journal). Raising the config value is the durable reset.",
    )
    parser.add_argument(
        "--keep-scratch",
        action="store_true",
        help="Keep the scratch evaluation generation for debugging.",
    )
    parser.add_argument("--json", action="store_true", dest="json_output")
    parser.set_defaults(func=_cmd_refine)


def _cmd_refine(args: argparse.Namespace) -> int:
    from batho.orchestrator.refine_loop import (
        RefineLoopOptions,
        run_refine_trial,
    )

    options = RefineLoopOptions(
        root=args.root,
        mode=args.mode,
        budget_minutes=args.budget_minutes,
        keep_scratch=args.keep_scratch,
        json_output=args.json_output,
    )
    result = run_refine_trial(options)
    if args.json_output:
        print(
            json.dumps(
                {
                    "success": result.success,
                    "outcome": result.outcome,
                    "attempt_id": result.attempt_id,
                    "val_bpb_before": result.val_bpb_before,
                    "val_bpb_after": result.val_bpb_after,
                    "reason": result.reason,
                    "message": result.message,
                    "details": result.details,
                },
                indent=2,
                default=str,
            )
        )
    else:
        print(result.message)
        if result.details:
            print(f"  details: {result.details}")
    if not result.success:
        return 1
    return 0 if result.outcome in _CONTINUE_OUTCOMES else 1
