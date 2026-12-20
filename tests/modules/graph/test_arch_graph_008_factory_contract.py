"""ARCH-GRAPH-008 regression tests: factory boundary enforcement."""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from batho.core.config import ConfigRootNotSetError, get_active_root, set_active_root
from batho.core.config.models import GraphBackendConfig
from batho.modules.graph.builder.codegraph import CodeGraphIndexer
from batho.modules.graph.builder.factory import (
    VALID_BACKENDS,
    resolve_graph_backend,
)


def test_arch_graph_008_invalid_backend_fails_fast() -> None:
    with pytest.raises(ValueError, match="Unknown graph backend"):
        resolve_graph_backend("sqlite", 1, 1)
    with pytest.raises(ValueError, match="Unknown graph backend"):
        resolve_graph_backend("in-memroy", 600, 10**6)


def test_arch_graph_008_auto_and_valid_backends_pass() -> None:
    assert resolve_graph_backend("auto", 1, 1) == "in-memory"
    assert resolve_graph_backend("auto", 600, 1) == "arrow"
    for backend in VALID_BACKENDS:
        assert resolve_graph_backend(backend, 1, 1) == backend


def test_arch_graph_008_threshold_defaults_derive_from_config_model() -> None:
    defaults = GraphBackendConfig()
    params = inspect.signature(resolve_graph_backend).parameters
    assert params["auto_threshold_files"].default == defaults.auto_threshold_files
    assert params["auto_threshold_entities"].default == defaults.auto_threshold_entities


def test_arch_graph_008_build_graph_rejects_invalid_backend(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "main.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    try:
        previous_root = get_active_root()
    except ConfigRootNotSetError:
        previous_root = None
    set_active_root(root)
    indexer = CodeGraphIndexer(cache_path=str(tmp_path / "cache"), root=str(root))
    try:
        with pytest.raises(ValueError, match="Unknown graph backend"):
            indexer.build_graph(
                root=str(root),
                max_workers=1,
                ast_cache_enabled=False,
                graph_backend="sqlite",
            )
    finally:
        indexer.close()
        set_active_root(previous_root)
