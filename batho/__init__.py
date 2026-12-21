"""Batho Core — code analysis and indexing library.

This package provides the core functionality for analyzing code repositories,
building dependency graphs, and generating contextual information for LLMs.
"""

from __future__ import annotations

import importlib
from typing import Any

__version__ = "2.0.1"

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "get_config_cached": ("batho.core.config", "get_config_cached"),
    "reload_config": ("batho.core.config", "reload_config"),
    "BSGMap": ("batho.modules.compression.bsg_map", "BSGMap"),
    "CodeGraphIndexer": ("batho.modules.graph.builder.codegraph", "CodeGraphIndexer"),
    "InMemoryGraph": ("batho.modules.graph.builder.codegraph", "InMemoryGraph"),
    "ArrowGraph": ("batho.modules.graph.builder.arrow_graph", "ArrowGraph"),
    "create_graph": ("batho.modules.graph.builder.factory", "create_graph"),
    "get_logger": ("batho.utils.logging", "get_logger"),
}

__all__ = [
    # Core indexing
    "CodeGraphIndexer",
    "InMemoryGraph",
    "ArrowGraph",
    "create_graph",
    # BSG rendering
    "BSGMap",
    # Config
    "get_config_cached",
    "reload_config",
    # Logging
    "get_logger",
]


def __getattr__(name: str) -> Any:
    target = _LAZY_IMPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(importlib.import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
