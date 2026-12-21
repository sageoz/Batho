"""ARCH-CLI-007: shared atomic-write helper and argparse flag boilerplate."""

from __future__ import annotations

from batho_cli import _build_parser


def test_arch_cli_007_atomic_write_helpers_are_single_sourced() -> None:
    from batho.install import mcp_config, receipt

    assert not hasattr(mcp_config, "_atomic_text")
    assert not hasattr(receipt, "_atomic_write_json")

    from batho.install._atomic import atomic_write_text

    assert callable(atomic_write_text)


def test_arch_cli_007_json_flag_helper_sets_both_attribute_names() -> None:
    from batho.cli import _utils

    assert callable(getattr(_utils, "add_json_flag", None))
    assert callable(getattr(_utils, "add_dry_run_flag", None))

    parser = _build_parser()
    argv_sets = [
        ["plugins", "validate", "--json"],
        ["plugins", "apply", "--json"],
        ["communities", "list", "--json"],
        ["communities", "apply", "--json"],
        ["history", "--json"],
        ["refine", "--json"],
        ["mcp", "--list-tools", "--json"],
    ]
    for argv in argv_sets:
        args = parser.parse_args(argv)
        assert args.json is True, argv
        assert args.json_output is True, argv

    for argv in ([a for a in s if a != "--json"] for s in argv_sets):
        args = parser.parse_args(argv)
        assert args.json is False, argv
        assert args.json_output is False, argv


def test_arch_cli_007_dry_run_flag_shared_and_behavior_identical() -> None:
    parser = _build_parser()
    for argv in (
        ["plugins", "apply", "--dry-run"],
        ["communities", "apply", "--dry-run"],
    ):
        args = parser.parse_args(argv)
        assert args.dry_run is True, argv

    args = parser.parse_args(["plugins", "apply"])
    assert args.dry_run is False
