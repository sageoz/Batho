"""tests/core/config/test_arch_graph_016_symbol_resolution.py — ARCH-GRAPH-016 config side."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from batho.core.config.loader import get_config_with_root
from batho.core.config.models import BsgSymbolResolutionConfig, Config

_REPO_ROOT = Path(__file__).resolve().parents[3]

_UNIMPLEMENTED_KEYS = (
    "fuzzy_matching",
    "cache_symbols",
    "max_unresolved_attempts",
    "unresolved_tracking",
)


def _nested_doc(path: tuple[str, ...]) -> dict[str, Any]:
    doc: dict[str, Any] = {}
    cursor = doc
    for key in path[:-1]:
        cursor[key] = {}
        cursor = cursor[key]
    cursor[path[-1]] = True
    return doc


@pytest.mark.parametrize("key", _UNIMPLEMENTED_KEYS)
def test_arch_graph_016_unimplemented_symbol_resolution_keys_rejected(
    key: str,
) -> None:
    with pytest.raises(ValidationError):
        Config.model_validate(
            {"bsg": {"symbol_resolution": {key: True}}}
        )


def test_arch_graph_016_symbol_resolution_model_contract() -> None:
    assert set(BsgSymbolResolutionConfig.model_fields) == {
        "enabled",
        "prune_unresolved",
    }


def test_arch_graph_016_example_documents_only_live_keys() -> None:
    doc = yaml.safe_load(
        (_REPO_ROOT / "batho.yaml.example").read_text(encoding="utf-8")
    )
    assert set(doc["bsg"]["symbol_resolution"]) == {"enabled", "prune_unresolved"}


def test_arch_graph_016_env_plumbing_only_enabled() -> None:
    from batho.core.config.loader import ALL_ENV_OVERRIDES

    relevant = [
        override
        for override in ALL_ENV_OVERRIDES
        if override.paths
        and override.paths[0][:2] == ("bsg", "symbol_resolution")
    ]
    assert [override.env_name for override in relevant] == [
        "BATHO_BSG_SYMBOL_RESOLUTION_ENABLED"
    ]
    names = {override.env_name for override in ALL_ENV_OVERRIDES}
    assert "BATHO_BSG_SYMBOL_RESOLUTION_FUZZY" not in names
    assert "BATHO_BSG_SYMBOL_RESOLUTION_CACHE_SYMBOLS" not in names


def test_arch_graph_016_enabled_env_override_still_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BATHO_BSG_SYMBOL_RESOLUTION_ENABLED", "false")
    cfg = get_config_with_root(tmp_path)
    assert cfg["bsg"]["symbol_resolution"]["enabled"] is False
    assert cfg["bsg"]["symbol_resolution"]["prune_unresolved"] is True
