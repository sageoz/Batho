"""ARCH-MCP-035: effective_metadata_options has a single terminal return."""

from __future__ import annotations

import inspect

from batho.mcp.metadata import NodeProjection, effective_metadata_options


def test_arch_mcp_035_effective_metadata_options_single_terminal_return() -> None:
    source = inspect.getsource(effective_metadata_options)
    assert source.count("return include, metadata_keys") == 1


def test_arch_mcp_035_effective_metadata_options_behavior() -> None:
    projection = NodeProjection(("metadata",), ())
    assert effective_metadata_options(projection, False, None) == (True, None)
    assert effective_metadata_options(projection, False, ["a"]) == (True, ["a"])
    keyed = NodeProjection((), ("a",))
    assert effective_metadata_options(keyed, False, None) == (True, ["a"])
    assert effective_metadata_options(None, False, None) == (False, None)
