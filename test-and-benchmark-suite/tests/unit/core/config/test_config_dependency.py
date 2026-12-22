"""tests/core/config/test_arch_dep_001_dependency_config.py — ARCH-DEP-001."""

from __future__ import annotations

from pathlib import Path

from tests.support.paths import REPO_ROOT
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from batho.core.config.models import (
    Config,
    DependencyConfig,
    DependencyIntrospectionConfig,
)
from tests.unit.core.config.test_config_dead_keys import _lookup
from tests.unit.core.config.test_config_dead_keys import _nested_doc

_REPO_ROOT = REPO_ROOT

_DEAD_PATHS: tuple[tuple[str, ...], ...] = (
    ("dependency", "introspection", "venv_auto_detect"),
    ("dependency", "max_deps_per_manifest"),
    ("dependency", "cache"),
)






@pytest.mark.parametrize("path", _DEAD_PATHS, ids=lambda p: ".".join(p))
def test_dead_keys_rejected(path: tuple[str, ...]) -> None:
    with pytest.raises(ValidationError):
        Config.model_validate(_nested_doc(path))


def test_dependency_model_fields() -> None:
    assert set(DependencyConfig.model_fields) == {
        "enabled",
        "introspection",
        "stdlib",
    }
    assert "venv_auto_detect" not in DependencyIntrospectionConfig.model_fields


@pytest.mark.parametrize("filename", ("batho.yaml.example", "batho.yaml"))
def test_dead_keys_absent_from_shipped_config(filename: str) -> None:
    doc = yaml.safe_load((_REPO_ROOT / filename).read_text(encoding="utf-8"))
    for path in _DEAD_PATHS:
        assert not _lookup(doc, path), f"{filename} still documents {'.'.join(path)}"
