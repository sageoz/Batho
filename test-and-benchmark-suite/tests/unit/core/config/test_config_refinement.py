"""tests/modules/config/test_refinement_config.py

Layered config resolution for `refinement_loop` (val_bpb spec CF-1/CF-3):
built-in floor ← global user config ← repo batho.yaml ← env; deep merge;
safety-key narrowing guard; loud failure on malformed global files.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from batho.core.config.loader import get_config_with_root
from batho.core.config.models import RefinementLoopConfig


@pytest.fixture
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the global layer at a temp file and clear session env."""
    monkeypatch.setenv("BATHO_CONFIG", str(tmp_path / "global" / "batho.yaml"))
    monkeypatch.delenv("BATHO_REFINEMENT_MODE", raising=False)
    monkeypatch.delenv("BATHO_REFINEMENT_UNATTENDED", raising=False)
    return tmp_path


def _write_global(tmp_path: Path, data: dict) -> Path:
    p = tmp_path / "global" / "batho.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    return p


def _write_repo(tmp_path: Path, data: dict) -> Path:
    (tmp_path / "batho.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")


def test_absent_global_and_repo_yields_floor(isolated_env: Path) -> None:
    cfg = get_config_with_root(isolated_env)
    rl = cfg["refinement_loop"]
    assert rl["mode"] == "shadow"
    assert rl["budget_minutes"] == 45.0
    assert rl["unattended_enabled"] is False


def test_repo_partial_override_deep_merges(isolated_env: Path) -> None:
    """A repo file setting ONE key inherits every other default (CF-1)."""
    _write_repo(isolated_env, {"refinement_loop": {"budget_minutes": 90}})
    cfg = get_config_with_root(isolated_env)
    rl = cfg["refinement_loop"]
    assert rl["budget_minutes"] == 90.0
    assert rl["mode"] == "shadow"  # inherited from the floor
    assert rl["min_delta"] == 0.005  # inherited from the floor


def test_global_layer_sits_between_floor_and_repo(isolated_env: Path) -> None:
    _write_global(isolated_env, {"refinement_loop": {"budget_minutes": 60}})
    _write_repo(isolated_env, {"refinement_loop": {"budget_minutes": 90}})
    cfg = get_config_with_root(isolated_env)["refinement_loop"]
    assert cfg["budget_minutes"] == 90.0  # repo wins
    _write_repo(isolated_env, {})
    cfg2 = get_config_with_root(isolated_env)["refinement_loop"]
    assert cfg2["budget_minutes"] == 60.0  # global wins over the floor


def test_repo_cannot_widen_what_global_narrowed(isolated_env: Path) -> None:
    """CF-3: mode/unattended may be narrowed by any layer, widened only by
    env — a repo checkout cannot re-enable unattended mutation."""
    _write_global(
        isolated_env,
        {"refinement_loop": {"mode": "shadow", "unattended_enabled": False}},
    )
    _write_repo(
        isolated_env, {"refinement_loop": {"mode": "apply", "unattended_enabled": True}}
    )
    cfg = get_config_with_root(isolated_env)["refinement_loop"]
    assert cfg["mode"] == "shadow"
    assert cfg["unattended_enabled"] is False


def test_repo_may_narrow_what_global_widened(isolated_env: Path) -> None:
    _write_global(
        isolated_env, {"refinement_loop": {"mode": "apply", "unattended_enabled": True}}
    )
    _write_repo(isolated_env, {"refinement_loop": {"mode": "shadow"}})
    cfg = get_config_with_root(isolated_env)["refinement_loop"]
    assert cfg["mode"] == "shadow"


def test_env_overrides_everything(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_global(isolated_env, {"refinement_loop": {"mode": "shadow"}})
    _write_repo(isolated_env, {"refinement_loop": {"mode": "shadow"}})
    monkeypatch.setenv("BATHO_REFINEMENT_MODE", "apply")
    cfg = get_config_with_root(isolated_env)["refinement_loop"]
    assert cfg["mode"] == "apply"


def test_invalid_env_mode_ignored_not_fatal(
    isolated_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("BATHO_REFINEMENT_MODE", "bogus")
    cfg = get_config_with_root(isolated_env)["refinement_loop"]
    assert cfg["mode"] == "shadow"


def test_malformed_global_file_fails_loudly(isolated_env: Path) -> None:
    """CF-1: a silently-ignored global file would degrade safety settings
    the user believes are active — parse errors must raise."""
    p = isolated_env / "global" / "batho.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("refinement_loop: [unclosed", encoding="utf-8")
    with pytest.raises(RuntimeError, match="global configuration"):
        get_config_with_root(isolated_env)


def test_unknown_refinement_keys_rejected(isolated_env: Path) -> None:
    """extra="forbid" — a typo'd key dies at load, never silently."""
    _write_repo(isolated_env, {"refinement_loop": {"budgte_minutes": 90}})
    with pytest.raises(Exception):
        get_config_with_root(isolated_env)


def test_score_weights_partial_map_allowed_at_config_layer() -> None:
    """Deep merge means a partial weight map is legal at config time; the
    sum invariant holds on the EFFECTIVE value (renormalized at score
    time), never per layer."""
    cfg = RefinementLoopConfig(score_weights={"stub": 0.5})
    assert cfg.score_weights == {"stub": 0.5}
