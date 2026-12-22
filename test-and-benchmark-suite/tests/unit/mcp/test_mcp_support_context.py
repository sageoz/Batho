"""Behavioral coverage for batho.mcp._support.context resolution helpers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from batho.mcp._support import context as support_context
from batho.mcp.registry import RepoRegistry


def _registry(tmp_path: Path) -> RepoRegistry:
    return RepoRegistry(config_path=tmp_path / "repos.json")


def _artifact_repo(tmp_path: Path, name: str = "repo") -> Path:
    root = tmp_path / name
    artifact = root / ".batho" / "artifact"
    artifact.mkdir(parents=True)
    (artifact / "meta.json").write_text(json.dumps({"generation": 1}), encoding="utf-8")
    return root


def test_resolve_repo_target_explicit_and_unknown(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    root = _artifact_repo(tmp_path)
    registry.add("sample", str(root))

    name, via = support_context.resolve_repo_target("sample", registry, None)
    assert (name, via) == ("sample", "explicit")

    with pytest.raises(ValueError, match="not registered"):
        support_context.resolve_repo_target("missing", registry, None)

    with pytest.raises(ValueError, match="No repo specified"):
        support_context.resolve_repo_target(None, None, None)


def test_resolve_repo_target_root_fallback_and_ladder_error(tmp_path: Path) -> None:
    root = _artifact_repo(tmp_path)
    name, via = support_context.resolve_repo_target(None, None, str(root))
    assert via == "root_fallback"
    assert Path(name) == root.resolve()

    registry = _registry(tmp_path)
    registry.add("noart", str(tmp_path / "noart"))
    with pytest.raises(ValueError, match="Repo resolution failed"):
        support_context.resolve_repo_target(None, registry, None)

    name2, via2 = support_context.resolve_repo_target(
        None, registry, str(root)
    )
    assert via2 == "root_fallback"


def test_resolve_root_and_lifecycle_targets(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    root = _artifact_repo(tmp_path)
    registry.add("sample", str(root))

    resolved_root = support_context.resolve_root_path("sample", None, registry)
    assert Path(resolved_root) == root.resolve()

    root_path, repo_name, via = support_context.resolve_lifecycle_target(
        "sample", None, registry
    )
    assert Path(root_path) == root.resolve()
    assert repo_name == "sample"
    assert via == "explicit"

    root_path2, repo_name2, via2 = support_context.resolve_lifecycle_target(
        None, str(root), None
    )
    assert Path(root_path2) == root.resolve()
    assert via2 == "root_fallback"
    assert repo_name2


def test_check_artifact_helpers(tmp_path: Path) -> None:
    root = _artifact_repo(tmp_path)
    missing = tmp_path / "missing"
    missing.mkdir()

    assert support_context.check_artifact(str(root)) is None
    assert "No Batho artifact found" in (support_context.check_artifact(str(missing)) or "")

    registry = _registry(tmp_path)
    registry.add("sample", str(root))
    registry.add("noart", str(missing))
    entry = registry.get("sample")
    assert entry is not None
    assert support_context.check_artifact_for_repo(entry) is None

    bad_entry = registry.get("noart")
    assert bad_entry is not None
    assert "No Batho artifact found" in (
        support_context.check_artifact_for_repo(bad_entry) or ""
    )

    assert support_context.artifact_error_for_resolution("sample", entry) is None
    assert support_context.artifact_error_for_resolution("noart", bad_entry) is not None
    assert (
        support_context.artifact_error_for_resolution(str(root), None) is None
    )
    assert (
        support_context.artifact_error_for_resolution(str(missing), None) is not None
    )

    assert support_context.artifact_preflight_error("sample", entry) is None
    assert support_context.artifact_preflight_error("noart", bad_entry) is not None
    assert support_context.artifact_preflight_error(str(root), None) is None
    assert support_context.artifact_preflight_error(str(missing), None) is not None


def test_canonicalize_file_scope_value() -> None:
    norm, err = support_context.canonicalize_file_scope_value("pkg/seed.py")
    assert err is None and norm == "pkg/seed.py"

    norm, err = support_context.canonicalize_file_scope_value("../escape.py")
    assert norm is None and err is not None

    norm, err = support_context.canonicalize_file_scope_value("")
    assert norm is None and err is not None


def test_reader_pool_invalidate_and_fallback_context(tmp_path: Path) -> None:
    root = _artifact_repo(tmp_path)
    pool = support_context.ReaderPool()
    reader = pool.get_by_root(str(root))
    assert reader is not None
    assert pool.get_by_root(str(root)) is reader
    pool.invalidate(str(root))
    assert pool.get_by_root(str(root)) is not None
    pool.close_all() if hasattr(pool, "close_all") else None

    support_context.invalidate_reader_pool("nonexistent", None)
    support_context.invalidate_reader_pool("nonexistent", str(root))

    class _Ctx:
        registry = None
        default_root = None
        session_service = None
        session_bindings = None
        sessions_config = None
        limits = None
        profile = "harness"
        app = None

    ctx = _Ctx()
    ctx.default_root = str(root)
    resolved = support_context.resolve_repo_for_ctx(None, ctx)
    assert resolved[0]
    # second call uses the bound app_context
    resolved2 = support_context.resolve_repo_for_ctx(None, ctx)
    assert resolved2[0] == resolved[0]

    assert support_context.app_context_for(object()) is None
