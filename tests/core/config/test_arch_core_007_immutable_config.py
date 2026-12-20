"""tests/core/config/test_arch_core_007_immutable_config.py — ARCH-CORE-007.

All config models are frozen + slotted + extra-forbid; nested key typos fail
closed; log-level normalization happens without mutating a validated model.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError

from batho.core.config import models as config_models
from batho.core.config.loader import get_config_with_root
from batho.core.config.models import Config, LoggingConfig


def _model_classes() -> list[tuple[str, type[BaseModel]]]:
    out: list[tuple[str, type[BaseModel]]] = []
    for name, obj in vars(config_models).items():
        if (
            isinstance(obj, type)
            and issubclass(obj, BaseModel)
            and obj is not BaseModel
            and obj.__module__ == config_models.__name__
        ):
            out.append((name, obj))
    return sorted(out)


@pytest.mark.parametrize(
    ("name", "model_cls"), _model_classes(), ids=lambda v: v if isinstance(v, str) else ""
)
def test_arch_core_007_all_config_models_frozen_slots_forbid(
    name: str, model_cls: type[BaseModel]
) -> None:
    assert model_cls.model_config.get("frozen") is True, name
    assert model_cls.model_config.get("slots") is True, name
    assert model_cls.model_config.get("extra") == "forbid", name


def test_arch_core_007_frozen_models_reject_attribute_assignment() -> None:
    cfg = Config()
    with pytest.raises(ValidationError):
        cfg.logging.level = "DEBUG"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        LoggingConfig().level = "DEBUG"  # type: ignore[misc]


def test_arch_core_007_nested_key_typo_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "batho.yaml").write_text(
        "indexer:\n  max_file_sze_kb: 1\n", encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match="Invalid Batho configuration"):
        get_config_with_root(tmp_path)


def test_arch_core_007_top_level_key_typo_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "batho.yaml").write_text(
        "indexre:\n  max_file_size_kb: 1\n", encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match="Invalid Batho configuration"):
        get_config_with_root(tmp_path)


def test_arch_core_007_log_level_normalized_without_mutation() -> None:
    assert LoggingConfig(level="debug").level == "DEBUG"
    cfg = Config.model_validate({"logging": {"level": "warning"}})
    assert cfg.logging.level == "WARNING"
    assert LoggingConfig(level="info").std_level == 20
