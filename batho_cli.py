"""Batho CLI entry point."""

from __future__ import annotations

import argparse
import sys

from batho import __version__
from batho.core.config.loader import get_config_cached
from batho.utils.logging import configure_logging_from_dict


def _build_parser() -> argparse.ArgumentParser:
    """Construct the top-level argument parser with all subcommands."""
    parser = argparse.ArgumentParser(
        prog="batho",
        description="Batho — deterministic code intelligence engine",
    )
    parser.add_argument(
        "--version", action="version", version=f"batho {__version__}"
    )
    subparsers = parser.add_subparsers(dest="command")

    # Register subcommands
    from batho.cli.build import register_build_parser
    from batho.cli.patch import register_patch_parser
    from batho.cli.fix import register_fix_parser
    from batho.cli.export import register_export_parser
    from batho.cli.history import register_history_parser
    from batho.cli.gc import register_gc_parser
    from batho.cli.load import register_load_parser
    from batho.cli.mcp import register_mcp_parser
    from batho.cli.install import register_install_parser
    from batho.cli.plugins import register_doctor_parser, register_plugins_parser
    from batho.cli.communities import register_communities_parser
    from batho.cli.refine import register_refine_parser

    register_build_parser(subparsers)
    register_patch_parser(subparsers)
    register_export_parser(subparsers)
    register_fix_parser(subparsers)
    register_history_parser(subparsers)
    register_gc_parser(subparsers)
    register_load_parser(subparsers)
    register_mcp_parser(subparsers)
    register_install_parser(subparsers)
    register_plugins_parser(subparsers)
    register_doctor_parser(subparsers)
    register_communities_parser(subparsers)
    register_refine_parser(subparsers)

    return parser


def main() -> None:
    """CLI main entry point."""
    import gc
    gc.set_threshold(50000, 50, 50)

    parser = _build_parser()
    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(0)

    # Resolve config from the target --root directory, not the invocation CWD.
    if hasattr(args, "root") and args.root is not None:
        from pathlib import Path
        from batho.core.config import set_active_root
        set_active_root(Path(args.root).resolve())

    configure_logging_from_dict(get_config_cached()["logging"])

    if hasattr(args, "func"):
        exit_code = args.func(args)
        sys.exit(exit_code or 0)
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
