"""batho/modules/dependency/__init__.py — Dependency indexing public facade."""

from __future__ import annotations

from . import indexer as _indexer
from . import manifest_parser as _manifest_parser

DependencyIndexer = _indexer.DependencyIndexer
DependencySpec = _manifest_parser.DependencySpec
ManifestParser = _manifest_parser.ManifestParser
build_dependency_index = _indexer.build_dependency_index
build_workspace_manifest_rows = _indexer.build_workspace_manifest_rows

__all__ = [
    "DependencyIndexer",
    "DependencySpec",
    "ManifestParser",
    "build_dependency_index",
    "build_workspace_manifest_rows",
]
