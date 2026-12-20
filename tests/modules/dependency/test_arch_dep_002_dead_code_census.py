"""ARCH-DEP-002 regression: dead-in-production code removed from dependency unit.

Pins deletion of the manifest-staleness cache subsystem, superseded venv
finder, orphaned regex constants, duplicated constant, test-only APIs, dead
stats fields, and unused imports.
"""

from __future__ import annotations

import ast
from pathlib import Path

from batho.modules.dependency import indexer as indexer_mod
from batho.modules.dependency import manifest_parser as mp
from batho.modules.dependency import introspector as introspector_mod
from batho.modules.dependency import popular_packages as popular_mod
from batho.modules.dependency import stdlib_tables as stdlib_mod
from batho.modules.dependency.indexer import DependencyIndexStats, DependencyIndexer
from batho.modules.dependency.resolution_cache import ResolutionCache

_DEPENDENCY_DIR = Path(mp.__file__).resolve().parent


def test_arch_dep_002_staleness_subsystem_removed(tmp_path: Path) -> None:
    cache = ResolutionCache(tmp_path)
    assert not hasattr(cache, "is_manifest_stale")
    assert not hasattr(cache, "mark_manifest_indexed")
    assert not hasattr(cache, "_manifest_index")
    assert not hasattr(cache, "_load_index")
    assert not hasattr(cache, "_save_index")
    assert not hasattr(cache, "index_file")
    assert not hasattr(ResolutionCache, "is_manifest_stale")
    assert not hasattr(ResolutionCache, "mark_manifest_indexed")
    assert not (tmp_path / "dep_manifests.idx").exists()


def test_arch_dep_002_orphaned_finders_constants_and_imports_removed() -> None:
    assert not hasattr(DependencyIndexer, "_find_venv")
    assert not hasattr(mp, "GO_MOD_MODULE_PATTERN")
    assert not hasattr(mp, "GO_MOD_VERSION_PATTERN")
    assert not hasattr(mp.ManifestParser, "_KOTLIN_PLUGIN_PATTERN")
    assert "Cargo.lock" not in mp.ManifestParser._SKIP_DIRS

    source = (_DEPENDENCY_DIR / "manifest_parser.py").read_text(encoding="utf-8")
    assert source.count("_TEST_GROUP_NAMES = ") == 1

    tree = ast.parse(
        (_DEPENDENCY_DIR / "introspector.py").read_text(encoding="utf-8")
    )
    imported: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imported.add(alias.name)
    for dead in ("functools", "inspect", "importlib", "Optional", "Any"):
        assert dead not in imported, f"introspector still imports {dead}"


def test_arch_dep_002_test_only_apis_and_write_only_stats_removed(tmp_path: Path) -> None:
    assert not hasattr(popular_mod.PopularPackagesDB, "get_packages")
    assert not hasattr(popular_mod.PopularPackagesDB, "get_symbol_indexing_strategy")
    assert not hasattr(popular_mod.PopularPackagesDB, "get_language_config")
    assert not hasattr(stdlib_mod.StdlibSymbolTable, "is_stdlib_module")
    assert not hasattr(stdlib_mod.StdlibSymbolTable, "get_languages")

    fields = DependencyIndexStats.__dataclass_fields__
    for dead_field in ("stdlib_modules_indexed", "duration_ms", "errors"):
        assert dead_field not in fields

    indexer_source = (_DEPENDENCY_DIR / "indexer.py").read_text(encoding="utf-8")
    assert "ManifestParser._metadata_candidates" not in indexer_source
    assert "ManifestParser._parse_metadata_for" not in indexer_source
