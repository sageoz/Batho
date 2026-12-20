"""ARCH-MCP-MERGED-007: dead schema aliases removed from merged modules."""

from __future__ import annotations

from batho.mcp.merged import entity as entity_module
from batho.mcp.merged import file as file_module


def test_arch_mcp_merged_007_schema_aliases_removed() -> None:
    assert not hasattr(entity_module, "ENTITY_OUTPUT_SCHEMA")
    assert not hasattr(file_module, "FILE_OUTPUT_SCHEMA")
    assert hasattr(entity_module, "SCHEMA")
    assert hasattr(file_module, "SCHEMA")
