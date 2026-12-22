"""tests/support/dependency_helpers.py — shared dependency test helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def make_indexer(root: Path, cfg: dict | None = None) -> Any:
    """Construct a DependencyIndexer with an empty scope manager."""
    from batho.modules.dependency.indexer import DependencyIndexer
    from batho.modules.extraction.scope_manager import ScopeManager

    return DependencyIndexer(root, ScopeManager(), cfg=cfg or {})
