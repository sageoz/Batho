"""ARCH-SDK-019 regression: remove never-populated PluginContext fields."""

from __future__ import annotations

from pathlib import Path

from batho_plugin import PluginContext


def test_speculative_fields_removed() -> None:
    fields = set(PluginContext.__dataclass_fields__)
    for removed in ("run_id", "config", "imported_names", "file_imports"):
        assert removed not in fields, f"speculative field {removed} still present"
    assert {
        "file_path",
        "root_path",
        "language",
        "source_bytes",
        "tree_root",
        "entities",
        "relationship_buffer",
        "hook_marks",
    } <= fields


def test_context_constructs_without_speculative_fields() -> None:
    ctx = PluginContext(file_path="a.py", root_path=Path("."))
    assert ctx.tree_root is None
    assert ctx.source_bytes is None
    for removed in ("run_id", "config", "imported_names", "file_imports"):
        assert not hasattr(ctx, removed)
