"""Shared CLI utilities for batho CLI commands."""

from __future__ import annotations

import argparse
from pathlib import Path


class _JsonFlagAction(argparse.Action):
    """Store ``--json`` on both attribute names used across CLI commands."""

    def __call__(self, parser, namespace, values, option_string=None) -> None:
        setattr(namespace, "json", True)
        setattr(namespace, "json_output", True)


def add_json_flag(
    parser: argparse.ArgumentParser,
    *,
    help: str = "Emit machine-readable JSON result",
) -> None:
    """Add the shared ``--json`` flag, setting ``json`` and ``json_output``."""
    parser.set_defaults(json=False, json_output=False)
    parser.add_argument(
        "--json",
        action=_JsonFlagAction,
        nargs=0,
        dest="json_output",
        help=help,
    )


def add_dry_run_flag(
    parser: argparse.ArgumentParser,
    *,
    help: str = "Report the delta without writing changes",
) -> None:
    """Add the shared ``--dry-run`` flag."""
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help=help,
    )


def create_base_parser(*, suppress_defaults: bool = False) -> argparse.ArgumentParser:
    """Create base parser with common arguments shared across all commands.

    Returns an ArgumentParser with --root and --verbose arguments.
    Use as parents=[create_base_parser()] when creating subcommand parsers.
    ``suppress_defaults=True`` is for leaves under a command group that already
    carries the base parser: an omitted leaf flag then leaves the group's value
    intact instead of overwriting it with the leaf default.
    """
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument(
        "--root",
        type=Path,
        default=argparse.SUPPRESS if suppress_defaults else Path("."),
        help="Repository root directory (default: current directory)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        default=argparse.SUPPRESS if suppress_defaults else False,
        help="Enable verbose debug logging",
    )
    return parser


