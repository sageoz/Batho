"""tests/core/config/test_arch_dep_001_dependency_config.py — ARCH-DEP-001."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from batho.core.config.models import (
    Config,
    DependencyConfig,
    DependencyIntrospectionConfig,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]

_DEAD_PATHS: tuple[tuple[str, ...], ...] = (
    ("dependency", "introspection", "venv_auto_detect"),
    ("dependency", "max_deps_per_manifest"),
    ("dependency", "cache"),
)


def _nested_doc(path: tuple[str, ...]) -> dict[str, Any]:
    doc: dict[str, Any] = {}
    cursor = doc
    for key in path[:-1]:
        cursor[key] = {}
        cursor = cursor[key]
    cursor[path[-1]] = True
    return doc


def _lookup(doc: Any, path: tuple[str, ...]) -> bool:
    cursor = doc
    for key in path:
        if not isinstance(cursor, dict) or key not in cursor:
            return False
        cursor = cursor[key]
    return True


@pytest.mark.parametrize("path", _DEAD_PATHS, ids=lambda p: ".".join(p))
def test_arch_dep_001_dead_keys_rejected(path: tuple[str, ...]) -> None:
    with pytest.raises(ValidationError):
        Config.model_validate(_nested_doc(path))


def test_arch_dep_001_dependency_model_fields() -> None:
    assert set(DependencyConfig.model_fields) == {
        "enabled",
        "introspection",
        "stdlib",
    }
    assert "venv_auto_detect" not in DependencyIntrospectionConfig.model_fields


@pytest.mark.parametrize("filename", ("batho.yaml.example", "batho.yaml"))
def test_arch_dep_001_dead_keys_absent_from_shipped_config(filename: str) -> None:
    doc = yaml.safe_load((_REPO_ROOT / filename).read_text(encoding="utf-8"))
    for path in _DEAD_PATHS:
        assert not _lookup(doc, path), f"{filename} still documents {'.'.join(path)}"
