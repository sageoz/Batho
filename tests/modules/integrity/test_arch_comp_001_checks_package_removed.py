"""ARCH-COMP-001 regression: the broken integrity.checks package is removed."""

from __future__ import annotations

import importlib
import importlib.util
from pathlib import Path

import pytest

import batho.modules.integrity as integrity_package


def test_arch_comp_001_checks_package_removed_and_integrity_imports_cleanly():
    assert importlib.util.find_spec("batho.modules.integrity.checks") is None
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("batho.modules.integrity.checks")

    checks_dir = Path(integrity_package.__file__).resolve().parent / "checks"
    assert not checks_dir.exists()

    engine = importlib.import_module("batho.modules.integrity.engine")
    assert hasattr(engine, "FixEngine")
