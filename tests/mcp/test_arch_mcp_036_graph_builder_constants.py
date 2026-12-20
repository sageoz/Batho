"""ARCH-MCP-036: graph_builder abbreviation/arrow maps are module constants."""

from __future__ import annotations

import inspect

from batho.mcp import graph_builder


def test_arch_mcp_036_maps_hoisted_to_module_constants() -> None:
    assert isinstance(graph_builder._TYPE_ABBREV, dict)
    assert isinstance(graph_builder._REL_ARROW, dict)
    assert "mapping = {" not in inspect.getsource(graph_builder._abbrev_type)
    assert "mapping = {" not in inspect.getsource(graph_builder._rel_arrow)


def test_arch_mcp_036_outputs_unchanged() -> None:
    assert graph_builder._abbrev_type("function") == "FUNC"
    assert graph_builder._abbrev_type("unknown_type") == "unknown_"
    assert graph_builder._rel_arrow("calls") == "calls"
    assert graph_builder._rel_arrow("CALLED_BY") == "called by"
    assert graph_builder._rel_arrow("custom_rel") == "custom_rel"
