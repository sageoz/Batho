"""ARCH-CLI-004: gc leaf subcommands must inherit --root/--verbose."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho_cli import _build_parser


@pytest.mark.parametrize(
    "argv,command",
    [
        (["gc", "run", "--root", "/tmp/gc-root", "--verbose", "run-uuid"], "run"),
        (
            ["gc", "runs", "--older-than", "7", "--root", "/tmp/gc-root", "--verbose"],
            "runs",
        ),
        (["gc", "vacuum", "--root", "/tmp/gc-root", "--verbose"], "vacuum"),
        (["gc", "orphans", "--root", "/tmp/gc-root", "--verbose"], "orphans"),
        (["gc", "status", "--root", "/tmp/gc-root", "--verbose"], "status"),
    ],
)
def test_leaf_commands_accept_root_and_verbose(argv, command) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    assert args.gc_command == command
    assert args.root == Path("/tmp/gc-root")
    assert args.verbose is True


def test_prefix_form_still_parses() -> None:
    parser = _build_parser()
    args = parser.parse_args(
        ["gc", "--root", "/tmp/prefix", "runs", "--older-than", "7"]
    )
    assert args.root == Path("/tmp/prefix")
    assert args.gc_command == "runs"
    assert args.older_than == 7


def test_handler_receives_leaf_root(monkeypatch) -> None:
    import batho.orchestrator.gc as gc_mod
    from batho.cli.gc import cmd_gc

    captured = {}

    def _fake_run_gc(options):
        captured["options"] = options
        return {"success": True, "message": "ok"}

    monkeypatch.setattr(gc_mod, "run_gc", _fake_run_gc)
    parser = _build_parser()
    args = parser.parse_args(
        ["gc", "run", "--root", "/tmp/leaf-root", "--verbose", "r1"]
    )
    assert cmd_gc(args) == 0
    assert captured["options"].root == Path("/tmp/leaf-root")
    assert captured["options"].verbose is True
    assert captured["options"].run_uuid == "r1"
