"""tests/core/config/test_arch_extr_009_extraction_config.py — ARCH-EXTR-009."""

from __future__ import annotations

from pathlib import Path

from tests.support.paths import REPO_ROOT
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from batho.core.config.loader import get_config_with_root
from batho.core.config.models import Config, ExtractionConfig
from tests.unit.core.config.test_config_dead_keys import _nested_doc

_REPO_ROOT = REPO_ROOT




@pytest.mark.parametrize(
    "path",
    (
        ("extraction", "cache"),
        ("extraction", "cache", "enabled"),
        ("extraction", "cache", "ttl_days"),
        ("extraction", "cache", "max_entries"),
    ),
    ids=lambda p: ".".join(p),
)
def test_extraction_cache_keys_rejected(path: tuple[str, ...]) -> None:
    with pytest.raises(ValidationError):
        Config.model_validate(_nested_doc(path))


def test_extraction_model_has_no_cache(tmp_path: Path) -> None:
    assert "cache" not in ExtractionConfig.model_fields
    cfg = get_config_with_root(tmp_path)
    assert "cache" not in cfg["extraction"]
    assert cfg["bsg"]["cache"]["enabled"] is True


@pytest.mark.parametrize("filename", ("batho.yaml.example", "batho.yaml"))
def test_cache_absent_from_shipped_config(filename: str) -> None:
    doc = yaml.safe_load((_REPO_ROOT / filename).read_text(encoding="utf-8"))
    assert "cache" not in (doc.get("extraction") or {})
