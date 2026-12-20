"""tests/core/config/test_arch_core_003_cf3.py — ARCH-CORE-003 (CF-3 safety guard).

Repo-only configuration must never arm unattended apply: only the global
config layer or explicit BATHO_* environment authorization may widen
`refinement_loop.mode` / `unattended_enabled` beyond shadow/False.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import structlog.testing
import yaml

from batho.core.config.loader import get_config_with_root


def _write_repo(root: Path, data: dict) -> None:
    (root / "batho.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")


def _write_global(data: dict) -> None:
    path = Path(os.environ["BATHO_CONFIG"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


def test_arch_core_003_repo_only_unattended_apply_denied(tmp_path: Path) -> None:
    _write_repo(
        tmp_path,
        {"refinement_loop": {"mode": "apply", "unattended_enabled": True}},
    )
    with structlog.testing.capture_logs() as logs:
        cfg = get_config_with_root(tmp_path)["refinement_loop"]
    assert cfg["mode"] == "shadow"
    assert cfg["unattended_enabled"] is False
    assert any(entry.get("event") == "cf3_clamped" for entry in logs)


def test_arch_core_003_global_config_authorizes_widening(tmp_path: Path) -> None:
    _write_global(
        {"refinement_loop": {"mode": "apply", "unattended_enabled": True}}
    )
    _write_repo(
        tmp_path,
        {"refinement_loop": {"mode": "apply", "unattended_enabled": True}},
    )
    cfg = get_config_with_root(tmp_path)["refinement_loop"]
    assert cfg["mode"] == "apply"
    assert cfg["unattended_enabled"] is True


def test_arch_core_003_global_apply_without_repo_key_allows_apply(
    tmp_path: Path,
) -> None:
    _write_global(
        {"refinement_loop": {"mode": "apply", "unattended_enabled": True}}
    )
    cfg = get_config_with_root(tmp_path)["refinement_loop"]
    assert cfg["mode"] == "apply"
    assert cfg["unattended_enabled"] is True


def test_arch_core_003_env_authorizes_repo_only_widening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_repo(
        tmp_path,
        {"refinement_loop": {"mode": "apply", "unattended_enabled": True}},
    )
    monkeypatch.setenv("BATHO_REFINEMENT_MODE", "apply")
    monkeypatch.setenv("BATHO_REFINEMENT_UNATTENDED", "true")
    cfg = get_config_with_root(tmp_path)["refinement_loop"]
    assert cfg["mode"] == "apply"
    assert cfg["unattended_enabled"] is True


def test_arch_core_003_repo_can_narrow_global_widened(tmp_path: Path) -> None:
    _write_global(
        {"refinement_loop": {"mode": "apply", "unattended_enabled": True}}
    )
    _write_repo(
        tmp_path,
        {"refinement_loop": {"mode": "shadow", "unattended_enabled": False}},
    )
    cfg = get_config_with_root(tmp_path)["refinement_loop"]
    assert cfg["mode"] == "shadow"
    assert cfg["unattended_enabled"] is False


def test_arch_core_003_repo_only_unattended_denied_under_global_apply_mode(
    tmp_path: Path,
) -> None:
    _write_global({"refinement_loop": {"mode": "apply"}})
    _write_repo(tmp_path, {"refinement_loop": {"unattended_enabled": True}})
    cfg = get_config_with_root(tmp_path)["refinement_loop"]
    assert cfg["mode"] == "apply"
    assert cfg["unattended_enabled"] is False


def test_arch_core_003_repo_only_partial_apply_clamped_without_global(
    tmp_path: Path,
) -> None:
    _write_repo(tmp_path, {"refinement_loop": {"mode": "apply"}})
    cfg = get_config_with_root(tmp_path)["refinement_loop"]
    assert cfg["mode"] == "shadow"


def test_arch_core_003_env_widens_over_global_shadow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_global(
        {"refinement_loop": {"mode": "shadow", "unattended_enabled": False}}
    )
    _write_repo(tmp_path, {"refinement_loop": {"mode": "shadow"}})
    monkeypatch.setenv("BATHO_REFINEMENT_MODE", "apply")
    monkeypatch.setenv("BATHO_REFINEMENT_UNATTENDED", "1")
    cfg = get_config_with_root(tmp_path)["refinement_loop"]
    assert cfg["mode"] == "apply"
    assert cfg["unattended_enabled"] is True
