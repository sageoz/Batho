"""ARCH-CLI-008: CLI help/flag surface consistency."""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from batho_cli import _build_parser


def _subparser(name: str) -> argparse.ArgumentParser:
    parser = _build_parser()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            sub = action.choices.get(name)
            assert sub is not None, f"missing subcommand {name}"
            return sub
    raise AssertionError("parser has no subparsers")


def test_export_help_documents_attempts_view() -> None:
    help_text = _subparser("export").format_help()
    # The choices metavar lists every view, but the help description must
    # explain the attempts view too (it was omitted before).
    assert "refinement" in help_text.lower()
    for view in (
        "storage",
        "agent",
        "overview",
        "files",
        "symbols",
        "dependencies",
        "delta",
        "rel",
        "attempts",
    ):
        assert view in help_text


def test_patch_has_no_noop_graph_backend_flag() -> None:
    help_text = _subparser("patch").format_help()
    assert "--graph-backend" not in help_text
    parser = _build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["patch", "--graph-backend", "arrow"])

    args = parser.parse_args(["patch", "--root", "/tmp/x"])
    assert not hasattr(args, "graph_backend")


def test_doctor_mounted_once_and_exported(monkeypatch, tmp_path) -> None:
    from batho.cli import plugins

    assert "register_doctor_parser" in plugins.__all__
    parser = _build_parser()
    args = parser.parse_args(["doctor", "--root", str(tmp_path)])
    assert args.func is plugins._cmd_doctor

    with pytest.raises(SystemExit):
        parser.parse_args(["plugins", "doctor"])

    monkeypatch.setattr(plugins, "_cmd_doctor", lambda a: 0)
    # Top-level doctor remains dispatchable.
    parsed = parser.parse_args(["doctor", "--root", str(tmp_path)])
    assert parsed.func(parsed) == 0
