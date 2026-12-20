"""tests/core/config/test_arch_core_004_dead_config_keys.py — ARCH-CORE-004.

Dead documented keys with env plumbing are deleted from the models, the env
table, and batho.yaml.example. `rules.fail_on_rule_error` stays live.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from batho.core.config.loader import get_config_with_root
from batho.core.config.models import Config

_REPO_ROOT = Path(__file__).resolve().parents[3]

_DELETED_PATHS: tuple[tuple[str, ...], ...] = (
    ("rules", "cache_ttl"),
    ("bsg", "bidirectional", "enabled"),
    ("bsg", "bidirectional", "verify_integrity"),
    ("bsg", "bidirectional", "storage_view"),
    ("refinement_loop", "adjudication_call_budget"),
    ("refinement_loop", "ci_require"),
    ("plugins", "host"),
    ("flags", "audit_log_enabled"),
    ("artifact_blobs", "file_artifacts"),
    ("bsg", "parallel", "chunk_size"),
    ("bsg", "cache", "max_size_mb"),
)

_DELETED_ENV_NAMES: tuple[str, ...] = (
    "BATHO_RULES_CACHE_TTL",
    "BATHO_BSG_BIDIRECTIONAL_ENABLED",
    "BATHO_BSG_BIDIRECTIONAL_VERIFY_INTEGRITY",
    "BATHO_BSG_BIDIRECTIONAL_STORAGE_VIEW",
    "BATHO_AUDIT_LOG_ENABLED",
    "BATHO_ARTIFACT_BLOBS_BSG_AGENT_VIEW",
    "BATHO_ARTIFACT_BLOBS_BSG_STORAGE_VIEW",
    "BATHO_ARTIFACT_BLOBS_BSG_REL_VIEW",
    "BATHO_BSG_CHUNK_SIZE",
    "BATHO_BSG_CACHE_MAX_SIZE_MB",
)


def _nested_doc(path: tuple[str, ...]) -> dict[str, Any]:
    doc: dict[str, Any] = {}
    cursor = doc
    for key in path[:-1]:
        cursor[key] = {}
        cursor = cursor[key]
    cursor[path[-1]] = True
    return doc


def _lookup(doc: Any, path: tuple[str, ...]) -> bool:
    cursor = doc
    for key in path:
        if not isinstance(cursor, dict) or key not in cursor:
            return False
        cursor = cursor[key]
    return True


@pytest.mark.parametrize("path", _DELETED_PATHS, ids=lambda p: ".".join(p))
def test_arch_core_004_deleted_keys_rejected_by_model(path: tuple[str, ...]) -> None:
    with pytest.raises(ValidationError):
        Config.model_validate(_nested_doc(path))


def test_arch_core_004_deleted_env_plumbing_absent() -> None:
    from batho.core.config.loader import ALL_ENV_OVERRIDES

    names = {override.env_name for override in ALL_ENV_OVERRIDES}
    for env_name in _DELETED_ENV_NAMES:
        assert env_name not in names


@pytest.mark.parametrize("filename", ("batho.yaml.example", "batho.yaml"))
def test_arch_core_004_deleted_keys_absent_from_shipped_config(
    filename: str,
) -> None:
    doc = yaml.safe_load((_REPO_ROOT / filename).read_text(encoding="utf-8"))
    for path in _DELETED_PATHS:
        assert not _lookup(doc, path), f"{filename} still documents {'.'.join(path)}"


def test_arch_core_004_fail_on_rule_error_remains_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert Config.model_validate(
        {"rules": {"fail_on_rule_error": True}}
    ).rules.fail_on_rule_error is True
    assert get_config_with_root(tmp_path)["rules"]["fail_on_rule_error"] is False
    monkeypatch.setenv("BATHO_RULES_FAIL_ON_RULE_ERROR", "true")
    assert get_config_with_root(tmp_path)["rules"]["fail_on_rule_error"] is True


def test_arch_core_004_bidirectional_include_gaps_remains_live(tmp_path: Path) -> None:
    (tmp_path / "batho.yaml").write_text(
        "bsg:\n  bidirectional:\n    include_gaps: false\n", encoding="utf-8"
    )
    cfg = get_config_with_root(tmp_path)
    assert cfg["bsg"]["bidirectional"] == {"include_gaps": False}
