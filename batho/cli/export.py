"""CLI subcommand: batho export

Thin argparse wrapper around batho.orchestrator.export.run_export().
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from batho.cli._utils import create_base_parser


def register_export_parser(subparsers: argparse._SubParsersAction) -> None:
    """Register the `export` subcommand on the given subparsers action."""
    parser = subparsers.add_parser(
        "export",
        parents=[create_base_parser()],
        help="Export a zipped Pack artifact (artifact_<dir>.batho) from a .batho database.",
        description=(
            "Export the latest BSG artifact from a .batho database into a "
            "transportable ZIP (artifact_<dir>.batho). Use --json to export "
            "one of several JSON views instead."
        ),
    )
    parser.add_argument(
        "--view",
        type=str,
        default="storage",
        choices=[
            "storage",
            "agent",
            "overview",
            "files",
            "symbols",
            "dependencies",
            "delta",
            "rel",
            "attempts",
        ],
        help=(
            "JSON view to export: "
            "storage (full fidelity), "
            "agent (LLM-optimized), "
            "overview (high-level stats), "
            "files (file-centric), "
            "symbols (flat symbol index), "
            "dependencies (dependency graph), "
            "delta (diff vs baseline), "
            "rel (relationships only), "
            "attempts (refinement-ledger journal attempts). "
            "Default: storage"
        ),
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        metavar="PATH",
        help="Output file path (default: root/artifact_<dir>.batho; --json mode default: root/batho_export.json)",
    )
    parser.add_argument(
        "--index-id",
        type=str,
        default=None,
        dest="index_id",
        metavar="ID",
        help="Specific index run ID to export (default: latest completed run)",
    )
    parser.add_argument(
        "--filter",
        type=str,
        default=None,
        dest="filter_pattern",
        metavar="GLOB",
        help="Glob pattern to filter files (e.g. 'src/**/*.py')",
    )
    parser.add_argument(
        "--format",
        type=str,
        default="json",
        choices=["json", "pretty"],
        dest="output_format",
        help="Output format: json (compact) or pretty (indented). Default: json",
    )
    parser.add_argument(
        "--category",
        type=str,
        default="all",
        choices=["source", "test", "doc", "config", "infra", "all"],
        help="Filter by BSG category. Default: all",
    )

    parser.add_argument(
        "--token-budget",
        type=int,
        default=None,
        dest="token_budget",
        metavar="N",
        help="Maximum token budget for the agent view (no limit by default)",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        dest="baseline_path",
        metavar="PATH",
        help="Path to a previous export JSON for the delta view",
    )
    parser.add_argument(
        "--rel",
        action="store_true",
        default=False,
        dest="include_relationships",
        help="Include relationship blob in the export output",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        dest="json_mode",
        help=(
            "Export JSON view instead of the default Pack artifact. "
            "Use --view, --format, --filter, --category to control the JSON output."
        ),
    )
    parser.set_defaults(func=cmd_export)


def cmd_export(args: argparse.Namespace) -> int:
    """Execute the export command."""
    from batho.orchestrator.export import ExportOptions, run_export

    options = ExportOptions(
        root=args.root,
        view=args.view,
        output=args.output,
        format=args.output_format,
        filter_pattern=args.filter_pattern,
        category=args.category,
        index_id=args.index_id,
        token_budget=args.token_budget,
        baseline_path=args.baseline_path,
        include_relationships=args.include_relationships,
        pack=not args.json_mode,
    )

    result = run_export(options)

    if not result.success:
        for err in result.errors:
            print(f"error: {err}", file=sys.stderr)
        return 1

    # Print summary to stderr
    if not args.json_mode:
        print(f"Packed → {result.output_path}", file=sys.stderr)
        return 0

    summary_parts = [
        f"{result.file_count} files",
        f"{result.entity_count} entities",
    ]
    if result.output_path:
        summary_parts.append(f"→ {result.output_path}")
    print(
        f"Exported [{args.view}]: " + ", ".join(summary_parts),
        file=sys.stderr,
    )
    return 0
