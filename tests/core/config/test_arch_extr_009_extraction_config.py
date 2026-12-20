"""tests/core/config/test_arch_extr_009_extraction_config.py — ARCH-EXTR-009."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from batho.core.config.loader import get_config_with_root
from batho.core.config.models import Config, ExtractionConfig

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _nested_doc(path: tuple[str, ...]) -> dict[str, Any]:
    doc: dict[str, Any] = {}
    cursor = doc
    for key in path[:-1]:
        cursor[key] = {}
        cursor = cursor[key]
    cursor[path[-1]] = True
    return doc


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
def test_arch_extr_009_extraction_cache_keys_rejected(path: tuple[str, ...]) -> None:
    with pytest.raises(ValidationError):
        Config.model_validate(_nested_doc(path))


def test_arch_extr_009_extraction_model_has_no_cache(tmp_path: Path) -> None:
    assert "cache" not in ExtractionConfig.model_fields
    cfg = get_config_with_root(tmp_path)
    assert "cache" not in cfg["extraction"]
    assert cfg["bsg"]["cache"]["enabled"] is True


@pytest.mark.parametrize("filename", ("batho.yaml.example", "batho.yaml"))
def test_arch_extr_009_cache_absent_from_shipped_config(filename: str) -> None:
    doc = yaml.safe_load((_REPO_ROOT / filename).read_text(encoding="utf-8"))
    assert "cache" not in (doc.get("extraction") or {})
