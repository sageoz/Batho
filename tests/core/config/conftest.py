"""tests/core/config/conftest.py — hermetic env/active-root isolation for config contract tests."""

from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolated_config_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in list(os.environ):
        if key.startswith("BATHO_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BATHO_CONFIG", str(tmp_path / "global" / "batho.yaml"))
    from batho.core.config.loader import _active_root

    _active_root.set(None)
    yield
    _active_root.set(None)
