"""ARCH-DEP-005 regression: public manifest discovery and explicit config/walk.

Pins the public ManifestParser.find_manifests / detect_workspace_manifests
APIs, removal of cross-module private helper calls, explicit workspace-config
threading with logged fallback failure, and cache reuse for metadata rows.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import structlog.testing

from batho.modules.dependency.indexer import build_workspace_manifest_rows
from batho.modules.dependency.manifest_parser import ManifestParser
from batho.modules.dependency.resolution_cache import ResolutionCache


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _pyproject(name: str) -> str:
    return f'[project]\nname = "{name}"\nversion = "1.0.0"\n'


def test_arch_dep_005_public_find_manifests_api(tmp_path: Path, monkeypatch: Any) -> None:
    _write(tmp_path / "pyproject.toml", _pyproject("root"))
    _write(tmp_path / "a" / "pyproject.toml", _pyproject("a"))
    _write(tmp_path / "b" / "pyproject.toml", _pyproject("b"))
    _write(tmp_path / "a" / "nested" / "pyproject.toml", _pyproject("nested"))

    assert not hasattr(ManifestParser, "_find_manifests")
    found = ManifestParser.find_manifests(tmp_path, "pyproject.toml")
    assert [p.relative_to(tmp_path).as_posix() for p in found] == [
        "pyproject.toml",
        "a/pyproject.toml",
        "b/pyproject.toml",
        "a/nested/pyproject.toml",
    ]

    monkeypatch.setattr(
        "batho.core.config.get_config_cached",
        lambda: {"workspace": {"manifest_dirs": {"deny": ["a"]}}},
    )
    explicit = ManifestParser(
        workspace_config={"manifest_dirs": {"deny": ["b"]}}
    )
    found_explicit = explicit.find_manifests(
        tmp_path, "pyproject.toml", config={"manifest_dirs": {"deny": ["b"]}}
    )
    assert [p.relative_to(tmp_path).as_posix() for p in found_explicit] == [
        "pyproject.toml",
        "a/pyproject.toml",
        "a/nested/pyproject.toml",
    ]
    # Constructor config is honored by parse_manifests without touching global.
    _write(tmp_path / "b" / "package.json", '{"name": "b", "dependencies": {"x": "1"}}')
    deps = explicit.parse_manifests(tmp_path)
    assert not any(Path(d.source_file).parent.name == "b" and d.source_file.endswith("package.json") for d in deps)


def test_arch_dep_005_workspace_metadata_walk_reuses_cache(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _write(tmp_path / "pyproject.toml", _pyproject("root"))
    _write(tmp_path / "sub" / "package.json", '{"name": "sub", "version": "2.0.0"}')

    cache = ResolutionCache(tmp_path / ".cache")
    puts: list[str] = []
    orig_put = cache.put_project_metadata

    def _counting_put(manifest_path: str, manifest_hash: str, metadata: dict) -> None:
        puts.append(manifest_path)
        orig_put(manifest_path, manifest_hash, metadata)

    gets: list[str] = []
    orig_get = cache.get_project_metadata

    def _counting_get(manifest_path: str, manifest_hash: str):
        gets.append(manifest_path)
        return orig_get(manifest_path, manifest_hash)

    monkeypatch.setattr(cache, "put_project_metadata", _counting_put)
    monkeypatch.setattr(cache, "get_project_metadata", _counting_get)
    manifests = ManifestParser.detect_workspace_manifests(
        tmp_path, cache=cache, config={}
    )
    assert [path.relative_to(tmp_path).as_posix() for path, _meta in manifests] == [
        "pyproject.toml",
        "sub/package.json",
    ]
    warm_puts = len(puts)
    assert warm_puts == len(manifests)

    rows = build_workspace_manifest_rows(tmp_path, deps=[], cache=cache, config={})
    assert len(puts) == warm_puts
    assert len(gets) > warm_puts
    assert [(r["name"], r["kind"]) for r in rows] == [
        ("root", "primary"),
        ("sub", "subproject"),
    ]

    rows_denied = build_workspace_manifest_rows(
        tmp_path,
        deps=[],
        cache=cache,
        config={"manifest_dirs": {"deny": ["sub"]}},
    )
    assert [r["name"] for r in rows_denied] == ["root"]


def test_arch_dep_005_workspace_config_failure_logged(
    tmp_path: Path, monkeypatch: Any
) -> None:
    def _explode() -> Any:
        raise RuntimeError("config loader unavailable")

    monkeypatch.setattr("batho.core.config.get_config_cached", _explode)
    with structlog.testing.capture_logs() as logs:
        assert ManifestParser().detect_project_metadata(tmp_path) is None
    assert any(
        entry.get("event") == "workspace_config_read_failed" for entry in logs
    ), logs
