"""tests/core/config/test_removed_config_keys.py — upgrade shim for removed keys.

Stale keys removed from the schema since v2.0.0 are dropped by the loader
(before strict validation) with a `removed_config_key_ignored` warning, so
older batho.yaml files upgrade cleanly instead of failing every command with
`extra_forbidden`.
"""

from __future__ import annotations

from pathlib import Path

from tests.support.paths import REPO_ROOT
from typing import Any

import yaml

from batho.core.config.loader import (
    REMOVED_CONFIG_KEYS,
    get_config_with_root,
)

_REPO_ROOT = REPO_ROOT


def _yaml_doc(path: tuple[str, ...], value: Any) -> str:
    doc: dict[str, Any] = {}
    cursor = doc
    for key in path[:-1]:
        cursor[key] = {}
        cursor = cursor[key]
    cursor[path[-1]] = value
    return yaml.safe_dump(doc)


def test_removed_keys_table_covers_known_surface() -> None:
    expected = {
        ("llm",),
        ("community_detection", "llm"),
        ("community_detection", "max_community_fraction"),
        ("flags", "audit_log_enabled"),
        ("rules", "cache_ttl"),
        ("plugins", "host"),
        ("artifact_blobs", "file_artifacts"),
        ("dependency", "cache"),
        ("dependency", "max_deps_per_manifest"),
        ("dependency", "introspection", "venv_auto_detect"),
        ("extraction", "cache"),
        ("bsg", "parallel", "chunk_size"),
        ("bsg", "cache", "max_size_mb"),
        ("bsg", "bidirectional", "enabled"),
        ("bsg", "bidirectional", "verify_integrity"),
        ("bsg", "bidirectional", "storage_view"),
        ("refinement_loop", "adjudication_call_budget"),
        ("refinement_loop", "ci_require"),
    }
    assert set(REMOVED_CONFIG_KEYS) == expected


def test_removed_keys_table_paths_are_dotted_reasons() -> None:
    for path, reason in REMOVED_CONFIG_KEYS.items():
        assert len(path) >= 1
        assert all(isinstance(segment, str) for segment in path)
        assert isinstance(reason, str) and reason


def test_stale_llm_section_upgrades_cleanly(tmp_path: Path) -> None:
    (tmp_path / "batho.yaml").write_text(
        "llm:\n  api_key: stale\nindexer:\n  max_indexed_files: 100\n",
        encoding="utf-8",
    )
    cfg = get_config_with_root(tmp_path)
    assert "llm" not in cfg
    assert cfg["indexer"]["max_indexed_files"] == 100


def test_stale_community_llm_and_fraction_upgrades_cleanly(tmp_path: Path) -> None:
    (tmp_path / "batho.yaml").write_text(
        "community_detection:\n"
        "  llm:\n    provider: openai\n    model: gpt-4\n"
        "  max_community_fraction: 0.25\n"
        "  max_cluster_size: 300\n",
        encoding="utf-8",
    )
    cfg = get_config_with_root(tmp_path)
    community = cfg["community_detection"]
    assert "llm" not in community
    assert "max_community_fraction" not in community
    assert community["max_cluster_size"] == 300


def test_stale_dead_sections_upgrades_cleanly(tmp_path: Path) -> None:
    (tmp_path / "batho.yaml").write_text(
        "dependency:\n"
        "  cache:\n    enabled: true\n"
        "  max_deps_per_manifest: 50\n"
        "  introspection:\n    venv_auto_detect: true\n"
        "extraction:\n"
        "  cache:\n    ttl_days: 7\n"
        "plugins:\n"
        "  host:\n    dispatch_order: []\n"
        "artifact_blobs:\n"
        "  file_artifacts:\n    bsg_agent_view: true\n"
        "flags:\n  audit_log_enabled: true\n"
        "rules:\n  cache_ttl: 3600\n"
        "bsg:\n"
        "  parallel:\n    chunk_size: 10\n"
        "  cache:\n    max_size_mb: 100\n"
        "  bidirectional:\n    enabled: true\n    verify_integrity: true\n"
        "    storage_view: true\n"
        "refinement_loop:\n"
        "  adjudication_call_budget: 10\n  ci_require: true\n",
        encoding="utf-8",
    )
    cfg = get_config_with_root(tmp_path)
    assert "cache" not in cfg["dependency"]
    assert "max_deps_per_manifest" not in cfg["dependency"]
    assert "venv_auto_detect" not in cfg["dependency"]["introspection"]
    assert "cache" not in cfg["extraction"]
    assert "host" not in cfg["plugins"]
    assert "file_artifacts" not in cfg["artifact_blobs"]
    assert "audit_log_enabled" not in cfg["flags"]
    assert "cache_ttl" not in cfg["rules"]
    assert "chunk_size" not in cfg["bsg"]["parallel"]
    assert "max_size_mb" not in cfg["bsg"]["cache"]
    bidirectional = cfg["bsg"]["bidirectional"]
    assert not {"enabled", "verify_integrity", "storage_view"} & set(bidirectional)
    assert "adjudication_call_budget" not in cfg["refinement_loop"]
    assert "ci_require" not in cfg["refinement_loop"]


def test_removed_key_drop_logs_warning(tmp_path: Path) -> None:
    (tmp_path / "batho.yaml").write_text("llm:\n  api_key: stale\n", encoding="utf-8")
    with __import__("structlog").testing.capture_logs() as captured:
        get_config_with_root(tmp_path)
    drops = [
        event for event in captured if event["event"] == "removed_config_key_ignored"
    ]
    assert any(event.get("key") == "llm" for event in drops)
    assert all("reason" in event for event in drops)


def test_live_keys_survive_alongside_stale_keys(tmp_path: Path) -> None:
    (tmp_path / "batho.yaml").write_text(
        "community_detection:\n"
        "  llm:\n    provider: openai\n"
        "  algorithm: louvain\n"
        "  seed: 7\n",
        encoding="utf-8",
    )
    cfg = get_config_with_root(tmp_path)
    community = cfg["community_detection"]
    assert community["algorithm"] == "louvain"
    assert community["seed"] == 7


def test_absent_parent_section_is_skipped(tmp_path: Path) -> None:
    (tmp_path / "batho.yaml").write_text(
        "indexer:\n  max_indexed_files: 50\n", encoding="utf-8"
    )
    cfg = get_config_with_root(tmp_path)
    assert cfg["indexer"]["max_indexed_files"] == 50


def test_shipped_config_examples_contain_no_removed_keys() -> None:
    for filename in ("batho.yaml.example", "batho.yaml"):
        path = _REPO_ROOT / filename
        if not path.exists():
            continue
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}

        def lookup(cursor: Any, path: tuple[str, ...]) -> bool:
            for key in path:
                if not isinstance(cursor, dict) or key not in cursor:
                    return False
                cursor = cursor[key]
            return True

        for removed in REMOVED_CONFIG_KEYS:
            assert not lookup(
                doc, removed
            ), f"{filename} still documents {'.'.join(removed)}"
