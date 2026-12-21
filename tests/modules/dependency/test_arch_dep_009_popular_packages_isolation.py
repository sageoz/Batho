"""ARCH-DEP-009 regression: PopularPackagesDB instances own their configuration."""

from __future__ import annotations

from pathlib import Path

import yaml

from batho.modules.dependency.indexer import DependencyIndexer
from batho.modules.dependency.popular_packages import PopularPackagesDB
from batho.modules.extraction.scope_manager import ScopeManager


def _write_db(path: Path, package: str) -> Path:
    path.write_text(
        yaml.safe_dump(
            {"languages": {"python": {"packages": [{"name": package}]}}}
        ),
        encoding="utf-8",
    )
    return path


def test_arch_dep_009_distinct_db_paths_are_independent(tmp_path: Path) -> None:
    db_a = PopularPackagesDB(_write_db(tmp_path / "a.yaml", "alpha"))
    db_b = PopularPackagesDB(_write_db(tmp_path / "b.yaml", "beta"))
    assert db_a is not db_b
    assert db_a.should_introspect("python", "alpha", full_scan=False)
    assert not db_a.should_introspect("python", "beta", full_scan=False)
    assert db_b.should_introspect("python", "beta", full_scan=False)
    assert not db_b.should_introspect("python", "alpha", full_scan=False)
    assert not hasattr(PopularPackagesDB, "_instance")


def test_arch_dep_009_env_override_applies_per_construction(
    tmp_path: Path, monkeypatch
) -> None:
    override = _write_db(tmp_path / "env.yaml", "gamma")
    monkeypatch.setenv("BATHO_POPULAR_PACKAGES_PATH", str(override))
    db = PopularPackagesDB()
    assert db.db_path == override
    assert db.should_introspect("python", "gamma", full_scan=False)

    other = _write_db(tmp_path / "explicit.yaml", "delta")
    explicit = PopularPackagesDB(other)
    assert explicit.db_path == other
    assert explicit.should_introspect("python", "delta", full_scan=False)
    assert not explicit.should_introspect("python", "gamma", full_scan=False)


def test_arch_dep_009_indexers_use_their_configured_db(tmp_path: Path) -> None:
    path_a = _write_db(tmp_path / "a.yaml", "alpha")
    path_b = _write_db(tmp_path / "b.yaml", "beta")
    indexer_a = DependencyIndexer(
        tmp_path / "root-a",
        ScopeManager(),
        cfg={"introspection": {"popular_packages_db_path": str(path_a)}},
    )
    indexer_b = DependencyIndexer(
        tmp_path / "root-b",
        ScopeManager(),
        cfg={"introspection": {"popular_packages_db_path": str(path_b)}},
    )
    assert indexer_a.popular_db.should_introspect("python", "alpha", False)
    assert not indexer_a.popular_db.should_introspect("python", "beta", False)
    assert indexer_b.popular_db.should_introspect("python", "beta", False)
    assert not indexer_b.popular_db.should_introspect("python", "alpha", False)
    assert indexer_a.popular_db is not indexer_b.popular_db
