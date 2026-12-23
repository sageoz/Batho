"""Shared fixtures for tests/install — HOME + BATHO_* env isolation."""

from __future__ import annotations

from pathlib import Path

import pytest

_BATHO_ENV = [
    "BATHO_RECEIPT_DIR",
    "BATHO_AGENTS",
    "BATHO_INSTALL_DIR",
    "BATHO_VERSION",
    "BATHO_BASE_URL",
    "BATHO_NO_SKILL_SYNC",
    "BATHO_SCOPE",
    "BATHO_COPY",
    "BATHO_NO_ANALYTICS",
    "BATHO_EXPECTED_SHA256",
]


@pytest.fixture(autouse=True)
def _offline_latest_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep install tests offline — latest-version resolution is a network call.

    ``install_pack`` resolves ``latest`` through ``batho.install``'s bound
    ``resolve_latest_version`` name; patching only the fetch module leaves the
    real urllib request in place.
    """
    import batho.install as skills_mod
    import batho.install.fetch as fetch_mod

    monkeypatch.setattr(skills_mod, "resolve_latest_version", lambda *a, **k: "v2.0.0")
    monkeypatch.setattr(fetch_mod, "resolve_latest_version", lambda *a, **k: "v2.0.0")


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect HOME and the receipt dir into tmp_path; clear BATHO_* env."""
    for var in _BATHO_ENV:
        monkeypatch.delenv(var, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BATHO_RECEIPT_DIR", str(tmp_path / "batho-state"))
    return home


@pytest.fixture
def empty_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point PATH at an empty dir so no agent binaries are detected."""
    bindir = tmp_path / "empty-bin"
    bindir.mkdir()
    monkeypatch.setenv("PATH", str(bindir))
    return bindir
